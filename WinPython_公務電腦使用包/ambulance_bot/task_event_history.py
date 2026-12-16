"""Compute task timings and event histories from the supplied report event view."""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta, timezone

from .adapters import SITE_DEFINITIONS
from .record_folders import confirmed_record_folders
from .site_diagnostics import (
    DIAGNOSTIC_FIELDS,
    SITE_STAGE_GROUPS,
    execution_stage_from_detail,
    civilpower_stage_from_detail,
    site_stage_from_detail,
)
from .task_status import (
    SITE_RUN_ORDER,
    SITE_SHORT_NAMES,
    site_display_name,
    status_label,
    status_class,
    site_is_complete,
    site_waits_for_confirmation,
    site_diagnostic,
    site_display_detail,
    site_active_stage_summary,
)
from .task_presentation import (
    public_pc_report_service_type,
    event_site_key,
    public_pc_task_action_event,
    form_flag_enabled,
)
from .task_store import worker_queue_state


PUBLIC_PC_LEGACY_RECONCILE_ACTION = "補正舊版後台重送狀態"
PUBLIC_PC_SUCCESS_RECONCILE_ACTION = "依成功事件修正狀態"


def _entry_elapsed_seconds(start: datetime | None, end: datetime | None) -> int | None:
    if start is None or end is None or end < start:
        return None
    return int((end - start).total_seconds() + 0.5)


def task_entry_timing(report: Mapping[str, object], *, display_events: Callable[..., list[dict]]) -> dict:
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

    for event in display_events(report):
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


def public_pc_site_failure_history(report: dict, site_key: str, *, display_events: Callable[..., list[dict]]) -> list[dict]:
    """Read failure attempts independently of the site's current success state."""
    site = dict((report.get("site_statuses") or {}).get(site_key) or {})
    rows: list[dict] = []
    seen: set[tuple[str, str]] = set()
    seen_ids: set[str] = set()
    started_since_failure = False
    events = display_events(report, chronological=True)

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


def public_pc_event_rows(report: dict, *, display_events: Callable[..., list[dict]]) -> list[dict]:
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
    events = display_events(report)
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
