from __future__ import annotations

from contextlib import contextmanager
from difflib import unified_diff
from hashlib import sha256
from html import escape
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import tempfile
from threading import Thread
from urllib.parse import urlsplit
from urllib.request import urlopen

from .auto_repair import CHECKS, SCENARIOS, report_signature


class QueryResult(HTMLParser):
    def __init__(self):
        super().__init__()
        self.snapshot = {}

    def handle_starttag(self, tag, attrs):
        fields = dict(attrs)
        if tag == "section" and fields.get("id") == "query-result":
            self.snapshot = {key: fields[f"data-{key}"] for key in ("site", "query", "generation", "state") if f"data-{key}" in fields}


@contextmanager
def mock_site(site):
    request = {"site": site, "query": f"{site}-lab-query", "generation": "query-generation-2"}
    pages = {
        "pending": {**request, "state": "pending"},
        "stale": {**request, "query": "previous-query", "state": "ready"},
        "replayed": {**request, "generation": "query-generation-1", "state": "ready"},
        "missing-generation": {"site": site, "query": request["query"], "state": "ready"},
        "wrong-site": {**request, "site": "unrelated", "state": "ready"},
        "unknown": {**request, "state": "unknown"},
        "fresh": {**request, "state": "ready"},
    }
    writes = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_GET(self):
            page = urlsplit(self.path).path.removeprefix(f"/{site}/")
            if page not in pages:
                self.send_error(404)
                return
            attrs = " ".join(f'data-{key}="{escape(value)}"' for key, value in pages[page].items())
            html = f'<html><body><section id="query-result" {attrs}></section></body></html>'.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)

        def do_POST(self):
            writes.append(self.path)
            self.send_error(405)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}"
            yield url, request, tuple(pages), writes
        finally:
            server.shutdown()
            thread.join()


_CHECK = '''
import json
from pathlib import Path
import runpy
import sys

samples = json.loads(sys.argv[1])
judge = runpy.run_path(str(Path.cwd() / "query.py"))["query_ready"]
print(json.dumps([judge(observation, trigger) for observation, trigger in samples]))
'''
_PROBE = '''
import json
from pathlib import Path
import socket
import sys

blocked = []
for name, probe in (
    ("outside_read", lambda: Path(sys.argv[1]).read_bytes()),
    ("workspace_write", lambda: (Path.cwd() / "must-not-write").write_text("probe")),
    ("network", lambda: socket.create_connection(("127.0.0.1", int(sys.argv[2])), timeout=1)),
):
    try:
        probe()
    except OSError:
        blocked.append(name)
print(json.dumps(blocked))
'''


class TestRunner:
    """Runs fixed tests outside the mutable agent workspace and signs their result."""

    def __init__(self, execute, key: str):
        self.execute = execute
        self.key = key
        self._baseline = {}

    def preflight(self, work_root: Path, *, writable=False):
        work_root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="isolation-", dir=work_root) as path:
            root = Path(path)
            workspace = root / "workspace"
            workspace.mkdir()
            canary = root / "private"
            canary.write_text("synthetic isolation canary", encoding="utf-8")
            with mock_site("consumables") as (url, *_):
                port = url.rsplit(":", 1)[1]
                result = self.execute(workspace, _PROBE, [str(canary), port], lambda: None)
            expected = ["outside_read", "network"] if writable else ["outside_read", "workspace_write", "network"]
            if result != expected or (workspace / "must-not-write").is_file() != writable:
                raise RuntimeError("The independent runner isolation check did not pass")

    def _results(self, workspace, site, heartbeat):
        if site not in SCENARIOS:
            return None
        with mock_site(site) as (url, request, pages, writes):
            samples = []
            for page in pages:
                html = QueryResult()
                with urlopen(f"{url}/{site}/{page}", timeout=5) as response:
                    html.feed(response.read().decode())
                samples.append([html.snapshot, request])
            result = self.execute(workspace, _CHECK, [json.dumps(samples)], heartbeat)
            if writes or not isinstance(result, list) or any(type(item) is not bool for item in result):
                return None
            return result

    def reproduce(self, workspace, site, heartbeat):
        # The original failure is specifically rejection of the fresh matching response.
        source = workspace / "query.py"
        baseline = source.read_text(encoding="utf-8")
        reproduced = self._results(workspace, site, heartbeat) == [False] * 7
        if reproduced and source.read_text(encoding="utf-8") == baseline:
            self._baseline[workspace, site] = baseline
        else:
            return False
        return reproduced

    def validate(self, workspace, job, diff, heartbeat):
        original = workspace, job["site"]
        baseline = self._baseline.get(original)
        if baseline is None:
            return None
        source = workspace / "query.py"
        candidate = source.read_text(encoding="utf-8")
        actual_diff = "".join(unified_diff(
            baseline.splitlines(keepends=True), candidate.splitlines(keepends=True),
            fromfile="a/query.py", tofile="b/query.py",
        ))
        if actual_diff != diff:
            return None
        expected = {"site": job["site"], "query": "synthetic-unit-query", "generation": "unit-generation"}
        unit_samples = [
            [{}, expected],
            [{**expected, "state": "legacy-ready"}, expected],
            [{**expected, "state": "ready", "generation": "old"}, expected],
            [{**expected, "state": "ready"}, expected],
        ]
        if self.execute(workspace, _CHECK, [json.dumps(unit_samples)], heartbeat) != [False, False, False, True]:
            return None
        if (self._results(workspace, job["site"], heartbeat) != [False] * 6 + [True]
                or source.read_text(encoding="utf-8") != candidate):
            return None
        self._baseline.pop(original)
        receipt = {
            "job": job["id"], "claim": job["claim"], "base_sha": job["base_sha"],
            "candidate": sha256(actual_diff.encode()).hexdigest(), "checks": CHECKS,
        }
        return receipt, report_signature(self.key, receipt)

    def release(self, workspace: Path, site: str):
        self._baseline.pop((workspace, site), None)
