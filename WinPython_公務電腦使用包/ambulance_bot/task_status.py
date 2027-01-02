"""Task and site states, retry eligibility and diagnostic stages."""

from __future__ import annotations

from collections.abc import Mapping

from .adapters import SITE_DEFINITIONS
from .models import AmbulanceReturnRequest
from .site_diagnostics import (
    CIVILPOWER_STAGE_GROUPS,
    SITE_STAGE_GROUPS,
    SITE_STAGE_DEFINITIONS,
    UNKNOWN_FAILURE_STAGE,
    execution_stage_from_detail,
    civilpower_stage_from_detail,
    merge_diagnostic_fields,
    site_stage_from_detail,
)
from .task_store import (
    task_completion_snapshot,
    task_has_vehicle_reconciliation,
    task_payload_is_active_for_edit,
    vehicle_reconciliation_run_block_detail,
    worker_claim_lease_is_active,
    worker_queue_state,
)
from .vehicle_reconciliation import (
    VEHICLE_RECORD_SKIPPED,
    site_vehicle_reconciliation_ready_to_retry,
)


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


def site_display_name(site_key: str) -> str:
    for site in SITE_DEFINITIONS:
        if site.key == site_key:
            return site.name
    return site_key


def status_label(status: str, detail: str = "") -> str:
    value = str(status or "")
    detail_value = str(detail or "")
    if value.endswith("_vehicle_pending"):
        return "待結案補登"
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
    if value == VEHICLE_RECORD_SKIPPED or value.endswith("_vehicle_pending"):
        return "waiting"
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
        if current_status.endswith(("_needs_update", "_vehicle_pending")):
            return True
        return current_class == "failed" or (blocked and current_class != "complete")
    return False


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
    if str(status or "").endswith("_vehicle_pending"):
        return "結案後補登未完成車輛"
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


def task_site_display_pairs(task: dict, site_statuses: dict | None = None) -> list[tuple[str, str]]:
    return [
        (site_key, SITE_DISPLAY_NAMES.get(site_key, site_key))
        for site_key in active_site_keys_for_task(task, site_statuses)
    ]
