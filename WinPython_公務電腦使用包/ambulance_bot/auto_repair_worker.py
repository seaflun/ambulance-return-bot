from __future__ import annotations

import argparse
from contextlib import contextmanager
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
from difflib import unified_diff
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import signal
import stat
import subprocess
import sys
import tempfile
import time
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import Request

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

    def turn(self, folder, prompt, *, review, timeout, heartbeat):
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
                schema = Path(directory) / "review.schema.json"
                result = Path(directory) / "result.json"
                schema.write_text(json.dumps(REVIEW_SCHEMA), encoding="utf-8")
                cmd = [*args, "--output-schema", str(schema), "--output-last-message", str(result), "-"]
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


def main():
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
