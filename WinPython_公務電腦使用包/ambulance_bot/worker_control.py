"""Independent Worker heartbeat, lifecycle controls and remote-update mailbox."""

from __future__ import annotations

import hashlib
import json
import os
import re
import socket
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING

from ambulance_bot import worker_health

if TYPE_CHECKING:
    from ambulance_bot.worker_routes import WorkerControlClient


MAILBOX_COMMAND_FIELDS = frozenset(
    {
        "request_id",
        "status",
        "requested_at",
        "updated_at",
        "worker_id",
        "before_version",
        "installed_version",
        "detail",
        "exit_code",
    }
)
REMOTE_UPDATE_STATUSES = frozenset(
    {
        "pending",
        "waiting_busy",
        "waiting_idle",
        "updating",
        "completed",
        "up_to_date",
        "failed",
        "timed_out",
    }
)
TERMINAL_REMOTE_UPDATE_STATUSES = frozenset({"completed", "up_to_date", "failed", "timed_out"})
WAITING_REMOTE_UPDATE_STATUSES = frozenset({"waiting_busy", "waiting_idle"})
LIFECYCLE_TARGET = "public-duty-pc"
LIFECYCLE_PENDING_SECONDS = 30.0
OA_ACCESS_TARGET = "sinposmart-duty-desk"
# Keep civil-power attendance offline independently of OA notice collection.
VOLUNTEER_ASSIST_PAUSED = True


def _host_identity() -> tuple[str, str]:
    """Read the Windows installation ID once, exposing only an app-specific digest."""
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Cryptography", 0,
            winreg.KEY_READ | winreg.KEY_WOW64_64KEY,
        ) as key:
            raw, kind = winreg.QueryValueEx(key, "MachineGuid")
        if kind != winreg.REG_SZ or not isinstance(raw, str):
            return "", ""
        machine = uuid.UUID(raw)
        if not machine.int:
            return "", ""
        digest = hashlib.sha256(b"SinpoSmart:ambulance-worker:v1\0" + machine.bytes).hexdigest()
    except (ImportError, ValueError, OSError):
        return "", ""
    try:
        name = socket.gethostname()
    except OSError:
        name = ""
    return digest[:32], name if re.fullmatch(r"[A-Za-z0-9_.-]{1,63}", name) else ""


@dataclass(frozen=True)
class _Lifecycle:
    disabled: bool = False
    request_id: str = ""
    server_id: str = ""


def _lifecycle_path(directory: Path, host_id: str) -> Path:
    return directory / f"lifecycle-{LIFECYCLE_TARGET}-{host_id}.json"


def _read_lifecycle(directory: Path, worker_id: str, host_id: str) -> _Lifecycle:
    if worker_id != LIFECYCLE_TARGET:
        return _Lifecycle()
    try:
        if not host_id:
            # If Windows cannot supply its ID, do not silently bypass a prior stop.
            prefix = f"lifecycle-{LIFECYCLE_TARGET}-"
            return _Lifecycle(disabled=any(p.name.startswith(prefix) for p in directory.iterdir()))
        saved = json.loads(_lifecycle_path(directory, host_id).read_text(encoding="utf-8"))
        if (
            isinstance(saved, dict)
            and saved.get("worker_id") == worker_id
            and saved.get("host_id") == host_id
            and type(saved.get("disabled")) is bool
            and isinstance(saved.get("request_id"), str)
            and re.fullmatch(r"[0-9a-f]{32}", saved["request_id"])
            and isinstance(saved.get("server_id"), str)
            and saved["server_id"].strip()
        ):
            return _Lifecycle(saved["disabled"], saved["request_id"], saved["server_id"])
    except FileNotFoundError:
        return _Lifecycle()
    except (OSError, ValueError):
        pass
    print("[worker-control] invalid lifecycle record; work suspended pending local review", flush=True)
    return _Lifecycle(disabled=True)


def lifecycle_disabled_on_startup(worker_id: str, lifecycle_dir: Path) -> bool:
    if worker_id.strip() != LIFECYCLE_TARGET:
        return False
    return _read_lifecycle(lifecycle_dir, LIFECYCLE_TARGET, _host_identity()[0]).disabled


def local_entry_disabled(artifacts_dir: Path) -> bool:
    if os.getenv("PUBLIC_PC_REPORT_ENABLED", "").strip().lower() not in {"1", "true", "yes", "on"}:
        return False
    return lifecycle_disabled_on_startup(
        os.getenv("WORKER_ID", socket.gethostname() or LIFECYCLE_TARGET), artifacts_dir / "worker_lifecycle"
    )


def _valid_oa_access(value: object) -> bool:
    if not (isinstance(value, dict) and set(value) == {"revision", "paused"}
            and type(value["paused"]) is bool and isinstance(value["revision"], str)):
        return False
    try:
        revision = uuid.UUID(value["revision"])
    except ValueError:
        return False
    return revision.version == 4 and str(revision) == value["revision"]


def _oa_access_path(directory: Path) -> Path:
    return directory / f"oa-access-{OA_ACCESS_TARGET}.json"


def _read_oa_access(directory: Path, host_id: str, server_id: str = "") -> dict | None:
    """Missing is the legacy default. A corrupt or foreign record must never release a stop."""
    try:
        saved = json.loads(_oa_access_path(directory).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        return None
    if (isinstance(saved, dict) and host_id and saved.get("host_id") == host_id
            and saved.get("worker_id") == OA_ACCESS_TARGET
            and isinstance(saved.get("server_id"), str) and saved["server_id"].strip()
            and (not server_id or saved["server_id"] == server_id)
            and _valid_oa_access(saved.get("access"))):
        return saved["access"]
    return None


def oa_access_paused(artifacts_dir: Path | None = None) -> bool:
    """Recheck the shared marker at each OA entry, including in sibling processes."""
    root = artifacts_dir or Path(os.getenv("ARTIFACTS_DIR", "artifacts"))
    access = _read_oa_access(root / "worker_lifecycle", _host_identity()[0])
    return access is None or access.get("paused") is True


@dataclass(frozen=True)
class RuntimeSnapshot:
    state: str
    activity: str
    busy_reason: str
    request_id: str


class WorkerRuntimeState:
    """Thread-safe runtime state shared by the main Worker and control loop."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._snapshot = RuntimeSnapshot("starting", "", "", "")

    def set(
        self,
        state: str,
        *,
        activity: str = "",
        busy_reason: str = "",
        request_id: str = "",
    ) -> None:
        normalized_state = str(state or "").strip()
        if normalized_state not in worker_health.HEARTBEAT_STATES:
            raise ValueError(f"Unsupported Worker runtime state: {state}")
        snapshot = RuntimeSnapshot(
            normalized_state,
            str(activity or "").strip(),
            str(busy_reason or "").strip(),
            str(request_id or "").strip(),
        )
        with self._lock:
            self._snapshot = snapshot

    def snapshot(self) -> RuntimeSnapshot:
        with self._lock:
            return self._snapshot


class WorkerControlLoop:
    """A daemon loop which keeps Worker online state independent of long work."""

    def __init__(
        self,
        *,
        client: WorkerControlClient,
        worker_id: str,
        package_version: Callable[[], str],
        package_path: Callable[[], str],
        execution_mode: Callable[[], str],
        snapshot: Callable[[], RuntimeSnapshot],
        mailbox_path: Path,
        lifecycle_dir: Path | None = None,
        interval_seconds: float = 10.0,
        status_refresh_seconds: float = 60.0,
        process_started_at: str | None = None,
        background_post: Callable | None = None,
        background_state: Callable | None = None,
    ) -> None:
        self._client = client
        self._background_post = background_post
        self._background_state = background_state or snapshot
        self._worker_id = str(worker_id or "").strip()
        self._package_version = package_version
        self._package_path = package_path
        self._execution_mode = execution_mode
        self._snapshot = snapshot
        self._mailbox_path = Path(mailbox_path)
        self._host_id, self._host_name = _host_identity()
        self._lifecycle_dir = lifecycle_dir or self._mailbox_path.parent
        self._lifecycle = _read_lifecycle(self._lifecycle_dir, self._worker_id, self._host_id)
        self._applied_lifecycle_ids = {self._lifecycle.request_id}
        self._pending_lifecycle: _Lifecycle | None = None
        self._lifecycle_deadline = 0.0
        self._lifecycle_lock = threading.Lock()
        self._interval_seconds = max(0.1, float(interval_seconds))
        self._status_refresh_seconds = max(0.0, float(status_refresh_seconds))
        self._process_started_at = str(process_started_at or _utc_now()).strip()
        self._mailbox_lock = threading.RLock()
        self._waiting_lock = threading.Lock()
        self._waiting_status: tuple[str, str, str] | None = None
        self._last_waiting_status: tuple[str, str, str] | None = None
        self._last_waiting_sent_at = 0.0
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run, name="worker-control", daemon=True)
        self._thread.start()

    def stop(self, timeout_seconds: float = 2.0) -> None:
        self._stop_event.set()
        try:
            self._write_local_heartbeat()
        except Exception as exc:
            print(f"[worker-control] stopping heartbeat deferred: {exc}", flush=True)
        if self._thread is not None:
            self._thread.join(timeout=max(0.0, float(timeout_seconds)))

    def run_once(self) -> dict[str, object] | None:
        with self._lifecycle_lock:
            self._pending_lifecycle = None
            # Another Windows session may have applied the command to this installation.
            # A missing marker alone never revokes an existing stop.
            if self._worker_id == LIFECYCLE_TARGET:
                shared = _read_lifecycle(self._lifecycle_dir, self._worker_id, self._host_id)
                if shared.disabled and not shared.request_id:
                    self._lifecycle = shared
                elif (shared.request_id and shared.request_id not in self._applied_lifecycle_ids
                      and shared.server_id == self._client.choice.instance_id):
                    self._lifecycle = shared
                    self._applied_lifecycle_ids.add(shared.request_id)
            current = self._lifecycle
        try:
            heartbeat = self._write_local_heartbeat()
        except Exception as exc:
            print(f"[worker-control] local heartbeat deferred: {exc}", flush=True)
            return None
        payload = {
            key: value
            for key, value in heartbeat.items()
            if key != "observed_at"
        }
        payload["process_started_at"] = self._process_started_at
        if self._host_id and self._host_name:
            payload.update(
                host_id=self._host_id,
                host_name=self._host_name,
                lifecycle_state="disabled" if current.disabled else "enabled",
                lifecycle_request_id=current.request_id,
            )
        if self._worker_id == OA_ACCESS_TARGET and not current.disabled and not oa_access_paused():
            from .ems_consent import status_tokens

            payload["ems_approvals"] = status_tokens()
        previous_access = self._oa_access_for_heartbeat()
        if previous_access:
            payload["oa_access_ack"] = previous_access
        waiting = None if current.disabled else self._waiting_payload()
        if waiting is not None:
            payload["remote_update"] = waiting
        sent_at = time.monotonic()
        try:
            response = self._client.control(payload)
        except Exception as exc:
            print(f"[worker-control] control request deferred: {exc}", flush=True)
            return None
        if waiting is not None:
            self._mark_waiting_sent(waiting)
        if not isinstance(response, Mapping):
            print("[worker-control] invalid control response", flush=True)
            return None
        request_route = getattr(response, "request_route", None)
        self._receive_lifecycle(response, request_route, sent_at)
        self._receive_oa_access(response, request_route, previous_access)
        command = response.get("command")
        if not current.disabled and isinstance(command, Mapping):
            try:
                self._write_mailbox(command, request_route)
            except Exception as exc:
                print(f"[worker-control] mailbox write deferred: {exc}", flush=True)
        if self._background_post and self._worker_id == "sinposmart-duty-desk":
            try:
                from . import site_observation
                if (not _request_route_is_verified(request_route) or response.get("ok") is not True
                        or response.get("server", {}).get("instance_id") != request_route.instance_id
                        or command or current.disabled or waiting or payload.get("state") != "idle"):
                    site_observation.background_cancel()
                else:
                    baseline = self._background_state()
                    site_observation.background_tick(
                        self._host_id, request_route.instance_id, payload["package_version"],
                        lambda: baseline.state == "idle" and self._background_state() is baseline
                        and not self.lifecycle_disabled() and not self.lifecycle_pending()
                        and not self._mailbox_path.exists(),
                        lambda item: self._background_post(request_route.url.rstrip("/") + "/worker/background", item))
            except Exception:
                pass
        return dict(response)

    def _oa_access_for_heartbeat(self) -> dict | None:
        if self._worker_id != OA_ACCESS_TARGET or not self._host_id or not self._host_name:
            return None
        choice = self._client.choice
        if choice.identity_status != "verified" or not choice.instance_id:
            return None
        return _read_oa_access(self._lifecycle_dir, self._host_id, choice.instance_id)

    def _receive_oa_access(self, response: Mapping[str, object], route: object, previous: dict | None) -> None:
        access = response.get("oa_access")
        server = response.get("server")
        if not (
            previous is not None and _valid_oa_access(access)
            and access["revision"] != previous.get("revision")
            and response.get("ok") is True and _request_route_is_verified(route)
            and isinstance(server, Mapping) and server.get("instance_id") == route.instance_id
            and self._client.choice.instance_id == route.instance_id
            and self._oa_access_for_heartbeat() == previous
        ):
            return
        try:
            worker_health.write_json_atomic(_oa_access_path(self._lifecycle_dir), {
                "worker_id": self._worker_id, "host_id": self._host_id,
                "server_id": route.instance_id, "access": access,
            })
        except OSError:
            print("[worker-control] OA access storage failed; acknowledgement deferred", flush=True)

    def _receive_lifecycle(self, response: Mapping[str, object], route: object, sent_at: float) -> None:
        command = response.get("lifecycle")
        server = response.get("server")
        if not (
            self._worker_id == LIFECYCLE_TARGET and self._host_id and self._host_name
            and response.get("ok") is True
            and _request_route_is_verified(route)
            and isinstance(server, Mapping) and server.get("instance_id") == route.instance_id
            and isinstance(command, Mapping)
            and command.get("worker_id") == self._worker_id
            and command.get("host_id") == self._host_id
            and command.get("server_id") == route.instance_id
            and command.get("process_started_at") == self._process_started_at
            and command.get("action") in ("disable", "resume")
            and isinstance(command.get("request_id"), str)
            and re.fullmatch(r"[0-9a-f]{32}", command["request_id"])
        ):
            return
        with self._lifecycle_lock:
            current = self._lifecycle
            if command["request_id"] in self._applied_lifecycle_ids or (current.disabled and not current.server_id):
                return
            if current.server_id and current.server_id != route.instance_id:
                return
            self._pending_lifecycle = _Lifecycle(
                command["action"] == "disable", command["request_id"], route.instance_id,
            )
            self._lifecycle_deadline = sent_at + LIFECYCLE_PENDING_SECONDS

    def lifecycle_disabled(self) -> bool:
        with self._lifecycle_lock:
            return self._lifecycle.disabled

    def lifecycle_pending(self) -> bool:
        with self._lifecycle_lock:
            return self._pending_lifecycle is not None and time.monotonic() < self._lifecycle_deadline

    def apply_lifecycle_if_idle(self, idle: bool) -> bool:
        """Called only at a work boundary. Acknowledgement follows durable storage."""
        with self._lifecycle_lock:
            command = self._pending_lifecycle
            if command is None or (command.disabled and idle is not True):
                return self._lifecycle.disabled
            self._pending_lifecycle = None
            choice = self._client.choice
            if (
                time.monotonic() >= self._lifecycle_deadline
                or choice.identity_status != "verified"
                or choice.instance_id != command.server_id
            ):
                return self._lifecycle.disabled
            try:
                worker_health.write_json_atomic(
                    _lifecycle_path(self._lifecycle_dir, self._host_id),
                    {
                        "worker_id": self._worker_id,
                        "host_id": self._host_id,
                        "server_id": command.server_id,
                        "request_id": command.request_id,
                        "disabled": command.disabled,
                    },
                )
            except OSError:
                print("[worker-control] lifecycle storage failed; command deferred", flush=True)
            else:
                self._lifecycle = command
                self._applied_lifecycle_ids.add(command.request_id)
            return self._lifecycle.disabled

    def _write_local_heartbeat(self) -> dict[str, object]:
        current = self._snapshot()
        heartbeat = worker_health.build_heartbeat(
            worker_id=self._worker_id,
            package_version=str(self._package_version() or "").strip(),
            pid=os.getpid(),
            state=current.state,
            execution_mode=str(self._execution_mode() or "").strip(),
            package_path=str(self._package_path() or "").strip(),
            process_started_at=self._process_started_at,
            activity=current.activity,
            busy_reason=current.busy_reason,
            request_id=current.request_id,
        )
        worker_health.write_json_atomic(worker_health.worker_heartbeat_path(), heartbeat)
        return heartbeat

    def set_remote_update_waiting(self, request_id: str, status: str, detail: str) -> None:
        normalized_request_id = str(request_id or "").strip()
        normalized_status = str(status or "").strip()
        if not normalized_request_id or normalized_status not in WAITING_REMOTE_UPDATE_STATUSES:
            return
        with self._waiting_lock:
            self._waiting_status = (normalized_request_id, normalized_status, str(detail or "").strip())

    def pending_command(self) -> dict[str, object] | None:
        if self.lifecycle_disabled():
            return None
        with self._mailbox_lock:
            payload = _read_json_object(self._mailbox_path)
            command = payload.get("command") if payload else None
            normalized = _normalize_command(command)
            if normalized is None:
                return None
            if str(normalized["status"]) in TERMINAL_REMOTE_UPDATE_STATUSES:
                self._remove_mailbox_if_matches(str(normalized["request_id"]))
                return None
            choice = getattr(self._client, "choice", None)
            expected_instance_id = str(getattr(choice, "instance_id", "") or "").strip()
            expected_identity_status = str(getattr(choice, "identity_status", "") or "").strip()
            if expected_identity_status != "verified" or not _route_is_verified(
                payload.get("route"),
                expected_instance_id,
            ):
                return None
            return normalized

    def clear_command(self, request_id: str) -> bool:
        normalized_request_id = str(request_id or "").strip()
        if not normalized_request_id:
            return False
        with self._mailbox_lock:
            removed = self._remove_mailbox_if_matches(normalized_request_id)
        if removed:
            with self._waiting_lock:
                if self._waiting_status is not None and self._waiting_status[0] == normalized_request_id:
                    self._waiting_status = None
        return removed

    def _run(self) -> None:
        while not self._stop_event.is_set():
            try:
                self.run_once()
            except Exception as exc:
                print(f"[worker-control] control loop deferred: {exc}", flush=True)
            jitter = min(1.0, self._interval_seconds * 0.1)
            if self._stop_event.wait(self._interval_seconds + jitter):
                return

    def _waiting_payload(self) -> dict[str, object] | None:
        with self._waiting_lock:
            current = self._waiting_status
            if current is None:
                return None
            now = time.monotonic()
            if current == self._last_waiting_status and now - self._last_waiting_sent_at < self._status_refresh_seconds:
                return None
            request_id, status, detail = current
            return {"request_id": request_id, "status": status, "detail": detail}

    def _mark_waiting_sent(self, payload: Mapping[str, object]) -> None:
        key = (
            str(payload.get("request_id") or "").strip(),
            str(payload.get("status") or "").strip(),
            str(payload.get("detail") or "").strip(),
        )
        with self._waiting_lock:
            self._last_waiting_status = key
            self._last_waiting_sent_at = time.monotonic()

    def _write_mailbox(self, command: Mapping[str, object], request_route: object) -> bool:
        normalized = _normalize_command(command)
        if normalized is None or not _request_route_is_verified(request_route):
            return False
        request_id = str(normalized["request_id"])
        with self._mailbox_lock:
            if str(normalized["status"]) in TERMINAL_REMOTE_UPDATE_STATUSES:
                self.clear_command(request_id)
                return False
            route = {
                "name": request_route.route_name,
                "identity_status": request_route.identity_status,
                "instance_id": request_route.instance_id,
            }
            worker_health.write_json_atomic(
                self._mailbox_path,
                {
                    "command": normalized,
                    "received_at": _utc_now(),
                    "route": route,
                },
            )
        return True

    def _remove_mailbox_if_matches(self, request_id: str) -> bool:
        payload = _read_json_object(self._mailbox_path)
        command = payload.get("command") if payload else None
        if not isinstance(command, Mapping) or str(command.get("request_id") or "").strip() != request_id:
            return False
        try:
            self._mailbox_path.unlink()
        except OSError:
            return False
        return True


def _normalize_command(value: object) -> dict[str, object] | None:
    if not isinstance(value, Mapping):
        return None
    request_id = str(value.get("request_id") or "").strip()
    status = str(value.get("status") or "").strip()
    if not request_id or status not in REMOTE_UPDATE_STATUSES:
        return None
    normalized: dict[str, object] = {"request_id": request_id, "status": status}
    for key in MAILBOX_COMMAND_FIELDS - {"request_id", "status", "exit_code"}:
        item = value.get(key)
        if isinstance(item, str) and item.strip():
            normalized[key] = item.strip()
    exit_code = value.get("exit_code")
    if isinstance(exit_code, int) and not isinstance(exit_code, bool):
        normalized["exit_code"] = exit_code
    return normalized


def _route_is_verified(value: object, expected_instance_id: str) -> bool:
    if not isinstance(value, Mapping):
        return False
    instance_id = str(value.get("instance_id") or "").strip()
    return (
        str(value.get("identity_status") or "").strip() == "verified"
        and bool(instance_id)
        and instance_id == str(expected_instance_id or "").strip()
    )


def _request_route_is_verified(value: object) -> bool:
    # The NAS imports local_entry_disabled without the Windows-only transport.
    from ambulance_bot.worker_routes import RequestRouteSnapshot

    if not isinstance(value, RequestRouteSnapshot):
        return False
    return bool(
        value.url
        and value.route_name
        and value.instance_id
        and value.identity_status == "verified"
        and value.provenance in {"builtin", "manual"}
    )


def _read_json_object(path: Path) -> dict[str, object]:
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return dict(payload) if isinstance(payload, Mapping) else {}


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")
