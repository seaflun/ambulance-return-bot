"""Format task cards, vehicle details, dates and event descriptions for the web views."""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from datetime import datetime

from .models import clean_case_address, normalize_hhmm, parse_case_date
from .task_status import (
    SITE_RUN_ORDER,
    SITE_SHORT_NAMES,
    status_label,
    site_display_detail,
    active_site_keys_for_task,
)
from .task_store import task_completion_snapshot
from .vehicle_reconciliation import reconciliation_targets


def public_pc_report_service_type(report: dict) -> str:
    task = report.get("task") if isinstance(report.get("task"), dict) else {}
    return "disaster" if str(task.get("service_type") or "ems").strip().lower() == "disaster" else "ems"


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


def form_flag_enabled(value: object) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}
