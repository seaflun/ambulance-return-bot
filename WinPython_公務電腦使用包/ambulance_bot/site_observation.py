"""Version-pinned passive observation. No standalone network requests."""

import json
import os
import re
import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from functools import lru_cache, wraps
from pathlib import Path
from uuid import uuid4
from contextvars import ContextVar
from hashlib import sha256
from threading import Lock
from time import monotonic

_current = ContextVar("site_observation", default=None)

# A uses control identities, B uses only non-control structure. Never read values,
# text, URLs, cookies, account names or dynamic row counts.
_ACTION_STATES = ("busy", "blocked", "covered", "target")
_SCRIPT = """
const root = document.body;
if (!root || document.readyState === 'loading') return null;
const controls = new Set(), layout = new Set();
// Preserve known selectors exactly. Fold generated indices and GUIDs on
// other controls. Only a compact comparison token leaves the DOM.
function identity(raw) {
    if (!raw) return '-';
    const value = knownSelectors.includes(raw) ? raw : raw.slice(0, 160)
        .replace(/[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}/gi, '@')
        .replace(/[0-9a-f]{16,}/gi, '@')
        .replace(/[0-9]+/g, '#');
    let hash = 2166136261;
    for (let i = 0; i < value.length; ++i)
        hash = Math.imul(hash ^ value.charCodeAt(i), 16777619);
    return (hash >>> 0).toString(36);
}
const knownSelectors = arguments[0];
// Only the operation can select a target. Structural anchors are not click targets.
const requested = arguments[2];
let target = null;
if (typeof requested === 'string' && requested && requested.length <= 160) {
    const found = document.querySelectorAll('#' + CSS.escape(requested));
    if (found.length === 1) target = found[0];
} else if (requested instanceof Element && requested.ownerDocument === document && requested.isConnected) {
    target = requested;
}
const deadline = performance.now() + 12;
const structural = new Set(['form','fieldset','legend','nav','header','main','section',
    'article','table','thead','th','iframe','dialog','ul','ol']);
// Ignore unrelated navigation only when there is an operation outside it.
// Keep standalone menus, navigation forms and explicitly anchored controls.
const navigation = 'nav,[role="navigation"]';
const mainControl = root.querySelector('input:not([type="hidden"]),select,textarea,main button,[role="main"] button');
const skipMenu = !knownSelectors.length && mainControl && !mainControl.closest(navigation);
const menus = new Map();
const items = document.createTreeWalker(root, NodeFilter.SHOW_ELEMENT);
function unavailable(node) {
    if (node.matches(':disabled') || node.closest('[hidden],[inert],[aria-disabled="true" i]'))
        return true;
    if (node.checkVisibility && !node.checkVisibility({checkVisibilityCSS:true, checkOpacity:true}))
        return true;
    const style = getComputedStyle(node);
    return style.pointerEvents === 'none' || style.visibility !== 'visible' ||
           style.display === 'none' || !node.getClientRects().length;
}
// Observe the in-view click point without scrolling, clicking or reading text.
function actionState(el) {
    if (el.closest('[aria-busy="true" i],[data-loading="true" i]')) return 'busy';
    if (unavailable(el)) return 'blocked';
    const rect = el.getClientRects()[0];
    const left = Math.max(0, rect.left), right = Math.min(innerWidth, rect.right);
    const top = Math.max(0, rect.top), bottom = Math.min(innerHeight, rect.bottom);
    if (left < right && top < bottom) {
        const hit = document.elementFromPoint(Math.floor((left + right)/2), Math.floor((top + bottom)/2));
        if (hit && !el.contains(hit))
            return hit.closest('[aria-busy="true" i],[role="progressbar"]') ? 'busy' : 'covered';
    }
    // Check explicit references only. A missing listener cannot be inferred from markup.
    const ref = el.getAttribute('aria-controls');
    if ((ref && ref.length <= 256 && ref.trim().split(/\\s+/).some(id => !document.getElementById(id))) ||
        (el.hasAttribute('form') && 'form' in el && !el.form)) return 'target';
    return '';
}
let ordinal = 0;
let reason = '';
let node, count = 0;
while ((node = items.nextNode())) {
    if (++count > 12000 || (!(count % 128) && performance.now() > deadline)) return null;
    const tag = node.localName;
    if (skipMenu && node !== target) {
        const menu = node.closest(navigation);
        if (menu && !menus.has(menu))
            menus.set(menu, !menu.closest('main,form,[role="main"]') &&
                      !menu.querySelector('form,input,select,textarea'));
        if (menus.get(menu)) continue;
    }
    const role = node.getAttribute('role');
    if ((tag === 'input' && node.type !== 'hidden') || tag === 'button' || tag === 'select' ||
        tag === 'textarea' || (tag === 'a' && node.hasAttribute('href')) || role === 'button' ||
        role === 'combobox' || node.getAttribute('contenteditable') === 'true') {
        const action = node === target;
        const signal = action ? actionState(node) : '';
        if (signal) reason = signal;
        ++ordinal;
        // Bind an anomaly to this control, including unnamed sibling buttons.
        const state = signal ? ':' + signal + ':' + ordinal : '';
        if (action && performance.now() > deadline) return null;
        controls.add([tag, node.getAttribute('type') || '', node.hasAttribute('onclick'),
                      identity(node.id), identity(node.getAttribute('name'))].join(':') + state);
    } else if (structural.has(tag) || role === 'grid' || role === 'dialog' || role === 'tablist') {
        layout.add([node.parentElement.localName,tag,node.getAttribute('role') === 'grid',
                    tag === 'table' && !!node.tHead].join(':'));
    }
}
if (!controls.size || !layout.size) return null;
const result = [Array.from(controls).sort().join('|'), Array.from(layout).sort().join('|')];
if (reason) result.push(reason);
return result;
"""


class Book:
    """One book per source revision and scenario. Unit = separate day or job."""

    def __init__(self):
        self.results = []
        self._seen = set()
        self._training = {}

    @contextmanager
    def session(self, unit):
        if not isinstance(unit, str) or not unit.strip():
            raise ValueError("missing independent unit")
        token = _current.set((self, sha256(unit.encode()).digest()))
        try:
            yield self
        finally:
            _current.reset(token)

    def _accept(self, unit, key, signals):
        if (unit, key) in self._seen:
            return
        pair = ()
        status = "unknown"
        if isinstance(signals, (list, tuple)) and len(signals) == 2 and all(
            isinstance(x, str) and 0 < len(x) <= 8192 for x in signals
        ):
            pair = tuple(sha256(x.encode()).hexdigest() for x in signals)
            training = self._training.setdefault(key, [])
            if len(training) < 3:
                training.append(pair)
                status = "learning"
            else:
                a, b = training[0]
                status = ("stable", "control", "layout", "both")[
                    (pair[0] != a) + 2 * (pair[1] != b)
                ]
            if len(set(training)) != 1:
                status = "conflict"
        self._seen.add((unit, key))
        self.results.append((key, pair, status))


def record(key, signals):
    active = _current.get()
    if active:
        book, unit = active
        book._accept(unit, key, signals)


_active_batch = ContextVar("site_batch", default=None)


def bind(function):
    """Propagate only the observation scope, with a private Book per thread."""
    batch = _active_batch.get()
    if batch is None:
        return function

    def invoke(*args, **kwargs):
        if batch.closed:
            return function(*args, **kwargs)
        token = _active_batch.set(batch)
        try:
            with Book().session(batch.flow):
                return function(*args, **kwargs)
        finally:
            _active_batch.reset(token)

    return invoke


@contextmanager
def site_scope(flow):
    """Separate the sites of a parallel Worker job."""
    parent = _active_batch.get()
    if parent is None:
        sampler = installed() if _current.get() is None else None
        if sampler is None or flow not in sampler.flows:
            yield
        else:
            with sampler.run(flow):
                yield
    elif parent.flow == flow:
        yield
    else:
        with parent.sampler.run(flow, clock=parent.clock):
            yield


class Sampler:
    """Reuse for the life of an isolated runner. No process-wide default."""

    def __init__(self, manifest):
        self.revision = manifest["revision"]
        self.generation = manifest.get("generation") if manifest.get("realm") == "field" else None
        self.points = frozenset(manifest["points"])
        self.flows = frozenset(manifest.get("flows", ("query",)))
        self._last = {}
        self._pending = {}
        self._pause = {}
        self._auxiliary = None
        self._expires = 0.0
        self._lock = Lock()

    def auxiliary(self):
        """Unscoped diagnostics may be observed, but can never train a baseline."""
        with self._lock:
            current = self._auxiliary
            if current is not None and monotonic() < self._expires:
                return current
        fresh = _Batch(self, "unbound", monotonic)
        with self._lock:
            if self._auxiliary is current:
                self._auxiliary = fresh
                self._expires = monotonic() + 60
            return self._auxiliary

    @contextmanager
    def run(self, flow, *, clock=monotonic):
        batch = _Batch(self, flow, clock)
        token = _active_batch.set(batch)
        try:
            with Book().session(flow):
                yield batch
        finally:
            _active_batch.reset(token)
            with self._lock:
                batch.closed = True
                if batch.encountered:
                    # Complete an entire round before repeating the early points.
                    remaining = batch.priority & batch.encountered - batch.rows.keys()
                    self._pending[flow] = remaining or batch.encountered - batch.rows.keys()


class _Batch:
    def __init__(self, sampler, flow, clock):
        self.sampler = sampler
        self.flow = flow
        self.clock = clock
        self.rows = {}
        self.elapsed = 0
        self.last = None
        self.busy = self.closed = False
        self.encountered = set()
        with sampler._lock:
            self.priority = sampler._pending.get(flow, set())

    def reserve(self, key):
        if key not in self.sampler.points:
            return None
        with self.sampler._lock:
            if self.closed:
                return None
            self.encountered.add(key)
            if (self.busy or len(self.rows) >= 8 or self.elapsed >= 50000
                    or key in self.rows or (self.priority and key not in self.priority)):
                return None
            now = self.clock()
            if self.last is not None and now - self.last < 0.1:
                return None
            if now < self.sampler._pause.get(self.flow, 0):
                return None
            slot = self.flow, key
            previous = self.sampler._last.get(slot)
            if previous is not None and now - previous < 60:
                return None
            self.sampler._last[slot] = now
            self.last = now
            self.busy = True
            return now

    def finish(self, key, started, pair, signal=None):
        finished = self.clock()
        duration = max(0, int((finished - started) * 1000000))
        with self.sampler._lock:
            self.busy = False
            if self.closed:
                return
            self.elapsed += duration
            if duration >= 50000:
                self.sampler._pause[self.flow] = finished + 60
            extra = [signal] if pair and signal else []
            self.rows[key] = [*pair, *extra, min(duration, 60000000)]


def attach(payload):
    """Only attach digests to a matching report in the current operation."""
    batch = _active_batch.get()
    if batch is None:
        return
    flow = payload.get("site_key") or payload.get("record_type")
    with batch.sampler._lock:
        if batch.closed or not batch.rows or (flow and flow != batch.flow):
            return
        payload["site_shadow"] = {
            "revision": batch.sampler.revision, "flow": batch.flow,
            "rows": dict(batch.rows),
        }
        if batch.sampler.generation:
            payload["site_shadow"]["generation"] = batch.sampler.generation


def probe(driver, key, anchors=(), *, target=None):
    active = _current.get()
    if not active:
        sampler = installed()
        if sampler is not None and key in sampler.points and "unbound" in sampler.flows:
            batch = sampler.auxiliary()
            token = _active_batch.set(batch)
            try:
                with Book().session("unbound"):
                    if not probe(driver, key, anchors, target=target):
                        return
                    payload = {}
                    attach(payload)
                    packet = payload.get("site_shadow")
                    if packet:
                        packet["rows"] = {key: packet["rows"][key]}
                        _save(packet, "verify")
            finally:
                _active_batch.reset(token)
        return
    book, unit = active
    if (unit, key) in book._seen:
        return
    batch = _active_batch.get()
    if batch is not None:
        started = batch.reserve(key)
        if started is None:
            return
    try:
        if not callable(getattr(driver, "execute_script", None)):
            driver = getattr(driver, "_driver", None) or getattr(driver, "parent", None)
        args = (list(anchors), False, target) if target is not None else (list(anchors),)
        if (batch is not None and key in READ_ONLY_PAGES and target is None
                and type(getattr(driver, "session_id", None)) is str):
            selector = READ_ONLY_PAGES[key][0]
            marker, root, signals = driver.execute_script(_MARK, list(anchors), False, None, selector)
            _remember(driver, key, marker, root)
        else:
            signals = driver.execute_script(_SCRIPT, *args)
    except Exception:  # noqa: BLE001 - Optional telemetry must never interrupt a duty operation.
        signals = None
    signal = None
    if target is not None and isinstance(signals, list) and len(signals) == 3 and signals[2] in _ACTION_STATES:
        signal = signals[2]
        signals = signals[:2]
    record(key, signals)
    if batch is not None:
        batch.finish(key, started, book.results[-1][1], signal)
        return True


def download(key, raw):
    if not _current.get():
        return raw
    signals = None
    if isinstance(raw, bytes) and raw:
        if raw.startswith(b"%PDF-"):
            signals = ["pdf", "eof" if b"%%EOF" in raw[-1024:] else "incomplete"]
        elif raw.startswith(b"PK\x03\x04"):
            signals = ["zip", "xlsx" if b"xl/workbook.xml" in raw[-65536:] else "other"]
        elif key in ("rest.sheet", "overtime.calendar"):
            try:
                line = raw[:4096].decode("utf-8-sig", "ignore").splitlines()[0]
                if line.strip() and not line.lstrip().startswith("<"):
                    signals = ["text", str([line.count(c) for c in ",\t;"])]
            except IndexError:
                pass
    record(key, signals)
    return raw


def notice(operation, result):
    """Observe response schema independently from the browser page."""
    if not _current.get() or operation not in ("publication", "content", "mark"):
        return
    if not result.get("ok") or result.get("login"):
        record("notice." + operation, None)
        return
    if operation == "content" and result.get("images") and not result.get("content"):
        images = result["images"]
        if not isinstance(images, list) or not 1 <= len(images) <= 8 or not all(
            isinstance(image, dict) for image in images
        ):
            record("notice.images", None)
            return
        record("notice.images", [
            str(all(isinstance(img.get("data"), str) and bool(img["data"]) for img in images)),
            str(all({"width", "height", "mimeType"} <= img.keys() for img in images)),
        ])
        return
    fields = ("publishedAt", "noticeId", "content")
    record("notice." + operation, [
        str(tuple(k in result for k in fields)),
        str(tuple(isinstance(result.get(k), str) for k in fields) + (result["ok"] is True,)),
    ])


@lru_cache(maxsize=1)
def installed():
    """A field sampler exists only in a complete, matching installation."""
    if os.environ.get("SINPOSMART_OBSERVATION_OFF") == "1":
        return None
    here = Path(__file__).resolve().parent
    try:
        cfg = json.loads((here / "site-observation.json").read_text("utf-8-sig"))
        root = here.parent
        if (cfg["realm"] != "field" or not cfg["generation"]
                or (root / "VERSION.txt").read_text("utf-8-sig").strip() != cfg["version"]):
            return None
        digests = {}
        for name in cfg["files"]:
            path = (root / name).resolve()
            if root not in path.parents or path.suffix != ".py":
                return None
            digests[name] = sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()
        if sha256(json.dumps(digests, sort_keys=True).encode()).hexdigest() != cfg["revision"]:
            return None
        return Sampler(cfg)
    except (OSError, ValueError, TypeError, KeyError):
        return None


def _queue_path():
    return Path(os.environ["LOCALAPPDATA"]) / "SinpoSmart" / "Observation" / (
        Path(__file__).parent.name + ".sqlite3"
    )


@contextmanager
def _queue():
    path = _queue_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=0.005)) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS pending(id TEXT PRIMARY KEY, body TEXT)")
        yield db


def _save(packet, result):
    if not packet:
        return
    try:
        key = uuid4().hex
        item = dict(id=key, packet=packet, result=result,
                    day=datetime.now(timezone(timedelta(hours=8))).date().isoformat())
        with _queue() as db:
            db.execute("INSERT INTO pending VALUES (?,?)", (key, json.dumps(item)))
            db.execute("DELETE FROM pending WHERE rowid < (SELECT max(rowid)-255 FROM pending)")
    except (OSError, KeyError, sqlite3.Error):
        return


def _safe_item(sampler, item):
    try:
        packet = item["packet"]
        return (set(item) == {"id", "packet", "result", "day"}
                and re.fullmatch("[a-f0-9]{32}", item["id"])
                and re.fullmatch("[0-9]{4}-[0-9]{2}-[0-9]{2}", item["day"])
                and item["result"] in ("ok", "verify")
                and set(packet) == {"revision", "generation", "rows", "flow"}
                and packet["revision"] == sampler.revision
                and packet["generation"] == sampler.generation
                and packet["flow"] in sampler.flows
                and 0 < len(packet["rows"]) <= 8
                and all(k in sampler.points and isinstance(v, list) and (len(v) in (1, 3) or (len(v) == 4 and v[2] in _ACTION_STATES))
                        and type(v[-1]) is int and 0 <= v[-1] <= 60000000
                        and all(re.fullmatch("[a-f0-9]{64}", h) for h in v[:2] if len(v) > 1)
                        for k, v in packet["rows"].items()))
    except (KeyError, TypeError, AttributeError):
        return False


def outgoing(payload):
    """Read bounded reports at delivery, without editing the durable duty event."""
    sampler = installed()
    if sampler is None:
        return payload
    try:
        if not _queue_path().is_file():
            return payload
        with _queue() as db:
            reports = []
            for ident, body in db.execute("SELECT id,body FROM pending ORDER BY rowid LIMIT 4").fetchall():
                try:
                    item = json.loads(body)
                except ValueError:
                    item = None
                if _safe_item(sampler, item) and item["id"] == ident:
                    reports.append(item)
                else:
                    db.execute("DELETE FROM pending WHERE id=?", (ident,))
            if reports:
                return dict(payload, site_reports=reports)
    except (OSError, KeyError, sqlite3.Error):
        pass
    return payload


def acknowledge(payload):
    if not payload.get("site_reports"):
        return
    try:
        with _queue() as db:
            db.executemany("DELETE FROM pending WHERE id=?",
                           [(item["id"],) for item in payload["site_reports"]])
    except (OSError, KeyError, TypeError, sqlite3.Error):
        pass


def observed(flow, *, completed=False):
    """Defer standalone results across GUI, subprocess and delivery threads."""
    def decorate(function):
        @wraps(function)
        def invoke(*args, **kwargs):
            sampler = installed() if _current.get() is None else None
            if sampler is None or flow not in sampler.flows:
                return function(*args, **kwargs)
            with sampler.run(flow):
                result = "verify"
                try:
                    value = function(*args, **kwargs)
                    if (value is True or (completed and value is not False)
                            or (isinstance(value, dict) and value.get("verified") is True)
                            or getattr(value, "success", None) is True):
                        result = "ok"
                    return value
                finally:
                    payload = {}
                    attach(payload)
                    _save(payload.get("site_shadow"), result)
        return invoke
    return decorate


# Only the session owner may supply a previously authenticated, idle page.
# No URL navigation, WebDriver creation, interaction or field delivery here.
READ_ONLY_PAGES = {
    "civilpower._civilpower_roster_page_marker.1": ("#tableresult", ("tableresult",)),
    "consumables_login._consumable_list_ui_ready.1": (
        "#result-datatable", ("result-datatable", "result-datatable_processing")),
    "selenium_local._wait_for_case_query_page.2": (
        "select[name=pageSelect], body:not(:has(select[name=pageSelect])):has(#_btnQuery) input#selectedPage[type=hidden][value='0']", ("_btnQuery", "pageSelect", "selectedPage")),
}
_IDLE_SCRIPT = """
if (document.readyState !== 'complete' || !document.body ||
    document.querySelector('input[type=password], [aria-busy=true], dialog[open], ' +
                           '[aria-modal=true], #_btnSave, #_btnInsert, [contenteditable=true]') ||
    document.querySelectorAll(arguments[3]).length !== 1) return null;
const spinner = document.getElementById('result-datatable_processing');
if (spinner && spinner.getClientRects().length) return null;
""" + _SCRIPT


class IdleObserver:
    """Poll from the session owner's idle loop. Never share a driver across threads."""

    def __init__(self, clock=monotonic):
        self._clock = clock
        self._due = {}
        self._lock = Lock()

    def poll(self, driver, snapshot):
        if not self._lock.acquire(blocking=False):
            return None
        try:
            before = dict(snapshot())
            point = before.get("point")
            if (before.get("owner") != "sinposmart-duty-desk" or not before.get("session")
                    or before.get("enabled") is not True or before.get("idle") is not True
                    or before.get("authenticated") is not True or before.get("queued") is not False
                    or point not in READ_ONLY_PAGES or _current.get() is not None):
                return None
            start = self._clock()
            if start < self._due.get(point, 0):
                return None
            self._due[point] = start + 7200
            selector, anchors = READ_ONLY_PAGES[point]
            signals = driver.execute_script(_IDLE_SCRIPT, list(anchors), False, None, selector)
            if (before != dict(snapshot()) or self._clock() - start > .25
                    or not isinstance(signals, list) or len(signals) != 2
                    or not all(isinstance(s, str) and 0 < len(s) <= 8192 for s in signals)):
                return None
            return dict(realm="background", point=point,
                        pair=[sha256(s.encode()).hexdigest() for s in signals])
        except Exception:
            return None
        finally:
            self._lock.release()

    def serve(self, stop, idle_lease, emit):
        """Dedicated observer loop. Lease must never wait for or own a duty driver."""
        while not stop.is_set():
            try:
                with idle_lease() as page:
                    if page and not stop.is_set():
                        result = self.poll(*page)
                        if result and not stop.is_set():
                            emit(result)
            except Exception:
                pass
            if stop.wait(60):
                return

# Background reads are limited to a document first seen by an approved query.
# Only ephemeral DOM references remain in memory. No navigation or new sessions.
_SOURCE = "worker"
_OWNER_PIN = "613534e8240326b1aef711be5b41dd8ed6bc01a1b757a9e0f84e98a070b06677"
_pages = {}
_idle_since = None
_epoch = 0
_flight = Lock()
_last_attempt = -1e9
_MARK = """
const marker = document.querySelector(arguments[3]);
return [marker, document.documentElement, (function(){
""" + _SCRIPT + """
}).apply(null, arguments)];
"""
_PINNED = """
if (arguments[4] !== document.documentElement ||
    arguments[5] !== document.querySelector(arguments[3])) return null;
""" + _IDLE_SCRIPT


def _remember(driver, key, marker, root):
    try:
        from urllib.parse import urlsplit
        url = urlsplit(driver.service.service_url)
        if (url.scheme != "http" or url.netloc not in
                {f"localhost:{url.port}", f"127.0.0.1:{url.port}"} or not url.port):
            return
        ident = driver.session_id
        if not re.fullmatch("[a-fA-F0-9-]{16,64}", ident) or not marker or not root:
            return
        _pages[key] = (monotonic(), url.port, ident, root.id, marker.id)
    except Exception:
        return


_CASE_POINT = "selenium_local._wait_for_case_query_page.2"
_deferred = {}
_CASE_PROOF = """
try {
    if (!value || document.readyState !== 'complete' ||
        !document.getElementById('_btnQuery') ||
        document.querySelector('input[type=password], [aria-busy=true], dialog[open], ' +
                               '[aria-modal=true], #_btnSave, #_btnInsert, [contenteditable=true]')) return value;
    const markers = document.querySelectorAll(SELECTOR);
    if (markers.length !== 1) return value;
    const marker = markers[0];
    const structure = [marker.tagName, marker.type, marker.disabled, marker.hidden];
    const layout = [marker.parentElement.tagName, !!document.getElementById('selectedPage'),
                    !!document.querySelector('select[name=pageSelect]')];
    return {business: value, stamp: performance.timeOrigin,
            shape: [JSON.stringify(structure), JSON.stringify(layout)]};
} catch (_) { return value; }
""".replace("SELECTOR", json.dumps(READ_ONLY_PAGES[_CASE_POINT][0]))


def case_page_read(driver, script, *args):
    """Keep business data outside the observer. No second command or page navigation."""
    if (type(getattr(driver, "session_id", None)) is not str
            or os.getenv("SINPOSMART_OBSERVATION_OFF") == "1" or installed() is None):
        return driver.execute_script(script, *args)
    wrapped = "const value = (function(){" + script + "}).apply(null, arguments);" + _CASE_PROOF
    result = driver.execute_script(wrapped, *args)
    if not isinstance(result, dict) or set(result) != {"business", "stamp", "shape"}:
        return result
    try:
        import time
        from urllib.parse import urlsplit
        url = urlsplit(driver.service.service_url)
        stamp, shape = result["stamp"], result["shape"]
        if (url.scheme == "http" and url.port and url.netloc in {f"localhost:{url.port}", f"127.0.0.1:{url.port}"}
                and re.fullmatch("[a-fA-F0-9-]{16,64}", driver.session_id)
                and type(stamp) in (float, int) and stamp > 0 and isinstance(shape, list) and len(shape) == 2
                and all(type(s) is str and 0 < len(s) < 160 for s in shape)):
            _pages[_CASE_POINT] = (monotonic(), url.port, driver.session_id, stamp, None)
            _deferred[_CASE_POINT] = (int(time.time()), [sha256(s.encode()).hexdigest() for s in shape])
    except Exception:
        pass
    return result["business"]


class _PageReader:
    def __init__(self, page):
        self.page = page

    def execute_script(self, script, *args):
        # One fixed, read-only WebDriver command on a separate loopback socket.
        # Never call the owner's driver from another thread or change its timeouts.
        from http.client import HTTPConnection
        _, port, session, root, marker = self.page
        if script != _IDLE_SCRIPT:
            return None
        refs = [{"element-6066-11e4-a52e-4f735466cecf": s} for s in (root, marker)]
        pinned = _PINNED
        if marker is None:
            refs = [root]
            pinned = "if (performance.timeOrigin !== arguments[4]) return null;" + _IDLE_SCRIPT
        conn = HTTPConnection("127.0.0.1", port, timeout=.25)
        try:
            conn.request("POST", "/session/" + session + "/execute/sync",
                         json.dumps(dict(script=pinned, args=list(args)+refs)).encode(),
                         {"Content-Type": "application/json"})
            response = conn.getresponse()
            if response.status == 200:
                return json.loads(response.read(24576))["value"]
        finally:
            conn.close()


def background_cancel():
    global _epoch, _idle_since
    _epoch += 1
    _idle_since = None


def background_tick(identity, server, version, idle, send):
    """Schedule only after two verified idle pulses. Never block a heartbeat."""
    global _idle_since, _last_attempt
    try:
        now = monotonic()
        if (not server or sha256(identity.encode()).hexdigest() != _OWNER_PIN
                or not idle() or os.getenv("SINPOSMART_OBSERVATION_OFF") == "1"):
            background_cancel()
            return
        scope = (identity, server, version)
        if _idle_since is None or _idle_since[0] != scope or now - _idle_since[1] > 35:
            background_cancel()
            _idle_since = (scope, now)
            return
        previous = _idle_since[1]
        _idle_since = (scope, now)
        if now - previous < 3 or now - _last_attempt < 60 or not _flight.acquire(False):
            return
        try:
            from threading import Thread
            _last_attempt = now
            Thread(target=_background_once, args=(_epoch, server, version, idle, send),
                   daemon=True, name="site-readonly").start()
        except Exception:
            _flight.release()
    except Exception:
        background_cancel()


def _background_once(epoch, server, version, idle, send):
    import time
    started = monotonic()

    def valid():
        return epoch == _epoch and monotonic()-started < 4 and idle() and (
            os.getenv("SINPOSMART_OBSERVATION_OFF") != "1")

    try:
        if not valid():
            return
        path = _queue_path().with_suffix(".background.sqlite3")
        if not _pages and not _deferred and not path.is_file():
            return
        sampler = installed()
        if sampler is None or (Path(__file__).resolve().parent.parent / "VERSION.txt").read_text(
                "utf-8-sig").strip() != version:
            return
        revision = sampler.revision
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(path, timeout=.025)) as db:
            db.execute("CREATE TABLE IF NOT EXISTS samples(point PRIMARY KEY, revision, server, stamp, body)")
            rows = {r[0]: r[1:] for r in db.execute(
                "SELECT point,stamp,body FROM samples WHERE revision=? AND server=?", (revision, server))}
            now = int(time.time())
            item = None
            for point, (stamp, body) in sorted(rows.items(), key=lambda p: p[1][0]):
                if body and 0 <= now - stamp < 7200:
                    item = json.loads(body)
                    break
            if item is None:
                for point, page in list(_pages.items()):
                    if monotonic() - page[0] > 8*3600:
                        if _pages.get(point) is page:
                            _pages.pop(point, None)
                        continue
                    if point in rows and now - rows[point][0] < 7200:
                        continue
                    def snapshot():
                        if not valid() or _pages.get(point) is not page:
                            return {}
                        return dict(owner="sinposmart-duty-desk", session=True, enabled=True, idle=True,
                                    authenticated=True, queued=False, point=point)
                    result = IdleObserver().poll(_PageReader(page), snapshot)
                    if not result:
                        if valid() and _pages.get(point) is page:
                            _pages.pop(point, None)
                        continue
                    if not valid():
                        return
                    item = dict(result, source=_SOURCE, version=version, revision=revision,
                                server=server, observed=now, id=uuid4().hex)
                    with db:
                        db.execute("INSERT OR REPLACE INTO samples VALUES(?,?,?,?,?)",
                                   (point, revision, server, now, json.dumps(item)))
                    break
            if item is None and valid():
                cached = _deferred.get(_CASE_POINT)
                queued = rows.get("deferred:" + _CASE_POINT)
                live = rows.get(_CASE_POINT)
                if (cached and 0 <= now - cached[0] < 1800
                        and (not queued or now - queued[0] >= 7200)
                        and (not live or now - live[0] >= 7200)):
                    item = dict(realm="deferred", point=_CASE_POINT, pair=cached[1], source=_SOURCE,
                                version=version, revision=revision, server=server,
                                observed=cached[0], id=uuid4().hex)
                    with db:
                        db.execute("INSERT OR REPLACE INTO samples VALUES(?,?,?,?,?)",
                                   ("deferred:" + _CASE_POINT, revision, server, now, json.dumps(item)))
            if item and valid():
                ack = send(item)
                if (ack.get("ok") is True and ack.get("ack") == item["id"]
                        and ack.get("server", {}).get("instance_id") == server):
                    with db:
                        db.execute("UPDATE samples SET body=NULL WHERE point=? AND body=?",
                                   (("deferred:" if item["realm"] == "deferred" else "") + item["point"], json.dumps(item)))
    except Exception:
        pass
    finally:
        _flight.release()
