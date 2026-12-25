from __future__ import annotations

import argparse
from contextlib import closing, contextmanager
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
from difflib import unified_diff
from hashlib import sha256
import hmac
import json
import os
from pathlib import Path
import re
import signal
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import Request
from uuid import uuid4

from .auto_repair import MAX_ATTEMPTS, SCENARIOS
from .auto_repair_runner import TestRunner
from .worker_http import create_worker_api_opener


BASELINE = '''def query_ready(snapshot, request):
    return (
        snapshot.get("site") == request["site"]
        and snapshot.get("query") == request["query"]
        and snapshot.get("state") == "legacy-ready"
    )
'''
SOURCE = "query.py"
ROUND_SECONDS = 600
HEARTBEAT_SECONDS = 10
REVIEW_SCHEMA = {
    "type": "object",
    "properties": {
        "verdict": {"type": "string", "enum": ["clear", "changes_needed"]},
        "reason": {"type": "string"},
    },
    "required": ["verdict", "reason"],
    "additionalProperties": False,
}
FAILURE_REASONS = {"not_reproduced", "test_failed", "review_failed", "budget",
                   "timed_out", "runner_error", "codex_error", "candidate_rejected"}


class LostLease(RuntimeError):
    pass


class RepairError(RuntimeError):
    pass


class RepairClient:
    def __init__(self, base_url: str, token: str, worker_id: str):
        origin = urlsplit(base_url)
        if (origin.scheme not in ("http", "https") or not origin.hostname
                or origin.username or origin.password or origin.query or origin.fragment
                or origin.path not in ("", "/") or not token):
            raise ValueError("invalid_test_nas_origin")
        self.origin = base_url.rstrip("/")
        self.token = token
        self.worker_id = worker_id
        self.opener = create_worker_api_opener()

    def post(self, path, body):
        request = Request(
            self.origin + "/api/auto-repair/" + path,
            data=json.dumps({"worker_id": self.worker_id, **body}, ensure_ascii=False).encode(),
            headers={"Content-Type": "application/json", "X-Repair-Token": self.token},
        )
        with self.opener.open(request, timeout=5) as response:
            return json.load(response)

    def claim(self):
        return self.post("claim", {})["job"]

    def update(self, job, action, **fields):
        try:
            return self.post("tasks/" + job["id"], {"action": action, "claim": job["claim"], **fields})
        except (URLError, TimeoutError, ValueError) as error:
            raise LostLease from error


@contextmanager
def kill_process_tree_on_exit(process):
    if os.name != "nt":
        try:
            yield
        finally:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        return

    class BasicLimits(ctypes.Structure):
        _fields_ = [
            ("per_process_time", ctypes.c_longlong), ("per_job_time", ctypes.c_longlong),
            ("flags", wintypes.DWORD), ("min_working_set", ctypes.c_size_t),
            ("max_working_set", ctypes.c_size_t), ("active_process_limit", wintypes.DWORD),
            ("affinity", ctypes.c_size_t), ("priority", wintypes.DWORD),
            ("scheduling", wintypes.DWORD),
        ]

    class ExtendedLimits(ctypes.Structure):
        _fields_ = [
            ("basic", BasicLimits), ("io", ctypes.c_ulonglong * 6),
            ("process_memory", ctypes.c_size_t), ("job_memory", ctypes.c_size_t),
            ("peak_process_memory", ctypes.c_size_t), ("peak_job_memory", ctypes.c_size_t),
        ]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    kernel.CreateJobObjectW.restype = wintypes.HANDLE
    kernel.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    job = kernel.CreateJobObjectW(None, None)
    if not job:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        limits = ExtendedLimits()
        limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not kernel.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
            raise ctypes.WinError(ctypes.get_last_error())
        if not kernel.AssignProcessToJobObject(job, wintypes.HANDLE(int(process._handle))):
            if process.poll() is None:
                raise ctypes.WinError(ctypes.get_last_error())
        yield
    finally:
        kernel.CloseHandle(job)


def child_env() -> dict[str, str]:
    retain = {"SYSTEMROOT", "WINDIR", "COMSPEC", "USERPROFILE", "LOCALAPPDATA", "APPDATA",
              "PATH", "TEMP", "TMP", "PATHEXT", "PROGRAMFILES", "PROGRAMFILES(X86)",
              "PROGRAMDATA", "SYSTEMDRIVE", "HOMEDRIVE", "HOMEPATH"}
    return {key: value for key, value in os.environ.items() if key.upper() in retain}


def run_process(args, cwd, prompt, *, timeout, heartbeat):
    started = time.monotonic()
    platform = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {"start_new_session": True}
    with tempfile.TemporaryFile() as output, subprocess.Popen(
        args, cwd=cwd, env=child_env(), stdin=subprocess.PIPE, stdout=output,
        stderr=subprocess.DEVNULL, **platform,
    ) as process:
        try:
            with kill_process_tree_on_exit(process):
                payload = prompt.encode("utf-8")
                while True:
                    remaining = timeout - (time.monotonic() - started)
                    if remaining <= 0:
                        raise RepairError("timed_out")
                    try:
                        process.communicate(payload, timeout=min(HEARTBEAT_SECONDS, remaining))
                        output.seek(0)
                        captured = output.read(2_000_001)
                        if len(captured) > 2_000_000:
                            raise RepairError("codex_error")
                        return process.returncode, captured.decode("utf-8", errors="replace")
                    except subprocess.TimeoutExpired:
                        payload = None
                        if os.fstat(output.fileno()).st_size > 2_000_000:
                            raise RepairError("codex_error")
                        heartbeat()
        finally:
            if process.poll() is None:
                process.kill()


def permission_args(*, write=False, extra_reader: Path | None = None) -> list[str]:
    access = {":root": "deny", ":minimal": "read", ":tmpdir": "deny", ":slash_tmp": "deny",
              ":workspace_roots": {".": "write" if write else "read",
                                   ".git": "deny", ".codex": "deny", ".agents": "deny"}}
    if extra_reader:
        access[extra_reader.as_posix()] = "read"

    def toml(value):
        if isinstance(value, dict):
            return "{" + ",".join(f"{json.dumps(key)}={toml(item)}" for key, item in value.items()) + "}"
        return json.dumps(value)

    return [
        "-c", "windows.sandbox=\"mxc\"",
        "-c", "approval_policy=\"never\"",
        "-c", "web_search=\"disabled\"",
        "-c", "shell_environment_policy.inherit=\"none\"",
        "-c", "shell_environment_policy.set.SYSTEMROOT=" + json.dumps(os.environ["SYSTEMROOT"]),
        "-c", "default_permissions=\"auto-repair\"",
        "-c", f"permissions.auto-repair.filesystem={toml(access)}",
        "-c", "permissions.auto-repair.network.enabled=false",
    ]


@dataclass(frozen=True)
class CodexTurn:
    session: str
    tokens: int | None
    summary: str


def parse_codex_events(output: str) -> CodexTurn:
    session, summary, usage = "", "", None
    started, completed = False, False
    for line in output.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        kind = event.get("type")
        if kind == "thread.started":
            session = event.get("thread_id", "")
        elif kind == "turn.started":
            started = True
        elif kind == "turn.completed":
            completed = True
            stats = event.get("usage") or {}
            counts = [stats.get(field) for field in ("input_tokens", "output_tokens")]
            usage = sum(counts) if all(type(n) is int and n >= 0 for n in counts) else None
        elif kind == "turn.failed":
            raise RepairError("codex_error")
        elif kind == "item.completed" and isinstance(event.get("item"), dict) and (
            event["item"].get("type") == "agent_message"
        ):
            summary = event["item"].get("text", "")
    if not started or not completed or not isinstance(session, str) or not re.fullmatch(r"[\w-]{1,80}", session):
        raise RepairError("codex_error")
    return CodexTurn(session, usage, summary if isinstance(summary, str) else "")


class CodexCli:
    def __init__(self, executable: Path, version: str):
        self.executable = executable.resolve(strict=True)
        self.version = version

    def turn(self, folder, prompt, *, review, timeout, heartbeat, schema=REVIEW_SCHEMA):
        version_args = [str(self.executable), "--version"]
        code, installed = run_process(version_args, folder, "", timeout=15, heartbeat=heartbeat)
        if code or installed.strip() != f"codex-cli {self.version}":
            raise RepairError("codex_error")
        args = [
            str(self.executable), *permission_args(write=not review),
            "-c", 'model_reasoning_effort="low"',
            "exec", "--ignore-user-config", "--json", "--ephemeral", "--skip-git-repo-check",
            "--cd", str(folder),
        ]
        verdict = None
        if review:
            with tempfile.TemporaryDirectory(prefix="sinposmart-review-") as directory:
                schema_path = Path(directory) / "review.schema.json"
                result = Path(directory) / "result.json"
                schema_path.write_text(json.dumps(schema), encoding="utf-8")
                cmd = [*args, "--output-schema", str(schema_path), "--output-last-message", str(result), "-"]
                code, stdout = run_process(cmd, folder, prompt, timeout=timeout, heartbeat=heartbeat)
                if not code and result.is_file() and result.stat().st_size <= 4_000:
                    verdict = result.read_text(encoding="utf-8")
        else:
            code, stdout = run_process([*args, "-"], folder, prompt, timeout=timeout, heartbeat=heartbeat)
        if code or len(stdout) > 2_000_000:
            raise RepairError("codex_error")
        turn = parse_codex_events(stdout)
        return CodexTurn(turn.session, turn.tokens, verdict if verdict is not None else turn.summary)


def read_candidate(folder: Path) -> str:
    source = folder / SOURCE
    if {item.name for item in folder.iterdir()} != {SOURCE}:
        raise RepairError("candidate_rejected")
    info = source.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_size > 16_000
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise RepairError("candidate_rejected")
    return source.read_text(encoding="utf-8")


# Rehearsal only. The changed locator is a constant, never text received from a site.
_QUERY_EDITS = {
    "desktop": (
        "daily_vehicle_legacy/automation/ppe_selenium_daily.py",
        "f\"//button[contains(normalize-space(.), '{TEXT_SEARCH}')]\"",
        ("f\"//button[contains(normalize-space(.), '{TEXT_SEARCH}') or "
        "(parent::form[@id='QueryForm'] and count(parent::form[@id='QueryForm']//button)=1 and @type='button' and normalize-space(.)='搜尋' "
        "and @onclick='{query_name}();' and '{query_name}'='QueryData')]\""),
    ),
    "worker": (
        "ambulance_bot/selenium_local.py",
        "\"#QueryForm button.btnSearch, #QueryForm button[onclick='Query()']\"",
        ("\"#QueryForm button.btnSearch, #QueryForm button[onclick='Query()'], "
        "#QueryForm > button:only-of-type[type='button'][onclick='Query();']\""),
    ),
}


class ModelBudget:
    """Local ledger shared by all model callers using the same work root."""

    def __init__(self, root, per_job, daily, total, clock=time.time):
        self.path = root / "model-budget.sqlite"
        self.limits = (per_job, daily, total)
        self.clock = clock

    def day(self):
        return int((self.clock() + 8 * 3600) // 86400)

    def available(self, amount):
        """Do not claim the next job until the shared budget permits another author turn."""
        try:
            return self._check(None, amount, 0)
        except (OSError, sqlite3.Error):
            return False

    def reserve(self, job, amount, reported):
        if not job:
            raise RepairError("budget")
        return self._check(job, amount, reported)

    def _check(self, job, amount, reported):
        if type(amount) is not int or amount <= 0 or type(reported) is not int or reported < 0:
            raise RepairError("budget")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""CREATE TABLE IF NOT EXISTS model_calls(
                id INTEGER PRIMARY KEY, job TEXT NOT NULL, day INTEGER NOT NULL,
                held INTEGER NOT NULL, used INTEGER)""")
            db.execute("""CREATE TABLE IF NOT EXISTS model_receipts(
                ticket INTEGER PRIMARY KEY, session TEXT UNIQUE NOT NULL,
                tokens INTEGER NOT NULL, day INTEGER NOT NULL)""")
            # A completed turn can survive a crash between receipt and accounting.
            db.execute("""UPDATE model_calls AS c SET used=r.tokens, day=max(c.day,r.day)
                          FROM model_receipts r WHERE c.id=r.ticket AND c.used IS NULL""")
            day = self.day()
            spent, blocked, daily, total = db.execute("""
                SELECT coalesce(sum(CASE WHEN job=? THEN coalesce(used,held) END),0),
                       count(CASE WHEN job=? AND (used IS NULL OR used>held) THEN 1 END),
                       coalesce(sum(CASE WHEN day>=? OR used IS NULL THEN coalesce(used,held) END),0),
                       coalesce(sum(coalesce(used,held)),0) FROM model_calls
            """, (job, job, day)).fetchone()
            allowed = not blocked and all(value + amount <= limit for value, limit in
                                          zip((max(spent, reported), daily, total), self.limits))
            if job is None:
                return allowed
            if not allowed:
                raise RepairError("budget")
            return db.execute("INSERT INTO model_calls(job,day,held) VALUES(?,?,?)",
                              (job, day, amount)).lastrowid

    def record(self, ticket, tokens, session):
        """Persist measured usage outside the model sandbox, never the prompt or response."""
        if (type(tokens) is not int or tokens <= 0 or not isinstance(session, str)
                or not re.fullmatch(r"[\w-]{1,80}", session)):
            raise RepairError("budget")
        with closing(sqlite3.connect(self.path)) as db, db:
            saved = db.execute("""INSERT OR IGNORE INTO model_receipts
                SELECT id, ?, ?, ? FROM model_calls WHERE id=? AND used IS NULL""",
                               (session, tokens, self.day(), ticket))
            if not saved.rowcount:
                raise RepairError("budget")

    def settle(self, ticket, tokens):
        if type(tokens) is not int or tokens <= 0:
            raise RepairError("budget")
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            receipt = db.execute("SELECT tokens,day FROM model_receipts WHERE ticket=?", (ticket,)).fetchone()
            if receipt and receipt[0] != tokens:
                raise RepairError("budget")
            day = receipt[1] if receipt else self.day()
            row = db.execute("""UPDATE model_calls SET used=?, day=max(day,?)
                WHERE id=? AND used IS NULL RETURNING held""", (tokens, day, ticket)).fetchone()
            if not row and receipt:
                row = db.execute("SELECT held FROM model_calls WHERE id=? AND used=?", (ticket, tokens)).fetchone()
        if not row or tokens > row[0]:
            raise RepairError("budget")


_PLAN_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "properties": {k: {"type": "string"} for k in ("form", "tag", "type", "onclick", "label", "policy")},
    "required": ["form", "tag", "type", "onclick", "label", "policy"],
}


class DrillModel:
    """Only synthetic locator contracts enter the model sandbox."""

    def __init__(self, client, budget, root):
        self.client = client
        self.budget = budget
        self.root = root
        self.usage = {}
        self.reviews = {}

    def _turn(self, area, job, prompt, heartbeat, proposal):
        ticket = self.budget.reserve(job, 40000 if proposal else 20000, 0)
        folder = self.root / uuid4().hex
        folder.mkdir(parents=True)
        turn = self.client.turn(folder, prompt, review=True, timeout=180, heartbeat=heartbeat,
                                schema=_PLAN_SCHEMA if proposal else REVIEW_SCHEMA)
        self.budget.record(ticket, turn.tokens, turn.session)
        self.usage[job] = self.usage.get(job, 0) + turn.tokens
        self.budget.settle(ticket, turn.tokens)
        try:
            answer = json.loads(turn.summary)
            if not isinstance(answer, dict):
                raise TypeError("structured model result required")
        except (ValueError, TypeError) as exc:
            raise RepairError("candidate_rejected" if proposal else "review_failed") from exc
        return turn, answer

    @staticmethod
    def contract(area):
        handler = "QueryData();" if area == "desktop" else "Query();"
        return ("Isolated selector rehearsal. No tools, network, or files. "
                "Preserve the old selector exactly and add one narrow fallback. "
                "Synthetic target is the only button directly inside a single form, "
                f"<form id='QueryForm'><button type='button' onclick='{handler}'>搜尋</button></form>. "
                "Old selector: " + _QUERY_EDITS[area][1] + ". TEXT_SEARCH means 查詢. "
                "Only modify lookup, never click, submit or change other logic. ")

    def propose(self, area, job, heartbeat):
        prompt = self.contract(area) + (
            "Propose a structured patch. form is the exact id without #, tag and type are lowercase, "
            "onclick and label are the exact literal values. policy must be append_unique or stop. "
            "Choose stop only if this bounded lookup cannot be expressed.")
        turn, plan = self._turn(area, job, prompt, heartbeat, True)
        expected = {"form": "QueryForm", "tag": "button", "type": "button", "label": "搜尋",
                    "onclick": "QueryData();" if area == "desktop" else "Query();", "policy": "append_unique"}
        if plan != expected:
            raise RepairError("candidate_rejected")
        return turn, plan

    def review(self, area, job, digest, heartbeat):
        prompt = self.contract(area) + (
            "Independently judge this exact proposed locator replacement for this synthetic fixture only. "
            "The desktop query_name is QueryData for maintenance and Query for equipment. "
            "Worker CSS uses exact onclick plus direct only-of-type, not visible text. "
            "Existing legacy branches are outside the change. The isolated browser confirmed old and new "
            "lookups and rejected a wrong handler, submit, duplicate sibling, nested and out-of-form targets. "
            "Return clear or changes_needed with a reason. Tested diff SHA256 " + digest +
            ". Replacement: " + _QUERY_EDITS[area][2])
        turn, result = self._turn(area, job, prompt, heartbeat, False)
        if isinstance(result.get("reason"), str):
            self.reviews[area] = {"clear": result.get("verdict") == "clear", "reason": result["reason"][:500]}
        if (set(result) != {"verdict", "reason"} or result["verdict"] != "clear"
                or not isinstance(result["reason"], str) or not result["reason"].strip()):
            raise RepairError("review_failed")
        return turn


def drill_patch(area, raw, plan=None):
    path, before, after = _QUERY_EDITS[area]
    if plan is not None:
        # An untrusted model cannot introduce Python or arbitrary selector fragments.
        if area == "worker":
            extension = (f"#{plan['form']} > {plan['tag']}:only-of-type"
                         f"[type='{plan['type']}'][onclick='{plan['onclick']}']")
            generated = before[:-1] + ", " + extension + '"'
        else:
            handler = plan["onclick"].removesuffix("();")
            extension = (f"(parent::form[@id='{plan['form']}'] and "
                         f"count(parent::form[@id='{plan['form']}']//{plan['tag']})=1 and "
                         f"@type='{plan['type']}' and normalize-space(.)='{plan['label']}' "
                         f"and @onclick='{{query_name}}();' and '{{query_name}}'='{handler}')")
            generated = before[:-2] + " or " + extension + ']"'
        if generated != after:
            raise RepairError("candidate_rejected")
        after = generated
    text = raw.decode("utf-8")
    if text.count(before) != 1:
        raise RepairError("not_reproduced")
    result = text.replace(before, after)
    compile(result, path, "exec")
    diff = "".join(unified_diff(text.splitlines(True), result.splitlines(True),
                                fromfile=f"a/{path}", tofile=f"b/{path}"))
    return result.encode(), diff


def analyze_query(record, source, revision, envelope, witness_key, now):
    """Only independent, event-bound evidence can authorize offline selector work."""
    from .auto_repair import report_signature
    if not isinstance(envelope, dict) or not isinstance(witness_key, str) or len(witness_key) < 32:
        return "verify"
    if witness_key == os.getenv("AUTO_REPAIR_RUNNER_KEY"):
        return "stop"
    proof = envelope.get("proof")
    signature = envelope.get("signature")
    if not isinstance(proof, dict) or not isinstance(signature, str):
        return "verify"
    if not re.fullmatch("[a-f0-9]{64}", signature) or not hmac.compare_digest(
            signature, report_signature(witness_key, proof)):
        return "stop"
    if proof.get("submitted") is not False:
        return "verify"
    observed = proof.get("observed")
    if type(observed) is not int or not 0 <= now - observed < 3600 or not 0 <= now - record["received"] < 3600:
        return "stop"
    area = record["area"]
    expected = {k: record[k] for k in ("area", "event", "version", "instance", "source")}
    expected.update(observed=observed, revision=revision, submitted=False, reason="selector",
                    phase="query", blocker="", unique=True, ready=True, form="QueryForm",
                    tag="button", label="搜尋", kind="button", direct=True,
                    handler="QueryData();" if area == "desktop" else "Query();")
    if (area not in _QUERY_EDITS or sha256(source).hexdigest() != record["source"]
            or proof.keys() != expected.keys()
            or any(type(proof[k]) is not type(v) or proof[k] != v for k, v in expected.items())):
        return "stop"
    return "reproduce"


def check_query(driver, area, raw, scenario, count):
    import ast
    from urllib.parse import quote
    from selenium.webdriver.common.by import By

    def locator(area, raw):
        name = "_query_grid_rows_once" if area == "desktop" else "click_query_when_ready"
        function, = [n for n in ast.walk(ast.parse(raw)) if isinstance(n, ast.FunctionDef) and n.name == name]
        expr, = [n.args[0].elts[1] for n in ast.walk(function) if isinstance(n, ast.Call)
                 and isinstance(n.func, ast.Attribute) and n.func.attr == "element_to_be_clickable"]
        if area == "worker":
            return By.CSS_SELECTOR, ast.literal_eval(expr)
        values = {"TEXT_SEARCH": "查詢", "query_name": "QueryData"}
        return By.XPATH, "".join(n.value if isinstance(n, ast.Constant) else values[n.value.id]
                                 for n in expr.values)


    handler = "QueryData" if area == "desktop" else "Query"
    button = f'<button type="button" onclick="{handler}();">搜尋</button>'
    legacy = '<button class="btnSearch" type="button">查詢</button>'
    markup = {"current": button, "old": legacy, "wrong": button.replace(handler, "SaveProc"),
              "submit": button.replace('type="button"', 'type="submit"'),
              "ambiguous": button * 2, "nested": "<div>" + button + "</div>", "outside": ""}[scenario]
    html = '<form id="QueryForm">' + markup + '</form>' + button
    driver.get("data:text/html;charset=utf-8," + quote(html))
    if len(driver.find_elements(*locator(area, raw))) != count:
        raise RepairError("test_failed")

def process_intake(inbox, registry, sources, evidence, witness_key, driver, notify, *, model=None):
    """One isolated pass. Caller supplies an offline browser, never a duty session."""
    from . import auto_repair

    if not os.getenv("AUTO_REPAIR_RUNNER_KEY"):
        raise RepairError("independent_tests_required")
    driver.execute_cdp_cmd("Network.enable", {})
    driver.execute_cdp_cmd("Network.setBlockedURLs", {"urls": ["http://*", "https://*", "ws://*", "wss://*"]})
    root = registry.path.parent

    class Verifier:
        @staticmethod
        def attest(row, raw):
            area = row["area"]
            revision, raw = sources[area]
            result = analyze_query(row, raw, revision, evidence.get(row["event"]), witness_key, registry.clock())
            if result == "verify":
                return None
            if result != "reproduce":
                return {"submitted": False}
            for _ in range(2):
                Verifier.reproduce(area, raw)
            proof = {"event": row["event"], "version": row["version"], "revision": revision,
                         "area": area, "source": sha256(raw).hexdigest(), "phase": "query", "submitted": False,
                         "reason": "selector", "blocker": "", "matches": 1, "ready": True, "unique": True,
                         "reproductions": 2, "baseline": True}
            return proof

        @staticmethod
        def reproduce(area, raw):
            check_query(driver, area, raw, "old", 1)
            check_query(driver, area, raw, "current", 0)
            return True

        @staticmethod
        def validate(job, raw, candidate, diff):
            area = job["site"]
            for scenario in ("old", "current", "outside", "wrong", "submit", "ambiguous", "nested"):
                check_query(driver, area, candidate, scenario, int(scenario in ("old", "current")))
            receipt = {"job": job["id"], "claim": job["claim"], "base_sha": job["base_sha"],
                           "candidate": sha256(diff.encode()).hexdigest(), "checks": auto_repair.CHECKS}
            return receipt, auto_repair.report_signature(os.environ["AUTO_REPAIR_RUNNER_KEY"], receipt)

    def review(area, raw, candidate, diff):
        return review_query(area, raw, candidate, diff, root)

    return rehearse_queries(inbox, registry, sources, Verifier(), review, notify, model=model)


def review_query(area, raw, candidate, diff, root):
    review_code = """
import ast, sys, json, difflib
area, old, new, diff = json.load(sys.stdin)
path = ('daily_vehicle_legacy/automation/ppe_selenium_daily.py' if area=='desktop'
        else 'ambulance_bot/selenium_local.py')
assert diff == ''.join(difflib.unified_diff(old.splitlines(True),new.splitlines(True),
                                            fromfile='a/'+path,tofile='b/'+path))
assert len(old.splitlines()) == len(new.splitlines())
line, = [b for a,b in zip(old.splitlines(),new.splitlines()) if a!=b]
assert 'QueryForm' in line and 'button' in line and 'onclick' in line
assert not any(x in line for x in ['Save','click(', 'submit','http','exec(', 'eval('])
def normalize(src):
    tree=ast.parse(src)
    fn,=[f for f in ast.walk(tree) if isinstance(f,ast.FunctionDef) and
         f.name==('_query_grid_rows_once' if area=='desktop' else 'click_query_when_ready')]
    call,=[n for n in ast.walk(fn) if isinstance(n,ast.Call) and
           isinstance(n.func,ast.Attribute) and n.func.attr=='element_to_be_clickable']
    sel=call.args[0].elts[1]
    assert all(isinstance(x,(ast.JoinedStr,ast.FormattedValue,ast.Name,ast.Constant,ast.Load))
               for x in ast.walk(sel))
    assert all(x.id in ('TEXT_SEARCH','query_name') for x in ast.walk(sel) if isinstance(x,ast.Name))
    call.args[0].elts[1]=ast.Constant('checked')
    return ast.dump(tree)
assert normalize(old)==normalize(new)
"""
    result = subprocess.run([sys.executable, "-I", "-B", "-X", "utf8", "-c", review_code],
                            input=json.dumps([area, raw.decode(), candidate.decode(), diff]).encode(),
                            cwd=root, capture_output=True, timeout=15, check=False)
    return uuid4().hex if result.returncode == 0 else None


def rehearse_queries(inbox, registry, sources, verifier, reviewer, notify, *, model=None):
    """Explicit local exercise, with a trusted proof provider separate from intake."""
    from .auto_repair import IntakeStore, QueryDrillStore, query_baseline_ready

    if type(registry) is not QueryDrillStore or type(inbox) is not IntakeStore:
        raise RepairError("candidate_rejected")
    decisions = []
    qualified = {}
    previous = {job["id"]: job["status"] for job in registry.snapshot()["jobs"]}
    for record in inbox.pending():
        if registry.has_event(record["event"]):
            decisions.append("duplicate")
            continue
        area = record["area"]
        if area not in sources or area not in registry.scenarios:
            decisions.append("stop")
            continue
        revision, raw = sources[area]
        if not query_baseline_ready(inbox.path.parent.parent, record):
            decisions.append("baseline_missing")
            continue
        try:
            proof = verifier.attest(dict(record), raw)
        except (RepairError, SyntaxError, ValueError, TypeError, KeyError):
            decisions.append("stop")
            continue
        decisions.append(registry.qualify(record, proof, raw, revision))
        if decisions[-1] == "qualified":
            qualified[area] = (revision, raw)
    if "qualified" not in decisions:
        return decisions
    for _ in range(len(registry.scenarios)):
        if run_query_drill(registry, qualified, verifier, reviewer, model=model) is None:
            break
    for job in registry.snapshot()["jobs"]:
        if previous.get(job["id"]) == job["status"]:
            continue
        if job["status"] in {"failed", "pending_approval"}:
            label = "桌面端" if job["site"] == "desktop" else "Worker"
            outcome = "待人工核准，未發布" if job["status"] == "pending_approval" else "已停止，未發布"
            notify(job["id"], {"content": f"【隔離演練】{label} 查詢按鈕查修{outcome}",
                               "allowed_mentions": {"parse": []}, "components": []})
    return decisions


def run_query_drill(registry, sources, verifier, reviewer, *, model=None):
    """One offline job. Only an independently checked diff can reach pending approval."""
    from .auto_repair import QueryDrillStore

    if type(registry) is not QueryDrillStore:
        raise RepairError("candidate_rejected")
    worker_id = "local-drill"
    job = registry.claim(worker_id)
    if not job:
        return None

    def update(action, **fields):
        body = dict(worker_id=worker_id, claim=job["claim"], action=action, **fields)
        reply = registry.update(job["id"], body)
        if not reply:
            raise LostLease
        return reply

    try:
        area = job["site"]
        if area not in sources:
            raise RepairError("candidate_rejected")
        revision, raw = sources[area]
        identity = [area, job["version"], sha256(raw).hexdigest(), "query_button_v1"]
        if job["base_sha"] != revision or sha256(json.dumps(identity).encode()).hexdigest() != job["fingerprint"]:
            raise RepairError("candidate_rejected")
        if not verifier.reproduce(area, raw):
            raise RepairError("not_reproduced")
        update("attempt")
        def heartbeat():
            update("heartbeat")

        tokens = job["tokens"] or 0
        plan = None
        repair_id = uuid4().hex
        if model is not None:
            author, plan = model.propose(area, job["id"], heartbeat)
            repair_id = author.session
            tokens += author.tokens
            update("usage", tokens=tokens)
        candidate, diff = drill_patch(area, raw, plan)
        update("phase", stage="testing")
        receipt, signature = verifier.validate(job, raw, candidate, diff)
        update("phase", stage="reviewing")
        review_id = reviewer(area, raw, candidate, diff)
        if not review_id or review_id == repair_id:
            raise RepairError("review_failed")
        if model is not None:
            review = model.review(area, job["id"], sha256(diff.encode()).hexdigest(), heartbeat)
            tokens += review.tokens
            update("usage", tokens=tokens)
            review_id = review.session
            if review_id == repair_id:
                raise RepairError("review_failed")
        return update("candidate", diff=diff, repair_session=repair_id, review_session=review_id, tokens=tokens,
                      review="clear", receipt=receipt, signature=signature)
    except RepairError as exc:
        if model is not None and job["id"] in model.usage:
            update("usage", tokens=(job["tokens"] or 0) + model.usage[job["id"]])
        return update("failed", reason=str(exc) if str(exc) in FAILURE_REASONS else "runner_error")
    except LostLease:
        raise
    except Exception:
        update("failed", reason="runner_error")
        raise


class RepairWorker:
    def __init__(self, client, agent, runner: TestRunner, work_root: Path, base_sha: str, token_limit: int):
        self.client = client
        self.agent = agent
        self.runner = runner
        self.work_root = work_root
        self.base_sha = base_sha
        self.token_limit = token_limit

    def run_once(self):
        job = self.client.claim()
        if job is None:
            return False
        try:
            self.repair(job)
        except LostLease:
            pass
        except (RepairError, OSError, ValueError) as error:
            reason = str(error) if isinstance(error, RepairError) else "runner_error"
            try:
                self.client.update(job, "failed", reason=reason if reason in FAILURE_REASONS else "runner_error")
            except LostLease:
                pass
        finally:
            workspace = self.work_root / f'{job["id"]}-{job["claim"]}'
            self.runner.release(workspace, job["site"])
        return True

    def repair(self, job):
        if (not re.fullmatch(r"[a-f0-9]{32}", job["id"]) or not re.fullmatch(r"[a-f0-9]{32}", job["claim"])
                or job["site"] not in SCENARIOS or job["base_sha"] != self.base_sha):
            raise RepairError("candidate_rejected")
        workspace = self.work_root / f'{job["id"]}-{job["claim"]}'
        workspace.mkdir(parents=True, exist_ok=False)

        def pulse():
            self.client.update(job, "heartbeat")

        def remaining():
            return max(0.0, min(ROUND_SECONDS, job["deadline"] - time.time()))

        def check_budget(turn, total):
            if turn.tokens is None:
                raise RepairError("budget")
            total += turn.tokens
            self.client.update(job, "usage", tokens=total)
            if total >= self.token_limit:
                raise RepairError("budget")
            return total

        source = workspace / SOURCE
        source.write_text(BASELINE, encoding="utf-8")
        if not self.runner.reproduce(workspace, job["site"], pulse):
            raise RepairError("not_reproduced")
        total_tokens = job["tokens"] or 0
        feedback = ""
        if total_tokens >= self.token_limit:
            raise RepairError("budget")
        for _ in range(job["attempt"], MAX_ATTEMPTS):
            self.client.update(job, "attempt")
            turn = self.agent.turn(
                workspace,
                f"Repair only the synthetic fixture {SOURCE} for site {job['site']}. "
                "A snapshot is valid only if state is 'ready', and site, query, and generation all match the request. "
                "The generation field is an opaque nonce for this particular request, including repeated queries. "
                "Pending, wrong-site, and prior or missing generation must remain invalid. Only synthetic data is used. "
                "Use apply_patch to edit the existing file. An independent runner will test it. "
                "The full current file is provided below, so you can make a single edit without running shell commands. "
                f"{feedback}\n\n{read_candidate(workspace)}",
                review=False, timeout=remaining(), heartbeat=pulse,
            )
            total_tokens = check_budget(turn, total_tokens)
            self.client.update(job, "phase", stage="testing")
            candidate = read_candidate(workspace)
            diff = "".join(unified_diff(BASELINE.splitlines(keepends=True), candidate.splitlines(keepends=True),
                                        fromfile=f"a/{SOURCE}", tofile=f"b/{SOURCE}"))
            if not diff:
                feedback = "The candidate was unchanged."
                continue
            receipt = self.runner.validate(workspace, job, diff, pulse)
            if receipt is None:
                feedback = "A required check failed. Recheck fresh, stale, wrong-site, and pending results."
                continue
            self.client.update(job, "phase", stage="reviewing")
            review = self.agent.turn(
                workspace,
                f"Independently review {SOURCE}, SHA-256 of its tested diff {sha256(diff.encode()).hexdigest()}. "
                "The synthetic contract requires ready state and an exact site, query and generation match. "
                "Generation is the unique nonce of the request. A previous or missing nonce is stale. "
                "The independent runner saw the expected baseline failure and all candidate checks passed. "
                "Return a structured verdict and a concise reason. The complete diff is below. "
                "Review the synthetic query contract and the fix. Do not edit files.\n\n" + diff,
                review=True, timeout=remaining(), heartbeat=pulse,
            )
            total_tokens = check_budget(review, total_tokens)
            try:
                verdict = json.loads(review.summary)
            except ValueError:
                raise RepairError("review_failed") from None
            if (not isinstance(verdict, dict) or verdict.get("verdict") != "clear"
                    or not isinstance(verdict.get("reason"), str) or review.session == turn.session):
                raise RepairError("review_failed")
            if read_candidate(workspace) != candidate:
                raise RepairError("candidate_rejected")
            self.client.update(job, "candidate", diff=diff, repair_session=turn.session,
                               review_session=review.session, review="clear", tokens=total_tokens,
                               receipt=receipt[0], signature=receipt[1])
            return
        raise RepairError("test_failed")


def mx_sandbox(executable: Path, *, write=False):
    def execute(workspace, program, arguments, heartbeat):
        python = Path(sys.executable).resolve(strict=True)
        args = [
            str(executable), *permission_args(write=write, extra_reader=python.parent),
            "sandbox", "--include-managed-config", "--permission-profile", "auto-repair", "--",
            str(python), "-I", "-B", "-c", program, *arguments,
        ]
        code, stdout = run_process(args, workspace, "", timeout=45, heartbeat=heartbeat)
        if code:
            return None
        try:
            return json.loads(stdout)
        except ValueError:
            return None

    return execute


def isolated_intake(argv):
    """Consume a local evidence snapshot. No remote commands, install or release."""
    from selenium import webdriver
    from selenium.webdriver.chrome.service import Service

    from .auto_repair import QueryDrillStore, intake_store

    parser = argparse.ArgumentParser(description="Review a local snapshot without sending business data")
    parser.add_argument("--snapshot", required=True, type=Path)
    parser.add_argument("--work-root", required=True, type=Path)
    parser.add_argument("--driver", required=True, type=Path)
    args = parser.parse_args(argv)
    root = args.snapshot.resolve(strict=True)
    output = args.work_root.resolve()
    key = os.getenv("AUTO_REPAIR_WITNESS_KEY", "")
    runner = os.getenv("AUTO_REPAIR_RUNNER_KEY", "")
    if (len(key) < 32 or not runner or key == runner or not args.driver.is_file()
            or any(str(p).startswith("\\\\") for p in (root, output, args.driver.resolve()))
            or root == output or root in output.parents or output in root.parents):
        parser.error("Separate local snapshot, workspace, driver and independent credentials required")
    policy = json.loads((root / "proofs.json").read_bytes())
    sources = {}
    for area, revision in policy["revisions"].items():
        if area not in _QUERY_EDITS or not re.fullmatch("[a-f0-9]{40}", revision):
            parser.error("Unknown source or revision")
        sources[area] = revision, (root / area / _QUERY_EDITS[area][0]).read_bytes()
    output.mkdir(parents=True, exist_ok=True)
    registry = QueryDrillStore(output / "review.sqlite3")
    notes = {}
    with tempfile.TemporaryDirectory(dir=output) as temp:
        work = Path(temp)
        folder = work / "auto_repair"
        folder.mkdir()
        for name in ("intake.sqlite3", "shadow-sites.sqlite3"):
            path = root / "auto_repair" / name
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.1)) as src:
                with closing(sqlite3.connect(folder / name)) as dst:
                    src.backup(dst)
        options = webdriver.ChromeOptions()
        for arg in ("--headless=new", "--disable-background-networking", "--disable-extensions",
                    "--host-resolver-rules=MAP * ~NOTFOUND", "--proxy-server=http://127.0.0.1:1",
                    "--no-first-run", "--disable-sync", "--user-data-dir=" + str(work / "browser")):
            options.add_argument(arg)
        with webdriver.Chrome(service=Service(str(args.driver.resolve())), options=options) as driver:
            decisions = process_intake(intake_store(work), registry, sources, policy["evidence"],
                                       key, driver, notes.setdefault)
    for job in registry.snapshot(include_diff=True)["jobs"]:
        if job["status"] == "pending_approval":
            diff = job["diff"].encode()
            if sha256(diff).hexdigest() != job["candidate"]:
                raise RepairError("candidate_rejected")
            (output / (job["id"] + ".diff")).write_bytes(diff)
    print(json.dumps({"decisions": decisions, "notifications": notes}, ensure_ascii=True))
    return 0


def main():
    if sys.argv[1:2] == ["--isolated-intake"]:
        return isolated_intake(sys.argv[2:])
    parser = argparse.ArgumentParser(description="SinpoSmart synthetic Auto Repair Worker")
    parser.add_argument("--nas-url", required=True)
    parser.add_argument("--work-root", type=Path, required=True)
    parser.add_argument("--base-sha", required=True)
    parser.add_argument("--codex", type=Path, required=True)
    parser.add_argument("--codex-version", required=True)
    parser.add_argument("--worker-id", default="windows-auto-repair")
    parser.add_argument("--token-limit", type=int, default=120_000)
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    if os.name != "nt":
        parser.error("Windows MXC is required")
    key = os.environ.get("AUTO_REPAIR_RUNNER_KEY", "")
    token = os.environ.get("AUTO_REPAIR_WORKER_TOKEN", "")
    if not key or not token or key == token:
        parser.error("separate test Worker and Runner credentials are required")
    agent = CodexCli(args.codex, args.codex_version)
    runner = TestRunner(mx_sandbox(agent.executable), key)
    runner.preflight(args.work_root)
    TestRunner(mx_sandbox(agent.executable, write=True), key).preflight(args.work_root, writable=True)
    worker = RepairWorker(RepairClient(args.nas_url, token, args.worker_id), agent, runner,
                          args.work_root, args.base_sha, args.token_limit)
    while True:
        try:
            handled = worker.run_once()
        except (URLError, TimeoutError):
            handled = False
        if args.once:
            return int(not handled)
        if not handled:
            time.sleep(10)


if __name__ == "__main__":
    raise SystemExit(main())
