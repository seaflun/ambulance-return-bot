from __future__ import annotations

import base64
import binascii
from copy import deepcopy
import gzip
import hashlib
import hmac
import http.client
import json
import math
import os
import re
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping, Sequence
from dataclasses import asdict
from datetime import date, datetime, timedelta, timezone
from functools import wraps
from pathlib import Path
from uuid import uuid4

from dotenv import load_dotenv
from flask import Flask, abort, g, has_request_context, jsonify, make_response, redirect, render_template, request, send_from_directory, url_for

from ambulance_bot.adapters import SITE_DEFINITIONS, SiteAutomationResult
from ambulance_bot import auto_repair
from ambulance_bot.browser_case_selection import BrowserCaseSelectionStore
from ambulance_bot.failure_evidence import collect_task_failure_evidence, store_task_failure_evidence
from ambulance_bot.worker_http import create_worker_api_opener
from ambulance_bot.chrome_startup import cleanup_worker_chrome_residue
from ambulance_bot.civilpower_roster import (
    ROSTER_LOADED_STATUS,
    merge_roster_report,
    normalize_roster_members,
    roster_member_by_id,
)
from ambulance_bot.daily_vehicle_mileage import (
    DAILY_VEHICLE_MILEAGE_FAILED,
    DAILY_VEHICLE_MILEAGE_NO_RECORD,
    DAILY_VEHICLE_MILEAGE_SYNCED,
    daily_vehicle_targets,
    merge_vehicle_mileage_report,
    normalize_vehicle_mileage_snapshot,
    unavailable_vehicle_mileage_snapshot,
    vehicle_mileage_key,
    vehicle_mileage_snapshot_record,
)
from ambulance_bot.civilpower_preferences import (
    load_frequent_member_ids,
    normalize_frequent_member_ids,
    save_frequent_member_ids,
)
from ambulance_bot.consumables import consumable_inventory_options
from ambulance_bot.credential_envelope import (
    CredentialEnvelopeError,
    MAX_CREDENTIAL_PAYLOAD_BYTES,
    open_credential_payload,
    seal_credential_payload,
)
from ambulance_bot.desktop_fast_runner import DesktopFastRunner
from ambulance_bot.disaster_settings import (
    DEFAULT_DISASTER_VEHICLE_LABELS,
    delete_disaster_vehicle_record,
    disaster_vehicle_options,
    disaster_vehicle_recorder_codes,
    load_disaster_action_packages,
    load_disaster_vehicle_records,
    save_disaster_action_packages,
    save_disaster_vehicle_record,
)
from ambulance_bot.duty_credentials import (
    credential_sync_accounts_from_payload,
    load_synced_worker_credential,
)
from ambulance_bot.login_audit import compact_login_account_summary, mask_login_account, site_login_account_summaries
from ambulance_bot.line_api import reply_text, verify_signature
from ambulance_bot.manual_task_lock import (
    manual_task_lock_active,
    manual_task_lock_max_age_seconds,
    manual_task_lock_snapshot,
    run_with_manual_task_lock_absent,
    run_with_manual_task_lock_owner,
)
from ambulance_bot.manual_refresh import (
    MANUAL_REFRESH_KIND_CIVILPOWER_ROSTER,
    MANUAL_REFRESH_KIND_VEHICLE_MILEAGE,
    MANUAL_REFRESH_STATUS_COMPLETED,
    MANUAL_REFRESH_STATUS_FAILED,
    MANUAL_REFRESH_STATUS_PENDING,
    manual_refresh_command_is_active,
    manual_refresh_command_key,
    normalize_manual_refresh_command,
)
from ambulance_bot.models import (
    AmbulanceReturnRequest,
    BUILT_IN_VEHICLE_LABELS,
    CASE_REASON_OPTIONS,
    COMMAND_PREFIX,
    DEFAULT_DISINFECTION_ITEMS,
    DEFAULT_CONSUMABLES,
    DISASTER_ACTION_PACKAGES,
    DISASTER_REASON_OPTIONS,
    DISASTER_REASON_OPTIONS_BY_TYPE,
    DISINFECTION_ITEM_OPTIONS,
    DUTY_ITEM_OPTIONS,
    PERSON_OPTIONS,
    VEHICLE_TYPE_BUILT_IN,
    VEHICLE_TYPE_CUSTOM,
    apply_disaster_vehicle_mileage_system_names,
    apply_vehicle_mileage_system_names,
    example_command,
    clean_case_address,
    delete_vehicle_record,
    load_vehicle_records,
    normalize_hhmm,
    normalize_vehicle_type,
    parse_case_date,
    parse_request,
    patient_counts_from_summary,
    request_from_form,
    request_from_disaster_form,
    save_vehicle_record,
    vehicle_options,
    vehicle_ppe_names,
)
from ambulance_bot.profile_paths import runtime_profile_root
from ambulance_bot.record_folders import (
    FolderResult,
    RecordFolderError,
    confirmed_record_folders,
    disaster_folder_plan,
    ems_record_relative_paths,
    ensure_disaster_media_folders,
    ensure_ems_record_folders,
    firecam_folder_plan,
)
from ambulance_bot.site_diagnostics import (
    CIVILPOWER_STAGE_GROUPS,
    DIAGNOSTIC_FIELDS,
    SITE_STAGE_GROUPS,
    SITE_STAGE_DEFINITIONS,
    UNKNOWN_FAILURE_STAGE,
    BROWSER_STAGE_CATEGORIES,
    browser_failure_stage_from_events,
    execution_stage_from_detail,
    civilpower_stage_from_detail,
    merge_diagnostic_fields,
    site_stage_from_detail,
)
from ambulance_bot.overtime_web import install_overtime
from ambulance_bot.sinposmart_backend import (
    DutyGuiHeartbeatStore,
    SinpoSmartBackendStore,
    duty_gui_installation_view,
    duty_gui_installer_activity_view,
    normalize_personnel_title_snapshot,
    personnel_titles_for_case,
    personnel_actor_numbers_for_case,
    read_personnel_title_snapshot,
    sinposmart_fire_day_for,
    sinposmart_fire_day_label,
    sinposmart_person_label,
    sinposmart_record_type_label,
    sinposmart_status_class,
    sinposmart_status_label,
    sinposmart_trigger_label,
    taipei_local_datetime,
)
from ambulance_bot.task_runner import TaskRunner
from ambulance_bot.task_cancellation import clear_task_cancellation, request_task_cancellation
from ambulance_bot.task_edit_impact import analyze_task_edit, changed_site_keys
from ambulance_bot.task_store import (
    JsonTaskStore,
    RECENT_STATUS_EVENT_ID_LIMIT,
    SiteCompletionConflictError,
    TaskActiveError,
    WorkerClaimConflictError,
    initial_site_attempts,
    initial_worker_queue_state,
    mileage_overlap_confirmation_available,
    pending_legacy_silent_save_report_event_id,
    task_completion_snapshot,
    task_has_vehicle_reconciliation,
    task_payload_is_active_for_edit,
    vehicle_reconciliation_run_block_detail,
    worker_claim_lease_is_active,
    worker_queue_state,
)
from ambulance_bot.vehicle_reconciliation import (
    VEHICLE_RECORD_SKIPPED,
    reconciliation_targets,
    site_vehicle_reconciliation_ready_to_retry,
)


def nas_record_folders_enabled() -> bool:
    return os.getenv("NAS_RECORD_FOLDERS_ENABLED", "").strip().lower() == "true"


def nas_record_root(setting: str) -> Path:
    path = Path(os.getenv(setting, "").strip())
    if not path.is_absolute() or not path.is_dir():
        raise RecordFolderError(f"NAS 共用目錄未掛載或無法存取（{setting}）。")
    return path


def prepare_disaster_folders(task: AmbulanceReturnRequest) -> list[FolderResult]:
    on_nas = nas_record_folders_enabled()
    return ensure_disaster_media_folders(
        task,
        disaster_root=nas_record_root("DISASTER_RECORD_ROOT") if on_nas else None,
        firecam_root=nas_record_root("FIRECAM_RECORD_ROOT") if on_nas else None,
        recorder_codes=effective_disaster_vehicle_recorder_codes(on_nas=on_nas),
    )


def prepare_nas_worker_folders(task: dict) -> list[FolderResult] | None:
    if not nas_record_folders_enabled():
        return None
    request_model = AmbulanceReturnRequest.from_dict(task)
    if request_model.service_type == "disaster":
        return prepare_disaster_folders(request_model)
    return ensure_ems_record_folders(request_model, nas_record_root("EMS_RECORD_ROOT"))


load_dotenv()

app = Flask(__name__)
app.config["TEMPLATES_AUTO_RELOAD"] = True
_NAS_API_OPENER = create_worker_api_opener()
artifacts_dir = Path(os.getenv("ARTIFACTS_DIR", "artifacts"))
app.register_blueprint(auto_repair.create_blueprint(
    lambda: auto_repair.store_at(artifacts_dir), lambda: remote_update_admin_token(),
))
store = JsonTaskStore(artifacts_dir / "tasks", prepare_worker_folders=prepare_nas_worker_folders)
runner = TaskRunner(artifacts_dir, store=store)
desktop_runner = DesktopFastRunner(artifacts_dir, store=store)
_vehicle_settings_sync_lock = threading.RLock()
_civilpower_roster_lock = threading.RLock()
_daily_vehicle_mileage_lock = threading.RLock()
_manual_refresh_lock = threading.RLock()
_local_case_lookup_thread_lock = threading.Lock()
_local_case_lookup_thread: threading.Thread | None = None
_public_pc_report_lock = threading.Lock()
_public_pc_pending_report_lock = threading.RLock()
_credential_sync_relay_lock = threading.RLock()
_duty_updates_lock = threading.Lock()
_duty_updates_cache = {"expires_at": 0.0, "history": None}
_case_lookup_start_error = ""
_task_creation_lock = threading.RLock()
SELECTED_CASE_PENDING_COOKIE = "sinposmart_selected_case_pending"
TASK_ENTRY_SELECTED_CASE_COOKIE = "sinposmart_entry_selected_case"
SELECTED_CASE_PENDING_MAX_AGE_SECONDS = 300
PUBLIC_PC_REPORT_RETENTION_DAYS = 14
PUBLIC_PC_FAILURE_SCREENSHOT_MAX_BYTES = 2 * 1024 * 1024
PUBLIC_PC_FAILURE_SCREENSHOT_MAX_COUNT = 5
PUBLIC_PC_FAILURE_REPORT_MAX_BYTES = 15 * 1024 * 1024
PUBLIC_PC_FAILURE_SITE_KEYS = {
    "duty_work_log",
    "vehicle_mileage",
    "fuel_record",
    "consumables",
    "disinfection",
    "volunteer_assist",
}
PUBLIC_PC_REPORT_RETRY_SOURCE = "public_pc_report_retry"
TASK_FORM_COMPLETED_HISTORY_HOURS = 48
TASK_FORM_RECENT_TASK_LIMIT = 5
TASK_FORM_RECENT_TASK_SCAN_LIMIT = 500
WORKER_HEARTBEAT_ONLINE_SECONDS = 45
TASK_ENTRY_DUTY_WORKER_ID = "sinposmart-duty-desk"
# First public Worker release that consumes the NAS folder confirmation for its claim.
NAS_RECORD_FOLDERS_MIN_WORKER_VERSION = "2026.11.30.2032"
WORKER_HEARTBEAT_STATES = frozenset({"starting", "idle", "busy", "update_handoff", "recovering", "stopping"})
WORKER_ROUTE_IDENTITY_STATUSES = frozenset({"verified", "unverified"})
PUBLIC_PC_LEGACY_RECONCILE_LIMIT = 500
PUBLIC_PC_LEGACY_RECONCILE_ACTION = "補正舊版後台重送狀態"
PUBLIC_PC_SUCCESS_RECONCILE_ACTION = "依成功事件修正狀態"
PUBLIC_PC_PENDING_REPORT_FLUSH_INTERVAL_SECONDS = 30
PUBLIC_PC_LEGACY_RECONCILE_ERRORS = (
    AttributeError,
    FileNotFoundError,
    KeyError,
    TypeError,
    ValueError,
    OSError,
    UnicodeError,
)
MAX_CREDENTIAL_RELAY_FILE_BYTES = ((MAX_CREDENTIAL_PAYLOAD_BYTES + 2) // 3) * 4 + (64 * 1024)
MAX_PENDING_CREDENTIAL_SYNC_REQUESTS = 64
REMOTE_UPDATE_ACTIVE_STATUSES = {
    "pending",
    "preparing",
    "staged",
    "waiting_handoff",
    "waiting_busy",
    "waiting_idle",
    "applying",
    "updating",
}
REMOTE_UPDATE_TERMINAL_STATUSES = {"completed", "up_to_date", "failed", "timed_out"}
REMOTE_UPDATE_STATUSES = REMOTE_UPDATE_ACTIVE_STATUSES | REMOTE_UPDATE_TERMINAL_STATUSES
REMOTE_UPDATE_STATUS_LABELS = {
    "pending": "等待公務電腦接收",
    "preparing": "背景準備更新中",
    "staged": "更新檔已準備",
    "waiting_handoff": "等待交接登出套用",
    "waiting_busy": "等待勤務完成",
    "waiting_idle": "等待電腦閒置",
    "applying": "登出並套用更新",
    "updating": "背景更新中",
    "completed": "更新完成",
    "up_to_date": "已是最新版本",
    "failed": "更新失敗",
    "timed_out": "更新命令逾時",
}
REMOTE_UPDATE_TRANSITIONS = {
    "pending": {"pending", "preparing", "waiting_busy", "waiting_idle", "updating", "completed", "up_to_date", "failed"},
    "preparing": {"preparing", "staged", "waiting_handoff", "waiting_busy", "waiting_idle", "applying", "updating", "completed", "up_to_date", "failed"},
    "staged": {"staged", "waiting_handoff", "applying", "updating", "completed", "up_to_date", "failed"},
    "waiting_handoff": {"waiting_handoff", "applying", "updating", "completed", "up_to_date", "failed"},
    "waiting_busy": {"waiting_busy", "waiting_idle", "preparing", "staged", "waiting_handoff", "updating", "completed", "up_to_date", "failed"},
    "waiting_idle": {"waiting_idle", "waiting_busy", "preparing", "staged", "waiting_handoff", "updating", "completed", "up_to_date", "failed"},
    "applying": {"applying", "updating", "completed", "up_to_date", "failed"},
    "updating": {"updating", "completed", "up_to_date", "failed"},
}
VALID_SITE_KEYS = {site.key for site in SITE_DEFINITIONS}
SITE_RUN_ORDER = ["duty_work_log", "volunteer_assist", "vehicle_mileage", "fuel_record", "consumables", "disinfection"]
SITE_SHORT_NAMES = {
    "duty_work_log": "工作",
    "vehicle_mileage": "里程",
    "fuel_record": "加油",
    "disinfection": "消毒",
    "consumables": "耗材",
    "volunteer_assist": "民力系統",
}
SITE_DISPLAY_NAMES = {
    "duty_work_log": "工作",
    "vehicle_mileage": "里程",
    "fuel_record": "加油",
    "consumables": "耗材",
    "disinfection": "消毒",
    "volunteer_assist": "民力",
}
SITE_UPDATE_BUTTON_LABELS = {
    "duty_work_log": "更新工作",
    "vehicle_mileage": "更新里程",
    "fuel_record": "更新加油",
    "consumables": "更新耗材",
    "disinfection": "更新消毒",
    "volunteer_assist": "更新民力系統",
}
CONSUMABLE_PACKAGE_KEYS = {"glucose", "iv", "io", "ecg", "ohca"}
STALE_RUNNING_TASK_DETAIL = "登打流程超過 10 分鐘未回報，已自動中止；請先修復 Chrome 或重新啟動 Worker 後再重試。"

class _WorkerBrowserCleanupOptions:
    def __init__(self, arguments: list[str]) -> None:
        self.arguments = arguments


class CaseLookupProcessTimeout(TimeoutError):
    pass


def cleanup_active_worker_browsers() -> int:
    arguments = [f"--user-data-dir={runtime_profile_root()}"]
    debugger_port = os.getenv("WORKER_CHROME_DEBUGGER_PORT", "9223").strip()
    if debugger_port:
        arguments.append(f"--remote-debugging-port={debugger_port}")
    return cleanup_worker_chrome_residue(_WorkerBrowserCleanupOptions(arguments), "manual abort")


def task_entry_listener_port() -> int | None:
    value = os.getenv("TASK_ENTRY_PORT", "").strip()
    if not value:
        return None
    if not re.fullmatch(r"[0-9]+", value) or not 1 <= int(value) <= 65535:
        raise ValueError("TASK_ENTRY_PORT 必須是 1–65535 的整數。")
    return int(value)


def task_entry_authority_matches(authority: str, default_port: int = 80) -> bool:
    def parsed_authority(value):
        parsed = urllib.parse.urlsplit("//" + value)
        if (not parsed.hostname or parsed.username is not None or parsed.password is not None
                or parsed.path or parsed.query or parsed.fragment
                or any(c.isspace() or c == "\\" for c in value)):
            raise ValueError("Invalid entry authority")
        return parsed.hostname.lower().rstrip("."), parsed.port
    try:
        host, port = parsed_authority(authority)
    except ValueError:
        return False
    for configured in os.getenv("TASK_ENTRY_HOSTS", "").split(","):
        try:
            expected_host, expected_port = parsed_authority(configured.strip())
        except ValueError:
            continue
        if host == expected_host and (expected_port is None or expected_port == (port or default_port)):
            return True
    return False


def task_entry_console_request() -> bool:
    if not has_request_context():
        return False
    try:
        entry_port = task_entry_listener_port()
    except ValueError:
        entry_port = None
    # SERVER_PORT is the actual Waitress listener, independent of the Host header.
    if entry_port is not None and request.environ.get("SERVER_PORT") == str(entry_port):
        return True
    return task_entry_authority_matches(request.host, 443 if request.is_secure else 80)


def selected_case_cookie_name() -> str:
    return TASK_ENTRY_SELECTED_CASE_COOKIE if task_entry_console_request() else SELECTED_CASE_PENDING_COOKIE


def task_entry_settings_value() -> dict:
    invalid = {"state": "invalid", "url": "", "detail": "NAS 登打入口設定無效，請核對入口網址、專用網域或連接埠。"}
    try:
        port = task_entry_listener_port()
    except ValueError:
        return invalid
    url = os.getenv("TASK_ENTRY_URL", "").strip()
    if not url:
        if port is None:
            return invalid if os.getenv("TASK_ENTRY_HOSTS", "").strip() else {"state": "disabled", "url": "", "detail": ""}
        host = _host_without_port(request.host)
        host = f"[{host}]" if ":" in host else host
        url = f"http://{host}:{port}/"
    try:
        parsed = urllib.parse.urlsplit(url)
        default_port = 443 if parsed.scheme == "https" else 80
        valid = (parsed.scheme in {"http", "https"} and bool(parsed.hostname)
                 and parsed.username is None and parsed.password is None
                 and parsed.path in {"", "/", "/task-entry"} and not parsed.query and not parsed.fragment
                 and not any(c.isspace() or c == "\\" or ord(c) < 32 for c in url))
        parsed_port = parsed.port or default_port
        known_hosts = {_host_without_port(request.host).lower().rstrip("."),
                       os.getenv("TASK_ENTRY_LAN_IP", "").strip().lower().rstrip(".")}
        uses_listener = port is not None and parsed_port == port and parsed.hostname.lower().rstrip(".") in known_hosts
        if not valid or not (uses_listener or task_entry_authority_matches(parsed.netloc, default_port)):
            return invalid
    except (ValueError, AttributeError):
        return invalid
    return {"state": "configured", "url": url, "detail": ""}


@app.before_request
def reject_cross_site_browser_mutations():
    browser_endpoints = {
        "query_cases", "record_folder_preview", "import_case", "clear_imported_case",
        "create_task", "create_disaster_task", "update_task", "confirm_ems_case_closed",
        "delete_task", "run_task", "run_task_site", "select_site_vehicle_candidate",
        "complete_site", "abort_task", "save_disaster_vehicle_option",
        "delete_disaster_vehicle_option", "request_disaster_vehicle_mileage_query",
        "save_disaster_action_package_options", "admin_public_pc_remote_update",
        "overtime_month", "overtime_access",
        "admin_sinposmart_cancel_unreturned", "admin_sinposmart_remote_update", "admin_sinposmart_notice_credentials",
        "create_vehicle_option", "delete_vehicle_option", "request_vehicle_mileage_query",
        "save_civilpower_preferences", "request_civilpower_roster_query",
        "delete_pending_vehicle_settings_command",
    }
    if request.method in {"GET", "HEAD", "OPTIONS"} or request.endpoint not in browser_endpoints:
        return None
    if request.headers.get("Sec-Fetch-Site", "").strip().lower() == "cross-site":
        abort(403)
    origin = request.headers.get("Origin")
    if origin is None:
        return None
    try:
        supplied = urllib.parse.urlsplit(origin)
        expected = urllib.parse.urlsplit("//" + request.host)
        default_port = 443 if supplied.scheme == "https" else 80
        supplied_port = default_port if supplied.port is None else supplied.port
        expected_port = default_port if expected.port is None else expected.port
        # TLS proxies may change the scheme while preserving the public authority.
        same_authority = (
            supplied.scheme in {"http", "https"}
            and supplied.hostname is not None
            and supplied.username is None and supplied.password is None
            and not supplied.path and not supplied.query and not supplied.fragment
            and not any(c.isspace() or c == "\\" for c in origin)
            and supplied.hostname.lower() == str(expected.hostname or "").lower()
            and supplied_port == expected_port
        )
    except ValueError:
        same_authority = False
    if not same_authority:
        abort(403)
    return None


@app.before_request
def restrict_task_entry_console():
    if not task_entry_console_request():
        if request.endpoint in {"console_ot_page", "console_ot_access", "console_ot_month", "console_ot_team"}:
            abort(403)
        return None
    if request.endpoint == "index":
        return redirect(url_for("task_entry"))
    if request.path == "/favicon.ico" and request.method in {"GET", "HEAD"}:
        return "", 204
    allowed = {
        "console_ot_page", "console_ot_access", "console_ot_month", "console_ot_team",
        "task_entry", "task_entry_health", "new_task", "disaster_task", "query_cases", "import_case", "clear_imported_case",
        "record_folder_preview", "vehicle_mileage_references", "create_task", "create_disaster_task", "edit_task", "update_task",
        "task_detail", "confirm_ems_case_closed", "run_task", "run_task_site", "select_site_vehicle_candidate",
        "complete_site", "abort_task", "static",
        "admin_vehicles", "create_vehicle_option", "delete_vehicle_option", "request_vehicle_mileage_query",
        "save_civilpower_preferences", "request_civilpower_roster_query", "admin_disaster_vehicles",
        "save_disaster_vehicle_option", "delete_disaster_vehicle_option",
        "request_disaster_vehicle_mileage_query", "save_disaster_action_package_options",
    }
    if request.endpoint not in allowed:
        abort(403, description="此入口僅提供救災、救護登打、超勤管理及相關設定。")
    return None


@app.before_request
def require_duty_desk_for_task_entry():
    if (request.endpoint not in {"new_task", "disaster_task", "create_task", "create_disaster_task"}
            or task_entry_duty_desk_online() is not False):
        return None
    response = redirect(url_for("task_entry"), code=303)
    response.headers["Cache-Control"] = "no-store"
    return response


@app.after_request
def compress_admin_html(response):
    if (request.endpoint not in {"admin_sinposmart", "admin_ems", "admin_disaster", "admin_public_pc"}
            or request.method not in {"GET", "HEAD"}
            or not 200 <= response.status_code < 300
            or response.status_code in {204, 205, 206}
            or response.mimetype != "text/html"
            or response.is_streamed or response.direct_passthrough
            or any(name in response.headers for name in ("Content-Encoding", "ETag", "Content-Range"))):
        return response
    body = response.get_data()
    if len(body) < 1024:
        return response
    # Both representations must vary, including clients that decline compression.
    response.vary.add("Accept-Encoding")
    if request.accept_encodings["gzip"] <= 0:
        return response
    compressed = gzip.compress(body, compresslevel=1, mtime=0)
    if len(compressed) < len(body):
        response.set_data(compressed)
        response.headers["Content-Encoding"] = "gzip"
        response.content_length = len(compressed)
    return response


def serialized_task_creation(view):
    @wraps(view)
    def locked_create(*args, **kwargs):
        with _task_creation_lock:
            return view(*args, **kwargs)
    return locked_create


@app.get("/")
def index():
    if not request_is_local_host():
        return render_template("nas_home.html")
    return redirect(url_for("task_entry"))


@app.get("/updates")
def system_updates():
    selected = "duty" if request.args.get("system") == "duty" else "ambulance"
    history = duty_update_history() if selected == "duty" else None
    return render_template("system_updates.html", updates_system=selected, duty_history=history)


@app.get("/task-entry")
def task_entry():
    desk_online = task_entry_duty_desk_online()
    response = make_response(render_template("task_entry.html", desk_online=desk_online, console=task_entry_console_request()))
    if desk_online is not None:
        response.headers["Cache-Control"] = "no-store"
    return response


@app.get("/task-entry/health")
def task_entry_health():
    if not task_entry_console_request():
        abort(404)
    response = jsonify(ok=True, mode="task_entry")
    response.headers["Cache-Control"] = "no-store"
    return response


@app.get("/app")
def new_task():
    selected_case, clear_pending_cookie = selected_case_for_task_entry()
    person_options = selected_case.get("person_options") or PERSON_OPTIONS
    nas_settings = fetch_nas_vehicle_settings() if request_is_local_host() else None
    vehicle_records = effective_ems_vehicle_records(nas_settings, settings_loaded=True)
    response = make_response(render_template(
        "new_task.html",
        form_action=url_for("create_task"),
        submit_label="建立任務",
        cancel_url="",
        recent_tasks=recent_tasks_for_task_form("ems"),
        case_lookup=prepared_case_lookup("ems"),
        selected_case=selected_case,
        vehicle_options=[record["label"] for record in vehicle_records],
        vehicle_plate_names=vehicle_option_plate_names(vehicle_records),
        person_options=person_options,
        case_reason_options=CASE_REASON_OPTIONS,
        disaster_reason_options_by_type=DISASTER_REASON_OPTIONS_BY_TYPE,
        consumable_options=consumable_inventory_options(),
        default_consumables=DEFAULT_CONSUMABLES if selected_case else {},
        baseline_consumables_loaded=bool(selected_case),
        selected_consumable_packages=[],
        two_vehicle_available=two_vehicle_option_available(selected_case),
        last_vehicle_mileages=last_vehicle_mileages(nas_settings=nas_settings),
        enforce_mileage_change_limit=True,
        disinfection_item_options=DISINFECTION_ITEM_OPTIONS,
        default_disinfection_items=DEFAULT_DISINFECTION_ITEMS if selected_case else [],
        civilpower_roster=effective_civilpower_roster(),
        frequent_civilpower_member_ids=effective_civilpower_frequent_member_ids(
            nas_settings,
            settings_loaded=True,
        ),
        form_errors=[],
        page_notice=task_form_notice(),
    ))
    if clear_pending_cookie:
        response.delete_cookie(selected_case_cookie_name())
    return response


@app.get("/app/disaster")
def disaster_task():
    selected_case, clear_pending_cookie = selected_case_for_task_entry()
    person_options = selected_case.get("person_options") or person_options_from_personnel(selected_case.get("personnel") or [])
    nas_settings = fetch_nas_vehicle_settings() if request_is_local_host() else None
    vehicle_records = effective_disaster_vehicle_records(nas_settings)
    vehicle_options = [record["label"] for record in vehicle_records]
    action_packages = (
        list(nas_settings["disaster_action_packages"])
        if nas_settings is not None
        else load_disaster_action_packages(artifacts_dir)
    )
    response = make_response(render_template(
        "disaster_task.html",
        form_action=url_for("create_disaster_task"),
        selected_case=selected_case,
        recent_tasks=recent_tasks_for_task_form("disaster"),
        case_lookup=prepared_case_lookup("disaster"),
        person_options=person_options,
        vehicle_options=vehicle_options,
        **disaster_personnel_display_options(selected_case, nas_settings),
        vehicle_plate_names=vehicle_option_plate_names(vehicle_records),
        disaster_reason_options=DISASTER_REASON_OPTIONS,
        disaster_reason_options_by_type=DISASTER_REASON_OPTIONS_BY_TYPE,
        disaster_action_packages=action_packages,
        last_vehicle_mileages=last_vehicle_mileages(nas_settings=nas_settings),
        form_errors=[],
        page_notice=task_form_notice(),
    ))
    if clear_pending_cookie:
        response.delete_cookie(selected_case_cookie_name())
    return response


@app.post("/cases/query")
def query_cases():
    global _case_lookup_start_error

    current_request = read_case_lookup_request()
    if (
        current_request.get("status") == "case_lookup_requested"
        and not case_lookup_request_is_stale(current_request)
    ):
        print("[case_lookup] duplicate query ignored while a request is active", flush=True)
        return redirect(task_form_url())

    lookup_range = "24h"
    source = "unknown"
    mode = "unknown"
    try:
        source = case_lookup_source_label(request.host)
        mode = effective_task_execution_mode()
        write_case_lookup_request(lookup_range, source=source, mode=mode)
        print(f"[case_lookup] query requested host={request.host} source={source} range={lookup_range} mode={mode}", flush=True)
        if mode == "desktop_fast":
            start_local_case_lookup(lookup_range)
    except (OSError, RuntimeError) as exc:
        _case_lookup_start_error = f"案件查詢啟動失敗：{exc}。請按「修復 Chrome」或重新啟動 Worker 後再試。"
        print(f"[case_lookup] startup failed host={request.host} source={source} range={lookup_range} mode={mode} error={exc}", flush=True)
    else:
        _case_lookup_start_error = ""
    return redirect(task_form_url())


@app.get("/api/vehicle-mileages")
def vehicle_mileage_references():
    settings = fetch_nas_vehicle_settings() if request_is_local_host() else None
    response = jsonify({"mileages": last_vehicle_mileages(nas_settings=settings),
                        "times": last_vehicle_mileage_times(), "history": vehicle_mileage_hint_history()})
    response.headers["Cache-Control"] = "no-store"
    return response


@app.post("/api/record-folder-preview")
def record_folder_preview():
    service_type = str(request.form.get("service_type") or "ems").strip().lower()
    required_preview_values = [request.form.get("case_date"), request.form.get("case_time")]
    if service_type == "disaster":
        required_preview_values.append(request.form.get("case_address"))
    if not all(str(value or "").strip() for value in required_preview_values):
        return jsonify({"ok": True, "paths": [], "recorder_paths": [], "firecam_paths": [], "detail": "請先完成案件與車輛資料。"})
    if not any(str(value or "").strip() for value in request.form.getlist("vehicle")):
        return jsonify({"ok": True, "paths": [], "recorder_paths": [], "firecam_paths": [], "detail": "請先完成案件與車輛資料。"})
    if service_type == "disaster" and not str(request.form.get("recorder_category") or "").strip():
        return jsonify({"ok": True, "paths": [], "recorder_paths": [], "firecam_paths": [], "detail": "請選擇行車紀錄器分類。"})
    try:
        if service_type == "disaster":
            task_request = request_from_disaster_form(request.form)
            recorder_paths = [
                entry.path.as_posix()
                for entry in disaster_folder_plan(
                    task_request,
                    Path(),
                    effective_disaster_vehicle_recorder_codes(),
                )
            ]
            firecam_paths = [entry.path.as_posix() for entry in firecam_folder_plan(task_request, Path())]
            paths = recorder_paths + firecam_paths
        else:
            task_request = request_from_form(request.form)
            paths = [path.as_posix() for path in ems_record_relative_paths(task_request)]
            recorder_paths = paths
            firecam_paths = []
    except (OSError, RecordFolderError, ValueError) as exc:
        return jsonify({"ok": False, "paths": [], "recorder_paths": [], "firecam_paths": [], "detail": str(exc)}), 400
    return jsonify({"ok": True, "paths": paths, "recorder_paths": recorder_paths, "firecam_paths": firecam_paths})


@app.post("/cases/import")
def import_case():
    case_id = str(request.form.get("case_id") or "").strip()
    if not case_id:
        abort(400)
    if not write_selected_case_from_lookup(case_id):
        abort(404)
    anchor = "disaster-form" if str(request.form.get("return_to") or "").strip() == "disaster" else "task-form"
    notice = "replaced" if form_flag_enabled(request.form.get("replace_existing")) else ""
    response = redirect(task_form_url(anchor=anchor, notice=notice))
    response.set_cookie(
        selected_case_cookie_name(),
        g.get("selected_case_token", "1"),
        max_age=SELECTED_CASE_PENDING_MAX_AGE_SECONDS,
        httponly=True,
        samesite="Lax",
        secure=request.is_secure,
    )
    return response


@app.post("/cases/clear")
def clear_imported_case():
    pop_selected_case()
    response = redirect(task_form_url(notice="cleared"))
    if task_entry_console_request():
        response.delete_cookie(selected_case_cookie_name())
    return response


TASK_FORM_NOTICE_LABELS = {
    "cleared": "\u5df2\u6e05\u9664\u8cc7\u6599",
    "replaced": "\u5df2\u6e05\u9664\u8cc7\u6599\u4e26\u5e36\u5165",
}


def task_form_notice() -> str:
    return TASK_FORM_NOTICE_LABELS.get(str(request.args.get("notice") or "").strip(), "")


def task_form_url(*, anchor: str = "", notice: str = "") -> str:
    endpoint = "disaster_task" if str(request.form.get("return_to") or "").strip() == "disaster" else "new_task"
    return url_for(endpoint, notice=notice or None, _anchor=anchor or None)


@app.post("/tasks")
@serialized_task_creation
def create_task():
    task_request = request_from_form(request.form)
    hydrate_volunteer_assist_member(task_request)
    errors = validate_task_form(task_request)
    if errors:
        return render_task_form_from_request(
            task_request,
            form_action=url_for("create_task"),
            submit_label="建立任務",
            cancel_url="",
            recent_tasks=recent_tasks_for_task_form("ems"),
            case_lookup=prepared_case_lookup("ems"),
            form_errors=errors,
            baseline_consumables_loaded=form_flag_enabled(request.form.get("baseline_consumables_loaded")),
            selected_consumable_packages=selected_consumable_packages_from_form(request.form),
            two_vehicle_available=form_flag_enabled(request.form.get("two_vehicle_available")) or task_request.two_vehicle,
        ), 400
    existing = existing_task_for_case(
        task_request.case_id,
        "ems",
        [entry.vehicle for entry in task_request.effective_vehicle_entries()],
    )
    if existing:
        existing_task_id = str(dict(existing.get("task") or {}).get("task_id") or "")
        return redirect(url_for("task_detail", task_id=existing_task_id))
    apply_vehicle_mileage_system_names(task_request, effective_ems_vehicle_records())
    payload = store.create(task_request, auto_start_mode=created_task_auto_start_mode())
    report_public_pc_task_event(payload, "建立任務")
    queue_worker_on_create(task_request.task_id)
    pop_selected_case()
    return redirect(url_for("task_detail", task_id=task_request.task_id))


@app.post("/tasks/disaster")
@serialized_task_creation
def create_disaster_task():
    task_request = request_from_disaster_form(request.form)
    apply_disaster_vehicle_mileage_system_names(task_request, effective_disaster_vehicle_records())
    errors = validate_disaster_task_form(task_request)
    if errors:
        nas_settings = fetch_nas_vehicle_settings() if request_is_local_host() else None
        vehicle_records = effective_disaster_vehicle_records(nas_settings)
        return render_template(
            "disaster_task.html",
            form_action=url_for("create_disaster_task"),
            selected_case=task_form_values(task_request.to_dict()),
            recent_tasks=recent_tasks_for_task_form("disaster"),
            case_lookup=prepared_case_lookup("disaster"),
            person_options=person_options_from_personnel(task_request.personnel),
            **disaster_personnel_display_options(task_request.to_dict(), nas_settings),
            vehicle_options=[record["label"] for record in vehicle_records],
            vehicle_plate_names=vehicle_option_plate_names(vehicle_records),
            disaster_reason_options=DISASTER_REASON_OPTIONS,
            disaster_reason_options_by_type=DISASTER_REASON_OPTIONS_BY_TYPE,
            disaster_action_packages=effective_disaster_action_packages(nas_settings),
            last_vehicle_mileages=last_vehicle_mileages(nas_settings=nas_settings),
            form_errors=errors,
        ), 400
    existing = existing_disaster_task_for_case(task_request.case_id)
    if existing:
        existing_task_id = str(dict(existing.get("task") or {}).get("task_id") or "")
        return redirect(url_for("task_detail", task_id=existing_task_id))
    try:
        folder_results = prepare_disaster_folders(task_request)
    except (OSError, RecordFolderError) as exc:
        nas_settings = fetch_nas_vehicle_settings() if request_is_local_host() else None
        vehicle_records = effective_disaster_vehicle_records(nas_settings)
        return render_template(
            "disaster_task.html",
            form_action=url_for("create_disaster_task"),
            selected_case=task_form_values(task_request.to_dict()),
            recent_tasks=recent_tasks_for_task_form("disaster"),
            case_lookup=prepared_case_lookup("disaster"),
            person_options=person_options_from_personnel(task_request.personnel),
            **disaster_personnel_display_options(task_request.to_dict(), nas_settings),
            vehicle_options=[record["label"] for record in vehicle_records],
            vehicle_plate_names=vehicle_option_plate_names(vehicle_records),
            disaster_reason_options=DISASTER_REASON_OPTIONS,
            disaster_reason_options_by_type=DISASTER_REASON_OPTIONS_BY_TYPE,
            disaster_action_packages=effective_disaster_action_packages(nas_settings),
            last_vehicle_mileages=last_vehicle_mileages(nas_settings=nas_settings),
            form_errors=[f"行車紀錄器資料夾建立失敗：{exc}"],
        ), 400
    payload = store.create(task_request, auto_start_mode=created_task_auto_start_mode())
    for folder in folder_results:
        store.add_event_to_payload(
            payload,
            "disaster_record_folder_ready",
            f"{folder.vehicle}：{folder.status}：{folder.path}",
        )
    store.save_payload(task_request.task_id, payload)
    report_public_pc_task_event(payload, "建立救災任務")
    queue_worker_on_create(task_request.task_id)
    pop_selected_case()
    return redirect(url_for("task_detail", task_id=task_request.task_id))


@app.get("/tasks/<task_id>/edit")
def edit_task(task_id: str):
    try:
        payload = store.get(task_id)
    except FileNotFoundError:
        abort(404)
    payload = refresh_stale_running_task(payload)
    task = dict(payload.get("task") or {})
    if str(task.get("service_type") or "ems").strip().lower() == "disaster":
        return "救災案件不使用救護編輯頁，請返回救災任務明細。", 409
    if task_edit_is_locked(payload):
        return task_edit_lock_message(payload), 409
    selected_case = task_form_values(task)
    nas_settings = fetch_nas_vehicle_settings() if request_is_local_host() else None
    vehicle_records = effective_ems_vehicle_records(nas_settings, settings_loaded=True)
    return render_template(
        "new_task.html",
        form_action=url_for("update_task", task_id=task_id),
        submit_label="儲存修改",
        cancel_url=url_for("task_detail", task_id=task_id),
        recent_tasks=[],
        case_lookup={"cases": [], "case_count": 0, "debug_artifacts": []},
        selected_case=selected_case,
        vehicle_options=[record["label"] for record in vehicle_records],
        vehicle_plate_names=vehicle_option_plate_names(vehicle_records),
        person_options=PERSON_OPTIONS,
        case_reason_options=CASE_REASON_OPTIONS,
        duty_item_options=DUTY_ITEM_OPTIONS,
        duty_item_reason_options=duty_item_reason_options(),
        consumable_options=consumable_inventory_options(),
        default_consumables=dict(task.get("consumables") or {}),
        baseline_consumables_loaded=False,
        selected_consumable_packages=[],
        two_vehicle_available=two_vehicle_option_available(selected_case),
        enforce_mileage_change_limit=False,
        disinfection_item_options=DISINFECTION_ITEM_OPTIONS,
        default_disinfection_items=list(task.get("disinfection_items") or []),
        civilpower_roster=effective_civilpower_roster(),
        frequent_civilpower_member_ids=effective_civilpower_frequent_member_ids(
            nas_settings,
            settings_loaded=True,
        ),
        form_errors=[],
    )


@app.post("/tasks/<task_id>/edit")
def update_task(task_id: str):
    try:
        previous_payload = store.get(task_id)
    except FileNotFoundError:
        abort(404)
    previous_payload = refresh_stale_running_task(previous_payload)
    previous_task = dict(previous_payload.get("task") or {})
    if str(previous_task.get("service_type") or "ems").strip().lower() == "disaster":
        return "救災案件不使用救護編輯頁，請返回救災任務明細。", 409
    if task_edit_is_locked(previous_payload):
        return task_edit_lock_message(previous_payload), 409
    task_request = request_from_form(request.form)
    hydrate_volunteer_assist_member(task_request)
    errors = validate_task_form(task_request, enforce_mileage_change_limit=False)
    if errors:
        return render_task_form_from_request(
            task_request,
            form_action=url_for("update_task", task_id=task_id),
            submit_label="儲存修改",
            cancel_url=url_for("task_detail", task_id=task_id),
            recent_tasks=[],
            case_lookup={"cases": [], "case_count": 0, "debug_artifacts": []},
            form_errors=errors,
            baseline_consumables_loaded=form_flag_enabled(request.form.get("baseline_consumables_loaded")),
            selected_consumable_packages=selected_consumable_packages_from_form(request.form),
            two_vehicle_available=form_flag_enabled(request.form.get("two_vehicle_available")) or task_request.two_vehicle,
            enforce_mileage_change_limit=False,
        ), 400
    previous_request = AmbulanceReturnRequest.from_dict(previous_task)
    apply_vehicle_mileage_system_names(task_request, [
        {"label": entry.vehicle, "ppe_name": entry.mileage_system_name}
        for entry in previous_request.effective_vehicle_entries()
    ])
    apply_vehicle_mileage_system_names(task_request, effective_ems_vehicle_records())
    current_task = task_request.to_dict()
    edit_impact = analyze_task_edit(previous_task, current_task)
    changed_site_keys_for_edit = changed_site_keys(edit_impact)
    site_update_contexts = site_update_contexts_for_task_edit(
        previous_task,
        current_task,
        changed_site_keys_for_edit,
    )
    try:
        payload = store.update_task(
            task_id,
            task_request,
            changed_site_keys=changed_site_keys_for_edit,
            site_update_contexts=site_update_contexts,
            edit_impact=edit_impact,
        )
    except TaskActiveError:
        return "任務正在執行中，請等待完成或先中止登打後再編輯。", 409
    report_public_pc_task_event(payload, "修改任務")
    return redirect(url_for("task_detail", task_id=task_id))


@app.get("/tasks/<task_id>")
def task_detail(task_id: str):
    try:
        payload = store.get(task_id)
    except FileNotFoundError:
        payload = materialize_public_pc_report_task(task_id)
        if payload is None:
            abort(404)
    payload = sync_local_public_pc_task_from_nas(task_id, payload)
    payload = refresh_stale_running_task(payload)
    return render_template("task_detail.html", payload=task_failure_stage_view(payload), site_can_run_individually=site_can_run_individually)


@app.post("/tasks/<task_id>/confirm-case-closed")
def confirm_ems_case_closed(task_id: str):
    try:
        payload = store.get(task_id)
    except FileNotFoundError:
        abort(404)
    payload = refresh_stale_running_task(payload)
    if str((payload.get("task") or {}).get("service_type") or "ems").strip().lower() == "disaster":
        return "救災任務不需要救護結案確認。", 409
    if task_payload_is_active(payload):
        return "任務正在執行中，無法變更結案確認。", 409
    if not payload.get("ems_case_closed_confirmed"):
        expected_payload = deepcopy(payload)
        payload["ems_case_closed_confirmed"] = True
        store.add_event_to_payload(payload, "ems_case_closed_confirmed", "已確認救護案件結案")
        if not store.save_payload_if_unchanged(task_id, expected_payload, payload):
            return "任務內容或執行狀態已變更，請重新載入後再確認結案。", 409
        report_public_pc_task_event(payload, "確認救護案件已結案")
    return redirect(url_for("task_detail", task_id=task_id))


@app.post("/tasks/<task_id>/delete")
def delete_task(task_id: str):
    return_endpoint = (
        "disaster_task"
        if str(request.form.get("return_to") or "").strip().lower() == "disaster"
        else "new_task"
    )
    try:
        store.delete(task_id)
    except TaskActiveError:
        return "任務正在執行中，請先中止登打再刪除。", 409
    except FileNotFoundError:
        abort(404)
    return redirect(url_for(return_endpoint))


@app.post("/tasks/<task_id>/run")
def run_task(task_id: str):
    try:
        payload = store.get(task_id)
    except FileNotFoundError:
        abort(404)
    payload = refresh_stale_running_task(payload)
    if status_class(effective_task_status(payload)) == "complete":
        return "任務已全部完成；如需修正，請先編輯內容產生待更新站別。", 409
    if task_payload_is_active(payload):
        store.set_overall_status(
            task_id,
            active_task_status(payload),
            "已有登打流程執行中，請等待完成，或先按「中止登打」再重試。",
        )
        return redirect(url_for("task_detail", task_id=task_id))
    reconciliation_detail = vehicle_reconciliation_run_block_detail(payload)
    if reconciliation_detail:
        return reconciliation_detail, 409
    payload = hydrate_task_mileage_system_names(task_id, payload)
    if task_payload_is_active(payload):
        return "任務已排隊或開始執行，請重新載入目前狀態。", 409
    mode = effective_task_execution_mode()
    if mode == "desktop_fast":
        report_public_pc_task_event(payload, f"按下{task_site_count_label(payload.get('task') or {})}登打")
        desktop_runner.start_existing(task_id)
        return redirect(url_for("task_detail", task_id=task_id))
    if mode == "worker_queue":
        try:
            queue_task_for_worker(task_id)
        except WorkerClaimConflictError as exc:
            return exc.detail, 409
        return redirect(url_for("task_detail", task_id=task_id))
    runner.start_existing(task_id)
    return redirect(url_for("task_detail", task_id=task_id))


def task_site_run_redirect(task_id: str):
    return_service = str(request.form.get("return_service") or "").strip().lower()
    if return_service == "ems":
        return redirect(url_for("admin_ems"))
    if return_service == "disaster":
        return redirect(url_for("admin_disaster"))
    if return_service == "public_pc":
        return redirect(url_for("admin_public_pc"))
    return redirect(url_for("task_detail", task_id=task_id))


@app.post("/tasks/<task_id>/sites/<site_key>/run")
def run_task_site(task_id: str, site_key: str):
    if site_key not in VALID_SITE_KEYS:
        abort(404)
    try:
        payload = store.get(task_id)
    except FileNotFoundError:
        payload = materialize_public_pc_report_task(task_id)
        if payload is None:
            abort(404)
    payload = refresh_stale_running_task(payload)
    return_service = str(request.form.get("return_service") or "").strip().lower()
    if site_key == "fuel_record" and not task_has_fuel_record(payload.get("task") or {}):
        store.set_overall_status(task_id, "desktop_fast_unavailable", "此任務未勾選加油紀錄，已略過加油登打。")
        return task_site_run_redirect(task_id)
    if task_payload_is_active(payload):
        store.set_overall_status(
            task_id,
            active_task_status(payload),
            "已有登打流程執行中，請等待完成，或先按「中止登打」再重試。",
        )
        return task_site_run_redirect(task_id)
    reconciliation_detail = vehicle_reconciliation_run_block_detail(payload, site_key)
    if reconciliation_detail:
        return reconciliation_detail, 409
    if return_service in {"ems", "disaster", "public_pc"}:
        payload = mark_public_pc_report_retry_task(task_id, payload)
        if task_payload_is_active(payload):
            return "任務已排隊或開始執行，請重新載入目前狀態。", 409
    payload = hydrate_task_mileage_system_names(task_id, payload)
    if task_payload_is_active(payload):
        return "任務已排隊或開始執行，請重新載入目前狀態。", 409
    mode = effective_task_execution_mode()
    if mode == "desktop_fast":
        report_public_pc_task_event(payload, f"按下單站登打：{site_display_name(site_key)}")
        desktop_runner.start_site(task_id, site_key)
    elif mode == "worker_queue":
        try:
            queue_task_for_worker(task_id, run_site_key=site_key)
        except WorkerClaimConflictError as exc:
            return exc.detail, 409
    else:
        store.set_overall_status(
            task_id,
            "desktop_fast_unavailable",
            "單站登打只能在本機網頁使用；手機/NAS 請使用多站登打或公務電腦 worker。",
        )
    sync_public_pc_report_retry_task(
        store.get(task_id),
        action=f"後台重新送出{site_display_name(site_key)}",
        detail=f"後台重新送出{site_display_name(site_key)}，已排入公務電腦處理。",
    )
    return task_site_run_redirect(task_id)


@app.post("/tasks/<task_id>/sites/<site_key>/vehicle-candidate")
def select_site_vehicle_candidate(task_id: str, site_key: str):
    if site_key not in VALID_SITE_KEYS:
        abort(404)
    vehicle_key = str(request.form.get("vehicle_key") or "").strip()
    candidate_vehicle = str(request.form.get("candidate_vehicle") or "").strip()
    expected_token = site_vehicle_candidate_token(
        task_id,
        site_key,
        vehicle_key,
        candidate_vehicle,
    )
    if not expected_token:
        return "候選車輛確認功能缺少安全設定，請先設定 WORKER_TOKEN。", 503
    supplied_token = str(request.form.get("candidate_token") or "").strip()
    if not hmac.compare_digest(supplied_token, expected_token):
        abort(403)
    try:
        payload = store.get(task_id)
    except FileNotFoundError:
        payload = materialize_public_pc_report_task(task_id)
        if payload is None:
            abort(404)
    payload = refresh_stale_running_task(payload)
    if task_payload_is_active(payload):
        return "任務已排入佇列或正在執行中，無法變更查找車輛。", 409
    try:
        payload = store.select_site_vehicle_candidate(
            task_id,
            site_key,
            vehicle_key,
            candidate_vehicle,
        )
    except TaskActiveError:
        return "任務正在執行中，無法變更候選車輛。", 409
    except SiteCompletionConflictError as exc:
        return str(exc), 409
    except (FileNotFoundError, KeyError):
        abort(404)
    return_service = str(request.form.get("return_service") or "").strip().lower()
    if return_service in {"ems", "disaster", "public_pc"}:
        payload = mark_public_pc_report_retry_task(task_id, payload)
    action = f"確認{site_display_name(site_key)}查找車輛：{candidate_vehicle}"
    report_public_pc_task_event(
        payload,
        action,
    )
    sync_public_pc_report_retry_task(
        payload,
        action=action,
        detail=f"系統車輛：{vehicle_key}；已選擇查找車輛：{candidate_vehicle}，請重新送出此站。",
    )
    return task_site_run_redirect(task_id)


@app.post("/tasks/<task_id>/sites/<site_key>/complete")
def complete_site(task_id: str, site_key: str):
    vehicle_key = str(request.form.get("vehicle_key") or "").strip()
    expected_token = site_manual_complete_token(task_id, site_key, vehicle_key)
    if not expected_token:
        return "人工確認功能缺少安全設定，請先設定 WORKER_TOKEN。", 503
    supplied_token = str(request.form.get("confirmation_token") or "").strip()
    if not hmac.compare_digest(supplied_token, expected_token):
        abort(403)
    confirmed_existing_mileage = form_flag_enabled(request.form.get("confirmed_existing_mileage"))
    try:
        try:
            payload = store.get(task_id)
        except FileNotFoundError:
            payload = materialize_public_pc_report_task(task_id)
            if payload is None:
                abort(404)
        if confirmed_existing_mileage and task_payload_is_active(payload):
            return "已有登打流程排隊或執行中，請等待完成後再人工核對。", 409
        payload = store.mark_site_completed(
            task_id, site_key, vehicle_key=vehicle_key, confirmed_existing_mileage=confirmed_existing_mileage,
        )
        payload = mark_public_pc_report_retry_task(task_id, payload)
    except SiteCompletionConflictError as exc:
        return str(exc), 409
    except (FileNotFoundError, KeyError):
        abort(404)
    report_public_pc_task_event(payload, f"人工確認站別完成：{site_display_name(site_key)}")
    sync_public_pc_report_retry_task(
        payload, action=f"人工確認站別完成：{site_display_name(site_key)}",
        detail=str(payload["site_statuses"][site_key].get("detail") or "使用者已人工確認完成。"),
    )
    return task_site_run_redirect(task_id)


@app.post("/tasks/<task_id>/abort")
def abort_task(task_id: str):
    lock_before = manual_task_lock_snapshot(artifacts_dir)
    if lock_before.get("guard_busy"):
        return "本機執行鎖正在更新，為避免中止錯誤任務，請稍後再試。", 409
    try:
        payload = store.get(task_id)
    except FileNotFoundError:
        abort(404)
    lock_after = manual_task_lock_snapshot(artifacts_dir)
    if lock_after.get("guard_busy"):
        return "本機執行鎖正在更新，為避免中止錯誤任務，請稍後再試。", 409
    lock_before_identity = (
        str(lock_before.get("owner") or "").strip(),
        str(lock_before.get("task_id") or "").strip(),
        str(lock_before.get("started_at") or "").strip(),
    )
    lock_after_identity = (
        str(lock_after.get("owner") or "").strip(),
        str(lock_after.get("task_id") or "").strip(),
        str(lock_after.get("started_at") or "").strip(),
    )
    if lock_before_identity != lock_after_identity:
        return "任務執行租約已變更，為避免中止新一輪登打，本次未執行中止。", 409
    lease_owner = task_execution_lease_owner(payload, lock_before)
    active_owner = lock_before_identity[0]
    if active_owner and not lease_owner:
        return "目前執行中的是另一筆任務，未中止也未關閉其瀏覽器。", 409
    initial_queue_state = worker_queue_state(payload)
    expected_claim_id = str(initial_queue_state.get("claim_id") or "").strip()
    expected_queue_id = str(initial_queue_state.get("queue_id") or "").strip()
    marker_identity: dict[str, str] = {}
    abort_committed = False

    def clear_abort_marker() -> None:
        marker_owner = marker_identity.get("owner", "")
        if marker_owner:
            clear_task_cancellation(
                artifacts_dir,
                task_id,
                execution_owner=marker_owner,
                claim_id=marker_identity.get("claim_id", ""),
            )

    def abort_current_generation() -> None:
        nonlocal abort_committed
        store.get(task_id)
        marker_claim_id = expected_claim_id if lease_owner.startswith("worker-manual:") else ""
        if lease_owner:
            request_task_cancellation(
                artifacts_dir,
                task_id,
                execution_owner=lease_owner,
                claim_id=marker_claim_id,
            )
            marker_identity.update(owner=lease_owner, claim_id=marker_claim_id)
        store.abort_running_task(
            task_id,
            "使用者中止登打。",
            execution_lease_active=bool(lease_owner),
            expected_claim_id=expected_claim_id,
            expected_queue_id=expected_queue_id,
        )
        abort_committed = True
        if lease_owner.startswith(("desktop_fast:", "desktop-fast:", "worker-manual:")):
            try:
                cleanup_active_worker_browsers()
            except Exception as exc:
                print(f"[worker] abort browser cleanup deferred task={task_id}: {exc}", flush=True)

    try:
        if lease_owner:
            lease_still_matches = run_with_manual_task_lock_owner(
                artifacts_dir,
                lease_owner,
                task_id,
                abort_current_generation,
                clear_after=lease_owner.startswith(("desktop_fast:", "desktop-fast:")),
                expected_started_at=lock_before.get("started_at"),
            )
        else:
            lease_still_matches = run_with_manual_task_lock_absent(
                artifacts_dir,
                abort_current_generation,
            )
    except FileNotFoundError:
        if not abort_committed:
            clear_abort_marker()
        abort(404)
    except WorkerClaimConflictError as exc:
        if not abort_committed:
            clear_abort_marker()
        return exc.detail, 409
    except (OSError, ValueError) as exc:
        print(f"[worker] abort signal or guarded mutation failed task={task_id}: {exc}", flush=True)
        if abort_committed:
            return "任務已完成中止，但本機執行鎖尚未清除；已保留中止訊號阻止舊流程繼續寫入，請稍後重試或重啟 Worker。", 503
        clear_abort_marker()
        return "無法建立中止訊號或安全更新任務，為避免狀態與實際執行不一致，本次未中止也未關閉瀏覽器，請稍後再試。", 503
    if not lease_still_matches:
        clear_abort_marker()
        return "任務執行租約已變更，為避免中止新一輪登打，本次未執行中止。", 409
    return redirect(url_for("task_detail", task_id=task_id))


@app.get("/status")
def status():
    primary_worker_id = nas_task_dispatch_primary_worker()
    return jsonify(
        {
            "ok": True,
            "status": runner.latest_status_text(),
            "version": package_version(),
            "task_dispatch": {
                "mode": "compatible_workers" if primary_worker_id is None else
                        "primary_only" if primary_worker_id else "blocked",
                "primary_worker_id": primary_worker_id or "",
            },
            "host": request.host,
            "desktop_fast_mode": os.getenv("DESKTOP_FAST_MODE", "auto"),
            "effective_mode": effective_task_execution_mode(),
            "app_dir": str(Path(__file__).resolve().parent),
            "default_consumables": list(DEFAULT_CONSUMABLES),
            "consumable_top_names": [item["name"] for item in consumable_inventory_options()[:5]],
        }
    )


@app.post("/api/credential-sync")
def credential_sync():
    if not credential_sync_receiver_enabled():
        abort(404)
    if not credential_sync_authorized():
        return jsonify({"ok": False, "error": "forbidden"}), 403
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"ok": False, "error": "invalid_json"}), 400
    accounts = credential_sync_accounts_from_payload(data)
    if not accounts:
        return jsonify({"ok": False, "error": "missing_credentials"}), 400
    ack_id = str(data.get("sync_code") or data.get("event_id") or uuid4())
    try:
        sealed_payload = seal_credential_payload(data, credential_envelope_secret())
    except CredentialEnvelopeError as exc:
        return jsonify({"ok": False, "error": "credential_sealing_unavailable", "detail": str(exc)}), 503
    relay_record = {
        "request_id": ack_id,
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "updated_at": datetime.now().isoformat(timespec="seconds"),
        "status": "pending",
        "source_host": request.host,
        "account_count": len(accounts),
        "account_names": credential_sync_account_names(accounts),
        "account_profiles": credential_sync_account_profiles(accounts),
        "sealed_payload": sealed_payload,
    }
    with _credential_sync_relay_lock:
        result = _enqueue_credential_sync_relay_unlocked(relay_record)
        if result == "full":
            return jsonify({"ok": False, "error": "credential_sync_queue_full"}), 503
        if result == "queued":
            _record_credential_sync_attempt_unlocked(relay_record)
    return jsonify({"ok": True, "ack_id": ack_id, "count": len(accounts), "queued": True})


@app.post("/api/sinposmart/events")
def sinposmart_events():
    if not credential_sync_receiver_enabled():
        abort(404)
    if not credential_sync_authorized():
        return jsonify({"ok": False, "error": "forbidden"}), 403
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"ok": False, "error": "invalid_json"}), 400
    event = sinposmart_store().upsert_event(data)
    settle_unreturned_cancellation(event)
    return jsonify({"ok": True, "ack_id": event["event_id"], "fire_day": event["fire_day"]})


@app.post("/api/sinposmart/diagnostics/<digest>")
def sinposmart_diagnostic_upload(digest: str):
    if not credential_sync_receiver_enabled():
        abort(404)
    if not credential_sync_authorized():
        return jsonify({"ok": False, "error": "forbidden"}), 403
    limit = 8 * 1024 * 1024
    if request.content_length is not None and request.content_length > limit:
        return jsonify({"ok": False, "error": "diagnostic_too_large"}), 413
    if request.mimetype != "application/zip":
        return jsonify({"ok": False, "error": "invalid_diagnostic"}), 400
    body = request.stream.read(limit + 1)
    if len(body) > limit:
        return jsonify({"ok": False, "error": "diagnostic_too_large"}), 413
    try:
        metadata = sinposmart_store().save_diagnostic(body, digest)
    except ValueError:
        return jsonify({"ok": False, "error": "invalid_diagnostic"}), 400
    except OSError:
        return jsonify({"ok": False, "error": "diagnostic_unavailable"}), 503
    return jsonify({"ok": True, "ack_id": metadata["sha256"], "fire_day": metadata["fire_day"]})


@app.get("/admin/sinposmart/diagnostics/<fire_day>/<digest>.zip")
def sinposmart_diagnostic_download(fire_day: str, digest: str):
    try:
        path = sinposmart_store(create=False).diagnostic_path(fire_day, digest)
    except ValueError:
        abort(404)
    if not path.is_file():
        abort(404)
    response = send_from_directory(path.parent, path.name, as_attachment=True,
                                   download_name=f"issue_report_{digest[:16]}.zip", mimetype="application/zip")
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


@app.get("/api/sinposmart/identity")
def sinposmart_identity():
    if not credential_sync_authorized():
        abort(403)
    try:
        with _public_pc_report_lock:
            server = _worker_server_identity_unlocked()
    except OSError:
        return jsonify({"ok": False, "error": "heartbeat_unavailable"}), 503
    response = jsonify({"ok": True, "server": server})
    response.headers["Cache-Control"] = "no-store"
    return response


@app.post("/api/sinposmart/heartbeat")
def sinposmart_heartbeat():
    if not credential_sync_authorized():
        abort(403)
    if request.content_length is not None and request.content_length > 4096:
        return jsonify({"ok": False, "error": "heartbeat_too_large"}), 413
    body = request.stream.read(4097)
    if len(body) > 4096:
        return jsonify({"ok": False, "error": "heartbeat_too_large"}), 413
    try:
        data = json.loads(body)
    except (ValueError, UnicodeError):
        return jsonify({"ok": False, "error": "invalid_heartbeat"}), 400
    received_at = datetime.now().astimezone()
    try:
        with _public_pc_report_lock:
            server = _worker_server_identity_unlocked()
        accepted = duty_gui_heartbeat_store().upsert(data, server_instance_id=server["instance_id"], now=received_at)
    except ValueError:
        return jsonify({"ok": False, "error": "invalid_heartbeat"}), 400
    except OSError:
        return jsonify({"ok": False, "error": "heartbeat_unavailable"}), 503
    response = jsonify({"ok": True, "accepted": accepted, "server": server,
                        "received_at": received_at.isoformat(timespec="seconds")})
    response.headers["Cache-Control"] = "no-store"
    return response


@app.get("/api/sinposmart/health")
def sinposmart_health():
    # The public admin page has the same read-only policy; no browser-side secret.
    health = duty_gui_health_view()
    response = jsonify({"ok": True, **health, "notice_collection": sinposmart_notice_view(health),
                        "notice_credentials": notice_credentials_admin_view(str((health.get("gui") or {}).get("workstation") or ""))})
    response.headers["Cache-Control"] = "no-store"
    return response


@app.get("/api/sinposmart/notice-credentials/<workstation>")
def sinposmart_notice_credentials(workstation: str):
    if not credential_sync_authorized():
        abort(403)
    try:
        with _credential_sync_relay_lock:
            record = read_notice_credentials_command(workstation)
            command = notice_credentials_public_record(record) if record else None
            if record.get("status") == "pending":
                payload = open_credential_payload(record["sealed_payload"], credential_envelope_secret())
                if any(payload.get(key) != record.get(key) for key in ("request_id", "workstation", "account")):
                    raise ValueError("invalid_notice_credentials")
                command["password"] = payload["password"]
        return notice_credentials_response({"request": command})
    except (OSError, ValueError, KeyError, TypeError):
        return jsonify({"ok": False, "error": "notice_credentials_unavailable"}), 503


@app.post("/api/sinposmart/notice-credentials/<workstation>/ack")
def sinposmart_notice_credentials_ack(workstation: str):
    if not credential_sync_authorized():
        abort(403)
    if request.content_length is not None and request.content_length > 4096:
        abort(413)
    data = request.get_json(silent=True)
    if (not isinstance(data, dict) or not isinstance(data.get("status"), str)
            or data["status"] not in {"stored", "verified", "failed"}):
        abort(400)
    code = data.get("result_code", "")
    if not isinstance(code, str) or code not in {"", "storage_failed", "receipt_failed", "verification_failed", "verification_interrupted"}:
        abort(400)
    try:
        with _credential_sync_relay_lock:
            record = read_notice_credentials_command(workstation)
            if not record or record.get("request_id") != data.get("request_id"):
                abort(409)
            status, wanted = record["status"], data["status"]
            allowed = ((status == "pending" and wanted in {"stored", "failed"})
                       or (status == "stored" and wanted in {"stored", "verified", "failed"})
                       or status == wanted or (status in {"verified", "failed"} and wanted == "stored"))
            if not allowed:
                abort(409)
            if status not in {"verified", "failed"}:
                record.update(status=wanted, result_code=code,
                              updated_at=datetime.now().astimezone().isoformat(timespec="seconds"))
                record.pop("sealed_payload", None)
                write_json_atomic(notice_credentials_command_path(workstation), record)
        return notice_credentials_response({"request": notice_credentials_public_record(record)}, acknowledged=True)
    except (OSError, ValueError, TypeError):
        return jsonify({"ok": False, "error": "notice_credentials_unavailable"}), 503


@app.get("/admin/vehicles")
def admin_vehicles():
    if request_is_local_host():
        return render_local_vehicle_settings()
    return render_vehicle_settings()


@app.get("/admin/disaster-vehicles")
def admin_disaster_vehicles():
    if request_is_local_host():
        return render_local_disaster_vehicle_settings()
    return render_disaster_vehicle_settings()


@app.post("/admin/disaster-vehicles")
def save_disaster_vehicle_option():
    if request_is_local_host():
        command = {
            "operation": "save_disaster_vehicle",
            "label": str(request.form.get("label") or "").strip(),
            "ppe_name": str(request.form.get("ppe_name") or "").strip(),
            "recorder_code": str(request.form.get("recorder_code") or "").strip(),
            "vehicle_type": VEHICLE_TYPE_CUSTOM,
        }
        return render_local_disaster_vehicle_command_result(
            command,
            form_values=command,
            success_message=f"已將 {command['label'] or '救災車輛'} 同步到 NAS",
        )
    label = str(request.form.get("label") or "").strip()
    ppe_name = str(request.form.get("ppe_name") or "").strip()
    recorder_code = str(request.form.get("recorder_code") or "").strip()
    vehicle_type = VEHICLE_TYPE_CUSTOM
    try:
        with _vehicle_settings_sync_lock:
            save_disaster_vehicle_record(
                label,
                ppe_name,
                recorder_code,
                artifacts_dir,
                vehicle_type=vehicle_type,
            )
    except ValueError as exc:
        return render_disaster_vehicle_settings(errors=[str(exc)]), 400
    return render_disaster_vehicle_settings(message=f"已儲存 {label}")


@app.post("/admin/disaster-vehicles/delete")
def delete_disaster_vehicle_option():
    if request_is_local_host():
        label = str(request.form.get("label") or "").strip()
        return render_local_disaster_vehicle_command_result(
            {"operation": "delete_disaster_vehicle", "label": label},
            success_message=f"已從 NAS 刪除 {label}",
        )
    label = str(request.form.get("label") or "").strip()
    with _vehicle_settings_sync_lock:
        deleted = delete_disaster_vehicle_record(label, artifacts_dir)
    if not deleted:
        return render_disaster_vehicle_settings(errors=["內建救災車不能刪除"]), 400
    return render_disaster_vehicle_settings(message=f"已刪除 {label}")


@app.post("/admin/disaster-vehicles/mileage-query")
def request_disaster_vehicle_mileage_query():
    return submit_manual_vehicle_mileage_query(
        "disaster",
        str(request.form.get("ppe_name") or ""),
    )


@app.post("/admin/disaster-vehicles/action-packages")
def save_disaster_action_package_options():
    if request_is_local_host():
        values = str(request.form.get("action_packages") or "").splitlines()
        command = {"operation": "save_disaster_action_packages", "action_packages": values}
        return render_local_disaster_vehicle_command_result(
            command,
            form_values={"action_packages": "\n".join(values)},
            success_message="已將處理情形套餐同步到 NAS",
        )
    values = str(request.form.get("action_packages") or "").splitlines()
    with _vehicle_settings_sync_lock:
        save_disaster_action_packages(values, artifacts_dir)
    return render_disaster_vehicle_settings(message="已儲存處理情形套餐")


def vehicle_records_with_daily_mileage(
    records: list[dict[str, object]],
    snapshot: Mapping[str, object] | None = None,
    manual_refresh_commands: list[Mapping[str, object]] | None = None,
    manual_refresh_errors: Mapping[str, object] | None = None,
) -> list[dict[str, object]]:
    effective_snapshot = (
        normalize_vehicle_mileage_snapshot(snapshot) or unavailable_vehicle_mileage_snapshot()
        if snapshot is not None
        else read_daily_vehicle_mileage_snapshot()
    )
    commands = (
        normalize_manual_refresh_commands(manual_refresh_commands)
        if manual_refresh_commands is not None
        else read_manual_refresh_commands()
    )
    error_messages = dict(manual_refresh_errors or {})
    decorated: list[dict[str, object]] = []
    for raw_record in records:
        record = dict(raw_record)
        mileage_record = vehicle_mileage_snapshot_record(effective_snapshot, record.get("ppe_name"))
        query_command = manual_refresh_command_for(
            MANUAL_REFRESH_KIND_VEHICLE_MILEAGE,
            record.get("ppe_name"),
            commands=commands,
        )
        query_key = manual_refresh_command_key(
            MANUAL_REFRESH_KIND_VEHICLE_MILEAGE,
            record.get("ppe_name"),
        )
        mileage = str((mileage_record or {}).get("mileage") or "").strip()
        record["daily_mileage"] = mileage
        record["daily_mileage_label"] = f"{mileage} km" if mileage else "尚無資料"
        record["daily_mileage_status"] = daily_vehicle_mileage_status_label(mileage_record)
        record["manual_mileage_query_active"] = manual_refresh_command_is_active(query_command)
        record["manual_mileage_query_message"] = manual_refresh_error_message(query_command) or str(
            error_messages.get(query_key) or ""
        )
        decorated.append(record)
    return decorated


def daily_vehicle_mileage_status_label(record: Mapping[str, object] | None) -> str:
    if not isinstance(record, Mapping):
        return "尚未同步"
    status = str(record.get("status") or "")
    attempted_at = str(record.get("last_attempted_at") or "").replace("T", " ")
    success_at = str(record.get("last_success_at") or "").replace("T", " ")
    detail = str(record.get("detail") or "").strip()
    if status == DAILY_VEHICLE_MILEAGE_SYNCED:
        return f"PPE 同步｜{success_at or attempted_at or '完成'}"
    if status == DAILY_VEHICLE_MILEAGE_NO_RECORD:
        return f"PPE 同步｜尚無紀錄｜{attempted_at or '完成'}"
    if status == DAILY_VEHICLE_MILEAGE_FAILED:
        return f"PPE 同步失敗｜{attempted_at or '待重試'}{f'｜{detail}' if detail else ''}"
    return "尚未同步"


def render_disaster_vehicle_settings(
    *,
    vehicles: list[dict[str, object]] | None = None,
    action_packages: list[str] | None = None,
    errors: list[str] | None = None,
    message: str = "",
    settings_revision: str = "",
    sync_source: str = "",
    pending_sync_commands: list[dict[str, str]] | None = None,
    form_values: Mapping[str, object] | None = None,
    daily_vehicle_mileage_snapshot: Mapping[str, object] | None = None,
    manual_refresh_commands: list[Mapping[str, object]] | None = None,
    manual_refresh_errors: Mapping[str, object] | None = None,
):
    records = vehicles if vehicles is not None else load_disaster_vehicle_records(artifacts_dir)
    commands = (
        normalize_manual_refresh_commands(manual_refresh_commands)
        if manual_refresh_commands is not None
        else read_manual_refresh_commands()
    )
    return render_template(
        "admin_disaster_vehicles.html",
        vehicles=vehicle_records_with_daily_mileage(
            records,
            daily_vehicle_mileage_snapshot,
            commands,
            manual_refresh_errors,
        ),
        action_packages=action_packages if action_packages is not None else load_disaster_action_packages(artifacts_dir),
        errors=errors or [],
        message=message,
        settings_revision=settings_revision,
        sync_source=sync_source,
        pending_sync_commands=pending_sync_commands or [],
        form_values=dict(form_values or {}),
        refresh_manual_queries=any(manual_refresh_command_is_active(command) for command in commands),
    )


install_overtime(app, lambda: artifacts_dir, lambda: remote_update_admin_token(), lambda: credential_sync_authorized())


@app.get("/admin/public-pc")
def admin_public_pc():
    return render_admin_public_pc()


@app.get("/admin/disaster")
def admin_disaster():
    return render_admin_public_pc(locked_service="disaster")


@app.get("/admin/ems")
def admin_ems():
    return render_admin_public_pc(locked_service="ems")


def admin_task_reports() -> list[dict]:
    if has_request_context():
        g._admin_public_pc_task_snapshots = None
    reports = reconcile_public_pc_report_retries(public_pc_reports())
    if public_pc_reporting_enabled():
        return reports
    known_ids = {str(item.get("task_id") or dict(item.get("task") or {}).get("task_id") or "") for item in reports}
    task_snapshots = store.list_recent_read_only(limit=None)
    if has_request_context():
        g._admin_public_pc_task_snapshots = {
            str(payload["task"].get("task_id") or ""): payload
            for payload in task_snapshots if isinstance(payload.get("task"), dict)
        }
    snapshots = _recent_public_pc_reports(task_snapshots, datetime.now())
    for payload in snapshots:
        task = payload.get("task")
        if not isinstance(task, dict) or not isinstance(payload.get("site_statuses"), dict):
            continue
        task_id = str(task.get("task_id") or "").strip()
        if not task_id or task_id in known_ids:
            continue
        reports.append({
            **payload,
            "task_id": task_id,
            "title": task_title(task),
            "operator": "區網登打",
            "worker_id": worker_queue_state(payload).get("worker_id", ""),
            "report_origin": "nas",
            "events": [{**event, "action": event.get("action") or status_label(event.get("status"))}
                       for event in payload.get("events") or [] if isinstance(event, dict)],
        })
        known_ids.add(task_id)
    return sorted(reports, key=lambda item: str(item.get("updated_at") or ""), reverse=True)


def _admin_render_task_snapshot(task_id: str) -> dict:
    snapshots = getattr(g, "_admin_public_pc_task_snapshots", None) if has_request_context() else None
    if snapshots is None:
        return store.get(task_id)
    # These snapshots were read after reconciliation; only this render reuses them.
    if task_id not in snapshots:
        raise FileNotFoundError(task_id)
    return snapshots[task_id]


def task_site_login_accounts(payload: Mapping[str, object]) -> dict[str, str]:
    def public_summary(value: object) -> str:
        return re.sub(r"\b[A-Za-z][0-9]{9}\b", lambda match: mask_login_account(match.group()),
                      compact_login_account_summary(str(value or "")))

    def audit_summary(detail: object) -> str:
        summaries = []
        for audit in re.findall(r"登入帳號：[^\r\n。]+", str(detail or "")):
            parts = audit.partition("=")[2].split("，", 2)
            if len(parts) == 3:
                summary = f"{parts[2].strip()}（{parts[1].strip()}）"
            elif len(parts) == 2:
                summary = parts[1].strip()
            else:
                continue
            summary = public_summary(summary)
            if summary and summary not in summaries:
                summaries.append(summary)
        return "；".join(summaries)

    task = payload.get("task") if isinstance(payload.get("task"), Mapping) else {}
    statuses = payload.get("site_statuses") if isinstance(payload.get("site_statuses"), Mapping) else {}
    attempts = payload.get("site_attempts") if isinstance(payload.get("site_attempts"), Mapping) else {}
    reported = payload.get("site_login_accounts") if isinstance(payload.get("site_login_accounts"), Mapping) else {}
    summaries = {}
    for site_key, _title in task_site_display_pairs(dict(task), dict(statuses)):
        site = statuses.get(site_key) if isinstance(statuses.get(site_key), Mapping) else {}
        prior_accounts = {}
        history = attempts.get(site_key) if isinstance(attempts.get(site_key), list) else []
        for attempt in sorted((item for item in history if isinstance(item, Mapping)), key=_public_pc_event_time):
            summary = audit_summary(attempt.get("detail"))
            if summary:
                prior_accounts[str(attempt.get("vehicle_key") or "")] = summary
        vehicles = site.get("vehicle_results") if isinstance(site.get("vehicle_results"), Mapping) else {}
        vehicle_accounts = {}
        for vehicle, result in vehicles.items():
            if isinstance(result, Mapping):
                summary = audit_summary(result.get("detail")) or prior_accounts.get(str(vehicle), "")
                vehicle_accounts[str(vehicle)] = summary
        if any(vehicle_accounts.values()):
            unique_accounts = set(vehicle_accounts.values())
            summary = (next(iter(unique_accounts)) if len(unique_accounts) == 1 else
                       "；".join(f"{vehicle}：{account or '尚未回報'}" for vehicle, account in vehicle_accounts.items()))
            current_accounts = audit_summary(site.get("detail")).split("；")
            unassigned = [account for account in current_accounts if account and account not in unique_accounts]
            if unassigned:
                summary += "；目前：" + "；".join(unassigned)
        else:
            summary = audit_summary(site.get("detail")) or prior_accounts.get("", "")
        summaries[site_key] = summary or public_summary(reported.get(site_key)) or "尚未回報"
    return summaries


def render_admin_public_pc(*, locked_service: str = ""):
    reports = admin_task_reports()
    # Reconciliation above may update reports. Share only this render's final views.
    g._admin_public_pc_event_views = {}
    csrf_token = remote_update_csrf_token()
    admin_token = remote_update_admin_token()
    worker_health_enabled = not public_pc_reporting_enabled()
    remote_update_enabled = worker_health_enabled and bool(csrf_token) and bool(admin_token)
    result_filter = str(request.args.get("result") or "all").strip().lower()
    if result_filter not in {"all", "success", "failed"}:
        result_filter = "all"
    service_filter = locked_service or str(request.args.get("service") or "all").strip().lower()
    if service_filter not in {"all", "disaster", "ems"}:
        service_filter = "all"
    service_counts = {
        "all": len(reports),
        "disaster": sum(public_pc_report_service_type(item) == "disaster" for item in reports),
        "ems": sum(public_pc_report_service_type(item) == "ems" for item in reports),
    }
    service_reports = (
        reports
        if service_filter == "all"
        else [item for item in reports if public_pc_report_service_type(item) == service_filter]
    )
    report_counts = {
        "all": len(service_reports),
        "success": sum(public_pc_report_result(item) == "success" for item in service_reports),
        "failed": sum(public_pc_report_result(item) == "failed" for item in service_reports),
    }
    visible_reports = (
        service_reports
        if result_filter == "all"
        else [item for item in service_reports if public_pc_report_result(item) == result_filter]
    )
    retry_sites_by_task = {}
    active_task_ids = set()
    lock_snapshot = manual_task_lock_snapshot(artifacts_dir) if visible_reports else {}
    for item in visible_reports:
        task = item.get("task") if isinstance(item.get("task"), dict) else {}
        task_id = str(task.get("task_id") or item.get("task_id") or "").strip()
        if task_id:
            retry_payload = item
            if item.get("report_origin") != "nas":
                try:
                    retry_payload = _admin_render_task_snapshot(task_id)
                except FileNotFoundError:
                    pass
            if task_payload_is_active(retry_payload, lock_snapshot=lock_snapshot):
                active_task_ids.add(task_id)
                retry_sites_by_task[task_id] = []
                continue
            retry_sites = admin_retryable_site_keys(item)
            if retry_sites is not None:
                retry_sites_by_task[task_id] = retry_sites
    return render_template(
        "admin_public_pc.html",
        reports=visible_reports,
        report_counts=report_counts,
        result_filter=result_filter,
        service_counts=service_counts,
        service_filter=service_filter,
        service_filter_locked=bool(locked_service),
        admin_base_url=request.path,
        admin_page_title={
            "disaster": "SinpoSmart - 救災後台",
            "ems": "SinpoSmart - 救護後台",
        }.get(locked_service, "SinpoSmart - 救災救護Worker 後台"),
        version_info=worker_admin_version_info(reports),
        auto_repair_enabled=auto_repair.enabled(),
        worker_health=worker_heartbeat_admin_view(reports),
        worker_health_enabled=worker_health_enabled,
        remote_update=remote_update_admin_view() if remote_update_enabled else {},
        remote_update_enabled=remote_update_enabled,
        remote_update_csrf_token=csrf_token if remote_update_enabled else "",
        retry_sites_by_task=retry_sites_by_task,
        active_task_ids=active_task_ids,
    )


def _require_remote_update_admin_auth() -> None:
    expected_token = remote_update_csrf_token()
    supplied_token = str(request.form.get("csrf_token") or "").strip()
    if not expected_token or not hmac.compare_digest(supplied_token, expected_token):
        abort(403)
    expected_admin_token = remote_update_admin_token()
    supplied_admin_token = str(request.form.get("admin_token") or "").strip()
    if not expected_admin_token or not hmac.compare_digest(supplied_admin_token, expected_admin_token):
        abort(403)


@app.post("/admin/public-pc/remote-update")
def admin_public_pc_remote_update():
    if public_pc_reporting_enabled():
        abort(404)
    _require_remote_update_admin_auth()
    target = normalize_remote_update_target(request.form.get("target"))
    create_remote_update_command(target=target)
    return_service = str(request.form.get("return_service") or "").strip().lower()
    if return_service == "disaster":
        return redirect(url_for("admin_disaster"))
    if return_service == "ems":
        return redirect(url_for("admin_ems"))
    return redirect(url_for("admin_public_pc"))


@app.get("/admin/sinposmart")
def admin_sinposmart():
    selected_fire_day = str(request.args.get("fire_day") or "").strip()
    days = sinposmart_store().list_days(limit=7, selected_fire_day=selected_fire_day)
    gui_health = duty_gui_health_view()
    csrf_token = remote_update_csrf_token()
    admin_token = remote_update_admin_token()
    duty_gui_remote_update_enabled = bool(csrf_token and admin_token)
    selected_day = next((day for day in days if str(day.get("fire_day") or "") == selected_fire_day), None)
    if selected_day is None and days:
        selected_day = days[0]
        selected_fire_day = str(selected_day.get("fire_day") or "")
    return render_template(
        "admin_sinposmart.html",
        unreturned_cancellations=read_unreturned_cancellations(),
        days=days,
        selected_day=selected_day,
        selected_fire_day=selected_fire_day,
        diagnostic_reports=sinposmart_store(create=False).list_diagnostics(selected_fire_day or sinposmart_fire_day_for()),
        version_info=sinposmart_admin_version_info(selected_day),
        nas_version=package_version(),
        duty_gui_health=gui_health,
        notice_view=sinposmart_notice_view(gui_health),
        credential_sync_status=credential_sync_admin_view(days),
        notice_remote_credentials=notice_credentials_admin_view(str((gui_health.get("gui") or {}).get("workstation") or "")),
        duty_gui_remote_update=(
            remote_update_admin_view("duty_gui") if duty_gui_remote_update_enabled else {}
        ),
        duty_gui_remote_update_enabled=duty_gui_remote_update_enabled,
        remote_update_csrf_token=csrf_token if duty_gui_remote_update_enabled else "",
    )


def sinposmart_notice_view(health: dict) -> dict:
    """Notice calendar/source filters are independent of the duty fire day."""
    return sinposmart_store(create=False).notice_view(
        request.args.get("notice_day") or None,
        workstation=str(request.args.get("notice_workstation") or ""),
        preferred_workstation=str((health.get("gui") or {}).get("workstation") or ""),
    )


@app.get("/admin/sinposmart/notices/spreadsheet")
def admin_sinposmart_notice_sheet():
    raw_day = request.args.get("notice_day")
    try:
        target = date.fromisoformat(raw_day) if raw_day is not None else datetime.now(timezone(timedelta(hours=8))).date()
        if (raw_day is not None and target.isoformat() != raw_day) or not 2011 <= target.year <= 2910:
            raise ValueError("invalid calendar day")
    except (TypeError, ValueError):
        abort(400, description="通報日期格式不正確，請返回值班後台重新選擇日期。")
    sync_key = os.getenv("SINPOSMART_NOTICE_COLLECTION_SYNC_KEY", "").strip()
    if not sync_key:
        token = os.getenv("CREDENTIAL_SYNC_TOKEN", "").strip()
        if token:
            sync_key = hmac.new(token.encode("utf-8"), b"SinpoSmartNoticeCollection:v1", hashlib.sha256).hexdigest()
    if not sync_key:
        abort(503, description="通報試算表查詢授權尚未設定，請稍後再試。")
    payload = {"action": "getMonthlySpreadsheetLink", "year": target.year, "month": target.month, "sync_key": sync_key}
    query = urllib.request.Request(
        "https://script.google.com/macros/s/AKfycbw5yM8234CMi67hkox091wgoubwNIuWC8yxtNsQ024SpbpXhAGWVC5hB-HU4UQQavPO1A/exec",
        json.dumps(payload).encode("utf-8"), {"Content-Type": "text/plain;charset=utf-8"}, method="POST")
    try:
        with urllib.request.urlopen(query, timeout=15) as opened:
            raw = opened.read(65537)
        if len(raw) > 65536:
            raise ValueError("oversize response")
        result = json.loads(raw)
    except (OSError, UnicodeError, ValueError, http.client.HTTPException):
        abort(502, description="通報試算表連線或回覆尚未確認，請稍後重新開啟。")
    if not isinstance(result, dict):
        abort(502, description="通報試算表回覆格式無法確認，請稍後再試。")
    if result.get("status") != "success":
        error = result.get("error")
        if not isinstance(error, str):
            abort(502, description="通報試算表查詢回覆無法確認，請稍後再試。")
        if error == "spreadsheet_not_found":
            abort(404, description=f"尚未找到 {target.year - 1911}年{target.month}月電子通報；查詢不會建立或修改試算表。")
        if error in {"ambiguous_spreadsheet", "invalid_spreadsheet"}:
            abort(409, description="通報月份檔案有重複名稱或格式不符，請人工確認後再開啟。")
        abort(502, description="通報試算表查詢尚未成功，請稍後再試。")
    sheet_id = result.get("spreadsheetId")
    if (type(result.get("year")) is not int or result["year"] != target.year
            or type(result.get("month")) is not int or result["month"] != target.month
            or not isinstance(sheet_id, str) or re.fullmatch(r"[A-Za-z0-9_-]{20,128}", sheet_id) is None):
        abort(502, description="通報試算表月份或識別資料無法確認，未開啟連結。")
    expected_url = f"https://docs.google.com/spreadsheets/d/{sheet_id}/edit"
    if result.get("spreadsheetUrl") != expected_url:
        abort(502, description="通報試算表連結無法確認，未開啟連結。")
    response = redirect(expected_url)
    response.headers["Cache-Control"] = "no-store"
    return response


def read_unreturned_cancellations() -> dict:
    path = public_pc_report_file().with_name("sinposmart_unreturned_cancellations.json")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(data, dict):
        raise ValueError("未返隊取消命令資料格式錯誤")
    return data


def write_unreturned_cancellations(commands: dict) -> None:
    write_json_atomic(public_pc_report_file().with_name("sinposmart_unreturned_cancellations.json"), commands)


def settle_unreturned_cancellation(event: dict) -> None:
    if event.get("record_type") != "unreturned_return" or event.get("status") not in {"cancelled", "resolved", "expired"}:
        return
    snapshot = event.get("snapshot") or {}
    queue_id = str(snapshot.get("queue_id") or "")
    with _public_pc_report_lock:
        commands = read_unreturned_cancellations()
        command = commands.get(queue_id)
        if not command or command.get("status") != "pending" or command.get("workstation") != snapshot.get("workstation"):
            return
        if event["status"] == "cancelled" and snapshot.get("cancellation_id") != command.get("request_id"):
            return
        command["status"] = "cancelled" if event["status"] == "cancelled" else "already_finished"
        command["finished_at"] = datetime.now().isoformat(timespec="seconds")
        write_unreturned_cancellations(commands)


@app.post("/admin/sinposmart/unreturned/cancel")
def admin_sinposmart_cancel_unreturned():
    _require_remote_update_admin_auth()
    queue_id = str(request.form.get("queue_id") or "").strip()
    fire_day = str(request.form.get("fire_day") or "").strip()
    day = sinposmart_store().read_day(fire_day)
    matches = [event for event in day.get("events", [])
               if event.get("record_type") == "unreturned_return"
               and (event.get("snapshot") or {}).get("queue_id") == queue_id]
    if not matches:
        abort(404)
    latest = max(matches, key=lambda event: str(event.get("occurred_at") or ""))
    workstation = str((latest.get("snapshot") or {}).get("workstation") or "").strip()
    if latest.get("status") not in {"pending", "retrying"} or not workstation:
        abort(409)
    with _public_pc_report_lock:
        commands = read_unreturned_cancellations()
        if queue_id not in commands:
            commands[queue_id] = {
                "request_id": str(uuid4()), "queue_id": queue_id, "fire_day": fire_day,
                "workstation": workstation, "status": "pending",
                "requested_at": datetime.now().isoformat(timespec="seconds"),
                "requested_by": "NAS 管理者", "reason": "人工取消待處理，停止重查與補登",
            }
            write_unreturned_cancellations(commands)
    return redirect(url_for("admin_sinposmart", fire_day=fire_day))


@app.post("/admin/sinposmart/remote-update")
def admin_sinposmart_remote_update():
    _require_remote_update_admin_auth()
    create_remote_update_command(target="duty_gui")
    selected_fire_day = str(request.form.get("fire_day") or "").strip()
    if selected_fire_day:
        return redirect(url_for("admin_sinposmart", fire_day=selected_fire_day))
    return redirect(url_for("admin_sinposmart"))


@app.post("/admin/sinposmart/notice-credentials")
def admin_sinposmart_notice_credentials():
    if request.content_length is not None and request.content_length > 4096:
        abort(413)
    _require_remote_update_admin_auth()
    try:
        command = create_notice_credentials_command(str(request.form.get("workstation") or ""),
                                                    str(request.form.get("password") or ""))
    except FileExistsError:
        return "已有待接收或待驗證的通報密碼，請等待目前請求完成。", 409
    except CredentialEnvelopeError:
        return "通報密碼加密服務尚未就緒，未保存待送密碼。", 503
    except (ValueError, TypeError):
        return "通報密碼或目標電腦格式不符，未變更原有設定。", 400
    except OSError:
        return "通報密碼無法安全排入待送，請稍後重試。", 503
    if request.accept_mimetypes.best == "application/json":
        response = jsonify(ok=True, notice_credentials=notice_credentials_admin_view(command["workstation"]))
        response.headers["Cache-Control"] = "no-store"
        return response
    return redirect(url_for("admin_sinposmart", _anchor="notice-remote-credentials"))


@app.post("/admin/vehicles")
def create_vehicle_option():
    if request_is_local_host():
        command = {
            "operation": "save_ems_vehicle",
            "label": str(request.form.get("label") or "").strip(),
            "ppe_name": str(request.form.get("ppe_name") or "").strip().upper(),
            "vehicle_type": VEHICLE_TYPE_CUSTOM,
        }
        return render_local_vehicle_command_result(
            command,
            form_values=command,
            success_message=f"已將 {command['label'] or '救護車輛'} 同步到 NAS",
        )
    label = str(request.form.get("label") or "").strip()
    ppe_name = str(request.form.get("ppe_name") or "").strip().upper()
    vehicle_type = VEHICLE_TYPE_CUSTOM
    if not label:
        return render_vehicle_settings(errors=["請輸入救護車代號"]), 400
    with _vehicle_settings_sync_lock:
        save_vehicle_record(label, ppe_name, artifacts_dir, vehicle_type=vehicle_type)
    return render_vehicle_settings(message=f"已新增或更新 {label}")


@app.post("/admin/vehicles/delete")
def delete_vehicle_option():
    if request_is_local_host():
        label = str(request.form.get("label") or "").strip()
        return render_local_vehicle_command_result(
            {"operation": "delete_ems_vehicle", "label": label},
            success_message=f"已從 NAS 刪除 {label}",
        )
    label = str(request.form.get("label") or "").strip()
    with _vehicle_settings_sync_lock:
        deleted = delete_vehicle_record(label, artifacts_dir)
    if not deleted:
        return render_vehicle_settings(errors=["內建救護車不能刪除"]), 400
    return render_vehicle_settings(message=f"已刪除 {label}")


@app.post("/admin/vehicles/mileage-query")
def request_vehicle_mileage_query():
    return submit_manual_vehicle_mileage_query(
        "ems",
        str(request.form.get("ppe_name") or ""),
    )


@app.post("/admin/civilpower-preferences")
def save_civilpower_preferences():
    frequent_member_ids = request.form.getlist("frequent_civilpower_member_ids")
    if request_is_local_host():
        command = {
            "operation": "save_civilpower_frequent_members",
            "frequent_civilpower_member_ids": frequent_member_ids,
        }
        return render_local_vehicle_command_result(
            command,
            success_message="已將常出勤義消同步到 NAS",
        )
    try:
        with _vehicle_settings_sync_lock:
            save_civilpower_frequent_members(frequent_member_ids)
    except ValueError as exc:
        return render_vehicle_settings(errors=[str(exc)]), 400
    return render_vehicle_settings(message="已儲存常出勤義消")


@app.post("/admin/civilpower-roster/query")
def request_civilpower_roster_query():
    return submit_manual_civilpower_roster_query()


@app.get("/worker/identity")
def worker_identity():
    if not worker_authorized():
        abort(403)
    with _public_pc_report_lock:
        server = _worker_server_identity_unlocked()
    return jsonify({"ok": True, "server": server})


@app.get("/worker/vehicle-settings")
def worker_vehicle_settings():
    if not worker_authorized():
        abort(403)
    return jsonify(vehicle_settings_api_payload(personnel_target_date=request.args.get("personnel_target_date", "")))


@app.get("/worker/task-entry-settings")
def worker_task_entry_settings():
    if not worker_authorized():
        abort(403)
    with _public_pc_report_lock:
        server = _worker_server_identity_unlocked()
    return jsonify({"ok": True, "instance_id": server["instance_id"], "task_entry": task_entry_settings_value()})


@app.post("/worker/vehicle-settings")
def update_worker_vehicle_settings():
    if not worker_authorized():
        abort(403)
    payload = request.get_json(silent=True)
    if not isinstance(payload, Mapping):
        return jsonify({"ok": False, "error": "invalid_json"}), 400
    command = normalize_vehicle_settings_command(payload)
    if command is None:
        return jsonify({"ok": False, "error": "invalid_command"}), 400
    base_revision = str(payload.get("revision") or "").strip()
    with _vehicle_settings_sync_lock:
        current = vehicle_settings_api_payload()
        if not base_revision or not hmac.compare_digest(base_revision, str(current["revision"])):
            current.update({"ok": False, "error": "revision_conflict"})
            return jsonify(current), 409
        try:
            apply_vehicle_settings_command(command)
        except ValueError as exc:
            return jsonify({"ok": False, "error": "invalid_command", "detail": str(exc)}), 400
        return jsonify(vehicle_settings_api_payload())


@app.get("/worker/daily-vehicle-mileage")
def worker_daily_vehicle_mileage_snapshot():
    if not worker_authorized():
        abort(403)
    return jsonify(
        {
            "ok": True,
            "settings": vehicle_settings_api_payload(),
            "snapshot": read_daily_vehicle_mileage_snapshot(),
        }
    )


@app.post("/worker/daily-vehicle-mileage")
def worker_daily_vehicle_mileage_report():
    if not worker_authorized():
        abort(403)
    data = request.get_json(silent=True)
    if not isinstance(data, Mapping) or not isinstance(data.get("vehicles"), list):
        abort(400)
    with _daily_vehicle_mileage_lock:
        snapshot = merge_vehicle_mileage_report(read_daily_vehicle_mileage_snapshot(), data)
        write_json_atomic(daily_vehicle_mileage_snapshot_path(), snapshot)
    return jsonify({"ok": True, "snapshot": snapshot})


@app.get("/worker/manual-refreshes")
def worker_manual_refreshes():
    if not worker_authorized():
        abort(403)
    commands = [
        command
        for command in read_manual_refresh_commands()
        if manual_refresh_command_is_active(command)
    ]
    return jsonify({"ok": True, "commands": commands})


@app.post("/worker/manual-refreshes")
def worker_create_manual_refresh():
    if not worker_authorized():
        abort(403)
    data = request.get_json(silent=True)
    if not isinstance(data, Mapping):
        abort(400)
    try:
        command = queue_manual_refresh_command(
            str(data.get("kind") or ""),
            vehicle_key=data.get("vehicle_key"),
        )
    except ValueError as exc:
        return jsonify({"ok": False, "error": "invalid_command", "detail": str(exc)}), 400
    return jsonify({"ok": True, "command": command})


@app.post("/worker/manual-refreshes/<request_id>/status")
def worker_manual_refresh_status(request_id: str):
    if not worker_authorized():
        abort(403)
    data = request.get_json(silent=True)
    if not isinstance(data, Mapping):
        abort(400)
    status = str(data.get("status") or "").strip().lower()
    if status not in {MANUAL_REFRESH_STATUS_COMPLETED, MANUAL_REFRESH_STATUS_FAILED}:
        abort(400)
    command, outcome = complete_manual_refresh_command(
        request_id,
        status=status,
        detail=str(data.get("detail") or ""),
    )
    if outcome == "not_found":
        abort(404)
    if outcome != "updated" or command is None:
        abort(409)
    return jsonify({"ok": True, "command": command, "ack_id": request_id})


@app.post("/admin/vehicle-settings/pending/delete")
def delete_pending_vehicle_settings_command():
    if not request_is_local_host():
        abort(404)
    command_id = str(request.form.get("command_id") or "").strip()
    service_type = str(request.form.get("service_type") or "ems").strip().lower()
    if not discard_pending_vehicle_settings_command(command_id):
        message = "找不到要取消的暫存設定"
    else:
        message = "已取消暫存設定，NAS 未被修改"
    if service_type == "disaster":
        return render_local_disaster_vehicle_settings(message=message)
    return render_local_vehicle_settings(message=message)


@app.post("/worker/control")
def worker_control():
    if not worker_authorized():
        abort(403)
    payload = _normalize_worker_control_payload(request.get_json(silent=True))
    received_at = datetime.now()
    with _public_pc_report_lock:
        server = _worker_server_identity_unlocked()
        heartbeat = _upsert_worker_heartbeat_unlocked(payload, received_at)
        route = payload["route"]
        route_is_verified = (
            isinstance(route, Mapping)
            and route["identity_status"] == "verified"
            and route["instance_id"] == server["instance_id"]
        )
        command, command_delivery = _claim_remote_update_command_unlocked(
            str(payload["worker_id"]),
            str(payload["package_version"]),
            allow_claim=route_is_verified,
        )
        remote_update_delivery = ""
        remote_update = payload.get("remote_update")
        if isinstance(remote_update, Mapping):
            if route_is_verified:
                status_payload = {**remote_update, "worker_id": payload["worker_id"]}
                status_command, remote_update_delivery = _apply_remote_update_status_unlocked(
                    str(remote_update["request_id"]), status_payload
                )
                if status_command is not None:
                    command = status_command
            else:
                remote_update_delivery = "unverified_route"
    response = {
        "ok": True,
        "received_at": received_at.isoformat(timespec="seconds"),
        "server": server,
        "heartbeat": heartbeat,
        "command": command,
        "command_delivery": command_delivery,
    }
    if remote_update_delivery:
        response["remote_update_delivery"] = remote_update_delivery
    return jsonify(response)


def nas_task_dispatch_primary_worker() -> str | None:
    """Read the NAS's optional non-secret dispatch setting; invalid settings block claims."""
    if not nas_record_folders_enabled():
        return None
    path = artifacts_dir / "settings" / "worker_task_dispatch.json"
    try:
        policy = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return ""
    worker_id = policy.get("primary_worker_id") if isinstance(policy, dict) else None
    return worker_id.strip() if isinstance(worker_id, str) and len(worker_id) <= 128 else ""


def worker_task_claim_error(worker_id: str, reported_version: object) -> str:
    if not nas_record_folders_enabled():
        return ""
    primary_worker = nas_task_dispatch_primary_worker()
    if primary_worker is not None and (not primary_worker or primary_worker != worker_id):
        return "worker_not_primary"
    if reported_version is None:
        # Already installed compatible Workers only send their version in the control heartbeat.
        with _public_pc_report_lock:
            heartbeat = _read_worker_heartbeats_unlocked().get(worker_id, {})
        if not worker_heartbeat_is_fresh(heartbeat):
            return "worker_update_required"
        reported_version = heartbeat.get("package_version")
    compatible = (
        isinstance(reported_version, str)
        and re.fullmatch(r"[0-9]{4}\.[0-9]{2}\.[0-9]{2}\.[0-9]{4}", reported_version) is not None
        and reported_version >= NAS_RECORD_FOLDERS_MIN_WORKER_VERSION
    )
    return "" if compatible else "worker_update_required"


@app.get("/worker/next-task")
def worker_next_task():
    if not worker_authorized():
        abort(403)
    worker_id = str(request.args.get("worker_id") or "public-duty-pc").strip()
    if worker_task_claim_error(worker_id, request.args.get("package_version")):
        return jsonify({"ok": True, "task": None})
    payload = store.claim_next_for_worker(worker_id)
    if payload is None:
        return jsonify({"ok": True, "task": None})
    return jsonify({"ok": True, "task": payload["task"], "payload": payload})


@app.get("/worker/tasks")
def worker_tasks():
    if not worker_authorized():
        abort(403)
    limit_text = str(request.args.get("limit") or "20").strip()
    try:
        limit = max(1, min(int(limit_text), 50))
    except ValueError:
        limit = 20
    return jsonify({"ok": True, "tasks": refresh_recent_tasks(store.list_recent(limit))})


@app.get("/worker/tasks/<task_id>")
def worker_task(task_id: str):
    if not worker_authorized():
        abort(403)
    try:
        payload = store.get(task_id)
    except FileNotFoundError:
        abort(404)
    payload = refresh_stale_running_task(payload)
    return jsonify({"ok": True, "payload": payload, "task": payload["task"]})


@app.post("/worker/tasks/<task_id>/claim")
def worker_claim_task(task_id: str):
    if not worker_authorized():
        abort(403)
    data = request.get_json(silent=True) or {}
    worker_id = str(data.get("worker_id") or "").strip()
    if not worker_id:
        return jsonify({"ok": False, "error": "worker_id_required"}), 400
    error = worker_task_claim_error(worker_id, data.get("package_version"))
    if error:
        detail = ("NAS 目前只允許指定的值班台 Worker 領取任務。"
                  if error == "worker_not_primary" else
                  f"請確認救護 Worker 已啟動且使用 {NAS_RECORD_FOLDERS_MIN_WORKER_VERSION} 或更新版本，再重新領取任務。")
        return jsonify({
            "ok": False,
            "error": error,
            "detail": detail,
        }), 409
    try:
        payload = store.claim_task_for_worker(task_id, worker_id)
    except WorkerClaimConflictError as exc:
        return jsonify({"ok": False, "error": exc.code, "detail": exc.detail}), 409
    except FileNotFoundError:
        abort(404)
    return jsonify(
        {
            "ok": True,
            "task": payload["task"],
            "payload": payload,
            "worker_queue": payload["worker_queue"],
        }
    )


@app.post("/worker/tasks/<task_id>/status")
def worker_task_status(task_id: str):
    if not worker_authorized():
        abort(403)
    if request.content_length and request.content_length > PUBLIC_PC_FAILURE_REPORT_MAX_BYTES:
        abort(413)
    data = request.get_json(silent=True) or {}
    status_text = str(data.get("status") or "").strip()
    detail = str(data.get("detail") or "").strip()
    overall_status = str(data.get("overall_status") or "").strip()
    overall_detail = str(data.get("overall_detail") or detail).strip()
    claim_id = str(data.get("claim_id") or "").strip()
    worker_id = str(data.get("worker_id") or "").strip()
    status_event_id = str(data.get("status_event_id") or "").strip()
    if not status_text:
        abort(400)
    site_key = str(data.get("site_key") or "").strip()
    site_name = str(data.get("site_name") or "公務電腦 worker").strip()
    try:
        site_result = None
        if site_key:
            diagnostic_fields = {field: str(data.get(field) or "").strip() for field in DIAGNOSTIC_FIELDS}
            raw_candidates = data.get("vehicle_candidates")
            vehicle_candidates = tuple(
                {
                    str(key): str(value or "")
                    for key, value in candidate.items()
                }
                for candidate in raw_candidates
                if isinstance(candidate, Mapping)
            ) if isinstance(raw_candidates, list) else ()
            site_result = SiteAutomationResult(
                site_key,
                site_name,
                status_text,
                detail,
                **diagnostic_fields,
                vehicle_candidates=vehicle_candidates,
                reconciliation_vehicle_key=str(
                    data.get("reconciliation_vehicle_key") or ""
                ).strip(),
            )
        target_overall_status = overall_status if site_key else overall_status or status_text
        target_overall_detail = overall_detail if overall_status else detail
        payload, duplicate = store.apply_worker_status(
            task_id,
            result=site_result,
            vehicle_key=str(data.get("vehicle_key") or "").strip(),
            vehicle_label=str(data.get("vehicle_label") or "").strip(),
            overall_status=target_overall_status,
            overall_detail=target_overall_detail,
            status_event_id=status_event_id,
            claim_id=claim_id,
            worker_id=worker_id,
            enforce_claim_identity=True,
            failure_evidence=data.get("failure_evidence"),
            package_version=data.get("package_version"),
        )
        report = public_pc_report_for_task(task_id)
        if report is not None:
            payload = recover_public_pc_report_retry_task(task_id, payload, report)
        sync_public_pc_report_retry_task(
            payload,
            action=(f"公務電腦回報{site_display_name(site_key)}" if site_key else "公務電腦回報任務狀態"),
            detail=detail or task_progress_summary(payload),
            event_id=f"retry-status:{status_event_id}" if status_event_id else "",
            worker_id=worker_id,
            site_result=site_result,
            vehicle_key=str(data.get("vehicle_key") or "").strip(),
        )
    except WorkerClaimConflictError as exc:
        return jsonify({"ok": False, "error": exc.code, "detail": exc.detail}), 409
    except (FileNotFoundError, KeyError):
        abort(404)
    failure = auto_repair.projected_failure(payload, data)
    if failure is not None:
        try:
            auto_repair.store_at(artifacts_dir).ingest(failure, data["package_version"])
        except (OSError, sqlite3.Error):
            return jsonify(ok=False, error="repair_storage_unavailable"), 503
    return jsonify({"ok": True, "duplicate": duplicate, "payload": payload})


@app.get("/worker/case-lookup-request")
def worker_case_lookup_request():
    if not worker_authorized():
        abort(403)
    payload = read_case_lookup_request()
    if payload.get("status") != "case_lookup_requested":
        return jsonify({"ok": True, "request": None})
    return jsonify({"ok": True, "request": payload})


@app.get("/worker/credential-sync")
def worker_credential_sync():
    if not worker_authorized():
        abort(403)
    try:
        record = credential_sync_record_for_worker()
    except CredentialEnvelopeError as exc:
        return jsonify({"ok": False, "error": "credential_sealing_unavailable", "detail": str(exc)}), 503
    if not record or record.get("status") != "pending":
        return jsonify({"ok": True, "request": None})
    return jsonify(
        {
            "ok": True,
            "request": {
                "request_id": str(record.get("request_id") or ""),
                "created_at": str(record.get("created_at") or ""),
                "account_count": int(record.get("account_count") or 0),
                "sealed_payload": record.get("sealed_payload")
                if isinstance(record.get("sealed_payload"), dict)
                else {},
            },
        }
    )


@app.get("/worker/remote-update")
def worker_remote_update():
    if not worker_authorized():
        abort(403)
    worker_id = str(request.args.get("worker_id") or "public-duty-pc").strip()
    package_version = str(request.args.get("package_version") or "").strip()
    with _public_pc_report_lock:
        command, _delivery = _claim_remote_update_command_unlocked(
            worker_id,
            package_version,
            allow_claim=True,
        )
    return jsonify({"ok": True, "command": command})


@app.post("/worker/remote-update/<request_id>/status")
def worker_remote_update_status(request_id: str):
    if not worker_authorized():
        abort(403)
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        abort(400)
    status = str(data.get("status") or "").strip()
    if status not in REMOTE_UPDATE_STATUSES:
        abort(400)
    with _public_pc_report_lock:
        command, outcome = _apply_remote_update_status_unlocked(request_id, data)
    if outcome == "not_found":
        abort(404)
    if outcome in {"owner_conflict", "terminal_conflict", "transition_conflict"}:
        abort(409)
    return jsonify({"ok": True, "command": command, "ack_id": request_id})


@app.get("/api/sinposmart/remote-update")
def sinposmart_remote_update():
    """Deliver only the value-duty GUI command through the SinpoSmart token."""

    if not credential_sync_authorized():
        abort(403)
    worker_id = str(request.args.get("worker_id") or "sinposmart-duty-gui").strip()
    package_version = str(request.args.get("package_version") or "").strip()
    with _public_pc_report_lock:
        command, _delivery = _claim_remote_update_command_unlocked(
            worker_id,
            package_version,
            allow_claim=True,
            target="duty_gui",
        )
    with _public_pc_report_lock:
        cancellations = [item for item in read_unreturned_cancellations().values()
                         if item.get("status") == "pending" and item.get("workstation") == worker_id]
    return jsonify({"ok": True, "command": command, "unreturned_cancellations": cancellations})


@app.post("/api/sinposmart/remote-update/<request_id>/status")
def sinposmart_remote_update_status(request_id: str):
    """Receive value-duty GUI update progress without sharing the Worker API token."""

    if not credential_sync_authorized():
        abort(403)
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        abort(400)
    status = str(data.get("status") or "").strip()
    if status not in REMOTE_UPDATE_STATUSES:
        abort(400)
    with _public_pc_report_lock:
        command, outcome = _apply_remote_update_status_unlocked(
            request_id,
            data,
            target="duty_gui",
        )
    if outcome == "not_found":
        abort(404)
    if outcome in {"owner_conflict", "terminal_conflict", "transition_conflict"}:
        abort(409)
    return jsonify({"ok": True, "command": command, "ack_id": request_id})


@app.post("/worker/credential-sync/<request_id>/ack")
def worker_credential_sync_ack(request_id: str):
    if not worker_authorized():
        abort(403)
    data = request.get_json(silent=True) or {}
    status = str(data.get("status") or "saved").strip().lower()
    detail = str(data.get("detail") or "").strip()
    outcome = ack_credential_sync_relay(request_id, status=status, detail=detail)
    if not outcome:
        abort(404)
    return jsonify({"ok": True, "ack_id": request_id, "retained": outcome == "retained"})


@app.post("/worker/cases")
def worker_cases():
    if not worker_authorized():
        abort(403)
    data = request.get_json(silent=True) or {}
    cases = data.get("cases")
    if not isinstance(cases, list):
        abort(400)
    request_id = str(data.get("request_id") or "").strip()
    current_request = read_case_lookup_request()
    active_request = current_request.get("status") == "case_lookup_requested"
    current_request_id = str(current_request.get("request_id") or "").strip()
    if active_request and (not request_id or request_id != current_request_id):
        abort(409)
    if not active_request and request_id:
        abort(409)
    output_dir = artifacts_dir / "cases"
    output_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "status": str(data.get("status") or "cases_loaded"),
        "detail": str(data.get("detail") or f"公務電腦 worker 已回傳 {len(cases)} 筆案件。"),
        "lookup_range": str(data.get("lookup_range") or ""),
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "source": str(data.get("source") or "public_duty_pc_worker"),
        "case_hash": str(data.get("case_hash") or ""),
        "request_id": request_id,
        "cases": cases,
    }
    write_json_atomic(output_dir / "latest.json", payload)
    if payload["status"] == "cases_loaded":
        mark_case_lookup_request_completed(payload)
    else:
        mark_case_lookup_request_failed(payload)
    return jsonify({"ok": True, "case_count": len(cases), "payload": payload})


@app.get("/api/sinposmart/civilpower-roster")
def sinposmart_civilpower_roster():
    """Read-only attendance picker data; execution remains on the duty PC."""
    if not credential_sync_receiver_enabled():
        abort(404)
    if not credential_sync_authorized():
        return jsonify({"ok": False, "error": "forbidden"}), 403
    roster = read_civilpower_roster()
    members = [
        {key: member.get(key, "") for key in ("member_id", "name", "unit", "title")}
        for member in roster.get("members", [])
    ]
    return jsonify({
        "ok": True,
        "members": members,
        "last_success_at": roster.get("last_success_at", ""),
        "frequent_member_ids": load_frequent_member_ids(artifacts_dir),
    })


@app.get("/worker/civilpower-roster")
def worker_civilpower_roster_snapshot():
    if not worker_authorized():
        abort(403)
    return jsonify({"ok": True, **read_civilpower_roster()})


@app.post("/worker/civilpower-roster")
def worker_civilpower_roster():
    if not worker_authorized():
        abort(403)
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        abort(400)
    if str(data.get("status") or "").strip() == ROSTER_LOADED_STATUS and not normalize_roster_members(data.get("members")):
        data = {
            **data,
            "status": "civilpower_roster_failed",
            "detail": "Worker 回傳的義消名冊沒有可用人員，保留上次成功名冊。",
        }
    with _civilpower_roster_lock:
        payload = merge_roster_report(read_civilpower_roster(), data)
        write_json_atomic(civilpower_roster_path(), payload)
    return jsonify(
        {
            "ok": True,
            "status": payload["status"],
            "member_count": payload["member_count"],
            "last_success_at": payload["last_success_at"],
        }
    )


@app.post("/worker/public-pc-task-events")
def worker_public_pc_task_events():
    if not worker_authorized():
        abort(403)
    if request.content_length and request.content_length > PUBLIC_PC_FAILURE_REPORT_MAX_BYTES:
        abort(413)
    data = request.get_json(silent=True) or {}
    task = data.get("task") if isinstance(data.get("task"), dict) else {}
    task_id = str(data.get("task_id") or task.get("task_id") or "").strip()
    if not task_id:
        abort(400)
    payload = upsert_public_pc_report(data)
    event_id = str(data.get("event_id") or "").strip()
    ack_id = event_id or str(uuid4())
    return jsonify({"ok": True, "payload": payload, "ack_id": ack_id})


@app.get("/artifacts/<path:filename>")
def artifact_file(filename: str):
    root = artifacts_dir.resolve()
    target = (root / filename).resolve()
    if root not in target.parents and target != root:
        abort(404)
    selenium_root = (root / "selenium").resolve()
    if selenium_root not in target.parents or target.suffix.lower() not in {".png", ".html"}:
        abort(404)
    if not target.exists() or not target.is_file():
        abort(404)
    return send_from_directory(root, filename)


@app.get("/admin/public-pc/failure-screenshots/<filename>")
def public_pc_failure_screenshot(filename: str):
    if Path(filename).name != filename or Path(filename).suffix.lower() != ".png":
        abort(404)
    root = public_pc_failure_screenshot_dir().resolve()
    target = (root / filename).resolve()
    if target.parent != root or not target.is_file():
        abort(404)
    return send_from_directory(root, filename)


def task_execution_mode() -> str:
    return os.getenv("TASK_EXECUTION_MODE", "worker_queue").strip().lower()


def package_version() -> str:
    candidates = [
        Path(__file__).with_name("VERSION.txt"),
        Path(__file__).with_name("WinPython_公務電腦使用包") / "VERSION.txt",
    ]
    for path in candidates:
        try:
            if path.exists():
                return path.read_text(encoding="utf-8-sig").strip()
        except OSError:
            pass
    return ""


def _read_text_url(url: str, timeout_seconds: float = 2.0) -> str:
    with urllib.request.urlopen(url, timeout=timeout_seconds) as response:
        content = response.read()
    return content.decode("utf-8-sig").strip()


def _normalize_duty_update_history(value: object, expected_version: str = "") -> dict:
    if not isinstance(value, dict):
        raise ValueError("Invalid duty update history.")
    releases, milestones = value.get("releases"), value.get("major_history", [])
    if not isinstance(releases, list) or not releases or not isinstance(milestones, list):
        raise ValueError("Missing duty update entries.")
    for entry in releases + milestones:
        if (not isinstance(entry, dict) or not isinstance(entry.get("title"), str)
                or not entry["title"].strip() or not isinstance(entry.get("items"), list)
                or not entry["items"] or not all(isinstance(item, str) and item.strip() for item in entry["items"])
                or not isinstance(entry.get("period", ""), str) or not entry.get("period", "").strip()):
            raise ValueError("Invalid duty update description.")
    versions = [entry.get("version", "") for entry in releases]
    for version in versions:
        if not isinstance(version, str) or not re.fullmatch(r"\d{4}\.\d{2}\.\d{2}\.\d{4}", version):
            raise ValueError("Invalid duty update version.")
        datetime.strptime(version, "%Y.%m.%d.%H%M")
    if len(versions) != len(set(versions)):
        raise ValueError("Duplicate duty update versions.")
    releases = sorted(releases, key=lambda entry: tuple(map(int, entry["version"].split("."))), reverse=True)
    latest = releases[0]["version"]
    if expected_version and latest != expected_version:
        raise ValueError("Duty update history does not match the published version.")
    return deepcopy({"version": latest, "releases": releases, "major_history": milestones})


def duty_update_history() -> dict:
    with _duty_updates_lock:
        now = time.monotonic()
        if now < _duty_updates_cache["expires_at"] and _duty_updates_cache["history"] is not None:
            return deepcopy(_duty_updates_cache["history"])
        stored = _duty_updates_cache["history"]
        if stored is None:
            try:
                path = Path(__file__).with_name("templates") / "sinposmart_update_history.json"
                stored = _normalize_duty_update_history(json.loads(path.read_text(encoding="utf-8-sig")))
            except (OSError, UnicodeError, ValueError):
                stored = {"version": "", "releases": [], "major_history": []}
        try:
            version = _read_text_url("https://github.com/seaflun/sinposmart/releases/latest/download/sinposmart-version.txt")
            if not re.fullmatch(r"\d{4}\.\d{2}\.\d{2}\.\d{4}", version):
                raise ValueError("Invalid published duty version.")
            if version == stored["version"]:
                history = deepcopy(stored)
            else:
                folder = urllib.parse.quote("WinPython_公務電腦使用包", safe="")
                url = f"https://raw.githubusercontent.com/seaflun/sinposmart/public-package-{version}/{folder}/update_history.json"
                history = _normalize_duty_update_history(json.loads(_read_text_url(url)), version)
            history["source_unavailable"] = False
            retry_after = 300
        except (OSError, urllib.error.URLError, UnicodeError, ValueError):
            history = deepcopy(stored)
            history["source_unavailable"] = True
            retry_after = 60
        _duty_updates_cache.update(expires_at=now + retry_after, history=history)
        return deepcopy(history)


def sinposmart_installed_version_info(selected_day: dict | None) -> dict[str, str] | None:
    if not isinstance(selected_day, dict):
        return None
    events = selected_day.get("events") if isinstance(selected_day.get("events"), list) else []
    latest: tuple[str, str] | None = None
    for event in events:
        if not isinstance(event, dict):
            continue
        snapshot = event.get("snapshot") if isinstance(event.get("snapshot"), dict) else {}
        version = str(snapshot.get("app_version") or snapshot.get("package_version") or "").strip()
        if not version:
            continue
        event_time = str(event.get("last_occurred_at") or event.get("occurred_at") or "")
        if latest is None or event_time >= latest[0]:
            latest = (event_time, version)
    if latest is None:
        return None
    return {"label": "SinpoSmart 公務電腦", "version": latest[1], "detail": "公務電腦已安裝"}


def sinposmart_admin_version_info(selected_day: dict | None = None) -> dict[str, str]:
    installed = sinposmart_installed_version_info(selected_day)
    if installed:
        return installed
    url = os.getenv(
        "SINPOSMART_VERSION_URL",
        "https://github.com/seaflun/sinposmart/releases/latest/download/sinposmart-version.txt",
    ).strip()
    if not url:
        return {"label": "SinpoSmart 公務電腦", "version": "未設定", "detail": "未設定版本來源"}
    try:
        version = _read_text_url(url)
    except (OSError, urllib.error.URLError, UnicodeError):
        return {"label": "SinpoSmart 公務電腦", "version": "無法取得", "detail": "版本來源暫時無法連線"}
    return {"label": "SinpoSmart 公務電腦", "version": version or "未標示", "detail": "GitHub latest"}


def worker_admin_version_info(reports: list[dict] | None = None) -> dict[str, str]:
    backend_version = package_version() or "未標示"
    for report in reports or []:
        version = str(report.get("package_version") or "").strip()
        if version:
            return {
                "label": "SinpoSmart - 救災救護Worker",
                "version": backend_version,
                "detail": f"NAS 後台；公務電腦最後回報：{version}",
            }
    return {"label": "SinpoSmart - 救災救護Worker", "version": backend_version, "detail": "NAS 後台"}


def credential_sync_relay_file() -> Path:
    return artifacts_dir / "credential_sync" / "pending.json"


def credential_sync_status_file() -> Path:
    return artifacts_dir / "credential_sync" / "worker_status.json"


def credential_sync_duty_pc_save_status(value: object) -> str:
    status = str(value or "").strip()
    return status if status in {"saved", "not_saved", "failed"} else "unknown"


def credential_sync_account_profiles(accounts: list[dict[str, object]]) -> list[dict[str, str]]:
    profiles: list[dict[str, str]] = []
    names: set[str] = set()
    for account in accounts:
        user_id = str(account.get("user_id") or "").strip()
        name = str(account.get("name") or account.get("display_name") or "").strip()
        name = re.sub(r"^\s*\d+\s*番\s*", "", name).split(" - ", 1)[0].strip()
        if not name or name.casefold() == user_id.casefold() or name in names:
            continue
        names.add(name)
        profiles.append(
            {
                "name": name[:120],
                "actor_no": str(account.get("actor_no") or "").strip()[:40],
                "duty_pc_save_status": credential_sync_duty_pc_save_status(account.get("duty_pc_save_status")),
            }
        )
    return profiles


def credential_sync_account_names(accounts: list[dict[str, object]]) -> list[str]:
    return [profile["name"] for profile in credential_sync_account_profiles(accounts)]


def _read_credential_sync_status_unlocked() -> dict:
    path = credential_sync_status_file()
    try:
        if not path.exists() or path.stat().st_size > MAX_CREDENTIAL_RELAY_FILE_BYTES:
            return {}
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _write_credential_sync_status_unlocked(payload: dict) -> None:
    write_json_atomic(credential_sync_status_file(), payload)


def _credential_sync_status_accounts(status: dict) -> dict[str, dict[str, str]]:
    rows: dict[str, dict[str, str]] = {}
    raw_accounts = status.get("accounts")
    if isinstance(raw_accounts, list):
        for item in raw_accounts:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip()
            if not name:
                continue
            rows[name] = {
                "name": name,
                "actor_no": str(item.get("actor_no") or "").strip(),
                "request_id": str(item.get("request_id") or "").strip(),
                "last_sent_at": str(item.get("last_sent_at") or "").strip(),
                "last_completed_at": str(item.get("last_completed_at") or "").strip(),
                "last_status": str(item.get("last_status") or "").strip().lower(),
                "duty_pc_save_status": credential_sync_duty_pc_save_status(item.get("duty_pc_save_status")),
            }
    if rows:
        return rows
    legacy_name = str(status.get("current_account_name") or status.get("last_attempt_account_name") or "").strip()
    if not legacy_name:
        return rows
    rows[legacy_name] = {
        "name": legacy_name,
        "actor_no": "",
        "last_sent_at": str(status.get("last_attempt_requested_at") or "").strip(),
        "last_completed_at": str(status.get("last_attempt_completed_at") or status.get("current_stored_at") or "").strip(),
        "last_status": str(status.get("last_attempt_status") or "").strip().lower(),
        "duty_pc_save_status": "unknown",
    }
    return rows


def _write_credential_sync_status_accounts(status: dict, rows: dict[str, dict[str, str]]) -> None:
    status["accounts"] = [rows[name] for name in sorted(rows, key=str.casefold)]


def _expire_credential_sync_status_unlocked() -> dict:
    status = _read_credential_sync_status_unlocked()
    rows = _credential_sync_status_accounts(status)
    now_epoch = time.time()
    ttl_seconds = credential_sync_ttl_seconds()
    changed = False
    for row in rows.values():
        if row["last_status"] != "pending":
            continue
        try:
            sent_at = datetime.fromisoformat(row["last_sent_at"])
            if now_epoch - sent_at.timestamp() <= ttl_seconds:
                continue
            expired_at = (sent_at + timedelta(seconds=ttl_seconds)).isoformat(timespec="seconds")
        except (ValueError, OverflowError, OSError):
            continue
        row["last_status"] = "expired"
        row["last_completed_at"] = expired_at
        changed = True
    if changed:
        _write_credential_sync_status_accounts(status, rows)
        try:
            _write_credential_sync_status_unlocked(status)
        except OSError:
            pass
    return status


def _credential_sync_record_account_profiles(record: dict) -> list[dict[str, str]]:
    profiles: list[dict[str, str]] = []
    names: set[str] = set()
    for item in record.get("account_profiles") or []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        if not name or name in names:
            continue
        names.add(name)
        profiles.append({
            "name": name,
            "actor_no": str(item.get("actor_no") or "").strip(),
            "duty_pc_save_status": credential_sync_duty_pc_save_status(item.get("duty_pc_save_status")),
        })
    if profiles:
        return profiles
    for name in record.get("account_names") or []:
        cleaned_name = str(name).strip()
        if not cleaned_name or cleaned_name in names:
            continue
        names.add(cleaned_name)
        profiles.append({"name": cleaned_name, "actor_no": ""})
    if profiles:
        return profiles
    legacy_name = str(record.get("account_name") or "").strip()
    return [{"name": legacy_name, "actor_no": ""}] if legacy_name else []


def credential_sync_person_name(value: object) -> str:
    name = str(value or "").strip().split(" - ", 1)[0].strip()
    name = re.sub(r"^\s*\d+\s*番(?:\s*(?:隊員|同仁))?\s*", "", name)
    return name.strip()


def credential_sync_login_details_by_name(days: list[dict]) -> dict[str, dict[str, str]]:
    latest: dict[str, dict[str, str]] = {}
    for day in days:
        for event in day.get("events") or []:
            if not isinstance(event, dict) or str(event.get("record_type") or "") != "login":
                continue
            name = credential_sync_person_name(event.get("display_name"))
            occurred_at = str(event.get("last_occurred_at") or event.get("occurred_at") or "").strip()
            if not name or not occurred_at:
                continue
            previous = latest.get(name.casefold())
            if previous is not None and previous["last_login_at"] >= occurred_at:
                continue
            latest[name.casefold()] = {
                "last_login_at": occurred_at,
                "actor_no": str(event.get("actor_no") or "").strip(),
            }
    return latest


def credential_sync_actor_sort_key(actor_no: object) -> tuple[int, int, str]:
    value = str(actor_no or "").strip()
    match = re.search(r"\d+", value)
    if match:
        return (0, int(match.group()), value)
    return (1, 0, value)


def credential_sync_admin_view(days: list[dict] | None = None) -> dict[str, list[dict[str, str]]]:
    with _credential_sync_relay_lock:
        status = _expire_credential_sync_status_unlocked()
    login_details = credential_sync_login_details_by_name(days or [])
    labels = {
        "pending": ("等待 Worker 回覆", "running"),
        "saved": ("成功", "complete"),
        "failed": ("失敗", "failed"),
        "expired": ("同步逾時", "failed"),
    }
    duty_pc_labels = {
        "saved": ("已儲存", "complete"),
        "not_saved": ("未儲存", ""),
        "failed": ("儲存失敗", "failed"),
        "unknown": ("未回報", ""),
    }
    accounts: list[dict[str, str]] = []
    for account in _credential_sync_status_accounts(status).values():
        last_status = account["last_status"]
        status_label, status_class = labels.get(last_status, ("尚未收到 Worker 回覆", ""))
        duty_pc_label, duty_pc_class = duty_pc_labels[account["duty_pc_save_status"]]
        login_detail = login_details.get(credential_sync_person_name(account["name"]).casefold(), {})
        accounts.append(
            {
                **account,
                "last_login_at": str(login_detail.get("last_login_at") or ""),
                "sort_actor_no": str(account.get("actor_no") or login_detail.get("actor_no") or ""),
                "status_label": status_label,
                "status_class": status_class,
                "duty_pc_save_label": duty_pc_label,
                "duty_pc_save_class": duty_pc_class,
            }
        )
    accounts.sort(key=lambda account: (credential_sync_actor_sort_key(account["sort_actor_no"]), account["name"].casefold()))
    return {"accounts": accounts}


def _record_credential_sync_attempt_unlocked(record: dict) -> None:
    status = _read_credential_sync_status_unlocked()
    rows = _credential_sync_status_accounts(status)
    sent_at = str(record.get("created_at") or "").strip()
    for profile in _credential_sync_record_account_profiles(record):
        name = profile["name"]
        rows[name] = {
            "name": name,
            "actor_no": profile["actor_no"],
            "request_id": str(record.get("request_id") or ""),
            "last_sent_at": sent_at,
            "last_completed_at": "",
            "last_status": "pending",
            "duty_pc_save_status": credential_sync_duty_pc_save_status(profile.get("duty_pc_save_status")),
        }
    _write_credential_sync_status_accounts(status, rows)
    _write_credential_sync_status_unlocked(status)


def _record_credential_sync_result_unlocked(record: dict, status: str) -> None:
    current = _read_credential_sync_status_unlocked()
    rows = _credential_sync_status_accounts(current)
    completed_at = datetime.now().isoformat(timespec="seconds")
    for profile in _credential_sync_record_account_profiles(record):
        name = profile["name"]
        previous = rows.get(name, {})
        request_id = str(record.get("request_id") or "")
        if previous.get("request_id") not in (None, "", request_id):
            continue
        rows[name] = {
            "name": name,
            "actor_no": str(profile["actor_no"] or previous.get("actor_no") or "").strip(),
            "request_id": request_id,
            "last_sent_at": str(previous.get("last_sent_at") or record.get("created_at") or "").strip(),
            "last_completed_at": completed_at,
            "last_status": status,
            "duty_pc_save_status": credential_sync_duty_pc_save_status(profile.get("duty_pc_save_status")),
        }
    _write_credential_sync_status_accounts(current, rows)
    _write_credential_sync_status_unlocked(current)


def sinposmart_store(*, create: bool = True) -> SinpoSmartBackendStore:
    return SinpoSmartBackendStore(artifacts_dir / "sinposmart", create=create)


def duty_gui_heartbeat_store() -> DutyGuiHeartbeatStore:
    return DutyGuiHeartbeatStore(artifacts_dir / "public_pc" / "sinposmart_heartbeat.json")


def duty_gui_health_view(now: datetime | None = None) -> dict[str, object]:
    health = duty_gui_heartbeat_store().admin_view(now=now)
    with _public_pc_report_lock:
        command = _read_remote_update_command_unlocked("duty_gui")
    installation = duty_gui_installation_view(health, command)
    health["installer"] = duty_gui_installer_activity_view(health["installer"], command)
    try:
        worker = worker_heartbeat_admin_view([], now=now)
    except (OSError, TypeError, ValueError):
        worker = {"status_label": "狀態未知", "status_class": "", "last_seen_at": "", "package_version": "", "state": ""}
    worker_version = str(worker["package_version"] or "")
    if not re.fullmatch(r"[0-9]{4}\.[0-9]{2}\.[0-9]{2}\.[0-9]{4}", worker_version):
        worker_version = "未知"
    worker_state = {"starting": "啟動中", "idle": "閒置", "busy": "處理中", "update_handoff": "更新交接",
                    "recovering": "恢復中", "stopping": "關閉中"}.get(worker["state"], "未知")
    return {**health, "installation": installation,
            "worker": {"status_label": worker["status_label"], "status_class": worker["status_class"],
                       "last_seen_at": worker["last_seen_at"] or "尚未收到", "age_label": "",
                       "last_known_label": "以下為最後回報" if worker["last_seen_at"] and worker["status_label"] != "在線" else "",
                       "app_version": worker_version, "state_label": worker_state}}


def notice_credentials_command_path(workstation: str) -> Path:
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", workstation) is None:
        raise ValueError("invalid_notice_workstation")
    return artifacts_dir / "sinposmart" / "notice_credentials" / f"{workstation}.json"


def read_notice_credentials_command(workstation: str) -> dict:
    path = notice_credentials_command_path(workstation)
    if not path.exists():
        return {}
    if path.stat().st_size > 16384:
        raise ValueError("invalid_notice_credentials")
    record = json.loads(path.read_text(encoding="utf-8"))
    if (not isinstance(record, dict) or record.get("workstation") != workstation
            or record.get("account") != "tyfd01214" or not isinstance(record.get("request_id"), str)
            or re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", record["request_id"]) is None
            or not isinstance(record.get("created_at"), str)
            or record.get("status") not in {"pending", "stored", "verified", "failed", "expired"}
            or "password" in record):
        raise ValueError("invalid_notice_credentials")
    created = datetime.fromisoformat(record["created_at"])
    if created.utcoffset() is None:
        raise ValueError("invalid_notice_credentials")
    if record["status"] in {"pending", "stored"} and datetime.now().astimezone() >= created + timedelta(hours=24):
        record.update(status="expired", updated_at=datetime.now().astimezone().isoformat(timespec="seconds"))
        record.pop("sealed_payload", None)
        write_json_atomic(path, record)
    return record


def create_notice_credentials_command(workstation: str, password: str) -> dict:
    path = notice_credentials_command_path(workstation)
    if not isinstance(password, str) or not password.strip() or len(password) > 256 or any(c in password for c in "\r\n\x00"):
        raise ValueError("invalid_notice_password")
    with _credential_sync_relay_lock:
        current = read_notice_credentials_command(workstation)
        if current.get("status") in {"pending", "stored"}:
            raise FileExistsError("notice_credentials_pending")
        now = datetime.now().astimezone().isoformat(timespec="seconds")
        record = {"request_id": str(uuid4()), "workstation": workstation, "account": "tyfd01214",
                  "status": "pending", "created_at": now, "updated_at": now, "result_code": ""}
        record["sealed_payload"] = seal_credential_payload({**record, "password": password}, credential_envelope_secret())
        write_json_atomic(path, record)
        return notice_credentials_public_record(record)


def notice_credentials_public_record(record: dict) -> dict:
    return {key: record.get(key, "") for key in
            ("request_id", "workstation", "account", "status", "created_at", "updated_at", "result_code")}


def cleanup_notice_credentials_commands() -> None:
    root = artifacts_dir / "sinposmart" / "notice_credentials"
    with _credential_sync_relay_lock:
        for path in root.glob("*.json"):
            try:
                read_notice_credentials_command(path.stem)
            except (OSError, ValueError, TypeError, KeyError):
                continue


def notice_credentials_admin_view(workstation: str) -> dict:
    labels = {"pending": "待公務電腦接收", "stored": "電腦已加密儲存，等待登入驗證",
              "verified": "登入驗證成功", "failed": "儲存或登入驗證失敗，請重新確認密碼",
              "expired": "待送已逾期，請重新設定"}
    if not workstation:
        return {"workstation": "", "status_label": "尚無目標電腦", "request_id": "", "updated_at": ""}
    try:
        with _credential_sync_relay_lock:
            record = read_notice_credentials_command(workstation)
        return {**notice_credentials_public_record(record), "workstation": workstation,
                "status_label": labels.get(record.get("status"), "尚未送出遠端修改")}
    except (OSError, ValueError, TypeError, KeyError):
        return {"workstation": workstation, "status_label": "同步狀態無法確認", "request_id": "", "updated_at": ""}


def notice_credentials_response(values: dict, *, acknowledged: bool = False):
    with _public_pc_report_lock:
        server = _worker_server_identity_unlocked()
    body = {"ok": True, "server": server, **values}
    if acknowledged:
        body["received_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
    response = jsonify(body)
    response.headers["Cache-Control"] = "no-store"
    return response


def credential_sync_token() -> str:
    return os.getenv("CREDENTIAL_SYNC_TOKEN", "").strip() or os.getenv("WORKER_TOKEN", "").strip()


def credential_envelope_secret() -> str:
    return os.getenv("WORKER_TOKEN", "").strip()


def credential_sync_receiver_enabled() -> bool:
    return bool(credential_sync_token())


def credential_sync_authorized() -> bool:
    expected = credential_sync_token()
    if not expected:
        return False
    supplied = (
        request.headers.get("X-Credential-Sync-Token", "").strip()
        or request.headers.get("X-Worker-Token", "").strip()
    )
    return supplied == expected


def credential_sync_ttl_seconds() -> int:
    try:
        return max(60, int(os.getenv("CREDENTIAL_SYNC_TTL_SECONDS", "900")))
    except ValueError:
        return 900


def read_credential_sync_relay() -> dict:
    with _credential_sync_relay_lock:
        _, record = _find_credential_sync_relay_unlocked()
        return record


def _credential_sync_relay_paths() -> list[Path]:
    first = credential_sync_relay_file()
    return [first, *sorted(first.with_suffix("").glob("*.json"))]


def _find_credential_sync_relay_unlocked(request_id: str = "") -> tuple[Path | None, dict]:
    for path in _credential_sync_relay_paths():
        record = _read_credential_sync_relay_unlocked(path)
        if record and (not request_id or record.get("request_id") == request_id):
            return path, record
    return None, {}


def _enqueue_credential_sync_relay_unlocked(record: dict) -> str:
    pending = 0
    for path in _credential_sync_relay_paths():
        previous = _read_credential_sync_relay_unlocked(path)
        if previous and previous.get("request_id") == record["request_id"]:
            return "duplicate"
        pending += bool(previous)
    if pending >= MAX_PENDING_CREDENTIAL_SYNC_REQUESTS:
        return "full"
    path = credential_sync_relay_file()
    if pending:
        path = path.with_suffix("") / f"{time.time_ns():020d}-{uuid4().hex}.json"
    _write_credential_sync_relay_unlocked(record, path=path)
    return "queued"


def _read_credential_sync_relay_unlocked(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        if path.stat().st_size > MAX_CREDENTIAL_RELAY_FILE_BYTES:
            path.unlink()
            return {}
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(payload, dict):
        return {}
    created_epoch = credential_sync_created_epoch(payload, path)
    if time.time() - created_epoch > credential_sync_ttl_seconds():
        _expire_credential_sync_status_unlocked()
        try:
            path.unlink()
        except OSError:
            pass
        return {}
    return payload


def credential_sync_created_epoch(payload: dict, path: Path) -> float:
    raw_created_at = str(payload.get("created_at") or "").strip()
    if raw_created_at:
        try:
            return datetime.fromisoformat(raw_created_at).timestamp()
        except (ValueError, OverflowError, OSError):
            pass
    try:
        return path.stat().st_mtime
    except OSError:
        return time.time()


def write_credential_sync_relay(payload: dict) -> None:
    with _credential_sync_relay_lock:
        _write_credential_sync_relay_unlocked(payload)


def _write_credential_sync_relay_unlocked(payload: dict, *, path: Path | None = None) -> None:
    path = path or credential_sync_relay_file()
    write_json_atomic(path, payload)
    try:
        path.chmod(0o600)
    except OSError:
        pass


def credential_sync_record_for_worker() -> dict:
    with _credential_sync_relay_lock:
        path, record = _find_credential_sync_relay_unlocked()
        if path is None:
            return {}
        changed = False
        if record and not str(record.get("created_at") or "").strip():
            record = dict(record)
            record["created_at"] = datetime.fromtimestamp(
                credential_sync_created_epoch(record, path)
            ).isoformat(timespec="seconds")
            changed = True
        legacy_payload = record.get("payload") if isinstance(record, dict) else None
        if isinstance(legacy_payload, dict):
            sealed_payload = seal_credential_payload(legacy_payload, credential_envelope_secret())
            record = dict(record)
            record.pop("payload", None)
            record["sealed_payload"] = sealed_payload
            record["updated_at"] = datetime.now().isoformat(timespec="seconds")
            changed = True
        if changed:
            _write_credential_sync_relay_unlocked(record, path=path)
        return record


def clear_credential_sync_relay() -> None:
    with _credential_sync_relay_lock:
        for path in _credential_sync_relay_paths():
            try:
                path.unlink()
            except OSError:
                pass


def ack_credential_sync_relay(request_id: str, *, status: str = "saved", detail: str = "") -> str:
    """Delete a saved relay record; retain failed attempts for safe retry."""

    expected = str(request_id or "").strip()
    if not expected:
        return ""
    with _credential_sync_relay_lock:
        path, record = _find_credential_sync_relay_unlocked(expected)
        if path is None:
            return ""
        if status != "saved":
            retained = dict(record)
            if not str(retained.get("created_at") or "").strip():
                retained["created_at"] = datetime.fromtimestamp(
                    credential_sync_created_epoch(record, path)
                ).isoformat(timespec="seconds")
            retained["status"] = "pending"
            retained["attempt_count"] = max(0, int(retained.get("attempt_count") or 0)) + 1
            retained["last_error_code"] = "worker_save_failed"
            retained["last_error"] = "公務電腦未能儲存帳密，系統將稍後重試。"
            retained["last_attempt_at"] = datetime.now().isoformat(timespec="seconds")
            retained["updated_at"] = retained["last_attempt_at"]
            _write_credential_sync_relay_unlocked(retained, path=path)
            _record_credential_sync_result_unlocked(record, "failed")
            return "retained"
        _record_credential_sync_result_unlocked(record, "saved")
        try:
            path.unlink()
        except FileNotFoundError:
            return ""
        except OSError:
            return ""
        return "deleted"


def public_pc_report_file() -> Path:
    return artifacts_dir / "public_pc" / "task_events.json"


def public_pc_report_backup_file() -> Path:
    return artifacts_dir / "public_pc" / "task_events.backup.json"


def public_pc_pending_report_file() -> Path:
    return artifacts_dir / "public_pc" / "pending_events.jsonl"


def public_pc_pending_report_spool_dir() -> Path:
    return artifacts_dir / "public_pc" / "pending_event_spool"


def public_pc_failure_screenshot_dir() -> Path:
    return artifacts_dir / "public_pc" / "failure_screenshots"


def _cleanup_public_pc_failure_screenshots(now: datetime | None = None) -> None:
    root = public_pc_failure_screenshot_dir()
    if not root.exists():
        return
    cutoff = (now or datetime.now()).timestamp() - (PUBLIC_PC_REPORT_RETENTION_DAYS * 86400)
    for path in root.glob("*.png"):
        try:
            if path.is_file() and path.stat().st_mtime < cutoff:
                path.unlink()
        except OSError:
            continue


def worker_server_identity_file() -> Path:
    return artifacts_dir / "public_pc" / "worker_server_identity.json"


def worker_heartbeat_file() -> Path:
    return artifacts_dir / "public_pc" / "worker_heartbeat.json"


def _worker_server_identity_unlocked() -> dict[str, str]:
    path = worker_server_identity_file()
    payload: dict[str, object] = {}
    if path.exists():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            loaded = {}
        if isinstance(loaded, dict):
            payload = loaded
    instance_id = str(payload.get("instance_id") or "").strip()
    if not instance_id:
        instance_id = str(uuid4())
        write_json_atomic(path, {"instance_id": instance_id})
    return {
        "instance_id": instance_id,
        "version": package_version(),
        "deployment": "ambulance_return_bot_nas",
    }


def worker_server_identity() -> dict[str, str]:
    with _public_pc_report_lock:
        return _worker_server_identity_unlocked()


def _worker_control_text(
    data: Mapping[str, object],
    key: str,
    limit: int,
    *,
    required: bool = False,
) -> str:
    value = data.get(key, "")
    if value is None and not required:
        return ""
    if not isinstance(value, str):
        abort(400)
    text = value.strip()
    if len(text) > limit or (required and not text):
        abort(400)
    return text


def _normalize_worker_control_remote_update(data: object) -> dict[str, object] | None:
    if data is None:
        return None
    if not isinstance(data, Mapping):
        abort(400)
    request_id = _worker_control_text(data, "request_id", 128, required=True)
    status = _worker_control_text(data, "status", 64, required=True)
    if status not in {"waiting_busy", "waiting_idle"}:
        abort(400)
    return {
        "request_id": request_id,
        "status": status,
        "detail": _worker_control_text(data, "detail", 512),
    }


def _normalize_worker_control_payload(data: object) -> dict[str, object]:
    if not isinstance(data, Mapping):
        abort(400)
    route_data = data.get("route")
    if not isinstance(route_data, Mapping):
        abort(400)
    pid = data.get("pid")
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        abort(400)
    state = _worker_control_text(data, "state", 64, required=True)
    if state not in WORKER_HEARTBEAT_STATES:
        abort(400)
    identity_status = _worker_control_text(route_data, "identity_status", 32, required=True)
    if identity_status not in WORKER_ROUTE_IDENTITY_STATUSES:
        abort(400)
    return {
        "worker_id": _worker_control_text(data, "worker_id", 128, required=True),
        "package_version": _worker_control_text(data, "package_version", 128, required=True),
        "pid": pid,
        "process_started_at": _worker_control_text(data, "process_started_at", 64, required=True),
        "execution_mode": _worker_control_text(data, "execution_mode", 64, required=True),
        "package_path": _worker_control_text(data, "package_path", 512, required=True),
        "state": state,
        "activity": _worker_control_text(data, "activity", 128),
        "busy_reason": _worker_control_text(data, "busy_reason", 512),
        "request_id": _worker_control_text(data, "request_id", 128),
        "route": {
            "name": _worker_control_text(route_data, "name", 64, required=True),
            "identity_status": identity_status,
            "instance_id": _worker_control_text(route_data, "instance_id", 128),
        },
        "remote_update": _normalize_worker_control_remote_update(data.get("remote_update")),
    }


def _read_worker_heartbeats_unlocked() -> dict[str, dict[str, object]]:
    path = worker_heartbeat_file()
    if not path.exists():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return {}
    workers = payload.get("workers") if isinstance(payload, dict) else None
    if not isinstance(workers, Mapping):
        return {}
    heartbeats: dict[str, dict[str, object]] = {}
    for worker_id, record in workers.items():
        normalized_worker_id = str(worker_id or "").strip()
        if normalized_worker_id and isinstance(record, Mapping):
            heartbeats[normalized_worker_id] = dict(record)
    return heartbeats


def worker_heartbeat_is_fresh(heartbeat: Mapping[str, object]) -> bool:
    try:
        received_at = datetime.fromisoformat(str(heartbeat.get("received_at") or ""))
    except ValueError:
        return False
    age = (datetime.now(received_at.tzinfo) - received_at).total_seconds()
    return 0 <= age <= WORKER_HEARTBEAT_ONLINE_SECONDS


def task_entry_duty_desk_online() -> bool | None:
    # NAS entry depends on the public-duty Worker. Local desktop entry has its own runner.
    if not nas_record_folders_enabled():
        return None
    with _public_pc_report_lock:
        heartbeat = _read_worker_heartbeats_unlocked().get(TASK_ENTRY_DUTY_WORKER_ID, {})
    return heartbeat.get("state") in ("idle", "busy") and worker_heartbeat_is_fresh(heartbeat)


def _upsert_worker_heartbeat_unlocked(data: Mapping[str, object], received_at: datetime) -> dict[str, object]:
    route = data.get("route")
    normalized_route = route if isinstance(route, Mapping) else {}
    worker_id = str(data.get("worker_id") or "").strip()
    heartbeat = {
        "worker_id": worker_id,
        "package_version": str(data.get("package_version") or "").strip(),
        "pid": int(data.get("pid") or 0),
        "process_started_at": str(data.get("process_started_at") or "").strip(),
        "execution_mode": str(data.get("execution_mode") or "").strip(),
        "package_path": str(data.get("package_path") or "").strip(),
        "state": str(data.get("state") or "").strip(),
        "activity": str(data.get("activity") or "").strip(),
        "busy_reason": str(data.get("busy_reason") or "").strip(),
        "request_id": str(data.get("request_id") or "").strip(),
        "route": {
            "name": str(normalized_route.get("name") or "").strip(),
            "identity_status": str(normalized_route.get("identity_status") or "").strip(),
            "instance_id": str(normalized_route.get("instance_id") or "").strip(),
        },
        "received_at": received_at.isoformat(timespec="seconds"),
    }
    heartbeats = _read_worker_heartbeats_unlocked()
    heartbeats[worker_id] = heartbeat
    write_json_atomic(worker_heartbeat_file(), {"workers": heartbeats})
    return heartbeat


REMOTE_UPDATE_TARGETS = {"ambulance_worker", "duty_gui"}


def normalize_remote_update_target(value: object) -> str:
    target = str(value or "").strip().lower()
    return target if target in REMOTE_UPDATE_TARGETS else "ambulance_worker"


def remote_update_command_file(target: object = "ambulance_worker") -> Path:
    normalized_target = normalize_remote_update_target(target)
    filename = "remote_update.json" if normalized_target == "ambulance_worker" else "sinposmart_remote_update.json"
    return artifacts_dir / "public_pc" / filename


def remote_update_csrf_token() -> str:
    secret = os.getenv("WORKER_TOKEN", "").strip().encode("utf-8")
    if not secret:
        return ""
    return hmac.new(secret, b"ambulance-remote-update-admin", hashlib.sha256).hexdigest()


def site_manual_complete_token(task_id: str, site_key: str, vehicle_key: str = "") -> str:
    secret = os.getenv("WORKER_TOKEN", "").strip().encode("utf-8")
    if len(secret) < 32:
        return ""
    message = f"ambulance-manual-complete\x00{task_id}\x00{site_key}\x00{vehicle_key}".encode("utf-8")
    return hmac.new(secret, message, hashlib.sha256).hexdigest()


def site_vehicle_candidate_token(
    task_id: str,
    site_key: str,
    vehicle_key: str,
    candidate_vehicle: str,
) -> str:
    secret = os.getenv("WORKER_TOKEN", "").strip().encode("utf-8")
    if len(secret) < 32:
        return ""
    message = (
        f"ambulance-vehicle-candidate\x00{task_id}\x00{site_key}\x00"
        f"{vehicle_key}\x00{candidate_vehicle}"
    ).encode("utf-8")
    return hmac.new(secret, message, hashlib.sha256).hexdigest()


def remote_update_admin_token() -> str:
    return os.getenv("REMOTE_UPDATE_ADMIN_TOKEN", "").strip()


def _archive_remote_update_diagnostics(command: dict, target: object) -> dict:
    summary, marker, encoded = str(command.get("detail") or "").partition("；耗材慢速階段=")
    if not marker or len(encoded) > 16384 or not command.get("request_id"):
        return command
    try:
        data = json.loads(encoded)
        start = datetime.fromisoformat(data["start"])
        end = datetime.fromisoformat(data["end"])
        seconds = data["seconds"]
        rows = data["stages"]
        if (start.tzinfo is None or end.tzinfo is None or end < start
                or type(seconds) not in (int, float) or not math.isfinite(seconds)
                or seconds < 0 or abs((end - start).total_seconds() - seconds) > 1
                or not isinstance(rows, list) or len(rows) > 64):
            return command
        stages = []
        previous = start
        for row in rows:
            if (not isinstance(row, list) or len(row) != 2
                    or row[0] not in SITE_STAGE_DEFINITIONS["consumables"]):
                return command
            at = datetime.fromisoformat(row[1])
            if at.tzinfo is None or not previous <= at <= end:
                return command
            stages.append([row[0], at.isoformat()])
            previous = at
        diagnostic = {"start": start.isoformat(), "end": end.isoformat(), "seconds": seconds, "stages": stages}
        normalized_target = normalize_remote_update_target(target)
        request_id = str(command["request_id"])
        digest = hashlib.sha256(request_id.encode("utf-8")).hexdigest()
        path = artifacts_dir / "public_pc" / "remote_update_diagnostics" / f"{normalized_target}-{digest}.json"
        if path.exists():
            saved = json.loads(path.read_text(encoding="utf-8"))
            if saved.get("request_id") != request_id or saved.get("diagnostic") != diagnostic:
                return command
        else:
            write_json_atomic(path, {
                "request_id": request_id,
                "target": normalized_target,
                "status": command.get("status"),
                "before_version": command.get("before_version", ""),
                "installed_version": command.get("installed_version", ""),
                "recorded_at": command.get("updated_at", ""),
                "diagnostic": diagnostic,
            })
    except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError):
        # Keep the original result recoverable if validation or durable storage fails.
        return command
    return {**command, "detail": summary.strip(), "diagnostic_record": path.name}


def _read_remote_update_command_unlocked(target: object = "ambulance_worker") -> dict:
    path = remote_update_command_file(target)
    if not path.exists():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return _archive_remote_update_diagnostics(payload, target) if isinstance(payload, dict) else {}


def remote_update_stale_seconds() -> int:
    try:
        return max(60, int(os.getenv("REMOTE_UPDATE_STALE_SECONDS", "3600")))
    except ValueError:
        return 3600


def remote_update_command_is_stale(command: dict, now: datetime | None = None) -> bool:
    if str(command.get("status") or "") not in REMOTE_UPDATE_ACTIVE_STATUSES:
        return False
    if (
        command.get("target") == "duty_gui"
        and command.get("status") in {"staged", "waiting_handoff"}
        and str(command.get("worker_id") or "").strip()
    ):
        # Downloaded packages wait for their owner's safe logout, including offline periods.
        return False
    timestamp = str(command.get("updated_at") or command.get("requested_at") or "").strip()
    if not timestamp:
        return False
    local_zone = timezone(timedelta(hours=8))

    def with_timezone(value: datetime) -> datetime:
        # Legacy command timestamps without an offset are Taiwan local time.
        return value.replace(tzinfo=local_zone) if value.tzinfo is None else value.astimezone(local_zone)

    try:
        updated_at = with_timezone(datetime.fromisoformat(timestamp))
    except ValueError:
        return False
    if command.get("target") == "duty_gui" and command.get("status") in {
        "staged", "waiting_handoff", "waiting_busy", "waiting_idle",
    }:
        try:
            last_seen_at = with_timezone(datetime.fromisoformat(str(command.get("last_seen_at") or "")))
            updated_at = max(updated_at, last_seen_at)
        except (ValueError, TypeError):
            pass
    current = with_timezone(now) if now is not None else datetime.now(local_zone)
    return (current - updated_at).total_seconds() > remote_update_stale_seconds()


def _expire_remote_update_command_unlocked(command: dict, target: object = "ambulance_worker") -> dict:
    if not remote_update_command_is_stale(command):
        return command
    expired = {
        **command,
        "status": "timed_out",
        "detail": "遠端更新命令逾時，請確認公務電腦 Worker 是否在線。",
        "updated_at": datetime.now().isoformat(timespec="seconds"),
        "completed_at": datetime.now().isoformat(timespec="seconds"),
    }
    write_json_atomic(remote_update_command_file(target), expired)
    return expired


def _claim_remote_update_command_unlocked(
    worker_id: str,
    package_version: str,
    *,
    allow_claim: bool,
    target: object = "ambulance_worker",
) -> tuple[dict[str, object] | None, str]:
    normalized_target = normalize_remote_update_target(target)
    command = _expire_remote_update_command_unlocked(
        _read_remote_update_command_unlocked(normalized_target),
        normalized_target,
    )
    if str(command.get("status") or "") not in REMOTE_UPDATE_ACTIVE_STATUSES:
        # Deliver an expired command only to its owner for local install-result reconciliation.
        if (
            normalized_target == "duty_gui"
            and command.get("status") == "timed_out"
            and allow_claim
            and worker_id
            and command.get("worker_id") == worker_id
        ):
            return command, "reconcile_terminal"
        return None, "no_active_command"
    if not allow_claim:
        return None, "unverified_route"
    owner = str(command.get("worker_id") or "").strip()
    if owner and owner != worker_id:
        return None, "owned_by_other_worker"
    if not owner:
        command["worker_id"] = worker_id
    command.setdefault("target", normalized_target)
    if package_version and not str(command.get("before_version") or "").strip():
        command["before_version"] = package_version
    command["last_seen_at"] = datetime.now().isoformat(timespec="seconds")
    write_json_atomic(remote_update_command_file(normalized_target), command)
    return command, "claimed"


def _apply_remote_update_status_unlocked(
    request_id: str,
    data: Mapping[str, object],
    *,
    target: object = "ambulance_worker",
) -> tuple[dict[str, object] | None, str]:
    normalized_target = normalize_remote_update_target(target)
    command = _expire_remote_update_command_unlocked(
        _read_remote_update_command_unlocked(normalized_target),
        normalized_target,
    )
    if str(command.get("request_id") or "") != request_id:
        return None, "not_found"
    status = str(data.get("status") or "").strip()
    if status not in REMOTE_UPDATE_STATUSES:
        return command, "invalid_status"
    current_status = str(command.get("status") or "").strip()
    owner = str(command.get("worker_id") or "").strip()
    supplied_worker_id = str(data.get("worker_id") or "").strip()
    if owner:
        idempotent_terminal_retry = current_status in REMOTE_UPDATE_TERMINAL_STATUSES and status == current_status
        if supplied_worker_id != owner and not (idempotent_terminal_retry and not supplied_worker_id):
            return command, "owner_conflict"
    else:
        if not supplied_worker_id:
            return command, "owner_conflict"
        command["worker_id"] = supplied_worker_id
    if current_status in REMOTE_UPDATE_TERMINAL_STATUSES:
        if status == current_status:
            return command, "idempotent"
        if not (
            normalized_target == "duty_gui"
            and current_status == "timed_out"
            and owner and supplied_worker_id == owner
            and status in {"completed", "up_to_date"}
            and str(data.get("installed_version") or "").strip()
            and type(data.get("exit_code")) is int and data["exit_code"] == 0
        ):
            return command, "terminal_conflict"
        command["timed_out_at"] = command.get("completed_at") or command.get("updated_at")
    elif status not in REMOTE_UPDATE_TRANSITIONS.get(current_status, set()):
        return command, "transition_conflict"
    now = datetime.now().isoformat(timespec="seconds")
    command["status"] = status
    command["updated_at"] = now
    for key in ("detail", "before_version", "installed_version", "exit_code"):
        if key in data:
            command[key] = data[key]
    if status == "updating":
        command["started_at"] = now
    if status in REMOTE_UPDATE_TERMINAL_STATUSES:
        command["completed_at"] = now
    command = _archive_remote_update_diagnostics(command, normalized_target)
    write_json_atomic(remote_update_command_file(normalized_target), command)
    return command, "updated"


def read_remote_update_command(target: object = "ambulance_worker") -> dict:
    normalized_target = normalize_remote_update_target(target)
    with _public_pc_report_lock:
        return _expire_remote_update_command_unlocked(
            _read_remote_update_command_unlocked(normalized_target),
            normalized_target,
        )


def create_remote_update_command(target: object = "ambulance_worker") -> tuple[dict, bool]:
    normalized_target = normalize_remote_update_target(target)
    with _public_pc_report_lock:
        current = _expire_remote_update_command_unlocked(
            _read_remote_update_command_unlocked(normalized_target),
            normalized_target,
        )
        if str(current.get("status") or "") in REMOTE_UPDATE_ACTIVE_STATUSES:
            return current, False
        now = datetime.now().isoformat(timespec="seconds")
        command = {
            "request_id": str(uuid4()),
            "target": normalized_target,
            "status": "pending",
            "requested_at": now,
            "updated_at": now,
            "worker_id": "",
            "before_version": "",
            "installed_version": "",
            "detail": "等待公務電腦接收更新命令。",
        }
        write_json_atomic(remote_update_command_file(normalized_target), command)
        return command, True


def remote_update_admin_view(target: object = "ambulance_worker") -> dict:
    command = read_remote_update_command(target)
    status = str(command.get("status") or "").strip()
    status_class_name = ""
    if status in {"completed", "up_to_date"}:
        status_class_name = "complete"
    elif status in {"failed", "timed_out"}:
        status_class_name = "failed"
    elif status == "updating":
        status_class_name = "running"
    return {
        **command,
        "status": status,
        "status_label": REMOTE_UPDATE_STATUS_LABELS.get(status, "尚未下達更新命令"),
        "status_class": status_class_name,
        "active": status in REMOTE_UPDATE_ACTIVE_STATUSES,
    }


def _load_public_pc_reports(*, strict: bool = False) -> list[dict]:
    found_file = False
    for path in (public_pc_report_file(), public_pc_report_backup_file()):
        if not path.exists():
            continue
        found_file = True
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        reports = payload.get("tasks") if isinstance(payload, dict) else None
        if isinstance(reports, list):
            return [item for item in reports if isinstance(item, dict)]
    if strict and found_file:
        raise ValueError("救災救護後台案件主檔與備份均無法讀取，已停止寫入以保留現場資料。")
    return []


def _recent_public_pc_reports(reports: list[dict], now: datetime) -> list[dict]:
    cutoff = now - timedelta(days=PUBLIC_PC_REPORT_RETENTION_DAYS)
    recent: list[dict] = []
    for item in reports:
        raw_time = str(item.get("updated_at") or item.get("created_at") or "").strip()
        try:
            updated_at = datetime.fromisoformat(raw_time)
        except ValueError:
            recent.append(item)
            continue
        if updated_at >= cutoff:
            recent.append(item)
    return recent


def _public_pc_reports_unlocked(now: datetime) -> list[dict]:
    stored_reports = _load_public_pc_reports()
    reports = _recent_public_pc_reports(stored_reports, now)
    if len(reports) != len(stored_reports):
        output = {"tasks": reports}
        write_json_atomic(public_pc_report_file(), output)
        write_json_atomic(public_pc_report_backup_file(), output)
    return sorted(reports, key=lambda item: str(item.get("updated_at") or ""), reverse=True)


def public_pc_reports(now: datetime | None = None) -> list[dict]:
    with _public_pc_report_lock:
        return _public_pc_reports_unlocked(now or datetime.now())


def _latest_task_report_version(reports: Sequence[Mapping[str, object]]) -> tuple[str, str]:
    latest_version = ""
    latest_at = ""
    for report in reports:
        version = str(report.get("package_version") or "").strip()
        report_at = str(
            report.get("updated_at") or report.get("time") or report.get("created_at") or ""
        ).strip()
        if not latest_at or report_at >= latest_at:
            latest_version = version
            latest_at = report_at
    return latest_version, latest_at


def _worker_route_label(route: object) -> str:
    if not isinstance(route, Mapping):
        return "尚未確認"
    name = str(route.get("name") or "").strip()
    identity_status = str(route.get("identity_status") or "").strip()
    if not name:
        return "尚未確認"
    name_label = {"lan": "區網", "tailscale": "Tailscale"}.get(name, name)
    status_label = "已驗證" if identity_status == "verified" else "未驗證"
    return f"{name_label}（{status_label}）"


def worker_heartbeat_admin_view(
    reports: Sequence[Mapping[str, object]],
    now: datetime | None = None,
) -> dict[str, object]:
    now_value = now or datetime.now()
    with _public_pc_report_lock:
        heartbeats = _read_worker_heartbeats_unlocked()
    latest_heartbeat = max(
        heartbeats.values(),
        key=lambda item: str(item.get("received_at") or ""),
        default={},
    )
    received_at = str(latest_heartbeat.get("received_at") or "").strip()
    received_datetime: datetime | None = None
    if received_at:
        try:
            received_datetime = datetime.fromisoformat(received_at)
        except ValueError:
            received_datetime = None
    seconds_since_received = (
        (now_value - received_datetime).total_seconds() if received_datetime is not None else None
    )
    online = (
        seconds_since_received is not None
        and 0 <= seconds_since_received <= WORKER_HEARTBEAT_ONLINE_SECONDS
    )
    last_task_report_version, last_task_report_at = _latest_task_report_version(reports)
    if not latest_heartbeat:
        status_label = "尚未收到心跳"
    elif online:
        status_label = "在線"
    else:
        status_label = "離線"
    return {
        "online": online,
        "status_class": "complete" if online else "failed",
        "status_label": status_label,
        "worker_id": str(latest_heartbeat.get("worker_id") or "").strip(),
        "last_seen_at": received_at,
        "package_version": str(latest_heartbeat.get("package_version") or "").strip(),
        "state": str(latest_heartbeat.get("state") or "").strip(),
        "activity": str(latest_heartbeat.get("activity") or "").strip(),
        "busy_reason": str(latest_heartbeat.get("busy_reason") or "").strip(),
        "route_label": _worker_route_label(latest_heartbeat.get("route")),
        "last_task_report_version": last_task_report_version,
        "last_task_report_at": last_task_report_at,
    }


def task_completion_label(payload: dict) -> str:
    snapshot = task_completion_snapshot(payload)
    if snapshot["all_complete"]:
        return f"{snapshot['site_count_label']}登打完成"
    return task_progress_summary(payload)


def public_pc_report_result(report: dict) -> str:
    snapshot = task_completion_snapshot(report)
    if snapshot["all_complete"]:
        return "success"
    if snapshot["failed_site_keys"]:
        return "failed"
    return "pending"


def public_pc_report_service_type(report: dict) -> str:
    task = report.get("task") if isinstance(report.get("task"), dict) else {}
    return "disaster" if str(task.get("service_type") or "ems").strip().lower() == "disaster" else "ems"


def upsert_public_pc_report(data: dict) -> dict:
    with _public_pc_report_lock:
        path = public_pc_report_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        now_value = datetime.now()
        current_reports = _recent_public_pc_reports(_load_public_pc_reports(strict=True), now_value)
        task = data.get("task") if isinstance(data.get("task"), dict) else {}
        task_id = str(data.get("task_id") or task.get("task_id") or "").strip()
        now = now_value.isoformat(timespec="seconds")
        event_id = str(data.get("event_id") or "").strip() or str(uuid4())
        ack_id = str(data.get("ack_id") or event_id).strip() or event_id
        operator_label = str(data.get("operator") or data.get("user") or "未知使用者")
        synced_account = str(data.get("synced_account") or operator_label)
        incoming_site_statuses_provided = isinstance(data.get("site_statuses"), dict)
        incoming_site_statuses = data.get("site_statuses") if incoming_site_statuses_provided else {}
        event_status = str(data.get("status") or "")
        event_detail = public_pc_event_display_detail(
            event_status,
            str(data.get("detail") or ""),
            incoming_site_statuses,
        )
        event = {
            "event_id": event_id,
            "ack_id": ack_id,
            "time": str(data.get("time") or now),
            "operator": operator_label,
            "user": operator_label,
            "synced_account": synced_account,
            "worker_id": str(data.get("worker_id") or ""),
            "package_version": str(data.get("package_version") or ""),
            "action": public_pc_action_for_task(task, str(data.get("action") or "更新")),
            "status": event_status,
            "detail": event_detail,
            "vehicle_key": str(data.get("vehicle_key") or "").strip(),
            **{field: str(data.get(field) or "") for field in DIAGNOSTIC_FIELDS},
        }
        reports = [item for item in current_reports if str(item.get("task_id") or "") != task_id]
        existing = next((item for item in current_reports if str(item.get("task_id") or "") == task_id), {})
        events = list(existing.get("events") or [])
        known_event_ids = {str(item.get("event_id") or "").strip() for item in events if isinstance(item, dict)}
        if event_id in known_event_ids:
            return existing
        record_folders = list(existing.get("record_folders") or [])
        for folder_path in data.get("record_folders") or []:
            if isinstance(folder_path, str) and folder_path.strip() and folder_path not in record_folders:
                record_folders.append(folder_path)
        events.append(event)
        site_login_accounts = (
            data.get("site_login_accounts")
            if isinstance(data.get("site_login_accounts"), dict)
            else existing.get("site_login_accounts", {})
        )
        stored_task = task or (
            existing.get("task") if isinstance(existing.get("task"), dict) else {}
        )
        site_statuses = (
            incoming_site_statuses
            if incoming_site_statuses_provided
            else existing.get("site_statuses", {})
        )
        if " 階段：" in str(data.get("action") or ""):
            # A delayed progress notification must not roll back a newer result snapshot.
            site_statuses = dict(site_statuses)
            for site_key, previous in dict(existing.get("site_statuses") or {}).items():
                incoming = site_statuses.get(site_key)
                if not isinstance(previous, dict) or not isinstance(incoming, dict):
                    continue
                previous_time = str(previous.get("updated_at") or "")
                incoming_time = str(incoming.get("updated_at") or "")
                if previous_time and incoming_time and (
                    previous_time > incoming_time
                    or (previous_time == incoming_time and status_class(str(previous.get("status") or "")) in {"complete", "failed", "waiting"})
                ):
                    site_statuses[site_key] = previous
        if str(data.get("action") or "").strip() == PUBLIC_PC_LEGACY_RECONCILE_ACTION:
            site_statuses = _preserve_public_pc_completed_site_statuses(
                site_statuses,
                existing.get("site_statuses", {}),
            )
        site_statuses = _preserve_public_pc_vehicle_reconciliation(
            site_statuses,
            existing.get("site_statuses", {}),
        )
        site_statuses = _store_public_pc_failure_evidence(
            task_id,
            site_statuses,
            data.get("failure_evidence"),
            existing.get("site_statuses", {}),
            now_value,
        )
        if event_id not in known_event_ids and status_class(event_status) == "failed":
            # Keep the failure's own diagnostics; later success snapshots must not rewrite history.
            failures = {}
            reported_site = event_site_key({"action": event["action"], "status": event_status})
            evidence_by_site = data.get("failure_evidence")
            evidence_by_site = evidence_by_site if isinstance(evidence_by_site, dict) else {}
            for site_key, source in site_statuses.items():
                if status_class(source.get("status")) != "failed":
                    continue
                if reported_site in VALID_SITE_KEYS and reported_site != site_key:
                    continue
                failure = {key: source[key] for key in ("key", "status", "detail", "updated_at", *DIAGNOSTIC_FIELDS)
                           if key in source}
                evidence = evidence_by_site.get(site_key, {})
                if isinstance(evidence, dict):
                    previous_site = (existing.get("site_statuses") or {}).get(site_key) or {}
                    previous_captures = {(item.get("sha256"), item.get("captured_at"))
                                         for item in previous_site.get("failure_screenshots") or []
                                         if isinstance(item, dict)}
                    screenshots = evidence.get("screenshots")
                    screenshots = screenshots if isinstance(screenshots, list) else []
                    captures = set()
                    for item in screenshots:
                        if not isinstance(item, dict):
                            continue
                        encoded = str(item.get("content_base64") or "")
                        if len(encoded) > ((PUBLIC_PC_FAILURE_SCREENSHOT_MAX_BYTES + 2) // 3) * 4:
                            continue
                        try:
                            captures.add(hashlib.sha256(base64.b64decode(encoded, validate=True)).hexdigest())
                        except (ValueError, binascii.Error):
                            continue
                    failure["failure_screenshots"] = [dict(item) for item in source.get("failure_screenshots") or []
                                                      if isinstance(item, dict) and item.get("sha256") in captures
                                                      and (item.get("sha256"), item.get("captured_at")) not in previous_captures]
                    if evidence:
                        failure["failure_screenshot_error"] = source.get("failure_screenshot_error", "")
                failures[site_key] = failure
            event["failure_sites"] = failures
        overall_status = str(data.get("overall_status") or existing.get("overall_status") or "")
        if (
            str(data.get("action") or "").strip() == PUBLIC_PC_LEGACY_RECONCILE_ACTION
            and public_pc_report_result({"task": stored_task, "site_statuses": site_statuses}) == "success"
        ):
            overall_status = "desktop_fast_completed"
        payload = {
            **existing,
            "task_id": task_id,
            "title": str(data.get("title") or task_title(stored_task) or task_id),
            "task": stored_task,
            "operator": operator_label,
            "user": operator_label,
            "synced_account": synced_account,
            "site_login_accounts": site_login_accounts,
            "worker_id": event["worker_id"],
            "package_version": event["package_version"] or str(existing.get("package_version") or ""),
            "overall_status": overall_status,
            "site_statuses": site_statuses,
            "completion": task_completion_snapshot(
                {
                    "task": stored_task,
                    "site_statuses": site_statuses,
                }
            ),
            "created_at": str(data.get("created_at") or existing.get("created_at") or now),
            "updated_at": now,
            "last_action": event["action"],
            "last_status": event["status"],
            "last_detail": event["detail"],
            "record_folders": record_folders,
            "events": events,
        }
        reports.insert(0, payload)
        output = {"tasks": reports}
        write_json_atomic(path, output)
        write_json_atomic(public_pc_report_backup_file(), output)
        return payload


def _preserve_public_pc_vehicle_reconciliation(
    site_statuses: object,
    existing_site_statuses: object,
) -> dict[str, dict]:
    raw_statuses = site_statuses if isinstance(site_statuses, Mapping) else {}
    statuses = {
        str(site_key): dict(site)
        for site_key, site in raw_statuses.items()
        if isinstance(site, dict)
    }
    existing_statuses = existing_site_statuses if isinstance(existing_site_statuses, Mapping) else {}
    for raw_site_key, raw_existing_site in existing_statuses.items():
        if not isinstance(raw_existing_site, Mapping):
            continue
        existing_reconciliation = raw_existing_site.get("vehicle_reconciliation")
        if not isinstance(existing_reconciliation, Mapping):
            continue
        site_key = str(raw_site_key or "").strip()
        current_site = statuses.setdefault(site_key, {})
        current_reconciliation = current_site.get("vehicle_reconciliation")
        if not isinstance(current_reconciliation, Mapping) or not current_reconciliation.get("targets"):
            current_site["vehicle_reconciliation"] = deepcopy(dict(existing_reconciliation))
    return statuses


def _preserve_public_pc_completed_site_statuses(
    site_statuses: object,
    existing_site_statuses: object,
) -> dict[str, dict]:
    raw_statuses = site_statuses if isinstance(site_statuses, Mapping) else {}
    statuses = {
        str(site_key): deepcopy(dict(site))
        for site_key, site in raw_statuses.items()
        if isinstance(site, Mapping)
    }
    existing_statuses = existing_site_statuses if isinstance(existing_site_statuses, Mapping) else {}
    for raw_site_key, raw_existing_site in existing_statuses.items():
        if not isinstance(raw_existing_site, Mapping):
            continue
        site_key = str(raw_site_key or "").strip()
        existing_site = dict(raw_existing_site)
        current_site = statuses.get(site_key, {})
        if site_is_complete(existing_site.get("status")) and not site_is_complete(current_site.get("status")):
            statuses[site_key] = deepcopy(existing_site)
    return statuses


def _store_public_pc_failure_evidence(
    task_id: str,
    site_statuses: dict,
    failure_evidence: object,
    existing_site_statuses: object,
    now: datetime,
) -> dict:
    _cleanup_public_pc_failure_screenshots(now)
    return store_task_failure_evidence(
        artifacts_dir, task_id, site_statuses, failure_evidence, existing_site_statuses,
        max_bytes=PUBLIC_PC_FAILURE_SCREENSHOT_MAX_BYTES, max_count=PUBLIC_PC_FAILURE_SCREENSHOT_MAX_COUNT,
    )


def _collect_public_pc_failure_evidence(task_id: str, site_statuses: object) -> dict[str, dict]:
    return collect_task_failure_evidence(
        artifacts_dir, task_id, site_statuses,
        max_bytes=PUBLIC_PC_FAILURE_SCREENSHOT_MAX_BYTES, max_count=PUBLIC_PC_FAILURE_SCREENSHOT_MAX_COUNT,
    )


def _enqueue_public_pc_report(payload: dict) -> None:
    with _public_pc_pending_report_lock:
        path = public_pc_pending_report_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(payload, ensure_ascii=False) + "\n")


def _load_pending_public_pc_reports() -> list[dict]:
    with _public_pc_pending_report_lock:
        path = public_pc_pending_report_file()
        if not path.exists():
            return []
        entries: list[dict] = []
        for line_number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            text = line.strip()
            if not text:
                continue
            try:
                payload = json.loads(text)
            except json.JSONDecodeError as exc:
                raise ValueError(f"invalid public-PC outbox JSON at line {line_number}") from exc
            if not isinstance(payload, dict):
                raise ValueError(f"invalid public-PC outbox entry at line {line_number}")
            if not str(payload.get("event_id") or "").strip():
                raise ValueError(f"missing public-PC outbox event ID at line {line_number}")
            entries.append(payload)
        return entries


def _public_pc_report_spool_digest(event_id: str) -> str:
    return hashlib.sha256(str(event_id).encode("utf-8")).hexdigest()


def _persist_public_pc_report_spool(payload: dict) -> Path:
    event_id = str(payload.get("event_id") or "").strip()
    if not event_id:
        raise ValueError("missing public-PC spool event ID")
    spool_dir = public_pc_pending_report_spool_dir()
    spool_dir.mkdir(parents=True, exist_ok=True)
    digest = _public_pc_report_spool_digest(event_id)
    existing = sorted(spool_dir.glob(f"*-{digest}.json"))
    path = existing[0] if existing else spool_dir / f"{time.time_ns():020d}-{digest}.json"
    write_json_atomic(path, payload)
    return path


def _load_public_pc_report_spool_entry(path: Path) -> dict:
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError(f"invalid public-PC spool entry: {path.name}")
    event_id = str(payload.get("event_id") or "").strip()
    if not event_id:
        raise ValueError(f"missing public-PC spool event ID: {path.name}")
    if not path.name.endswith(f"-{_public_pc_report_spool_digest(event_id)}.json"):
        raise ValueError(f"public-PC spool event ID mismatch: {path.name}")
    return payload


def _deliver_public_pc_report_spool(server_url: str, *, retain_after_ack: bool = False) -> bool:
    spool_dir = public_pc_pending_report_spool_dir()
    if not spool_dir.exists():
        return True
    for path in sorted(spool_dir.glob("*.json")):
        try:
            payload = _load_public_pc_report_spool_entry(path)
            if retain_after_ack and payload.get("_spool_checkpoint_acked") is True:
                continue
            expected_event_id = str(payload["event_id"]).strip()
            outbound = dict(payload)
            outbound.pop("_spool_checkpoint_acked", None)
            ack_payload = _post_public_pc_report(server_url, outbound)
            ack_id = (
                str(ack_payload.get("ack_id") or "").strip()
                if isinstance(ack_payload, dict)
                else ""
            )
            if ack_id != expected_event_id:
                return False
            if retain_after_ack:
                payload["_spool_checkpoint_acked"] = True
                write_json_atomic(path, payload)
            else:
                path.unlink()
        except PUBLIC_PC_LEGACY_RECONCILE_ERRORS as exc:
            print(
                f"[public_pc_report] spool delivery deferred file={path.name} "
                f"error={type(exc).__name__}",
                flush=True,
            )
            return False
    return True


def _write_pending_public_pc_reports(entries: list[dict]) -> None:
    with _public_pc_pending_report_lock:
        path = public_pc_pending_report_file()
        if not entries:
            try:
                path.unlink()
            except FileNotFoundError:
                pass
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        body = "\n".join(json.dumps(entry, ensure_ascii=False) for entry in entries) + "\n"
        tmp_path = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
        try:
            tmp_path.write_text(body, encoding="utf-8")
            tmp_path.replace(path)
        finally:
            try:
                tmp_path.unlink()
            except FileNotFoundError:
                pass


def _post_public_pc_report(server_url: str, payload: dict) -> dict:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        f"{server_url}/worker/public-pc-task-events",
        data=data,
        headers={**worker_headers(), "Content-Type": "application/json"},
        method="POST",
    )
    with _NAS_API_OPENER.open(req, timeout=3) as response:
        response_body = response.read().decode("utf-8")
    try:
        return json.loads(response_body) if response_body else {}
    except json.JSONDecodeError:
        return {}


def _deliver_pending_public_pc_reports(
    server_url: str,
    pending: list[dict],
    *,
    task_id: str = "",
    action: str = "",
) -> bool:
    sent_count = 0
    try:
        for index, entry in enumerate(pending, start=1):
            expected_event_id = str(entry.get("event_id") or "").strip()
            if not expected_event_id:
                break
            ack_payload = _post_public_pc_report(server_url, entry)
            ack_id = (
                str(ack_payload.get("ack_id") or "").strip()
                if isinstance(ack_payload, dict)
                else ""
            )
            if ack_id != expected_event_id:
                break
            sent_count = index
    except (OSError, urllib.error.URLError) as exc:
        remaining = pending[sent_count:]
        _write_pending_public_pc_reports(remaining)
        context = f" task_id={task_id} action={action}" if task_id or action else ""
        print(f"[public_pc_report] pending{context} server={server_url} error={exc}", flush=True)
        return not remaining

    remaining = pending[sent_count:]
    _write_pending_public_pc_reports(remaining)
    return not remaining


def flush_pending_public_pc_reports() -> bool:
    if not public_pc_reporting_enabled():
        return False
    server_url = public_pc_report_server_url()
    if not server_url:
        return False
    main_flushed = False
    spool_flushed = False
    spool_delivery_allowed = True
    main_unreadable = False
    with _public_pc_pending_report_lock:
        try:
            pending = _load_pending_public_pc_reports()
            main_flushed = not pending or _deliver_pending_public_pc_reports(server_url, pending)
            spool_delivery_allowed = main_flushed
        except PUBLIC_PC_LEGACY_RECONCILE_ERRORS as exc:
            main_unreadable = True
            print(
                f"[public_pc_report] pending flush deferred server={server_url} "
                f"error={type(exc).__name__}",
                flush=True,
            )
        if spool_delivery_allowed:
            try:
                spool_flushed = _deliver_public_pc_report_spool(
                    server_url,
                    retain_after_ack=main_unreadable,
                )
            except PUBLIC_PC_LEGACY_RECONCILE_ERRORS as exc:
                print(
                    f"[public_pc_report] spool flush deferred server={server_url} "
                    f"error={type(exc).__name__}",
                    flush=True,
                )
    return main_flushed and spool_flushed


def report_public_pc_task_event(payload: dict, action: str, *, event_id: str = "") -> bool:
    if not public_pc_reporting_enabled():
        return False
    task = dict(payload.get("task") or {})
    task_id = str(task.get("task_id") or "").strip()
    if not task_id:
        return False
    latest_event = public_pc_event_for_action(payload, action)
    operator_label = current_public_pc_user_label()
    site_login_accounts = public_pc_site_login_accounts(task)
    site_statuses = payload.get("site_statuses") or {}
    latest_status = str(latest_event.get("status") or payload.get("overall_status") or "")
    latest_detail = public_pc_event_display_detail(
        latest_status,
        str(latest_event.get("detail") or ""),
        site_statuses if isinstance(site_statuses, Mapping) else {},
        action=action,
    )
    body = {
        "event_id": str(event_id or "").strip() or str(uuid4()),
        "task_id": task_id,
        "task": task,
        "title": task_title(task),
        "operator": operator_label,
        "user": operator_label,
        "synced_account": operator_label,
        "site_login_accounts": site_login_accounts,
        "worker_id": os.getenv("WORKER_ID", socket.gethostname() or "public-duty-pc"),
        "package_version": package_version(),
        "action": public_pc_action_for_task(task, action),
        "status": latest_status,
        "detail": latest_detail,
        "time": str(latest_event.get("time") or datetime.now().isoformat(timespec="seconds")),
        **{field: str(latest_event.get(field) or "") for field in DIAGNOSTIC_FIELDS},
        "overall_status": str(payload.get("overall_status") or ""),
        "site_statuses": site_statuses,
        "completion": task_completion_snapshot(payload),
        "created_at": str(payload.get("created_at") or ""),
        "record_folders": confirmed_record_folders(payload),
    }
    failure_evidence = _collect_public_pc_failure_evidence(task_id, site_statuses)
    if failure_evidence:
        body["failure_evidence"] = failure_evidence
    server_url = public_pc_report_server_url()
    with _public_pc_pending_report_lock:
        try:
            spool_path = _persist_public_pc_report_spool(body)
        except PUBLIC_PC_LEGACY_RECONCILE_ERRORS as exc:
            print(
                f"[public_pc_report] spool unavailable task_id={task_id} action={action} "
                f"error={type(exc).__name__}",
                flush=True,
            )
            return False

        if not server_url:
            return True

        spool_paths = sorted(public_pc_pending_report_spool_dir().glob("*.json"))
        if spool_paths and spool_paths[0] != spool_path:
            flush_pending_public_pc_reports()
            return True

        try:
            pending = _load_pending_public_pc_reports()
            body_event_id = str(body["event_id"])
            if not any(str(entry.get("event_id") or "").strip() == body_event_id for entry in pending):
                pending.append(body)
            _write_pending_public_pc_reports(pending)
            try:
                spool_path.unlink()
            except FileNotFoundError:
                pass
        except PUBLIC_PC_LEGACY_RECONCILE_ERRORS as exc:
            print(
                f"[public_pc_report] outbox unavailable task_id={task_id} action={action} "
                f"error={type(exc).__name__}",
                flush=True,
            )
            return True

        try:
            pending = _load_pending_public_pc_reports()
            _deliver_pending_public_pc_reports(
                server_url,
                pending,
                task_id=task_id,
                action=action,
            )
        except PUBLIC_PC_LEGACY_RECONCILE_ERRORS as exc:
            # The complete queue was already persisted before delivery began.
            # Keep the UI responsive and let the background flusher retry it.
            print(
                f"[public_pc_report] delivery deferred task_id={task_id} action={action} "
                f"server={server_url} error={type(exc).__name__}",
                flush=True,
            )
    return True


def public_pc_reporting_enabled() -> bool:
    value = os.getenv("PUBLIC_PC_REPORT_ENABLED", "false").strip().lower()
    return value in {"1", "true", "yes", "on"}


def reconcile_legacy_public_pc_tasks() -> int:
    if not public_pc_reporting_enabled():
        return 0
    flush_pending_public_pc_reports()
    try:
        recent_tasks = store.list_recent(limit=PUBLIC_PC_LEGACY_RECONCILE_LIMIT)
    except PUBLIC_PC_LEGACY_RECONCILE_ERRORS as exc:
        print(
            f"[public_pc_reconcile] unable to list local tasks error={type(exc).__name__}",
            flush=True,
        )
        return 0

    changed_count = 0
    for candidate in recent_tasks:
        task = candidate.get("task") if isinstance(candidate, dict) else None
        task_id = str(task.get("task_id") or "").strip() if isinstance(task, dict) else ""
        if not task_id:
            print("[public_pc_reconcile] skipped local task without task_id", flush=True)
            continue
        try:
            payload, changed = store.reconcile_legacy_silent_save_results(task_id)
        except PUBLIC_PC_LEGACY_RECONCILE_ERRORS as exc:
            print(
                f"[public_pc_reconcile] skipped task_id={task_id} error={type(exc).__name__}",
                flush=True,
            )
            continue
        report_event_id = pending_legacy_silent_save_report_event_id(payload)
        if changed:
            changed_count += 1
        if not report_event_id:
            continue
        try:
            report_enqueued = report_public_pc_task_event(
                payload,
                "舊版無提示儲存狀態自動校正",
                event_id=report_event_id,
            )
            if report_enqueued:
                store.mark_legacy_silent_save_report_enqueued(task_id, report_event_id)
        except PUBLIC_PC_LEGACY_RECONCILE_ERRORS as exc:
            print(
                f"[public_pc_reconcile] report deferred task_id={task_id} error={type(exc).__name__}",
                flush=True,
            )
    if changed_count:
        print(f"[public_pc_reconcile] corrected_tasks={changed_count}", flush=True)
    return changed_count


def start_public_pc_legacy_reconciliation() -> threading.Thread | None:
    if not public_pc_reporting_enabled():
        return None
    thread = threading.Thread(
        target=reconcile_legacy_public_pc_tasks,
        name="public-pc-legacy-reconciliation",
        daemon=True,
    )
    thread.start()
    return thread


def retry_pending_public_pc_reports() -> int:
    return reconcile_legacy_public_pc_tasks()


def _run_public_pc_pending_report_flush_loop() -> None:
    while public_pc_reporting_enabled():
        try:
            retry_pending_public_pc_reports()
        except Exception as exc:
            print(
                f"[public_pc_report] background retry failed error={type(exc).__name__}",
                flush=True,
            )
        time.sleep(PUBLIC_PC_PENDING_REPORT_FLUSH_INTERVAL_SECONDS)


def start_public_pc_pending_report_flusher() -> threading.Thread | None:
    if not public_pc_reporting_enabled():
        return None
    thread = threading.Thread(
        target=_run_public_pc_pending_report_flush_loop,
        name="public-pc-pending-report-flusher",
        daemon=True,
    )
    thread.start()
    return thread


def public_pc_action_for_task(task: dict, action: str) -> str:
    site_count = task_site_count_label(task)
    text = str(action or "")
    for old_count in ("四站", "五站", "六站"):
        text = text.replace(f"{old_count}登打", f"{site_count}登打")
    return text


def public_pc_report_server_url() -> str:
    server_url = os.getenv("PUBLIC_PC_REPORT_SERVER_URL") or os.getenv("WORKER_SERVER_URL", "")
    server_url = server_url.strip().rstrip("/")
    if not server_url:
        return ""
    if server_url == local_web_base_url():
        return ""
    return server_url


def vehicle_settings_snapshot() -> dict[str, object]:
    return {
        "ems_vehicles": vehicle_admin_records(),
        "disaster_vehicles": load_disaster_vehicle_records(artifacts_dir),
        "disaster_action_packages": load_disaster_action_packages(artifacts_dir),
        "frequent_civilpower_member_ids": load_frequent_member_ids(artifacts_dir),
    }


def vehicle_settings_record_type(label: object, vehicle_type: object, *, disaster: bool) -> str:
    normalized_label = str(label or "").strip()
    built_in_labels = DEFAULT_DISASTER_VEHICLE_LABELS if disaster else BUILT_IN_VEHICLE_LABELS
    if normalized_label in built_in_labels:
        return VEHICLE_TYPE_BUILT_IN
    return normalize_vehicle_type(vehicle_type)


def vehicle_settings_revision(settings: Mapping[str, object]) -> str:
    payload = {
        "ems_vehicles": [
            {
                "label": str(record.get("label") or "").strip(),
                "ppe_name": str(record.get("ppe_name") or "").strip(),
                "vehicle_type": vehicle_settings_record_type(
                    record.get("label"), record.get("vehicle_type"), disaster=False
                ),
                "is_custom": vehicle_settings_record_type(
                    record.get("label"), record.get("vehicle_type"), disaster=False
                ) == VEHICLE_TYPE_CUSTOM,
            }
            for record in list(settings.get("ems_vehicles") or [])
            if isinstance(record, Mapping) and str(record.get("label") or "").strip()
        ],
        "disaster_vehicles": [
            {
                "label": str(record.get("label") or "").strip(),
                "ppe_name": str(record.get("ppe_name") or "").strip(),
                "recorder_code": str(record.get("recorder_code") or "").strip(),
                "vehicle_type": vehicle_settings_record_type(
                    record.get("label"), record.get("vehicle_type"), disaster=True
                ),
            }
            for record in list(settings.get("disaster_vehicles") or [])
            if isinstance(record, Mapping) and str(record.get("label") or "").strip()
        ],
        "disaster_action_packages": [
            str(value or "").strip()
            for value in list(settings.get("disaster_action_packages") or [])
            if str(value or "").strip()
        ],
        "frequent_civilpower_member_ids": sorted(
            normalize_frequent_member_ids(settings.get("frequent_civilpower_member_ids"))
        ),
    }
    serialized = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def normalize_manual_refresh_commands(value: object) -> list[dict[str, str]]:
    if isinstance(value, Mapping):
        raw_commands = value.get("commands")
    else:
        raw_commands = value
    if not isinstance(raw_commands, list):
        return []
    commands_by_key: dict[str, dict[str, str]] = {}
    for raw_command in raw_commands:
        command = normalize_manual_refresh_command(raw_command)
        if command is None:
            continue
        command_key = manual_refresh_command_key(command["kind"], command["vehicle_key"])
        if command_key:
            commands_by_key[command_key] = command
    return [commands_by_key[key] for key in sorted(commands_by_key)]


def vehicle_settings_api_payload(
    settings: Mapping[str, object] | None = None, *, personnel_target_date: str = "",
) -> dict[str, object]:
    snapshot = dict(settings or vehicle_settings_snapshot())
    personnel_snapshot = (
        normalize_personnel_title_snapshot(snapshot.get("disaster_personnel_titles"))
        if "disaster_personnel_titles" in snapshot
        else read_personnel_title_snapshot(artifacts_dir, target_date=personnel_target_date or sinposmart_fire_day_for())
    )
    daily_snapshot = daily_vehicle_mileage_snapshot_from_settings(snapshot)
    if daily_snapshot is None:
        daily_snapshot = read_daily_vehicle_mileage_snapshot()
    manual_refreshes = (
        normalize_manual_refresh_commands(snapshot.get("manual_refresh_commands"))
        if "manual_refresh_commands" in snapshot
        else read_manual_refresh_commands()
    )
    return {
        "ok": True,
        "ems_vehicles": list(snapshot.get("ems_vehicles") or []),
        "disaster_vehicles": list(snapshot.get("disaster_vehicles") or []),
        "disaster_action_packages": list(snapshot.get("disaster_action_packages") or []),
        "disaster_personnel_titles": personnel_snapshot,
        "frequent_civilpower_member_ids": normalize_frequent_member_ids(
            snapshot.get("frequent_civilpower_member_ids")
        ),
        "daily_vehicle_mileage_snapshot": daily_snapshot,
        "vehicle_mileage_history": (normalize_vehicle_mileage_hint_history(snapshot.get("vehicle_mileage_history"))
                                    if settings is not None else _stored_vehicle_mileage_hint_history()),
        "manual_refresh_commands": manual_refreshes,
        "revision": vehicle_settings_revision(snapshot),
    }


def normalize_remote_vehicle_settings(payload: object) -> dict[str, object] | None:
    if not isinstance(payload, Mapping):
        return None
    ems_vehicles = clean_remote_vehicle_records(payload.get("ems_vehicles"), disaster=False)
    disaster_vehicles = clean_remote_vehicle_records(payload.get("disaster_vehicles"), disaster=True)
    disaster_action_packages = clean_remote_disaster_action_packages(payload.get("disaster_action_packages"))
    if ems_vehicles is None or disaster_vehicles is None or disaster_action_packages is None:
        return None
    daily_snapshot = normalize_vehicle_mileage_snapshot(payload.get("daily_vehicle_mileage_snapshot"))
    settings = {
        "ems_vehicles": ems_vehicles,
        "disaster_vehicles": disaster_vehicles,
        "disaster_action_packages": disaster_action_packages,
        "disaster_personnel_titles": normalize_personnel_title_snapshot(payload.get("disaster_personnel_titles")),
        "frequent_civilpower_member_ids": normalize_frequent_member_ids(
            payload.get("frequent_civilpower_member_ids")
        ),
        "daily_vehicle_mileage_snapshot": daily_snapshot or unavailable_vehicle_mileage_snapshot(),
        "manual_refresh_commands": normalize_manual_refresh_commands(payload.get("manual_refresh_commands")),
    }
    if "vehicle_mileage_history" in payload:
        settings["vehicle_mileage_history"] = normalize_vehicle_mileage_hint_history(payload["vehicle_mileage_history"])
    revision = str(payload.get("revision") or "").strip() or vehicle_settings_revision(settings)
    return {**settings, "revision": revision}


def vehicle_settings_sync_cache_path() -> Path:
    return artifacts_dir / "settings" / "nas_vehicle_settings_cache.json"


def pending_vehicle_settings_commands_path() -> Path:
    return artifacts_dir / "settings" / "nas_vehicle_settings_pending.json"


def write_vehicle_settings_sync_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    try:
        temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(path)
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


def cached_nas_vehicle_settings() -> dict[str, object] | None:
    path = vehicle_settings_sync_cache_path()
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None
    return normalize_remote_vehicle_settings(payload)


def cache_nas_vehicle_settings(settings: Mapping[str, object]) -> None:
    payload = vehicle_settings_api_payload(settings)
    write_vehicle_settings_sync_json(vehicle_settings_sync_cache_path(), payload)


def normalize_vehicle_settings_command(payload: Mapping[str, object]) -> dict[str, object] | None:
    operation = str(payload.get("operation") or "").strip()
    label = str(payload.get("label") or "").strip()
    if operation == "save_ems_vehicle":
        return {
            "operation": operation,
            "label": label,
            "ppe_name": str(payload.get("ppe_name") or "").strip().upper(),
            "vehicle_type": normalize_vehicle_type(payload.get("vehicle_type")),
        }
    if operation == "delete_ems_vehicle":
        return {"operation": operation, "label": label}
    if operation == "save_disaster_vehicle":
        return {
            "operation": operation,
            "label": label,
            "ppe_name": str(payload.get("ppe_name") or "").strip().upper(),
            "recorder_code": str(payload.get("recorder_code") or "").strip(),
            "vehicle_type": normalize_vehicle_type(payload.get("vehicle_type")),
        }
    if operation == "delete_disaster_vehicle":
        return {"operation": operation, "label": label}
    if operation == "save_disaster_action_packages":
        values = payload.get("action_packages")
        if not isinstance(values, list):
            return None
        return {
            "operation": operation,
            "action_packages": [str(value or "").strip() for value in values],
        }
    if operation == "save_civilpower_frequent_members":
        values = payload.get("frequent_civilpower_member_ids")
        if not isinstance(values, list):
            return None
        return {
            "operation": operation,
            "frequent_civilpower_member_ids": normalize_frequent_member_ids(values),
        }
    return None


def save_civilpower_frequent_members(member_ids: object) -> list[str]:
    selected_ids = normalize_frequent_member_ids(member_ids)
    if not selected_ids:
        return save_frequent_member_ids(selected_ids, artifacts_dir)
    available_ids = {
        str(member.get("member_id") or "").strip()
        for member in read_civilpower_roster().get("members") or []
        if isinstance(member, Mapping)
    }
    unknown_ids = [member_id for member_id in selected_ids if member_id not in available_ids]
    if unknown_ids:
        raise ValueError("義消名冊已更新，請重新開啟設定頁後再儲存")
    return save_frequent_member_ids(selected_ids, artifacts_dir)


def apply_vehicle_settings_command(command: Mapping[str, object]) -> None:
    normalized = normalize_vehicle_settings_command(command)
    if normalized is None:
        raise ValueError("設定格式不正確")
    operation = str(normalized["operation"])
    label = str(normalized.get("label") or "").strip()
    if operation == "save_ems_vehicle":
        if not label:
            raise ValueError("請輸入救護車代號")
        save_vehicle_record(
            label,
            str(normalized.get("ppe_name") or ""),
            artifacts_dir,
            vehicle_type=str(normalized.get("vehicle_type") or ""),
        )
        return
    if operation == "delete_ems_vehicle":
        if not delete_vehicle_record(label, artifacts_dir):
            raise ValueError("內建救護車不能刪除")
        return
    if operation == "save_disaster_vehicle":
        save_disaster_vehicle_record(
            label,
            str(normalized.get("ppe_name") or ""),
            str(normalized.get("recorder_code") or ""),
            artifacts_dir,
            vehicle_type=str(normalized.get("vehicle_type") or ""),
        )
        return
    if operation == "delete_disaster_vehicle":
        if not delete_disaster_vehicle_record(label, artifacts_dir):
            raise ValueError("內建救災車不能刪除")
        return
    if operation == "save_disaster_action_packages":
        save_disaster_action_packages(list(normalized["action_packages"]), artifacts_dir)
        return
    if operation == "save_civilpower_frequent_members":
        save_civilpower_frequent_members(normalized["frequent_civilpower_member_ids"])
        return
    raise ValueError("不支援的設定操作")


def read_pending_vehicle_settings_commands() -> list[dict[str, object]]:
    path = pending_vehicle_settings_commands_path()
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return []
    if not isinstance(payload, list):
        return []
    commands: list[dict[str, object]] = []
    for item in payload:
        if not isinstance(item, Mapping):
            continue
        command = normalize_vehicle_settings_command(item)
        command_id = str(item.get("id") or "").strip()
        revision = str(item.get("revision") or "").strip()
        if command is None or not command_id or not revision:
            continue
        commands.append(
            {
                **command,
                "id": command_id,
                "revision": revision,
                "state": "conflict" if item.get("state") == "conflict" else "pending",
            }
        )
    return commands


def write_pending_vehicle_settings_commands(commands: list[Mapping[str, object]]) -> None:
    payload = [dict(command) for command in commands]
    write_vehicle_settings_sync_json(pending_vehicle_settings_commands_path(), payload)


def queue_pending_vehicle_settings_command(command: Mapping[str, object], revision: str) -> None:
    normalized = normalize_vehicle_settings_command(command)
    if normalized is None or not revision:
        raise ValueError("尚未取得 NAS 設定版本，無法安全暫存")
    commands = read_pending_vehicle_settings_commands()
    commands.append({**normalized, "id": uuid4().hex, "revision": revision, "state": "pending"})
    write_pending_vehicle_settings_commands(commands)


def discard_pending_vehicle_settings_command(command_id: str) -> bool:
    command_id = str(command_id or "").strip()
    if not command_id:
        return False
    commands = read_pending_vehicle_settings_commands()
    remaining = [command for command in commands if command["id"] != command_id]
    if len(remaining) == len(commands):
        return False
    write_pending_vehicle_settings_commands(remaining)
    return True


def vehicle_settings_command_label(command: Mapping[str, object]) -> str:
    operation = str(command.get("operation") or "")
    label = str(command.get("label") or "").strip()
    labels = {
        "save_ems_vehicle": f"新增或更新救護車：{label}",
        "delete_ems_vehicle": f"刪除救護車：{label}",
        "save_disaster_vehicle": f"新增或更新救災車：{label}",
        "delete_disaster_vehicle": f"刪除救災車：{label}",
        "save_disaster_action_packages": "更新處理情形套餐",
        "save_civilpower_frequent_members": "更新常出勤義消",
    }
    return labels.get(operation, "車輛設定異動")


def pending_vehicle_settings_command_views() -> list[dict[str, str]]:
    return [
        {
            "id": str(command["id"]),
            "description": vehicle_settings_command_label(command),
            "state_label": "版本衝突，尚未寫入 NAS" if command["state"] == "conflict" else "等待 NAS 同步",
        }
        for command in read_pending_vehicle_settings_commands()
    ]


def apply_pending_vehicle_settings_command(
    settings: Mapping[str, object],
    command: Mapping[str, object],
) -> dict[str, object]:
    current = normalize_remote_vehicle_settings(settings)
    if current is None:
        raise ValueError("設定快照不正確")
    result = {
        "ems_vehicles": [dict(record) for record in current["ems_vehicles"]],
        "disaster_vehicles": [dict(record) for record in current["disaster_vehicles"]],
        "disaster_action_packages": list(current["disaster_action_packages"]),
        "frequent_civilpower_member_ids": list(current["frequent_civilpower_member_ids"]),
    }
    normalized = normalize_vehicle_settings_command(command)
    if normalized is None:
        raise ValueError("設定操作不正確")
    operation = str(normalized["operation"])
    label = str(normalized.get("label") or "").strip()
    if operation == "save_ems_vehicle":
        if not label:
            raise ValueError("請輸入救護車代號")
        existing = next((record for record in result["ems_vehicles"] if record["label"] == label), {})
        result["ems_vehicles"] = [record for record in result["ems_vehicles"] if record["label"] != label]
        vehicle_type = vehicle_settings_record_type(
            label,
            existing.get("vehicle_type") if existing else normalized.get("vehicle_type"),
            disaster=False,
        )
        result["ems_vehicles"].append(
            {
                "label": label,
                "ppe_name": str(normalized.get("ppe_name") or ""),
                "vehicle_type": vehicle_type,
                "is_custom": vehicle_type == VEHICLE_TYPE_CUSTOM,
            }
        )
    elif operation == "delete_ems_vehicle":
        vehicle = next((record for record in result["ems_vehicles"] if record["label"] == label), None)
        if vehicle is None or normalize_vehicle_type(vehicle.get("vehicle_type")) != VEHICLE_TYPE_CUSTOM:
            raise ValueError("內建救護車不能刪除")
        result["ems_vehicles"] = [record for record in result["ems_vehicles"] if record["label"] != label]
    elif operation == "save_disaster_vehicle":
        if not label or not str(normalized.get("recorder_code") or "").strip():
            raise ValueError("請完整填寫救災車輛資料")
        existing = next((record for record in result["disaster_vehicles"] if record["label"] == label), {})
        result["disaster_vehicles"] = [record for record in result["disaster_vehicles"] if record["label"] != label]
        result["disaster_vehicles"].append(
            {
                "label": label,
                "ppe_name": str(normalized.get("ppe_name") or ""),
                "recorder_code": str(normalized.get("recorder_code") or ""),
                "vehicle_type": vehicle_settings_record_type(
                    label,
                    existing.get("vehicle_type") if existing else normalized.get("vehicle_type"),
                    disaster=True,
                ),
            }
        )
    elif operation == "delete_disaster_vehicle":
        vehicle = next((record for record in result["disaster_vehicles"] if record["label"] == label), None)
        if vehicle is None or normalize_vehicle_type(vehicle.get("vehicle_type")) != VEHICLE_TYPE_CUSTOM:
            raise ValueError("內建救災車不能刪除")
        result["disaster_vehicles"] = [record for record in result["disaster_vehicles"] if record["label"] != label]
    elif operation == "save_disaster_action_packages":
        packages = clean_remote_disaster_action_packages(normalized.get("action_packages"))
        result["disaster_action_packages"] = packages or list(DISASTER_ACTION_PACKAGES)
    elif operation == "save_civilpower_frequent_members":
        result["frequent_civilpower_member_ids"] = normalize_frequent_member_ids(
            normalized.get("frequent_civilpower_member_ids")
        )
    else:
        raise ValueError("不支援的設定操作")
    return {**result, "revision": vehicle_settings_revision(result)}


def request_nas_vehicle_settings(
    command: Mapping[str, object] | None = None, *, personnel_target_date: str = "",
) -> dict[str, object]:
    server_url = nas_vehicle_settings_server_url()
    if not server_url:
        return {"state": "unavailable", "detail": "尚未設定 NAS 連線位置"}
    headers = worker_headers()
    data = None
    method = "GET"
    if command is not None:
        data = json.dumps(dict(command), ensure_ascii=False).encode("utf-8")
        headers = {**headers, "Content-Type": "application/json"}
        method = "POST"
    settings_url = f"{server_url}/worker/vehicle-settings"
    if command is None and personnel_target_date:
        settings_url += "?" + urllib.parse.urlencode({"personnel_target_date": personnel_target_date})
    req = urllib.request.Request(
        settings_url,
        data=data,
        headers=headers,
        method=method,
    )
    try:
        with _NAS_API_OPENER.open(req, timeout=2) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            payload = json.loads(exc.read().decode("utf-8"))
        except (UnicodeError, ValueError):
            payload = {}
        settings = normalize_remote_vehicle_settings(payload)
        if exc.code == 409 and settings is not None:
            cache_nas_vehicle_settings(settings)
            return {"state": "conflict", "settings": settings}
        if exc.code in {401, 403}:
            return {"state": "failed", "detail": "NAS 拒絕設定同步，請確認公務電腦授權"}
        return {"state": "failed", "detail": "NAS 尚未提供雙向設定同步"}
    except (OSError, UnicodeError, ValueError, urllib.error.URLError):
        return {"state": "unavailable", "detail": "目前無法連線 NAS"}
    if not isinstance(payload, Mapping) or payload.get("ok") is not True:
        return {"state": "failed", "detail": "NAS 回覆的設定資料不正確"}
    settings = normalize_remote_vehicle_settings(payload)
    if settings is None:
        return {"state": "failed", "detail": "NAS 回覆的設定資料不完整"}
    cache_nas_vehicle_settings(settings)
    return {"state": "ok", "settings": settings}


def request_nas_manual_refresh_command(kind: object, *, vehicle_key: object = "") -> dict[str, object]:
    server_url = nas_vehicle_settings_server_url()
    if not server_url:
        return {"state": "unavailable", "detail": "尚未設定 NAS 連線位置"}
    payload = {
        "kind": str(kind or "").strip(),
        "vehicle_key": vehicle_mileage_key(vehicle_key),
    }
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        f"{server_url}/worker/manual-refreshes",
        data=body,
        headers={**worker_headers(), "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with _NAS_API_OPENER.open(req, timeout=2) as response:
            response_payload = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            response_payload = json.loads(exc.read().decode("utf-8"))
        except (UnicodeError, ValueError):
            response_payload = {}
        if exc.code in {401, 403}:
            return {"state": "failed", "detail": "NAS 拒絕手動查詢，請確認公務電腦授權"}
        detail = (
            response_payload.get("detail")
            if isinstance(response_payload, Mapping)
            else ""
        )
        return {
            "state": "failed",
            "detail": str(detail or "NAS 無法接受手動查詢"),
        }
    except (OSError, UnicodeError, ValueError, urllib.error.URLError):
        return {"state": "unavailable", "detail": "目前無法連線 NAS"}
    command = normalize_manual_refresh_command(
        response_payload.get("command") if isinstance(response_payload, Mapping) else None
    )
    if not isinstance(response_payload, Mapping) or response_payload.get("ok") is not True or command is None:
        return {"state": "failed", "detail": "NAS 回覆的手動查詢資料不正確"}
    return {"state": "ok", "command": command}


def flush_pending_nas_vehicle_settings(settings: Mapping[str, object]) -> tuple[dict[str, object], str, list[str]]:
    current = normalize_remote_vehicle_settings(settings)
    if current is None:
        return dict(settings), "", []
    commands = read_pending_vehicle_settings_commands()
    if not commands:
        return current, "", []
    remaining: list[dict[str, object]] = []
    synced_count = 0
    errors: list[str] = []
    for index, command in enumerate(commands):
        if command["state"] == "conflict":
            remaining.extend(commands[index:])
            break
        result = request_nas_vehicle_settings(
            {key: value for key, value in command.items() if key not in {"id", "state"}}
        )
        if result["state"] == "ok":
            current = dict(result["settings"])
            synced_count += 1
            continue
        if result["state"] == "conflict":
            current = dict(result["settings"])
            remaining.append({**command, "state": "conflict"})
            errors.append(f"{vehicle_settings_command_label(command)} 與 NAS 最新設定衝突，尚未覆寫")
        else:
            remaining.append(command)
        remaining.extend(commands[index + 1 :])
        break
    write_pending_vehicle_settings_commands(remaining)
    message = f"已同步 {synced_count} 筆公務電腦暫存設定到 NAS" if synced_count else ""
    return current, message, errors


def local_vehicle_settings_view() -> dict[str, object]:
    remote = request_nas_vehicle_settings()
    if remote["state"] == "ok":
        settings, message, errors = flush_pending_nas_vehicle_settings(remote["settings"])
        return {
            "settings": settings,
            "source": "NAS 即時設定",
            "message": message,
            "errors": errors,
        }
    cached = cached_nas_vehicle_settings()
    if cached is not None:
        settings = dict(cached)
        for command in read_pending_vehicle_settings_commands():
            if command["state"] != "pending":
                continue
            try:
                settings = apply_pending_vehicle_settings_command(settings, command)
            except ValueError:
                continue
        return {
            "settings": settings,
            "source": "本機暫存設定（NAS 目前無法連線）",
            "message": "",
            "errors": [],
        }
    return {
        "settings": {**vehicle_settings_snapshot(), "revision": ""},
        "source": "尚未取得 NAS 設定，暫時顯示本機舊設定",
        "message": "",
        "errors": ["第一次同步 NAS 設定前，無法安全修改車輛設定"],
    }


def submit_local_vehicle_settings_command(command: Mapping[str, object], revision: str) -> dict[str, object]:
    normalized = normalize_vehicle_settings_command(command)
    revision = str(revision or "").strip()
    if normalized is None:
        return {"state": "invalid", "detail": "設定格式不正確"}
    if not revision:
        return {"state": "invalid", "detail": "尚未取得 NAS 設定版本，請恢復連線後再修改"}
    result = request_nas_vehicle_settings({**normalized, "revision": revision})
    if result["state"] == "unavailable":
        queue_pending_vehicle_settings_command(normalized, revision)
        return {"state": "queued", "detail": "NAS 目前無法連線，設定已暫存並會在下次開啟設定頁時同步"}
    return result


def render_local_vehicle_settings(
    *,
    errors: list[str] | None = None,
    message: str = "",
    form_values: Mapping[str, object] | None = None,
    manual_refresh_errors: Mapping[str, object] | None = None,
):
    view = local_vehicle_settings_view()
    settings = dict(view["settings"])
    combined_errors = list(view["errors"]) + list(errors or [])
    return render_vehicle_settings(
        vehicles=[dict(record) for record in settings["ems_vehicles"]],
        errors=combined_errors,
        message=message or str(view["message"]),
        settings_revision=str(settings.get("revision") or ""),
        sync_source=str(view["source"]),
        pending_sync_commands=pending_vehicle_settings_command_views(),
        form_values=form_values,
        civilpower_roster=effective_civilpower_roster(),
        daily_vehicle_mileage_snapshot=daily_vehicle_mileage_snapshot_from_settings(settings),
        manual_refresh_commands=settings.get("manual_refresh_commands"),
        manual_refresh_errors=manual_refresh_errors,
        frequent_civilpower_member_ids=normalize_frequent_member_ids(
            settings.get("frequent_civilpower_member_ids")
        ),
    )


def render_local_disaster_vehicle_settings(
    *,
    errors: list[str] | None = None,
    message: str = "",
    form_values: Mapping[str, object] | None = None,
    manual_refresh_errors: Mapping[str, object] | None = None,
):
    view = local_vehicle_settings_view()
    settings = dict(view["settings"])
    combined_errors = list(view["errors"]) + list(errors or [])
    return render_disaster_vehicle_settings(
        vehicles=[dict(record) for record in settings["disaster_vehicles"]],
        action_packages=list(settings["disaster_action_packages"]),
        errors=combined_errors,
        message=message or str(view["message"]),
        settings_revision=str(settings.get("revision") or ""),
        sync_source=str(view["source"]),
        pending_sync_commands=pending_vehicle_settings_command_views(),
        form_values=form_values,
        daily_vehicle_mileage_snapshot=daily_vehicle_mileage_snapshot_from_settings(settings),
        manual_refresh_commands=settings.get("manual_refresh_commands"),
        manual_refresh_errors=manual_refresh_errors,
    )


def render_local_vehicle_command_result(
    command: Mapping[str, object],
    *,
    form_values: Mapping[str, object] | None = None,
    success_message: str,
):
    result = submit_local_vehicle_settings_command(command, str(request.form.get("settings_revision") or ""))
    if result["state"] == "ok":
        return render_local_vehicle_settings(message=success_message)
    if result["state"] == "queued":
        return render_local_vehicle_settings(message=str(result["detail"]))
    if result["state"] == "conflict":
        return render_local_vehicle_settings(
            errors=["NAS 設定已在另一端更新，請確認最新清單後重新送出"],
            form_values=form_values,
        ), 409
    return render_local_vehicle_settings(errors=[str(result.get("detail") or "設定同步失敗")], form_values=form_values), 400


def render_local_disaster_vehicle_command_result(
    command: Mapping[str, object],
    *,
    form_values: Mapping[str, object] | None = None,
    success_message: str,
):
    result = submit_local_vehicle_settings_command(command, str(request.form.get("settings_revision") or ""))
    if result["state"] == "ok":
        return render_local_disaster_vehicle_settings(message=success_message)
    if result["state"] == "queued":
        return render_local_disaster_vehicle_settings(message=str(result["detail"]))
    if result["state"] == "conflict":
        return render_local_disaster_vehicle_settings(
            errors=["NAS 設定已在另一端更新，請確認最新清單後重新送出"],
            form_values=form_values,
        ), 409
    return render_local_disaster_vehicle_settings(
        errors=[str(result.get("detail") or "設定同步失敗")],
        form_values=form_values,
    ), 400


def submit_manual_vehicle_mileage_query(service_type: str, ppe_name: object):
    vehicle_key = vehicle_mileage_key(ppe_name)
    if not vehicle_key:
        if service_type == "disaster":
            return render_disaster_vehicle_settings(errors=["找不到可查詢的車輛里程系統名稱"]), 400
        return render_vehicle_settings(errors=["找不到可查詢的車輛里程系統名稱"]), 400
    if request_is_local_host():
        result = request_nas_manual_refresh_command(
            MANUAL_REFRESH_KIND_VEHICLE_MILEAGE,
            vehicle_key=vehicle_key,
        )
    else:
        try:
            command = queue_manual_refresh_command(
                MANUAL_REFRESH_KIND_VEHICLE_MILEAGE,
                vehicle_key=vehicle_key,
            )
        except ValueError as exc:
            result = {"state": "failed", "detail": str(exc)}
        else:
            result = {"state": "ok", "command": command}
    if result["state"] == "ok":
        endpoint = "admin_disaster_vehicles" if service_type == "disaster" else "admin_vehicles"
        return redirect(url_for(endpoint), code=303)
    errors = (
        {}
        if result["state"] == "ok"
        else {
            manual_refresh_command_key(MANUAL_REFRESH_KIND_VEHICLE_MILEAGE, vehicle_key): str(
                result.get("detail") or "手動查詢送出失敗"
            )
        }
    )
    if service_type == "disaster":
        if request_is_local_host():
            return render_local_disaster_vehicle_settings(manual_refresh_errors=errors)
        return render_disaster_vehicle_settings(manual_refresh_errors=errors)
    if request_is_local_host():
        return render_local_vehicle_settings(manual_refresh_errors=errors)
    return render_vehicle_settings(manual_refresh_errors=errors)


def submit_manual_civilpower_roster_query():
    if request_is_local_host():
        result = request_nas_manual_refresh_command(MANUAL_REFRESH_KIND_CIVILPOWER_ROSTER)
    else:
        try:
            command = queue_manual_refresh_command(MANUAL_REFRESH_KIND_CIVILPOWER_ROSTER)
        except ValueError as exc:
            result = {"state": "failed", "detail": str(exc)}
        else:
            result = {"state": "ok", "command": command}
    if result["state"] == "ok":
        return redirect(url_for("admin_vehicles"), code=303)
    errors = (
        {}
        if result["state"] == "ok"
        else {
            manual_refresh_command_key(MANUAL_REFRESH_KIND_CIVILPOWER_ROSTER): str(
                result.get("detail") or "義消名冊查詢送出失敗"
            )
        }
    )
    if request_is_local_host():
        return render_local_vehicle_settings(manual_refresh_errors=errors)
    return render_vehicle_settings(manual_refresh_errors=errors)


def render_vehicle_settings(
    *,
    vehicles: list[dict[str, object]] | None = None,
    errors: list[str] | None = None,
    message: str = "",
    settings_revision: str = "",
    sync_source: str = "",
    pending_sync_commands: list[dict[str, str]] | None = None,
    form_values: Mapping[str, object] | None = None,
    civilpower_roster: Mapping[str, object] | None = None,
    frequent_civilpower_member_ids: list[str] | None = None,
    daily_vehicle_mileage_snapshot: Mapping[str, object] | None = None,
    manual_refresh_commands: list[Mapping[str, object]] | None = None,
    manual_refresh_errors: Mapping[str, object] | None = None,
):
    records = vehicles if vehicles is not None else vehicle_admin_records()
    commands = (
        normalize_manual_refresh_commands(manual_refresh_commands)
        if manual_refresh_commands is not None
        else read_manual_refresh_commands()
    )
    roster = dict(civilpower_roster or effective_civilpower_roster())
    roster_command = manual_refresh_command_for(
        MANUAL_REFRESH_KIND_CIVILPOWER_ROSTER,
        commands=commands,
    )
    roster_error_key = manual_refresh_command_key(MANUAL_REFRESH_KIND_CIVILPOWER_ROSTER)
    roster["manual_query_active"] = manual_refresh_command_is_active(roster_command)
    roster["manual_query_message"] = manual_refresh_error_message(roster_command) or str(
        dict(manual_refresh_errors or {}).get(roster_error_key) or ""
    )
    return render_template(
        "admin_vehicles.html",
        vehicles=vehicle_records_with_daily_mileage(
            records,
            daily_vehicle_mileage_snapshot,
            commands,
            manual_refresh_errors,
        ),
        errors=errors or [],
        message=message,
        settings_revision=settings_revision,
        sync_source=sync_source,
        pending_sync_commands=pending_sync_commands or [],
        form_values=dict(form_values or {}),
        civilpower_roster=roster,
        frequent_civilpower_member_ids=(
            normalize_frequent_member_ids(frequent_civilpower_member_ids)
            if frequent_civilpower_member_ids is not None
            else effective_civilpower_frequent_member_ids()
        ),
        refresh_manual_queries=any(manual_refresh_command_is_active(command) for command in commands),
    )


def fetch_nas_vehicle_settings(*, personnel_target_date: str = "") -> dict[str, object] | None:
    result = (request_nas_vehicle_settings(personnel_target_date=personnel_target_date)
              if personnel_target_date else request_nas_vehicle_settings())
    if result["state"] != "ok":
        return None
    return dict(result["settings"])


def effective_civilpower_frequent_member_ids(
    settings: Mapping[str, object] | None = None,
    *,
    settings_loaded: bool = False,
) -> list[str]:
    if settings is None and request_is_local_host() and not settings_loaded:
        settings = fetch_nas_vehicle_settings() or cached_nas_vehicle_settings()
    if settings is not None:
        return normalize_frequent_member_ids(settings.get("frequent_civilpower_member_ids"))
    return load_frequent_member_ids(artifacts_dir)


def nas_vehicle_settings_server_url() -> str:
    server_url = os.getenv("WORKER_SERVER_URL", "").strip().rstrip("/")
    if not server_url or server_url == local_web_base_url():
        return ""
    return server_url


def clean_remote_vehicle_records(value: object, *, disaster: bool) -> list[dict[str, str]] | None:
    if not isinstance(value, list):
        return None
    records: list[dict[str, str]] = []
    for item in value:
        if not isinstance(item, dict):
            continue
        label = str(item.get("label") or "").strip()
        if not label:
            continue
        vehicle_type = vehicle_settings_record_type(label, item.get("vehicle_type"), disaster=disaster)
        record = {
            "label": label,
            "ppe_name": str(item.get("ppe_name") or "").strip(),
            "vehicle_type": vehicle_type,
        }
        if disaster:
            record["recorder_code"] = str(item.get("recorder_code") or "").strip()
        else:
            record["is_custom"] = record["vehicle_type"] == VEHICLE_TYPE_CUSTOM
        records.append(record)
    return records


def clean_remote_disaster_action_packages(value: object) -> list[str] | None:
    if not isinstance(value, list):
        return None
    packages: list[str] = []
    for item in value:
        text = str(item or "").strip()
        if text and text not in packages:
            packages.append(text)
    return packages


def effective_ems_vehicle_records(
    nas_settings: Mapping[str, object] | None = None,
    *,
    settings_loaded: bool = False,
) -> list[dict[str, str]]:
    if nas_settings is None and request_is_local_host() and not settings_loaded:
        nas_settings = fetch_nas_vehicle_settings()
    if nas_settings is not None:
        records = nas_settings.get("ems_vehicles")
        if isinstance(records, list):
            return [dict(record) for record in records if isinstance(record, Mapping)]
    return vehicle_admin_records()


def effective_ems_vehicle_options() -> list[str]:
    return [record["label"] for record in effective_ems_vehicle_records()]


def vehicle_option_plate_names(records: list[dict[str, str]]) -> dict[str, str]:
    return {
        record["label"]: record["ppe_name"]
        for record in records
        if record.get("label") and record.get("ppe_name")
    }


def effective_disaster_vehicle_records(settings: dict[str, object] | None = None) -> list[dict[str, str]]:
    if settings is None and request_is_local_host():
        settings = fetch_nas_vehicle_settings()
    if settings is not None:
        return list(settings["disaster_vehicles"])
    return load_disaster_vehicle_records(artifacts_dir)


def effective_disaster_vehicle_options(settings: dict[str, object] | None = None) -> list[str]:
    return [record["label"] for record in effective_disaster_vehicle_records(settings)]


def effective_disaster_action_packages(settings: dict[str, object] | None = None) -> list[str]:
    if settings is None and request_is_local_host():
        settings = fetch_nas_vehicle_settings()
    if settings is not None:
        return list(settings["disaster_action_packages"])
    return load_disaster_action_packages(artifacts_dir)


def _disaster_personnel_target_date(case: Mapping[str, object]) -> str:
    day = parse_case_date(selected_case_date_input(dict(case)))
    if day is None:
        return ""
    time_text = normalize_hhmm(str(case.get("case_time_hhmm") or case.get("case_time") or ""))
    if re.fullmatch(r"(?:[01]\d|2[0-3])[0-5]\d", time_text):
        return sinposmart_fire_day_for(day.replace(hour=int(time_text[:2]), minute=int(time_text[2:])))
    return day.date().isoformat()


def _disaster_personnel_snapshot(
    settings: Mapping[str, object] | None = None, *, case: Mapping[str, object],
) -> dict:
    if not has_request_context():
        return (settings or {}).get("disaster_personnel_titles") or {}
    target_date = _disaster_personnel_target_date(case)
    local = request_is_local_host()
    if local:
        supplied = (settings or {}).get("disaster_personnel_titles") or {}
        if (settings is None or not target_date or supplied.get("target_date") == target_date
                or target_date == sinposmart_fire_day_for()):
            return supplied
    if not hasattr(g, "disaster_personnel_snapshot"):
        g.disaster_personnel_snapshot = {}
    if target_date not in g.disaster_personnel_snapshot:
        if local:
            remote = fetch_nas_vehicle_settings(personnel_target_date=target_date)
            g.disaster_personnel_snapshot[target_date] = (remote or {}).get("disaster_personnel_titles") or {}
        else:
            g.disaster_personnel_snapshot[target_date] = read_personnel_title_snapshot(
                artifacts_dir, target_date=target_date,
            )
    return g.disaster_personnel_snapshot[target_date]


def effective_disaster_personnel_titles(
    case: Mapping[str, object],
    settings: Mapping[str, object] | None = None,
) -> dict[str, str]:
    snapshot = _disaster_personnel_snapshot(settings, case=case)
    personnel = [name for name, _ in person_options_from_personnel(case.get("personnel"))]
    return personnel_titles_for_case(snapshot, _disaster_personnel_target_date(case), personnel)


def disaster_personnel_display_options(
    case: Mapping[str, object],
    settings: Mapping[str, object] | None = None,
) -> dict[str, object]:
    titles = effective_disaster_personnel_titles(case, settings)
    people = person_options_from_personnel(case.get("personnel"))
    snapshot = _disaster_personnel_snapshot(settings, case=case)
    actor_numbers = personnel_actor_numbers_for_case(
        snapshot, _disaster_personnel_target_date(case), [name for name, _ in people],
    )
    options = case.get("person_options") or people
    leader_order = {"分隊長": 0, "小隊長": 1, "隊員": 2}
    driver_order = {"隊員": 0, "小隊長": 1, "分隊長": 2}
    return {
        "personnel_titles": titles,
        "personnel_actor_numbers": actor_numbers,
        "current_personnel_options": sorted(people, key=lambda person: (
            leader_order.get(titles.get(person[0]), 3), actor_numbers.get(person[0], float("inf")))),
        "driver_person_options": sorted(options, key=lambda person: (
            driver_order.get(titles.get(person[0]), 3), actor_numbers.get(person[0], float("inf")))),
        "firecam_person_options": sorted(options, key=lambda person: (
            leader_order.get(titles.get(person[0]), 3), actor_numbers.get(person[0], float("inf")))),
    }


def effective_disaster_vehicle_recorder_codes(*, on_nas: bool = False) -> dict[str, str]:
    records = load_disaster_vehicle_records(artifacts_dir) if on_nas else effective_disaster_vehicle_records()
    return {record["label"]: record["recorder_code"] for record in records if record.get("recorder_code")}


def hydrate_task_mileage_system_names(task_id: str, payload: dict) -> dict:
    expected_payload = deepcopy(payload)
    task_request = AmbulanceReturnRequest.from_dict(dict(payload.get("task") or {}))
    if task_request.service_type == "disaster":
        changed = apply_disaster_vehicle_mileage_system_names(task_request, effective_disaster_vehicle_records())
    else:
        changed = apply_vehicle_mileage_system_names(task_request, effective_ems_vehicle_records())
    if not changed:
        return payload
    payload["task"] = task_request.to_dict()
    if not store.save_payload_if_unchanged(task_id, expected_payload, payload):
        return store.get(task_id)
    return payload


def current_public_pc_user_label() -> str:
    credential = load_synced_worker_credential()
    if credential is None:
        account = os.getenv("DUTY_ACCOUNT", "").strip()
        return account or "未知使用者"
    actor = f"{credential.actor_no}番" if credential.actor_no else "未填番號"
    account = credential.user_id or "未填帳號"
    name = credential.name or _name_from_display_name(credential.display_name, account=credential.user_id, actor_no=credential.actor_no) or "未填姓名"
    return f"{actor} {name} - {account}"


def public_pc_site_login_accounts(task: dict) -> dict[str, str]:
    try:
        request_model = AmbulanceReturnRequest.from_dict(task)
    except Exception:
        return {}
    try:
        return site_login_account_summaries(request_model)
    except Exception:
        return {}


def _name_from_display_name(display_name: str, account: str = "", actor_no: str = "") -> str:
    text = str(display_name or "").strip()
    if not text:
        return ""
    text = re.sub(r"^\s*\d+\s*番\s*", "", text).strip()
    account_text = str(account or "").strip()
    actor_text = str(actor_no or "").strip()
    if account_text and text.lower() == account_text.lower():
        return ""
    if actor_text and text == actor_text:
        return ""
    return text


def site_display_name(site_key: str) -> str:
    for site in SITE_DEFINITIONS:
        if site.key == site_key:
            return site.name
    return site_key


def effective_task_execution_mode() -> str:
    if task_entry_console_request():
        return "worker_queue"
    desktop_fast_mode = os.getenv("DESKTOP_FAST_MODE", "auto").strip().lower()
    if desktop_fast_mode in {"1", "true", "yes", "on"}:
        return "desktop_fast"
    if desktop_fast_mode in {"0", "false", "no", "off"}:
        return "worker_queue"
    if desktop_fast_mode in {"", "auto"} and request_is_local_host():
        return "desktop_fast"
    return task_execution_mode()


def request_is_local_host() -> bool:
    if task_entry_console_request():
        return False
    host = _host_without_port(request.host)
    return host.lower() in local_host_candidates()


def local_host_candidates() -> set[str]:
    local_hosts = {"localhost", "127.0.0.1", "::1"}
    try:
        names = {socket.gethostname(), socket.getfqdn()}
        for name in list(names):
            if not name:
                continue
            local_hosts.add(name)
            try:
                hostname, aliases, addresses = socket.gethostbyname_ex(name)
                local_hosts.add(hostname)
                local_hosts.update(aliases)
                local_hosts.update(addresses)
            except OSError:
                pass
            try:
                for item in socket.getaddrinfo(name, None):
                    sockaddr = item[4]
                    if sockaddr:
                        local_hosts.add(str(sockaddr[0]))
            except OSError:
                pass
    except OSError:
        pass
    return {item.lower() for item in local_hosts if item}


def _host_without_port(value: str) -> str:
    host = str(value or "").strip()
    if host.startswith("[") and "]" in host:
        return host[1 : host.index("]")]
    if host.count(":") == 1:
        return host.rsplit(":", 1)[0]
    return host


def worker_authorized() -> bool:
    expected = os.getenv("WORKER_TOKEN", "").strip()
    if not expected:
        return False
    supplied = request.headers.get("X-Worker-Token", "").strip()
    return supplied == expected


def worker_headers() -> dict[str, str]:
    token = os.getenv("WORKER_TOKEN", "").strip()
    return {"X-Worker-Token": token} if token else {}


@app.post("/line/webhook")
def line_webhook():
    body = request.get_data()
    signature = request.headers.get("X-Line-Signature", "")
    if not verify_signature(os.getenv("LINE_CHANNEL_SECRET", "").strip(), body, signature):
        abort(403)

    payload = json.loads(body.decode("utf-8"))
    for event in payload.get("events", []):
        if event.get("type") != "message":
            continue
        message = event.get("message", {})
        if message.get("type") != "text":
            continue
        text = message.get("text", "").strip()
        reply_token = event.get("replyToken", "")
        source = event.get("source", {})
        reply_to = source.get("groupId") or source.get("roomId") or source.get("userId") or ""
        handle_text_message(text, reply_token, reply_to)
    return jsonify({"ok": True})


def handle_text_message(text: str, reply_token: str = "", reply_to: str = "") -> str:
    if text in {"\u7bc4\u4f8b", "\u6551\u8b77\u7bc4\u4f8b"}:
        response = "\u8acb\u7528\u9019\u500b\u683c\u5f0f\u547c\u53eb\uff1a\n\n" + example_command()
        reply_text(reply_token, response)
        return response
    if text in {"\u72c0\u614b", "\u6551\u8b77\u72c0\u614b"}:
        response = runner.latest_status_text()
        reply_text(reply_token, response)
        return response
    if text.startswith(COMMAND_PREFIX):
        task_request = parse_request(text)
        store.create(task_request)
        runner.start_existing(task_request.task_id, reply_to=reply_to)
        response = (
            f"\u5df2\u6536\u5230\u6551\u8b77\u56de\u7a0b\u4efb\u52d9\uff1a{task_request.task_id}\n"
            "\u4efb\u52d9\u6703\u9001\u5230\u57f7\u884c Flask \u7684\u9019\u53f0\u96fb\u8166\u4e0a\u958b\u555f\u700f\u89bd\u5668\u3002\n\n"
            f"{task_request.summary}"
        )
        reply_text(reply_token, response)
        return response
    response = "\u76ee\u524d\u652f\u63f4\uff1a\u7bc4\u4f8b\u3001\u72c0\u614b\u3001\u6551\u8b77\u56de\u7a0b\u3002\u50b3\u300c\u7bc4\u4f8b\u300d\u770b\u683c\u5f0f\u3002"
    reply_text(reply_token, response)
    return response


def read_case_lookup() -> dict:
    path = artifacts_dir / "cases" / "latest.json"
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {
            "status": "case_lookup_unreadable",
            "detail": "\u6848\u4ef6\u67e5\u8a62\u7d50\u679c\u8b80\u53d6\u5931\u6557\u3002",
            "cases": [],
        }


def civilpower_roster_path() -> Path:
    return artifacts_dir / "civilpower" / "volunteer_roster.json"


def unavailable_civilpower_roster() -> dict[str, object]:
    return {
        "status": "civilpower_roster_unavailable",
        "detail": "尚未收到公務電腦 Worker 的義消名冊。",
        "source": "public_duty_pc_worker",
        "last_attempted_at": "",
        "last_success_at": "",
        "member_count": 0,
        "members": [],
    }


def normalize_civilpower_roster_snapshot(payload: object) -> dict[str, object] | None:
    if not isinstance(payload, Mapping):
        return None
    members = normalize_roster_members(payload.get("members"))
    return {
        "status": str(payload.get("status") or "civilpower_roster_failed").strip(),
        "detail": str(payload.get("detail") or "義消名冊更新失敗，保留上次成功名冊。").strip(),
        "source": str(payload.get("source") or "public_duty_pc_worker").strip(),
        "last_attempted_at": str(
            payload.get("last_attempted_at") or payload.get("attempted_at") or ""
        ).strip(),
        "last_success_at": str(payload.get("last_success_at") or "").strip(),
        "member_count": len(members),
        "members": members,
    }


def read_civilpower_roster() -> dict:
    unavailable = unavailable_civilpower_roster()
    path = civilpower_roster_path()
    if not path.exists():
        return unavailable
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return {
            **unavailable,
            "status": "civilpower_roster_unreadable",
            "detail": "義消名冊快取讀取失敗。",
        }
    return normalize_civilpower_roster_snapshot(payload) or unavailable


def cache_civilpower_roster(roster: Mapping[str, object]) -> None:
    snapshot = normalize_civilpower_roster_snapshot(roster)
    if snapshot is None or not snapshot["members"]:
        return
    with _civilpower_roster_lock:
        write_json_atomic(civilpower_roster_path(), snapshot)


def daily_vehicle_mileage_snapshot_path() -> Path:
    return artifacts_dir / "vehicle_mileage" / "daily_snapshot.json"


def read_daily_vehicle_mileage_snapshot() -> dict[str, object]:
    path = daily_vehicle_mileage_snapshot_path()
    if not path.exists():
        return unavailable_vehicle_mileage_snapshot()
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return unavailable_vehicle_mileage_snapshot()
    return normalize_vehicle_mileage_snapshot(payload) or unavailable_vehicle_mileage_snapshot()


def manual_refresh_commands_path() -> Path:
    return artifacts_dir / "manual_refresh" / "commands.json"


def _read_manual_refresh_commands_unlocked() -> list[dict[str, str]]:
    path = manual_refresh_commands_path()
    if not path.exists():
        return []
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return []
    return normalize_manual_refresh_commands(payload)


def read_manual_refresh_commands() -> list[dict[str, str]]:
    with _manual_refresh_lock:
        return _read_manual_refresh_commands_unlocked()


def _write_manual_refresh_commands_unlocked(commands: list[Mapping[str, object]]) -> None:
    write_json_atomic(manual_refresh_commands_path(), {"commands": list(commands)})


def manual_refresh_command_for(
    kind: object,
    vehicle_key: object = "",
    *,
    commands: list[Mapping[str, object]] | None = None,
) -> dict[str, str] | None:
    command_key = manual_refresh_command_key(kind, vehicle_key)
    if not command_key:
        return None
    source = commands if commands is not None else read_manual_refresh_commands()
    for raw_command in source:
        command = normalize_manual_refresh_command(raw_command)
        if command is None:
            continue
        if manual_refresh_command_key(command["kind"], command["vehicle_key"]) == command_key:
            return command
    return None


def manual_refresh_error_message(command: Mapping[str, object] | None) -> str:
    if not isinstance(command, Mapping) or str(command.get("status") or "") != MANUAL_REFRESH_STATUS_FAILED:
        return ""
    return str(command.get("detail") or "查詢失敗，請稍後再試。")


def _manual_vehicle_mileage_target(vehicle_key: object) -> dict[str, object]:
    key = vehicle_mileage_key(vehicle_key)
    target = next(
        (
            item
            for item in daily_vehicle_targets(vehicle_settings_snapshot())
            if str(item.get("vehicle_key") or "") == key
        ),
        None,
    )
    if target is None:
        raise ValueError("找不到可查詢的車輛里程系統名稱")
    return dict(target)


def queue_manual_refresh_command(kind: object, *, vehicle_key: object = "") -> dict[str, str]:
    normalized_kind = str(kind or "").strip()
    normalized_vehicle_key = ""
    if normalized_kind == MANUAL_REFRESH_KIND_VEHICLE_MILEAGE:
        normalized_vehicle_key = str(_manual_vehicle_mileage_target(vehicle_key)["vehicle_key"])
    elif normalized_kind != MANUAL_REFRESH_KIND_CIVILPOWER_ROSTER:
        raise ValueError("不支援的手動查詢")
    command_key = manual_refresh_command_key(normalized_kind, normalized_vehicle_key)
    if not command_key:
        raise ValueError("手動查詢資料不完整")
    with _manual_refresh_lock:
        commands = _read_manual_refresh_commands_unlocked()
        existing = manual_refresh_command_for(
            normalized_kind,
            normalized_vehicle_key,
            commands=commands,
        )
        if manual_refresh_command_is_active(existing):
            return existing
        requested_at = datetime.now().isoformat(timespec="seconds")
        command = {
            "request_id": uuid4().hex,
            "kind": normalized_kind,
            "vehicle_key": normalized_vehicle_key,
            "status": MANUAL_REFRESH_STATUS_PENDING,
            "requested_at": requested_at,
            "completed_at": "",
            "detail": "",
        }
        commands = [
            item
            for item in commands
            if manual_refresh_command_key(item["kind"], item["vehicle_key"]) != command_key
        ]
        commands.append(command)
        _write_manual_refresh_commands_unlocked(normalize_manual_refresh_commands(commands))
        return command


def complete_manual_refresh_command(
    request_id: object,
    *,
    status: object,
    detail: object = "",
) -> tuple[dict[str, str] | None, str]:
    normalized_request_id = str(request_id or "").strip()
    normalized_status = str(status or "").strip().lower()
    if not normalized_request_id:
        return None, "not_found"
    if normalized_status not in {MANUAL_REFRESH_STATUS_COMPLETED, MANUAL_REFRESH_STATUS_FAILED}:
        return None, "invalid"
    with _manual_refresh_lock:
        commands = _read_manual_refresh_commands_unlocked()
        for index, command in enumerate(commands):
            if command["request_id"] != normalized_request_id:
                continue
            if not manual_refresh_command_is_active(command):
                return command, "terminal"
            updated = {
                **command,
                "status": normalized_status,
                "completed_at": datetime.now().isoformat(timespec="seconds"),
                "detail": " ".join(str(detail or "").split())[:500],
            }
            commands[index] = updated
            _write_manual_refresh_commands_unlocked(commands)
            return updated, "updated"
    return None, "not_found"


def daily_vehicle_mileage_snapshot_from_settings(settings: Mapping[str, object] | None) -> dict[str, object] | None:
    if not isinstance(settings, Mapping):
        return None
    snapshot = normalize_vehicle_mileage_snapshot(settings.get("daily_vehicle_mileage_snapshot"))
    if snapshot is None:
        return None
    return snapshot


def effective_daily_vehicle_mileage_snapshot(
    settings: Mapping[str, object] | None = None,
) -> dict[str, object]:
    supplied = daily_vehicle_mileage_snapshot_from_settings(settings)
    if supplied is not None:
        return supplied
    local_snapshot = read_daily_vehicle_mileage_snapshot()
    if not has_request_context() or not request_is_local_host():
        return local_snapshot
    remote_settings = fetch_nas_vehicle_settings()
    remote_snapshot = daily_vehicle_mileage_snapshot_from_settings(remote_settings)
    if remote_snapshot is not None:
        return remote_snapshot
    return local_snapshot


def request_nas_civilpower_roster() -> dict[str, object] | None:
    server_url = nas_vehicle_settings_server_url()
    headers = worker_headers()
    if not server_url or not headers:
        return None
    req = urllib.request.Request(
        f"{server_url}/worker/civilpower-roster",
        headers=headers,
        method="GET",
    )
    try:
        with _NAS_API_OPENER.open(req, timeout=2) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except (OSError, UnicodeError, ValueError, urllib.error.URLError):
        return None
    if not isinstance(payload, Mapping) or payload.get("ok") is not True:
        return None
    return normalize_civilpower_roster_snapshot(payload)


def effective_civilpower_roster() -> dict[str, object]:
    local_roster = read_civilpower_roster()
    if not request_is_local_host():
        return local_roster
    remote_roster = request_nas_civilpower_roster()
    if remote_roster is None or not remote_roster["members"]:
        return local_roster
    cache_civilpower_roster(remote_roster)
    return remote_roster


def hydrate_volunteer_assist_member(task_request) -> None:
    if not getattr(task_request, "volunteer_assist", False):
        return
    roster = effective_civilpower_roster()
    member_id = str(getattr(task_request, "volunteer_assist_member_id", "") or "").strip()
    member = roster_member_by_id(roster, member_id)
    if member is None and member_id.startswith("civilpower-"):
        member = roster_member_by_id(roster, getattr(task_request, "volunteer_assist_member_name", ""))
    if member is None:
        task_request.volunteer_assist_member_name = ""
        task_request.volunteer_assist_member_title = ""
        task_request.volunteer_assist_member_unit = ""
        return
    task_request.volunteer_assist_member_id = member["member_id"]
    task_request.volunteer_assist_member_name = member["name"]
    task_request.volunteer_assist_member_title = member["title"]
    task_request.volunteer_assist_member_unit = member["unit"]


def case_lookup_debug_artifacts() -> list[dict[str, str]]:
    output_dir = artifacts_dir / "selenium"
    items: list[dict[str, str]] = []
    for path in sorted(output_dir.glob("case_lookup-duty_cases.*"), key=lambda item: item.stat().st_mtime, reverse=True):
        if path.suffix.lower() not in {".png", ".html"}:
            continue
        try:
            href = str(path.relative_to(artifacts_dir)).replace("\\", "/")
        except ValueError:
            continue
        items.append({"name": path.name, "href": href})
    return items


def case_lookup_request_path() -> Path:
    return artifacts_dir / "cases" / "request.json"


def read_case_lookup_request() -> dict:
    path = case_lookup_request_path()
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def write_case_lookup_request(lookup_range: str, source: str = "", mode: str = "worker_queue") -> dict:
    output_dir = artifacts_dir / "cases"
    output_dir.mkdir(parents=True, exist_ok=True)
    range_label = case_lookup_range_label(lookup_range)
    payload = {
        "request_id": str(uuid4()),
        "status": "case_lookup_requested",
        "lookup_range": lookup_range,
        "mode": mode,
        "source": source or "未知來源",
        "requested_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "detail": f"已送出案件查詢，正在查詢{range_label}案件。",
    }
    write_json_atomic(case_lookup_request_path(), payload)
    return payload


def case_lookup_range_label(lookup_range: str) -> str:
    return "最近 24 小時"


def case_lookup_source_label(host: str) -> str:
    return "本機端" if _host_without_port(host).lower() in local_host_candidates() else "NAS端"


def case_lookup_request_stale_seconds() -> int:
    try:
        return max(60, int(os.getenv("CASE_LOOKUP_STALE_SECONDS", "180")))
    except ValueError:
        return 180


def case_lookup_request_age_seconds(payload: dict) -> float | None:
    requested_at = str(payload.get("requested_at") or "").strip()
    if not requested_at:
        return None
    try:
        requested = datetime.fromisoformat(requested_at)
    except ValueError:
        return None
    return max(0.0, (datetime.now() - requested).total_seconds())


def case_lookup_request_is_stale(payload: dict) -> bool:
    age_seconds = case_lookup_request_age_seconds(payload)
    return age_seconds is not None and age_seconds > case_lookup_request_stale_seconds()


def case_lookup_request_needs_local_thread(payload: dict) -> bool:
    mode = str(payload.get("mode") or "").strip().lower()
    if mode == "desktop_fast":
        return True
    if mode:
        return False
    try:
        return effective_task_execution_mode() == "desktop_fast"
    except RuntimeError:
        return False


def mark_case_lookup_request_completed(latest_payload: dict) -> None:
    current = read_case_lookup_request()
    current_request_id = str(current.get("request_id") or "").strip()
    result_request_id = str(latest_payload.get("request_id") or "").strip()
    if (
        current.get("status") != "case_lookup_requested"
        or (current_request_id and result_request_id != current_request_id)
        or (not current_request_id and result_request_id)
    ):
        return
    payload = {
        **current,
        "status": "case_lookup_completed",
        "completed_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "case_hash": latest_payload.get("case_hash", ""),
        "case_count": len(latest_payload.get("cases") or []),
    }
    write_json_atomic(case_lookup_request_path(), payload)


def mark_case_lookup_request_failed(latest_payload: dict) -> None:
    current = read_case_lookup_request()
    current_request_id = str(current.get("request_id") or "").strip()
    result_request_id = str(latest_payload.get("request_id") or "").strip()
    if (
        current.get("status") != "case_lookup_requested"
        or (current_request_id and result_request_id != current_request_id)
        or (not current_request_id and result_request_id)
    ):
        return
    payload = {
        **current,
        "status": "case_lookup_failed",
        "completed_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "detail": str(latest_payload.get("detail") or "案件查詢失敗，請重新查詢。"),
        "case_count": len(latest_payload.get("cases") or []),
    }
    write_json_atomic(case_lookup_request_path(), payload)


def local_case_lookup_thread_is_running() -> bool:
    with _local_case_lookup_thread_lock:
        return _local_case_lookup_thread is not None and _local_case_lookup_thread.is_alive()


def _run_and_clear_local_case_lookup(lookup_range: str, request_id: str) -> None:
    global _local_case_lookup_thread
    try:
        run_local_case_lookup(lookup_range, request_id=request_id)
    finally:
        with _local_case_lookup_thread_lock:
            if _local_case_lookup_thread is threading.current_thread():
                _local_case_lookup_thread = None


def start_local_case_lookup(lookup_range: str) -> threading.Thread:
    global _local_case_lookup_thread
    with _local_case_lookup_thread_lock:
        if _local_case_lookup_thread is not None and _local_case_lookup_thread.is_alive():
            return _local_case_lookup_thread
        request_id = str(read_case_lookup_request().get("request_id") or "").strip()
        thread = threading.Thread(target=_run_and_clear_local_case_lookup, args=(lookup_range, request_id), daemon=True)
        _local_case_lookup_thread = thread
    thread.start()
    return thread


def case_lookup_process_timeout_seconds() -> float:
    try:
        return max(30.0, float(os.getenv("CASE_LOOKUP_PROCESS_TIMEOUT_SECONDS", "150")))
    except ValueError:
        return 150.0


def case_lookup_cleanup_timeout_seconds() -> float:
    try:
        return max(1.0, float(os.getenv("CASE_LOOKUP_CLEANUP_TIMEOUT_SECONDS", "10")))
    except ValueError:
        return 10.0


def case_lookup_process_env() -> dict[str, str]:
    env = dict(os.environ)
    env["SELENIUM_REMOTE_URL"] = ""
    env["SELENIUM_DETACH"] = "false"
    env["SELENIUM_HEADLESS"] = "true"
    env["SELENIUM_HEADLESS_ARG"] = "--headless=new"
    env["OPEN_LOCAL_BROWSER_ON_RUN"] = "false"
    return env


def run_case_lookup_query(lookup_range: str):
    from ambulance_bot.selenium_local import DutyCaseLookupResult

    cmd = [
        sys.executable,
        "-m",
        "ambulance_bot.case_lookup_runner",
        "--artifacts-dir",
        str(artifacts_dir),
        "--lookup-range",
        lookup_range,
    ]
    timeout = case_lookup_process_timeout_seconds()
    try:
        completed = subprocess.run(
            cmd,
            cwd=str(Path(__file__).resolve().parent),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=case_lookup_process_env(),
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        _relay_case_lookup_child_output(exc.output, exc.stderr)
        raise CaseLookupProcessTimeout(f"案件查詢啟動 Chrome/查詢程序超過 {timeout:g} 秒未完成，已中止。") from exc

    _relay_case_lookup_child_output(completed.stdout, completed.stderr)
    payload = read_case_lookup()
    cases = payload.get("cases") if isinstance(payload.get("cases"), list) else []
    if not payload:
        status = "case_lookup_failed"
        detail = f"案件查詢子程序未產生結果，退出碼 {completed.returncode}"
    else:
        status = str(payload.get("status") or "case_lookup_failed")
        detail = str(payload.get("detail") or "")
    ok = completed.returncode == 0 and status == "cases_loaded"
    return DutyCaseLookupResult(ok, status, detail, cases, artifacts_dir / "cases" / "latest.json")


def _relay_case_lookup_child_output(stdout: object, stderr: object) -> None:
    for line in _process_output_lines(stdout):
        print(line, flush=True)
    for line in _process_output_lines(stderr):
        print(line, flush=True)


def _process_output_lines(value: object) -> list[str]:
    if value is None:
        return []
    if isinstance(value, bytes):
        text = value.decode("utf-8", errors="replace")
    else:
        text = str(value)
    return [line for line in text.splitlines() if line.strip()]


def cleanup_case_lookup_timeout_residue() -> int:
    result: dict[str, int | Exception] = {"killed": 0}

    def _cleanup() -> None:
        try:
            result["killed"] = cleanup_worker_chrome_residue(
                _WorkerBrowserCleanupOptions([f"--user-data-dir={runtime_profile_root()}"]),
                "case lookup timeout",
                include_generated_profiles=True,
                profile_root=runtime_profile_root(),
            )
        except Exception as exc:
            result["error"] = exc

    thread = threading.Thread(target=_cleanup, name="case-lookup-cleanup", daemon=True)
    thread.start()
    thread.join(case_lookup_cleanup_timeout_seconds())
    if thread.is_alive():
        print("[worker] case lookup cleanup still running in background", flush=True)
        return 0
    error = result.get("error")
    if isinstance(error, Exception):
        print(f"[worker] case lookup cleanup skipped: {error}", flush=True)
        return 0
    return int(result.get("killed") or 0)


def run_local_case_lookup(lookup_range: str, request_id: str = "") -> None:
    request_id = str(request_id or read_case_lookup_request().get("request_id") or "").strip()
    try:
        result = run_case_lookup_query(lookup_range)
    except CaseLookupProcessTimeout as exc:
        killed = cleanup_case_lookup_timeout_residue()
        detail = str(exc) or "Chrome startup timed out"
        if killed:
            detail = f"{detail} 已清理 {killed} 個殘留 Chrome/ChromeDriver。"
        payload = {
            "request_id": request_id,
            "status": "case_lookup_timeout",
            "detail": detail,
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "lookup_range": lookup_range,
            "source": "local_public_duty_pc",
            "case_hash": "",
            "case_count": 0,
            "cases": [],
        }
        write_json_atomic(artifacts_dir / "cases" / "latest.json", payload)
        mark_case_lookup_request_failed(payload)
        print(f"[worker] case lookup result status=case_lookup_timeout count=0 detail={detail}", flush=True)
        return
    except Exception as exc:
        payload = {
            "request_id": request_id,
            "status": "case_lookup_failed",
            "detail": f"案件查詢失敗：{exc}",
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "lookup_range": lookup_range,
            "source": "local_public_duty_pc",
            "case_hash": "",
            "case_count": 0,
            "cases": [],
        }
        write_json_atomic(artifacts_dir / "cases" / "latest.json", payload)
        mark_case_lookup_request_failed(payload)
        print("[worker] case lookup result status=case_lookup_failed count=0 detail=failed", flush=True)
        return
    cases = result.cases if isinstance(result.cases, list) else []
    payload = read_case_lookup()
    if not payload:
        payload = {
            "status": result.status,
            "detail": result.detail,
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "cases": cases,
        }
    payload["lookup_range"] = lookup_range
    payload["request_id"] = request_id
    payload["source"] = "local_public_duty_pc"
    payload["case_hash"] = hash_cases(cases)
    payload["case_count"] = len(cases)
    write_json_atomic(artifacts_dir / "cases" / "latest.json", payload)
    if result.ok and result.status == "cases_loaded":
        mark_case_lookup_request_completed(payload)
    else:
        mark_case_lookup_request_failed(payload)
    print(f"[worker] case lookup result status={result.status} count={len(cases)} detail={result.detail}", flush=True)


def hash_cases(cases: list[dict[str, object]]) -> str:
    normalized = json.dumps(cases, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    import hashlib

    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def write_json_atomic(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    try:
        with tmp_path.open("w", encoding="utf-8", newline="\n") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        tmp_path.replace(path)
    finally:
        try:
            tmp_path.unlink()
        except FileNotFoundError:
            pass


def changed_sites_for_task_edit(previous_task: dict, current_task: dict) -> set[str]:
    return changed_site_keys(analyze_task_edit(previous_task, current_task))


def site_update_contexts_for_task_edit(previous_task: dict, current_task: dict, changed_site_keys: set[str]) -> dict[str, dict[str, object]]:
    return {
        site_key: {
            "previous_task": previous_task,
            "current_task": current_task,
        }
        for site_key in changed_site_keys
    }


def status_label(status: str, detail: str = "") -> str:
    value = str(status or "")
    detail_value = str(detail or "")
    if value == VEHICLE_RECORD_SKIPPED:
        return "無同案紀錄，已略過"
    if "vehicle_candidate_available" in value:
        return "待選車輛"
    if "vehicle_candidate_selected" in value:
        return "已選車待登打"
    if "case not found" in detail_value.lower() or "找不到符合案件" in detail_value or "missing disinfection detail" in detail_value.lower():
        return "找不到案件"
    if site_waits_for_confirmation(value):
        return "待人工確認"
    if value == "desktop_fast_running":
        return "本機快速執行"
    if value == "desktop_fast_completed_with_errors":
        return "部分失敗"
    if value == "desktop_fast_completed":
        return "完成"
    if value == "site_run_completed":
        return "部分完成"
    if value == "site_needs_update" or value.endswith("_needs_update"):
        return "需更新"
    if value in {"not_started", ""}:
        return "未執行"
    if value in {"completed_by_user"} or value.endswith("_saved"):
        return "完成"
    if value == "duty_case_not_found":
        return "找不到案件"
    if "running" in value or value in {"queued_for_worker", "claimed_by_worker"}:
        return "執行中"
    if "failed" in value or "error" in value:
        return "失敗"
    if "captcha" in value or "ready" in value or "prefilled" in value:
        return "待確認"
    return "其他"


def status_class(status: str) -> str:
    value = str(status or "")
    if value == VEHICLE_RECORD_SKIPPED:
        return "complete"
    if "vehicle_candidate" in value:
        return "waiting"
    if site_waits_for_confirmation(value):
        return "waiting"
    if value == "desktop_fast_completed":
        return "complete"
    if value == "site_run_completed":
        return "waiting"
    if value == "desktop_fast_completed_with_errors":
        return "failed"
    if value == "site_needs_update" or value.endswith("_needs_update"):
        return "waiting"
    if value in {"completed_by_user"} or value.endswith("_saved"):
        return "complete"
    if value == "duty_case_not_found":
        return "failed"
    if "failed" in value or "error" in value:
        return "failed"
    if "running" in value or value in {"queued_for_worker", "claimed_by_worker"}:
        return "running"
    if "captcha" in value or "ready" in value or "prefilled" in value:
        return "waiting"
    return "idle"


def site_is_complete(status: str) -> bool:
    return status_class(status) == "complete"


def site_waits_for_confirmation(status: str) -> bool:
    value = str(status or "")
    return "waiting_confirmation" in value or value == "manual_confirmation_required"


def task_has_waiting_confirmation(site_statuses: dict) -> bool:
    return any(
        site_waits_for_confirmation(str(dict(site or {}).get("status") or ""))
        for site in dict(site_statuses or {}).values()
    )


def task_has_failed_site(site_statuses: dict) -> bool:
    return any(
        status_class(str(dict(site or {}).get("status") or "")) == "failed"
        for site in dict(site_statuses or {}).values()
    )


def task_edit_is_locked(payload: dict) -> bool:
    return (
        task_payload_is_active_for_edit(payload)
        or task_has_waiting_confirmation(dict(payload.get("site_statuses") or {}))
        or task_has_vehicle_reconciliation(payload)
    )


def task_edit_lock_message(payload: dict) -> str:
    if task_has_vehicle_reconciliation(payload):
        return "任務已有同案件不同車輛候選資料；請先確認候選車輛並完成該站單獨登打。"
    if task_has_waiting_confirmation(dict(payload.get("site_statuses") or {})):
        return "任務尚有待人工確認的資料，請先到官方網頁核對或完成人工更新，再按「已確認」。"
    return "任務正在執行中，請等待完成或先中止登打後再編輯。"


def site_can_run_individually(site_statuses: dict, site_key: str) -> bool:
    if site_key == "volunteer_assist":
        duty_status = str(dict(site_statuses.get("duty_work_log") or {}).get("status") or "")
        volunteer_status = str(dict(site_statuses.get("volunteer_assist") or {}).get("status") or "")
        return site_is_complete(duty_status) and not site_is_complete(volunteer_status)

    blocked = False
    for ordered_key in SITE_RUN_ORDER:
        site = dict(site_statuses.get(ordered_key) or {})
        current_status = str(site.get("status") or "")
        current_class = status_class(current_status)
        if current_class == "failed":
            blocked = True
        if ordered_key != site_key:
            continue
        if site_vehicle_reconciliation_ready_to_retry(site):
            return True
        if "vehicle_candidate_available" in current_status:
            return False
        if "vehicle_candidate_selected" in current_status:
            return True
        if site_waits_for_confirmation(current_status):
            return True
        if current_status.endswith("_needs_update"):
            return True
        return current_class == "failed" or (blocked and current_class != "complete")
    return False


def public_pc_report_for_task(task_id: str) -> dict | None:
    target_task_id = str(task_id or "").strip()
    if not target_task_id:
        return None
    for report in public_pc_reports():
        task = report.get("task") if isinstance(report.get("task"), dict) else {}
        report_task_id = str(report.get("task_id") or task.get("task_id") or "").strip()
        if report_task_id == target_task_id:
            return report
    return None


def materialize_public_pc_report_task(task_id: str) -> dict | None:
    report = public_pc_report_for_task(task_id)
    if report is None:
        return None
    report_task = report.get("task") if isinstance(report.get("task"), dict) else {}
    if not report_task:
        return None
    try:
        task_request = AmbulanceReturnRequest.from_dict(report_task)
    except (KeyError, TypeError, ValueError):
        return None
    if task_request.task_id != str(task_id or "").strip():
        return None

    report_site_statuses = report.get("site_statuses")
    report_attempts = report.get("site_attempts")
    report_events = report.get("events")
    payload = {
        "task": task_request.to_dict(),
        "task_source": PUBLIC_PC_REPORT_RETRY_SOURCE,
        "created_at": task_request.created_at.isoformat(timespec="seconds"),
        "updated_at": "",
        "overall_status": str(report.get("overall_status") or "created"),
        "worker_queue": initial_worker_queue_state(),
        "recent_status_event_ids": [],
        "site_statuses": deepcopy(report_site_statuses) if isinstance(report_site_statuses, dict) else {},
        "site_attempts": deepcopy(report_attempts) if isinstance(report_attempts, dict) else initial_site_attempts(),
        "events": deepcopy(report_events) if isinstance(report_events, list) else [],
    }
    if not store.save_payload_if_unchanged(task_request.task_id, None, payload):
        return store.get(task_request.task_id)
    return payload


def public_pc_report_retry_task(payload: Mapping[str, object]) -> bool:
    return str(payload.get("task_source") or "").strip() == PUBLIC_PC_REPORT_RETRY_SOURCE


def mark_public_pc_report_retry_task(task_id: str, payload: dict) -> dict:
    if public_pc_report_retry_task(payload) or public_pc_report_for_task(task_id) is None:
        return payload
    marked_payload = dict(payload)
    marked_payload["task_source"] = PUBLIC_PC_REPORT_RETRY_SOURCE
    if not store.save_payload_if_unchanged(task_id, payload, marked_payload):
        return store.get(task_id)
    return marked_payload


def legacy_materialized_public_pc_report_retry_task(
    payload: Mapping[str, object],
    report: Mapping[str, object],
) -> bool:
    queue = worker_queue_state(dict(payload))
    if str(queue.get("run_site_key") or "").strip() not in VALID_SITE_KEYS:
        return False
    report_events = report.get("events")
    payload_events = payload.get("events")
    if not isinstance(report_events, list) or not report_events:
        return False
    if not isinstance(payload_events, list):
        return False
    return payload_events[:1] == report_events[:1]


def recover_public_pc_report_retry_task(
    task_id: str,
    payload: dict,
    report: Mapping[str, object],
) -> dict:
    if public_pc_report_retry_task(payload):
        return payload
    if not legacy_materialized_public_pc_report_retry_task(payload, report):
        return payload
    marked_payload = dict(payload)
    marked_payload["task_source"] = PUBLIC_PC_REPORT_RETRY_SOURCE
    if not store.save_payload_if_unchanged(task_id, payload, marked_payload):
        return store.get(task_id)
    return marked_payload


def _public_pc_event_time(event: Mapping[str, object]) -> datetime:
    raw_time = str(event.get("time") or event.get("updated_at") or "").strip()
    if not raw_time:
        return datetime.min
    try:
        parsed = datetime.fromisoformat(raw_time.replace("Z", "+00:00"))
    except ValueError:
        return datetime.min
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone().replace(tzinfo=None)
    return parsed


def _public_pc_terminal_event_kind(event: Mapping[str, object]) -> str:
    status = str(event.get("status") or "").strip()
    detail = str(event.get("detail") or "").strip()
    action = str(event.get("action") or "").strip()
    if status == "completed_by_user" or status.endswith("_saved"):
        return "success"
    if "failed" in status or "error" in status:
        return "failed"
    if status not in {"site_run_completed", "desktop_fast_completed"}:
        return ""
    text = f"{action} {detail}"
    if any(word in text for word in ("完成", "成功")) and not any(
        word in text for word in ("失敗", "錯誤")
    ):
        return "success"
    return ""


def _latest_public_pc_site_terminal_events(
    report: Mapping[str, object],
) -> dict[str, dict[str, object]]:
    events = report.get("events")
    if not isinstance(events, list):
        return {}
    latest: dict[str, dict[str, object]] = {}
    for index, raw_event in enumerate(events):
        if not isinstance(raw_event, Mapping):
            continue
        event = dict(raw_event)
        site_key = event_site_key(event)
        if site_key not in VALID_SITE_KEYS:
            continue
        kind = _public_pc_terminal_event_kind(event)
        if not kind:
            continue
        event_time = _public_pc_event_time(event)
        previous = latest.get(site_key)
        previous_key = (
            previous.get("time", datetime.min),
            int(previous.get("index") or -1),
        ) if previous else (datetime.min, -1)
        if (event_time, index) >= previous_key:
            latest[site_key] = {
                "kind": kind,
                "event": event,
                "time": event_time,
                "index": index,
            }
    return latest


def _public_pc_report_has_legacy_reconcile_event(report: Mapping[str, object]) -> bool:
    events = report.get("events")
    if not isinstance(events, list):
        return False
    return any(
        isinstance(event, Mapping)
        and (
            str(event.get("action") or "").strip() == PUBLIC_PC_LEGACY_RECONCILE_ACTION
            or str(event.get("event_id") or "").startswith("retry-reconcile:")
        )
        for event in events
    )


def _recover_public_pc_report_successes_from_events(
    report: Mapping[str, object],
) -> tuple[dict[str, dict], list[str], dict[str, dict[str, object]]] | None:
    if not _public_pc_report_has_legacy_reconcile_event(report):
        return None
    task = report.get("task") if isinstance(report.get("task"), Mapping) else {}
    raw_statuses = report.get("site_statuses")
    statuses = {
        str(site_key): deepcopy(dict(site))
        for site_key, site in (raw_statuses.items() if isinstance(raw_statuses, Mapping) else [])
        if isinstance(site, Mapping)
    }
    latest_events = _latest_public_pc_site_terminal_events(report)
    changed_sites: list[str] = []
    for site_key in active_site_keys_for_task(dict(task), statuses):
        current_site = statuses.get(site_key, {})
        if site_is_complete(current_site.get("status")):
            continue
        latest = latest_events.get(site_key)
        if not latest or latest.get("kind") != "success":
            continue
        event_time = latest.get("time")
        if not isinstance(event_time, datetime) or event_time == datetime.min:
            continue
        current_time = _public_pc_event_time({"time": current_site.get("updated_at")})
        if current_time != datetime.min and event_time <= current_time:
            continue
        event = latest.get("event") if isinstance(latest.get("event"), Mapping) else {}
        repaired_site = deepcopy(current_site)
        repaired_site["status"] = f"{site_key}_saved"
        repaired_site["detail"] = str(
            event.get("detail") or f"{SITE_SHORT_NAMES.get(site_key, site_key)}已完成。"
        ).strip()
        repaired_site["updated_at"] = str(event.get("time") or "").strip()
        for field in DIAGNOSTIC_FIELDS:
            repaired_site[field] = ""
        statuses[site_key] = repaired_site
        changed_sites.append(site_key)
    if not changed_sites:
        return None
    return statuses, changed_sites, latest_events


def _sync_public_pc_recovered_statuses_to_task_store(
    task_id: str,
    recovered_statuses: Mapping[str, object],
) -> None:
    try:
        local_payload = store.get(task_id)
    except FileNotFoundError:
        return
    if not public_pc_report_retry_task(local_payload) or task_payload_is_active(local_payload):
        return
    expected_payload = deepcopy(local_payload)
    local_statuses = local_payload.get("site_statuses")
    local_statuses = deepcopy(local_statuses) if isinstance(local_statuses, Mapping) else {}
    changed = False
    for raw_site_key, raw_recovered_site in recovered_statuses.items():
        if not isinstance(raw_recovered_site, Mapping):
            continue
        recovered_site = dict(raw_recovered_site)
        if not site_is_complete(recovered_site.get("status")):
            continue
        site_key = str(raw_site_key or "").strip()
        local_site = dict(local_statuses.get(site_key) or {})
        recovered_time = _public_pc_event_time({"time": recovered_site.get("updated_at")})
        local_time = _public_pc_event_time({"time": local_site.get("updated_at")})
        if site_is_complete(local_site.get("status")) and local_time >= recovered_time:
            continue
        if recovered_time != datetime.min and recovered_time <= local_time:
            continue
        local_statuses[site_key] = deepcopy(recovered_site)
        changed = True
    if not changed:
        return
    local_payload["site_statuses"] = local_statuses
    snapshot = task_completion_snapshot(local_payload)
    local_payload["completion"] = snapshot
    if snapshot["all_complete"]:
        local_payload["overall_status"] = "desktop_fast_completed"
    store.save_payload_if_unchanged(task_id, expected_payload, local_payload)


def reconcile_public_pc_report_retries(reports: Sequence[dict]) -> list[dict]:
    reconciled = False
    for report in reports:
        task = report.get("task") if isinstance(report.get("task"), dict) else {}
        task_id = str(report.get("task_id") or task.get("task_id") or "").strip()
        if not task_id:
            continue
        recovered = _recover_public_pc_report_successes_from_events(report)
        if recovered:
            recovered_statuses, changed_sites, latest_events = recovered
            signature = "|".join(
                f"{site_key}:{dict(latest_events[site_key].get('event') or {}).get('event_id') or latest_events[site_key].get('time')}"
                for site_key in changed_sites
                if site_key in latest_events
            )
            repair_event_id = (
                f"success-reconcile:{task_id}:"
                f"{hashlib.sha256(signature.encode('utf-8')).hexdigest()[:12]}"
            )
            recovery_snapshot = task_completion_snapshot(
                {
                    "task": task,
                    "site_statuses": recovered_statuses,
                }
            )
            recovery_status = (
                "desktop_fast_completed"
                if recovery_snapshot["all_complete"]
                else "desktop_fast_completed_with_errors"
            )
            recovery_payload = {
                "event_id": repair_event_id,
                "task_id": task_id,
                "title": str(report.get("title") or task_title(task) or task_id),
                "task": task,
                "operator": str(report.get("operator") or report.get("user") or ""),
                "synced_account": str(report.get("synced_account") or ""),
                "site_login_accounts": report.get("site_login_accounts", {}),
                "worker_id": str(report.get("worker_id") or ""),
                "package_version": str(report.get("package_version") or ""),
                "action": PUBLIC_PC_SUCCESS_RECONCILE_ACTION,
                "status": recovery_status,
                "detail": (
                    f"已依較新的成功事件修正：{'、'.join(SITE_SHORT_NAMES.get(key, key) for key in changed_sites)}；"
                    "未重新操作官方網站。"
                ),
                "overall_status": recovery_status,
                "site_statuses": recovered_statuses,
                "created_at": str(report.get("created_at") or ""),
            }
            upsert_public_pc_report(recovery_payload)
            _sync_public_pc_recovered_statuses_to_task_store(task_id, recovered_statuses)
            reconciled = True
            continue
        if public_pc_report_result(report) == "success":
            report_statuses = report.get("site_statuses")
            if isinstance(report_statuses, Mapping):
                _sync_public_pc_recovered_statuses_to_task_store(task_id, report_statuses)
        try:
            payload = store.get(task_id)
        except FileNotFoundError:
            continue
        payload = recover_public_pc_report_retry_task(task_id, payload, report)
        if not public_pc_report_retry_task(payload):
            continue
        if public_pc_report_result(report) == "success" and public_pc_report_result(payload) != "success":
            continue
        if public_pc_report_result(report) == public_pc_report_result(payload):
            continue
        sync_public_pc_report_retry_task(
            payload,
            action=PUBLIC_PC_LEGACY_RECONCILE_ACTION,
            detail=task_progress_summary(payload),
            event_id=f"retry-reconcile:{task_id}",
        )
        reconciled = True
    return public_pc_reports() if reconciled else list(reports)


def sync_public_pc_report_retry_task(
    payload: Mapping[str, object],
    *,
    action: str,
    detail: str,
    event_id: str = "",
    worker_id: str = "",
    site_result: SiteAutomationResult | None = None,
    vehicle_key: str = "",
) -> None:
    if not public_pc_report_retry_task(payload):
        return
    task = payload.get("task") if isinstance(payload.get("task"), dict) else {}
    task_id = str(task.get("task_id") or "").strip()
    report = public_pc_report_for_task(task_id)
    if not task_id or report is None:
        return
    upsert_public_pc_report(
        {
            "event_id": event_id or str(uuid4()),
            "task_id": task_id,
            "title": str(report.get("title") or ""),
            "task": task,
            "operator": str(report.get("operator") or report.get("user") or ""),
            "synced_account": str(report.get("synced_account") or ""),
            "worker_id": worker_id or str(report.get("worker_id") or ""),
            "package_version": str(payload.get("package_version") or report.get("package_version") or ""),
            "action": action,
            "status": site_result.status if site_result is not None else effective_task_status(dict(payload)),
            "detail": detail,
            "vehicle_key": vehicle_key,
            **{field: str(getattr(site_result, field, "") or "") for field in DIAGNOSTIC_FIELDS},
            "overall_status": str(payload.get("overall_status") or ""),
            "site_statuses": dict(payload.get("site_statuses") or {}),
            "created_at": str(report.get("created_at") or ""),
        }
    )


def admin_retryable_site_keys(item: Mapping[str, object]) -> list[str] | None:
    task = item.get("task") if isinstance(item.get("task"), dict) else {}
    task_id = str(task.get("task_id") or item.get("task_id") or "").strip()
    if not task_id:
        return None
    site_statuses = item.get("site_statuses") if isinstance(item.get("site_statuses"), dict) else {}
    try:
        site_pairs = task_site_display_pairs(task, site_statuses)
    except (KeyError, TypeError, ValueError):
        return []
    return [
        site_key for site_key, _ in site_pairs
        if site_can_run_individually(site_statuses, site_key)
        and not vehicle_reconciliation_run_block_detail(item, site_key)
    ]


def site_action_button_label(status: str, site_key: str) -> str:
    if str(status or "").endswith("_needs_update"):
        return SITE_UPDATE_BUTTON_LABELS.get(site_key, "更新")
    return "單獨登打"


def combined_mileage_site_status(site_statuses: dict, task: dict) -> dict:
    mileage_site = dict((site_statuses or {}).get("vehicle_mileage") or {})
    if not task_has_active_fuel_site(task, site_statuses):
        mileage_site["run_site_key"] = "vehicle_mileage"
        return mileage_site

    fuel_site = dict((site_statuses or {}).get("fuel_record") or {})
    mileage_status = str(mileage_site.get("status") or "")
    fuel_status = str(fuel_site.get("status") or "")
    for preferred_site, status in ((fuel_site, fuel_status), (mileage_site, mileage_status)):
        if status_class(status) == "failed":
            combined = dict(preferred_site)
            combined["run_site_key"] = "fuel_record" if preferred_site is fuel_site else "vehicle_mileage"
            return combined
    for preferred_site, status in ((mileage_site, mileage_status), (fuel_site, fuel_status)):
        if status_class(status) == "running":
            combined = dict(preferred_site)
            combined["run_site_key"] = "fuel_record" if preferred_site is fuel_site else "vehicle_mileage"
            return combined
    for preferred_site, status in ((fuel_site, fuel_status), (mileage_site, mileage_status)):
        if status.endswith("_needs_update") or status_class(status) == "waiting":
            combined = dict(preferred_site)
            combined["run_site_key"] = "fuel_record" if preferred_site is fuel_site else "vehicle_mileage"
            return combined
    if status_class(mileage_status) == "complete" and status_class(fuel_status) == "complete":
        combined = dict(fuel_site or mileage_site)
        combined["run_site_key"] = "vehicle_mileage"
        return combined
    mileage_site["run_site_key"] = "vehicle_mileage"
    return mileage_site


def site_diagnostic(site: dict) -> dict[str, str]:
    return merge_diagnostic_fields(dict(site or {}))


def site_display_detail(site: dict, maximum: int = 160) -> str:
    diagnostic = site_diagnostic(site)
    reason = str(diagnostic.get("failure_reason") or "").strip()
    if reason:
        return reason
    detail = " ".join(str(dict(site or {}).get("detail") or "").split())
    stacktrace_at = detail.lower().find("stacktrace:")
    if stacktrace_at >= 0:
        detail = detail[:stacktrace_at].rstrip(" :;-")
    if len(detail) > maximum:
        detail = f"{detail[:max(maximum - 1, 0)].rstrip()}…"
    return detail or "程式回報此站未完成。"


def site_stage_rows(site_statuses: dict, site_key: str) -> list[dict[str, str]]:
    site = dict(site_statuses.get(site_key) or {})
    current_class = status_class(str(site.get("status") or ""))
    diagnostic = site_diagnostic(site)
    focus_stage = diagnostic.get("failure_stage") or ""
    stages = SITE_STAGE_DEFINITIONS.get(site_key, [])
    runtime_stage = execution_stage_from_detail(site_key, str(site.get("detail") or ""))
    if runtime_stage:
        focus_stage = runtime_stage
    elif site_key == "volunteer_assist":
        focus_stage = civilpower_stage_from_detail(str(site.get("detail") or "")) or focus_stage
    else:
        focus_stage = site_stage_from_detail(site_key, str(site.get("detail") or "")) or focus_stage
    focus_index = stages.index(focus_stage) if focus_stage in stages else -1
    if current_class == "failed" and focus_index < 0:
        return [{"name": focus_stage, "state": "失敗點", "class": "failed"}] if focus_stage else []
    rows: list[dict[str, str]] = []
    for index, stage in enumerate(stages):
        if current_class == "complete":
            state = "已完成"
            state_class = "complete"
        elif current_class == "running":
            if focus_index >= 0 and index < focus_index:
                state = "已通過"
                state_class = "complete"
            elif focus_index >= 0 and index == focus_index:
                state = "執行中"
                state_class = "running"
            else:
                state = "執行中" if index == 0 else "待執行"
                state_class = "running" if index == 0 else "idle"
        elif current_class == "failed":
            if focus_index >= 0 and index < focus_index:
                state = "已通過"
                state_class = "complete"
            elif (focus_index < 0 and index == 0 and focus_stage != UNKNOWN_FAILURE_STAGE) or index == focus_index:
                state = "失敗點"
                state_class = "failed"
            else:
                state = "未完成"
                state_class = "idle"
        elif current_class == "waiting":
            if focus_index >= 0 and index < focus_index:
                state = "已通過"
                state_class = "complete"
            elif (focus_index < 0 and index == 0) or index == focus_index:
                state = "待確認"
                state_class = "waiting"
            else:
                state = "未完成"
                state_class = "idle"
        else:
            state = "未執行"
            state_class = "idle"
        rows.append({"name": stage, "state": state, "class": state_class})
    return rows


def site_stage_summary_rows(site_statuses: dict, site_key: str) -> list[dict[str, str]]:
    site_class = status_class(str(dict(site_statuses.get(site_key) or {}).get("status") or ""))
    rows_by_name = {
        str(stage["name"]): stage
        for stage in site_stage_rows(site_statuses, site_key)
    }
    summaries: list[dict[str, str]] = []
    if not rows_by_name:
        return []
    standalone = next((row for row in rows_by_name.values()
                       if row["class"] == "failed" and row["name"] not in SITE_STAGE_DEFINITIONS.get(site_key, ())), None)
    if standalone:
        return [dict(standalone, detail="")]
    for group_name, group_stage_names in SITE_STAGE_GROUPS.get(site_key, ()):
        group_rows = [
            rows_by_name[stage_name]
            for stage_name in group_stage_names
            if stage_name in rows_by_name
        ]
        active_row = next(
            (
                stage
                for stage in group_rows
                if stage["class"] in {"failed", "running", "waiting"}
            ),
            None,
        )
        if active_row is not None:
            summaries.append(
                {
                    "name": group_name,
                    "detail": str(active_row["name"]),
                    "state": str(active_row["state"]),
                    "class": str(active_row["class"]),
                }
            )
        elif group_rows and all(stage["class"] == "complete" for stage in group_rows):
            state = "已完成" if site_class == "complete" else "已通過"
            summaries.append({"name": group_name, "detail": "", "state": state, "class": "complete"})
        elif any(stage["class"] == "complete" for stage in group_rows):
            summaries.append({"name": group_name, "detail": "", "state": "已通過", "class": "complete"})
        else:
            summaries.append({"name": group_name, "detail": "", "state": "待執行", "class": "idle"})
    return summaries


def site_active_stage_summary(site_statuses: Mapping[str, object], site_key: str) -> dict[str, str]:
    statuses = dict(site_statuses) if isinstance(site_statuses, Mapping) else {}
    return next(
        (
            dict(row)
            for row in site_stage_summary_rows(statuses, site_key)
            if str(row.get("class") or "") in {"failed", "running", "waiting"}
        ),
        {},
    )


def civilpower_stage_summary_rows(site_statuses: dict) -> list[dict[str, str]]:
    rows_by_name = {
        str(stage["name"]): stage
        for stage in site_stage_rows(site_statuses, "volunteer_assist")
    }
    summaries: list[dict[str, str]] = []
    for group_name, group_stage_names in CIVILPOWER_STAGE_GROUPS:
        group_rows = [
            rows_by_name[stage_name]
            for stage_name in group_stage_names
            if stage_name in rows_by_name
        ]
        active_row = next(
            (
                stage
                for stage in group_rows
                if stage["class"] in {"failed", "running", "waiting"}
            ),
            None,
        )
        if active_row is not None:
            summaries.append(
                {
                    "name": group_name,
                    "detail": str(active_row["name"]),
                    "state": str(active_row["state"]),
                    "class": str(active_row["class"]),
                }
            )
        elif group_rows and all(stage["class"] == "complete" for stage in group_rows):
            summaries.append({"name": group_name, "detail": "", "state": "已完成", "class": "complete"})
        elif any(stage["class"] == "complete" for stage in group_rows):
            summaries.append({"name": group_name, "detail": "", "state": "已通過", "class": "complete"})
        else:
            summaries.append({"name": group_name, "detail": "", "state": "待執行", "class": "idle"})
    return summaries


def effective_task_status(payload: dict) -> str:
    snapshot = task_completion_snapshot(payload)
    if snapshot["running_site_keys"]:
        return "desktop_fast_running"
    if snapshot["failed_site_keys"]:
        return "failed"
    if snapshot["needs_update_site_keys"]:
        return "site_needs_update"
    site_statuses = dict(payload.get("site_statuses") or {})
    if any(
        site_waits_for_confirmation(
            str(dict(site_statuses.get(site_key) or {}).get("status") or "")
        )
        for site_key in snapshot["waiting_site_keys"]
    ):
        return "manual_confirmation_required"
    if snapshot["waiting_site_keys"]:
        return "manual_captcha_required"
    if snapshot["all_complete"]:
        return "desktop_fast_completed"
    return str(payload.get("overall_status") or "")


def active_task_status(payload: dict) -> str:
    queue_state = worker_queue_state(payload)
    if queue_state.get("status") == "queued":
        return "queued_for_worker"
    if worker_claim_lease_is_active(payload):
        return "claimed_by_worker"
    return effective_task_status(payload)


def task_payload_is_active(payload: dict, *, lock_snapshot: dict[str, object] | None = None) -> bool:
    queue_state = worker_queue_state(payload)
    if queue_state.get("status") == "queued" or worker_claim_lease_is_active(payload):
        return True
    if lock_snapshot is None:
        lock_snapshot = manual_task_lock_snapshot(artifacts_dir)
    if lock_snapshot.get("guard_busy") or task_execution_lease_owner(payload, lock_snapshot):
        return True
    return status_class(effective_task_status(payload)) == "running"


def task_execution_lease_owner(
    payload: dict,
    lock_snapshot: dict[str, object] | None = None,
) -> str:
    task = payload.get("task")
    task_id = str(task.get("task_id") or "").strip() if isinstance(task, dict) else ""
    if not task_id:
        return ""
    snapshot = lock_snapshot if lock_snapshot is not None else manual_task_lock_snapshot(artifacts_dir)
    owner = str(snapshot.get("owner") or "").strip()
    if not owner:
        return ""
    if str(snapshot.get("task_id") or "").strip() == task_id:
        return owner
    return ""


def refresh_stale_running_task(payload: dict) -> dict:
    if not task_payload_is_active(payload):
        return payload
    if worker_claim_lease_is_active(payload) or manual_task_lock_active(artifacts_dir):
        return payload
    task = payload.get("task")
    if not isinstance(task, dict):
        return payload
    task_id = str(task.get("task_id") or "").strip()
    if not task_id:
        return payload
    refreshed = store.expire_stale_running_sites(task_id, manual_task_lock_max_age_seconds(), STALE_RUNNING_TASK_DETAIL)
    return refreshed


def _fetch_public_pc_worker_json(path: str) -> dict | None:
    server_url = public_pc_report_server_url()
    headers = worker_headers()
    if not server_url or not headers:
        return None
    req = urllib.request.Request(
        f"{server_url}{path}",
        headers=headers,
        method="GET",
    )
    try:
        with _NAS_API_OPENER.open(req, timeout=2) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except (OSError, UnicodeError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def _public_pc_remote_payload_is_newer(local_payload: dict, remote_payload: dict) -> bool:
    local_snapshot = task_completion_snapshot(local_payload)
    remote_snapshot = task_completion_snapshot(remote_payload)
    if remote_snapshot["all_complete"] and not local_snapshot["all_complete"]:
        return True
    remote_updated_at = str(remote_payload.get("updated_at") or "").strip()
    local_updated_at = str(local_payload.get("updated_at") or "").strip()
    return bool(remote_updated_at and remote_updated_at > local_updated_at)


def _merge_public_pc_remote_payload(local_payload: dict, remote_payload: dict) -> dict:
    merged = dict(local_payload)
    for key in ("overall_status", "worker_queue"):
        if key in remote_payload:
            merged[key] = deepcopy(remote_payload[key])
    local_site_statuses = local_payload.get("site_statuses")
    local_site_statuses = deepcopy(local_site_statuses) if isinstance(local_site_statuses, dict) else {}
    remote_site_statuses = remote_payload.get("site_statuses")
    remote_site_statuses = remote_site_statuses if isinstance(remote_site_statuses, dict) else {}
    for raw_site_key, remote_site in remote_site_statuses.items():
        if not isinstance(remote_site, dict):
            continue
        site_key = str(raw_site_key)
        local_site = dict(local_site_statuses.get(site_key) or {})
        local_vehicle_results = local_site.get("vehicle_results")
        local_vehicle_results = (
            deepcopy(local_vehicle_results) if isinstance(local_vehicle_results, dict) else {}
        )
        remote_vehicle_results = remote_site.get("vehicle_results")
        remote_vehicle_results = (
            deepcopy(remote_vehicle_results) if isinstance(remote_vehicle_results, dict) else {}
        )
        local_site.update(deepcopy(remote_site))
        if local_vehicle_results or remote_vehicle_results:
            local_site["vehicle_results"] = {
                **local_vehicle_results,
                **remote_vehicle_results,
            }
        local_site_statuses[site_key] = local_site
    if remote_site_statuses:
        merged["site_statuses"] = local_site_statuses
    local_attempts = local_payload.get("site_attempts")
    local_attempts = deepcopy(local_attempts) if isinstance(local_attempts, dict) else {}
    remote_attempts = remote_payload.get("site_attempts")
    remote_attempts = remote_attempts if isinstance(remote_attempts, dict) else {}
    for raw_site_key, remote_items in remote_attempts.items():
        if not isinstance(remote_items, list):
            continue
        site_key = str(raw_site_key)
        existing_items = [
            item for item in list(local_attempts.get(site_key) or []) if isinstance(item, dict)
        ]
        existing_items.extend(
            deepcopy(item)
            for item in remote_items
            if isinstance(item, dict) and item not in existing_items
        )
        local_attempts[site_key] = existing_items
    if remote_attempts:
        merged["site_attempts"] = local_attempts
    local_event_ids = [
        str(item or "").strip()
        for item in list(local_payload.get("recent_status_event_ids") or [])
        if str(item or "").strip()
    ]
    remote_event_ids = [
        str(item or "").strip()
        for item in list(remote_payload.get("recent_status_event_ids") or [])
        if str(item or "").strip()
    ]
    merged["recent_status_event_ids"] = list(
        dict.fromkeys(local_event_ids + remote_event_ids)
    )[-RECENT_STATUS_EVENT_ID_LIMIT:]
    remote_updated_at = str(remote_payload.get("updated_at") or "").strip()
    if remote_updated_at:
        merged["updated_at"] = remote_updated_at
    local_events = [event for event in list(local_payload.get("events") or []) if isinstance(event, dict)]
    remote_events = [event for event in list(remote_payload.get("events") or []) if isinstance(event, dict)]
    merged["events"] = local_events + [event for event in remote_events if event not in local_events]
    return merged


def sync_local_public_pc_task_from_nas(
    task_id: str,
    local_payload: dict,
    remote_payload: dict | None = None,
) -> dict:
    if not request_is_local_host() or not public_pc_reporting_enabled():
        return local_payload
    if task_payload_is_active(local_payload):
        return local_payload
    if remote_payload is None:
        data = _fetch_public_pc_worker_json(
            f"/worker/tasks/{urllib.parse.quote(str(task_id or '').strip(), safe='')}"
        )
        remote_payload = data.get("payload") if isinstance(data, dict) and data.get("ok") else None
    if not isinstance(remote_payload, dict):
        return local_payload
    remote_task = remote_payload.get("task") if isinstance(remote_payload.get("task"), dict) else {}
    remote_task_id = str(remote_task.get("task_id") or "").strip()
    if remote_task_id != str(task_id or "").strip():
        return local_payload
    if not _public_pc_remote_payload_is_newer(local_payload, remote_payload):
        return local_payload
    merged = _merge_public_pc_remote_payload(local_payload, remote_payload)
    try:
        if not store.save_payload_if_unchanged(task_id, local_payload, merged):
            return store.get(task_id)
    except OSError:
        return merged
    return merged


def sync_local_public_pc_recent_tasks(limit: int) -> None:
    if not request_is_local_host() or not public_pc_reporting_enabled():
        return
    bounded_limit = max(1, min(int(limit), 50))
    data = _fetch_public_pc_worker_json(f"/worker/tasks?limit={bounded_limit}")
    remote_tasks = data.get("tasks") if isinstance(data, dict) and data.get("ok") else None
    if not isinstance(remote_tasks, list):
        return
    remote_by_id = {
        str((payload.get("task") or {}).get("task_id") or "").strip(): payload
        for payload in remote_tasks
        if isinstance(payload, dict) and isinstance(payload.get("task"), dict)
    }
    for local_payload in store.list_recent(limit=bounded_limit):
        task = local_payload.get("task") if isinstance(local_payload, dict) else None
        local_task_id = str(task.get("task_id") or "").strip() if isinstance(task, dict) else ""
        remote_payload = remote_by_id.get(local_task_id)
        if local_task_id and isinstance(remote_payload, dict):
            sync_local_public_pc_task_from_nas(local_task_id, local_payload, remote_payload)


def refresh_recent_tasks(recent_tasks: list[dict]) -> list[dict]:
    return [refresh_stale_running_task(dict(item or {})) for item in recent_tasks]


def task_form_recent_task_timestamp(payload: dict) -> datetime | None:
    raw_time = str(payload.get("updated_at") or payload.get("created_at") or "").strip()
    try:
        timestamp = datetime.fromisoformat(raw_time)
    except ValueError:
        return None
    if timestamp.tzinfo is not None:
        return timestamp.astimezone().replace(tzinfo=None)
    return timestamp


def recent_tasks_for_task_form(service_type: str = "ems") -> list[dict]:
    normalized_service = "disaster" if str(service_type).strip().lower() == "disaster" else "ems"
    cutoff = datetime.now() - timedelta(hours=TASK_FORM_COMPLETED_HISTORY_HOURS)
    local_view = request_is_local_host()
    if local_view:
        sync_local_public_pc_recent_tasks(TASK_FORM_RECENT_TASK_SCAN_LIMIT)
    incomplete_tasks: list[dict] = []
    recent_completed_tasks: list[dict] = []
    known_task_ids: set[str] = set()

    def add_recent_task(
        payload: dict,
        *,
        origin: str,
        origin_label: str,
        read_only: bool,
        expire_all_statuses: bool,
    ) -> None:
        task = dict(payload.get("task") or {})
        task_service = (
            "disaster"
            if str(task.get("service_type") or "ems").strip().lower() == "disaster"
            else "ems"
        )
        if task_service != normalized_service:
            return
        task_id = str(task.get("task_id") or payload.get("task_id") or "").strip()
        if not task_id or task_id in known_task_ids:
            return
        completed = status_class(effective_task_status(payload)) == "complete"
        updated_at = task_form_recent_task_timestamp(payload)
        if updated_at is not None and updated_at < cutoff and (expire_all_statuses or completed):
            return
        recent_payload = dict(payload)
        recent_payload["recent_origin"] = origin
        recent_payload["recent_origin_label"] = origin_label
        recent_payload["recent_read_only"] = read_only
        known_task_ids.add(task_id)
        if completed:
            recent_completed_tasks.append(recent_payload)
        else:
            incomplete_tasks.append(recent_payload)

    for payload in refresh_recent_tasks(store.list_recent(limit=TASK_FORM_RECENT_TASK_SCAN_LIMIT)):
        public_pc_retry = public_pc_report_retry_task(payload)
        add_recent_task(
            payload,
            origin="public_pc" if local_view or public_pc_retry else "nas",
            origin_label="公務電腦建立" if local_view or public_pc_retry else "NAS建立",
            read_only=False,
            expire_all_statuses=True,
        )
    if not local_view:
        for payload in public_pc_reports():
            add_recent_task(
                payload,
                origin="public_pc",
                origin_label="公務電腦建立",
                read_only=True,
                expire_all_statuses=True,
            )
    completed_capacity = max(0, TASK_FORM_RECENT_TASK_LIMIT - len(incomplete_tasks))
    return incomplete_tasks + recent_completed_tasks[:completed_capacity]


def recent_tasks_need_refresh(recent_tasks: list[dict]) -> bool:
    return any(task_payload_is_active(dict(item or {})) for item in recent_tasks)


def task_progress_summary(payload: dict) -> str:
    snapshot = task_completion_snapshot(payload)
    completed_count = int(snapshot["completed_count"])
    total_count = int(snapshot["total_count"])
    if snapshot["all_complete"]:
        return f"{snapshot['site_count_label']}登打完成"
    if snapshot["running_site_keys"]:
        site_key = snapshot["running_site_keys"][0]
        return (
            f"已完成 {completed_count}/{total_count}；"
            f"目前：{SITE_SHORT_NAMES[site_key]}執行中"
        )
    if snapshot["needs_update_site_keys"]:
        names = "、".join(
            SITE_SHORT_NAMES[key] for key in snapshot["needs_update_site_keys"]
        )
        return f"已完成 {completed_count}/{total_count}；需更新：{names}"
    if snapshot["waiting_site_keys"]:
        site_key = snapshot["waiting_site_keys"][0]
        return (
            f"已完成 {completed_count}/{total_count}；"
            f"待確認：{SITE_SHORT_NAMES[site_key]}"
        )
    if len(snapshot["failed_site_keys"]) == 1:
        site_key = snapshot["failed_site_keys"][0]
        return (
            f"已完成 {completed_count}/{total_count}；"
            f"失敗：{SITE_SHORT_NAMES[site_key]}"
        )
    if snapshot["failed_site_keys"]:
        return (
            f"已完成 {completed_count}/{total_count}；"
            f"{len(snapshot['failed_site_keys'])} 站失敗"
        )
    return f"已完成 {completed_count}/{total_count}；尚未開始"


def task_title(task: dict) -> str:
    reason = str(task.get("case_reason") or "救護").strip()
    address = display_case_address(task).strip()
    if address:
        is_disaster = str(task.get("service_type") or "ems").strip().lower() == "disaster"
        prefix = str(task.get("summary_type") or "救災").strip() if is_disaster else "緊急救護"
        return f"{prefix}-{reason} - {address}"
    vehicle = str(task.get("vehicle") or "").strip()
    driver = str(task.get("driver") or "").strip()
    if vehicle or driver:
        return f"{vehicle} {driver}".strip()
    return str(task.get("task_id") or "未命名任務")


def task_short_case_timestamp(task: dict) -> str:
    case_date = parse_case_date(str(task.get("case_date") or ""))
    case_time = normalize_hhmm(str(task.get("case_time") or ""))
    if case_date is None or len(case_time) != 4:
        return ""
    return f"{case_date:%m%d}{case_time}"


def task_detail_title(task: dict) -> str:
    reason = str(task.get("case_reason") or "救護").strip()
    is_disaster = str(task.get("service_type") or "ems").strip().lower() == "disaster"
    prefix = str(task.get("summary_type") or "救災").strip() if is_disaster else "緊急救護"
    return f"{prefix}-{reason}\n{display_case_address(task) or '未填地址'}"


def task_time_range(task: dict) -> str:
    start = task_datetime_display(task, "case_date", "case_time")
    end = task_datetime_display(task, "return_date", "return_time")
    return f"{start} - {end}" if end != "未填" else start


def _fuel_total_amount(quantity: object, unit_price: object) -> str:
    quantity_text = str(quantity if quantity is not None else "").strip()
    unit_price_text = str(unit_price if unit_price is not None else "").strip()
    if not quantity_text or not unit_price_text:
        return ""
    try:
        total = float(quantity_text) * float(unit_price_text)
    except (TypeError, ValueError):
        return ""
    if not math.isfinite(total) or total < 0:
        return ""
    return str(int(total + 0.5))


def task_vehicle_display_entries(task: dict) -> list[dict[str, object]]:
    task = dict(task or {})
    raw_entries = task.get("vehicle_entries")
    entries = raw_entries if isinstance(raw_entries, list) and raw_entries else []
    if not entries:
        entries = [task]
    multiple = len(entries) > 1
    shared_case_time = normalize_hhmm(str(task.get("case_time") or ""))
    display_entries: list[dict[str, object]] = []
    for index, raw_entry in enumerate(entries, start=1):
        entry = dict(raw_entry or {}) if isinstance(raw_entry, dict) else {}
        consumables = entry.get("consumables") if isinstance(entry.get("consumables"), dict) else {}
        consumable_parts = [
            f"{name} x{qty}"
            for name, qty in consumables.items()
            if str(name or "").strip() and _positive_quantity(qty)
        ]
        fuel_record = entry.get("fuel_record") if isinstance(entry.get("fuel_record"), dict) else {}
        fuel_enabled = form_flag_enabled(fuel_record.get("enabled")) if fuel_record else False
        fuel_parts = [
            str(fuel_record.get("date") or "").strip(),
            str(fuel_record.get("time") or "").strip(),
            str(fuel_record.get("driver") or "").strip(),
            str(fuel_record.get("product") or "").strip(),
            str(fuel_record.get("quantity") or "").strip(),
            str(fuel_record.get("unit_price") or "").strip(),
        ]
        patient_summary = str(entry.get("patient_summary") or "").strip()
        patient_gender = patient_summary.removesuffix("\u4e00\u540d")
        refusal_summary = str(entry.get("refusal_summary") or "").strip()
        disinfection_items = [
            str(item).strip()
            for item in entry.get("disinfection_items", [])
            if str(item).strip()
        ] if isinstance(entry.get("disinfection_items"), list) else []
        display_entries.append(
            {
                "label": f"{index}\u8eca" if multiple else "登打明細",
                "vehicle": str(entry.get("vehicle") or "").strip(),
                "case_time": normalize_hhmm(str(entry.get("case_time") or "")) or shared_case_time,
                "driver": str(entry.get("driver") or "").strip(),
                "mileage": str(entry.get("mileage") or "").strip(),
                "return_date": str(entry.get("return_date") or "").strip(),
                "return_time": normalize_hhmm(str(entry.get("return_time") or "")),
                "patient_summary": patient_summary,
                "patient_gender": patient_gender,
                "refusal_summary": refusal_summary,
                "consumables_items": list(consumable_parts),
                "consumables_summary": "\u3001".join(consumable_parts),
                "fuel_enabled": fuel_enabled,
                "fuel_time": str(fuel_record.get("time") or "").strip() if fuel_enabled else "",
                "fuel_product": str(fuel_record.get("product") or "").strip() if fuel_enabled else "",
                "fuel_quantity": str(fuel_record.get("quantity") or "").strip() if fuel_enabled else "",
                "fuel_unit_price": str(fuel_record.get("unit_price") or "").strip() if fuel_enabled else "",
                "fuel_total": _fuel_total_amount(
                    fuel_record.get("quantity"),
                    fuel_record.get("unit_price"),
                ) if fuel_enabled else "",
                "fuel_summary": " / ".join(part for part in fuel_parts if part) if fuel_enabled else "",
                "volunteer_assist_member_name": str(task.get("volunteer_assist_member_name") or "").strip(),
                "disinfection": str(entry.get("disinfection") or "").strip(),
                "disinfection_items": disinfection_items,
                "disinfection_count": len(disinfection_items),
                "disinfection_count_text": f"\u6d88\u6bd2{len(disinfection_items)}\u9805",
            }
        )
    return display_entries


def task_has_fuel_record(task: dict) -> bool:
    return AmbulanceReturnRequest.from_dict(dict(task or {})).has_fuel_record()


def task_has_active_fuel_site(task: dict, site_statuses: dict | None = None) -> bool:
    if task_has_fuel_record(task):
        return True
    fuel_status = str(dict((site_statuses or {}).get("fuel_record") or {}).get("status") or "")
    return "waiting_confirmation" in fuel_status


def active_site_keys_for_task(task: dict, site_statuses: dict | None = None) -> list[str]:
    keys = AmbulanceReturnRequest.from_dict(dict(task or {})).active_site_keys()
    fuel_status = str(dict((site_statuses or {}).get("fuel_record") or {}).get("status") or "")
    if "waiting_confirmation" in fuel_status and "fuel_record" not in keys:
        keys.append("fuel_record")
    return [site_key for site_key in SITE_RUN_ORDER if site_key in keys]


def task_site_count_label(task: dict, site_statuses: dict | None = None) -> str:
    return {2: "二站", 3: "三站", 4: "四站", 5: "五站", 6: "六站"}.get(
        len(active_site_keys_for_task(task, site_statuses)),
        f"{len(active_site_keys_for_task(task, site_statuses))}站",
    )


def task_run_button_label(payload: dict) -> str:
    snapshot = task_completion_snapshot(payload)
    total_count = int(snapshot["total_count"])
    remaining_count = len(snapshot["remaining_site_keys"])
    if 0 < remaining_count < total_count:
        remaining_label = {1: "一站", 2: "兩站", 3: "三站", 4: "四站", 5: "五站", 6: "六站"}.get(
            remaining_count,
            f"{remaining_count}站",
        )
        return f"剩餘{remaining_label}登打啟動"
    return f"{snapshot['site_count_label']}登打啟動"


def task_site_display_pairs(task: dict, site_statuses: dict | None = None) -> list[tuple[str, str]]:
    return [
        (site_key, SITE_DISPLAY_NAMES.get(site_key, site_key))
        for site_key in active_site_keys_for_task(task, site_statuses)
    ]


def task_card_station_label(
    task: dict,
    site_statuses: dict | None,
    site_key: str,
) -> str:
    active_site_keys = active_site_keys_for_task(task, site_statuses)
    if site_key == "vehicle_mileage":
        mileage_keys = [key for key in ("vehicle_mileage", "fuel_record") if key in active_site_keys]
        positions = [active_site_keys.index(key) + 1 for key in mileage_keys]
        if not positions:
            return ""
        return "第" + "、".join(str(position) for position in positions) + "站"
    if site_key not in active_site_keys:
        return ""
    return f"第{active_site_keys.index(site_key) + 1}站"


def site_vehicle_candidate_rows(site: dict | object) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    for vehicle_key, target in reconciliation_targets(site).items():
        candidates = [dict(candidate) for candidate in list(target.get("candidates") or []) if isinstance(candidate, dict)]
        rows.append(
            {
                "vehicle_key": vehicle_key,
                "original_vehicle": str(target.get("original_vehicle") or vehicle_key),
                "state": str(target.get("state") or "available"),
                "selected_vehicle": str(target.get("selected_vehicle") or ""),
                "candidates": candidates,
            }
        )
    return rows


def task_vehicle_substitution_rows(payload: Mapping[str, object] | object) -> list[dict[str, object]]:
    """Summarize lookup vehicles that differ from the task's original vehicle."""

    if not isinstance(payload, Mapping):
        return []
    task = payload.get("task") if isinstance(payload.get("task"), Mapping) else {}
    raw_entries = task.get("vehicle_entries")
    entries = raw_entries if isinstance(raw_entries, list) and raw_entries else [task]
    original_vehicles = {
        str(entry.get("vehicle") or "").strip()
        for entry in entries
        if isinstance(entry, Mapping) and str(entry.get("vehicle") or "").strip()
    }
    rows_by_pair: dict[tuple[str, str], dict[str, object]] = {}

    def add_row(original: object, selected: object, site_key: object, state: object) -> None:
        original_vehicle = str(original or "").strip()
        selected_vehicle = str(selected or "").strip()
        normalized_site_key = str(site_key or "").strip()
        if (
            not original_vehicle
            or not selected_vehicle
            or original_vehicle == selected_vehicle
            or normalized_site_key not in {"consumables", "disinfection"}
            or (original_vehicles and original_vehicle not in original_vehicles)
        ):
            return
        pair = (original_vehicle, selected_vehicle)
        row = rows_by_pair.setdefault(
            pair,
            {
                "original_vehicle": original_vehicle,
                "selected_vehicle": selected_vehicle,
                "state": "selected",
                "site_keys": [],
            },
        )
        site_keys = row["site_keys"]
        if isinstance(site_keys, list) and normalized_site_key not in site_keys:
            site_keys.append(normalized_site_key)
        if str(state or "").strip() == "resolved":
            row["state"] = "resolved"

    site_statuses = payload.get("site_statuses")
    if isinstance(site_statuses, Mapping):
        for raw_site_key, raw_site in site_statuses.items():
            site_key = str(raw_site_key or "").strip()
            if site_key not in {"consumables", "disinfection"}:
                continue
            for original_vehicle, target in reconciliation_targets(raw_site).items():
                add_row(
                    target.get("original_vehicle") or original_vehicle,
                    target.get("selected_vehicle"),
                    site_key,
                    target.get("state"),
                )

    substitution_pattern = re.compile(
        r"系統車輛\s*=\s*(?P<original>[^；;.。]+)\s*[；;]\s*"
        r"已選擇查找車輛\s*=\s*(?P<selected>[^。.]+)\s*[。.]?"
    )
    events = payload.get("events")
    if isinstance(events, list):
        for raw_event in events:
            if not isinstance(raw_event, Mapping):
                continue
            detail = str(raw_event.get("detail") or "")
            match = substitution_pattern.search(detail)
            if not match:
                continue
            add_row(
                match.group("original"),
                match.group("selected"),
                event_site_key(dict(raw_event)),
                "selected",
            )

    site_order = {site_key: index for index, site_key in enumerate(SITE_RUN_ORDER)}
    rows = sorted(
        rows_by_pair.values(),
        key=lambda row: (
            min(
                site_order.get(site_key, len(SITE_RUN_ORDER))
                for site_key in list(row.get("site_keys") or [])
            ),
            str(row.get("original_vehicle") or ""),
            str(row.get("selected_vehicle") or ""),
        ),
    )
    for row in rows:
        site_keys = [str(site_key) for site_key in list(row.get("site_keys") or [])]
        row["site_names"] = [SITE_SHORT_NAMES.get(site_key, site_key) for site_key in site_keys]
    return rows


def _last_vehicle_mileage_sort_key(payload: object) -> tuple[datetime, datetime]:
    if not isinstance(payload, dict):
        return datetime.min, datetime.min
    task = dict(payload.get("task") or {})
    case_date = parse_case_date(str(task.get("case_date") or ""))
    case_time = normalize_hhmm(str(task.get("case_time") or ""))
    created_at = datetime.min
    for raw_value in (payload.get("created_at"), task.get("created_at")):
        try:
            created_at = datetime.fromisoformat(str(raw_value or "").strip()).replace(tzinfo=None)
        except (TypeError, ValueError):
            continue
        break
    case_datetime = created_at
    if case_date is not None and len(case_time) == 4:
        try:
            case_datetime = case_date.replace(hour=int(case_time[:2]), minute=int(case_time[2:]))
        except ValueError:
            pass
    return case_datetime, created_at


def _vehicle_mileage_history_payloads(limit: int = 300) -> list[dict]:
    # Read reports without retention cleanup; NAS tasks remain authoritative for the same ID.
    payloads, task_ids = [], set()
    for payload in list(store.list_recent_read_only(limit=limit)) + _load_public_pc_reports():
        if not isinstance(payload, dict) or not isinstance(payload.get("task"), dict):
            continue
        task_id = str(payload["task"].get("task_id") or payload.get("task_id") or "")
        if task_id and task_id in task_ids:
            continue
        task_ids.add(task_id)
        payloads.append(payload)
    return sorted(payloads, key=_last_vehicle_mileage_sort_key, reverse=True)[:limit]


def _confirmed_vehicle_mileage_entries(payload: dict) -> list[dict[str, object]]:
    statuses = payload.get("site_statuses")
    site = statuses.get("vehicle_mileage") if isinstance(statuses, Mapping) else None
    if not isinstance(site, Mapping):
        return []
    results = site.get("vehicle_results")
    if results is not None and not isinstance(results, Mapping):
        return []
    entries = []
    for entry in task_vehicle_display_entries(payload["task"]):
        vehicle = str(entry.get("vehicle") or "").strip()
        result = results.get(vehicle) if isinstance(results, Mapping) and results else site
        if not isinstance(result, Mapping) or result.get("status") != "vehicle_mileage_saved":
            continue
        # Confirming an existing record preserves its official mileage, which
        # can differ from the submitted task value. Do not certify that input.
        if "保留 PPE 既有紀錄" in str(result.get("detail") or ""):
            continue
        entries.append(entry)
    return entries


def _stored_last_vehicle_mileage_records(limit: int, before: datetime | None = None) -> dict[str, tuple[str, datetime]]:
    mileages: dict[str, tuple[str, datetime]] = {}
    recent_payloads = _vehicle_mileage_history_payloads(limit)
    for payload in recent_payloads:
        if not isinstance(payload, dict):
            continue
        task = payload.get("task")
        if not isinstance(task, dict):
            continue
        occurred_at = _last_vehicle_mileage_sort_key(payload)[0]
        if before is not None and occurred_at >= before:
            continue
        for entry in _confirmed_vehicle_mileage_entries(payload):
            vehicle = str(entry.get("vehicle") or "").strip()
            mileage = str(entry.get("mileage") or "").strip()
            if vehicle and mileage and vehicle not in mileages:
                mileages[vehicle] = (mileage, occurred_at)
    return mileages


def configured_vehicle_mileage_system_names(
    settings: Mapping[str, object] | None = None,
) -> dict[str, str]:
    records: list[Mapping[str, object]] = []
    if settings is not None:
        records.extend(effective_ems_vehicle_records(settings, settings_loaded=True))
        records.extend(effective_disaster_vehicle_records(dict(settings)))
    else:
        records.extend(vehicle_admin_records())
        records.extend(load_disaster_vehicle_records(artifacts_dir))
    names: dict[str, str] = {}
    for record in records:
        label = str(record.get("label") or "").strip()
        ppe_name = str(record.get("ppe_name") or "").strip()
        if label and ppe_name:
            names[label] = ppe_name
    return names


def _daily_vehicle_mileage_record_time(record: Mapping[str, object]) -> datetime:
    record_date = parse_case_date(str(record.get("record_end_date") or ""))
    record_time = normalize_hhmm(str(record.get("record_end_time") or ""))
    if record_date is not None:
        if len(record_time) == 4:
            try:
                return record_date.replace(hour=int(record_time[:2]), minute=int(record_time[2:]))
            except ValueError:
                pass
        return record_date
    try:
        return datetime.fromisoformat(str(record.get("last_success_at") or "").strip()).replace(tzinfo=None)
    except (TypeError, ValueError):
        return datetime.min


def _last_vehicle_mileage_records(
    limit: int = 300,
    nas_settings: Mapping[str, object] | None = None,
    before: datetime | None = None,
) -> dict[str, tuple[str, datetime]]:
    records = _stored_last_vehicle_mileage_records(limit, before)
    remote_history = normalize_vehicle_mileage_hint_history((nas_settings or {}).get("vehicle_mileage_history"))
    if has_request_context():
        g.vehicle_mileage_reference_history = remote_history
    for vehicle, rows in remote_history.items():
        for row in rows:
            occurred_at = datetime.strptime(row["time"], "%Y%m%d%H%M")
            if before is not None and occurred_at >= before:
                continue
            existing = records.get(vehicle)
            if existing is None or occurred_at >= existing[1]:
                records[vehicle] = (row["mileage"], occurred_at)
            break
    snapshot = effective_daily_vehicle_mileage_snapshot(nas_settings)
    mileage_system_names = configured_vehicle_mileage_system_names(nas_settings)
    for snapshot_record in snapshot.get("vehicles") or []:
        if not isinstance(snapshot_record, Mapping):
            continue
        ppe_name = str(snapshot_record.get("ppe_name") or "").strip()
        for label in snapshot_record.get("labels") or []:
            if ppe_name and str(label or "").strip():
                mileage_system_names.setdefault(str(label).strip(), ppe_name)
    for vehicle, ppe_name in mileage_system_names.items():
        snapshot_record = vehicle_mileage_snapshot_record(snapshot, ppe_name)
        if not isinstance(snapshot_record, Mapping):
            continue
        mileage = str(snapshot_record.get("mileage") or "").strip()
        occurred_at = _daily_vehicle_mileage_record_time(snapshot_record)
        if before is not None and occurred_at >= before:
            continue
        if not mileage:
            continue
        existing = records.get(vehicle)
        if existing is None or occurred_at >= existing[1]:
            records[vehicle] = (mileage, occurred_at)
    return records


def last_vehicle_mileages(
    limit: int = 300,
    nas_settings: Mapping[str, object] | None = None,
    before: datetime | None = None,
) -> dict[str, str]:
    records = _last_vehicle_mileage_records(limit, nas_settings, before)
    if has_request_context() and before is None:
        g.vehicle_mileage_display_records = records
    return {vehicle: mileage for vehicle, (mileage, _occurred_at) in records.items()}


def normalize_vehicle_mileage_hint_history(value: object) -> dict[str, list[dict[str, str]]]:
    if not isinstance(value, Mapping):
        return {}
    history = {}
    for vehicle, rows in list(value.items())[:100]:
        if not isinstance(vehicle, str) or not vehicle.strip() or len(vehicle) > 64 or not isinstance(rows, list):
            continue
        valid, seen = [], set()
        for row in rows:
            if not isinstance(row, Mapping):
                continue
            stamp, mileage = str(row.get("time") or ""), str(row.get("mileage") or "")
            if (len(stamp) != 12 or not stamp.isascii() or not stamp.isdigit()
                    or not mileage.isascii() or not mileage.isdigit() or len(mileage) > 12):
                continue
            try:
                datetime.strptime(stamp, "%Y%m%d%H%M")
            except ValueError:
                continue
            identity = (stamp, mileage)
            if identity not in seen:
                seen.add(identity)
                valid.append({"time": stamp, "mileage": mileage})
        if valid:
            history[vehicle.strip()] = sorted(valid, key=lambda row: row["time"], reverse=True)[:300]
    return history


def _stored_vehicle_mileage_hint_history() -> dict[str, list[dict[str, str]]]:
    history: dict[str, list[dict[str, str]]] = {}
    for payload in _vehicle_mileage_history_payloads():
        if not isinstance(payload, dict) or not isinstance(payload.get("task"), dict):
            continue
        occurred_at = _last_vehicle_mileage_sort_key(payload)[0]
        for entry in _confirmed_vehicle_mileage_entries(payload):
            vehicle = str(entry.get("vehicle") or "").strip()
            mileage = str(entry.get("mileage") or "").strip()
            if vehicle and mileage.isdigit():
                history.setdefault(vehicle, []).append({
                    "time": occurred_at.strftime("%Y%m%d%H%M"), "mileage": mileage,
                })
    return normalize_vehicle_mileage_hint_history(history)


def vehicle_mileage_hint_history() -> dict[str, list[dict[str, str]]]:
    history = _stored_vehicle_mileage_hint_history()
    records = getattr(g, "vehicle_mileage_display_records", None) if has_request_context() else None
    if records is None:
        records = _last_vehicle_mileage_records()
    remote_history = getattr(g, "vehicle_mileage_reference_history", {}) if has_request_context() else {}
    for vehicle, rows in remote_history.items():
        remote_times = {row["time"] for row in rows}
        history[vehicle] = rows + [row for row in history.get(vehicle, []) if row["time"] not in remote_times]
    for vehicle, (mileage, occurred_at) in records.items():
        history.setdefault(vehicle, []).append({
            "time": occurred_at.strftime("%Y%m%d%H%M"), "mileage": mileage,
        })
    return normalize_vehicle_mileage_hint_history(history)


def last_vehicle_mileage_times() -> dict[str, str]:
    records = getattr(g, "vehicle_mileage_display_records", None) if has_request_context() else None
    if records is None:
        records = _last_vehicle_mileage_records()
    return {vehicle: occurred_at.strftime("%Y%m%d%H%M")
            for vehicle, (_mileage, occurred_at) in records.items()}


MAX_VEHICLE_MILEAGE_CHANGE_KM = 300


def validate_vehicle_mileage_change(
    vehicle_entries: Sequence[object],
    labels: Sequence[str],
    *,
    previous_mileages: Mapping[str, object] | None = None,
    case_datetime: datetime | None = None,
) -> list[str]:
    errors: list[str] = []
    for index, entry in enumerate(vehicle_entries):
        occurred_at = case_datetime
        if occurred_at is None and getattr(entry, "case_date", "") and getattr(entry, "case_time", ""):
            occurred_at = _last_vehicle_mileage_sort_key({"task": {
                "case_date": entry.case_date, "case_time": entry.case_time,
            }})[0]
        references = previous_mileages if previous_mileages is not None else last_vehicle_mileages(before=occurred_at)
        vehicle = str(getattr(entry, "vehicle", "") or "").strip()
        mileage = str(getattr(entry, "mileage", "") or "").strip()
        previous_mileage = str(references.get(vehicle) or "").strip()
        if not vehicle or not re.fullmatch(r"\d+", mileage) or not re.fullmatch(r"\d+", previous_mileage):
            continue
        label = str(labels[index] if index < len(labels) else "").strip()
        current_value = int(mileage)
        previous_value = int(previous_mileage)
        field_label = f"{label}里程" if label else "里程"
        if current_value < previous_value:
            errors.append(f"{field_label}不能小於上次登打的里程（{previous_value}）")
        elif current_value - previous_value > MAX_VEHICLE_MILEAGE_CHANGE_KM:
            errors.append(
                f"{field_label}與上次登打相差不可超過 {MAX_VEHICLE_MILEAGE_CHANGE_KM} 公里（上次 {previous_value}）"
            )
    return errors


def _positive_quantity(value: object) -> bool:
    try:
        return int(value) > 0
    except (TypeError, ValueError):
        return False


def site_short_name(site: dict) -> str:
    key = str(site.get("key") or "")
    return SITE_SHORT_NAMES.get(key, str(site.get("name") or "站台"))


def display_case_title(case: dict) -> str:
    category = str(case.get("category") or "緊急救護").strip()
    return f"{category} - {display_case_address(case) or '未填地址'}"


def display_case_address(case: dict) -> str:
    direct = clean_case_address(str(case.get("address") or case.get("case_address") or ""))
    if direct:
        return direct
    description = str(case.get("description") or "")
    for marker in ("地點:", "地點："):
        if marker in description:
            return clean_case_address(description.split(marker, 1)[1])
    return ""


def task_datetime_display(task: dict, date_key: str, time_key: str) -> str:
    date_text = short_date(task.get(date_key) or task.get("case_date") or "")
    hhmm = normalize_hhmm(str(task.get(time_key) or ""))
    if date_text and hhmm:
        return f"{date_text} {hhmm}"
    return hhmm or date_text or "未填"


def case_time_range(case: dict) -> str:
    start_date = short_date(case.get("report_time") or case.get("case_date") or "")
    start_time = normalize_hhmm(str(case.get("case_time_hhmm") or _time_from_text(case.get("report_time"))))
    end_time = selected_return_time_input(case)
    start = f"{start_date} {start_time}".strip() if start_date or start_time else "未填"
    if not end_time:
        return start
    end_date = short_date(case.get("return_time") or "") or start_date
    end = f"{end_date} {end_time}".strip() if end_date or end_time else ""
    return f"{start} - {end}" if end else start


def selected_return_time_input(case: dict) -> str:
    if placeholder_return_datetime(case.get("return_time")):
        return ""
    return normalize_hhmm(str(case.get("return_time_hhmm") or _time_from_text(case.get("return_time"))))


def selected_case_address(case: dict) -> str:
    return display_case_address(case)


def selected_case_date_input(case: dict) -> str:
    return date_input_value(case.get("case_date") or case.get("report_time") or "")


def selected_return_date_input(case: dict) -> str:
    explicit_date = date_input_value(case.get("return_date") or "")
    if explicit_date:
        return explicit_date
    if not selected_return_time_input(case):
        return ""
    return date_input_value(case.get("return_time") or case.get("case_date") or case.get("report_time") or "")


def date_input_value(value: object) -> str:
    parsed = parse_datetime_text(value) or parse_case_date(str(value or ""))
    return parsed.strftime("%Y/%m/%d") if parsed else ""


def short_date(value: object) -> str:
    parsed = parse_datetime_text(value) or parse_case_date(str(value or ""))
    return parsed.strftime("%m/%d") if parsed else ""


def parse_datetime_text(value: object) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    for fmt in ("%Y/%m/%d %H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y/%m/%d", "%Y-%m-%d"):
        try:
            return datetime.strptime(text[:19], fmt)
        except ValueError:
            continue
    return None


def _time_from_text(value: object) -> str:
    parsed = parse_datetime_text(value)
    return parsed.strftime("%H%M") if parsed else ""


def placeholder_return_datetime(value: object) -> bool:
    parsed = parse_datetime_text(value)
    return bool(parsed and parsed.year <= 1900 and parsed.month == 1 and parsed.day == 1)


def visible_events(events: list[dict], task: dict | None = None) -> list[dict]:
    important: list[dict] = []
    seen_sites: set[str] = set()
    active_site_keys = active_site_keys_for_task(task or {}) if task is not None else list(SITE_RUN_ORDER)
    active_site_key_set = set(active_site_keys)
    for event in reversed(events):
        status = str(event.get("status") or "")
        if status in {
            "created",
            "running",
            "queued_for_worker",
            "claimed_by_worker",
            "desktop_fast_running",
            "desktop_fast_completed",
            "desktop_fast_completed_with_errors",
        }:
            continue
        if status in {"local_pc_ready", "manual_captcha_required"}:
            continue
        site_key = event_site_key(event)
        if site_key not in active_site_key_set:
            continue
        if site_key in seen_sites:
            continue
        seen_sites.add(site_key)
        important.append(event)
        if len(important) >= len(active_site_keys):
            break
    return list(reversed(important))


def event_site_key(event: dict) -> str:
    status = str(event.get("status") or "")
    detail = str(event.get("detail") or "")
    action = str(event.get("action") or "")
    source_text = f"{status} {detail} {action}"
    if status.startswith("volunteer_assist") or "義消協勤" in source_text or "民力運用" in source_text or "民力系統" in source_text:
        return "volunteer_assist"
    if status.startswith("vehicle_mileage") or "車輛里程" in source_text:
        return "vehicle_mileage"
    if status.startswith("fuel_record") or "加油" in source_text or "油耗" in source_text:
        return "fuel_record"
    if status.startswith("consumables") or "一站通耗材" in source_text:
        return "consumables"
    if status.startswith("disinfection") or "緊急救護消毒" in source_text:
        return "disinfection"
    if status.startswith("duty_work_log") or "消防勤務工作紀錄" in source_text:
        return "duty_work_log"
    return status or detail[:24]


def event_detail_text(event: dict) -> str:
    status = str(event.get("status") or "")
    detail = str(event.get("detail") or "").strip()
    if status in {"completed_by_user"} or status.endswith("_saved"):
        return "已完成"
    if "failed" in status or "error" in status:
        return site_display_detail(
            {
                "key": event_site_key(event),
                "status": status,
                "detail": detail,
            },
            maximum=80,
        )
    if "captcha" in status or "ready" in status or "prefilled" in status:
        return "待確認"
    return detail[:80] or status_label(status)


def public_pc_task_action_event(action: str) -> dict:
    if action in {"建立任務", "建立救災任務"}:
        return {"status": "created", "detail": "救災任務已建立。" if action == "建立救災任務" else "任務已建立。"}
    if re.fullmatch(r"按下.+站登打", action):
        return {"status": "task_run_requested", "detail": "已送出登打啟動要求。"}
    return {}


def public_pc_event_for_action(payload: dict, action: str) -> dict:
    events = payload.get("events") if isinstance(payload.get("events"), list) else []
    action_event = public_pc_task_action_event(action)
    if action_event:
        timestamp = datetime.now().isoformat(timespec="seconds")
        if action_event["status"] == "created":
            created = next((item for item in events if isinstance(item, dict) and item.get("status") == "created"), {})
            timestamp = str(created.get("time") or payload.get("created_at") or timestamp)
        return {**action_event, "time": timestamp}
    event = dict(events[-1]) if events else {}
    site_key = event_site_key({"action": action})
    if site_key in SITE_STAGE_GROUPS:
        site = dict(dict(payload.get("site_statuses") or {}).get(site_key) or {})
        event = {
            "status": str(site.get("status") or "unknown"),
            "detail": str(site.get("detail") or action),
            "time": str(site.get("updated_at") or event.get("time") or ""),
            **{field: str(site.get(field) or "") for field in DIAGNOSTIC_FIELDS},
        }
        if "開始" in action or "重試" in action or "略過" in action:
            event["detail"] = action
            event["time"] = datetime.now().isoformat(timespec="seconds")
            if "略過" not in action:
                event["status"] = f"{site_key}_running"
    elif re.fullmatch(r".+站登打成功", action):
        event.update(status="desktop_fast_completed", detail="所有有效站別皆已完成。",
                     time=datetime.now().isoformat(timespec="seconds"))
    return event


def public_pc_report_display_events(report: dict, *, chronological: bool = False) -> list[dict]:
    cache = getattr(g, "_admin_public_pc_event_views", None) if has_request_context() else None
    if cache is None:
        events = _public_pc_report_display_events(report)
        return sorted(events, key=_public_pc_event_time) if chronological else events
    key = id(report)
    if key not in cache:
        # Retain the report so object IDs cannot be reused during this request.
        cache[key] = {"report": report, "events": _public_pc_report_display_events(report)}
    view = cache[key]
    if chronological and "chronological" not in view:
        view["chronological"] = sorted(view["events"], key=_public_pc_event_time)
    return [dict(event) for event in view["chronological" if chronological else "events"]]


def _public_pc_report_display_events(report: dict) -> list[dict]:
    events = [dict(event) for event in report.get("events") or [] if isinstance(event, dict)]
    for event in events:
        if event.get("failure_stage") == "階段未判定":
            event["failure_stage"] = ""
    history: list[dict] = []
    for event in sorted(events, key=_public_pc_event_time):
        status = str(event.get("status") or "")
        site_key = next((key for key in SITE_STAGE_DEFINITIONS if status.startswith(key + "_")), "")
        if site_key:
            stage = browser_failure_stage_from_events(
                site_key, status, str(event.get("detail") or ""), history,
                vehicle_key=str(event.get("vehicle_key") or ""),
            )
            if stage or site_diagnostic({"key": site_key, "status": status, "detail": str(event.get("detail") or "")}).get("exception_type") in BROWSER_STAGE_CATEGORIES:
                event["failure_stage"] = stage
                snapshots = event.get("failure_sites")
                if isinstance(snapshots, Mapping) and isinstance(snapshots.get(site_key), Mapping):
                    event["failure_sites"] = dict(snapshots)
                    event["failure_sites"][site_key] = dict(snapshots[site_key], failure_stage=stage)
        history.append(event)
    candidates = [event for event in events if str(event.get("event_id") or "").startswith("retry-status:")
                  and event.get("status") == "failed" and event.get("failure_sites") == {}
                  and not any(event.get(field) for field in DIAGNOSTIC_FIELDS)]
    task_id = str(report.get("task_id") or "").strip()
    if not candidates or not task_id:
        return events
    try:
        payload = _admin_render_task_snapshot(task_id)
    except (OSError, ValueError):
        return events
    if not isinstance(payload, Mapping) or not public_pc_report_retry_task(payload):
        return events
    for event in candidates:
        site_key = event_site_key({"action": event.get("action")})
        if site_key not in VALID_SITE_KEYS or event.get("action") != f"公務電腦回報{site_display_name(site_key)}":
            continue
        event_time = _public_pc_event_time(event)
        if event_time == datetime.min:
            continue
        # Legacy retry events lost their single-site status. Only restore a success
        # with one contemporaneous original site event and no recorded failure snapshot.
        sources = [source for source in payload.get("events") or [] if isinstance(source, dict)
                   and str(source.get("status") or "").startswith(site_key + "_")
                   and 0 <= (event_time - _public_pc_event_time(source)).total_seconds() <= 2]
        if sources:
            latest_time = max(_public_pc_event_time(source) for source in sources)
            sources = [source for source in sources if _public_pc_event_time(source) == latest_time]
        if len(sources) != 1 or not site_is_complete(sources[0].get("status")):
            continue
        event.update(status=sources[0]["status"], detail=str(sources[0].get("detail") or ""))
    return events


def task_failure_stage_view(payload: dict) -> dict:
    view = dict(payload)
    statuses = dict(payload.get("site_statuses") or {})
    events = public_pc_report_display_events(payload, chronological=True)
    for key, site in statuses.items():
        if not isinstance(site, Mapping) or site_diagnostic(dict(site)).get("exception_type") not in BROWSER_STAGE_CATEGORIES:
            continue
        stage = UNKNOWN_FAILURE_STAGE
        for event in reversed(events):
            status = str(event.get("status") or "")
            if status.startswith(key + "_"):
                if status == site.get("status"):
                    stage = str(event.get("failure_stage") or UNKNOWN_FAILURE_STAGE)
                break
        statuses[key] = dict(site, failure_stage=stage)
    view["site_statuses"] = statuses
    return view


def _entry_elapsed_seconds(start: datetime | None, end: datetime | None) -> int | None:
    if start is None or end is None or end < start:
        return None
    return int((end - start).total_seconds() + 0.5)


def task_entry_timing(report: Mapping[str, object]) -> dict:
    """Pair each station's attempts and the task's overall execution window."""
    attempts = {key: [] for key in SITE_RUN_ORDER}
    seconds: dict[str, int | None] = dict.fromkeys(SITE_RUN_ORDER)
    timing = {"sites": attempts, "total_seconds": None, "latest_success": seconds}
    site_statuses = report.get("site_statuses")
    if not isinstance(site_statuses, Mapping):
        return timing
    starts: dict[str, datetime | None] = {}
    latest_times: dict[str, datetime] = {}
    results: dict[str, tuple[datetime | None, str, str]] = {}
    vehicle_saves: dict[str, dict[str, datetime]] = {}
    task = report.get("task") if isinstance(report.get("task"), Mapping) else {}
    entries = task.get("vehicle_entries")
    entries = entries if isinstance(entries, list) else []
    vehicle_labels = {
        key: {str(entry.get("vehicle") or f"{index}車")
              for index, entry in enumerate(entries, 1)
              if isinstance(entry, Mapping) and (key != "fuel_record"
                  or (isinstance(entry.get("fuel_record"), Mapping)
                      and form_flag_enabled(entry["fuel_record"].get("enabled"))))}
        for key in ("vehicle_mileage", "fuel_record", "consumables", "disinfection")
    } if len(entries) > 1 else {}
    task_started_at = task_ended_at = task_boundary_at = last_site_result_at = None

    def event_time(event: Mapping[str, object]) -> datetime | None:
        try:
            value = datetime.fromisoformat(str(event.get("time") or "").strip().replace("Z", "+00:00"))
            # Legacy Worker/Desktop timestamps are local Taiwan time.
            if value.tzinfo is None:
                value = value.replace(tzinfo=timezone(timedelta(hours=8)))
            return value.astimezone(timezone.utc)
        except (ValueError, OverflowError):
            return None

    for event in public_pc_report_display_events(report):
        status = str(event.get("status") or "")
        action = str(event.get("action") or "")
        detail = str(event.get("detail") or "")
        event_id = str(event.get("event_id") or "")
        if (action in {PUBLIC_PC_LEGACY_RECONCILE_ACTION, PUBLIC_PC_SUCCESS_RECONCILE_ACTION}
                or event_id.startswith(("retry-reconcile:", "success-reconcile:"))):
            continue
        timestamp = event_time(event)
        if status == "desktop_fast_running" and (
            "登打已啟動" in detail or detail.startswith(("本機快速執行已啟動", "本機快速執行中："))
        ):
            if timestamp is not None:
                task_started_at = min(task_started_at, timestamp) if task_started_at else timestamp
                if task_boundary_at is None or timestamp > task_boundary_at:
                    task_boundary_at = timestamp
                    task_ended_at = None
        elif status in {"desktop_fast_completed", "desktop_fast_completed_with_errors", "site_run_completed", "cancelled"}:
            if timestamp is not None and task_boundary_at is not None and timestamp >= task_boundary_at:
                task_ended_at = max(task_ended_at, timestamp) if task_ended_at else timestamp
            if status in {"desktop_fast_completed_with_errors", "cancelled"}:
                for key in tuple(starts):
                    if timestamp is not None and starts[key] is not None and timestamp >= starts[key]:
                        attempts[key][-1]["outcome"] = "unreported"
                        starts.pop(key)
                        seconds[key] = None
        elif (status in {"queued_for_worker", "claimed_by_worker"} and timestamp is not None
              and (task_boundary_at is None or timestamp > task_boundary_at)):
            task_boundary_at = timestamp
            if task_ended_at is not None and timestamp > task_ended_at:
                task_ended_at = None
        worker_start = status == "worker_running" and "公務電腦 worker 執行中：" in detail
        site_key = ("duty_work_log" if worker_start else
                    next((key for key in SITE_RUN_ORDER if status.startswith(key + "_")), ""))
        if site_key not in attempts:
            continue
        vehicle = str(event.get("vehicle_key") or "")
        if vehicle:
            if (site_key in starts and vehicle in vehicle_labels.get(site_key, ()) and timestamp is not None
                    and starts[site_key] is not None and timestamp >= starts[site_key]):
                saves = vehicle_saves[site_key]
                if status == f"{site_key}_saved":
                    saves[vehicle] = min(saves.get(vehicle, timestamp), timestamp)
                elif status_class(status) in {"failed", "waiting"}:
                    saves.pop(vehicle, None)
            continue
        # Delayed outbox events must not replace a newer attempt's lifecycle.
        if timestamp is not None:
            if site_key in latest_times and timestamp < latest_times[site_key]:
                continue
            latest_times[site_key] = timestamp
        aggregate_detail = re.sub(r"^登入帳號\s*[：:][^。\r\n]*。\s*", "", detail, count=1)
        for title in (site_display_name(site_key), SITE_SHORT_NAMES.get(site_key, "")):
            aggregate_detail = aggregate_detail.removeprefix(f"{title}: ")
        parts = [part.strip() for part in aggregate_detail.split(" | ") if part.strip()]
        # Old NAS retry reports dropped vehicle_key. A multi-car terminal must
        # explicitly cover every target; a partial or truncated report is unknown.
        labels = vehicle_labels.get(site_key)
        if (labels is not None and "vehicle_key" not in event and event_id.startswith("retry-status:")
                and (status == f"{site_key}_saved" or status_class(status) in {"failed", "waiting"})):
            if not labels or sorted(part.split(": ", 1)[0] for part in parts) != sorted(labels):
                seconds[site_key] = None
                continue
        # A Desktop progress report can contain another vehicle's failed status.
        if " 階段：" in action:
            continue
        skipped = "略過" in action or (bool(parts) and all(
            "已完成，略過" in part or part.rstrip(" .。").endswith(": skipped")
            or "NAS 已顯示此站完成，略過重試" in part for part in parts
        ))
        if skipped:
            if site_key in starts:
                starts.pop(site_key)
                attempts[site_key].pop()
            continue
        if status == f"{site_key}_running" or worker_start:
            explicit_start = (worker_start or "開始" in action or "重試" in action
                              or "公務電腦 worker 執行" in detail
                              or (site_key == "fuel_record" and _public_pc_worker_startup(site_key, detail))
                              or (site_key == "volunteer_assist" and bool(re.fullmatch(
                                  r"(?:登入帳號\s*[：:][^。\r\n]*。\s*)?公務電腦\s+worker\s+民力系統\s*[：:]\s*"
                                  r"準備登入民力運用管理系統", aggregate_detail))))
            progress_stage = (civilpower_stage_from_detail(detail) if site_key == "volunteer_assist"
                              else site_stage_from_detail(site_key, detail))
            if site_key not in starts and not explicit_start and progress_stage:
                continue
            if site_key in starts:
                if not explicit_start or starts[site_key] == timestamp:
                    continue
                attempts[site_key][-1]["outcome"] = "unreported"
            starts[site_key] = timestamp
            attempts[site_key].append({"seconds": None, "outcome": "running"})
            vehicle_saves[site_key] = {}
            continue

        if status == f"{site_key}_saved":
            outcome = "saved"
        elif status_class(status) == "failed":
            outcome = "failed"
        elif status_class(status) == "waiting" or site_waits_for_confirmation(status):
            outcome = "waiting"
        else:
            continue
        result = (timestamp, detail, outcome)
        if site_key not in starts and results.get(site_key) == result:
            continue
        results[site_key] = result
        duration = None
        if site_key in starts:
            finish = timestamp
            saves = vehicle_saves[site_key]
            if outcome == "saved" and labels and saves.keys() == labels and timestamp is not None:
                # Each vehicle already confirmed the save before the aggregate report.
                finish = min(timestamp, max(saves.values()))
            duration = _entry_elapsed_seconds(starts.pop(site_key), finish)
            attempts[site_key][-1].update(seconds=duration, outcome=outcome)
            if duration is not None and timestamp is not None:
                last_site_result_at = max(last_site_result_at, timestamp) if last_site_result_at else timestamp
        elif not attempts[site_key]:
            # A result alone establishes no later attempt boundary.
            attempts[site_key].append({"seconds": None, "outcome": outcome})
        seconds[site_key] = duration if outcome == "saved" else None

    for key, site in site_statuses.items():
        if key in starts and isinstance(site, Mapping) and status_class(site.get("status")) != "running":
            attempts[key][-1]["outcome"] = "unreported"
        if key in seconds and (key in starts or not isinstance(site, Mapping) or site.get("status") != f"{key}_saved"):
            seconds[key] = None
    if task_ended_at is not None:
        # A site's result can arrive just after the overall completion event.
        task_ended_at = max(task_ended_at, last_site_result_at) if last_site_result_at else task_ended_at
        timing["total_seconds"] = _entry_elapsed_seconds(task_started_at, task_ended_at)
    return timing


def task_site_completion_seconds(report: Mapping[str, object]) -> dict[str, int | None]:
    return task_entry_timing(report)["latest_success"]


def public_pc_site_failure_history(report: dict, site_key: str) -> list[dict]:
    """Read failure attempts independently of the site's current success state."""
    site = dict((report.get("site_statuses") or {}).get(site_key) or {})
    rows: list[dict] = []
    seen: set[tuple[str, str]] = set()
    seen_ids: set[str] = set()
    started_since_failure = False
    events = public_pc_report_display_events(report, chronological=True)

    def add(source: dict, timestamp: str, *, legacy: bool = False) -> None:
        source = {**source, "key": site_key}
        diagnostic = site_diagnostic(source)
        stage = site_active_stage_summary({site_key: source}, site_key)
        stage_text = stage.get("detail") or diagnostic.get("failure_stage") or ""
        if site_is_complete(source.get("status")):
            stage_text = diagnostic.get("failure_stage") or ""
        rows.append({
            "number": None if legacy else len(rows) + 1,
            "time": timestamp, "diagnostic": diagnostic,
            "stage": stage_text, "current": False,
            "failure_screenshots": [dict(image) for image in source.get("failure_screenshots") or []
                                    if isinstance(image, dict) and image.get("url")],
            "failure_screenshot_error": str(source.get("failure_screenshot_error") or ""),
        })

    for event in events:
        action = str(event.get("action") or "")
        if action == PUBLIC_PC_LEGACY_RECONCILE_ACTION or str(event.get("event_id") or "").startswith("retry-reconcile:"):
            continue
        if action.startswith(("按下", "重試", "重新送出")) or " 階段：" in action or "略過" in action:
            continue
        reported_site = event_site_key({"action": action, "status": event.get("status")})
        if reported_site == site_key and status_class(event.get("status")) == "running":
            started_since_failure = True
        if action.startswith("單站登打失敗") and rows and not started_since_failure:
            continue
        snapshots = event.get("failure_sites")
        source = snapshots.get(site_key) if isinstance(snapshots, dict) else None
        if not isinstance(source, dict):
            if reported_site != site_key:
                continue
            if status_class(event.get("status")) != "failed":
                continue
            source = event
        if status_class(source.get("status")) != "failed":
            continue
        timestamp = str(source.get("updated_at") or event.get("time") or "")
        identity = (timestamp, str(source.get("status") or ""))
        event_id = str(event.get("event_id") or "")
        if (event_id and event_id in seen_ids) or (timestamp and identity in seen):
            continue
        seen.add(identity)
        if event_id:
            seen_ids.add(event_id)
        add(source, timestamp)
        started_since_failure = False

    current_class = status_class(site.get("status"))
    current_failure = current_class == "failed"
    diagnostic = site_diagnostic(site)
    if not rows and (current_failure or (current_class == "complete" and diagnostic.get("failure_reason"))):
        add(site, str(site.get("updated_at") or ""), legacy=not current_failure)
    if rows and current_failure:
        rows[-1]["current"] = True
    if current_class == "waiting" and diagnostic.get("failure_reason"):
        add(site, str(site.get("updated_at") or ""), legacy=True)
        rows[-1].update(current=True, label="目前待確認")

    # Older reports kept attachments only on the latest site snapshot. Match only
    # the next failure in the same run; naive report times are Taiwan time.
    def evidence_time(value: object) -> datetime | None:
        try:
            parsed = datetime.fromisoformat(str(value or "").replace("Z", "+00:00"))
        except ValueError:
            return None
        local_zone = timezone(timedelta(hours=8))
        return parsed.replace(tzinfo=local_zone) if parsed.tzinfo is None else parsed.astimezone(local_zone)

    known_urls = {image["url"] for row in rows for image in row["failure_screenshots"]}
    images = [image for image in site.get("failure_screenshots") or []
              if isinstance(image, dict) and image.get("url") and image["url"] not in known_urls]
    boundaries = []
    for event in events:
        action = str(event.get("action") or "")
        if action.startswith(("按下", "重試", "重新送出")) or " 階段：" in action:
            continue
        if event_site_key(event) == site_key and status_class(event.get("status")) in {"running", "complete"}:
            boundary = evidence_time(event.get("time") or event.get("updated_at"))
            if boundary is not None:
                boundaries.append(boundary)
    unmatched_images = []
    for image in images:
        captured = evidence_time(image.get("captured_at"))
        candidates = []
        if captured is not None:
            for row in rows:
                failed = evidence_time(row["time"])
                if row["number"] is not None and failed is not None and captured <= failed:
                    if any(captured < boundary <= failed for boundary in boundaries):
                        break
                    candidates.append(row)
                    break
        if len(candidates) == 1:
            candidates[0]["failure_screenshots"].append(dict(image))
        else:
            unmatched_images.append(image)
    capture_error = str(site.get("failure_screenshot_error") or "")
    if any(row["failure_screenshot_error"] == capture_error for row in rows):
        capture_error = ""
    if unmatched_images or capture_error:
        add({"failure_screenshots": unmatched_images, "failure_screenshot_error": capture_error}, "", legacy=True)
    return rows


def _public_pc_worker_startup(site_key: str, detail: str) -> bool:
    startup_names = {"vehicle_mileage": "執行車輛里程", "consumables": "執行耗材",
                     "disinfection": "執行消毒紀錄", "fuel_record": "登打加油紀錄"}
    startup_name = startup_names.get(site_key)
    if not startup_name:
        return False
    body = detail.removeprefix(f"{site_display_name(site_key)}: ")
    body = re.sub(r"^登入帳號\s*[：:][^。\r\n]*。\s*", "", body, count=1)
    return bool(re.fullmatch(rf"公務電腦\s+worker\s+{startup_name}[：:]\s*[\w.-]+", body)) and (
        site_key != "fuel_record" or not site_stage_from_detail(site_key, body))


def _public_pc_event_lifecycle(site_key: str, status: str, action: str, detail: str) -> tuple[str, str, str]:
    for site in SITE_DEFINITIONS:
        if site_key and site_key != site.key:
            continue
        body = detail.removeprefix(f"{site.name}: ")
        body = re.sub(r"^登入帳號\s*[：:][^。\r\n]*。\s*", "", body, count=1)
        report_actions = {"更新", "執行中", "公務電腦回報任務狀態", f"公務電腦回報{site.name}"}
        if (status in {f"{site.key}_running", "manual_captcha_required"}
                and action in report_actions
                and _public_pc_worker_startup(site.key, detail)):
            return site.key, "準備登打", "執行中"
        if (status in {"manual_confirmation_required", "manual_captcha_required", "queued_for_worker"}
                and action == f"後台重新送出{site.name}"
                and detail == f"後台重新送出{site.name}，已排入公務電腦處理。"):
            return site.key, "排隊等候", "等候執行"
        if status == f"{site.key}_needs_update" and body == "任務內容已修改，請更新此站。":
            return site.key, "內容已修改", "待重新登打"
        recovery_messages = {
            f"{site.name} Chrome 工作階段失效，正在自動重啟瀏覽器並重試。",
            f"{site.name} 網頁工作階段失效，自動重啟瀏覽器後重試",
        }
        if (status == f"{site.key}_running" and body in recovery_messages
                and (action in report_actions or action == body)):
            return site.key, "重啟瀏覽器", "重試中"
    return site_key, "", ""


def public_pc_event_rows(report: dict) -> list[dict]:
    rows = []
    task_stages = {
        "created": ("建立任務", "已建立"),
        "ems_case_closed_confirmed": ("建立任務", "已確認結案"),
        "queued_for_worker": ("排隊領取", "等候執行"),
        "claimed_by_worker": ("排隊領取", "已領取"),
        "task_run_requested": ("啟動執行", "已送出"),
        "desktop_fast_running": ("啟動執行", "執行中"),
        "worker_running": ("啟動執行", "執行中"),
    }
    events = public_pc_report_display_events(report)
    has_worker_queue = bool(worker_queue_state(report).get("queued_at")) or any(
        event.get("status") == "queued_for_worker" for event in events)
    folders = report.get("record_folders") or confirmed_record_folders(report)
    folder_row = None
    folder_row_added = False
    if folders:
        if public_pc_report_service_type(report) == "ems":
            folders = folders[:1]
        folder_row = {"time": "", "action": "任務｜資料夾｜已建立", "detail": "",
                      "stage_group": "資料夾", "folder_paths": folders}
    for raw in events:
        if not isinstance(raw, dict):
            continue
        event = dict(raw)
        site_name, separator, preparation_detail = str(event.get("detail") or "").partition(": ")
        if (has_worker_queue and event.get("status") in {"local_pc_ready", "manual_captcha_required"}
                and separator and site_name in {site.name for site in SITE_DEFINITIONS}
                and preparation_detail.startswith((
                    "已建立本機電腦操作任務，第一版不自動送出。",
                    "此站有驗證碼；本機電腦瀏覽器開啟後請人工登入並登打",
                ))):
            event.update(action="排隊前準備", detail=f"{site_name}：舊版排隊前提示；實際結果以後續 Worker 回報為準。")
            rows.append(event)
            continue
        action = str(event.get("action") or "更新")
        status = str(event.get("status") or "")
        detail = str(event.get("detail") or "")
        action_event = public_pc_task_action_event(action)
        if action_event:
            # Older reports borrowed the previous folder/confirmation event.
            status, detail = action_event["status"], action_event["detail"]
        elif folder_row is not None and status_class(status) != "failed" and (
            action == "已建立的資料夾" or status == "disaster_record_folder_ready"
            or detail.startswith("record folders ready: ")
        ):
            if not folder_row_added:
                folder_row["time"] = str(event.get("time") or "")
                rows.append(folder_row)
                folder_row_added = True
            continue
        # Classify history from the event itself, never from the site's latest state.
        site_key = event_site_key({"action": action})
        if site_key not in SITE_STAGE_GROUPS:
            site_key = next((key for key in SITE_STAGE_GROUPS if status.startswith(key + "_")), "")
        lifecycle_group = lifecycle_state = ""
        if not any(event.get(field) for field in DIAGNOSTIC_FIELDS):
            site_key, lifecycle_group, lifecycle_state = _public_pc_event_lifecycle(site_key, status, action, detail)
        failure_site_statuses = None
        if site_key and status_class(status) == "failed":
            failure_sites = event.get("failure_sites")
            failure_site = failure_sites.get(site_key) if isinstance(failure_sites, Mapping) else None
            if isinstance(failure_site, Mapping):
                detail = str(failure_site.get("detail") or detail)
                failure_site_statuses = {site_key: failure_site}
        if site_key:
            groups = SITE_STAGE_GROUPS[site_key]
            if status == "desktop_fast_completed" and ("結果" in action or "成功" in action):
                status = f"{site_key}_saved"
                detail = f"{site_display_name(site_key)}登打完成。"
            stage = execution_stage_from_detail(site_key, detail) or (
                civilpower_stage_from_detail(detail) if site_key == "volunteer_assist"
                else site_stage_from_detail(site_key, detail)
            ) or str(event.get("failure_stage") or "")
            group = lifecycle_group or next((name for name, stages in groups if stage in stages), "")
            state_class = status_class(status)
            if state_class == "complete":
                group = groups[-1][0]
            elif "開始" in action:
                group = groups[0][0]
                state_class = "running"
            elif not group:
                diagnostic = site_diagnostic({"key": site_key, "status": status, "detail": detail})
                stage = str(diagnostic.get("failure_stage") or "")
                group = next((name for name, stages in groups if stage in stages), stage)
            state = lifecycle_state or {"complete": "已完成", "failed": "失敗", "waiting": "待確認", "running": "執行中"}.get(state_class, status_label(status))
            if "略過" in action:
                state = "略過（已完成）" if state_class == "complete" else "略過"
            event.update(action="｜".join(part for part in (SITE_SHORT_NAMES[site_key], group, state) if part), stage_group=group)
            if any(word in action for word in ("單站", "重試", "手動")) and action not in detail:
                detail = f"{action}。{detail}"
        elif status in task_stages:
            group, state = task_stages[status]
            event.update(action=f"任務｜{group}｜{state}", stage_group=group)
            if action not in {"更新", status_label(status)} and action not in detail:
                detail = f"{action}。{detail}"
        elif re.fullmatch(r".+站登打成功", action) and status == "desktop_fast_completed":
            detail = "所有有效站別皆已完成。"
        event["status"] = status
        event["detail"] = public_pc_event_display_detail(
            status,
            detail,
            failure_site_statuses,
            action=action,
        )
        rows.append(event)
    if folder_row is not None and not folder_row_added:
        rows.insert(0, folder_row)
    return rows


def public_pc_event_display_detail(
    status: str,
    detail: str,
    site_statuses: Mapping[str, object] | None = None,
    maximum: int = 160,
    action: str = "",
) -> str:
    raw_status = str(status or "")
    raw_detail = str(detail or "").strip()
    if "failed" in raw_status or "error" in raw_status:
        site_key = event_site_key({"status": raw_status, "detail": raw_detail, "action": action})
        source_site = (site_statuses or {}).get(site_key) if isinstance(site_statuses, Mapping) else {}
        site = dict(source_site) if isinstance(source_site, Mapping) else {}
        site.update({"key": site_key, "status": raw_status, "detail": raw_detail})
        return site_display_detail(site, maximum=maximum)
    text = " ".join(raw_detail.split())
    if len(text) > maximum:
        return f"{text[:max(maximum - 1, 0)].rstrip()}…"
    return text


def site_error_guidance(site_statuses: dict) -> list[dict[str, str]]:
    entries: list[dict[str, str]] = []
    for site_key in SITE_RUN_ORDER:
        site = dict(site_statuses.get(site_key) or {})
        status = str(site.get("status") or "")
        detail = str(site.get("detail") or "").strip()
        diagnostic = site_diagnostic(site)
        active_stage = site_active_stage_summary(site_statuses, site_key)
        current_class = status_class(status)
        site_name = SITE_SHORT_NAMES.get(site_key, site_key)

        if current_class == "failed":
            entries.append(
                {
                    "site_key": site_key,
                    "site_name": site_name,
                    "state": "失敗",
                    "stage": active_stage.get("detail") or diagnostic.get("failure_stage") or "",
                    "reason": diagnostic.get("failure_reason") or "程式回報此站未完成。",
                    "detail": site_display_detail(site),
                    "action": diagnostic.get("next_action") or site_next_action(site_key, status, detail),
                }
            )
            continue

        if current_class == "waiting":
            entries.append(
                {
                    "site_key": site_key,
                    "site_name": site_name,
                    "state": "待確認",
                    "stage": active_stage.get("detail") or diagnostic.get("failure_stage") or "儲存",
                    "reason": diagnostic.get("failure_reason") or "此站需要人工確認後才能視為完成。",
                    "detail": site_display_detail(site),
                    "action": diagnostic.get("next_action") or site_next_action(site_key, status, detail),
                }
            )
            continue
    return entries


def site_next_action(site_key: str, status: str, detail: str) -> str:
    text = f"{status} {detail}".lower()
    site_name = SITE_SHORT_NAMES.get(site_key, site_key)
    can_retry_here = request_is_local_host()
    if "captcha" in text or "驗證碼" in detail or "login" in text or "登入" in detail:
        if can_retry_here:
            return f"到公務電腦 Chrome 完成登入或驗證碼，再回本頁按「單獨登打」重試{site_name}。"
        return f"到公務電腦 Chrome 完成登入或驗證碼，再回本頁確認{site_name}狀態。"
    if "chrome" in text or "session" in text or "not reachable" in text:
        return "確認 worker Chrome 沒有卡住；必要時關閉殘留 Chrome、重啟 worker，再重新登打。"
    if "missing" in text or "not found" in text or "找不到" in detail or "無法按" in detail:
        return f"頁面按鈕或欄位與程式預期不同；先在公務電腦人工完成{site_name}，保留畫面後再回報修正。"
    if "ready" in text or "prefilled" in text or "待確認" in detail:
        return f"在公務電腦確認{site_name}資料無誤並手動儲存，完成後回本頁確認狀態。"
    if can_retry_here:
        return f"先查看公務電腦該站畫面與執行紀錄；修正後按「單獨登打」重試{site_name}。"
    return f"先查看公務電腦該站畫面與執行紀錄；修正後由 worker 或本機頁面重試{site_name}。"


def event_site_name(event: dict) -> str:
    status = str(event.get("status") or "")
    detail = str(event.get("detail") or "")
    action = str(event.get("action") or "")
    source_text = f"{status} {detail} {action}"
    if status.startswith("volunteer_assist") or "義消協勤" in source_text or "民力運用" in source_text or "民力系統" in source_text:
        return "民力系統"
    if status.startswith("vehicle_mileage") or "車輛里程" in source_text:
        return "里程"
    if status.startswith("fuel_record") or "加油" in source_text or "油耗" in source_text:
        return "加油"
    if status.startswith("consumables") or "一站通耗材" in source_text or "耗材" in source_text:
        return "耗材"
    if status.startswith("disinfection") or "緊急救護消毒" in source_text or "消毒" in source_text:
        return "消毒"
    if status.startswith("duty_work_log") or "消防勤務工作紀錄" in source_text or "工作紀錄" in source_text:
        return "工作"
    return "任務"


def event_datetime_label(value: object) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        return taipei_local_datetime(parsed).isoformat(sep=" ", timespec="seconds")
    except (ValueError, OverflowError):
        return raw


def update_release_datetime(version: object, fallback: object = "") -> str:
    value = str(version or "")
    original = "" if fallback is None else str(fallback)
    if not re.fullmatch(r"[0-9]{4}\.[0-9]{2}\.[0-9]{2}\.[0-9]{4}", value):
        return original
    try:
        return datetime.strptime(value, "%Y.%m.%d.%H%M").strftime("%Y/%m/%d %H:%M")
    except ValueError:
        return original


@app.context_processor
def template_helpers() -> dict:
    return {
        "update_release_datetime": update_release_datetime,
        "event_datetime_label": event_datetime_label,
        "task_entry_asset_version": package_version(),
        "last_vehicle_mileage_times": last_vehicle_mileage_times,
        "vehicle_mileage_hint_history": vehicle_mileage_hint_history,
        "case_time_range": case_time_range,
        "combined_mileage_site_status": combined_mileage_site_status,
        "display_case_title": display_case_title,
        "effective_task_status": effective_task_status,
        "event_detail_text": event_detail_text,
        "event_site_name": event_site_name,
        "selected_case_date_input": selected_case_date_input,
        "selected_case_address": selected_case_address,
        "selected_return_date_input": selected_return_date_input,
        "selected_return_time_input": selected_return_time_input,
        "patient_counts_from_summary": patient_counts_from_summary,
        "compact_login_account_summary": compact_login_account_summary,
        "task_site_login_accounts": task_site_login_accounts,
        "task_site_completion_seconds": task_site_completion_seconds,
        "task_entry_timing": task_entry_timing,
        "public_pc_event_display_detail": public_pc_event_display_detail,
        "public_pc_event_rows": public_pc_event_rows,
        "public_pc_site_failure_history": public_pc_site_failure_history,
        "recent_tasks_need_refresh": recent_tasks_need_refresh,
        "site_action_button_label": site_action_button_label,
        "site_diagnostic": site_diagnostic,
        "site_display_detail": site_display_detail,
        "site_waits_for_confirmation": site_waits_for_confirmation,
        "site_manual_complete_token": site_manual_complete_token,
        "mileage_overlap_confirmation_available": mileage_overlap_confirmation_available,
        "site_vehicle_candidate_rows": site_vehicle_candidate_rows,
        "site_vehicle_candidate_token": site_vehicle_candidate_token,
        "site_vehicle_reconciliation_ready_to_retry": site_vehicle_reconciliation_ready_to_retry,
        "task_vehicle_substitution_rows": task_vehicle_substitution_rows,
        "site_short_name": site_short_name,
        "site_error_guidance": site_error_guidance,
        "site_stage_rows": site_stage_rows,
        "site_stage_summary_rows": site_stage_summary_rows,
        "site_active_stage_summary": site_active_stage_summary,
        "civilpower_stage_summary_rows": civilpower_stage_summary_rows,
        "show_nas_home_button": show_nas_home_button,
        "show_public_pc_admin_button": show_public_pc_admin_button,
        "show_vehicle_settings_button": show_vehicle_settings_button,
        "sinposmart_fire_day_label": sinposmart_fire_day_label,
        "sinposmart_person_label": sinposmart_person_label,
        "sinposmart_record_type_label": sinposmart_record_type_label,
        "sinposmart_status_class": sinposmart_status_class,
        "sinposmart_status_label": sinposmart_status_label,
        "sinposmart_trigger_label": sinposmart_trigger_label,
        "show_task_entry_controls": show_task_entry_controls,
        "status_class": status_class,
        "status_label": status_label,
        "task_datetime_display": task_datetime_display,
        "task_has_waiting_confirmation": task_has_waiting_confirmation,
        "task_has_vehicle_reconciliation": task_has_vehicle_reconciliation,
        "task_has_failed_site": task_has_failed_site,
        "task_payload_is_active": task_payload_is_active,
        "task_payload_is_active_for_edit": task_payload_is_active_for_edit,
        "task_edit_is_locked": task_edit_is_locked,
        "task_completion_snapshot": task_completion_snapshot,
        "task_completion_label": task_completion_label,
        "task_progress_summary": task_progress_summary,
        "task_has_active_fuel_site": task_has_active_fuel_site,
        "task_has_fuel_record": task_has_fuel_record,
        "task_site_count_label": task_site_count_label,
        "task_run_button_label": task_run_button_label,
        "task_card_station_label": task_card_station_label,
        "task_detail_title": task_detail_title,
        "task_time_range": task_time_range,
        "task_site_display_pairs": task_site_display_pairs,
        "task_title": task_title,
        "task_vehicle_display_entries": task_vehicle_display_entries,
        "visible_events": visible_events,
    }


def show_public_pc_admin_button() -> bool:
    return not task_entry_console_request() and not request_is_local_host()


def show_nas_home_button() -> bool:
    return not task_entry_console_request() and not request_is_local_host()


def show_vehicle_settings_button() -> bool:
    return True


def show_task_entry_controls() -> bool:
    return task_entry_console_request() or request_is_local_host()


def should_auto_queue_task_on_create() -> bool:
    return (effective_task_execution_mode() == "worker_queue"
            and not request_is_local_host() and not task_entry_console_request())


def created_task_auto_start_mode() -> str:
    return "" if should_auto_queue_task_on_create() else effective_task_execution_mode()


def run_due_task_auto_starts() -> None:
    for payload in store.list_due_auto_starts():
        task_id = str(dict(payload.get("task") or {}).get("task_id") or "")
        try:
            if payload["auto_start"]["mode"] == "desktop_fast":
                desktop_runner.start_existing(task_id, auto_start=True)
            else:
                queued = store.queue_due_auto_start(task_id)
                if queued is not None:
                    report_public_pc_task_event(queued, "建立滿 10 分鐘，自動排隊登打")
        except FileNotFoundError:
            continue
        except Exception as exc:
            print(f"[task-auto-start] deferred task={task_id} error={type(exc).__name__}", flush=True)


def start_task_auto_start_scheduler() -> tuple[threading.Event, threading.Thread]:
    stop = threading.Event()

    def poll() -> None:
        next_diagnostic_cleanup = 0.0
        while not stop.wait(10):
            try:
                run_due_task_auto_starts()
            except Exception as exc:
                print(f"[task-auto-start] scan deferred error={type(exc).__name__}", flush=True)
            if auto_repair.enabled():
                try:
                    auto_repair.store_at(artifacts_dir).snapshot()
                except (OSError, sqlite3.Error):
                    app.logger.warning("Auto Repair storage unavailable")
            current = time.monotonic()
            if current >= next_diagnostic_cleanup:
                next_diagnostic_cleanup = current + 3600
                try:
                    sinposmart_store(create=False).cleanup_diagnostics()
                    cleanup_notice_credentials_commands()
                except Exception as exc:
                    print(f"[sinposmart-diagnostics] cleanup deferred error={type(exc).__name__}", flush=True)

    thread = threading.Thread(target=poll, name="task-auto-start", daemon=True)
    thread.start()
    return stop, thread


def queue_worker_on_create(task_id: str) -> None:
    if should_auto_queue_task_on_create():
        try:
            queue_task_for_worker(task_id)
        except WorkerClaimConflictError as exc:
            if exc.code != "record_folders_failed":
                raise


def queue_task_for_worker(task_id: str, run_site_key: str = "") -> None:
    store.queue_for_worker(task_id, run_site_key=run_site_key)


def write_selected_case_from_lookup(case_id: str) -> bool:
    lookup = read_case_lookup()
    selected = None
    for item in lookup.get("cases") or []:
        if str(item.get("case_id") or "") == case_id:
            selected = dict(item)
            break
    if selected is None:
        return False
    selected["address"] = display_case_address(selected)
    category_text = " ".join(
        str(selected.get(key) or "")
        for key in ("category", "case_type", "title", "summary_type")
    )
    if "災害搶救" in category_text or "其他-" in category_text:
        selected["summary_type"] = "災害搶救"
    elif "火災" in category_text:
        selected["summary_type"] = "火災"
    elif "救護" in category_text:
        selected["summary_type"] = "救護"

    output_dir = artifacts_dir / "cases"
    output_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "status": "case_imported",
        "detail": "已由查詢結果帶入案件資料與出勤人員。",
        "updated_at": lookup.get("updated_at", ""),
        "selected_case": selected,
    }
    if task_entry_console_request():
        g.selected_case_token = browser_case_selection_store().put(payload)
    else:
        (output_dir / "selected.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return True


def person_options_from_personnel(personnel: object) -> list[tuple[str, str]]:
    raw_people = personnel.split(",") if isinstance(personnel, str) else personnel or []
    people: list[str] = []
    seen: set[str] = set()
    for name in raw_people:
        person = str(name).strip()
        if person and person not in seen:
            people.append(person)
            seen.add(person)
    return [(name, name) for name in people]


def two_vehicle_option_available(case: dict) -> bool:
    if form_flag_enabled(case.get("two_vehicle")):
        return True
    if str(case.get("status") or "") != "case_imported":
        return False
    if len(person_options_from_personnel(case.get("personnel") or [])) <= 3:
        return False
    return selected_case_is_ambulance_case(case)


def selected_case_is_ambulance_case(case: dict) -> bool:
    text = " ".join(
        str(case.get(key) or "")
        for key in ("category", "case_type", "title", "description", "detail")
    )
    return "\u6551\u8b77" in text or "其他-打撈浮屍" in text


def browser_case_selection_store() -> BrowserCaseSelectionStore:
    return BrowserCaseSelectionStore(
        artifacts_dir / "cases" / "browser_selections.json",
        ttl_seconds=SELECTED_CASE_PENDING_MAX_AGE_SECONDS,
    )


def selected_case_values(payload: dict) -> dict:
    selected = dict(payload.get("selected_case") or {})
    people = person_options_from_personnel(selected.get("personnel") or [])
    if people:
        selected["person_options"] = people
    selected["status"] = payload.get("status", "")
    selected["detail"] = payload.get("detail", "")
    return selected if selected.get("case_id") or payload.get("selected_case") else {}


def read_selected_case() -> dict:
    path = artifacts_dir / "cases" / "selected.json"
    if not path.exists():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return selected_case_values(payload)


def selected_case_for_task_entry() -> tuple[dict, bool]:
    cookie = request.cookies.get(selected_case_cookie_name(), "")
    pending_import = bool(cookie) if task_entry_console_request() else cookie == "1"
    selected = pop_selected_case()
    return (selected if pending_import else {}), pending_import


def task_form_values(task: dict) -> dict:
    values = dict(task)
    values["address"] = clean_case_address(str(task.get("case_address") or ""))
    values["case_time_hhmm"] = str(task.get("case_time") or "")
    values["return_time_hhmm"] = str(task.get("return_time") or "")
    values["reason"] = str(task.get("case_reason") or "")
    people = person_options_from_personnel(task.get("personnel") or [])
    if people:
        values["person_options"] = people
    return values


def duty_item_reason_options() -> dict[str, list[str]]:
    return {
        "救護": CASE_REASON_OPTIONS,
        "火警": DISASTER_REASON_OPTIONS,
        "其他類災害": [],
    }


def task_vehicle_identifiers(task: dict) -> list[str]:
    raw_entries = task.get("vehicle_entries")
    entries = raw_entries if isinstance(raw_entries, list) and raw_entries else [task]
    vehicles: list[str] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        vehicle = str(entry.get("vehicle") or "").strip()
        if vehicle and vehicle not in vehicles:
            vehicles.append(vehicle)
    return vehicles


def case_entry_status_label(vehicles: list[str]) -> str:
    labels = []
    for vehicle in vehicles:
        suffix = vehicle.removeprefix("新坡")
        labels.append(f"{suffix}車已建立" if suffix.isdigit() else f"{vehicle}已建立")
    return "、".join(labels) or "已建立"


def case_entry_status_index(service_type: str = "ems") -> dict[str, list[str]]:
    normalized_service = "disaster" if str(service_type).strip().lower() == "disaster" else "ems"
    case_vehicles: dict[str, list[str]] = {}
    payloads = list(store.list_recent(limit=100000)) + list(public_pc_reports())
    for payload in payloads:
        task = payload.get("task") if isinstance(payload, dict) else None
        if not isinstance(task, dict):
            continue
        task_service = (
            "disaster"
            if str(task.get("service_type") or "ems").strip().lower() == "disaster"
            else "ems"
        )
        if task_service != normalized_service:
            continue
        case_id = str(task.get("case_id") or "").strip()
        if case_id:
            vehicles = case_vehicles.setdefault(case_id, [])
            for vehicle in task_vehicle_identifiers(task):
                if vehicle not in vehicles:
                    vehicles.append(vehicle)
            for substitution in task_vehicle_substitution_rows(payload):
                selected_vehicle = str(substitution.get("selected_vehicle") or "").strip()
                if selected_vehicle and selected_vehicle not in vehicles:
                    vehicles.append(selected_vehicle)
    return case_vehicles


def case_lookup_sort_key(case: dict) -> tuple[datetime, str]:
    date_value = case.get("case_date") or case.get("report_time") or ""
    parsed_date = parse_datetime_text(date_value) or parse_case_date(str(date_value))
    time_key = ""
    hour = str(case.get("case_time_h") or "").strip()
    minute = str(case.get("case_time_m") or "").strip()
    if hour.isdigit() and minute.isdigit():
        time_key = f"{int(hour):02d}{int(minute):02d}"
    if len(time_key) != 4:
        time_key = normalize_hhmm(str(case.get("case_time_hhmm") or ""))
    if len(time_key) != 4:
        time_key = _time_from_text(case.get("report_time"))
    case_datetime = parsed_date or datetime.min
    if len(time_key) == 4:
        try:
            case_datetime = case_datetime.replace(
                hour=int(time_key[:2]),
                minute=int(time_key[2:]),
                second=0,
                microsecond=0,
            )
        except ValueError:
            pass
    return case_datetime, str(case.get("case_id") or "")


def case_lookup_display_detail(detail: str) -> str:
    technical_detail = detail.lower()
    if any(marker in technical_detail for marker in (
        "timeout", "timed out", "案件查詢逾時：", "err_connection", "err_name_not_resolved",
    )):
        return "公務電腦目前無法連線消防勤務系統，案件查詢暫時無法完成，請稍後重試。"
    if any(marker in technical_detail for marker in (
        "stacktrace", "traceback", "chromedriver", "session info:", "message:",
    )):
        return "案件查詢失敗，請稍後重試。"
    return detail


def prepared_case_lookup(service_type: str = "ems") -> dict:
    case_lookup = read_case_lookup()
    lookup_request = read_case_lookup_request()
    raw_cases = case_lookup.get("cases") or []
    existing_cases = case_entry_status_index(service_type) if raw_cases else {}
    cases = []
    for case in raw_cases:
        if not isinstance(case, dict):
            continue
        case_id = str(case.get("case_id") or "").strip()
        vehicles = existing_cases.get(case_id)
        cases.append(
            {
                **case,
                "entry_status": "established" if case_id in existing_cases else "unestablished",
                "entry_status_label": case_entry_status_label(vehicles) if vehicles is not None else "尚未建立",
            }
        )
    cases.sort(key=case_lookup_sort_key, reverse=True)
    if _case_lookup_start_error:
        case_lookup["detail"] = case_lookup_display_detail(_case_lookup_start_error)
        case_lookup["is_running"] = False
        case_lookup["cases"] = cases
        case_lookup["case_count"] = len(cases)
        case_lookup["debug_artifacts"] = case_lookup_debug_artifacts()
        return case_lookup

    detail = str(case_lookup.get("detail") or "").strip()
    if detail:
        detail = detail.replace("緊急救護案件", "救護、火災案件")
        detail = detail.replace("前 24 小時的救護、火災案件，並預先讀取服勤人員", "24 小時內案件，並讀取出勤人員")
        detail = detail.replace("前 24 小時的緊急救護案件，並預先讀取服勤人員", "24 小時內案件，並讀取出勤人員")
        detail = detail.replace("筆24", "筆 24").replace("筆 24小時", "筆 24 小時")
        case_lookup["detail"] = detail
    if lookup_request.get("status") == "case_lookup_requested":
        lookup_range = str(lookup_request.get("lookup_range") or case_lookup.get("lookup_range") or "24h")
        range_label = case_lookup_range_label(lookup_range)
        if case_lookup_request_needs_local_thread(lookup_request) and not local_case_lookup_thread_is_running():
            case_lookup["detail"] = f"上一輪本機案件查詢已中斷，請重新查詢{range_label}案件。"
            case_lookup["is_running"] = False
            mark_case_lookup_request_failed(
                {
                    "request_id": str(lookup_request.get("request_id") or ""),
                    "detail": case_lookup["detail"],
                    "cases": [],
                }
            )
        elif case_lookup_request_is_stale(lookup_request):
            case_lookup["detail"] = f"案件查詢逾時，請確認公務電腦 Worker 是否啟動後再重新查詢{range_label}案件。"
            case_lookup["is_running"] = False
        else:
            case_lookup["detail"] = f"正在查詢{range_label}案件，請稍候。"
            case_lookup["is_running"] = True
    elif lookup_request.get("status") == "case_lookup_failed":
        case_lookup["detail"] = str(lookup_request.get("detail") or case_lookup.get("detail") or "案件查詢失敗，請重新查詢。")
        case_lookup["is_running"] = False
    elif not cases and (
        lookup_request.get("status") == "case_lookup_completed"
        or case_lookup.get("status") == "cases_loaded"
    ):
        lookup_range = str(case_lookup.get("lookup_range") or lookup_request.get("lookup_range") or "24h")
        range_label = case_lookup_range_label(lookup_range)
        case_lookup["empty_message"] = f"查詢完成，{range_label}沒有找到案件。"
    case_lookup["detail"] = case_lookup_display_detail(str(case_lookup.get("detail") or ""))
    case_lookup["cases"] = cases
    case_lookup["case_count"] = len(cases)
    case_lookup["debug_artifacts"] = case_lookup_debug_artifacts()
    return case_lookup


def validate_task_form(task_request, *, enforce_mileage_change_limit: bool = True) -> list[str]:
    errors: list[str] = []
    if not task_request.case_id.strip():
        errors.append("請先從上方案件按「帶入」")
        return errors
    if not task_request.case_date.strip():
        errors.append("請填寫案件日期")
    if not normalize_hhmm(task_request.case_time):
        errors.append("請填寫案件時間")
    if not task_request.case_address.strip():
        errors.append("請填寫案發地址")
    if task_request.summary_type not in DISASTER_REASON_OPTIONS_BY_TYPE:
        errors.append("請選擇案件類型")
    else:
        valid_reasons = DISASTER_REASON_OPTIONS_BY_TYPE[task_request.summary_type]
        if task_request.case_reason not in valid_reasons:
            errors.append("請選擇事由")

    if task_request.volunteer_assist and not task_request.volunteer_assist_member_name:
        errors.append("請從最新義消名冊選擇一位協勤人員")

    if task_request.two_vehicle:
        vehicle_requests = task_request.vehicle_requests()
        selected_vehicles = [item.vehicle.strip() for item in vehicle_requests if item.vehicle.strip()]
        if len(selected_vehicles) != len(set(selected_vehicles)):
            errors.append("1車與2車不可選擇同一台救護車")
        for index, vehicle_request in enumerate(vehicle_requests, start=1):
            label = f"{index}\u8eca"
            if not vehicle_request.return_time.strip():
                errors.append(f"\u8acb\u586b\u5beb{label}\u8fd4\u968a\u6642\u9593")
            if not vehicle_request.vehicle.strip():
                errors.append(f"\u8acb\u9078\u64c7{label}\u8eca\u865f")
            if not vehicle_request.driver.strip():
                errors.append(f"\u8acb\u9078\u64c7{label}\u53f8\u6a5f")
            if not vehicle_request.patient_summary.strip():
                errors.append(f"\u8acb\u78ba\u8a8d{label}\u9001\u91ab\uff0f\u62d2\u9001\u4eba\u6578")
            if not vehicle_request.mileage.strip():
                errors.append(f"\u8acb\u586b\u5beb{label}\u91cc\u7a0b")
            elif not re.fullmatch(r"\d+", vehicle_request.mileage.strip()):
                errors.append(f"{label}\u91cc\u7a0b\u53ea\u80fd\u8f38\u5165\u6578\u5b57")
            if not vehicle_request.consumables:
                errors.append(f"\u8acb\u586b\u5beb{label}\u8017\u6750")
            errors.extend(validate_fuel_record(vehicle_request.fuel_record, label))

            case_time = normalize_hhmm(vehicle_request.case_time)
            return_time = normalize_hhmm(vehicle_request.return_time)
            if len(case_time) == 4 and len(return_time) == 4:
                case_datetime = vehicle_request.service_case_date().replace(
                    hour=int(case_time[:2]),
                    minute=int(case_time[2:]),
                    second=0,
                    microsecond=0,
                )
                return_datetime = vehicle_request.service_return_date().replace(
                    hour=int(return_time[:2]),
                    minute=int(return_time[2:]),
                    second=0,
                    microsecond=0,
                )
                if return_datetime < case_datetime:
                    errors.append(f"{label}\u8fd4\u968a\u6642\u9593\u4e0d\u80fd\u65e9\u65bc\u6848\u4ef6\u6642\u9593")
        if enforce_mileage_change_limit:
            errors.extend(
                validate_vehicle_mileage_change(
                    vehicle_requests,
                    [f"{index}車" for index in range(1, len(vehicle_requests) + 1)],
                )
            )
        return errors

    if not task_request.return_time.strip():
        errors.append("請填寫返隊時間")
    if not task_request.vehicle.strip():
        errors.append("請選擇出動車輛")
    if not task_request.driver.strip():
        errors.append("請選擇司機")
    if not task_request.patient_summary.strip():
        errors.append("請確認送醫／拒送人數")
    if not task_request.mileage.strip():
        errors.append("請填寫里程")
    elif not re.fullmatch(r"\d+", task_request.mileage.strip()):
        errors.append("里程只能輸入數字")
    if not task_request.consumables:
        errors.append("請選擇耗材")
    errors.extend(validate_fuel_record(task_request.fuel_record, "1\u8eca"))

    case_time = normalize_hhmm(task_request.case_time)
    return_time = normalize_hhmm(task_request.return_time)
    if len(case_time) == 4 and len(return_time) == 4:
        case_datetime = task_request.service_case_date().replace(
            hour=int(case_time[:2]),
            minute=int(case_time[2:]),
            second=0,
            microsecond=0,
        )
        return_datetime = task_request.service_return_date().replace(
            hour=int(return_time[:2]),
            minute=int(return_time[2:]),
            second=0,
            microsecond=0,
        )
        if return_datetime < case_datetime:
            errors.append("返隊日期時間不能早於案件日期時間")
    if enforce_mileage_change_limit:
        errors.extend(validate_vehicle_mileage_change([task_request], [""]))
    return errors


def existing_task_for_case(
    case_id: str,
    service_type: str = "ems",
    vehicles: list[str] | None = None,
) -> dict | None:
    normalized = str(case_id or "").strip()
    normalized_service_type = str(service_type or "ems").strip().lower()
    normalized_vehicles = {
        str(vehicle or "").strip()
        for vehicle in vehicles or []
        if str(vehicle or "").strip()
    }
    if not normalized:
        return None
    for payload in store.list_recent(limit=100000):
        task = dict(payload.get("task") or {})
        if (
            str(task.get("service_type") or "ems").strip().lower() == normalized_service_type
            and str(task.get("case_id") or "").strip() == normalized
        ):
            if normalized_vehicles and normalized_vehicles.isdisjoint(task_vehicle_identifiers(task)):
                continue
            return payload
    return None


def existing_disaster_task_for_case(case_id: str) -> dict | None:
    return existing_task_for_case(case_id, "disaster")


def validate_disaster_task_form(task_request) -> list[str]:
    errors: list[str] = []
    if not task_request.case_id.strip():
        errors.append("請先由勤務案件查詢選擇案件")
    if not task_request.case_date.strip():
        errors.append("請填寫案件日期")
    if not normalize_hhmm(task_request.case_time):
        errors.append("請填寫正確案件時間")
    if not task_request.return_time.strip() or not normalize_hhmm(task_request.return_time):
        errors.append("請填寫正確返隊時間")
    if not task_request.case_address.strip():
        errors.append("請填寫案件地址")
    if task_request.summary_type not in {"火災", "災害搶救", "救護"}:
        errors.append("請選擇正確案件類型")
    valid_reasons = DISASTER_REASON_OPTIONS_BY_TYPE.get(task_request.summary_type)
    if not task_request.case_reason or (
        task_request.summary_type != "救護"
        and valid_reasons is not None
        and task_request.case_reason not in valid_reasons
    ):
        errors.append("請選擇正確事由")
    if task_request.summary_type == "火災" and task_request.case_reason == "其他" and not task_request.reason_other.strip():
        errors.append("事由選擇其他時請填寫說明")
    if not task_request.commander.strip():
        errors.append("請選擇指揮官")
    elif task_request.commander not in task_request.personnel:
        errors.append("指揮官必須是本案服勤人員")
    if task_request.team_leader.strip() and task_request.team_leader not in task_request.personnel:
        errors.append("帶隊官必須是本案服勤人員")
    if not task_request.action_note.strip():
        errors.append("請填寫處理情形")
    categories = {"轄內A2", "轄內A3", "轄內其他案件", "支援他轄"}
    if task_request.recorder_category not in categories:
        errors.append("請選擇行車紀錄器分類")
    elif task_request.summary_type == "火災" and task_request.case_reason in {"誤報", "誤(謊)報"} and task_request.recorder_category not in {"轄內其他案件", "支援他轄"}:
        errors.append("誤(謊)報僅可選擇轄內其他案件或支援他轄")
    if task_request.recorder_category == "轄內其他案件" and not task_request.recorder_subcategory.strip():
        errors.append("請選擇轄內其他案件子分類")
    entries = task_request.effective_vehicle_entries()
    if not entries:
        errors.append("至少需要一輛出動車輛")
    vehicles = [entry.vehicle.strip() for entry in entries if entry.vehicle.strip()]
    if len(vehicles) != len(set(vehicles)):
        errors.append("同一任務的出動車輛不得重複")
    for index, entry in enumerate(entries, start=1):
        label = f"第{index}車"
        if not entry.vehicle.strip():
            errors.append(f"{label}請選擇車輛")
        if not entry.driver.strip():
            errors.append(f"{label}請選擇司機")
        if not normalize_hhmm(entry.return_time):
            errors.append(f"{label}請填寫正確返隊時間")
        if not re.fullmatch(r"\d+", entry.mileage.strip()):
            errors.append(f"{label}里程只能輸入數字")
        errors.extend(validate_fuel_record(entry.fuel_record, label))
    errors.extend(
        validate_vehicle_mileage_change(
            entries,
            [f"第{index}車" for index in range(1, len(entries) + 1)],
            case_datetime=_last_vehicle_mileage_sort_key({"task": task_request.to_dict()})[0],
        )
    )
    return errors


def validate_fuel_record(fuel_record, label: str) -> list[str]:
    if not getattr(fuel_record, "enabled", False):
        return []
    errors: list[str] = []
    date = str(getattr(fuel_record, "date", "") or "").strip()
    time_value = str(getattr(fuel_record, "time", "") or "").strip()
    quantity = str(getattr(fuel_record, "quantity", "") or "").strip()
    if not re.fullmatch(r"\d{8}", date):
        errors.append(f"{label}\u52a0\u6cb9\u65e5\u671f\u683c\u5f0f\u9700\u70ba YYYYMMDD")
    if not re.fullmatch(r"([01]\d|2[0-3])[0-5]\d", time_value):
        errors.append(f"{label}\u52a0\u6cb9\u6642\u9593\u683c\u5f0f\u9700\u70ba HHmm")
    if not re.fullmatch(r"\d+(?:\.\d+)?", quantity):
        errors.append(f"{label}\u6cb9\u91cf\u9700\u70ba\u6578\u5b57")
    try:
        fuel_record.validate_unit_price()
    except ValueError as exc:
        errors.append(f"{label}{exc}")
    return errors


def form_flag_enabled(value: object) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def selected_consumable_packages_from_form(form) -> list[str]:
    selected: list[str] = []
    for raw_key in re.split(r"[\s,]+", str(form.get("consumable_packages") or "")):
        key = raw_key.strip()
        if key in CONSUMABLE_PACKAGE_KEYS and key not in selected:
            selected.append(key)
    return selected


def render_task_form_from_request(
    task_request,
    *,
    form_action: str,
    submit_label: str,
    cancel_url: str,
    recent_tasks: list[dict],
    case_lookup: dict,
    form_errors: list[str],
    baseline_consumables_loaded: bool = False,
    selected_consumable_packages: list[str] | None = None,
    two_vehicle_available: bool = False,
    enforce_mileage_change_limit: bool = True,
) -> str:
    selected_case = task_form_values(asdict(task_request))
    person_options = selected_case.get("person_options") or PERSON_OPTIONS
    nas_settings = fetch_nas_vehicle_settings() if request_is_local_host() else None
    vehicle_records = effective_ems_vehicle_records(nas_settings, settings_loaded=True)
    return render_template(
        "new_task.html",
        form_action=form_action,
        submit_label=submit_label,
        cancel_url=cancel_url,
        recent_tasks=recent_tasks,
        case_lookup=case_lookup,
        selected_case=selected_case,
        vehicle_options=[record["label"] for record in vehicle_records],
        vehicle_plate_names=vehicle_option_plate_names(vehicle_records),
        person_options=person_options,
        case_reason_options=CASE_REASON_OPTIONS,
        disaster_reason_options_by_type=DISASTER_REASON_OPTIONS_BY_TYPE,
        consumable_options=consumable_inventory_options(),
        default_consumables=dict(task_request.consumables or {}),
        baseline_consumables_loaded=baseline_consumables_loaded,
        selected_consumable_packages=selected_consumable_packages or [],
        two_vehicle_available=two_vehicle_available,
        last_vehicle_mileages=last_vehicle_mileages(nas_settings=nas_settings),
        enforce_mileage_change_limit=enforce_mileage_change_limit,
        disinfection_item_options=DISINFECTION_ITEM_OPTIONS,
        default_disinfection_items=list(task_request.disinfection_items or []),
        civilpower_roster=effective_civilpower_roster(),
        frequent_civilpower_member_ids=effective_civilpower_frequent_member_ids(
            nas_settings,
            settings_loaded=True,
        ),
        form_errors=form_errors,
    )


def vehicle_admin_records() -> list[dict[str, str]]:
    records_by_label = {
        record["label"]: record
        for record in load_vehicle_records(artifacts_dir)
    }
    ppe_names = vehicle_ppe_names(artifacts_dir)
    records: list[dict[str, str]] = []
    for label in vehicle_options(artifacts_dir):
        vehicle_type = normalize_vehicle_type(records_by_label.get(label, {}).get("vehicle_type"))
        records.append(
            {
                "label": label,
                "ppe_name": ppe_names.get(label, ""),
                "vehicle_type": vehicle_type,
                "is_custom": vehicle_type == VEHICLE_TYPE_CUSTOM,
            }
        )
    return records


def pop_selected_case() -> dict:
    if task_entry_console_request():
        token = request.cookies.get(selected_case_cookie_name(), "")
        return selected_case_values(browser_case_selection_store().pop(token))
    selected = read_selected_case()
    if selected:
        try:
            (artifacts_dir / "cases" / "selected.json").unlink()
        except OSError:
            pass
    return selected


def local_web_base_url() -> str:
    host = os.getenv("WEB_HOST", "127.0.0.1").strip() or "127.0.0.1"
    port = os.getenv("WEB_PORT", "8090").strip() or "8090"
    return f"http://{host}:{port}".rstrip("/")


desktop_runner.event_callback = report_public_pc_task_event


def run_web_app(host: str | None = None, port: int | None = None) -> None:
    host = host or os.getenv("WEB_HOST", "0.0.0.0")
    port = port or int(os.getenv("WEB_PORT", "8080"))
    entry_port = task_entry_listener_port()
    if entry_port == port:
        raise ValueError("TASK_ENTRY_PORT 不可與管理服務 WEB_PORT 相同。")
    try:
        credential_sync_record_for_worker()
    except CredentialEnvelopeError as exc:
        print(f"[app] credential relay migration deferred: {exc}", flush=True)
    if public_pc_reporting_enabled():
        start_public_pc_legacy_reconciliation()
        start_public_pc_pending_report_flusher()
    print(f"[app] starting SinpoSmart disaster EMS worker web app on {host}:{port}", flush=True)
    auto_start_stop, auto_start_thread = start_task_auto_start_scheduler()
    try:
        try:
            from waitress import serve
        except ImportError:
            if entry_port is not None:
                raise RuntimeError("NAS 專用登打連接埠需要 Waitress，請安裝 requirements.txt。")
            print("[app] waitress unavailable, using Flask development server", flush=True)
            app.run(host=host, port=port, threaded=True, use_reloader=False)
        else:
            print("[app] waitress serving", flush=True)
            if entry_port is None:
                serve(app, host=host, port=port, threads=8)
            else:
                listen_host = f"[{host}]" if ":" in host and not host.startswith("[") else host
                serve(app, listen=f"{listen_host}:{port} {listen_host}:{entry_port}", threads=8)
    finally:
        auto_start_stop.set()
        auto_start_thread.join(timeout=2)


if __name__ == "__main__":
    run_web_app()
