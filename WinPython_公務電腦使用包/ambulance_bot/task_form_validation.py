"""救護、災害與加油表單驗證。里程歷史由呼叫者提供。"""

from __future__ import annotations

import re
from datetime import date, datetime

from .models import DISASTER_REASON_OPTIONS_BY_TYPE, normalize_hhmm, parse_case_date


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


def validate_task_form(
    task_request, *, validate_vehicle_mileage_change, enforce_mileage_change_limit: bool = True
) -> list[str]:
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


def validate_disaster_task_form(task_request, *, validate_vehicle_mileage_change) -> list[str]:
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
