from __future__ import annotations

import errno
import html
import os
import json
import re
import shlex
import threading
import time
import urllib.request
from urllib.parse import parse_qs, urlsplit
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Callable

from selenium import webdriver
from selenium.common.exceptions import ElementClickInterceptedException, NoAlertPresentException, NoSuchFrameException, StaleElementReferenceException, TimeoutException, UnexpectedAlertPresentException, WebDriverException
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.firefox.options import Options as FirefoxOptions
from selenium.webdriver.common.by import By
from selenium.webdriver.remote.client_config import ClientConfig
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait

from .adapters import SITE_DEFINITION_BY_KEY, SITE_DEFINITIONS
from .site_diagnostics import track_site_execution
from .chrome_startup import (
    add_worker_chrome_options,
    ChromeStartTimeoutError,
    _worker_user_data_paths,
    cleanup_worker_chrome_residue,
    create_webdriver_chrome_with_timeout,
    mark_driver_operation_active,
    schedule_driver_auto_close,
)
from .daily_vehicle_mileage import (
    DAILY_VEHICLE_MILEAGE_FAILED,
    DAILY_VEHICLE_MILEAGE_MAX_PREVIOUS_MONTHS,
    DAILY_VEHICLE_MILEAGE_NO_RECORD,
    DAILY_VEHICLE_MILEAGE_SYNCED,
    vehicle_mileage_key,
)
from .duty_credentials import (
    DutyCredential,
    fill_missing_saved_credential_id_numbers,
    list_saved_duty_automation_credentials,
    load_duty_credential,
    load_recent_synced_duty_credential,
    load_synced_worker_credential,
    task_login_credential_attempts,
)
from .failure_evidence import augment_failure_detail, bounded_evidence_driver_commands, capture_failure_artifacts, compact_failure_text, is_browser_session_recovery_error
from .mileage_address import disaster_mileage_addresses_match
from .models import DEFAULT_DISINFECTION_ITEMS, AmbulanceReturnRequest, clean_case_address, parse_case_date, vehicle_ppe_names
from .profile_paths import cleanup_runtime_profiles_for_startup_failure, cleanup_stale_runtime_profiles, runtime_profile_dir, runtime_profile_root
from .task_cancellation import TaskCancellationError
from .update_safety import ManualUpdateRequiredError, manual_update_reason
from .vehicle_reconciliation import VehicleCandidateLookupError
from .window_layout import apply_tile, worker_browser_in_background


BASE_URL = "https://dutymgt.tyfd.gov.tw/tyfd119"
EMS_BASE_URL = "https://emsdt.tyfd.gov.tw/EmmWeb"
EMS_DISINFECTION_AP = "wap119.RPS64101014"
DUTY_WORK_LOG_AP = "wap119.RPS04060"
CASE_LOOKUP_DEBUGGER_PORT = 9223
_SELENIUM_SESSION_LOCK = threading.Lock()
_GENERATED_SELENIUM_PROFILE_NAMES = {
    "chrome_profile",
    "case_lookup_profile",
    "daily_vehicle_mileage_profile",
    "duty_work_log_profile",
    "vehicle_mileage_profile",
    "fuel_record_profile",
    "consumables_profile",
    "disinfection_profile",
    "fuel_record_probe",
    "probe_vehicle_delete_location",
}
_GENERATED_SELENIUM_PROFILE_PREFIXES = (
    "case_lookup_profile_",
    "daily_vehicle_mileage_profile_",
    "duty_work_log_profile_",
    "vehicle_mileage_profile_",
    "fuel_record_profile_",
    "consumables_profile_",
    "disinfection_profile_",
    "acs_login_test_",
)
_CHROME_PROFILE_LOCK_NAMES = ("SingletonLock", "SingletonCookie", "SingletonSocket")
_PPE_OPTION_NAME_FIELDS = ("Text", "Name", "DriverName", "UserName", "EmpName")
_PPE_OPTION_ID_FIELDS = ("Value", "Id", "UserId", "EmpId", "Code", "Driver")
WAITING_CONFIRMATION_MARKER = "waiting_confirmation:"


class _ExistingMileageDetail(str):
    def __new__(cls, value: str, *, verified: bool):
        detail = super().__new__(cls, value)
        detail.verified = verified
        return detail


def _report_progress(progress: Callable[[str], None] | None, stage: str) -> None:
    if progress is not None:
        progress(stage)


def _normalize_ppe_option_name(value: object) -> str:
    return " ".join(str(value or "").split())


def _ppe_option_records_from_script(script_text: str) -> list[dict[str, object]]:
    records: list[dict[str, object]] = []
    for match in re.finditer(r"\{[^{}]*\}", str(script_text or "")):
        fragment = match.group(0)
        if not any(f'"{field}"' in fragment for field in _PPE_OPTION_NAME_FIELDS):
            continue
        if not any(f'"{field}"' in fragment for field in _PPE_OPTION_ID_FIELDS):
            continue
        try:
            record = json.loads(fragment)
        except json.JSONDecodeError:
            continue
        if isinstance(record, dict):
            records.append(record)
    return records


def _ppe_option_name(record: dict[str, object]) -> str:
    for field in _PPE_OPTION_NAME_FIELDS:
        value = _normalize_ppe_option_name(record.get(field))
        if value:
            return value
    return ""


def _ppe_option_id(record: dict[str, object]) -> str:
    for field in _PPE_OPTION_ID_FIELDS:
        value = str(record.get(field) or "").strip()
        if value and value != "0":
            return value
    return ""


def _ppe_option_value(options: object, requested_name: str) -> str:
    expected = _normalize_ppe_option_name(requested_name)
    if not expected or not isinstance(options, list):
        return ""
    for item in options:
        if not isinstance(item, dict) or _ppe_option_name(item) != expected:
            continue
        return _ppe_option_id(item)
    return ""


def _ppe_option_names(options: object, limit: int = 8) -> list[str]:
    names: list[str] = []
    if not isinstance(options, list) or limit <= 0:
        return names
    for item in options:
        if not isinstance(item, dict):
            continue
        name = _ppe_option_name(item)
        if name and name not in names:
            names.append(name)
        if len(names) >= limit:
            break
    return names


@dataclass(frozen=True, slots=True)
class SeleniumRunResult:
    ok: bool
    status: str
    detail: str
    summary_path: Path


@dataclass(frozen=True, slots=True)
class DutyCaseLookupResult:
    ok: bool
    status: str
    detail: str
    cases: list[dict[str, str]]
    path: Path | None
    personnel_ids: dict[str, set[str]] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class SyncedCredentialIdLookupResult:
    ok: bool
    status: str
    detail: str
    id_number: str = ""
    output_path: Path | None = None


@dataclass(frozen=True, slots=True)
class DutyCaseImportResult:
    ok: bool
    status: str
    detail: str
    selected_case: dict[str, object]
    path: Path


def selenium_enabled() -> bool:
    raw = os.getenv("USE_LOCAL_SELENIUM", "true").strip().lower()
    return raw not in {"0", "false", "no", "off"}


def _env_enabled(name: str, default: str = "false") -> bool:
    return os.getenv(name, default).strip().lower() in {"1", "true", "yes", "on"}


def _save_vehicle_mileage_enabled() -> bool:
    return not _env_enabled("AUTOMATION_DRY_RUN") and _env_enabled("SAVE_VEHICLE_MILEAGE", default="true")


def _save_fuel_record_enabled() -> bool:
    return not _env_enabled("AUTOMATION_DRY_RUN") and _env_enabled("SAVE_FUEL_RECORD", default="true")


def _save_duty_work_log_enabled() -> bool:
    return not _env_enabled("AUTOMATION_DRY_RUN") and _env_enabled("SAVE_DUTY_WORK_LOG", default="true")


def _save_disinfection_record_enabled() -> bool:
    return not _env_enabled("AUTOMATION_DRY_RUN") and _env_enabled("SAVE_DISINFECTION_RECORD", default="true")


def _save_disinfection_probe_enabled() -> bool:
    return _env_enabled("SAVE_DISINFECTION_PROBE", default="false")


def _assert_automation_write_allowed() -> None:
    if _env_enabled("AUTOMATION_DRY_RUN"):
        raise WebDriverException("不儲存測試模式禁止送出正式資料。")


@track_site_execution("duty_work_log")
def run_local_selenium_task(
    request: AmbulanceReturnRequest,
    artifacts_dir: Path,
    profile_name: str = "duty_work_log_profile",
    debugger_port: int | None = None,
    use_session_lock: bool = True,
    tile_name: str = "",
    force_new_driver: bool = False,
    update_context: dict[str, object] | None = None,
    cancel_check: Callable[[], None] | None = None,
    progress: Callable[[str], None] | None = None,
) -> SeleniumRunResult:
    output_dir = artifacts_dir / "selenium"
    output_dir.mkdir(parents=True, exist_ok=True)
    summary_path = output_dir / f"{request.task_id}.txt"
    summary_path.write_text(_task_text(request), encoding="utf-8")
    manual_reason = manual_update_reason("duty_work_log", request, update_context)
    if manual_reason:
        return SeleniumRunResult(
            False,
            "duty_work_log_failed",
            f"勤務紀錄更新失敗：{manual_reason}",
            summary_path,
        )

    started_at = time.monotonic()
    driver = None
    driver_ready = False
    lock_acquired = False
    keep_browser_open = os.getenv("WORKER_KEEP_BROWSER_OPEN_ON_TASK", "true").strip().lower() not in {
        "0",
        "false",
        "no",
        "off",
    }
    close_driver_on_exit = not keep_browser_open

    try:
        if use_session_lock:
            lock_acquired = _acquire_selenium_session(f"task {request.task_id}")
        _report_progress(progress, "啟動 Chrome")
        print(f"[task] creating selenium driver for {request.task_id}", flush=True)
        if debugger_port is None and not force_new_driver:
            debugger_port = int(os.getenv("WORKER_CHROME_DEBUGGER_PORT", "9223"))
        driver = _create_driver(
            artifacts_dir,
            profile_name=profile_name,
            debugger_port=debugger_port,
            attach_existing=not force_new_driver,
            fresh_session=force_new_driver,
        )
        driver_ready = True
        mark_driver_operation_active(driver)
        apply_tile(driver, tile_name)
        print(f"[task] selenium driver ready for {request.task_id}", flush=True)
        _set_window_size_if_enabled(driver, "task")
        driver.implicitly_wait(2)
        result = _prepare_duty_work_log_form(
            driver,
            request,
            output_dir,
            summary_path,
            **({"cancel_check": cancel_check} if cancel_check is not None else {}),
            **({"progress": progress} if progress is not None else {}),
        )
        if not result.ok:
            close_driver_on_exit = True
        return result
    except TaskCancellationError:
        close_driver_on_exit = True
        raise
    except Exception as exc:
        close_driver_on_exit = True
        detail = f"\u6d88\u9632\u52e4\u52d9\u5de5\u4f5c\u7d00\u9304\u64cd\u4f5c\u5931\u6557\uff1a{exc}"
        if driver is not None:
            detail = _detail_with_failure_evidence(
                detail,
                driver,
                output_dir,
                request,
                "duty_work_log",
                exc,
                BASE_URL,
                started_at,
            )
        if driver_ready:
            return SeleniumRunResult(
                ok=False,
                status="duty_work_log_failed",
                detail=detail,
                summary_path=summary_path,
            )
        return SeleniumRunResult(
            ok=False,
            status="chrome_start_failed",
            detail=f"Selenium \u555f\u52d5\u5931\u6557\uff1a{exc}",
            summary_path=summary_path,
        )
    finally:
        mark_driver_operation_active(driver, False)
        if close_driver_on_exit:
            _quit_driver(driver)
        if lock_acquired:
            _release_selenium_session(f"task {request.task_id}")


@track_site_execution("vehicle_mileage")
def run_vehicle_mileage_task(
    request: AmbulanceReturnRequest,
    artifacts_dir: Path,
    existing_driver: webdriver.Chrome | None = None,
    profile_name: str = "vehicle_mileage_profile",
    debugger_port: int | None = None,
    use_session_lock: bool = True,
    tile_name: str = "",
    force_new_driver: bool = False,
    update_context: dict[str, object] | None = None,
    cancel_check: Callable[[], None] | None = None,
    progress: Callable[[str], None] | None = None,
    login_request: AmbulanceReturnRequest | None = None,
) -> SeleniumRunResult:
    output_dir = artifacts_dir / "selenium"
    output_dir.mkdir(parents=True, exist_ok=True)
    summary_path = output_dir / f"{request.task_id}.txt"
    summary_path.write_text(_task_text(request), encoding="utf-8")
    manual_reason = manual_update_reason("vehicle_mileage", request, update_context)
    if manual_reason:
        return SeleniumRunResult(
            False,
            "vehicle_mileage_failed",
            f"里程更新失敗：{manual_reason}",
            summary_path,
        )

    started_at = time.monotonic()
    driver = existing_driver
    lock_acquired = False
    keep_browser_open = os.getenv("WORKER_KEEP_BROWSER_OPEN_ON_TASK", "true").strip().lower() not in {
        "0",
        "false",
        "no",
        "off",
    }
    close_driver_on_exit = not keep_browser_open

    try:
        if use_session_lock:
            lock_acquired = _acquire_selenium_session(f"vehicle_mileage {request.task_id}")
        if driver is None:
            _report_progress(progress, "啟動 Chrome")
            if debugger_port is None and not force_new_driver:
                debugger_port = int(os.getenv("WORKER_CHROME_DEBUGGER_PORT", "9223"))
            driver = _create_driver(
                artifacts_dir,
                profile_name=profile_name,
                debugger_port=debugger_port,
                attach_existing=not force_new_driver,
                fresh_session=force_new_driver,
            )
        mark_driver_operation_active(driver)
        apply_tile(driver, tile_name)
        _set_window_size_if_enabled(driver, "vehicle_mileage")
        driver.implicitly_wait(2)
        detail = _open_vehicle_mileage_page(
            driver,
            request,
            output_dir,
            update_context=update_context,
            **({"cancel_check": cancel_check} if cancel_check is not None else {}),
            **({"progress": progress} if progress is not None else {}),
            **({"login_request": login_request} if login_request is not None else {}),
        )
        if WAITING_CONFIRMATION_MARKER in detail:
            return SeleniumRunResult(False, "vehicle_mileage_failed",
                                     detail.replace(WAITING_CONFIRMATION_MARKER, "", 1).strip(), summary_path)
        status = ("vehicle_mileage_saved" if isinstance(detail, _ExistingMileageDetail)
                  or _save_vehicle_mileage_enabled() else "vehicle_mileage_prefilled")
        return SeleniumRunResult(True, status, detail, summary_path)
    except TaskCancellationError:
        close_driver_on_exit = True
        raise
    except ManualUpdateRequiredError as exc:
        return SeleniumRunResult(False, "vehicle_mileage_failed", f"里程更新失敗：{exc}", summary_path)
    except Exception as exc:
        close_driver_on_exit = True
        detail = f"車輛里程操作失敗：{exc}"
        if driver is not None:
            detail = _detail_with_failure_evidence(
                detail,
                driver,
                output_dir,
                request,
                "vehicle_mileage",
                exc,
                "https://ppe.tyfd.gov.tw/CarRecord/List",
                started_at,
            )
        return SeleniumRunResult(False, "vehicle_mileage_failed", detail, summary_path)
    finally:
        mark_driver_operation_active(driver, False)
        if close_driver_on_exit:
            _quit_driver(driver)
        if lock_acquired:
            _release_selenium_session(f"vehicle_mileage {request.task_id}")


def query_daily_vehicle_mileages(
    targets: list[dict[str, object]],
    artifacts_dir: Path,
    *,
    profile_name: str = "daily_vehicle_mileage_profile",
    now: datetime | None = None,
) -> list[dict[str, object]]:
    normalized_targets = _daily_vehicle_mileage_targets(targets)
    if not normalized_targets:
        return []
    query_now = now or datetime.now()
    driver = None
    lock_acquired = False
    results: list[dict[str, object]] = []
    try:
        lock_acquired = _acquire_selenium_session("daily vehicle mileage")
        driver = _create_driver(
            artifacts_dir,
            profile_name=profile_name,
            debugger_port=None,
            attach_existing=False,
            fresh_session=True,
        )
        mark_driver_operation_active(driver)
        driver.implicitly_wait(2)
        if not _ensure_ppe_vehicle_mileage_session(driver):
            raise WebDriverException("PPE login did not reach vehicle mileage page")
        for target in normalized_targets:
            results.append(_query_daily_vehicle_mileage(driver, target, query_now=query_now))
        return results
    except Exception as exc:
        completed_keys = {str(result["vehicle_key"]) for result in results}
        results.extend(
            _daily_vehicle_mileage_failure(target, exc)
            for target in normalized_targets
            if str(target["vehicle_key"]) not in completed_keys
        )
        return results
    finally:
        mark_driver_operation_active(driver, False)
        if driver is not None:
            _quit_driver(driver)
        if lock_acquired:
            _release_selenium_session("daily vehicle mileage")


def _daily_vehicle_mileage_targets(targets: object) -> list[dict[str, object]]:
    if not isinstance(targets, list):
        return []
    normalized: list[dict[str, object]] = []
    seen_keys: set[str] = set()
    for target in targets:
        if not isinstance(target, dict):
            continue
        ppe_name = vehicle_mileage_key(target.get("ppe_name") or target.get("vehicle_key"))
        if not ppe_name or ppe_name in seen_keys:
            continue
        seen_keys.add(ppe_name)
        labels = [
            " ".join(str(label or "").split())
            for label in list(target.get("labels") or [])
            if " ".join(str(label or "").split())
        ]
        normalized.append(
            {
                "vehicle_key": ppe_name,
                "ppe_name": ppe_name,
                "labels": labels,
            }
        )
    return normalized


def _query_daily_vehicle_mileage(
    driver: webdriver.Chrome,
    target: dict[str, object],
    *,
    query_now: datetime | None = None,
) -> dict[str, object]:
    try:
        query_time = query_now or datetime.now()
        months = _daily_vehicle_mileage_months_to_search(query_time)
        for month_index, target_month in enumerate(months):
            record = _read_daily_vehicle_mileage_for_month(driver, target, target_month)
            if not record["mileage"]:
                continue
            if month_index and not _daily_vehicle_mileage_record_matches_month(record, target_month):
                raise WebDriverException(
                    "PPE historical vehicle mileage query returned an unexpected record month: "
                    f"requested={target_month} record_end_date={record['record_end_date']}"
                )
            return {
                **target,
                "status": DAILY_VEHICLE_MILEAGE_SYNCED,
                **record,
                "detail": "已讀取 PPE 最新里程。"
                if not month_index
                else f"已讀取 PPE {target_month} 最新里程。",
            }
        return {
            **target,
            "status": DAILY_VEHICLE_MILEAGE_NO_RECORD,
            "mileage": "",
            "record_end_date": "",
            "record_end_time": "",
            "detail": f"PPE 本月起往前 {DAILY_VEHICLE_MILEAGE_MAX_PREVIOUS_MONTHS} 個月尚無可用車輛里程紀錄。",
        }
    except Exception as exc:
        return _daily_vehicle_mileage_failure(target, exc)


def _read_daily_vehicle_mileage_for_month(
    driver: webdriver.Chrome,
    target: dict[str, object],
    target_month: str,
) -> dict[str, str]:
    driver.get("https://ppe.tyfd.gov.tw/CarRecord/List")
    if not _wait_for_ppe_vehicle_mileage_page(driver, timeout=12):
        raise WebDriverException("PPE session returned to login page before vehicle mileage query")
    _select_daily_vehicle_mileage_month(driver, target_month)
    _select_vehicle_record(driver, str(target["ppe_name"]))
    _wait_for_vehicle_mileage_detail(driver, target_month)
    return _extract_latest_vehicle_mileage_record(driver)


def _daily_vehicle_mileage_previous_month(value: datetime) -> str:
    return (value.replace(day=1) - timedelta(days=1)).strftime("%Y/%m")


def _daily_vehicle_mileage_months_to_search(value: datetime) -> list[str]:
    months: list[str] = []
    current = value
    for _ in range(DAILY_VEHICLE_MILEAGE_MAX_PREVIOUS_MONTHS + 1):
        months.append(current.strftime("%Y/%m"))
        current = current.replace(day=1) - timedelta(days=1)
    return months


def _daily_vehicle_mileage_record_matches_month(record: dict[str, str], target_month: str) -> bool:
    digits = re.sub(r"\D", "", str(record.get("record_end_date") or ""))
    month_digits = re.sub(r"\D", "", target_month)
    if len(month_digits) != 6 or not digits:
        return False
    roc_month_digits = f"{int(month_digits[:4]) - 1911:03d}{month_digits[4:]}"
    return digits.startswith(month_digits) or digits.startswith(roc_month_digits)


def _select_daily_vehicle_mileage_month(driver: webdriver.Chrome, target_month: str) -> None:
    # PPE restores the previous form state before completing its initial query.
    # Wait for that query so the delayed restore cannot overwrite the chosen month.
    WebDriverWait(driver, 20).until(
        lambda current: current.execute_script(
            """
            return document.readyState === 'complete' && window.jQuery && jQuery.active === 0
              && !!jQuery('#grid').data('kendoGrid');
            """
        ),
        "車輛里程查詢頁的初始查詢尚未完成。",
    )
    result = dict(
        driver.execute_script(
            r"""
            const targetMonth = String(arguments[0] || '').trim();
            if (!/^\d{4}\/\d{2}$/.test(targetMonth)) {
              return {ok: false, reason: 'invalid target month'};
            }
            const period = document.getElementById('period');
            if (!period) return {ok: false, reason: 'vehicle mileage period control not found'};
            const $period = window.jQuery ? window.jQuery(period) : null;
            const picker = $period && $period.data('kendoDatePicker');
            if (!picker || typeof picker.value !== 'function') {
              return {ok: false, reason: 'vehicle mileage period picker not found'};
            }
            const [year, month] = targetMonth.split('/').map(Number);
            picker.value(new Date(year, month - 1, 1));
            if (typeof picker.trigger === 'function') picker.trigger('change');
            period.dispatchEvent(new Event('change', {bubbles: true}));
            return {ok: true, value: String(period.value || '').trim()};
            """,
            target_month,
        )
        or {}
    )
    if not result.get("ok"):
        raise WebDriverException(
            f"vehicle mileage period control unavailable: {result.get('reason') or result}"
        )
    if str(result.get("value") or "").strip() != target_month:
        raise WebDriverException(
            "vehicle mileage period did not change: "
            f"expected={target_month} actual={result.get('value')}"
        )


def _daily_vehicle_mileage_failure(target: dict[str, object], exc: Exception) -> dict[str, object]:
    return {
        **target,
        "status": DAILY_VEHICLE_MILEAGE_FAILED,
        "mileage": "",
        "record_end_date": "",
        "record_end_time": "",
        "detail": f"PPE 車輛里程查詢失敗：{exc}",
    }


def _extract_latest_vehicle_mileage_record(driver: webdriver.Chrome) -> dict[str, str]:
    result = driver.execute_script(
        """
        const grid = window.$ && $("#grid").data("kendoGrid");
        if (!grid) return {ok: false, reason: "grid not found"};
        const text = value => String(value ?? "").trim();
        const digits = value => text(value).replace(/\\D/g, "");
        const read = (row, field) => row && row.get ? row.get(field) : row && row[field];
        const records = grid.dataSource.data().map((row, index) => {
          const mileage = text(read(row, "EndMileage"));
          const numericMileage = Number(mileage);
          return {
            mileage,
            numericMileage,
            endDate: digits(read(row, "EndDay")),
            endTime: digits(read(row, "EndTime")).padStart(4, "0"),
            id: text(read(row, "Id")),
            index,
          };
        }).filter(record => Number.isFinite(record.numericMileage) && record.numericMileage > 0);
        if (!records.length) return {ok: true, mileage: "", record_end_date: "", record_end_time: ""};
        records.sort((left, right) => {
          const leftTime = `${left.endDate}${left.endTime}`;
          const rightTime = `${right.endDate}${right.endTime}`;
          if (leftTime !== rightTime) return rightTime.localeCompare(leftTime);
          if (left.id !== right.id) return right.id.localeCompare(left.id, undefined, {numeric: true});
          return left.index - right.index;
        });
        const latest = records[0];
        return {
          ok: true,
          mileage: latest.mileage,
          record_end_date: latest.endDate,
          record_end_time: latest.endTime,
        };
        """
    )
    if not isinstance(result, dict) or result.get("ok") is not True:
        raise WebDriverException(f"vehicle mileage grid unavailable: {result}")
    return {
        "mileage": str(result.get("mileage") or "").strip(),
        "record_end_date": str(result.get("record_end_date") or "").strip(),
        "record_end_time": str(result.get("record_end_time") or "").strip(),
    }


@track_site_execution("fuel_record")
def run_fuel_record_task(
    request: AmbulanceReturnRequest,
    artifacts_dir: Path,
    existing_driver: webdriver.Chrome | None = None,
    profile_name: str = "fuel_record_profile",
    debugger_port: int | None = None,
    use_session_lock: bool = True,
    tile_name: str = "",
    force_new_driver: bool = False,
    update_context: dict[str, object] | None = None,
    cancel_check: Callable[[], None] | None = None,
    progress: Callable[[str], None] | None = None,
) -> SeleniumRunResult:
    output_dir = artifacts_dir / "selenium"
    output_dir.mkdir(parents=True, exist_ok=True)
    summary_path = output_dir / f"{request.task_id}.txt"
    summary_path.write_text(_task_text(request), encoding="utf-8")
    for vehicle_request in request.vehicle_requests():
        try:
            vehicle_request.fuel_record.validate_unit_price()
        except ValueError as exc:
            return SeleniumRunResult(
                False, "fuel_record_waiting_confirmation",
                f"{vehicle_request.vehicle} 加油資料未通過檢查：{exc}；尚未開啟網頁或儲存，請修正單價後再執行。",
                summary_path,
            )
    manual_reason = manual_update_reason("fuel_record", request, update_context)
    if manual_reason:
        return SeleniumRunResult(
            False,
            "fuel_record_waiting_confirmation",
            f"需人工更新：{manual_reason}",
            summary_path,
        )

    started_at = time.monotonic()
    driver = existing_driver
    lock_acquired = False
    keep_browser_open = os.getenv("WORKER_KEEP_BROWSER_OPEN_ON_TASK", "true").strip().lower() not in {
        "0",
        "false",
        "no",
        "off",
    }
    close_driver_on_exit = not keep_browser_open

    try:
        if use_session_lock:
            lock_acquired = _acquire_selenium_session(f"fuel_record {request.task_id}")
        if driver is None:
            _report_progress(progress, "啟動 Chrome")
            if debugger_port is None and not force_new_driver:
                debugger_port = int(os.getenv("WORKER_CHROME_DEBUGGER_PORT", "9223"))
            driver = _create_driver(
                artifacts_dir,
                profile_name=profile_name,
                debugger_port=debugger_port,
                attach_existing=not force_new_driver,
                fresh_session=force_new_driver,
            )
        mark_driver_operation_active(driver)
        apply_tile(driver, tile_name)
        _set_window_size_if_enabled(driver, "fuel_record")
        driver.implicitly_wait(2)
        detail = _open_fuel_record_page(
            driver,
            request,
            output_dir,
            update_context=update_context,
            **({"cancel_check": cancel_check} if cancel_check is not None else {}),
            **({"progress": progress} if progress is not None else {}),
        )
        status = _confirmation_aware_status(
            "fuel_record",
            detail,
            save_enabled=_save_fuel_record_enabled(),
            prefilled_status="fuel_record_prefilled",
        )
        return SeleniumRunResult(True, status, detail, summary_path)
    except TaskCancellationError:
        close_driver_on_exit = True
        raise
    except Exception as exc:
        close_driver_on_exit = True
        detail = f"加油紀錄操作失敗：{exc}"
        if driver is not None:
            detail = _detail_with_failure_evidence(
                detail,
                driver,
                output_dir,
                request,
                "fuel_record",
                exc,
                "https://ppe.tyfd.gov.tw/FUC04100/Query",
                started_at,
            )
        return SeleniumRunResult(False, "fuel_record_failed", detail, summary_path)
    finally:
        mark_driver_operation_active(driver, False)
        if close_driver_on_exit:
            _quit_driver(driver)
        if lock_acquired:
            _release_selenium_session(f"fuel_record {request.task_id}")


@track_site_execution("disinfection")
def run_disinfection_task(
    request: AmbulanceReturnRequest,
    artifacts_dir: Path,
    existing_driver: webdriver.Chrome | None = None,
    profile_name: str = "disinfection_profile",
    debugger_port: int | None = None,
    use_session_lock: bool = True,
    tile_name: str = "",
    force_new_driver: bool = False,
    update_context: dict[str, object] | None = None,
    cancel_check: Callable[[], None] | None = None,
    progress: Callable[[str], None] | None = None,
) -> SeleniumRunResult:
    output_dir = artifacts_dir / "selenium"
    output_dir.mkdir(parents=True, exist_ok=True)
    summary_path = output_dir / f"{request.task_id}.txt"
    summary_path.write_text(_task_text(request), encoding="utf-8")
    manual_reason = manual_update_reason("disinfection", request, update_context)
    if manual_reason:
        return SeleniumRunResult(
            False,
            "disinfection_waiting_confirmation",
            f"需人工更新：{manual_reason}",
            summary_path,
        )

    started_at = time.monotonic()
    driver = existing_driver
    lock_acquired = False
    keep_browser_open = os.getenv("WORKER_KEEP_BROWSER_OPEN_ON_TASK", "true").strip().lower() not in {
        "0",
        "false",
        "no",
        "off",
    }
    close_driver_on_exit = not keep_browser_open

    try:
        if use_session_lock:
            lock_acquired = _acquire_selenium_session(f"disinfection {request.task_id}")
        if driver is None:
            _report_progress(progress, "啟動 Chrome")
            if debugger_port is None and not force_new_driver:
                debugger_port = int(os.getenv("WORKER_CHROME_DEBUGGER_PORT", "9223"))
            driver = _create_driver(
                artifacts_dir,
                profile_name=profile_name,
                debugger_port=debugger_port,
                attach_existing=not force_new_driver,
                fresh_session=force_new_driver,
            )
        mark_driver_operation_active(driver)
        apply_tile(driver, tile_name)
        _set_window_size_if_enabled(driver, "disinfection")
        driver.implicitly_wait(2)
        detail = _open_disinfection_page(
            driver,
            request,
            output_dir,
            **({"cancel_check": cancel_check} if cancel_check is not None else {}),
            **({"progress": progress} if progress is not None else {}),
        )
        status = _confirmation_aware_status(
            "disinfection",
            detail,
            save_enabled=_save_disinfection_record_enabled(),
            prefilled_status="disinfection_session_ready",
        )
        return SeleniumRunResult(True, status, detail, summary_path)
    except TaskCancellationError:
        close_driver_on_exit = True
        raise
    except VehicleCandidateLookupError:
        close_driver_on_exit = True
        raise
    except Exception as exc:
        close_driver_on_exit = True
        detail = f"消毒紀錄操作失敗：{exc}"
        if driver is not None:
            detail = _detail_with_failure_evidence(
                detail,
                driver,
                output_dir,
                request,
                "disinfection",
                exc,
                EMS_BASE_URL,
                started_at,
            )
        return SeleniumRunResult(False, "disinfection_failed", detail, summary_path)
    finally:
        mark_driver_operation_active(driver, False)
        if close_driver_on_exit:
            _quit_driver(driver)
        if lock_acquired:
            _release_selenium_session(f"disinfection {request.task_id}")


def query_duty_emergency_cases(
    artifacts_dir: Path,
    lookup_range: str = "24h",
    *,
    personnel_names: tuple[str, ...] | None = None,
) -> DutyCaseLookupResult:
    output_dir = artifacts_dir / "cases"
    output_path = output_dir / "latest.json"
    publish_cases = personnel_names is None
    previous_cases = _previous_case_details(output_path)
    personnel_ids: dict[str, set[str]] = {}

    def finish(ok: bool, status: str, detail: str, cases: list[dict[str, str]]) -> DutyCaseLookupResult:
        if publish_cases:
            output_dir.mkdir(parents=True, exist_ok=True)
            _write_json_atomic(output_path, _case_lookup_payload(status, detail, cases))
        return DutyCaseLookupResult(ok, status, detail, cases, output_path if publish_cases else None, personnel_ids)

    deadline = time.monotonic() + _case_lookup_timeout_seconds()
    print(f"[case_lookup] starting duty emergency case lookup range={lookup_range}", flush=True)
    driver = None
    lock_acquired = False
    try:
        _case_lookup_log_step("waiting_lock", range=lookup_range)
        lock_acquired = _acquire_selenium_session(f"case_lookup {lookup_range}")
        _check_case_lookup_deadline(deadline, "waiting for selenium lock")
        _case_lookup_log_step("chrome_starting", range=lookup_range)
        driver = _create_driver(
            artifacts_dir,
            profile_name=f"case_lookup_profile_{int(time.time())}",
            debugger_port=CASE_LOOKUP_DEBUGGER_PORT,
            attach_existing=False,
            headless=True,
        )
        _set_case_lookup_driver_timeouts(driver)
        _case_lookup_log_step("chrome_ready", range=lookup_range)
    except Exception as exc:
        _quit_driver(driver)
        if lock_acquired:
            _release_selenium_session(f"case_lookup {lookup_range}")
            lock_acquired = False
        return finish(False, "chrome_start_failed", f"Chrome 啟動失敗：{exc}", [])
    try:
        _set_window_size_if_enabled(driver, "case_lookup")
        driver.implicitly_wait(2)
        _case_lookup_log_step("duty_login", range=lookup_range)
        if not _ensure_duty_login(driver, _case_lookup_duty_login_candidates()):
            if publish_cases:
                _save_artifacts(driver, artifacts_dir / "selenium", "case_lookup", "duty_login")
            login_error = _login_error_text(driver)
            status = "duty_login_failed" if login_error else "needs_duty_login"
            detail = (
                f"\u6d88\u9632\u52e4\u52d9\u81ea\u52d5\u767b\u5165\u5931\u6557\uff1a{login_error}"
                if login_error
                else "\u5df2\u5728\u516c\u52d9\u96fb\u8166 worker Chrome \u958b\u555f\u6d88\u9632\u52e4\u52d9\u767b\u5165\u9801\uff0c\u4f46\u76ee\u524d\u5c1a\u672a\u767b\u5165\uff1b\u8acb\u78ba\u8a8d worker \u53ef\u8b80\u53d6\u6b63\u78ba\u5e33\u5bc6\u3002"
            )
            return finish(publish_cases, status, detail, [])

        _check_case_lookup_deadline(deadline, "duty login")
        _case_lookup_log_step("duty_login_ok", range=lookup_range)
        if personnel_names:
            try:
                personnel_ids = _read_duty_personnel_ids(driver, personnel_names)
            except WebDriverException:
                _case_lookup_log_step("personnel_picker_unavailable")
            if all(len(personnel_ids.get(name, ())) == 1 for name in personnel_names):
                return finish(True, "personnel_loaded", "已讀取相符的派遣人員資料。", [])
            _check_case_lookup_deadline(deadline, "reading personnel")
        _case_lookup_log_step("open_query", range=lookup_range)
        _open_case_query(driver, lookup_range=lookup_range)
        _check_case_lookup_deadline(deadline, "opening case query")
        _case_lookup_log_step("read_rows", range=lookup_range)
        cases = _extract_all_emergency_cases(driver)
        _case_lookup_log_step("rows_loaded", range=lookup_range, count=len(cases))
        _check_case_lookup_deadline(deadline, "reading case rows")
        _case_lookup_log_step("read_details", range=lookup_range, count=len(cases))
        cases = _attach_case_form_details(
            driver, cases, artifacts_dir if publish_cases else None, previous_cases, deadline=deadline,
        )
        _case_lookup_log_step("details_loaded", range=lookup_range, count=len(cases))
        if publish_cases:
            _save_artifacts(driver, artifacts_dir / "selenium", "case_lookup", "duty_cases")
        return finish(True, "cases_loaded", f"已查到 {len(cases)} 筆 24 小時內案件，並讀取出勤人員。", cases)
    except TimeoutException as exc:
        return finish(False, "case_lookup_timeout", f"案件查詢逾時：{exc}", [])
    except Exception as exc:
        return finish(False, "case_lookup_failed", f"案件查詢失敗：{exc}", [])
    finally:
        _quit_driver(driver)
        if lock_acquired:
            _release_selenium_session(f"case_lookup {lookup_range}")


def query_duty_case_for_civilpower(
    request: AmbulanceReturnRequest,
    artifacts_dir: Path,
    *,
    cancel_check: Callable[[], None] | None = None,
) -> dict[str, str]:
    """Read the saved duty record used by civil-power case import, without submitting."""
    from .civilpower_records import volunteer_in_status

    if request.service_type != "ems" or not request.volunteer_assist:
        raise RuntimeError("此任務未啟用救護義消協勤，尚未新增民力資料。")
    if not re.fullmatch(r"\d{17}", request.case_id):
        raise RuntimeError("缺少正式案件編號，無法唯一查核民力案件時段。")
    if not request.vehicle:
        raise RuntimeError("缺少可辨識車輛，尚未新增民力資料。")
    case_day = datetime.strptime(request.case_id[:8], "%Y%m%d")
    if cancel_check is not None:
        cancel_check()
    driver = None
    try:
        driver = _create_driver(
            artifacts_dir,
            profile_name=f"case_lookup_profile_civilpower_{time.time_ns()}",
            attach_existing=False,
            headless=True,
        )
        _set_case_lookup_driver_timeouts(driver)
        if not _ensure_duty_login(driver, request):
            raise RuntimeError("無法以本次任務帳號查詢正式案件時段，尚未新增民力資料。")
        if cancel_check is not None:
            cancel_check()
        records = _query_duty_work_logs(
            driver, request, cancel_check=cancel_check,
            query_range=(case_day - timedelta(days=1), case_day + timedelta(days=1)),
        )
        if cancel_check is not None:
            cancel_check()
        unit = re.sub(r"\d+$", "", request.vehicle) + "分隊"
        # A supporting ambulance and a fire engine can share the same fire case.
        expected_items = {"火警"} if request.duty_item == "火警" else {"救護", "緊急救護"}
        matches = [record for record in records
                   if record.get("case_id", "") in {"", request.case_id}
                   and record.get("unit") == unit
                   and record.get("item") in expected_items
                   and request.vehicle in _work_log_vehicle_labels(record.get("status", ""), {request.vehicle}, unit)]
        if len(matches) != 1:
            raise RuntimeError("第一站正式工作紀錄尚未完成或無法唯一對應本案與車輛，尚未新增民力資料。")
        record = matches[0]
        if not str(record.get("record_id") or "").isdigit():
            raise RuntimeError("第一站缺少正式紀錄識別，尚未新增民力資料。")
        if not volunteer_in_status(str(record.get("status") or ""), request.volunteer_assist_member_name):
            raise RuntimeError("第一站正式工作紀錄尚未確認本次協勤人員，尚未新增民力資料。")
        return dict(record, case_id=request.case_id)
    finally:
        _quit_driver(driver)


def lookup_synced_credential_id_number(artifacts_dir: Path, lookup_range: str = "24h") -> SyncedCredentialIdLookupResult:
    credentials = list_saved_duty_automation_credentials()
    if not credentials:
        return SyncedCredentialIdLookupResult(False, "missing_synced_credential", "missing synced credential")
    missing = [row for row in credentials if not row.id_number.strip()]
    if not missing:
        return SyncedCredentialIdLookupResult(True, "already_has_id_number", "saved credentials already have id numbers")

    known_names = [row.name.strip() for row in credentials]
    names = tuple(
        name for row in missing if (name := row.name.strip()) and known_names.count(name) == 1
    )
    lookup = query_duty_emergency_cases(artifacts_dir, lookup_range=lookup_range, personnel_names=names)
    proposed = {}
    for credential in missing:
        name = credential.name.strip()
        roster_matches = lookup.personnel_ids.get(name, set()) if name in names else set()
        if len(roster_matches) > 1:
            continue
        id_number = next(iter(roster_matches), "") or _id_number_from_cases_for_credential(
            lookup.cases, credential, match_name=(name in names),
        )
        if id_number:
            proposed[credential.user_id] = id_number
    saved = fill_missing_saved_credential_id_numbers(proposed)
    if saved:
        return SyncedCredentialIdLookupResult(
            True, "id_number_saved", "saved credential id numbers filled", next(iter(saved.values())),
            lookup.path,
        )
    if not lookup.ok:
        return SyncedCredentialIdLookupResult(False, lookup.status, lookup.detail, output_path=lookup.path)
    return SyncedCredentialIdLookupResult(
        False, "id_number_not_found", "no unambiguous personnel id number found", output_path=lookup.path,
    )


_ID_NUMBER_IN_TEXT_RE = re.compile(r"(?<![A-Z0-9])([A-Z][1289]\d{8})(?![A-Z0-9])", re.IGNORECASE)
_PERSONNEL_SEPARATOR_RE = re.compile(r"[\r\n,，、;；]+")


def _id_number_from_cases_for_credential(
    cases: list[dict[str, object]], credential: DutyCredential, *, match_name: bool = True,
) -> str:
    matches = set()
    name = credential.name.strip() if match_name else ""
    for case in cases:
        hidden = _personnel_parts(case.get("personnel_hidden_raw"))
        visible = _personnel_parts(case.get("personnel_raw"))
        # The original form fields are parallel lists. Keep empty positions when comparing them.
        if (
            name and len(hidden) == len(visible) and all(visible)
            and all(_ID_NUMBER_IN_TEXT_RE.fullmatch(part) for part in hidden)
        ):
            matches.update(number.upper() for number, person in zip(hidden, visible) if person == name)
        for segment in (*hidden, *(visible or _personnel_parts(case.get("personnel")))):
            if _segment_matches_credential(segment, credential, name):
                matches.update(number.upper() for number in _ID_NUMBER_IN_TEXT_RE.findall(segment))
    return next(iter(matches)) if len(matches) == 1 else ""


def _personnel_parts(value: object) -> list[str]:
    if not value:
        return []
    raw_values = value if isinstance(value, list) else [value]
    return [part.strip() for raw in raw_values for part in _PERSONNEL_SEPARATOR_RE.split(str(raw or ""))]


def _segment_matches_credential(segment: str, credential: DutyCredential, name: str) -> bool:
    user_id = credential.user_id.strip()
    if user_id and re.search(rf"(?<![\w-]){re.escape(user_id)}(?![\w-])", segment, re.IGNORECASE):
        return True
    return bool(name and re.search(rf"(?<![\u3400-\u9fff]){re.escape(name)}(?![\u3400-\u9fff])", segment))


def import_duty_case(artifacts_dir: Path, case_id: str) -> DutyCaseImportResult:
    output_dir = artifacts_dir / "cases"
    output_dir.mkdir(parents=True, exist_ok=True)
    output_path = output_dir / "selected.json"
    selected: dict[str, object] = {"case_id": case_id}
    selected.update(_case_from_latest(output_dir / "latest.json", case_id))
    try:
        driver = _create_driver(
            artifacts_dir,
            profile_name="case_lookup_profile",
            debugger_port=CASE_LOOKUP_DEBUGGER_PORT,
            attach_existing=True,
        )
        _set_window_size_if_enabled(driver, "case_import")
        driver.implicitly_wait(2)
        if not _try_switch_to_window_containing(driver, case_id):
            _open_case_query(driver)
            if not _try_switch_to_window_containing(driver, case_id):
                raise WebDriverException(f"case not found: {case_id}")
        if not _click_case_choose(driver, case_id):
            raise WebDriverException(f"case not found: {case_id}")
        time.sleep(1.5)
        _switch_to_work_log_form(driver)
        selected.update(_extract_selected_case_form(driver))
        _save_artifacts(driver, artifacts_dir / "selenium", case_id, "selected_case")
        payload = {
            "status": "case_imported",
            "detail": "\u5df2\u7531\u6848\u4ef6\u5e36\u5165\u5de5\u4f5c\u7d00\u9304\u9801\uff0c\u4e26\u8b80\u53d6\u670d\u52e4\u4eba\u54e1\u3002",
            "updated_at": datetime.now().isoformat(timespec="seconds"),
            "selected_case": selected,
        }
        output_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        return DutyCaseImportResult(True, payload["status"], payload["detail"], selected, output_path)
    except WebDriverException as exc:
        payload = {
            "status": "case_import_failed",
            "detail": f"\u6848\u4ef6\u5e36\u5165\u5931\u6557\uff1a{exc}",
            "updated_at": datetime.now().isoformat(timespec="seconds"),
            "selected_case": selected,
        }
        output_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        return DutyCaseImportResult(False, payload["status"], payload["detail"], selected, output_path)


def _case_from_latest(path: Path, case_id: str) -> dict[str, str]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    for item in payload.get("cases") or []:
        if str(item.get("case_id") or "") == case_id:
            return {str(key): str(value or "") for key, value in dict(item).items()}
    return {}


def _case_lookup_payload(status: str, detail: str, cases: list[dict[str, str]]) -> dict[str, object]:
    return {
        "status": status,
        "detail": detail,
        "updated_at": datetime.now().isoformat(timespec="seconds"),
        "cases": cases,
    }


def _case_lookup_timeout_seconds() -> int:
    try:
        return max(30, int(os.getenv("CASE_LOOKUP_TIMEOUT_SECONDS", "120")))
    except ValueError:
        return 120


def _case_lookup_command_timeout_seconds() -> int:
    try:
        return max(10, int(os.getenv("CASE_LOOKUP_COMMAND_TIMEOUT_SECONDS", "20")))
    except ValueError:
        return 20


def _set_case_lookup_driver_timeouts(driver: webdriver.Chrome) -> None:
    timeout = _case_lookup_command_timeout_seconds()
    try:
        set_page_timeout = getattr(driver, "set_page_load_timeout", None)
        set_script_timeout = getattr(driver, "set_script_timeout", None)
        if callable(set_page_timeout):
            set_page_timeout(timeout)
        if callable(set_script_timeout):
            set_script_timeout(timeout)
    except WebDriverException as exc:
        print(f"[case_lookup] step=timeout_setup_skipped reason={_short_webdriver_error(exc)}", flush=True)


def _check_case_lookup_deadline(deadline: float, stage: str) -> None:
    if time.monotonic() > deadline:
        raise TimeoutException(f"{stage} exceeded {_case_lookup_timeout_seconds()} seconds")


def _case_lookup_log_step(step: str, **fields: object) -> None:
    suffix = "".join(f" {key}={str(value).replace(' ', '_')}" for key, value in fields.items())
    print(f"[case_lookup] step={step}{suffix}", flush=True)


def _previous_case_details(path: Path) -> dict[str, dict[str, object]]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    details: dict[str, dict[str, object]] = {}
    for item in payload.get("cases") or []:
        case = dict(item)
        case_id = str(case.get("case_id") or "")
        if case_id:
            details[case_id] = case
    return details


def _acquire_selenium_session(label: str) -> bool:
    timeout = int(os.getenv("SELENIUM_SESSION_LOCK_TIMEOUT_SECONDS", "180"))
    print(f"[selenium] waiting for session lock: {label}", flush=True)
    if not _SELENIUM_SESSION_LOCK.acquire(timeout=timeout):
        raise WebDriverException(f"selenium is busy for more than {timeout} seconds: {label}")
    print(f"[selenium] acquired session lock: {label}", flush=True)
    return True


def _release_selenium_session(label: str) -> None:
    _SELENIUM_SESSION_LOCK.release()
    print(f"[selenium] released session lock: {label}", flush=True)


def _set_window_size_if_enabled(driver: webdriver.Chrome, label: str) -> None:
    raw = os.getenv("SELENIUM_SET_WINDOW_SIZE", "false").strip().lower()
    if raw in {"0", "false", "no", "off"}:
        return
    try:
        driver.set_window_size(1280, 900)
    except WebDriverException as exc:
        print(f"[{label}] set_window_size skipped: {exc}", flush=True)


def _write_json_atomic(path: Path, payload: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f"{path.name}.tmp")
    tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp_path.replace(path)


def _quit_driver(driver: webdriver.Chrome | None) -> None:
    if driver is None:
        return
    quit_driver = getattr(driver, "quit", None)
    if not callable(quit_driver):
        return
    try:
        quit_driver()
    except Exception as exc:
        print(f"[selenium] driver quit skipped: {exc}", flush=True)


def _create_driver(
    artifacts_dir: Path,
    profile_name: str = "duty_work_log_profile",
    debugger_port: int | None = None,
    attach_existing: bool = False,
    headless: bool = False,
    fresh_session: bool = False,
) -> webdriver.Chrome:
    remote_url = os.getenv("SELENIUM_REMOTE_URL", "").strip()
    if remote_url:
        _wait_for_remote_selenium(remote_url)
        options = _remote_browser_options()
        page_timeout = int(os.getenv("SELENIUM_PAGE_LOAD_TIMEOUT_SECONDS", "45"))
        command_timeout = int(os.getenv("SELENIUM_REMOTE_COMMAND_TIMEOUT_SECONDS", "120"))
        driver = _create_remote_driver_with_retry(remote_url, options, command_timeout)
        driver.set_page_load_timeout(page_timeout)
        driver.set_script_timeout(page_timeout)
        return driver

    background = worker_browser_in_background() and not headless
    if attach_existing and debugger_port and not headless and not background:
        existing = _connect_existing_chrome(debugger_port)
        if existing:
            page_timeout = int(os.getenv("SELENIUM_PAGE_LOAD_TIMEOUT_SECONDS", "45"))
            existing.set_page_load_timeout(page_timeout)
            existing.set_script_timeout(page_timeout)
            return existing

    options = Options()
    if headless:
        for arg in _chrome_headless_args():
            options.add_argument(arg)
        options.add_argument("--window-size=1280,900")
    elif background:
        options.add_argument("--window-size=1280,900")
    else:
        options.add_argument("--start-maximized")
    add_worker_chrome_options(options)
    options.add_argument("--no-sandbox")
    options.add_argument("--disable-dev-shm-usage")
    _cleanup_stale_profiles_for_driver(profile_name)
    user_data_dir = _profile_dir(profile_name)
    options.add_argument(f"--user-data-dir={user_data_dir}")
    if debugger_port and not headless and not background:
        options.add_argument(f"--remote-debugging-port={debugger_port}")
    if fresh_session:
        try:
            cleanup_worker_chrome_residue(options, f"{profile_name} fresh session")
        except OSError as exc:
            print(f"[selenium] fresh session residue cleanup skipped: {_short_webdriver_error(exc)}", flush=True)
    if not fresh_session and not headless and os.getenv("SELENIUM_DETACH", "true").strip().lower() not in {"0", "false", "no", "off"}:
        options.add_experimental_option("detach", True)
    driver = _create_local_driver_with_retry(options)
    if not headless:
        schedule_driver_auto_close(driver, profile_name)
    page_timeout = int(os.getenv("SELENIUM_PAGE_LOAD_TIMEOUT_SECONDS", "45"))
    driver.set_page_load_timeout(page_timeout)
    driver.set_script_timeout(page_timeout)
    return driver


def _create_local_driver_with_retry(options: Options) -> webdriver.Chrome:
    attempts = int(os.getenv("SELENIUM_LOCAL_SESSION_ATTEMPTS", "2"))
    last_error: Exception | None = None
    for attempt in range(1, max(attempts, 1) + 1):
        try:
            if attempts > 1:
                print(f"[selenium] creating local chrome session attempt {attempt}/{attempts}", flush=True)
            return create_webdriver_chrome_with_timeout(options, factory=webdriver.Chrome)
        except (ChromeStartTimeoutError, WebDriverException, OSError) as exc:
            last_error = exc
            if not _is_local_chrome_startup_error(exc):
                raise
            print(f"[selenium] local chrome session attempt {attempt} failed: {_short_webdriver_error(exc)}", flush=True)
            try:
                cleanup_worker_chrome_residue(options, "local selenium")
            except OSError as cleanup_exc:
                print(f"[selenium] local selenium residue cleanup skipped: {_short_webdriver_error(cleanup_exc)}", flush=True)
            try:
                cleanup_runtime_profiles_for_startup_failure(_worker_user_data_paths(options))
            except OSError as cleanup_exc:
                print(f"[selenium] local selenium profile cleanup skipped: {_short_webdriver_error(cleanup_exc)}", flush=True)
            if attempt >= attempts:
                break
            time.sleep(2)
    raise WebDriverException(f"local chrome session failed after {attempts} attempts: {_short_webdriver_error(last_error)}")


def _is_local_chrome_startup_error(exc: Exception) -> bool:
    if isinstance(exc, ChromeStartTimeoutError):
        return True
    if _is_invalid_argument_oserror(exc):
        return True
    message = str(exc).lower()
    startup_markers = (
        "from chrome not reachable",
        "chrome not reachable",
        "session not created",
        "devtoolsactiveport file doesn't exist",
    )
    return any(marker in message for marker in startup_markers)


def _is_invalid_argument_oserror(exc: Exception) -> bool:
    if not isinstance(exc, OSError):
        return False
    message = str(exc).lower()
    return getattr(exc, "errno", None) in {22, errno.ENOSPC} or "invalid argument" in message or "no space left" in message


def _short_webdriver_error(exc: Exception | None) -> str:
    if exc is None:
        return "unknown error"
    first_line = str(exc).strip().splitlines()[0] if str(exc).strip() else exc.__class__.__name__
    return first_line[:240]


def _remote_browser_options() -> Options | FirefoxOptions:
    browser = os.getenv("SELENIUM_BROWSER", "chromium").strip().lower()
    headless = os.getenv("SELENIUM_HEADLESS", "true").strip().lower() not in {"0", "false", "no", "off"}
    if browser == "firefox":
        options = FirefoxOptions()
        if headless:
            options.add_argument("-headless")
        options.add_argument("--width=1280")
        options.add_argument("--height=900")
        return options

    options = Options()
    if headless:
        for arg in _chrome_headless_args():
            options.add_argument(arg)
    options.add_argument("--window-size=1280,900")
    options.add_argument("--disable-popup-blocking")
    options.add_argument("--no-sandbox")
    options.add_argument("--disable-dev-shm-usage")
    options.add_argument("--no-first-run")
    options.add_argument("--no-default-browser-check")
    return options


def _chrome_headless_arg() -> str:
    return next((arg for arg in _chrome_headless_args() if "headless" in arg.lower()), "--headless=new")


def _chrome_headless_args() -> list[str]:
    raw = os.getenv("SELENIUM_HEADLESS_ARG", "").strip()
    args = shlex.split(raw) if raw else []
    if not any("headless" in arg.lower() for arg in args):
        args.insert(0, "--headless=new")
    return args


def _create_remote_driver_with_retry(remote_url: str, options: Options | FirefoxOptions, command_timeout: int) -> webdriver.Chrome:
    attempts = int(os.getenv("SELENIUM_REMOTE_SESSION_ATTEMPTS", "2"))
    browser = os.getenv("SELENIUM_BROWSER", "chromium").strip().lower()
    last_error: Exception | None = None
    for attempt in range(1, max(attempts, 1) + 1):
        try:
            print(
                f"[selenium] creating remote {browser} session attempt {attempt}/{attempts} timeout={command_timeout}",
                flush=True,
            )
            client_config = ClientConfig(remote_server_addr=remote_url, timeout=command_timeout)
            return webdriver.Remote(command_executor=remote_url, options=options, client_config=client_config)
        except Exception as exc:
            last_error = exc
            print(f"[selenium] remote {browser} session attempt {attempt} failed: {exc}", flush=True)
            if attempt < attempts:
                time.sleep(5)
    raise WebDriverException(f"remote {browser} session failed after {attempts} attempts: {last_error}")


def _wait_for_remote_selenium(remote_url: str) -> None:
    timeout = int(os.getenv("SELENIUM_REMOTE_READY_TIMEOUT_SECONDS", "180"))
    status_url = remote_url.rstrip("/")
    if status_url.endswith("/wd/hub"):
        status_url = status_url[:-7]
    status_url = f"{status_url}/status"
    deadline = time.time() + timeout
    last_error: Exception | None = None
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(status_url, timeout=5) as response:
                if response.status == 200:
                    return
        except Exception as exc:
            last_error = exc
        time.sleep(2)
    raise WebDriverException(f"remote selenium not ready: {last_error}")


def _connect_existing_chrome(debugger_port: int) -> webdriver.Chrome | None:
    options = Options()
    options.add_experimental_option("debuggerAddress", f"127.0.0.1:{debugger_port}")
    try:
        return create_webdriver_chrome_with_timeout(options, factory=webdriver.Chrome)
    except (ChromeStartTimeoutError, WebDriverException):
        return None


def cleanup_stale_selenium_profiles(
    profile_root: Path | None = None,
    max_age_hours: float | None = None,
    skip_profile_names: set[str] | None = None,
) -> list[Path]:
    return cleanup_stale_runtime_profiles(profile_root, max_age_hours, skip_profile_names=skip_profile_names)


def _cleanup_stale_profiles_for_driver(profile_name: str) -> None:
    cleanup_stale_selenium_profiles(runtime_profile_root(), skip_profile_names={profile_name})


def _selenium_profile_cleanup_max_age_hours() -> float:
    try:
        return max(float(os.getenv("SELENIUM_PROFILE_CLEANUP_MAX_AGE_HOURS", "4")), 0.0)
    except ValueError:
        return 4.0


def _is_generated_selenium_profile(profile_name: str) -> bool:
    return profile_name in _GENERATED_SELENIUM_PROFILE_NAMES or profile_name.startswith(_GENERATED_SELENIUM_PROFILE_PREFIXES)


def _profile_has_active_lock(profile_dir: Path) -> bool:
    return any((profile_dir / name).exists() for name in _CHROME_PROFILE_LOCK_NAMES)


def _profile_root() -> Path:
    return runtime_profile_root()


def _profile_dir(profile_name: str) -> Path:
    return runtime_profile_dir(profile_name)


def _open_duty_work_log_case_picker(
    driver: webdriver.Chrome,
    request: AmbulanceReturnRequest,
    output_dir: Path,
    summary_path: Path,
) -> SeleniumRunResult:
    if not _ensure_duty_login(driver, request):
        _save_artifacts(driver, output_dir, request.task_id, "duty_login")
        return SeleniumRunResult(
            ok=True,
            status="needs_duty_login",
            detail="\u5df2\u5728\u672c\u6a5f Chrome \u958b\u555f\u6d88\u9632\u52e4\u52d9\u767b\u5165\u9801\uff1b\u8acb\u767b\u5165\u5f8c\u518d\u56de\u7db2\u9801\u6309\u4e00\u6b21\u555f\u52d5\u6d41\u7a0b\u3002",
            summary_path=summary_path,
        )

    driver.get(_ap_url(DUTY_WORK_LOG_AP))
    _click_by_text_or_id(driver, ["_btnInsert"], ["\u65b0\u589e"])
    _click_by_text_or_id(driver, ["_btnReCallntman"], ["\u7531\u6848\u4ef6\u5e36\u5165"])
    _switch_to_window_containing(driver, "_txtSDATE")
    _save_artifacts(driver, output_dir, request.task_id, "duty_case_picker")
    return SeleniumRunResult(
        ok=True,
        status="case_picker_opened",
        detail="\u5df2\u5728\u672c\u6a5f Chrome \u958b\u5230\u6848\u4ef6\u8cc7\u6599\u67e5\u8a62\uff1b\u8acb\u4eba\u5de5\u78ba\u8a8d\u6848\u4ef6\u5f8c\u6309\u8a72\u5217\u300c\u9078\u64c7\u300d\u3002\u9078\u5b8c\u5f8c\u7a0b\u5f0f\u4e0b\u4e00\u6b65\u6703\u88dc\u586b\u52e4\u52d9\u9805\u76ee\u3001\u4e8b\u7531\u8207\u8655\u7406\u60c5\u5f62\u3002",
        summary_path=summary_path,
    )


def _prepare_duty_work_log_form(
    driver: webdriver.Chrome,
    request: AmbulanceReturnRequest,
    output_dir: Path,
    summary_path: Path,
    cancel_check: Callable[[], None] | None = None,
    progress: Callable[[str], None] | None = None,
) -> SeleniumRunResult:
    _report_progress(progress, "登入勤務系統")
    if not _ensure_duty_login(driver, request):
        _save_artifacts(driver, output_dir, request.task_id, "duty_login")
        return SeleniumRunResult(
            ok=True,
            status="needs_duty_login",
            detail="已在公務電腦 worker Chrome 開啟消防勤務登入頁，但目前尚未登入；請在 worker GUI 手動登入一次。",
            summary_path=summary_path,
        )

    _report_progress(progress, "查詢既有工作紀錄")
    query_started_at = time.monotonic()
    try:
        for attempt in range(2):
            try:
                existing = _query_duty_work_logs(driver, request, cancel_check=cancel_check)
                break
            except TimeoutException as exc:
                if attempt:
                    raise
                reason = compact_failure_text(exc.msg or "等待勤務查詢頁或結果逾時")
                _report_progress(progress, f"既有工作紀錄查詢逾時，重新查詢一次（尚未新增）：{reason}")
    except TaskCancellationError:
        raise
    except (WebDriverException, RuntimeError, ValueError) as exc:
        reason = (exc.msg or "工作紀錄查詢逾時（已重查一次）") if isinstance(exc, TimeoutException) else str(exc)
        if isinstance(exc, WebDriverException):
            reason = _detail_with_failure_evidence(
                reason, driver, output_dir, request, "duty_work_log", exc,
                _ap_url(DUTY_WORK_LOG_AP), query_started_at,
            )
            if isinstance(exc, TimeoutException) and exc.msg and exc.msg not in reason:
                reason = f"{compact_failure_text(exc.msg)}；{reason}"
        return SeleniumRunResult(
            ok=False,
            status="duty_work_log_failed",
            detail=f"查詢既有工作紀錄失敗；勤務紀錄新增前無法確認是否已有相同案件與車輛：{reason}；暫停新增，避免重複。",
            summary_path=summary_path,
        )
    if existing:
        _report_progress(progress, "核對既有工作紀錄")
        record_ids = "、".join(str(record.get("record_id") or "未知") for record in existing)
        try:
            _verify_entry_readback(
                "勤務紀錄", lambda: _verify_saved_duty_work_log(driver, request, cancel_check=cancel_check), progress,
            )
        except TaskCancellationError:
            raise
        except (WebDriverException, RuntimeError, ValueError) as exc:
            reason = str(exc)
            if isinstance(exc, WebDriverException):
                reason = _detail_with_failure_evidence(
                    reason, driver, output_dir, request, "duty_work_log", exc,
                    _ap_url(DUTY_WORK_LOG_AP), query_started_at,
                )
            return SeleniumRunResult(
                ok=False,
                status="duty_work_log_failed",
                detail=f"勤務紀錄已存在（正式編號：{record_ids}），核對既有工作紀錄失敗：{reason}；尚未新增或儲存，不會重複登打。",
                summary_path=summary_path,
            )
        return SeleniumRunResult(
            ok=True, status="duty_work_log_saved",
            detail=f"勤務紀錄已存在（正式編號：{record_ids}），已重新查詢確認登打，未新增或儲存。",
            summary_path=summary_path,
        )

    _report_progress(progress, "新增工作紀錄")
    driver.get(_ap_url(DUTY_WORK_LOG_AP))
    _click_by_text_or_id(driver, ["_btnInsert"], ["\u65b0\u589e"])
    _report_progress(progress, "由案件帶入")
    _click_by_text_or_id(driver, ["_btnReCallntman"], ["\u7531\u6848\u4ef6\u5e36\u5165"])
    _switch_to_window_containing(driver, "_txtSDATE")
    case_query_start_at = _case_query_start_at(request)
    _report_progress(progress, "查詢案件")
    _set_case_query_date_range(driver, lookup_range="24h", start_at=case_query_start_at)
    _click_query_if_present(driver)
    cases = _extract_all_emergency_cases(driver)
    case = _match_case_for_request(cases, request)
    if not case:
        _save_artifacts(driver, output_dir, request.task_id, "duty_case_picker")
        query_range_label = (
            f"{case_query_start_at:%Y/%m/%d %H:%M} 起至目前"
            if case_query_start_at is not None
            else "前 24 小時"
        )
        return SeleniumRunResult(
            ok=False,
            status="duty_case_not_found",
            detail=f"未在案件查詢區間（{query_range_label}）找到符合時間={request.case_time}、地址={request.case_address} 的案件；已保存查詢頁截圖。",
            summary_path=summary_path,
        )
    _report_progress(progress, "選取案件")
    if not _click_case_choose(driver, case["case_id"]):
        _save_artifacts(driver, output_dir, request.task_id, "duty_case_picker")
        return SeleniumRunResult(
            ok=False,
            status="duty_case_choose_failed",
            detail=f"找到案件但無法按選擇：{case.get('category')} {case.get('address')}",
            summary_path=summary_path,
        )
    _switch_to_work_log_form_for_case(driver, case)
    _report_progress(progress, "填寫勤務資料")
    fill_result = _fill_duty_work_log_values(driver, request)
    _save_artifacts(driver, output_dir, request.task_id, "duty_work_log_prefilled")
    if fill_result:
        detail = f"消防勤務工作紀錄已預填但有欄位未確認：{', '.join(fill_result)}。已保存截圖，不會自動儲存。"
        status = "duty_work_log_failed" if _save_duty_work_log_enabled() else "duty_work_log_prefill_partial"
    elif _save_duty_work_log_enabled():
        expected = _duty_work_log_snapshot(driver)
        _report_progress(progress, "儲存")
        signed_out_after_save = False
        try:
            save_result = _click_duty_work_log_save(driver, cancel_check=cancel_check)
        except UnexpectedAlertPresentException as exc:
            if not _duty_work_log_login_interrupted(driver, exc):
                raise
            signed_out_after_save = True
            save_result = {}
        time.sleep(1.5)
        _save_artifacts(driver, output_dir, request.task_id, "duty_work_log_saved")
        confirmation_messages = [
            str(save_result.get(key) or "").strip()
            for key in ("alert", "reason")
            if str(save_result.get(key) or "").strip()
        ]
        confirmation = _save_confirmation_state(*confirmation_messages)
        signed_out_after_save = signed_out_after_save or any(
            _duty_work_log_logout_notice(message) for message in confirmation_messages
        )
        if not signed_out_after_save:
            try:
                signed_out_after_save = _duty_work_log_page_signed_out(driver)
            except UnexpectedAlertPresentException as exc:
                signed_out_after_save = _duty_work_log_login_interrupted(driver, exc)
                if not signed_out_after_save:
                    raise
            except WebDriverException:
                pass
        _report_progress(progress, "確認勤務紀錄")
        if signed_out_after_save or (save_result.get("ok") and confirmation != "failure"):
            try:
                detail = _verify_entry_readback(
                    "勤務紀錄",
                    lambda: _verify_saved_duty_work_log(driver, request, expected, cancel_check=cancel_check),
                    progress,
                )
                status = "duty_work_log_saved"
            except TaskCancellationError:
                raise
            except (WebDriverException, RuntimeError, ValueError) as exc:
                detail = str(exc)
                if signed_out_after_save or isinstance(exc, _DutyWorkLogSessionRecoveryError):
                    detail = f"勤務網站登入失效。已嘗試儲存，但未能回查確認：{detail}。未再次送出。"
                status = "duty_work_log_failed"
        else:
            reason = save_result.get("reason") or save_result.get("alert") or "unknown"
            detail = f"消防勤務工作紀錄已預填，但儲存未成功：{reason}。"
            status = "duty_work_log_save_failed"
    else:
        detail = "消防勤務工作紀錄已預填勤務項目、事由、處理情形，未按儲存。"
        status = "duty_work_log_prefilled"
    return SeleniumRunResult(ok=not status.endswith("_failed"), status=status, detail=detail, summary_path=summary_path)


def _work_log_text(value: object) -> str:
    return html.unescape(re.sub(r"<br\s*/?>", "\n", str(value or ""), flags=re.I)).replace("\r\n", "\n").strip()


def _work_log_vehicle_labels(status: str, known_vehicles: set[str], unit: str = "") -> set[str]:
    lines = status.splitlines() or [""]
    # Some disaster action notes repeat the numbered vehicle assignments verbatim.
    if len(lines) > 1 and lines[0].startswith("1.") and lines[1].startswith("2."):
        repeated = lines[1][2:].strip()
        if repeated == lines[0].strip():
            lines = [lines[0], *lines[2:]]
    first_line = re.sub(r"^\s*\d+\.\s*", "", lines[0]).strip()
    short_vehicle = re.fullmatch(r"(\d{1,3})車\s*[*＊:：]\s*([^\s*＊:：/、，,]+)", first_line)
    if short_vehicle:
        if any(re.search(r"(?:^|\s)(?:\d+\.\s*)?(?:[\u4e00-\u9fffA-Za-z]+\d{1,3}(?:車)?(?:司機)?\s*[*＊:：/]|\d{1,3}車\s*[*＊:：])", line)
               for line in lines[1:]):
            raise RuntimeError("同案件已有工作紀錄，但車輛分列格式無法確認")
        labels = {label for label in known_vehicles
                  if re.fullmatch(r"[\u4e00-\u9fffA-Za-z]+" + re.escape(short_vehicle.group(1)), label)}
        if (not short_vehicle.group(2).strip() or len(labels) != 1
                or unit != re.sub(r"\d+$", "", next(iter(labels))) + "分隊"):
            raise RuntimeError("同案件已有工作紀錄，但縮寫車輛或單位無法確認")
        return labels
    if any(re.match(r"^[^\s/]+\s*/", line.strip()) for line in lines):
        vehicles = set()
        prefix_end = len(lines)
        for index in range(len(lines) - 1, -1, -1):
            match = re.fullmatch(r"([^\s/:：]+)\s*/\s*([^/:：]+)", lines[index].strip())
            if not match:
                break
            label = match.group(1)
            if not match.group(2).strip() or (label not in known_vehicles
                    and not re.fullmatch(r"[\u4e00-\u9fffA-Za-z]+\d{1,3}", label)):
                raise RuntimeError("同案件已有工作紀錄，但無法確認車輛")
            vehicles.add(label)
            prefix_end = index
        for line in lines[:prefix_end]:
            if re.match(r"^[^\s/]+\s*/", line.strip()):
                raise RuntimeError("同案件已有工作紀錄，但車輛分列格式無法確認")
            for extra in re.finditer(r"(?:^|[\s、])(?:\d+\.)?([^\s:：]+?)(?:司機)?\s*[:：]", line):
                label = extra.group(1)
                if label in known_vehicles or re.fullmatch(r"[\u4e00-\u9fffA-Za-z]+\d{1,3}", label):
                    raise RuntimeError("同案件已有工作紀錄，但車輛分列格式無法確認")
        if not vehicles:
            raise RuntimeError("同案件已有工作紀錄，但無法確認車輛")
        return vehicles
    first_line = re.sub(r"^\s*\d+\.\s*", "", lines[0]).strip()
    for line in lines[1:]:
        for extra in re.finditer(r"(?:^|[\s、])(?:\d+\.)?([^\s:：]+?)(?:司機)?\s*[:：]", line):
            label = extra.group(1)
            if label in known_vehicles or re.fullmatch(r"[\u4e00-\u9fffA-Za-z]+\d{1,3}", label):
                raise RuntimeError("同案件已有工作紀錄，但車輛分列格式無法確認")
    assignments = re.split(r"、|\s+(?=[^\s:：]+\s*[:：])", first_line)
    vehicles = set()
    for assignment in assignments:
        match = re.fullmatch(r"([^\s:：、]+?)(?:司機)?\s*[:：]\s*([^:：、]+)", assignment.strip())
        if not match or not match.group(2).strip():
            raise RuntimeError("同案件已有工作紀錄，但無法確認車輛")
        label = match.group(1)
        if label == "指揮官":
            continue
        if label not in known_vehicles and not re.fullmatch(r"[\u4e00-\u9fffA-Za-z]+\d{1,3}", label):
            raise RuntimeError("同案件已有工作紀錄，但無法確認車輛")
        vehicles.add(label)
    if not vehicles:
        raise RuntimeError("同案件已有工作紀錄，但無法確認車輛")
    return vehicles


def _ems_work_log_identity(record: dict[str, str], expected_vehicles: set[str]) -> tuple[str, str, set[tuple[str, str]]] | None:
    date_time = re.fullmatch(
        r"(\d{7}|\d{4}[/\-]\d{2}[/\-]\d{2})[ \t]+([01][0-9]|2[0-3]):([0-5][0-9])(?::[0-5][0-9])?",
        record["work_at"],
    )
    locations = re.findall(r"(?m)^[ \t]*地點[ \t]*[:：][ \t]*([^\n]+)", record["description"])
    if not date_time or len(locations) != 1:
        return None
    day = parse_case_date(date_time.group(1))
    address = clean_case_address(locations[0])
    if day is None or not address:
        return None
    labels = "|".join(re.escape(vehicle) for vehicle in sorted(expected_vehicles))
    assignments = set(re.findall(
        rf"(?:^|[\s、,，])(?:\d+\.\s*)?({labels})(?:車)?(?:司機)?\s*[:：/＊*]\s*([^\s:：/＊*、,，]+)",
        record["status"],
    ))
    if not assignments:
        return None
    return day.strftime("%Y%m%d") + date_time.group(2) + date_time.group(3), address, assignments


def _manual_work_log_matches_request(record: dict[str, str], request: AmbulanceReturnRequest) -> bool:
    # An unlinked manual EMS entry needs independent case and crew evidence.
    if request.service_type != "ems" or len(request.effective_vehicle_entries()) != 1:
        return False
    unit = re.sub(r"\d+$", "", request.vehicle) + "分隊"
    address = re.search(r"(?:^|\n)地點\s*[:：]\s*([^\n]+)", record["description"])
    if record["unit"] != unit or not address or address.group(1).strip() != request.case_address.strip():
        return False
    work_time = re.fullmatch(r"(\d{3})(\d{2})(\d{2}) (\d{2}):(\d{2})", record["work_at"])
    if not work_time:
        return False
    try:
        year, month, day, hour, minute = map(int, work_time.groups())
        work_at = datetime(year + 1911, month, day, hour, minute)
        case_at = datetime.strptime(request.case_id[:12], "%Y%m%d%H%M")
    except ValueError:
        return False
    if work_at.date() != case_at.date() or abs((work_at - case_at).total_seconds()) > 300:
        return False
    expected_crew = {name.strip() for name in request.personnel if name.strip()}
    actual_crew = {name for name in re.split(r"[,，、\s]+", record["personnel"]) if name}
    if not request.driver or request.driver not in expected_crew:
        raise RuntimeError("同地址與出勤時間有人工工作紀錄，但任務駕駛不明；請人工核對")
    status_lines = record["status"].split("\n")
    if any(re.match(r"^\s*(?:\d+\.\s*)?(?:駕駛(?:員)?|[\u4e00-\u9fffA-Za-z]+\d{1,3}(?:車)?(?:司機)?\s*[*＊:：/]|\d{1,3}車\s*[*＊:：/])", line)
           for line in status_lines[1:]):
        raise RuntimeError("同地址與出勤時間有人工工作紀錄，但車輛或駕駛分列無法確認；請人工核對")
    first_line = re.sub(r"^\s*\d+\.\s*", "", status_lines[0]).strip()
    driver = re.fullmatch(r"駕駛(?:員)?\s*[:：]?\s*([^\s:：,，、]+)", first_line)
    if driver and len(expected_crew) >= 2 and len(actual_crew) >= 2:
        # A case's personnel may include both ambulances; its driver identifies this vehicle.
        if (driver.group(1) == request.driver and request.driver in actual_crew
                and actual_crew <= expected_crew):
            return True
        if (driver.group(1) != request.driver and driver.group(1) in actual_crew
                and actual_crew < expected_crew):
            return False
    raise RuntimeError("同地址與出勤時間有人工工作紀錄，但駕駛或完整出勤人員無法確認；請人工核對")


class _DutyWorkLogSessionRecoveryError(WebDriverException):
    """The portal login needed recovery and the read-only query could not finish."""


class _DutyWorkLogSignedOut(WebDriverException):
    """The work log page was replaced by the portal logout notice or login form."""


def _duty_work_log_logout_notice(text: object) -> bool:
    compact = re.sub(r"\s+", "", str(text or "")).casefold()
    return ("被登出系統" in compact and "沒有token" in compact) or bool(
        re.search(r"token[:：]?(?:已被|被|已|遭)?清除|登入狀態(?:已被|被|已)清除", compact)
    )


def _duty_work_log_page_signed_out(driver: webdriver.Chrome) -> bool:
    page = driver.execute_script(
        "return {login: !!document.getElementById('_txtUsername') "
        "&& !!document.getElementById('_txtPassword'), "
        "text: document.body ? document.body.innerText : ''};"
    )
    return isinstance(page, dict) and (page.get("login") is True or _duty_work_log_logout_notice(page.get("text")))


def _duty_work_log_login_interrupted(driver: webdriver.Chrome, error: WebDriverException) -> bool:
    if isinstance(error, _DutyWorkLogSignedOut):
        return True
    if not isinstance(error, UnexpectedAlertPresentException):
        try:
            return _duty_work_log_page_signed_out(driver)
        except UnexpectedAlertPresentException as alert_error:
            error = alert_error
        except WebDriverException:
            return False
    try:
        alert = driver.switch_to.alert
        if not _duty_work_log_logout_notice(alert.text):
            return False
        alert.accept()
    except NoAlertPresentException:
        return _duty_work_log_logout_notice(error.alert_text)
    return True


def _query_duty_work_logs(
    driver: webdriver.Chrome, request: AmbulanceReturnRequest,
    cancel_check: Callable[[], None] | None = None,
    *, query_range: tuple[datetime, datetime] | None = None,
) -> list[dict[str, str]]:
    attempt = 0
    while True:
        try:
            return _query_duty_work_logs_once(driver, request, cancel_check=cancel_check, query_range=query_range)
        except (TimeoutException, UnexpectedAlertPresentException, _DutyWorkLogSignedOut) as exc:
            if cancel_check:
                cancel_check()
            if not _duty_work_log_login_interrupted(driver, exc):
                if attempt and isinstance(exc, TimeoutException):
                    raise _DutyWorkLogSessionRecoveryError(
                        f"勤務網站登入狀態復原後，工作紀錄查詢仍逾時：{exc.msg or '查詢未完成'}"
                    ) from exc
                raise
            if attempt == 2:
                raise _DutyWorkLogSessionRecoveryError("重新載入並登入後，勤務網站仍未恢復登入狀態。") from exc
            if attempt == 1:
                try:
                    logged_in = _ensure_duty_login(driver, request)
                except (TimeoutException, UnexpectedAlertPresentException) as login_error:
                    raise _DutyWorkLogSessionRecoveryError("勤務網站重新登入未完成，已停止工作紀錄查詢。") from login_error
                if not logged_in:
                    raise _DutyWorkLogSessionRecoveryError("勤務網站無法重新登入，已停止工作紀錄查詢。") from exc
            attempt += 1


def _query_duty_work_logs_once(
    driver: webdriver.Chrome, request: AmbulanceReturnRequest,
    cancel_check: Callable[[], None] | None = None,
    *, query_range: tuple[datetime, datetime] | None = None,
) -> list[dict[str, str]]:
    if cancel_check:
        cancel_check()
    case_id = str(request.case_id or "").strip()
    if not re.fullmatch(r"\d{17}", case_id) or not request.vehicle:
        raise ValueError("缺少可辨識的案件編號或車輛")
    day = datetime.strptime(case_id[:8], "%Y%m%d")
    roc_day = f"{day.year - 1911:03d}{day:%m%d}"
    query_values = (roc_day,)
    if query_range is not None:
        start_day, end_day = query_range
        if start_day > end_day or not start_day.date() <= day.date() <= end_day.date():
            raise ValueError("正式工作紀錄查詢範圍未包含本案日期")
        query_values = (f"{start_day.year - 1911:03d}{start_day:%m%d}",
                        f"{end_day.year - 1911:03d}{end_day:%m%d}")
    try:
        driver.get(_ap_url(DUTY_WORK_LOG_AP))
    except TimeoutException as exc:
        raise TimeoutException("開啟工作紀錄查詢頁逾時") from exc

    def query_form_ready(d: webdriver.Chrome) -> bool:
        if d.find_elements(By.ID, "_btnQuery"):
            return True
        if _duty_work_log_page_signed_out(d):
            raise _DutyWorkLogSignedOut("勤務網站顯示已登出或要求重新登入。")
        return False

    WebDriverWait(driver, 12).until(query_form_ready, "工作紀錄查詢頁載入逾時（等待查詢按鈕 _btnQuery）")
    ready = driver.execute_script(
        """
        const values = {_txtSDATE: arguments[0], _txtEDATE: arguments[1] || arguments[0],
          _selSTIMEH: '00', _selSTIMEM: '00', _selETIMEH: '23', _selETIMEM: '59',
          _txtPageNum: '1000', _txtMan: '', _selList: ''};
        if (Object.keys(values).some(id => !document.getElementById(id))) return false;
        for (const [id, value] of Object.entries(values)) document.getElementById(id).value = value;
        return true;
        """, *query_values,
    )
    if not ready:
        raise WebDriverException("工作紀錄查詢欄位不完整")
    if cancel_check:
        cancel_check()
    query_button = driver.find_element(By.ID, "_btnQuery")
    try:
        _click_by_text_or_id(driver, ["_btnQuery"], ["查詢"])
    except TimeoutException as exc:
        raise TimeoutException("送出工作紀錄查詢逾時（點選 _btnQuery）") from exc
    WebDriverWait(driver, 12).until(EC.staleness_of(query_button), "工作紀錄查詢送出後頁面更新逾時（等待原查詢按鈕 _btnQuery 失效）")

    def query_result_ready(d: webdriver.Chrome) -> bool:
        page = d.execute_script(
            "if (document.readyState !== 'complete' || !document.body) return false; "
            "const text = document.body.innerText; "
            "if (!!document.getElementById('_btnQuery') "
            "&& (/QUY-000/.test(text) || /QUY-(?:300|500)\\s*[:：]\\s*查無資料/.test(text))) return true; "
            "return text || false;"
        )
        if isinstance(page, str) and _duty_work_log_logout_notice(page):
            raise _DutyWorkLogSignedOut("查詢工作紀錄時，勤務網站顯示已登出或要求重新登入。")
        return page is True

    WebDriverWait(driver, 30).until(
        query_result_ready, "工作紀錄查詢結果確認逾時（文件未載入完成或未取得查詢完成／查無資料回覆）",
    )
    payload = driver.execute_script(
        """
        const page = document.getElementById('pageSelect');
        const text = document.body.innerText;
        const noRecords = /QUY-(?:300|500)\\s*[:：]\\s*查無資料/.test(text);
        const total = /共\\s*(\\d+)\\s*筆/.exec(text);
        return {pages: page ? (noRecords && !page.options.length ? 1 : page.options.length) : 1,
          total: total ? Number(total[1]) : (noRecords ? 0 : null), no_records: noRecords,
          rows: Array.from(document.querySelectorAll('input[id="_btnUpdate"]'))
            .map(el => String(el.getAttribute('onclick') || ''))};
        """
    )
    if (not isinstance(payload, dict) or int(payload.get("pages", 0)) != 1
            or not isinstance(payload.get("rows"), list) or payload.get("total") != len(payload["rows"])
            or (payload.get("no_records") and payload.get("total") != 0)):
        raise RuntimeError("工作紀錄查詢仍有分頁或回應格式改變，無法確認唯一性")
    item = request.duty_item or ("火警" if request.service_type == "disaster" else "救護")
    target_vehicles = {entry.vehicle for entry in request.effective_vehicle_entries() if entry.vehicle}
    known_vehicles = set(vehicle_ppe_names()) | target_vehicles
    candidates = []
    for action in payload.get("rows", []):
        match = re.fullmatch(r"\s*Submit_SetSelectedRowData\(frm,'wap119\.RPS04060U','(.*)'\);?\s*", str(action), re.S)
        if not match:
            raise RuntimeError("工作紀錄資料列格式改變")
        fields = match.group(1).split("(^w^)")
        if len(fields) < 10 or not fields[0].isdigit():
            raise RuntimeError("工作紀錄缺少正式紀錄編號")
        if fields[1] and fields[1] != case_id:
            continue
        record = dict(zip(("record_id", "case_id", "work_at", "department", "unit", "item",
                           "reason", "description", "status", "personnel"), map(_work_log_text, fields[:10])))
        candidates.append(record)

    comparable = set()
    if request.service_type == "ems" and request.case_address and target_vehicles:
        expected_day = parse_case_date(request.case_date)
        expected_time = normalize_hhmm_local(request.case_time)
        expected_address = clean_case_address(request.case_address)
        expected_assignments = {(entry.vehicle, entry.driver.strip()) for entry in request.effective_vehicle_entries()}
        if (expected_day and expected_address and re.fullmatch(r"(?:[01][0-9]|2[0-3])[0-5][0-9]", expected_time)
                and all(vehicle and name for vehicle, name in expected_assignments)):
            expected = (expected_day.strftime("%Y%m%d") + expected_time,
                        expected_address, expected_assignments)
            matches = []
            for record in candidates:
                if record["item"] != item:
                    continue
                identity = _ems_work_log_identity(record, target_vehicles)
                if identity is not None:
                    comparable.add(record["record_id"])
                    if identity == expected:
                        matches.append(record)
            if matches:
                return matches

    records = []
    for record in candidates:
        if record["record_id"] in comparable:
            if record["case_id"]:
                raise RuntimeError("同案件已有工作紀錄，但出勤日期時間、地點或車輛／司機不符；請人工核對")
            continue
        if not record["case_id"]:
            if record["item"] == item and _manual_work_log_matches_request(record, request):
                records.append(record)
            continue
        if not record["item"]:
            raise RuntimeError("同案件已有工作紀錄，但無法確認勤務項目；請人工核對")
        if record["item"] != item:
            continue
        vehicles = _work_log_vehicle_labels(record["status"], known_vehicles, record["unit"])
        if vehicles & target_vehicles:
            records.append(record)
    return records


def _duty_work_log_snapshot(driver: webdriver.Chrome) -> dict[str, str]:
    result = driver.execute_script(
        """
        function value(id) { const el = document.getElementById(id); return el ? String(el.value || '') : null; }
        function text(id) { const el = document.getElementById(id);
          return el && el.selectedIndex >= 0 ? el.options[el.selectedIndex].text : null; }
        if (['_txtDATE', '_selTIMEH', '_selTIMEM', '_selList', '_selList2', '_areDescription', '_areStatus', '_areMan']
            .some(id => !document.getElementById(id))) return null;
        return {work_at: value('_txtDATE') + ' ' + value('_selTIMEH') + ':' + value('_selTIMEM'),
          item: text('_selList'), reason: value('_selList2') ? text('_selList2') : '', description: value('_areDescription'),
          status: value('_areStatus'), personnel: value('_areMan')};
        """
    )
    if not isinstance(result, dict) or any(value is None for value in result.values()):
        raise WebDriverException("勤務紀錄表單不完整，無法建立儲存核對內容")
    return {key: _work_log_text(value) for key, value in result.items()}


def _verify_saved_duty_work_log(
    driver: webdriver.Chrome, request: AmbulanceReturnRequest, expected: dict[str, str] | None = None,
    cancel_check: Callable[[], None] | None = None,
) -> None:
    records = _query_duty_work_logs(driver, request, cancel_check=cancel_check)
    if len(records) != 1:
        raise RuntimeError("回查未找到唯一的同案件、同車輛工作紀錄")
    saved = records[0]
    target_vehicles = {entry.vehicle for entry in request.effective_vehicle_entries() if entry.vehicle}
    if len(target_vehicles) > 1:
        saved_vehicles = _work_log_vehicle_labels(
            saved["status"], set(vehicle_ppe_names()) | target_vehicles, saved["unit"],
        )
        missing_vehicles = target_vehicles - saved_vehicles
        if missing_vehicles:
            raise RuntimeError("既有工作紀錄未涵蓋全部任務車輛，缺少：" + "、".join(sorted(missing_vehicles)))
    if expected is not None:
        if not expected or any(saved.get(key) != value for key, value in expected.items()):
            raise RuntimeError("回查的勤務內容與儲存前表單不一致")
        return
    # Existing records use the query's identity evidence, without requiring identical form content.
    # Content equality is required solely after this run actually saves a form.


def _open_vehicle_mileage_page(
    driver: webdriver.Chrome,
    request: AmbulanceReturnRequest,
    output_dir: Path,
    update_context: dict[str, object] | None = None,
    cancel_check: Callable[[], None] | None = None,
    progress: Callable[[str], None] | None = None,
    login_request: AmbulanceReturnRequest | None = None,
) -> str:
    try:
        _report_progress(progress, "登入 PPE")
        if not _ensure_ppe_vehicle_mileage_session(driver, login_request or request):
            _save_artifacts(driver, output_dir, request.task_id, "vehicle_mileage_login")
            raise WebDriverException("PPE login did not reach vehicle mileage page")
        detail = _prepare_vehicle_mileage_form(
            driver,
            request,
            output_dir.parent,
            update_context=update_context,
            cancel_check=cancel_check,
            progress=progress,
        )
        _save_artifacts(driver, output_dir, request.task_id, "vehicle_mileage")
    except WebDriverException:
        _save_artifacts(driver, output_dir, request.task_id, "vehicle_mileage_error")
        raise

    return detail


def vehicle_mileage_record_label(request: AmbulanceReturnRequest, artifacts_dir: Path) -> str:
    return str(request.mileage_system_name or "").strip() or vehicle_ppe_names(artifacts_dir).get(request.vehicle, request.vehicle)


def _ensure_ppe_vehicle_mileage_session(driver: webdriver.Chrome, request: AmbulanceReturnRequest | None = None) -> bool:
    return _ensure_ppe_session(
        driver,
        request,
        target_url="https://ppe.tyfd.gov.tw/CarRecord/List",
        wait_for_target=_wait_for_ppe_vehicle_mileage_page,
    )


def _ensure_ppe_fuel_record_session(driver: webdriver.Chrome, request: AmbulanceReturnRequest | None = None) -> bool:
    return _ensure_ppe_session(
        driver,
        request,
        target_url="https://ppe.tyfd.gov.tw/FUC04100/Query",
        wait_for_target=_wait_for_ppe_fuel_record_page,
    )


def _ensure_ppe_session(
    driver: webdriver.Chrome,
    request: AmbulanceReturnRequest | None,
    *,
    target_url: str,
    wait_for_target,
) -> bool:
    credential_attempts = _ppe_credential_attempts(request)
    if not credential_attempts:
        raise WebDriverException("missing PPE login credentials")
    for username, password in credential_attempts:
        driver.get(target_url)
        if wait_for_target(driver, timeout=8):
            return True
        if not _is_ppe_login_page(driver):
            continue
        driver.find_element(By.ID, "Account").clear()
        driver.find_element(By.ID, "Account").send_keys(username)
        driver.find_element(By.ID, "Password").clear()
        driver.find_element(By.ID, "Password").send_keys(password)
        _click_ppe_login(driver)
        if _wait_for_ppe_login_result(driver, timeout=12):
            driver.get(target_url)
        if wait_for_target(driver, timeout=12):
            return True
        time.sleep(1)
    return False


def _ppe_credentials() -> tuple[str, str]:
    attempts = task_login_credential_attempts(None, duty_password=True)
    if attempts:
        credential, _source = attempts[0]
        return credential.user_id, credential.password
    username = os.getenv("PPE_ACCOUNT", "").strip() or os.getenv("DUTY_ACCOUNT", "").strip()
    password = os.getenv("PPE_PASSWORD", "").strip() or os.getenv("DUTY_PASSWORD", "").strip()
    if username and password:
        return username, password
    return "", ""


def _ppe_credential_attempts(request: AmbulanceReturnRequest | None = None) -> list[tuple[str, str]]:
    attempts = [
        (credential.user_id, credential.password)
        for credential, _source in task_login_credential_attempts(request, duty_password=True)
    ]
    if not attempts:
        username = os.getenv("PPE_ACCOUNT", "").strip() or os.getenv("DUTY_ACCOUNT", "").strip()
        password = os.getenv("PPE_PASSWORD", "").strip() or os.getenv("DUTY_PASSWORD", "").strip()
        if username and password:
            attempts.append((username, password))
    deduped: list[tuple[str, str]] = []
    seen: set[str] = set()
    for username, password in attempts:
        if not (username and password):
            continue
        key = username.lower()
        if key in seen:
            continue
        seen.add(key)
        deduped.append((username, password))
    return deduped


def _append_ppe_duty_attempts(attempts: list[tuple[str, str]], candidates: list[str]) -> None:
    for candidate in candidates:
        credential = load_duty_credential([candidate], fallback_user_id="", allow_default=False)
        if credential is not None:
            attempts.append((credential.user_id, credential.password))


def _click_ppe_login(driver: webdriver.Chrome) -> None:
    clicked = driver.execute_script(
        """
        const candidates = [
          document.getElementById('btnSubmit'),
          ...Array.from(document.querySelectorAll('button,input[type=submit],input[type=button]'))
        ].filter(Boolean);
        const target = candidates.find(el => {
          const text = [el.id, el.name, el.value, el.innerText, el.title].map(x => String(x || '')).join(' ');
          return /btnSubmit|確定|登入|Login|Submit/i.test(text);
        });
        if (!target) return false;
        target.click();
        return true;
        """
    )
    if not clicked:
        driver.find_element(By.ID, "Password").submit()


def _match_case_for_request(cases: list[dict[str, str]], request: AmbulanceReturnRequest) -> dict[str, str] | None:
    case_id = str(request.case_id or "").strip()
    if not case_id:
        return None
    exact_id_matches = [
        dict(case) for case in cases if str(case.get("case_id") or "").strip() == case_id
    ]
    return exact_id_matches[0] if len(exact_id_matches) == 1 else None


def _case_date_key(value: object) -> str:
    digits = "".join(ch for ch in str(value or "") if ch.isdigit())
    if len(digits) >= 8 and int(digits[:4]) >= 1911:
        return digits[:8]
    if len(digits) >= 7:
        try:
            return f"{int(digits[:3]) + 1911:04d}{digits[3:7]}"
        except ValueError:
            return ""
    return ""


def _valid_work_log_return_time(value: str) -> bool:
    for date_format in ("%Y/%m/%d %H:%M:%S", "%Y/%m/%d %H:%M"):
        try:
            return datetime.strptime(value.strip(), date_format).year >= 1911
        except ValueError:
            continue
    return False


def _work_log_summary_with_return_time(summary: str, return_line: str) -> str:
    summary = str(summary or "")
    pattern = r"(?m)^([ \t]*返隊時間[ \t]*[:：][ \t]*)([^\r\n]*)"
    matches = list(re.finditer(pattern, summary))
    if len(matches) > 1:
        raise ValueError("工作概述有多筆返隊時間，無法確認要修正哪一筆。")
    if matches and _valid_work_log_return_time(matches[0].group(2)):
        return summary
    replacement = re.fullmatch(pattern, str(return_line or ""))
    if not replacement or not _valid_work_log_return_time(replacement.group(2)):
        raise ValueError("工作概述返隊時間無效，且任務沒有有效返隊時間可供修正。")
    if matches:
        match = matches[0]
        return summary[:match.start(2)] + replacement.group(2) + summary[match.end(2):]
    newline = "\r\n" if "\r\n" in summary else "\n"
    lines = summary.splitlines(keepends=True)
    index = min(2, len(lines))
    if index and not lines[index - 1].endswith(("\r", "\n")):
        lines[index - 1] += newline
    lines.insert(index, return_line + (newline if index < len(lines) else ""))
    return "".join(lines)


def _fill_duty_work_log_return_time(driver: webdriver.Chrome, request: AmbulanceReturnRequest) -> bool:
    read_summary = """
        const el = document.getElementById('_areDescription');
        return el ? String(el.value || '') : null;
    """
    summary = driver.execute_script(read_summary)
    if summary is None:
        return False
    try:
        corrected = _work_log_summary_with_return_time(summary, request.return_time_description_line)
    except ValueError:
        return False
    if corrected == summary:
        return True
    written = driver.execute_script(
        """
        const el = document.getElementById('_areDescription');
        const original = arguments[0];
        const corrected = arguments[1];
        if (!el || el.disabled || el.readOnly || el.value !== original) return false;
        el.value = corrected;
        el.dispatchEvent(new Event('input', { bubbles: true }));
        el.dispatchEvent(new Event('change', { bubbles: true }));
        return el.value === corrected;
        """,
        summary,
        corrected,
    )
    return bool(written) and driver.execute_script(read_summary) == corrected


def _work_log_summary_with_disaster_reason(summary: str, reason: str) -> str:
    value = str(summary or "")
    first_line = str(reason or "").strip()
    if not first_line:
        return value
    lines = value.splitlines()
    if lines and lines[0].strip() == first_line:
        return value
    return f"{first_line}\n{value}" if value else first_line


def _fill_duty_work_log_values(driver: webdriver.Chrome, request: AmbulanceReturnRequest) -> list[str]:
    status_text = request.duty_status_text
    duty_item = request.duty_item or ("火警" if request.service_type == "disaster" else "救護")
    preserve_summary = True
    skip_reason = duty_item == "其他類災害"
    imported_summary = ""
    if preserve_summary:
        imported_summary = str(
            driver.execute_script(
                """
                const el = document.getElementById('_areDescription');
                return String(el.value || '');
                """
            )
            or ""
        )
    try:
        item_missing = driver.execute_script(
            """
        const value = arguments[0];
        function writable(el) {
          if (!el || el.disabled || el.readOnly) return false;
          const tag = el.tagName;
          if (tag === 'TEXTAREA' || tag === 'SELECT') return true;
          if (tag !== 'INPUT') return false;
          const type = String(el.type || 'text').toLowerCase();
          return ['text', 'number', 'search', 'tel', 'time'].includes(type);
        }
        function setValue(el, value) {
          if (!writable(el) || value === undefined || value === null || String(value) === '') return false;
          if (el.tagName === 'SELECT') {
            const option = Array.from(el.options || []).find(item => {
              const text = String(item.text || '').trim();
              const raw = String(item.value || '').trim();
              return text === value || text.includes(value) || raw === value;
            });
            if (!option) return false;
            el.value = option.value;
          } else {
            el.value = String(value);
          }
          el.dispatchEvent(new Event('input', { bubbles: true }));
          el.dispatchEvent(new Event('change', { bubbles: true }));
          return true;
        }
        const selected = setValue(document.getElementById('_selList'), value);
        if (selected) {
          const reloadButton = document.getElementById('_btnChangeList');
          if (reloadButton) reloadButton.click();
        }
        return selected ? [] : ['勤務項目'];
            """,
            duty_item,
        )
    except UnexpectedAlertPresentException:
        if not preserve_summary:
            raise
        item_missing = []
    if preserve_summary and not item_missing:
        _accept_alert_if_present(driver, timeout=4)
        try:
            WebDriverWait(driver, 6).until(
                lambda current: current.execute_script(
                    "return document.readyState === 'complete' && !!document.getElementById('_areDescription');"
                )
            )
        except TimeoutException:
            time.sleep(1)
        selected_duty_item = bool(
            driver.execute_script(
                """
                const value = arguments[0];
                const select = document.getElementById('_selList');
                const option = select && select.options[select.selectedIndex];
                const text = String(option?.text || '').trim();
                const raw = String(option?.value || '').trim();
                return text === value || raw === value;
                """,
                duty_item,
            )
        )
        if not selected_duty_item:
            item_missing = list(item_missing or []) + ["勤務項目"]
        if imported_summary and selected_duty_item:
            imported_summary = _work_log_summary_with_return_time(
                imported_summary,
                request.return_time_description_line,
            )
            if request.summary_type == "災害搶救":
                imported_summary = _work_log_summary_with_disaster_reason(
                    imported_summary,
                    request.case_reason,
                )
            summary_restored = driver.execute_script(
                """
                const value = arguments[0];
                const el = document.getElementById('_areDescription');
                if (!el || el.disabled || el.readOnly) return false;
                el.value = value;
                el.dispatchEvent(new Event('input', { bubbles: true }));
                el.dispatchEvent(new Event('change', { bubbles: true }));
                return true;
                """,
                imported_summary,
            )
            if not summary_restored:
                item_missing = list(item_missing or []) + ["工作概述"]
    if not item_missing and not skip_reason:
        try:
            WebDriverWait(driver, 6).until(
                lambda current: len(current.find_elements(By.CSS_SELECTOR, "#_selList2 option")) > 1
            )
        except TimeoutException:
            time.sleep(1)

    reason_missing = [] if skip_reason else driver.execute_script(
        """
        const value = arguments[0];
        function writable(el) {
          if (!el || el.disabled || el.readOnly) return false;
          const tag = el.tagName;
          if (tag === 'TEXTAREA' || tag === 'SELECT') return true;
          if (tag !== 'INPUT') return false;
          const type = String(el.type || 'text').toLowerCase();
          return ['text', 'number', 'search', 'tel', 'time'].includes(type);
        }
        function setValue(el, value) {
          if (!writable(el) || value === undefined || value === null || String(value) === '') return false;
          if (el.tagName === 'SELECT') {
            const target = String(value || '').trim();
            const option = Array.from(el.options || []).find(item => {
              const text = String(item.text || '').trim();
              const raw = String(item.value || '').trim();
              return text === target || raw === target || text.includes(target);
            });
            if (!option) return false;
            el.value = option.value;
          } else {
            el.value = String(value);
          }
          el.dispatchEvent(new Event('input', { bubbles: true }));
          el.dispatchEvent(new Event('change', { bubbles: true }));
          return true;
        }
        function controlsNear(labelText) {
          const normalizedLabel = labelText.replace(/\\s+/g, '');
          const controlsOf = root => Array.from(root.querySelectorAll('input, textarea, select')).filter(writable);
          const rows = Array.from(document.querySelectorAll('tr'));
          for (const row of rows) {
            const cells = Array.from(row.children);
            const labelIndex = cells.findIndex(cell => String(cell.innerText || '').replace(/\\s+/g, '').includes(normalizedLabel));
            if (labelIndex < 0) continue;
            return cells.slice(labelIndex + 1).flatMap(controlsOf);
          }
          return [];
        }
        function setNearby(label, value, preferTextarea = false) {
          const controls = controlsNear(label);
          const candidates = preferTextarea ? controls.filter(el => el.tagName === 'TEXTAREA') : controls;
          return candidates.some(el => setValue(el, value));
        }
        function setByOptionText(value) {
          return Array.from(document.querySelectorAll('select')).filter(writable).some(el => setValue(el, value));
        }
        const missing = [];
        if (value && !setValue(document.getElementById('_selList2'), value) && !setNearby('事由', value) && !setByOptionText(value)) missing.push('事由');
        return missing;
        """,
        request.case_reason,
    )
    if not reason_missing:
        time.sleep(1.2)
        try:
            WebDriverWait(driver, 6).until(
                lambda current: current.execute_script(
                    "return document.readyState === 'complete' && !!document.getElementById('_areStatus');"
                )
            )
        except TimeoutException:
            time.sleep(1)

    final_values = {
        "status": status_text,
    }
    missing = driver.execute_script(
        """
        const values = arguments[0];
        function writable(el) {
          if (!el || el.disabled || el.readOnly) return false;
          const tag = el.tagName;
          if (tag === 'TEXTAREA' || tag === 'SELECT') return true;
          if (tag !== 'INPUT') return false;
          const type = String(el.type || 'text').toLowerCase();
          return ['text', 'number', 'search', 'tel', 'time'].includes(type);
        }
        function setValue(el, value) {
          if (!writable(el) || value === undefined || value === null || String(value) === '') return false;
          el.value = String(value);
          el.dispatchEvent(new Event('input', { bubbles: true }));
          el.dispatchEvent(new Event('change', { bubbles: true }));
          return true;
        }
        function controlsNear(labelText) {
          const normalizedLabel = labelText.replace(/\\s+/g, '');
          const controlsOf = root => Array.from(root.querySelectorAll('input, textarea, select')).filter(writable);
          const rows = Array.from(document.querySelectorAll('tr'));
          for (const row of rows) {
            const cells = Array.from(row.children);
            const labelIndex = cells.findIndex(cell => String(cell.innerText || '').replace(/\\s+/g, '').includes(normalizedLabel));
            if (labelIndex < 0) continue;
            return cells.slice(labelIndex + 1).flatMap(controlsOf);
          }
          return [];
        }
        const missing = [];
        const controls = controlsNear('處理情形').filter(el => el.tagName === 'TEXTAREA');
        const ok = setValue(document.getElementById('_areStatus'), values.status) || controls.some(el => setValue(el, values.status));
        if (!ok) missing.push('處理情形');
        return missing;
        """,
        final_values,
    )
    all_missing = list(item_missing or []) + list(reason_missing or []) + list(missing or [])
    if not _fill_duty_work_log_return_time(driver, request):
        all_missing.append("工作概述返隊時間")
    return [str(item) for item in all_missing]


def _click_duty_work_log_save(
    driver: webdriver.Chrome,
    cancel_check: Callable[[], None] | None = None,
) -> dict[str, object]:
    _assert_automation_write_allowed()
    if cancel_check is not None:
        cancel_check()
    result = driver.execute_script(
        """
        const controls = Array.from(document.querySelectorAll('input, button, a'));
        function visible(el) {
          if (!el || el.disabled) return false;
          if (String(el.type || '').toLowerCase() === 'hidden') return false;
          const style = window.getComputedStyle(el);
          return style.display !== 'none' && style.visibility !== 'hidden';
        }
        const target = controls.find(el => {
          if (!visible(el)) return false;
          const text = [el.id, el.name, el.value, el.title, el.innerText].map(x => String(x || '')).join(' ');
          return /_btnSave|儲存|存檔|Save/i.test(text);
        });
        if (!target) return {ok: false, reason: 'save control not found'};
        target.click();
        return {
          ok: true,
          id: target.id || '',
          name: target.name || '',
          value: target.value || '',
          text: target.innerText || ''
        };
        """
    )
    alert_text = _accept_alert_if_present(driver, timeout=2)
    if alert_text and isinstance(result, dict):
        result["alert"] = alert_text
    return dict(result or {"ok": False, "reason": "empty save result"})


def _is_ppe_login_page(driver: webdriver.Chrome) -> bool:
    return bool(
        driver.execute_script(
            "return !!document.getElementById('Account') && !!document.getElementById('Password');"
        )
    )


def _is_ppe_vehicle_mileage_page(driver: webdriver.Chrome) -> bool:
    return bool(
        driver.execute_script(
            """
            if (!!document.getElementById('Account') && !!document.getElementById('Password')) return false;
            const path = String(location.pathname || '');
            const text = document.body ? document.body.innerText : '';
            return path.includes('/CarRecord') || text.includes('\u8eca\u8f1b\u4f7f\u7528\u7d00\u9304');
            """
        )
    )


def _is_ppe_fuel_record_page(driver: webdriver.Chrome) -> bool:
    return bool(
        driver.execute_script(
            """
            if (!!document.getElementById('Account') && !!document.getElementById('Password')) return false;
            const path = String(location.pathname || '');
            return path === '/FUC04100/Query' && !!document.getElementById('FuelUseYM');
            """
        )
    )


def _is_ppe_fuel_record_detail_page(driver: webdriver.Chrome) -> bool:
    return bool(
        driver.execute_script(
            """
            if (!!document.getElementById('Account') && !!document.getElementById('Password')) return false;
            if (document.readyState !== 'complete' || !window.jQuery || jQuery.active !== 0) return false;
            const path = String(location.pathname || '');
            if (!path.includes('/FUC04100/Detail')) return false;
            const grid = window.jQuery ? jQuery('#grid').data('kendoGrid') : null;
            if (!grid) return false;
            const scripts = Array.from(document.scripts).map(script => String(script.textContent || '')).join('\\n');
            return scripts.includes('DriverName') && scripts.includes('dataTextField: "Text"');
            """
        )
    )


def _wait_for_ppe_vehicle_mileage_page(driver: webdriver.Chrome, timeout: int = 12) -> bool:
    try:
        WebDriverWait(driver, timeout).until(
            lambda current: _is_ppe_vehicle_mileage_page(current) or _is_ppe_login_page(current)
        )
    except TimeoutException:
        return False
    return _is_ppe_vehicle_mileage_page(driver)


def _wait_for_ppe_fuel_record_page(driver: webdriver.Chrome, timeout: int = 12) -> bool:
    try:
        WebDriverWait(driver, timeout).until(
            lambda current: _is_ppe_fuel_record_page(current) or _is_ppe_login_page(current)
        )
    except TimeoutException:
        return False
    return _is_ppe_fuel_record_page(driver)


def _wait_for_ppe_fuel_record_detail_page(driver: webdriver.Chrome, timeout: int = 12) -> bool:
    try:
        WebDriverWait(driver, timeout).until(
            lambda current: _is_ppe_fuel_record_detail_page(current) or _is_ppe_login_page(current)
        )
    except TimeoutException:
        return False
    return _is_ppe_fuel_record_detail_page(driver)


def _wait_for_ppe_login_result(driver: webdriver.Chrome, timeout: int = 12) -> bool:
    try:
        WebDriverWait(driver, timeout).until(
            lambda current: _is_ppe_login_error_page(current)
            or _is_ppe_vehicle_mileage_page(current)
            or not _is_ppe_login_page(current)
        )
    except TimeoutException:
        return False
    return not _is_ppe_login_error_page(driver) and not _is_ppe_login_page(driver)


def _is_ppe_login_error_page(driver: webdriver.Chrome) -> bool:
    try:
        return _is_ppe_login_error_text(
            driver.execute_script("return document.body ? document.body.innerText : ''; ")
        )
    except WebDriverException:
        return False


def _is_ppe_login_error_text(text: str) -> bool:
    normalized = re.sub(r"\s+", "", str(text or ""))
    return bool(re.search(r"(?:帳密|帳號.*密碼).*(?:錯誤|不存在)", normalized))


def _prepare_vehicle_mileage_form(
    driver: webdriver.Chrome,
    request: AmbulanceReturnRequest,
    artifacts_dir: Path | None = None,
    update_context: dict[str, object] | None = None,
    cancel_check: Callable[[], None] | None = None,
    progress: Callable[[str], None] | None = None,
) -> str:
    _report_progress(progress, "開啟車輛里程")
    previous_request = _vehicle_mileage_previous_request(update_context, request)
    if previous_request is None:
        return _add_vehicle_mileage_record(
            driver, request, artifacts_dir, cancel_check=cancel_check, progress=progress,
        )
    if previous_request and previous_request.vehicle and previous_request.vehicle != request.vehicle:
        raise WebDriverException(
            "vehicle change requires manual correction: "
            f"previous={previous_request.vehicle} current={request.vehicle}; "
            "automatic delete/add is disabled to prevent data loss"
        )

    return _add_vehicle_mileage_record(
        driver,
        request,
        artifacts_dir,
        cancel_check=cancel_check,
        progress=progress,
        previous_request=previous_request,
    )


def _open_fuel_record_page(
    driver: webdriver.Chrome,
    request: AmbulanceReturnRequest,
    output_dir: Path,
    update_context: dict[str, object] | None = None,
    cancel_check: Callable[[], None] | None = None,
    progress: Callable[[str], None] | None = None,
) -> str:
    all_vehicle_requests = request.vehicle_requests()
    fuel_requests = [
        (index, item)
        for index, item in enumerate(all_vehicle_requests, start=1)
        if item.fuel_record.enabled
    ]
    if not fuel_requests:
        return "未勾選加油紀錄，已略過。"
    _report_progress(progress, "登入 PPE")
    if not _ensure_ppe_fuel_record_session(driver, request):
        _save_artifacts(driver, output_dir, request.task_id, "fuel_record_login")
        raise WebDriverException("PPE login did not reach fuel record page")
    details: list[str] = []
    for vehicle_index, vehicle_request in fuel_requests:
        details.append(
            _prepare_fuel_record_form(
                driver,
                vehicle_request,
                output_dir.parent,
                update_context=_with_vehicle_update_identity(
                    update_context,
                    vehicle_request,
                    vehicle_index,
                ),
                cancel_check=cancel_check,
                progress=progress,
            )
        )
    _save_artifacts(driver, output_dir, request.task_id, "fuel_record")
    return " ".join(details)


def _prepare_fuel_record_form(
    driver: webdriver.Chrome,
    request: AmbulanceReturnRequest,
    artifacts_dir: Path | None = None,
    update_context: dict[str, object] | None = None,
    cancel_check: Callable[[], None] | None = None,
    progress: Callable[[str], None] | None = None,
) -> str:
    fuel = request.fuel_record
    fuel.validate_unit_price()
    _report_progress(progress, "開啟登打油耗")
    driver.get("https://ppe.tyfd.gov.tw/FUC04100/Query")
    if not _wait_for_ppe_fuel_record_page(driver, timeout=12):
        raise WebDriverException("PPE session returned to login page before fuel record query")
    previous_request = _previous_vehicle_request_for_update(
        update_context,
        request,
        site_label="fuel record",
    )
    if previous_request is not None and previous_request.fuel_record.enabled:
        previous_vehicle = str(previous_request.vehicle or "").strip()
        current_vehicle = str(request.vehicle or "").strip()
        if previous_vehicle != current_vehicle:
            raise WebDriverException(
                f"fuel vehicle change requires manual correction: previous={previous_vehicle} current={current_vehicle}"
            )
        previous_period = str(previous_request.fuel_record.date or "")[:6]
        current_period_key = str(fuel.date or "")[:6]
        if previous_period != current_period_key:
            raise WebDriverException(
                f"fuel period change requires manual correction: previous={previous_period} current={current_period_key}"
            )
    target_period = f"{fuel.date[:4]}/{fuel.date[4:6]}"
    _report_progress(progress, "選取月份")
    current_period = _ensure_fuel_query_period(driver, target_period)
    if current_period != target_period:
        raise WebDriverException(f"fuel period mismatch: page={current_period} task={target_period}")
    fuel_card_plates = _fuel_card_labels(request, artifacts_dir)
    if not fuel_card_plates:
        raise WebDriverException(f"missing fuel vehicle plate mapping: {request.vehicle}")
    try:
        _report_progress(progress, "選取車輛")
        _click_fuel_card_register(driver, fuel_card_plates)
    except WebDriverException as exc:
        raise WebDriverException(
            f"fuel vehicle validation failed after month query: period={target_period} vehicle={request.vehicle}; {exc}"
        ) from exc
    if not _wait_for_ppe_fuel_record_detail_page(driver, timeout=30):
        raise WebDriverException("fuel detail page did not open")
    _load_fuel_detail_records(driver, request, cancel_check=cancel_check)

    current_matches = _fuel_grid_matching_row_indices(driver, request)
    if len(current_matches) == 1:
        _report_progress(progress, "確認加油紀錄")
        detail = _verified_save_detail("加油", "", lambda: _verify_saved_fuel_record(
            driver, request, artifacts_dir, cancel_check=cancel_check,
        ))
        return f"{request.vehicle} 加油紀錄已存在，略過新增；{detail}"
    if len(current_matches) > 1:
        raise WebDriverException(
            f"multiple current fuel rows: vehicle={request.vehicle} matches={current_matches}"
        )

    if previous_request is not None and previous_request.fuel_record.enabled:
        previous_matches = _fuel_grid_matching_row_indices(driver, previous_request)
        if len(previous_matches) != 1:
            raise WebDriverException(
                f"previous fuel row must match exactly once: "
                f"vehicle={previous_request.vehicle} matches={previous_matches}"
            )
        _report_progress(progress, "填寫加油紀錄")
        _fill_fuel_grid_record(driver, request, row_index=previous_matches[0])
        _assert_fuel_grid_record_present(driver, request)
        if _save_fuel_record_enabled():
            _report_progress(progress, "儲存")
            detail = _save_fuel_record_form(driver, request, cancel_check=cancel_check)
            _report_progress(progress, "確認加油紀錄")
            return _verified_save_detail("加油", detail, lambda: _verify_saved_fuel_record(
                driver, request, artifacts_dir, cancel_check=cancel_check,
            ))
        return f"{request.vehicle} 已更新原加油紀錄，未按儲存。"

    _report_progress(progress, "填寫加油紀錄")
    _click_fuel_add_row(driver)
    _fill_fuel_grid_record(driver, request)
    _assert_fuel_grid_record_present(driver, request)
    if _save_fuel_record_enabled():
        _report_progress(progress, "儲存")
        detail = _save_fuel_record_form(driver, request, cancel_check=cancel_check)
        _report_progress(progress, "確認加油紀錄")
        return _verified_save_detail("加油", detail, lambda: _verify_saved_fuel_record(
            driver, request, artifacts_dir, cancel_check=cancel_check,
        ))
    return f"{request.vehicle} 已填寫加油紀錄，未按儲存。"


def _verify_saved_fuel_record(
    driver: webdriver.Chrome, request: AmbulanceReturnRequest, artifacts_dir: Path | None = None,
    cancel_check: Callable[[], None] | None = None,
) -> None:
    # Return through the query page so an unsaved Kendo model cannot prove persistence.
    if cancel_check:
        cancel_check()
    driver.get("https://ppe.tyfd.gov.tw/FUC04100/Query")
    if not _wait_for_ppe_fuel_record_page(driver, timeout=12):
        raise WebDriverException("加油回查返回登入頁。")
    period = f"{request.fuel_record.date[:4]}/{request.fuel_record.date[4:6]}"
    if _ensure_fuel_query_period(driver, period) != period:
        raise WebDriverException("加油回查月份不符。")
    _click_fuel_card_register(driver, _fuel_card_labels(request, artifacts_dir))
    if not _wait_for_ppe_fuel_record_detail_page(driver, timeout=30):
        raise WebDriverException("加油回查明細未就緒。")
    _load_fuel_detail_records(driver, request, cancel_check=cancel_check)
    matches = _fuel_grid_matching_row_indices(driver, request)
    if len(matches) != 1:
        raise WebDriverException("儲存後查無唯一且內容相符的加油紀錄。")
    amount = int((Decimal(request.fuel_record.quantity) * Decimal(request.fuel_record.unit_price)).quantize(
        Decimal("1"), rounding="ROUND_HALF_UP",
    ))
    persisted = driver.execute_script(
        """
        const grid = window.jQuery && jQuery('#grid').data('kendoGrid');
        if (!grid) return false;
        const rows = Array.from(grid.dataSource.data());
        const row = rows[arguments[0]];
        return grid.dataSource.total() === rows.length && !!row
          && Number(row.FCUseID) > 0 && Number(row.FuelAmount) === arguments[1];
        """, matches[0], amount,
    )
    if persisted is not True:
        raise WebDriverException("加油回查識別碼、金額或完整清單未確認。")


def _load_fuel_detail_records(
    driver: webdriver.Chrome, request: AmbulanceReturnRequest,
    cancel_check: Callable[[], None] | None = None,
) -> None:
    # A completed, successful read is required even when the month has no fuel rows.
    if cancel_check:
        cancel_check()
    period = request.fuel_record.date[:6]
    called = driver.execute_script(
        """
        const period = arguments[0];
        const parameters = new URLSearchParams(location.search);
        const card = Number(parameters.get('FCID'));
        const originalPost = window.PostJsonData;
        if (parameters.get('period') !== period || !(card > 0) || typeof fcId === 'undefined' || Number(fcId) !== card
            || typeof originalPost !== 'function' || typeof window.GetFuelUseData !== 'function') return false;
        const state = {card, period, completed: false, ready: false, ids: [], message: ''};
        window.__sinpoFuelDetailQueryState = state;
        window.PostJsonData = function (...args) {
          const [url, payload, callback] = args;
          if (String(url) !== '/FUC04100/QueryFCUse' || Number(payload?.FCID) !== card
              || String(payload?.PERIOD) !== period || typeof callback !== 'function') {
            return originalPost.apply(this, args);
          }
          const next = Array.from(args);
          next[2] = function (...responseArgs) {
            const response = responseArgs[0];
            const rows = Array.isArray(response?.Data) ? response.Data : null;
            const valid = response?.Success === true && rows !== null && rows.every(row =>
              Number(row?.FCID) === card && String(row?.Close_Period) === period && Number(row?.FCUseID) > 0);
            try {
              const result = callback.apply(this, responseArgs);
              state.ready = valid;
              state.ids = valid ? rows.map(row => String(row.FCUseID)) : [];
              state.message = String(response?.Message || '').slice(0, 200);
              return result;
            } finally {
              state.completed = true;
            }
          };
          return originalPost.apply(this, next);
        };
        try {
          window.GetFuelUseData(card, period);
          return true;
        } finally {
          window.PostJsonData = originalPost;
        }
        """, period,
    )
    if called is not True:
        raise WebDriverException("加油明細月份、油卡或查詢功能未確認；已停止後續操作。")

    def completed(current):
        if cancel_check:
            cancel_check()
        return current.execute_script(
            """
            const state = window.__sinpoFuelDetailQueryState;
            if (!state?.completed || state.period !== arguments[0]) return null;
            const grid = window.jQuery && jQuery('#grid').data('kendoGrid');
            const rows = grid ? Array.from(grid.dataSource.data()) : [];
            const ids = rows.map(row => String(row.FCUseID));
            return {ready: !!state.ready && !!grid && grid.dataSource.total() === rows.length
              && JSON.stringify(ids) === JSON.stringify(state.ids), message: state.message};
            """, period,
        )

    result = WebDriverWait(driver, 30).until(completed, "加油明細資料查詢確認逾時，未將空表格判為零筆。")
    if not isinstance(result, dict) or result.get("ready") is not True:
        message = compact_failure_text(str(result.get("message", ""))) if isinstance(result, dict) else ""
        raise WebDriverException(f"加油明細查詢失敗或資料不完整；已停止後續操作。{message}")


def _fuel_query_period(driver: webdriver.Chrome) -> str:
    try:
        return str(
            driver.execute_script(
                "return document.getElementById('FuelUseYM') ? document.getElementById('FuelUseYM').value : '';"
            )
            or ""
        ).strip()
    except WebDriverException:
        return ""


def _ensure_fuel_query_period(driver: webdriver.Chrome, target_period: str) -> str:
    query_result = dict(
        driver.execute_script(
            """
            const targetPeriod = arguments[0];
            const compactTarget = targetPeriod.replace('/', '');
            const el = document.getElementById('FuelUseYM');
            const refreshStateKey = '__sinpoFuelQueryState';
            const refreshStorageKey = '__sinpoFuelQueryPending';
            const normalizePeriod = value => String(value ?? '').replace(/\\D/g, '');
            const queryState = {
              targetPeriod,
              refreshed: false,
              requestStarted: false,
              requestCompleted: false,
              responseSuccess: false,
              dataReady: false,
              dataPeriods: []
            };
            const markRefreshed = () => { queryState.refreshed = true; };
            const bindOnce = (source, eventName) => {
              if (!source) return;
              try {
                if (typeof source.one === 'function') {
                  source.one(eventName, markRefreshed);
                  return;
                }
                if (typeof source.bind !== 'function') return;
                const listener = () => {
                  markRefreshed();
                  try { source.unbind(eventName, listener); } catch (_) {}
                };
                source.bind(eventName, listener);
              } catch (_) {}
            };
            if (!el) return {changed: false, clicked: false, value: ''};
            window[refreshStateKey] = queryState;
            try {
              sessionStorage.setItem(refreshStorageKey, JSON.stringify({targetPeriod, issuedAt: Date.now()}));
            } catch (_) {}
            const grid = window.jQuery ? window.jQuery('#grid').data('kendoGrid') : null;
            bindOnce(grid, 'dataBound');
            bindOnce(grid?.dataSource, 'change');
            let changed = false;
            if (window.jQuery) {
              try {
                const field = window.jQuery(el);
                for (const widgetName of ['kendoDatePicker', 'kendoDateInput', 'kendoMaskedTextBox']) {
                  const widget = field.data(widgetName);
                  if (!widget || typeof widget.value !== 'function') continue;
                  widget.value(new Date(Number(targetPeriod.slice(0, 4)), Number(targetPeriod.slice(5, 7)) - 1, 1));
                  changed = true;
                  break;
                }
              } catch (_) {}
            }
            if (!changed) el.value = targetPeriod;
            const value = String(el.value || '').trim();
            if (value !== targetPeriod && value.replace(/\\D/g, '') !== compactTarget) {
              return {changed: false, clicked: false, value};
            }
            if (typeof window.queryFCNo !== 'function') {
              return {changed, clicked: false, value};
            }
            const originalPostJsonData = window.PostJsonData;
            if (typeof originalPostJsonData === 'function') {
              window.PostJsonData = function (...args) {
                const url = String(args[0] || '');
                const payload = args[1] || {};
                const callback = args[2];
                const requestPeriod = normalizePeriod(payload?.period);
                if (
                  !url.includes('/FUC04100/QueryFCUseInfo')
                  || requestPeriod !== compactTarget
                  || typeof callback !== 'function'
                ) {
                  return originalPostJsonData.apply(this, args);
                }
                queryState.requestStarted = true;
                const nextArgs = Array.from(args);
                nextArgs[2] = function (...callbackArgs) {
                  const data = callbackArgs[0] || {};
                  const rows = Array.isArray(data.Data) ? data.Data : null;
                  const periods = rows
                    ? rows.map(row => normalizePeriod(row?.Close_Period))
                    : [];
                  queryState.requestCompleted = true;
                  queryState.responseSuccess = !!data.Success;
                  queryState.dataPeriods = periods;
                  try {
                    const callbackResult = callback.apply(this, callbackArgs);
                    queryState.dataReady = queryState.responseSuccess
                      && rows !== null
                      && (
                        rows.length === 0
                        || (
                          periods.length === rows.length
                          && periods.every(period => period === compactTarget)
                        )
                      );
                    queryState.refreshed = queryState.dataReady;
                    return callbackResult;
                  } finally {
                    window.PostJsonData = originalPostJsonData;
                  }
                };
                return originalPostJsonData.apply(this, nextArgs);
              };
            }
            window.queryFCNo();
            return {changed, clicked: true, value};
            """,
            target_period,
        )
        or {}
    )
    if not query_result.get("clicked"):
        raise WebDriverException(f"fuel query control not found: period={target_period}")
    deadline = time.monotonic() + 8
    latest_period = _fuel_query_period(driver)
    while time.monotonic() < deadline:
        if latest_period == target_period and _fuel_query_results_refreshed(driver, target_period):
            return latest_period
        time.sleep(0.5)
        latest_period = _fuel_query_period(driver)
    if latest_period == target_period:
        raise WebDriverException(f"fuel query results did not refresh: period={target_period}")
    return latest_period


def _fuel_query_results_refreshed(driver: webdriver.Chrome, target_period: str) -> bool:
    try:
        result = dict(
            driver.execute_script(
                """
                const targetPeriod = arguments[0];
                const state = window.__sinpoFuelQueryState;
                const stateRefreshed = !!state
                  && state.targetPeriod === targetPeriod
                  && !!state.refreshed
                  && !!state.requestStarted
                  && !!state.requestCompleted
                  && !!state.responseSuccess
                  && !!state.dataReady;
                let pageReloaded = false;
                try {
                  const pending = JSON.parse(sessionStorage.getItem('__sinpoFuelQueryPending') || 'null');
                  pageReloaded = !!pending && pending.targetPeriod === targetPeriod
                    && Number(performance.timeOrigin || 0) >= Number(pending.issuedAt || Number.MAX_SAFE_INTEGER);
                } catch (_) {}
                return {
                  refreshed: stateRefreshed || pageReloaded,
                  dataReady: stateRefreshed || pageReloaded,
                  dataPeriods: Array.isArray(state?.dataPeriods) ? state.dataPeriods : []
                };
                """,
                target_period,
            )
            or {}
        )
        return bool(result.get("refreshed")) and bool(result.get("dataReady"))
    except WebDriverException:
        return False


def _fuel_card_labels(request: AmbulanceReturnRequest, artifacts_dir: Path | None = None) -> list[str]:
    plate = str(request.mileage_system_name or "").strip()
    if not plate:
        plate = str(vehicle_ppe_names(artifacts_dir).get(request.vehicle, "")).strip()
    return [plate] if plate else []


def _click_fuel_card_register(driver: webdriver.Chrome, vehicle_labels: str | list[str] | tuple[str, ...]) -> None:
    labels = [vehicle_labels] if isinstance(vehicle_labels, str) else list(vehicle_labels)
    labels = [str(label or "").strip() for label in labels if str(label or "").strip()]
    result: dict[str, object] = {}
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        result = dict(
            driver.execute_script(
                """
                const vehicles = arguments[0];
                const rows = Array.from(document.querySelectorAll('tr,[role="row"]'));
                for (const row of rows) {
                  const rowText = String(row.innerText || '').replace(/\\s+/g, ' ');
                  if (!vehicles.some(vehicle => rowText.includes(vehicle))) continue;
                  const controls = Array.from(row.querySelectorAll('button,a,input[type=button],input[type=submit]'));
                  const availableControls = controls.filter(el => {
                    const text = [el.innerText, el.value, el.textContent, el.title, el.id, el.name].map(x => String(x || '')).join(' ');
                    return !text.includes('送出審核') && !text.includes('儲存');
                  });
                  const target = availableControls.find(el => {
                    const text = [el.innerText, el.value, el.textContent, el.title, el.id, el.name].map(x => String(x || '')).join(' ');
                    return text.includes('登錄');
                  }) || (availableControls.length === 1 ? availableControls[0] : null);
                  if (target) {
                    target.scrollIntoView({block: 'center', inline: 'center'});
                    target.click();
                    return {clicked: true, rowMatched: true, rowCount: rows.length};
                  }
                  return {clicked: false, rowMatched: true, rowCount: rows.length};
                }
                return {clicked: false, rowMatched: false, rowCount: rows.length};
                """,
                labels,
            )
            or {}
        )
        if result.get("clicked"):
            return
        time.sleep(0.5)
    label_text = " / ".join(labels)
    if result.get("rowMatched"):
        raise WebDriverException(f"fuel register button not found: {label_text}")
    raise WebDriverException(f"fuel card not found: {label_text}; rows={result.get('rowCount', 0)}")


def _click_fuel_add_row(driver: webdriver.Chrome) -> None:
    clicked = bool(
        driver.execute_script(
            """
            const controls = Array.from(document.querySelectorAll('button,a,input[type=button],input[type=submit]'));
            const target = controls.find(el => {
              if (!el || el.disabled) return false;
              const text = [el.innerText, el.value, el.textContent, el.title, el.id, el.name].map(x => String(x || '')).join(' ');
              return text.includes('新增') && !text.includes('送出審核');
            });
            if (!target) return false;
            target.scrollIntoView({block: 'center', inline: 'center'});
            target.click();
            return true;
            """
        )
    )
    if not clicked:
        raise WebDriverException("missing fuel add button")
    time.sleep(1)


def _wait_for_fuel_driver_value(
    driver: webdriver.Chrome,
    driver_name: str,
    timeout: float = 12,
) -> str:
    deadline = time.monotonic() + max(float(timeout), 0)
    candidate_names: list[str] = []
    while True:
        script_text = str(
            driver.execute_script(
                "return Array.from(document.scripts).map(script => String(script.textContent || '')).join('\\n');"
            )
            or ""
        )
        options = _ppe_option_records_from_script(script_text)
        value = _ppe_option_value(options, driver_name)
        if value:
            return value
        candidate_names = _ppe_option_names(options)
        if time.monotonic() >= deadline:
            break
        time.sleep(0.25)
    candidates = ",".join(candidate_names) or "none"
    raise WebDriverException(f"missing fuel driver: requested={driver_name}; candidates={candidates}")


def _normalize_fuel_decimal(value: object) -> str:
    text = str(value or "").strip().replace(",", "")
    try:
        normalized = Decimal(text).normalize()
    except (InvalidOperation, ValueError):
        return text
    return format(normalized, "f")


def _normalize_fuel_date(value: object) -> str:
    digits = re.sub(r"\D", "", str(value or ""))
    return digits[:8]


def _fuel_grid_matching_row_indices(
    driver: webdriver.Chrome,
    request: AmbulanceReturnRequest,
) -> list[int]:
    rows = driver.execute_script(
        """
        const grid = window.jQuery ? jQuery('#grid').data('kendoGrid') : null;
        if (!grid) return [];
        const dateText = value => {
          if (value instanceof Date && !Number.isNaN(value.getTime())) {
            const pad = number => String(number).padStart(2, '0');
            return `${value.getFullYear()}${pad(value.getMonth() + 1)}${pad(value.getDate())}`;
          }
          return String(value || '');
        };
        return Array.from(grid.dataSource.data()).map((row, rowIndex) => ({
          row_index: rowIndex,
          date: dateText(row.FuelDate),
          time: String(row.FuelTime || ''),
          driver: String(row.DriverName || ''),
          product: String(row.FuelTypeName || ''),
          quantity: String(row.FuelQty ?? ''),
          unit_price: String(row.FuelPrice ?? '')
        }));
        """
    )
    if not isinstance(rows, list):
        raise WebDriverException("fuel grid rows unavailable")
    fuel = request.fuel_record
    expected = {
        "date": _normalize_fuel_date(fuel.date),
        "time": normalize_hhmm_local(fuel.time),
        "driver": " ".join(str(fuel.driver or request.driver or "").split()),
        "product": " ".join(str(fuel.product or "").split()),
        "quantity": _normalize_fuel_decimal(fuel.quantity),
        "unit_price": _normalize_fuel_decimal(fuel.unit_price),
    }
    matches: list[int] = []
    for fallback_index, row in enumerate(rows):
        if not isinstance(row, dict):
            continue
        actual = {
            "date": _normalize_fuel_date(row.get("date")),
            "time": normalize_hhmm_local(str(row.get("time") or "")),
            "driver": " ".join(str(row.get("driver") or "").split()),
            "product": " ".join(str(row.get("product") or "").split()),
            "quantity": _normalize_fuel_decimal(row.get("quantity")),
            "unit_price": _normalize_fuel_decimal(row.get("unit_price")),
        }
        if actual != expected:
            continue
        try:
            row_index = int(row.get("row_index", fallback_index))
        except (TypeError, ValueError):
            row_index = fallback_index
        matches.append(row_index)
    return matches


def _fill_fuel_grid_record(
    driver: webdriver.Chrome,
    request: AmbulanceReturnRequest,
    *,
    row_index: int | None = None,
) -> None:
    fuel = request.fuel_record
    driver_name = fuel.driver or request.driver
    driver_value = _wait_for_fuel_driver_value(driver, driver_name)
    result = driver.execute_script(
        """
        const fuel = arguments[0];
        const driverValue = arguments[1];
        const requestedRowIndex = arguments[2];
        const grid = window.jQuery ? jQuery('#grid').data('kendoGrid') : null;
        if (!grid) return {ok: false, reason: 'missing grid'};
        const rows = Array.from(grid.dataSource.data());
        let item = Number.isInteger(requestedRowIndex)
          ? rows[requestedRowIndex]
          : rows.find(row => Number(row.FCUseID || 0) === 0);
        if (Number.isInteger(requestedRowIndex) && !item) {
          return {ok: false, reason: 'missing requested row'};
        }
        if (!item) {
          grid.addRow();
          item = Array.from(grid.dataSource.data()).find(row => Number(row.FCUseID || 0) === 0);
        }
        if (!item) return {ok: false, reason: 'missing new row'};
        const scripts = Array.from(document.scripts).map(s => String(s.textContent || '')).join('\\n');
        const escapeRegex = value => String(value).replace(/[.*+?^${}()|[\\]\\\\]/g, '\\\\$&');
        function lookupValue(text, fieldName) {
          const direct = new RegExp('"Value"\\\\s*:\\\\s*"([^"]+)"\\\\s*,\\\\s*"Text"\\\\s*:\\\\s*"' + escapeRegex(text) + '"').exec(scripts);
          if (direct) return direct[1];
          const rows = Array.from(grid.dataSource.data());
          const matched = rows.find(row => String(row[fieldName + 'Name'] || '') === text);
          return matched ? matched[fieldName] : null;
        }
        const fuelTypeValue = lookupValue(fuel.product, 'FuelType') || 535;
        const date = `${fuel.date.slice(0, 4)}-${fuel.date.slice(4, 6)}-${fuel.date.slice(6, 8)}T${fuel.time.slice(0, 2)}:${fuel.time.slice(2, 4)}:00`;
        const qty = Number(fuel.quantity);
        const price = Number(fuel.unit_price);
        item.set('FuelDate', date);
        item.set('FuelTime', fuel.time);
        item.set('DriverName', fuel.driver);
        item.set('Driver', Number(driverValue));
        item.set('FuelTypeName', fuel.product);
        item.set('FuelType', Number(fuelTypeValue));
        item.set('FuelQty', qty);
        item.set('FuelPrice', price);
        item.set('FuelAmount', Math.round(qty * price));
        item.set('MUserName', fuel.driver);
        item.set('CreateBy', fuel.driver);
        grid.refresh();
        return {ok: true};
        """,
        {
            "date": fuel.date,
            "time": fuel.time,
            "driver": fuel.driver or request.driver,
            "product": fuel.product,
            "quantity": fuel.quantity,
            "unit_price": fuel.unit_price,
        },
        driver_value,
        row_index,
    )
    if not isinstance(result, dict) or not result.get("ok"):
        raise WebDriverException(f"fuel grid fill failed: {result}")


def _assert_fuel_grid_record_present(driver: webdriver.Chrome, request: AmbulanceReturnRequest) -> None:
    fuel = request.fuel_record
    present = bool(
        driver.execute_script(
            """
            const fuel = arguments[0];
            const text = document.body ? document.body.innerText : '';
            return text.includes(fuel.date) && text.includes(fuel.time) && text.includes(fuel.driver)
              && text.includes(fuel.product) && text.includes(String(fuel.quantity)) && text.includes(String(fuel.unit_price));
            """,
            {
                "date": fuel.date,
                "time": fuel.time,
                "driver": fuel.driver or request.driver,
                "product": fuel.product,
                "quantity": fuel.quantity,
                "unit_price": fuel.unit_price,
            },
        )
    )
    if not present:
        raise WebDriverException("fuel grid values not visible after fill")


def _save_fuel_record_form(
    driver: webdriver.Chrome,
    request: AmbulanceReturnRequest,
    cancel_check: Callable[[], None] | None = None,
) -> str:
    _assert_automation_write_allowed()
    if cancel_check is not None:
        cancel_check()
    called = bool(
        driver.execute_script(
            """
            if (typeof SaveData !== 'function') return false;
            SaveData('save');
            return true;
            """
        )
    )
    if not called:
        raise WebDriverException("missing fuel save function")
    alert_text = _accept_alert_if_present(driver)
    sweetalert_text = _confirm_sweetalert_if_present(driver)
    final_alert_text = _accept_alert_if_present(driver, timeout=1)
    if _is_ppe_login_page(driver):
        raise WebDriverException("PPE session returned to login page after fuel save")
    confirmations = [text for text in (alert_text, sweetalert_text, final_alert_text) if text]
    confirmation = _save_confirmation_state(*confirmations)
    if confirmation == "failure":
        raise WebDriverException(f"fuel save rejected: {' / '.join(confirmations)}")
    if confirmation == "success":
        return f"{request.vehicle} 已填寫加油紀錄並確認儲存成功：{' / '.join(confirmations)}"
    if confirmations:
        return f"{WAITING_CONFIRMATION_MARKER} fuel save response not recognized: {' / '.join(confirmations)}"
    return f"{WAITING_CONFIRMATION_MARKER} {request.vehicle} 加油已按儲存，尚需回查保存結果。"


def _disaster_existing_mileage_matches(request: AmbulanceReturnRequest, rows: list[dict]) -> list[dict]:
    start = _mileage_record_datetime({"StartDay": request.service_case_date().strftime("%Y%m%d"),
                                     "StartTime": request.case_time}, "Start")
    end = _mileage_record_datetime({"EndDay": request.service_return_date().strftime("%Y%m%d"),
                                   "EndTime": request.return_time}, "End")
    if end < start:
        raise WebDriverException("返隊時間早於案件時間。")
    return [row for row in rows
            if max(start, _mileage_record_datetime(row, "Start")) < min(end, _mileage_record_datetime(row, "End"))
            and disaster_mileage_addresses_match(request.case_address, str(row.get("Destination") or ""))]


def _disaster_existing_mileage_detail(
    driver: webdriver.Chrome, request: AmbulanceReturnRequest, history: list[dict],
    artifacts_dir: Path | None, cancel_check: Callable[[], None] | None,
) -> _ExistingMileageDetail | None:
    matches = _disaster_existing_mileage_matches(request, history)
    if not matches:
        return None
    if len(matches) != 1:
        raise WebDriverException("重疊時間及相似地址對應多筆既有里程紀錄，無法唯一確認，停止補登。")
    existing = matches[0]
    if not str(existing.get("Id") or "").strip():
        raise WebDriverException("既有里程紀錄缺少穩定識別碼，停止補登。")
    month = _mileage_record_datetime(existing, "Start").strftime("%Y/%m")
    try:
        if cancel_check:
            cancel_check()
        refreshed = _load_vehicle_mileage_month(driver, request, month, artifacts_dir)
        if cancel_check:
            cancel_check()
        current = _disaster_existing_mileage_matches(
            request, [row for row in history if row["month"] != month] + refreshed,
        )
        unchanged = ("Id", "StartDay", "StartTime", "EndDay", "EndTime", "StartMileage", "EndMileage",
                     "Mileage", "Reason", "Destination", "DeptNo", "Driver", "DriverName", "Remarks")
        if (len(current) != 1 or str(current[0].get("Id") or "") != str(existing["Id"])
                or any(current[0].get(key) != existing.get(key) for key in unchanged)):
            raise WebDriverException("既有紀錄消失、內容變動或出現多筆候選。")
    except TaskCancellationError:
        raise
    except (WebDriverException, RuntimeError, ValueError) as exc:
        return _ExistingMileageDetail(
            f"{WAITING_CONFIRMATION_MARKER} {request.vehicle} 既有里程紀錄回查尚未確認：{exc}；本次未新增或儲存。",
            verified=False,
        )
    first, last = _mileage_record_datetime(existing, "Start"), _mileage_record_datetime(existing, "End")
    requested_start = _mileage_record_datetime({"StartDay": request.service_case_date().strftime("%Y%m%d"),
                                              "StartTime": request.case_time}, "Start")
    requested_end = _mileage_record_datetime({"EndDay": request.service_return_date().strftime("%Y%m%d"),
                                            "EndTime": request.return_time}, "End")
    return _ExistingMileageDetail(
        f"{request.vehicle} 已登打（車輛里程紀錄 {existing['Id']}，時間重疊且地址相似）；"
        f"里程已重新查詢並核對既有紀錄。既有 {first:%Y/%m/%d %H:%M} 至 {last:%Y/%m/%d %H:%M}、"
        f"地址 {existing.get('Destination') or '未填'}、駕駛 {existing.get('DriverName') or '未填'}、"
        f"里程 {existing.get('StartMileage')}→{existing.get('EndMileage')}；"
        f"本案 {requested_start:%Y/%m/%d %H:%M} 至 {requested_end:%Y/%m/%d %H:%M}、"
        f"地址 {request.case_address}、駕駛 {request.driver}、結束里程 {request.mileage}；"
        f"保留 PPE 既有紀錄，本次未新增或儲存。",
        verified=True,
    )


def _add_vehicle_mileage_record(
    driver: webdriver.Chrome,
    request: AmbulanceReturnRequest,
    artifacts_dir: Path | None = None,
    cancel_check: Callable[[], None] | None = None,
    progress: Callable[[str], None] | None = None,
    previous_request: AmbulanceReturnRequest | None = None,
) -> str:
    _report_progress(progress, "依案件時間查詢前後里程")
    history = _vehicle_mileage_history(driver, request, artifacts_dir, cancel_check)
    if request.service_type == "disaster" and previous_request is None:
        existing_detail = _disaster_existing_mileage_detail(driver, request, history, artifacts_dir, cancel_check)
        if existing_detail is not None:
            return existing_detail
    try:
        plan = _vehicle_mileage_entry_plan(request, history, previous_request)
    except WebDriverException as exc:
        if not any(message in str(exc) for message in (
            "查無案件之前的結束里程", "本案結束里程小於前一筆結束里程",
            "本案結束里程超過後一筆結束里程", "本案與前一筆結束里程相差不可超過 300 公里",
            "案件與既有用車時間重疊", "相同案件時間已有不同內容的里程紀錄",
        )):
            raise
        # Recheck the case month before trusting a plan built after an older-month query.
        if cancel_check:
            cancel_check()
        case_month = request.service_case_date().strftime("%Y/%m")
        refreshed = _load_vehicle_mileage_month(driver, request, case_month, artifacts_dir)
        history = [row for row in history if row["month"] != case_month] + refreshed
        if request.service_type == "disaster" and previous_request is None:
            existing_detail = _disaster_existing_mileage_detail(driver, request, history, artifacts_dir, cancel_check)
            if existing_detail is not None:
                return existing_detail
        plan = _vehicle_mileage_entry_plan(request, history, previous_request)
    month = plan["start_at"].strftime("%Y/%m")
    following = plan["following"]
    same_month = following is not None and following["month"] == month
    needs_following = following is not None and (
        int(following["StartMileage"]) != int(plan["end_mileage"])
        or int(following.get("Mileage", -1)) != int(following["EndMileage"]) - int(plan["end_mileage"])
    )
    if plan["existing"] is not None and not plan.get("edit_existing") and not needs_following:
        detail = _verify_entry_readback("里程", lambda: _verify_vehicle_mileage_backfill(
            driver, request, plan, month, artifacts_dir, same_month,
        ), progress)
        return f"{request.vehicle} 車輛里程紀錄已存在；{detail}"
    if not _save_vehicle_mileage_enabled() and needs_following and not same_month:
        return f"{WAITING_CONFIRMATION_MARKER} 補登需跨月修正後一筆開始里程，未啟用儲存，尚未修改。"
    if cancel_check:
        cancel_check()
    refreshed = _load_vehicle_mileage_month(driver, request, month, artifacts_dir)
    refreshed_history = [row for row in history if row["month"] != month] + refreshed
    if request.service_type == "disaster" and previous_request is None:
        existing_detail = _disaster_existing_mileage_detail(driver, request, refreshed_history, artifacts_dir, cancel_check)
        if existing_detail is not None:
            return existing_detail
    current_plan = _vehicle_mileage_entry_plan(
        request, refreshed_history, previous_request,
    )
    if current_plan != plan:
        raise WebDriverException("查詢後前後里程已變動，請重新執行。")
    if cancel_check:
        cancel_check()
    _write_vehicle_mileage_backfill(driver, request, plan, include_following=same_month)
    if not _save_vehicle_mileage_enabled():
        return "已填寫本案及後一筆里程，未按儲存。"
    _save_vehicle_mileage_form(driver, cancel_check=cancel_check)
    _report_progress(progress, "確認里程紀錄")
    detail = _verify_entry_readback("里程", lambda: _verify_vehicle_mileage_backfill(
        driver, request, plan, month, artifacts_dir, same_month,
    ), progress)
    if needs_following and not same_month:
        if cancel_check:
            cancel_check()
        try:
            refreshed = _load_vehicle_mileage_month(driver, request, following["month"], artifacts_dir)
            current_plan = _vehicle_mileage_entry_plan(
                request, [row for row in history if row["month"] != following["month"]] + refreshed, previous_request,
            )
            if current_plan != plan:
                return f"{WAITING_CONFIRMATION_MARKER} 本案已回查，後一筆資料已變動，尚未修正；重試將重新查詢。"
            if cancel_check:
                cancel_check()
            _write_vehicle_mileage_backfill(driver, request, plan, include_following=True, following_only=True)
            _save_vehicle_mileage_form(driver, cancel_check=cancel_check)
        except (WebDriverException, ManualUpdateRequiredError, ValueError) as exc:
            return f"{WAITING_CONFIRMATION_MARKER} 本案里程已回查成功，跨月後一筆更新失敗：{exc}。"
        detail = _verify_entry_readback("後一筆里程", lambda: _verify_vehicle_mileage_backfill(
            driver, request, plan, following["month"], artifacts_dir, True,
        ), progress)
    _report_progress(progress, "本案與後一筆里程已核對")
    if plan["previous"] is None and (plan["existing"] is None or plan.get("edit_existing")):
        return f"{detail} 查無前案，開始里程採本次結束里程減 50 公里（{plan['start_mileage']} 公里）。"
    return f"{detail} 已依案件時間銜接前後里程。"


def _vehicle_mileage_entry_plan(
    request: AmbulanceReturnRequest, rows: list[dict], previous_request: AmbulanceReturnRequest | None,
) -> dict:
    if previous_request is None:
        return _vehicle_mileage_backfill_plan(request, rows)
    if previous_request.service_case_date().strftime("%Y/%m") != request.service_case_date().strftime("%Y/%m"):
        raise ManualUpdateRequiredError("里程開始月份變更需人工搬移原紀錄，停止自動修改。")
    try:
        previous_plan = _vehicle_mileage_backfill_plan(previous_request, rows)
    except WebDriverException:
        # A prior attempt may have saved the case but not the following month.
        if previous_request.case_time != request.case_time or previous_request.service_case_date().date() != request.service_case_date().date():
            raise ManualUpdateRequiredError("原里程紀錄已無法定位且案件時間變更，請人工確認正式紀錄編號。")
        current_plan = _vehicle_mileage_backfill_plan(request, rows)
        if current_plan["existing"] is None:
            raise WebDriverException("查無唯一的原里程紀錄或已更新紀錄，停止修改。")
        return current_plan
    existing = previous_plan["existing"]
    if existing is None:
        if previous_request.case_time != request.case_time:
            raise ManualUpdateRequiredError("查無原里程紀錄且案件時間變更，請人工確認。")
        current_plan = _vehicle_mileage_backfill_plan(request, rows)
        if current_plan["existing"] is None:
            raise WebDriverException("查無唯一的原里程紀錄，停止修改。")
        return current_plan
    try:
        current_plan = _vehicle_mileage_backfill_plan(request, rows)
    except WebDriverException:
        current_plan = None
    if current_plan and current_plan["existing"] is not None:
        current = current_plan["existing"]
        if (current["month"], str(current["Id"])) != (existing["month"], str(existing["Id"])):
            raise WebDriverException("新時間對應不同正式里程紀錄，停止修改。")
        return current_plan
    remaining = [row for row in rows if (row["month"], str(row["Id"])) != (existing["month"], str(existing["Id"]))]
    plan = _vehicle_mileage_backfill_plan(request, remaining)
    if plan["existing"] is not None:
        raise WebDriverException("新時間已有其他里程紀錄，停止修改。")
    if plan["start_at"].strftime("%Y/%m") != existing["month"]:
        raise ManualUpdateRequiredError("調整後里程開始月份變更，請人工搬移原紀錄。")
    for key in ("previous", "following"):
        old, new = previous_plan[key], plan[key]
        if (None if old is None else (old["month"], str(old["Id"]))) != (None if new is None else (new["month"], str(new["Id"]))):
            raise ManualUpdateRequiredError("里程修改會改變前後紀錄順序，請人工核對。")
    plan["existing"] = existing
    plan["edit_existing"] = True
    return plan


def _mileage_record_datetime(row: dict, prefix: str) -> datetime:
    day = re.sub(r"\D", "", str(row.get(prefix + "Day") or ""))
    clock = normalize_hhmm_local(str(row.get(prefix + "Time") or ""))
    if len(day) == 7:
        day = str(int(day[:3]) + 1911) + day[3:]
    try:
        if len(day) != 8 or len(clock) != 4:
            raise ValueError("missing date/time")
        return datetime.strptime(day + clock, "%Y%m%d%H%M")
    except ValueError as exc:
        raise WebDriverException("里程紀錄日期時間不完整，無法判斷前後順序。") from exc


def _vehicle_mileage_backfill_plan(request: AmbulanceReturnRequest, rows: list[dict]) -> dict:
    requested_start = _mileage_record_datetime({"StartDay": request.service_case_date().strftime("%Y%m%d"),
                                               "StartTime": request.case_time}, "Start")
    end = _mileage_record_datetime({"EndDay": request.service_return_date().strftime("%Y%m%d"),
                                   "EndTime": request.return_time}, "End")
    if end < requested_start:
        raise WebDriverException("返隊時間早於案件時間。")
    parsed_rows = []
    overlaps_previous = []
    for row in rows:
        first, last = _mileage_record_datetime(row, "Start"), _mileage_record_datetime(row, "End")
        if last < first or not all(re.fullmatch(r"\d+", str(row.get(key, "")))
                                    for key in ("StartMileage", "EndMileage")):
            raise WebDriverException("里程歷史資料不完整，停止補登。")
        parsed_rows.append((row, first, last))
        if first < requested_start < last < end:
            overlaps_previous.append((row, last))
    if len(overlaps_previous) > 1:
        raise WebDriverException("多筆前案與本案時間重疊，停止補登。")
    start = overlaps_previous[0][1] if overlaps_previous else requested_start
    if overlaps_previous and end <= start:
        raise WebDriverException("前案返隊時間不早於本案返隊時間，停止補登。")
    before, after, current = [], [], []
    for row, first, last in parsed_rows:
        if first == start:
            current.append(row)
        elif last <= start:
            before.append(row)
        elif first >= end:
            after.append(row)
        else:
            raise WebDriverException(
                f"案件與既有用車時間重疊，停止補登。{request.vehicle} 本案 "
                f"{start:%Y/%m/%d %H:%M} 至 {end:%Y/%m/%d %H:%M}；"
                f"衝突紀錄 {row['Id']}：{first:%Y/%m/%d %H:%M} 至 {last:%Y/%m/%d %H:%M}。"
            )
    before.sort(key=lambda row: (_mileage_record_datetime(row, "End"), str(row["Id"])), reverse=True)
    after.sort(key=lambda row: _mileage_record_datetime(row, "Start"))
    if len(current) > 1:
        raise WebDriverException("multiple current mileage rows")
    existing = current[0] if current else None
    previous = before[0] if before else None
    previous_peers = []
    if previous:
        # Earlier records only supply a starting mileage. Keep every tied snapshot when they agree.
        previous_end = _mileage_record_datetime(previous, "End")
        previous_peers = [row for row in before[1:] if _mileage_record_datetime(row, "End") == previous_end]
        first = str(previous["EndMileage"])
        if any(int(row["EndMileage"]) != int(first) for row in previous_peers):
            raise WebDriverException("相同結束時間的前案里程不一致，無法確認本案開始里程。")
    elif existing:
        first = str(existing["StartMileage"])
    else:
        end_mileage = str(request.mileage or "").strip()
        if not re.fullmatch(r"\d+", end_mileage) or int(end_mileage) < 50:
            raise WebDriverException("查無案件之前的結束里程，須填入至少 50 公里的本次總里程才能推算開始里程。")
        first = str(int(end_mileage) - 50)
    if len(after) > 1 and _mileage_record_datetime(after[0], "Start") == _mileage_record_datetime(after[1], "Start"):
        raise WebDriverException("後一筆里程紀錄開始時間重複，無法唯一定位。")
    last = _resolve_end_mileage(first, request.mileage)
    if not re.fullmatch(r"\d+", last) or int(last) < int(first):
        if previous is None:
            raise WebDriverException("本案結束里程無效或小於既有開始里程。")
        previous_at = _mileage_record_datetime(previous, "End").strftime("%Y/%m/%d %H:%M")
        raise WebDriverException(
            f"本案結束里程小於前一筆結束里程。{request.vehicle} 本案 "
            f"{requested_start:%Y/%m/%d %H:%M} 至 {end:%Y/%m/%d %H:%M}；"
            f"前一筆 {previous_at}、紀錄 {before[0]['Id']}、"
            f"結束里程 {first}；本案結束里程 {last}。"
        )
    if int(last) - int(first) > 300:
        raise WebDriverException("本案與前一筆結束里程相差不可超過 300 公里。")
    following = after[0] if after else None
    if following and int(last) > int(following["EndMileage"]):
        following_start = _mileage_record_datetime(following, "Start")
        following_end = _mileage_record_datetime(following, "End")
        raise WebDriverException(
            f"本案結束里程超過後一筆結束里程。{request.vehicle} 本案 "
            f"{requested_start:%Y/%m/%d %H:%M} 至 {end:%Y/%m/%d %H:%M}、結束里程 {last}；"
            f"後一筆 {following_start:%Y/%m/%d %H:%M} 至 {following_end:%Y/%m/%d %H:%M}、"
            f"紀錄 {following['Id']}、結束里程 {following['EndMileage']}。"
        )
    if existing:
        comparisons = (
            ("返隊時間", _mileage_record_datetime(existing, "End").strftime("%Y/%m/%d %H:%M"),
             end.strftime("%Y/%m/%d %H:%M")),
            ("結束里程", str(existing["EndMileage"]), last),
            ("開始里程", str(existing["StartMileage"]), first),
            ("前往地點", clean_case_address(str(existing.get("Destination") or "")),
             clean_case_address(request.case_address)),
            ("駕駛人", str(existing.get("DriverName") or "").strip(), request.driver.strip()),
        )
        differences = [f"{label}：既有 {actual}、本案 {expected}"
                       for label, actual, expected in comparisons if actual != expected]
        if differences:
            raise WebDriverException(
                f"相同案件時間已有不同內容的里程紀錄，停止補登。{request.vehicle} "
                f"紀錄 {existing['Id']}（{start:%Y/%m/%d %H:%M}）；{'；'.join(differences)}。"
            )
    return dict(start_at=start, start_mileage=first, end_mileage=last, previous=previous,
                previous_peers=previous_peers, following=following, existing=existing)


def _load_vehicle_mileage_month(
    driver: webdriver.Chrome, request: AmbulanceReturnRequest, month: str,
    artifacts_dir: Path | None = None,
) -> list[dict]:
    driver.get("https://ppe.tyfd.gov.tw/CarRecord/List")
    if not _wait_for_ppe_vehicle_mileage_page(driver, timeout=12):
        raise WebDriverException("PPE session returned to login page during mileage history query")
    _select_daily_vehicle_mileage_month(driver, month)
    previous_rows = []

    def click_query_when_ready(current):
        try:
            button = EC.element_to_be_clickable(
                (By.CSS_SELECTOR, "#QueryForm button[onclick='Query()']")
            )(current)
            if not button:
                return False
            previous_rows[:] = current.find_elements(By.CSS_SELECTOR, "#grid tbody")
            button.click()
            return True
        except (ElementClickInterceptedException, StaleElementReferenceException):
            # PPE can show an enabled button underneath its loading overlay.
            return False

    WebDriverWait(driver, 20).until(
        click_query_when_ready, "車輛里程查詢按鈕仍被載入畫面遮擋或尚未就緒，請稍後重試。"
    )
    if previous_rows:
        WebDriverWait(driver, 12).until(EC.staleness_of(previous_rows[0]), "里程查詢後原列表未更新。")
    WebDriverWait(driver, 12).until(
        lambda current: current.execute_script(
            "return Boolean(window.$ && $('#grid').data('kendoGrid'));"
        ),
        "里程查詢後車輛列表尚未載入。",
    )
    _select_vehicle_record(driver, vehicle_mileage_record_label(request, artifacts_dir))
    rows = _wait_for_vehicle_mileage_detail(driver, month)
    for row in rows:
        if _mileage_record_datetime(row, "Start").strftime("%Y/%m") != month:
            raise WebDriverException("里程查詢月份與回傳資料不一致。")
        if not str(row.get("Id") or "").strip():
            raise WebDriverException("里程紀錄缺少穩定識別碼。")
        row["month"] = month
    return rows


def _wait_for_vehicle_mileage_detail(driver: webdriver.Chrome, month: str) -> list[dict]:
    WebDriverWait(driver, 12).until(
        lambda current: "/CarRecord/Edit" in current.current_url,
        "車輛里程明細頁未開啟。",
    )
    actual_periods = parse_qs(urlsplit(driver.current_url).query).get("period", [])
    if actual_periods != [month]:
        actual = ", ".join(
            value if re.fullmatch(r"\d{4}/\d{2}", value) else "格式不符"
            for value in actual_periods
        ) or "未提供"
        raise WebDriverException(f"登打頁月份與案件查詢月份不一致。預期：{month}；實際：{actual}。")
    def completed_history(current):
        return current.execute_script(
            """
            if (document.readyState !== 'complete') return null;
            const grid = window.$ && $('#grid').data('kendoGrid');
            if (!grid || (window.jQuery && jQuery.active !== 0)) return null;
            const source = grid.dataSource;
            if (source._requestInProgress) return null;
            const rows = Array.from(source.data());
            if (source.total() !== rows.length) return {error: 'incomplete mileage history page'};
            if (typeof recordList === 'undefined' || !Array.isArray(recordList)) {
              return {error: 'server mileage history payload not found'};
            }
            const ids = data => data.map(row => String(row.Id)).sort();
            if (JSON.stringify(ids(rows)) !== JSON.stringify(ids(recordList))) {
              return {error: 'mileage grid does not match server history payload'};
            }
            return {rows: JSON.parse(JSON.stringify(rows.map(row => row.toJSON())))};
            """
        )

    result = WebDriverWait(driver, 20).until(
        completed_history, "里程明細尚未載入完成，未將空表格判為零筆。"
    )
    if not isinstance(result, dict) or result.get("error") or not isinstance(result.get("rows"), list):
        raise WebDriverException(f"里程歷史查詢未完成：{result}")
    return result["rows"]


def _vehicle_mileage_history(
    driver: webdriver.Chrome, request: AmbulanceReturnRequest,
    artifacts_dir: Path | None = None, cancel_check: Callable[[], None] | None = None,
) -> list[dict]:
    case_day = request.service_case_date()
    rows = []
    for month in _daily_vehicle_mileage_months_to_search(case_day):
        if cancel_check:
            cancel_check()
        found = _load_vehicle_mileage_month(driver, request, month, artifacts_dir)
        rows.extend(found)
        if month != case_day.strftime("%Y/%m") and found:
            break
    end = _mileage_record_datetime({"EndDay": request.service_return_date().strftime("%Y%m%d"),
                                   "EndTime": request.return_time}, "End")
    cursor = case_day.replace(day=1)
    # Search later months only when this month has no following record.
    while not any(_mileage_record_datetime(row, "Start") >= end for row in rows):
        cursor = (cursor + timedelta(days=32)).replace(day=1)
        if cursor.strftime("%Y/%m") > datetime.now().strftime("%Y/%m"):
            break
        if cancel_check:
            cancel_check()
        rows.extend(_load_vehicle_mileage_month(driver, request, cursor.strftime("%Y/%m"), artifacts_dir))
    return rows


def _write_vehicle_mileage_backfill(
    driver: webdriver.Chrome, request: AmbulanceReturnRequest, plan: dict,
    *, include_following: bool, following_only: bool = False,
) -> None:
    # Re-find by persisted Id and compare the snapshot before touching any fields.
    targets = []
    if not following_only:
        references = [plan["previous"], *plan.get("previous_peers", ()), plan["existing"]]
        targets.extend(row for row in references
                       if row and row["month"] == plan["start_at"].strftime("%Y/%m"))
    if include_following and plan["following"]:
        targets.append(plan["following"])
    result = driver.execute_script(
        """
        const grid = window.$ && $('#grid').data('kendoGrid');
        if (!grid) return false;
        const rows = Array.from(grid.dataSource.data());
        return arguments[0].every(expected => {
          const matches = rows.filter(row => String(row.Id) === String(expected.Id));
          return matches.length === 1 && Object.keys(expected).filter(key => key !== 'month')
            .every(key => JSON.stringify(matches[0].get(key)) === JSON.stringify(expected[key]));
        });
        """, targets,
    )
    if result is not True:
        raise WebDriverException("里程資料已變動或識別不唯一，停止修改。")
    if not following_only and (plan["existing"] is None or plan.get("edit_existing")):
        row_index = 0
        if plan["existing"] is None:
            _add_vehicle_mileage_row(driver)
        else:
            row_index = driver.execute_script(
                "const rows = Array.from($('#grid').data('kendoGrid').dataSource.data()); "
                "return rows.findIndex(row => String(row.Id) === String(arguments[0]));",
                plan["existing"]["Id"],
            )
            if not isinstance(row_index, int) or row_index < 0:
                raise WebDriverException("原里程列已變動，停止修改。")
        values = _vehicle_mileage_values(request, plan["start_mileage"], start_at=plan["start_at"])
        _fill_vehicle_grid_values(driver, values, row_index=row_index)
        _assert_vehicle_mileage_values_present(driver, values, row_index=row_index)
    if include_following and plan["following"]:
        result = driver.execute_script(
            """
            const grid = window.$ && $('#grid').data('kendoGrid');
            if (!grid) return false;
            const rows = Array.from(grid.dataSource.data()).filter(row => String(row.Id) === String(arguments[0]));
            if (rows.length !== 1) return false;
            const row = rows[0], start = Number(arguments[1]), end = Number(row.EndMileage);
            if (!Number.isFinite(start) || !Number.isFinite(end) || start > end) return false;
            row.set('StartMileage', start);
            row.set('Mileage', end - start);
            grid.refresh();
            return row.StartMileage === start && row.Mileage === end - start;
            """, plan["following"]["Id"], plan["end_mileage"],
        )
        if result is not True:
            raise WebDriverException("後一筆開始里程未正確填入，停止儲存。")


def _verify_vehicle_mileage_backfill(
    driver: webdriver.Chrome, request: AmbulanceReturnRequest, plan: dict, month: str,
    artifacts_dir: Path | None, include_following: bool,
) -> None:
    rows = _load_vehicle_mileage_month(driver, request, month, artifacts_dir)
    if month == plan["start_at"].strftime("%Y/%m"):
        if len(_vehicle_mileage_matching_row_indices(driver, request, start_at=plan["start_at"])) != 1:
            raise WebDriverException("儲存後查無唯一的本案里程紀錄。")
        matches = [row for row in rows if _mileage_record_datetime(row, "Start") ==
                   plan["start_at"]]
        if (len(matches) != 1 or str(matches[0]["StartMileage"]) != plan["start_mileage"]
                or int(matches[0].get("Mileage", -1)) != int(plan["end_mileage"]) - int(plan["start_mileage"])
                or (plan["existing"] and str(matches[0]["Id"]) != str(plan["existing"]["Id"]))):
            raise WebDriverException("儲存後本案里程或識別碼不符。")
    if include_following and plan["following"]:
        following = plan["following"]
        matches = [row for row in rows if str(row["Id"]) == str(following["Id"])]
        unchanged = ("Id", "StartDay", "StartTime", "EndDay", "EndTime", "EndMileage",
                     "DeptNo", "DeptName", "Reason", "Destination", "Driver", "DriverName", "Remarks")
        if len(matches) != 1:
            raise WebDriverException("儲存後查無唯一的後一筆里程紀錄。")
        saved = matches[0]
        if (any(saved.get(key) != following.get(key) for key in unchanged)
                or int(saved["StartMileage"]) != int(plan["end_mileage"])
                or int(saved["Mileage"]) != int(following["EndMileage"]) - int(plan["end_mileage"])):
            raise WebDriverException("儲存後後一筆里程核對失敗，重試時將重新查詢修正。")


def _open_disinfection_page(
    driver: webdriver.Chrome,
    request: AmbulanceReturnRequest,
    output_dir: Path,
    cancel_check: Callable[[], None] | None = None,
    progress: Callable[[str], None] | None = None,
) -> str:
    current_url = driver.current_url.lower()
    if "emsdt.tyfd.gov.tw/emmweb" not in current_url:
        driver.get(SITE_DEFINITION_BY_KEY["disinfection"].url)
        time.sleep(1.5)
    _save_artifacts(driver, output_dir, request.task_id, "disinfection_opened")
    _assert_disinfection_not_login(driver, "opened")
    detail = _prepare_disinfection_record(
        driver,
        request,
        output_dir,
        cancel_check=cancel_check,
        progress=progress,
    )
    if _save_disinfection_probe_enabled():
        controls_path = _save_disinfection_probe(driver, output_dir, request.task_id)
        return f"{detail} 已保存頁面控制項：{controls_path}"
    return detail


def _is_disinfection_login_page(driver: webdriver.Chrome) -> bool:
    url = driver.current_url.lower()
    if "login" in url or "signin" in url:
        return True
    source = driver.page_source
    login_markers = ["驗證碼", "帳號", "密碼", "登入"]
    return sum(1 for marker in login_markers if marker in source) >= 3


def _assert_disinfection_not_login(driver: webdriver.Chrome, label: str) -> None:
    if _is_disinfection_login_page(driver):
        raise WebDriverException(f"disinfection session returned to login page: {label}")


def _save_disinfection_probe(driver: webdriver.Chrome, output_dir: Path, task_id: str) -> Path:
    probe_dir = output_dir / "disinfection_probe"
    probe_dir.mkdir(parents=True, exist_ok=True)

    html_path = probe_dir / f"{task_id}-after_login.html"
    png_path = probe_dir / f"{task_id}-after_login.png"
    controls_path = probe_dir / f"{task_id}-controls.json"

    html_path.write_text(driver.page_source, encoding="utf-8")
    driver.save_screenshot(str(png_path))

    controls = driver.execute_script(
        """
        const textOf = el => [
          el.innerText, el.value, el.title, el.name, el.id,
          el.placeholder, el.getAttribute('aria-label'), el.href
        ].map(x => String(x || '').trim()).filter(Boolean).join(' | ');
        return Array.from(document.querySelectorAll('a, button, input, select, textarea'))
          .filter(el => el.offsetParent !== null || el.tagName === 'INPUT')
          .map((el, index) => ({
            index,
            tag: el.tagName,
            type: el.type || '',
            id: el.id || '',
            name: el.name || '',
            value: el.value || '',
            text: textOf(el),
            href: el.href || ''
          }));
        """
    )
    controls_path.write_text(json.dumps(controls, ensure_ascii=False, indent=2), encoding="utf-8")
    return controls_path


def _prepare_disinfection_record(
    driver: webdriver.Chrome,
    request: AmbulanceReturnRequest,
    output_dir: Path,
    cancel_check: Callable[[], None] | None = None,
    progress: Callable[[str], None] | None = None,
) -> str:
    _report_progress(progress, "查詢案件")
    driver.switch_to.default_content()
    driver.get(_ems_ap_url(EMS_DISINFECTION_AP))
    _switch_to_disinfection_content_if_present(driver, cancel_check=cancel_check)
    _wait_for_disinfection_query_fields(driver)
    _save_disinfection_progress_artifacts(driver, output_dir, request.task_id, "disinfection_entry")
    _assert_disinfection_not_login(driver, "entry")

    _set_disinfection_query_date(driver, _disinfection_query_date(request))
    if not _click_disinfection_query(driver):
        raise WebDriverException("missing disinfection query button")
    _wait_for_disinfection_query_completed(driver)
    _save_disinfection_progress_artifacts(driver, output_dir, request.task_id, "disinfection_query")
    _assert_disinfection_not_login(driver, "query")

    _report_progress(progress, "開啟消毒紀錄")
    case_at = _disinfection_case_at(request)
    case_time = case_at.strftime("%H%M") if case_at else request.case_time
    if not _open_disinfection_detail_for_case(
        driver, case_time, request.vehicle, case_at=case_at, dispatch_time=request.case_time,
    ):
        rows = _disinfection_detail_rows(driver)
        has_same_vehicle_row = any(
            _select_disinfection_detail_row(
                [row], case_time, request.vehicle, case_at=case_at, dispatch_time=request.case_time,
            ) is not None
            for row in rows
        )
        if not has_same_vehicle_row:
            candidates = _disinfection_vehicle_candidates(rows, request)
            if candidates:
                raise VehicleCandidateLookupError("disinfection", request.vehicle, candidates)
        raise WebDriverException(f"missing disinfection detail for case time {case_time or 'empty'}")
    _wait_for_disinfection_detail_ready(driver)
    _save_disinfection_progress_artifacts(driver, output_dir, request.task_id, "disinfection_detail")

    selected_items = _effective_disinfection_items(request.disinfection_items)
    _report_progress(progress, "填寫消毒項目")
    if selected_items:
        updated = _set_disinfection_item_statuses(driver, selected_items, "\u5df2\u9078\u53d6\u5340")
        if updated != len(selected_items):
            raise WebDriverException(
                f"disinfection item update incomplete: updated={updated} expected={len(selected_items)}; "
                f"items={request.disinfection_items_summary}"
            )
    else:
        updated = 0
    _save_disinfection_progress_artifacts(driver, output_dir, request.task_id, "disinfection_prefilled")

    if _save_disinfection_record_enabled():
        _report_progress(progress, "儲存")
        save_origin = _disinfection_save_document_origin(driver)
        if not _click_disinfection_save(driver, cancel_check=cancel_check):
            raise WebDriverException("missing disinfection save button")
        try:
            confirmations = _wait_for_disinfection_save_confirmations(
                driver, save_origin=save_origin, cancel_check=cancel_check,
            )
        except TimeoutException as exc:
            return f"{WAITING_CONFIRMATION_MARKER} 消毒已嘗試儲存，但確認提示尚未結束：{exc}；重試前須先查既有紀錄。"
        _assert_disinfection_not_login(driver, "save")
        confirmation = _save_confirmation_state(*confirmations)
        _report_progress(progress, "確認消毒紀錄")
        if confirmation == "failure":
            raise WebDriverException(f"disinfection save rejected: {' / '.join(confirmations)}")
        return _verified_save_detail("消毒", " / ".join(confirmations), lambda: _verify_saved_disinfection_record(
            driver, request, cancel_check=cancel_check,
        ))
    return f"disinfection items updated={updated}; not saved."

def _switch_to_disinfection_content_if_present(
    driver: webdriver.Chrome,
    *,
    cancel_check: Callable[[], None] | None = None,
    timeout: float = 4,
) -> None:
    driver.switch_to.default_content()
    deadline = time.monotonic() + timeout
    while True:
        if cancel_check:
            cancel_check()
        try:
            context = driver.execute_script(
                """
                return {
                  frame: document.querySelector('frame#R_content, iframe#R_content, frame[name="R_content"], iframe[name="R_content"]'),
                  query_ready: document.readyState === 'complete' &&
                    !!document.getElementById('_txtFromDate') && !!document.getElementById('_txtToDate')
                };
                """
            )
            if isinstance(context, dict):
                frame = context.get("frame")
                if frame is not None:
                    driver.switch_to.frame(frame)
                    return
                if context.get("query_ready") is True:
                    return
        except (NoSuchFrameException, StaleElementReferenceException):
            driver.switch_to.default_content()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutException("disinfection content did not become ready")
        time.sleep(min(0.2, remaining))


def _ems_ap_url(ap_name: str) -> str:
    return (
        f"{EMS_BASE_URL}/ActionControlServlet?id=00&APname={ap_name}"
        f"&pushButton=load&nextAPname={ap_name}&_txtFirstEntry=TRUE"
    )

def _set_disinfection_query_date(driver: webdriver.Chrome, date_text: str) -> None:
    from_value = f"{date_text} 00:00:00"
    to_value = f"{date_text} 23:59:59"
    changed = driver.execute_script(
        """
        const fromValue = arguments[0];
        const toValue = arguments[1];
        function setDate(id, value) {
          const el = document.getElementById(id);
          if (!el) return false;
          el.value = value;
          el.setAttribute('realvalue', value);
          if ('realValue' in el) el.realValue = value;
          return true;
        }
        return [
          setDate('_txtFromDate', fromValue),
          setDate('_txtToDate', toValue)
        ];
        """,
        from_value,
        to_value,
    )
    if not all(bool(item) for item in changed):
        raise WebDriverException("missing disinfection date fields _txtFromDate/_txtToDate")


def _click_disinfection_query(driver: webdriver.Chrome) -> bool:
    return bool(
        driver.execute_script(
            """
            const target = document.getElementById('_btnQuery') ||
              Array.from(document.querySelectorAll('input[type=button], input[type=submit], button'))
                .find(el => String(el.value || el.innerText || el.textContent || '').includes('查詢'));
            if (!target) return false;
            target.click();
            return true;
            """
        )
    )


def _wait_for_disinfection_query_fields(driver: webdriver.Chrome, timeout: float = 4) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if driver.execute_script("return !!document.getElementById('_txtFromDate') && !!document.getElementById('_txtToDate');"):
            return
        time.sleep(0.2)
    raise TimeoutException("disinfection query fields did not appear")


def _wait_for_disinfection_query_completed(driver: webdriver.Chrome, timeout: float = 3) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        text = driver.execute_script("return document.body ? document.body.innerText : '';") or ""
        if "查無資料" in str(text):
            raise WebDriverException("missing disinfection detail: query returned no data")
        if "查詢完成" in str(text):
            return
        time.sleep(0.2)
    raise TimeoutException("disinfection query did not complete")


def _wait_for_disinfection_detail_ready(driver: webdriver.Chrome, timeout: float = 3) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        ready = driver.execute_script(
            """
            return Array.from(document.querySelectorAll('select, input, button'))
              .some(el => /已選取區|消毒|儲存|存檔/.test(String(el.value || el.innerText || el.textContent || el.name || el.id || '')));
            """
        )
        if ready:
            return
        time.sleep(0.2)
    raise TimeoutException("disinfection detail controls did not become ready")


def _save_disinfection_progress_artifacts(driver: webdriver.Chrome, output_dir: Path, task_id: str, site_key: str) -> None:
    enabled = os.getenv("SAVE_DISINFECTION_PROGRESS_ARTIFACTS", "").strip().lower() in {"1", "true", "yes", "on"}
    if enabled:
        _save_artifacts(driver, output_dir, task_id, site_key)


def _disinfection_case_at(request: AmbulanceReturnRequest) -> datetime | None:
    """消毒紀錄使用案件受理時間；各梯次出動時間仍保留在 request.case_time。"""
    case_id = str(request.case_id or "").strip()
    if len(case_id) >= 14 and case_id.isdigit():
        timestamp = f"{case_id[:8]}{case_id[14:20]}" if len(case_id) >= 20 else case_id[:14]
        try:
            return datetime.strptime(timestamp, "%Y%m%d%H%M%S")
        except ValueError:
            pass
    return None


def _disinfection_query_date(request: AmbulanceReturnRequest) -> str:
    case_at = _disinfection_case_at(request) or request.service_case_date()
    return case_at.strftime("%Y-%m-%d")


def _open_disinfection_detail_for_case(
    driver: webdriver.Chrome, case_time: str, vehicle: str = "", *,
    case_at: datetime | None = None, dispatch_time: str = "",
) -> bool:
    rows = _disinfection_detail_rows(driver)
    row_index = _select_disinfection_detail_row(
        rows, case_time, vehicle, case_at=case_at, dispatch_time=dispatch_time,
    )
    if row_index is None:
        return False
    return _open_disinfection_detail_row(driver, row_index)


def _disinfection_detail_rows(driver: webdriver.Chrome) -> list[dict[str, object]]:
    rows = driver.execute_script(
        """
        return Array.from(document.querySelectorAll('tr')).map((tr, index) => ({
          index,
          text: tr.innerText || ''
        }));
        """
    )
    return [dict(row) for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []


def _open_disinfection_detail_row(driver: webdriver.Chrome, row_index: int) -> bool:
    return bool(
        driver.execute_script(
                """
                const rows = Array.from(document.querySelectorAll('tr'));
                const row = rows[arguments[0]];
                if (!row) return false;
                const controls = Array.from(row.querySelectorAll('a, button, input[type=button], input[type=submit]'));
                const detail = controls.find(el => {
                  const text = [el.innerText, el.value, el.title, el.getAttribute('aria-label')].map(x => String(x || '')).join(' ');
                  return text.includes('明細');
                }) || controls[controls.length - 1];
                if (!detail) return false;
                detail.click();
                return true;
                """,
                row_index,
        )
    )


def _select_disinfection_detail_row(
    rows: object, case_time: str, vehicle: str = "", *, case_at: datetime | None = None,
    dispatch_time: str = "",
) -> int | None:
    if not isinstance(rows, list):
        return None
    digits = normalize_hhmm_local(case_time)
    variants = [digits, f"{digits[:2]}:{digits[2:]}"] if len(digits) == 4 else []
    matches: list[int] = []
    near_matches: list[int] = []
    dispatch_matches: list[int] = []
    dispatch_at = None
    dispatch_hhmm = normalize_hhmm_local(dispatch_time)
    if case_at and vehicle and re.fullmatch(r"(?:[01][0-9]|2[0-3])[0-5][0-9]", dispatch_hhmm):
        dispatch_at = case_at.replace(hour=int(dispatch_hhmm[:2]), minute=int(dispatch_hhmm[2:]), second=0)
    for fallback_index, row in enumerate(rows):
        if not isinstance(row, dict):
            continue
        text = str(row.get("text") or "")
        if not case_at and variants and not any(variant in text for variant in variants):
            continue
        if vehicle and not _disinfection_text_matches_vehicle(text, vehicle):
            continue
        try:
            row_index = int(row.get("index"))
        except (TypeError, ValueError):
            row_index = fallback_index
        if dispatch_at and _disinfection_text_matches_case_at(text, dispatch_at, match_minute=True):
            dispatch_matches.append(row_index)
        if case_at:
            if not _disinfection_text_matches_case_at(text, case_at, match_seconds=False):
                continue
            near_matches.append(row_index)
            if not _disinfection_text_matches_case_at(text, case_at):
                continue
        matches.append(row_index)
    if matches:
        return matches[0] if len(matches) == 1 else None
    if near_matches:
        return near_matches[0] if vehicle and len(near_matches) == 1 else None
    return dispatch_matches[0] if len(dispatch_matches) == 1 else None


def _disinfection_text_matches_case_at(
    text: str, case_at: datetime, *, match_seconds: bool = True, match_minute: bool = False,
) -> bool:
    timestamps = re.findall(r"\d{4}[/-]\d{2}[/-]\d{2}\s+\d{2}:\d{2}:\d{2}", text)
    for value in timestamps:
        try:
            actual = datetime.strptime(" ".join(value.replace("-", "/").split()), "%Y/%m/%d %H:%M:%S")
        except ValueError:
            continue
        if match_minute:
            if actual.replace(second=0) == case_at:
                return True
            continue
        if actual == case_at or (not match_seconds and actual.date() == case_at.date()
                                 and abs((actual - case_at).total_seconds()) < 60):
            return True
    return False


def _disinfection_text_matches_vehicle(text: str, vehicle: str) -> bool:
    needle = re.sub(r"\s+", "", str(vehicle or ""))
    if not needle:
        return False
    callsign = r"\s*".join(re.escape(char) for char in needle)
    return bool(re.search(rf"(?<![0-9]){callsign}(?![0-9])", str(text or "")))


def _disinfection_vehicle_candidates(
    rows: object,
    request: AmbulanceReturnRequest,
) -> list[dict[str, str]]:
    if not request.vehicle or not isinstance(rows, list):
        return []
    case_at = _disinfection_case_at(request)
    digits = case_at.strftime("%H%M") if case_at else normalize_hhmm_local(request.case_time)
    variants = [digits, f"{digits[:2]}:{digits[2:]}"] if len(digits) == 4 else []
    candidates: list[dict[str, str]] = []
    for fallback_index, row in enumerate(rows):
        if not isinstance(row, dict):
            continue
        text = str(row.get("text") or "")
        if case_at and not _disinfection_text_matches_case_at(text, case_at):
            continue
        if variants and not any(variant in text for variant in variants):
            continue
        for vehicle in vehicle_ppe_names():
            if vehicle == request.vehicle or not _disinfection_text_matches_vehicle(text, vehicle):
                continue
            row_index = str(row.get("index") if row.get("index") is not None else fallback_index)
            candidates.append(
                {
                    "vehicle": vehicle,
                    "source": "緊急救護消毒",
                    "record_id": f"{(case_at or request.service_case_date()):%Y%m%d}{digits}:{row_index}",
                    "case_id": str(request.case_id or ""),
                    "case_time": digits,
                }
            )
    return candidates


def _effective_disinfection_items(items: list[str]) -> list[str]:
    legacy_default = ["\u6551\u8b77\u8eca\u9ad4", "\u64d4\u67b6\u5e8a"]
    cleaned = [item for item in items if item]
    if cleaned == legacy_default:
        return list(DEFAULT_DISINFECTION_ITEMS)
    return cleaned


def _disinfection_item_ids(items: list[str]) -> list[int]:
    item_ids = {
        '\u6551\u8b77\u8eca\u9ad4': 1,
        '\u64d4\u67b6\u5e8a': 2,
        '\u64d4\u67b6\u5e8a\u588a': 3,
        '\u5152\u7ae5\u64d4\u67b6\u56fa\u5b9a\u5668': 4,
        '\u5b30\u5152\u64d4\u67b6\u56fa\u5b9a\u5668': 5,
        '\u642c\u904b\u6905': 6,
        '\u56fa\u5b9a\u5f0f\u6c27\u6c23\u7d44': 7,
        '\u81ea\u52d5\u7d66\u6c27\u6a5f': 8,
        '\u651c\u5e36\u5f0f\u6c27\u6c23\u7d44(\u542b\u5167\u5bb9\u7269)': 9,
        '\u6025\u6551\u7bb1/\u6025\u6551\u5305': 10,
        '\u651c\u5e36\u5f0f\u62bd\u5438\u5668': 11,
        '\u9577\u80cc\u677f(\u542b\u982d\u90e8\u56fa\u5b9a\u5668)': 12,
        '\u93df\u5f0f\u64d4\u67b6(\u542b\u982d\u90e8\u56fa\u5b9a\u5668)': 13,
        '\u9aa8\u6298\u56fa\u5b9a\u677f': 14,
        '\u62bd\u6c23\u5f0f\u8b77\u6728': 15,
        '\u8ec0\u5e79\u56fa\u5b9a\u5668': 16,
        '\u8840\u6c27\u6fc3\u5ea6\u5206\u6790\u5100': 17,
        '\u9ad4\u6eab\u8a08': 18,
        '\u8840\u58d3\u8a08': 19,
        '\u8840\u7cd6\u6a5f': 20,
        '\u5fc3\u81df\u96fb\u64ca\u53bb\u986b\u5668': 21,
        '\u81ea\u52d5\u5fc3\u80ba\u5fa9\u7526\u6a5f': 22,
        '\u6210\u4eba\u7526\u9192\u7403': 23,
        '\u5152\u7ae5\u7526\u9192\u7403': 24,
        '\u5b30\u5152\u7526\u9192\u7403': 25,
        '\u6210\u4eba\u9838\u5708': 26,
        '\u5152\u7ae5\u9838\u5708': 27,
        '\u6bdb\u6bef/\u88ab\u5b50': 28,
        '\u88ab\u55ae': 29,
        '\u9ad8\u6551\u5305(\u542b\u5167\u5bb9\u7269)': 30,
        '\u5927\u91cf\u50b7\u75c5\u60a3\u4e8b\u4ef6\u5668\u6750\u5305(\u542b\u5167\u5bb9\u7269)': 31,
    }
    return [item_ids[item] for item in items if item in item_ids]


def _verify_saved_disinfection_record(
    driver: webdriver.Chrome, request: AmbulanceReturnRequest,
    cancel_check: Callable[[], None] | None = None,
) -> None:
    if cancel_check:
        cancel_check()
    driver.switch_to.default_content()
    driver.get(_ems_ap_url(EMS_DISINFECTION_AP))
    _switch_to_disinfection_content_if_present(driver, cancel_check=cancel_check)
    _wait_for_disinfection_query_fields(driver)
    _assert_disinfection_not_login(driver, "readback query")
    _set_disinfection_query_date(driver, _disinfection_query_date(request))
    if not _click_disinfection_query(driver):
        raise WebDriverException("消毒回查查詢按鈕不存在。")
    _wait_for_disinfection_query_completed(driver)
    case_at = _disinfection_case_at(request)
    case_time = case_at.strftime("%H%M") if case_at else request.case_time
    if not _open_disinfection_detail_for_case(
        driver, case_time, request.vehicle, case_at=case_at, dispatch_time=request.case_time,
    ):
        raise WebDriverException("消毒回查找不到唯一的同案同車紀錄。")
    _wait_for_disinfection_detail_ready(driver)
    _assert_disinfection_not_login(driver, "readback detail")
    items = _effective_disinfection_items(request.disinfection_items)
    ids = _disinfection_item_ids(items)
    if not ids or len(ids) != len(items):
        raise WebDriverException("消毒回查品項無法完整辨識。")
    saved = driver.execute_script(
        """
        return arguments[0].every(id => {
          const el = document.getElementById(`_selIVBALL_${id}`);
          return !!el && String(el.value) === '1';
        });
        """, ids,
    )
    if saved is not True:
        raise WebDriverException("消毒回查品項與填寫內容不符。")


def _set_disinfection_item_statuses(driver: webdriver.Chrome, items: list[str], status_text: str) -> int:
    selected_ids = _disinfection_item_ids(items)
    if not selected_ids:
        return 0
    return int(
        driver.execute_script(
            """
            const selectedIds = arguments[0];
            let updated = 0;
            for (const id of selectedIds) {
              const select = document.getElementById(`_selIVBALL_${id}`);
              if (!select) continue;
              select.value = '1';
              select.dispatchEvent(new Event('input', {bubbles: true}));
              select.dispatchEvent(new Event('change', {bubbles: true}));
              updated++;
            }
            return updated;
            """,
            selected_ids,
        )
    )

def normalize_hhmm_local(value: str) -> str:
    digits = "".join(ch for ch in str(value or "") if ch.isdigit())
    return digits[:4] if len(digits) >= 4 else digits


def _disinfection_save_document_origin(driver: webdriver.Chrome) -> float | None:
    try:
        origin = driver.execute_script("return window.performance && window.performance.timeOrigin;")
    except WebDriverException:
        return None
    if isinstance(origin, (int, float)) and not isinstance(origin, bool) and 0 < origin < float("inf"):
        return float(origin)
    return None


def _wait_for_disinfection_save_confirmations(
    driver: webdriver.Chrome,
    *,
    save_origin: float | None = None,
    cancel_check: Callable[[], None] | None = None,
    timeout: float = 9,
) -> list[str]:
    # Keep legacy follow-up windows; only a completed navigation permits an earlier readback.
    started = time.monotonic()
    base_deadline = started + timeout
    hard_deadline = base_deadline + 1
    first_native_at: float | None = None
    native_tail_deadline: float | None = None
    swal_tail_deadline: float | None = None
    unknown_confirmation = False
    confirmations: list[str] = []
    terminal_success = False

    def observation_deadline(visible: bool = False) -> float:
        deadline = swal_tail_deadline or native_tail_deadline or base_deadline
        if unknown_confirmation or visible:
            deadline = max(base_deadline, swal_tail_deadline or base_deadline)
        return min(deadline, hard_deadline)

    def record(text: str, kind: str) -> None:
        nonlocal terminal_success, first_native_at, native_tail_deadline, swal_tail_deadline, unknown_confirmation
        if text:
            confirmations.append(text)
        if _save_confirmation_state(text) == "failure":
            raise WebDriverException(f"disinfection save rejected: {text}")
        terminal_success = bool(re.fullmatch(
            r"(?:資料)?(?:儲存成功|存檔成功|存檔完成|成功儲存|操作成功|success)[!！。.\s]*",
            text.strip(), re.IGNORECASE,
        ))
        now = time.monotonic()
        if kind == "native" and first_native_at is None:
            first_native_at = now
            if terminal_success and now <= started + 4 and swal_tail_deadline is None:
                native_tail_deadline = now + 5
        if kind == "sweetalert":
            native_phase_end = min(first_native_at, started + 4) if first_native_at is not None else started + 4
            swal_tail_deadline = max(now, native_phase_end) + 2
        if not terminal_success:
            unknown_confirmation = True

    while True:
        if cancel_check:
            cancel_check()
        try:
            alert = driver.switch_to.alert
            text = str(alert.text or "")
            alert.accept()
            record(text, "native")
        except NoAlertPresentException:
            pass
        else:
            if time.monotonic() >= observation_deadline():
                raise TimeoutException("disinfection save confirmation did not settle")
            continue
        try:
            snapshot = driver.execute_script(
                """
                const overlay = document.querySelector('.swal-overlay--show-modal');
                const state = {
                  origin: window.performance && window.performance.timeOrigin,
                  ready: document.readyState === 'complete',
                  url: location.href,
                  visible: !!overlay, clicked: false, handled: false, text: ''
                };
                if (!overlay) {
                  window.__ambulanceDisinfectionSavePrompt = null;
                  return state;
                }
                const modal = overlay.querySelector('.swal-modal') || overlay;
                state.text = Array.from(modal.querySelectorAll('.swal-title, .swal-text, .swal-content'))
                  .map(el => String(el.innerText || el.textContent || '').trim())
                  .filter(Boolean).join(' ');
                const buttons = Array.from(modal.querySelectorAll('button'));
                const target = modal.querySelector('.swal-button--confirm') ||
                  buttons.find(button => /^(是|確定|OK|Yes)$/i.test(String(button.innerText || button.textContent || button.value || '').trim()));
                const previous = window.__ambulanceDisinfectionSavePrompt;
                state.handled = !!previous && previous.overlay === overlay &&
                  previous.target === target && previous.text === state.text;
                if (target && !target.disabled && !state.handled) {
                  window.__ambulanceDisinfectionSavePrompt = {overlay, target, text: state.text};
                  target.click();
                  state.clicked = true;
                }
                return state;
                """
            )
        except UnexpectedAlertPresentException as exc:
            if not exc.alert_text:
                raise
            record(str(exc.alert_text), "native")
            if time.monotonic() >= observation_deadline():
                raise TimeoutException("disinfection save confirmation did not settle")
            continue
        if isinstance(snapshot, dict):
            text = str(snapshot.get("text") or "")
            if snapshot.get("visible") and _save_confirmation_state(text) == "failure":
                raise WebDriverException(f"disinfection save rejected: {text}")
            if snapshot.get("clicked"):
                record(text, "sweetalert")
                if time.monotonic() >= observation_deadline(visible=True):
                    raise TimeoutException("disinfection save confirmation did not settle")
                continue
            if snapshot.get("visible") and not snapshot.get("handled"):
                terminal_success = False
                unknown_confirmation = True
            origin = snapshot.get("origin")
            url = urlsplit(str(snapshot.get("url") or ""))
            if (
                terminal_success
                and save_origin is not None
                and isinstance(origin, (int, float)) and not isinstance(origin, bool)
                and 0 < origin < float("inf") and origin != save_origin
                and snapshot.get("ready") is True and snapshot.get("visible") is False
                and url.hostname == "emsdt.tyfd.gov.tw" and url.path.startswith("/EmmWeb/")
            ):
                return confirmations
        visible = isinstance(snapshot, dict) and bool(snapshot.get("visible"))
        remaining = observation_deadline(visible=visible) - time.monotonic()
        if remaining <= 0:
            if visible or (swal_tail_deadline is not None and swal_tail_deadline > hard_deadline):
                raise TimeoutException("disinfection save confirmation did not settle within observation budget")
            return confirmations
        time.sleep(min(0.2, remaining))


def _accept_alert_if_present(driver: webdriver.Chrome, timeout: float = 4) -> str:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            alert = driver.switch_to.alert
            text = alert.text
            alert.accept()
            return text
        except Exception:
            time.sleep(0.2)
    return ""


def _confirm_sweetalert_if_present(driver: webdriver.Chrome, timeout: float = 4) -> str:
    deadline = time.time() + timeout
    while time.time() < deadline:
        result = driver.execute_script(
            """
            const overlay = document.querySelector('.swal-overlay--show-modal');
            if (!overlay) return {clicked: false, text: ''};
            const modal = overlay.querySelector('.swal-modal') || overlay;
            const content = Array.from(modal.querySelectorAll('.swal-title, .swal-text, .swal-content'))
              .map(el => String(el.innerText || el.textContent || '').trim())
              .filter(Boolean)
              .join(' ');
            const buttons = Array.from(modal.querySelectorAll('button'));
            const target = modal.querySelector('.swal-button--confirm') ||
              buttons.find(button => /^(是|確定|OK|Yes)$/i.test(String(button.innerText || button.textContent || button.value || '').trim()));
            if (!target) return {clicked: false, text: content};
            target.click();
            return {clicked: true, text: content};
            """
        )
        if isinstance(result, dict) and result.get("clicked"):
            text = str(result.get("text") or "")
            time.sleep(1)
            return text
        time.sleep(0.2)
    return ""


def _click_text_if_present(driver: webdriver.Chrome, texts: list[str]) -> bool:
    for text in texts:
        controls = driver.find_elements(
            By.XPATH,
            f"//button[contains(normalize-space(), '{text}')] | //a[contains(normalize-space(), '{text}')] | //input[contains(@value, '{text}')]",
        )
        for control in controls:
            if control.is_displayed() and control.is_enabled():
                control.click()
                time.sleep(1)
                return True

    script = """
    const texts = arguments[0];
    const controls = Array.from(document.querySelectorAll('a, button, input[type=button], input[type=submit]'))
      .filter(el => el.offsetParent !== null || el.tagName === 'INPUT');
    const target = controls.find(el => {
      const haystack = [el.innerText, el.value, el.title, el.getAttribute('aria-label')].map(x => String(x || '')).join(' ');
      return texts.some(text => haystack.includes(text));
    });
    if (!target) return false;
    target.click();
    return true;
    """
    return bool(driver.execute_script(script, texts))


def _click_save_control(
    driver: webdriver.Chrome,
    cancel_check: Callable[[], None] | None = None,
) -> bool:
    _assert_automation_write_allowed()
    if _click_save_control_in_current_frame(driver, cancel_check=cancel_check):
        return True
    try:
        driver.switch_to.default_content()
    except Exception:
        return False
    if _click_save_control_in_current_frame(driver, cancel_check=cancel_check):
        return True
    return _click_save_control_in_child_frames(driver, cancel_check=cancel_check)


def _click_vehicle_mileage_save(
    driver: webdriver.Chrome,
    cancel_check: Callable[[], None] | None = None,
) -> bool:
    _assert_automation_write_allowed()
    if cancel_check is not None:
        cancel_check()
    clicked = bool(
        driver.execute_script(
            """
            const controls = Array.from(document.querySelectorAll('button,a,input[type=button],input[type=submit]'));
            const target = controls.find(el => {
              if (!el || el.disabled) return false;
              const text = [
                el.id,
                el.name,
                el.value,
                el.title,
                el.innerText,
                el.textContent,
                el.getAttribute('onclick')
              ].map(x => String(x || '')).join(' ');
              return /SaveData\\s*\\(|儲存|存檔/.test(text);
            });
            if (target) {
              target.scrollIntoView({block: 'center', inline: 'center'});
              target.focus && target.focus();
              target.click();
              return true;
            }
            if (typeof SaveData === 'function') {
              SaveData();
              return true;
            }
            return false;
            """
        )
    )
    if clicked:
        time.sleep(1)
        return True
    return _click_save_control(driver, cancel_check=cancel_check)


def _save_vehicle_mileage_form(
    driver: webdriver.Chrome,
    cancel_check: Callable[[], None] | None = None,
) -> str:
    if not _click_vehicle_mileage_save(driver, cancel_check=cancel_check):
        raise WebDriverException("missing vehicle mileage save button")
    alert_text = _accept_alert_if_present(driver)
    sweetalert_text = _confirm_sweetalert_if_present(driver)
    final_alert_text = _accept_alert_if_present(driver, timeout=1)
    if _is_ppe_login_page(driver):
        raise WebDriverException("PPE session returned to login page after vehicle mileage save")
    confirmations = [text for text in (alert_text, sweetalert_text, final_alert_text) if text]
    confirmation = _save_confirmation_state(*confirmations)
    if confirmation == "failure":
        raise WebDriverException(f"vehicle mileage save rejected: {' / '.join(confirmations)}")
    if confirmation == "success" or _is_expected_vehicle_mileage_update_prompt(*confirmations):
        return f"\u5df2\u586b\u5beb\u8eca\u8f1b\u91cc\u7a0b\u3001\u6309\u4e0b\u5132\u5b58\u4e26\u6309\u4e0b\u78ba\u8a8d\uff1a{' / '.join(confirmations)}"
    if confirmations:
        return f"{WAITING_CONFIRMATION_MARKER} vehicle mileage save response not recognized: {' / '.join(confirmations)}"
    return f"{WAITING_CONFIRMATION_MARKER} 已填寫車輛里程並按下儲存，尚需回查保存結果。"


def _confirmation_aware_status(site_key: str, detail: str, *, save_enabled: bool, prefilled_status: str) -> str:
    if not save_enabled:
        return prefilled_status
    if WAITING_CONFIRMATION_MARKER in str(detail or ""):
        return f"{site_key}_waiting_confirmation"
    return f"{site_key}_saved"


def _verify_entry_readback(
    site_label: str, verify: Callable[[], None], progress: Callable[[str], None] | None,
) -> str:
    try:
        try:
            verify()
        except TimeoutException:
            _report_progress(progress, f"{site_label}回查逾時，重新查詢一次")
            verify()
    except (TaskCancellationError, _DutyWorkLogSessionRecoveryError):
        raise
    except (WebDriverException, RuntimeError, ValueError) as exc:
        reason = (exc.msg or "重新查詢後仍逾時") if isinstance(exc, TimeoutException) else str(exc)
        raise WebDriverException(f"{site_label}回查失敗：{reason}") from exc
    return f"{site_label}已重新查詢並核對儲存內容。"


def _verified_save_detail(site_label: str, detail: str, verify: Callable[[], None]) -> str:
    try:
        verify()
    except TaskCancellationError:
        raise
    except (WebDriverException, RuntimeError, ValueError) as exc:
        return f"{WAITING_CONFIRMATION_MARKER} {site_label}已嘗試儲存，但回查尚未確認：{exc}；重試前須先查既有紀錄。"
    return f"{site_label}已重新查詢並核對儲存內容。"


def _save_confirmation_state(*messages: str) -> str:
    text = " ".join(str(message or "").strip() for message in messages if str(message or "").strip()).lower()
    if not text:
        return "unknown"
    compact = re.sub(r"\s+", "", text)
    if any(marker in compact for marker in ("失敗", "錯誤", "未成功", "無法儲存", "error", "failed")):
        return "failure"
    if any(marker in compact for marker in ("儲存成功", "存檔成功", "存檔完成", "成功儲存", "操作成功", "success")):
        return "success"
    return "unknown"


def _is_expected_vehicle_mileage_update_prompt(*messages: str) -> bool:
    pattern = re.compile(r"目前的里程數：[0-9]+\s+更新後里程數：[0-9]+\s+是否更新？")
    normalized = [str(message or "").strip() for message in messages if str(message or "").strip()]
    return bool(normalized) and all(pattern.fullmatch(message) is not None for message in normalized)


def _click_disinfection_save(
    driver: webdriver.Chrome,
    cancel_check: Callable[[], None] | None = None,
) -> bool:
    _assert_automation_write_allowed()
    if cancel_check is not None:
        cancel_check()
    clicked = bool(
        driver.execute_script(
            """
            const target =
              document.getElementById('_btnSave') ||
              document.querySelector('input[name="_btnSave"]') ||
              Array.from(document.querySelectorAll('input[type=button],input[type=submit],button,a')).find(el => {
                const text = [
                  el.id,
                  el.name,
                  el.value,
                  el.title,
                  el.innerText,
                  el.textContent,
                  el.getAttribute('onclick')
                ].map(x => String(x || '')).join(' ');
                return /_btnSave|儲存|存檔/.test(text);
              });
            if (!target || target.disabled) return false;
            target.scrollIntoView({block: 'center', inline: 'center'});
            target.focus && target.focus();
            for (const type of ['mousedown', 'mouseup']) {
              target.dispatchEvent(new MouseEvent(type, {bubbles: true, cancelable: true, view: window}));
            }
            target.click();
            return true;
            """
        )
    )
    if clicked:
        time.sleep(1)
        return True
    return _click_save_control(driver, cancel_check=cancel_check)


def _click_save_control_in_child_frames(
    driver: webdriver.Chrome,
    cancel_check: Callable[[], None] | None = None,
) -> bool:
    try:
        driver.switch_to.default_content()
        frame_count = len(driver.find_elements(By.CSS_SELECTOR, "iframe,frame"))
    except Exception:
        return False
    for index in range(frame_count):
        try:
            driver.switch_to.default_content()
            frame = driver.find_elements(By.CSS_SELECTOR, "iframe,frame")[index]
            driver.switch_to.frame(frame)
            if _click_save_control_in_current_frame(driver, cancel_check=cancel_check):
                return True
            nested_count = len(driver.find_elements(By.CSS_SELECTOR, "iframe,frame"))
            for nested_index in range(nested_count):
                driver.switch_to.default_content()
                frame = driver.find_elements(By.CSS_SELECTOR, "iframe,frame")[index]
                driver.switch_to.frame(frame)
                nested_frame = driver.find_elements(By.CSS_SELECTOR, "iframe,frame")[nested_index]
                driver.switch_to.frame(nested_frame)
                if _click_save_control_in_current_frame(driver, cancel_check=cancel_check):
                    return True
        except WebDriverException:
            continue
    return False


def _click_save_control_in_current_frame(
    driver: webdriver.Chrome,
    cancel_check: Callable[[], None] | None = None,
) -> bool:
    if cancel_check is not None:
        cancel_check()
    clicked = bool(
        driver.execute_script(
            """
            const labels = ['儲存', '存檔', '保存', '送出', '確定', 'Save', 'Submit'];
            const controls = Array.from(document.querySelectorAll([
              'button',
              'a',
              'input[type=button]',
              'input[type=submit]',
              'input[type=image]',
              '[role=button]',
              '[onclick]',
              'img',
              'span',
              'div'
            ].join(',')));
            function visible(el) {
              if (!el || el.disabled) return false;
              if (String(el.type || '').toLowerCase() === 'hidden') return false;
              const style = window.getComputedStyle(el);
              if (style.display === 'none' || style.visibility === 'hidden') return false;
              const rect = el.getBoundingClientRect();
              return rect.width > 0 && rect.height > 0 || el.offsetParent !== null || el.tagName === 'INPUT';
            }
            function score(el) {
              const text = [
                el.id,
                el.name,
                el.value,
                el.alt,
                el.title,
                el.innerText,
                el.textContent,
                el.getAttribute('aria-label'),
                el.getAttribute('onclick'),
                el.getAttribute('src')
              ]
                .map(x => String(x || '')).join(' ');
              const lower = text.toLowerCase();
              if (/_?btnsave|btn.?save|save|submit|update|confirm|dosave|saveform/.test(lower)) return 4;
              if (String(el.type || '').toLowerCase() === 'submit') return 2;
              if (labels.some(label => text.includes(label))) return 2;
              const parentText = el.parentElement ? String(el.parentElement.innerText || el.parentElement.textContent || '') : '';
              if (labels.some(label => parentText.includes(label))) return 1;
              return 0;
            }
            const candidates = controls
              .filter(visible)
              .map(el => ({el, score: score(el)}))
              .filter(item => item.score > 0)
              .sort((a, b) => b.score - a.score);
            const target = candidates.length ? candidates[0].el : null;
            if (!target) return false;
            target.scrollIntoView({block: 'center', inline: 'center'});
            target.focus && target.focus();
            for (const type of ['mousedown', 'mouseup']) {
              target.dispatchEvent(new MouseEvent(type, {bubbles: true, cancelable: true, view: window}));
            }
            if (typeof target.click === 'function') target.click();
            return true;
            """
        )
    )
    if clicked:
        time.sleep(1)
    return clicked


def _select_vehicle_record(driver: webdriver.Chrome, vehicle_label: str) -> None:
    vehicle_button_locator = (
        By.XPATH,
        f"//tr[.//td[contains(normalize-space(), '{vehicle_label}')]]//button[contains(normalize-space(), '\u767b\u6253')]",
    )
    buttons = driver.find_elements(*vehicle_button_locator)
    if buttons:
        def click_vehicle_record_when_ready(current):
            try:
                current_buttons = current.find_elements(*vehicle_button_locator)
                if not current_buttons:
                    return False
                current_buttons[0].click()
                return True
            except (ElementClickInterceptedException, StaleElementReferenceException):
                # PPE can show an enabled edit button underneath its loading overlay.
                return False

        WebDriverWait(driver, 20).until(
            click_vehicle_record_when_ready,
            f"車輛 {vehicle_label} 登打按鈕仍被載入畫面遮擋或尚未就緒，請稍後重試。",
        )
        return

    script = """
    const vehicleLabel = String(arguments[0] || '').trim();
    const normalized = value => String(value ?? '').replace(/\\s+/g, '').toLowerCase();
    const wanted = normalized(vehicleLabel);
    const rowValue = (row, field) => {
      if (!row) return '';
      try {
        return typeof row.get === 'function' ? row.get(field) : row[field];
      } catch (_) {
        return row[field];
      }
    };
    const rowText = row => {
      if (!row) return '';
      const plain = typeof row.toJSON === 'function' ? row.toJSON() : row;
      const fields = [
        'License', 'PlateNo', 'CarNo', 'VehicleNo', 'VehicleName', 'Name', 'Text', 'Label',
        'UseCarNo', 'CarNumber', 'LicensePlate', '車號', '車牌號碼'
      ];
      const values = fields.map(field => rowValue(plain, field) ?? rowValue(row, field));
      if (plain && typeof plain === 'object') values.push(...Object.values(plain));
      return values.join(' ');
    };
    const clickControl = row => {
      if (!row) return false;
      row.scrollIntoView && row.scrollIntoView({block: 'center', inline: 'center'});
      const controls = Array.from(row.querySelectorAll('input, button, a'));
      const control = controls.find(el => {
        const text = [el.value, el.innerText, el.title, el.getAttribute('aria-label')]
          .map(value => String(value || '')).join(' ');
        return text.includes('登打') || text.includes('選擇') || text.includes('明細') || el.type === 'radio';
      }) || row;
      if (typeof control.click !== 'function') return false;
      control.click();
      return true;
    };
    const grid = window.jQuery ? window.jQuery('#grid').data('kendoGrid') : null;
    if (grid && grid.dataSource && typeof grid.dataSource.data === 'function') {
      const dataSource = grid.dataSource;
      const data = Array.from(dataSource.data());
      const total = Number(typeof dataSource.total === 'function' ? dataSource.total() : data.length) || data.length;
      const pageSize = Number(typeof dataSource.pageSize === 'function' ? dataSource.pageSize() : data.length) || data.length || 1;
      const serverPaged = total > data.length;
      const rowIndex = data.findIndex(row => normalized(rowText(row)).includes(wanted));
      if (rowIndex >= 0) {
        const model = data[rowIndex];
        const uid = String(rowValue(model, 'uid') || model.uid || '');
        const renderedRows = () => {
          const body = grid.tbody && grid.tbody[0] ? grid.tbody[0] : document.querySelector('#grid tbody');
          return body ? Array.from(body.querySelectorAll('tr')) : [];
        };
        const renderedRow = () => renderedRows().find(row => {
          if (uid && String(row.getAttribute('data-uid') || '') === uid) return true;
          return normalized(row.innerText || row.textContent || '').includes(wanted);
        });
        let row = renderedRow();
        if (clickControl(row)) return {ok: true, vehicle_found: true, row_index: rowIndex};
        const currentPage = Number(typeof dataSource.page === 'function' ? dataSource.page() : 1) || 1;
        const targetPage = pageSize ? Math.floor(rowIndex / pageSize) + 1 : currentPage;
        if (!serverPaged && targetPage !== currentPage && typeof dataSource.page === 'function') {
          dataSource.page(targetPage);
        }
        const scrollTargets = [
          grid.content && grid.content[0],
          document.querySelector('#grid .k-grid-content'),
          document.querySelector('#grid .k-grid-content-locked')
        ].filter(Boolean);
        const rendered = renderedRows();
        const rowHeight = rendered.length > 1
          ? rendered[1].getBoundingClientRect().height
          : (rendered[0] ? rendered[0].getBoundingClientRect().height : 42);
        const visibleIndex = serverPaged ? rowIndex : rowIndex % pageSize;
        scrollTargets.forEach(target => {
          target.scrollTop = Math.max(0, visibleIndex * (rowHeight || 42));
          target.dispatchEvent(new Event('scroll', {bubbles: true}));
        });
        row = renderedRow();
        if (clickControl(row)) return {ok: true, vehicle_found: true, row_index: rowIndex};
        return {ok: false, vehicle_found: true, row_index: rowIndex, needs_retry: true};
      }
      const currentPage = Number(typeof dataSource.page === 'function' ? dataSource.page() : 1) || 1;
      const pageCount = Math.ceil(total / pageSize);
      if (total > data.length && currentPage < pageCount && typeof dataSource.page === 'function') {
        dataSource.page(currentPage + 1);
        return {ok: false, vehicle_found: false, needs_retry: true, next_page: currentPage + 1};
      }
    }
    const rows = Array.from(document.querySelectorAll('tr, .row, [role=row]'));
    const row = rows.find(item => normalized(item.innerText || item.textContent || '').includes(wanted));
    if (clickControl(row)) return {ok: true, vehicle_found: true};
    const select = Array.from(document.querySelectorAll('select')).find(el => {
      return Array.from(el.options || []).some(option => normalized(option.text).includes(wanted));
    });
    if (select) {
      const option = Array.from(select.options).find(option => normalized(option.text).includes(wanted));
      select.value = option.value;
      select.dispatchEvent(new Event('change', {bubbles: true}));
      return {ok: true, vehicle_found: true};
    }
    return {ok: false, vehicle_found: false};
    """
    for _ in range(10):
        result = driver.execute_script(script, vehicle_label)
        if isinstance(result, dict):
            if result.get("ok"):
                return
            if result.get("vehicle_found") or result.get("needs_retry"):
                time.sleep(0.4)
                continue
        elif result:
            return
        break
    raise WebDriverException(f"vehicle not found: {vehicle_label}")


def _with_vehicle_update_identity(
    update_context: dict[str, object] | None,
    vehicle_request: AmbulanceReturnRequest,
    vehicle_index: int,
) -> dict[str, object] | None:
    if not isinstance(update_context, dict):
        return None
    context = dict(update_context)
    context.setdefault("vehicle_index", int(vehicle_index))
    context.setdefault(
        "vehicle_key",
        str(vehicle_request.vehicle or "").strip() or f"{vehicle_index}車",
    )
    return context


def _previous_vehicle_request_for_update(
    update_context: dict[str, object] | None,
    current_request: AmbulanceReturnRequest | None,
    *,
    site_label: str,
) -> AmbulanceReturnRequest | None:
    if not isinstance(update_context, dict):
        return None
    previous_task = update_context.get("previous_task")
    if not isinstance(previous_task, dict):
        return None
    try:
        previous_requests = AmbulanceReturnRequest.from_dict(previous_task).vehicle_requests()
    except (TypeError, ValueError) as exc:
        raise WebDriverException(f"invalid previous task for {site_label}: {exc}") from exc
    if not previous_requests:
        return None
    if len(previous_requests) == 1:
        return previous_requests[0]

    current_vehicle = str(getattr(current_request, "vehicle", "") or "").strip()
    if current_vehicle:
        matches = [item for item in previous_requests if str(item.vehicle or "").strip() == current_vehicle]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            raise WebDriverException(f"ambiguous previous vehicle for {site_label}: {current_vehicle}")

    try:
        vehicle_index = int(update_context.get("vehicle_index") or 0)
    except (TypeError, ValueError):
        vehicle_index = 0
    if 1 <= vehicle_index <= len(previous_requests):
        return previous_requests[vehicle_index - 1]
    raise WebDriverException(
        f"missing stable previous vehicle identity for {site_label}: "
        f"vehicle={current_vehicle or 'empty'} index={vehicle_index or 'empty'}"
    )


def _vehicle_mileage_previous_request(
    update_context: dict[str, object] | None,
    current_request: AmbulanceReturnRequest | None = None,
) -> AmbulanceReturnRequest | None:
    return _previous_vehicle_request_for_update(
        update_context,
        current_request,
        site_label="vehicle mileage",
    )


def _vehicle_mileage_values(
    request: AmbulanceReturnRequest, start_mileage: str, *, start_at: datetime | None = None,
) -> dict[str, str]:
    end_mileage = _resolve_end_mileage(start_mileage, request.mileage)
    start_day = start_at.strftime("%Y%m%d") if start_at else request.service_case_date().strftime("%Y%m%d")
    start_time = start_at.strftime("%H%M") if start_at else request.case_time
    return {
        "\u958b\u59cb\u65e5\u671f": start_day,
        "\u958b\u59cb\u6642\u9593": start_time,
        "\u7d50\u675f\u65e5\u671f": request.service_return_date().strftime("%Y%m%d"),
        "\u7d50\u675f\u6642\u9593": request.return_time,
        "\u958b\u59cb\u91cc\u7a0b": start_mileage,
        "\u7d50\u675f\u91cc\u7a0b": end_mileage,
        "\u4e8b\u7531": "\u706b\u8b66" if request.service_type == "disaster" else "\u6551\u8b77",
        "\u524d\u5f80\u5730\u9ede": clean_case_address(request.case_address),
        "\u99d5\u99db\u4eba": request.driver,
    }


def _vehicle_mileage_matching_row_indices(
    driver: webdriver.Chrome,
    matched_request: AmbulanceReturnRequest,
    *, start_at: datetime | None = None,
) -> list[int]:
    raw_mileage = str(matched_request.mileage or "").strip()
    start_day = start_at.strftime("%Y%m%d") if start_at else matched_request.service_case_date().strftime("%Y%m%d")
    start_time = start_at.strftime("%H%M") if start_at else normalize_hhmm_local(matched_request.case_time)
    expected = {
        "StartDay": start_day,
        "StartTime": start_time,
        "EndDay": matched_request.service_return_date().strftime("%Y%m%d"),
        "EndTime": normalize_hhmm_local(matched_request.return_time),
        "EndMileage": "" if raw_mileage.startswith("+") else raw_mileage,
        "EndMileageDelta": raw_mileage[1:] if raw_mileage.startswith("+") else "",
        "Destination": clean_case_address(matched_request.case_address),
        "DriverName": str(matched_request.driver or "").strip(),
    }
    result = driver.execute_script(
        """
        const expected = arguments[0];
        const grid = window.$ && $("#grid").data("kendoGrid");
        if (!grid) return {ok: false, reason: 'grid not found'};
        const rows = grid.dataSource.data();
        const norm = value => String(value ?? '').replace(/\\s+/g, '').trim();
        const exactIfProvided = (actual, wanted) => !norm(wanted) || norm(actual) === norm(wanted);
        const dayMatches = (actual, wanted) => {
          let day = norm(actual).replace(/\\D/g, '');
          if (day.length === 7) day = String(Number(day.slice(0, 3)) + 1911) + day.slice(3);
          return !norm(wanted) || day === norm(wanted);
        };
        const mileageMatches = row => {
          if (norm(expected.EndMileageDelta)) {
            const start = Number(norm(row.StartMileage));
            const delta = Number(norm(expected.EndMileageDelta));
            const end = Number(norm(row.EndMileage));
            return Number.isFinite(start) && Number.isFinite(delta) && Number.isFinite(end)
              && end === start + delta;
          }
          return exactIfProvided(row.EndMileage, expected.EndMileage);
        };
        const matches = [];
        rows.forEach((row, index) => {
          if (
            dayMatches(row.StartDay, expected.StartDay)
            && exactIfProvided(row.StartTime, expected.StartTime)
            && dayMatches(row.EndDay, expected.EndDay)
            && exactIfProvided(row.EndTime, expected.EndTime)
            && mileageMatches(row)
            && exactIfProvided(row.Destination, expected.Destination)
            && exactIfProvided(row.DriverName, expected.DriverName)
          ) matches.push(index);
        });
        return {ok: true, matches};
        """,
        expected,
    )
    if not isinstance(result, dict) or not result.get("ok"):
        raise WebDriverException(f"vehicle mileage grid unavailable: {result}")
    matches = result.get("matches")
    if not isinstance(matches, list):
        raise WebDriverException(f"invalid vehicle mileage match result: {result}")
    return [int(index) for index in matches]


def _find_vehicle_mileage_row_index(driver: webdriver.Chrome, previous_request: AmbulanceReturnRequest) -> int:
    exact_matches = _vehicle_mileage_matching_row_indices(driver, previous_request)
    if len(exact_matches) != 1:
        raise WebDriverException(
            f"vehicle mileage row must match exactly once: "
            f"vehicle={previous_request.vehicle} matches={exact_matches}"
        )
    return exact_matches[0]



def _vehicle_mileage_row_value(driver: webdriver.Chrome, row_index: int, field_name: str) -> str:
    value = driver.execute_script(
        """
        const rowIndex = arguments[0];
        const fieldName = arguments[1];
        const grid = window.$ && $("#grid").data("kendoGrid");
        if (!grid) return '';
        const row = grid.dataSource.data()[rowIndex];
        if (!row) return '';
        return String(row.get ? row.get(fieldName) : row[fieldName] || '');
        """,
        row_index,
        field_name,
    )
    value = str(value or "").strip()
    if not value:
        raise WebDriverException(f"vehicle mileage row value not found: {field_name}")
    return value


def _delete_vehicle_mileage_row(driver: webdriver.Chrome, previous_request: AmbulanceReturnRequest) -> str:
    row_index = _find_vehicle_mileage_row_index(driver, previous_request)
    result = driver.execute_script(
        """
        const rowIndex = arguments[0];
        const grid = window.$ && $("#grid").data("kendoGrid");
        if (!grid) return {ok: false, reason: 'grid not found'};
        const row = grid.dataSource.data()[rowIndex];
        if (!row) return {ok: false, reason: 'row not found'};
        const id = row.Id || (row.get && row.get('Id')) || '';
        if (id) {
          if (!Array.isArray(window.deleteList)) window.deleteList = [];
          window.deleteList.push(id);
        }
        grid.dataSource.remove(row);
        grid.refresh();
        return {ok: true, id: String(id || ''), rowIndex};
        """,
        row_index,
    )
    if not isinstance(result, dict) or not result.get("ok"):
        raise WebDriverException(f"vehicle mileage row delete failed: {result}")
    return f"row={result.get('rowIndex')} id={result.get('id') or 'new'}"


def _extract_latest_end_mileage(driver: webdriver.Chrome) -> str:
    script = """
    const grid = window.$ && $("#grid").data("kendoGrid");
    if (grid) {
      const values = grid.dataSource.data().map(item => Number(item.EndMileage || 0)).filter(value => value > 0);
      if (values.length) return String(Math.max(...values));
    }
    const textOf = el => String(el && (el.innerText || el.value || el.textContent) || '').trim();
    const rows = Array.from(document.querySelectorAll('tr')).map(row => {
      return Array.from(row.querySelectorAll('td, th')).map(textOf).filter(Boolean);
    }).filter(cells => cells.length);
    for (const cells of rows) {
      const joined = cells.join(' ');
      if (!joined.includes('結束') && !joined.includes('里程')) continue;
      const nums = joined.match(/\\d{4,7}/g);
      if (nums && nums.length) return nums[nums.length - 1];
    }
    const nums = document.body.innerText.match(/\\d{4,7}/g);
    return nums && nums.length ? nums[nums.length - 1] : '';
    """
    value = str(driver.execute_script(script) or "").strip()
    if not value:
        raise WebDriverException("latest end mileage not found")
    return value


def _add_vehicle_mileage_row(driver: webdriver.Chrome) -> None:
    added = driver.execute_script(
        """
        if (typeof addRow === 'function') {
          addRow();
          return true;
        }
        return false;
        """
    )
    if not added:
        if not _click_text_if_present(driver, ["\u65b0\u589e"]):
            raise WebDriverException("add vehicle mileage row button not found")


def _resolve_end_mileage(start_mileage: str, raw_mileage: str) -> str:
    raw = str(raw_mileage or "").strip()
    if raw.startswith("+"):
        return str(int(start_mileage) + int(raw[1:]))
    return raw


def _vehicle_mileage_driver_value(
    driver: webdriver.Chrome,
    driver_name: str,
    row_index: int = 0,
) -> str:
    context = driver.execute_script(
        """
        const rowIndex = arguments[0] || 0;
        const grid = window.$ && $("#grid").data("kendoGrid");
        const row = grid && grid.dataSource.data()[rowIndex];
        return {
          options: Array.isArray(window.driverList) ? window.driverList : [],
          row_driver: row ? String(row.Driver || '') : '',
          row_driver_name: row ? String(row.DriverName || '') : '',
        };
        """,
        row_index,
    )
    context = dict(context) if isinstance(context, dict) else {}
    options = context.get("options")
    value = _ppe_option_value(options, driver_name)
    if value:
        return value
    row_name = _normalize_ppe_option_name(context.get("row_driver_name"))
    row_value = str(context.get("row_driver") or "").strip()
    if row_name == _normalize_ppe_option_name(driver_name) and row_value and row_value != "0":
        return row_value
    candidates = ",".join(_ppe_option_names(options)) or "none"
    raise WebDriverException(
        f"missing vehicle mileage driver: requested={driver_name}; candidates={candidates}"
    )


def _fill_vehicle_grid_values(driver: webdriver.Chrome, values: dict[str, str], row_index: int = 0) -> None:
    driver_name = str(values.get("駕駛人") or "").strip()
    driver_value = _vehicle_mileage_driver_value(driver, driver_name, row_index=row_index)
    missing = driver.execute_script(
        """
        const values = arguments[0];
        const rowIndex = arguments[1] || 0;
        const driverId = arguments[2];
        const grid = window.$ && $("#grid").data("kendoGrid");
        if (!grid) return ['grid'];
        const rows = grid.dataSource.data();
        if (!rows.length) return ['newRow'];
        const row = rows[rowIndex];
        if (!row) return ['row'];
        const driverName = values['駕駛人'] || '';
        if (!driverId) return ['Driver'];
        const pairs = {
          StartDay: values['開始日期'],
          StartTime: values['開始時間'],
          EndDay: values['結束日期'],
          EndTime: values['結束時間'],
          StartMileage: Number(values['開始里程']),
          EndMileage: Number(values['結束里程']),
          Mileage: Number(values['結束里程']) - Number(values['開始里程']),
          Reason: values['事由'],
          Destination: values['前往地點'],
          DeptNo: row.DeptNo || '3012',
          DeptName: '新坡分隊',
          Driver: driverId,
          DriverName: driverName,
        };
        for (const [key, value] of Object.entries(pairs)) {
          if (value !== undefined && value !== null && value !== '') row.set(key, value);
        }
        grid.refresh();
        const missing = [];
        for (const key of ['StartTime', 'EndTime', 'EndMileage', 'Reason', 'Destination', 'Driver', 'DriverName']) {
          if (!row.get(key)) missing.push(key);
        }
        return missing;
        """,
        values,
        row_index,
        driver_value,
    )
    if missing:
        raise WebDriverException(f"vehicle mileage grid values not filled: {missing}")


def _fill_form_by_labels(driver: webdriver.Chrome, values: dict[str, str]) -> None:
    script = """
    const values = arguments[0];
    function writable(el) {
      return el && !el.disabled && !el.readOnly && ['INPUT', 'TEXTAREA', 'SELECT'].includes(el.tagName);
    }
    function setValue(el, value) {
      if (!writable(el) || value === undefined || value === null || String(value) === '') return false;
      if (el.tagName === 'SELECT') {
        const option = Array.from(el.options || []).find(item => item.text.includes(value) || item.value === value);
        if (!option) return false;
        el.value = option.value;
      } else {
        el.value = String(value);
      }
      el.dispatchEvent(new Event('input', { bubbles: true }));
      el.dispatchEvent(new Event('change', { bubbles: true }));
      return true;
    }
    function findControl(labelText) {
      const labels = Array.from(document.querySelectorAll('label, td, th, div, span'));
      const label = labels.find(el => (el.innerText || '').replace(/\\s+/g, '').includes(labelText));
      if (!label) return null;
      const scoped = Array.from(label.querySelectorAll('input, textarea, select')).find(writable);
      if (scoped) return scoped;
      let node = label.nextElementSibling;
      for (let i = 0; node && i < 4; i++, node = node.nextElementSibling) {
        const direct = writable(node) ? node : Array.from(node.querySelectorAll?.('input, textarea, select') || []).find(writable);
        if (direct) return direct;
      }
      const row = label.closest('tr, .form-group, .row');
      if (row) {
        const inRow = Array.from(row.querySelectorAll('input, textarea, select')).find(writable);
        if (inRow) return inRow;
      }
      return null;
    }
    const missing = [];
    for (const [label, value] of Object.entries(values)) {
      const control = findControl(label);
      if (!setValue(control, value)) missing.push(label);
    }
    return missing;
    """
    missing = driver.execute_script(script, values)
    if missing:
        raise WebDriverException(f"vehicle mileage fields not found: {missing}")


def _assert_vehicle_mileage_values_present(driver: webdriver.Chrome, values: dict[str, str], row_index: int = 0) -> None:
    expected = [values[key] for key in ("\u958b\u59cb\u6642\u9593", "\u7d50\u675f\u6642\u9593", "\u7d50\u675f\u91cc\u7a0b") if values.get(key)]
    script = """
    const expected = arguments[0];
    const rowIndex = arguments[1] || 0;
    const grid = window.$ && $("#grid").data("kendoGrid");
    if (grid && grid.dataSource.data().length) {
      const row = grid.dataSource.data()[rowIndex];
      if (!row) return expected;
      const values = [row.StartTime, row.EndTime, String(row.EndMileage || '')].map(item => String(item || ''));
      return expected.filter(item => !values.includes(String(item)));
    }
    const values = Array.from(document.querySelectorAll('input, textarea, select')).map(el => String(el.value || ''));
    return expected.filter(item => !values.includes(String(item)));
    """
    missing = driver.execute_script(script, expected, row_index)
    if missing:
        raise WebDriverException(f"vehicle mileage values not filled: {missing}")


def _read_duty_personnel_ids(driver: webdriver.Chrome, names: tuple[str, ...]) -> dict[str, set[str]]:
    driver.get(_ap_url(DUTY_WORK_LOG_AP))
    _click_by_text_or_id(driver, ["_btnInsert"], ["新增"])
    read_rows = """
    const wanted = new Set(arguments[0]);
    const result = [];
    function add(name, idNumber) {
      name = String(name || '').trim();
      idNumber = String(idNumber || '').trim().toUpperCase();
      if (wanted.has(name) && /^[A-Z][1289][0-9]{8}$/.test(idNumber)) {
        result.push({name, id_number: idNumber});
      }
    }
    for (const option of document.querySelectorAll('#_selMan option, #_selManData option')) {
      const parts = String(option.value || '').split(',');
      add(option.text, parts[option.closest('select').id === '_selManData' ? 1 : 0]);
    }
    for (const box of document.querySelectorAll('input[name="_chkUser"]')) {
      const [idNumber, ...name] = String(box.value || '').split(',');
      add(name.join(','), idNumber);
    }
    return result;
    """

    def collect() -> None:
        for row in driver.execute_script(read_rows, names) or ():
            if not isinstance(row, dict):
                continue
            name = row.get("name")
            number = str(row.get("id_number") or "").strip().upper()
            if name in names and _ID_NUMBER_IN_TEXT_RE.fullmatch(number):
                matches.setdefault(name, set()).add(number)

    matches: dict[str, set[str]] = {}
    collect()
    if all(len(matches.get(name, ())) == 1 for name in names):
        return matches

    # Read the separate personnel picker using the same authenticated session.
    if not driver.execute_script("return !!document.getElementById('_btnOpenWin');"):
        return matches
    main_handle = driver.current_window_handle
    before = set(driver.window_handles)
    popup = None
    try:
        _click_by_text_or_id(driver, ["_btnOpenWin"], [])
        new_handles = WebDriverWait(driver, 6).until(lambda current: set(current.window_handles) - before)
        if len(new_handles) == 1:
            popup = next(iter(new_handles))
            driver.switch_to.window(popup)
            WebDriverWait(driver, 6).until(
                lambda current: current.execute_script(
                    "return document.readyState === 'complete' && !!document.querySelector('input[name=_chkUser]');"
                )
            )
            collect()
    except TimeoutException:
        pass
    finally:
        if popup is not None and popup in driver.window_handles:
            driver.close()
        driver.switch_to.window(main_handle)
    return matches


def _open_case_query(driver: webdriver.Chrome, lookup_range: str = "24h") -> None:
    driver.get(_ap_url(DUTY_WORK_LOG_AP))
    time.sleep(1)
    _click_by_text_or_id(driver, ["_btnInsert"], ["\u65b0\u589e"])
    time.sleep(1)
    _click_by_text_or_id(driver, ["_btnReCallntman"], ["\u7531\u6848\u4ef6\u5e36\u5165"])
    _switch_to_window_containing(driver, "_txtSDATE")
    time.sleep(1.5)
    _set_case_query_date_range(driver, lookup_range=lookup_range)
    _click_query_if_present(driver)


def _duty_login_credential_attempts(
    request_or_preferred: AmbulanceReturnRequest | list[str] | None = None,
) -> list[DutyCredential]:
    if isinstance(request_or_preferred, AmbulanceReturnRequest):
        return [
            credential
            for credential, _source in task_login_credential_attempts(request_or_preferred, duty_password=True)
        ]

    attempts = []
    seen: set[str] = set()
    for user_id in request_or_preferred or []:
        credential = load_duty_credential([user_id], fallback_user_id="", allow_default=False)
        if credential is None:
            continue
        key = credential.user_id.lower()
        if key in seen:
            continue
        seen.add(key)
        attempts.append(credential)
    fallback = load_duty_credential(None, fallback_user_id="", allow_default=True)
    if fallback is not None and fallback.user_id.lower() not in seen:
        attempts.append(fallback)
    return attempts


def _case_lookup_duty_login_candidates() -> list[str]:
    candidates: list[str] = []
    recent = load_recent_synced_duty_credential()
    if recent is not None:
        candidates.append(recent.user_id)
    synced = load_synced_worker_credential()
    if synced is not None:
        candidates.append(synced.user_id)

    result: list[str] = []
    seen: set[str] = set()
    for user_id in candidates:
        value = str(user_id or "").strip()
        key = value.lower()
        if value and key not in seen:
            result.append(value)
            seen.add(key)
    return result


def _ensure_duty_login(
    driver: webdriver.Chrome,
    request_or_preferred: AmbulanceReturnRequest | list[str] | None = None,
) -> bool:
    driver.get(f"{BASE_URL}/login119")
    time.sleep(1)
    if _looks_logged_in(driver):
        return True
    credentials = _duty_login_credential_attempts(request_or_preferred)
    if not credentials:
        return False
    for credential in credentials:
        if _attempt_duty_login(driver, credential):
            return True
        driver.get(f"{BASE_URL}/login119")
        time.sleep(1)
    return False


def _attempt_duty_login(driver: webdriver.Chrome, credential) -> bool:
    try:
        wait = WebDriverWait(driver, 10)
        username = wait.until(EC.presence_of_element_located((By.ID, "_txtUsername")))
        password = driver.find_element(By.ID, "_txtPassword")
        username.clear()
        username.send_keys(credential.user_id)
        password.clear()
        password.send_keys(credential.password)
        driver.find_element(By.NAME, "login").click()
        deadline = time.time() + 8
        while time.time() < deadline:
            if _looks_logged_in(driver):
                return True
            if _login_error_text(driver):
                return False
            time.sleep(1)
        driver.get(_ap_url(DUTY_WORK_LOG_AP))
        time.sleep(1.5)
        if _login_form_present(driver):
            return False
        return True
    except (TimeoutException, WebDriverException):
        return False


def _login_form_present(driver: webdriver.Chrome) -> bool:
    try:
        return bool(
            driver.execute_script(
                "return !!document.getElementById('_txtUsername') && !!document.getElementById('_txtPassword');"
            )
        )
    except WebDriverException:
        return False


def _login_error_text(driver: webdriver.Chrome) -> str:
    try:
        text = driver.execute_script("return document.body ? document.body.innerText : '';") or ""
    except WebDriverException:
        return ""
    markers = [
        "帳號密碼有誤",
        "尚未申請帳號權限",
    ]
    return text if any(marker in text for marker in markers) else ""


def _looks_logged_in(driver: webdriver.Chrome) -> bool:
    try:
        text = driver.execute_script(
            """
            const parts = [];
            function collect(win) {
              try {
                if (win.document && win.document.body) parts.push(win.document.body.innerText || '');
                for (let i = 0; i < win.frames.length; i++) collect(win.frames[i]);
              } catch (e) {}
            }
            collect(window);
            return parts.join('\\n');
            """
        )
    except WebDriverException:
        return False
    return "\u4e3b\u8981\u4f5c\u696d\u9078\u55ae" in text or "\u6d88\u9632\u52e4\u52d9\u7ba1\u7406\u7cfb\u7d71" in text


def _ap_url(ap_name: str) -> str:
    return (
        f"{BASE_URL}/ActionControlServlet?id=00&APname={ap_name}"
        f"&pushButton=load&nextAPname={ap_name}&_txtFirstEntry=TRUE"
    )


def _click_by_text_or_id(driver: webdriver.Chrome, ids: list[str], texts: list[str]) -> None:
    script = """
    const ids = arguments[0];
    const texts = arguments[1];
    function isClickable(el) {
      if (!el || el.disabled) return false;
      if (String(el.type || '').toLowerCase() === 'hidden') return false;
      const style = window.getComputedStyle(el);
      if (style.display === 'none' || style.visibility === 'hidden') return false;
      return true;
    }
    for (const id of ids) {
      const matches = Array.from(document.querySelectorAll(`[id="${CSS.escape(id)}"]`));
      const el = matches.find(isClickable);
      if (el) { el.click(); return {ok: true, via: id}; }
    }
    const controls = Array.from(document.querySelectorAll('input, button, a'));
    const target = controls.find(el => {
      if (!isClickable(el)) return false;
      const haystack = [el.value, el.innerText, el.title, el.id, el.name].map(x => String(x || '')).join(' ');
      return texts.some(text => haystack.includes(text));
    });
    if (target) { target.click(); return {ok: true, via: target.id || target.value || target.innerText}; }
    return {ok: false};
    """
    def click_when_ready(current):
        result = current.execute_script(script, ids, texts)
        return result if isinstance(result, dict) and result.get("ok") else False

    WebDriverWait(driver, 12).until(click_when_ready, f"control not found: {ids} {texts}")


def _switch_to_newest_window(driver: webdriver.Chrome) -> None:
    latest_handle = driver.current_window_handle
    deadline = time.time() + 5
    while time.time() < deadline:
        handles = driver.window_handles
        if handles:
            latest_handle = handles[-1]
        if len(handles) > 1:
            break
        time.sleep(0.2)
    driver.switch_to.window(latest_handle)


def _switch_to_window_containing(driver: webdriver.Chrome, text: str) -> None:
    WebDriverWait(driver, 10).until(
        lambda current: _try_switch_to_window_containing(current, text),
        f"window containing text not found: {text}",
    )


def _try_switch_to_window_containing(driver: webdriver.Chrome, text: str) -> bool:
    for handle in driver.window_handles:
        driver.switch_to.window(handle)
        try:
            if text.startswith("_"):
                if driver.execute_script(
                    "return document.readyState === 'complete' && !!document.getElementById(arguments[0]);", text
                ):
                    return True
                continue
            if text in driver.page_source:
                return True
        except WebDriverException:
            continue
    return False


def _switch_to_work_log_form(driver: webdriver.Chrome) -> None:
    deadline = time.time() + 8
    while time.time() < deadline:
        for handle in driver.window_handles:
            driver.switch_to.window(handle)
            try:
                if driver.execute_script("return !!document.getElementById('_areMan') || !!document.getElementById('_areStatus');"):
                    return
            except WebDriverException:
                continue
        time.sleep(0.3)
    raise WebDriverException("work log form not found after case choose")


def _switch_to_work_log_form_for_case(driver: webdriver.Chrome, case: dict[str, str]) -> None:
    address = case.get("address", "")
    return_time = case.get("return_time", "")
    deadline = time.time() + 8
    while time.time() < deadline:
        for handle in driver.window_handles:
            driver.switch_to.window(handle)
            try:
                matched = driver.execute_script(
                    """
                    const address = arguments[0];
                    const returnTime = arguments[1];
                    const description = String(document.getElementById('_areDescription')?.value || '');
                    const hasForm = !!document.getElementById('_areMan') || !!document.getElementById('_areStatus');
                    if (!hasForm) return false;
                    if (address && description.includes(address)) return true;
                    if (returnTime && description.includes(returnTime)) return true;
                    return false;
                    """,
                    address,
                    return_time,
                )
                if matched:
                    return
            except WebDriverException:
                continue
        time.sleep(0.3)
    raise WebDriverException("matching work log form not found after case choose")


def _click_case_choose(driver: webdriver.Chrome, case_id: str) -> bool:
    case_id = str(case_id or "").strip()
    if not case_id:
        return False
    script = """
    if (document.readyState !== 'complete') return null;
    const caseId = String(arguments[0] || '').trim();
    const rows = Array.from(document.querySelectorAll('tr'));
    const row = rows.find(item => Array.from(item.children).some(cell => {
      if (!['TD', 'TH'].includes(cell.tagName)) return false;
      return String(cell.innerText || cell.textContent || '').trim() === caseId;
    }));
    if (!row) return {ready: true, clicked: false};
    const controls = Array.from(row.querySelectorAll('input, button, a'));
    const target = controls.find(el => {
      if (el.disabled || el.getAttribute('aria-disabled') === 'true') return false;
      const style = window.getComputedStyle(el);
      if (style.display === 'none' || style.visibility === 'hidden') return false;
      const text = [el.value, el.innerText, el.title, el.id, el.name]
        .map(x => String(x || '')).join(' ');
      return text.includes('選擇') || /choose/i.test(text);
    });
    if (!target) return null;
    target.click();
    return {ready: true, clicked: true};
    """
    def try_click(current_driver):
        try:
            result = current_driver.execute_script(script, case_id)
            if isinstance(result, dict):
                return result if result.get("ready") else False
            return {"ready": True, "clicked": True} if result else False
        except WebDriverException:
            return False

    def choose_on_page():
        result = WebDriverWait(driver, 10, poll_frequency=0.25).until(try_click)
        return bool(result.get("clicked"))

    def wait_for_page_reload(previous_query, expected_page):
        WebDriverWait(driver, 12).until(EC.staleness_of(previous_query))
        WebDriverWait(driver, 12).until(lambda current: current.execute_script(
            """
            const page = document.querySelector('select[name="pageSelect"]');
            return document.readyState === 'complete' && !!document.getElementById('_btnQuery')
              && !!page && Number(page.value) === arguments[0];
            """, expected_page,
        ))

    try:
        if choose_on_page():
            return True
    except (TimeoutException, WebDriverException):
        pass

    # Collecting all cases leaves the popup on its last page; select the target again by ID.
    total_pages = _case_lookup_total_pages(driver)
    if total_pages <= 1:
        return False
    try:
        previous_query = driver.find_element(By.ID, "_btnQuery")
        reset = driver.execute_script(
            """
            const page = document.querySelector('select[name="pageSelect"]');
            const first = page && Array.from(page.options).find(option => Number(option.value) === 1);
            if (!first) return null;
            if (Number(page.value) === 1) return {changed: false};
            page.value = String(first.value);
            page.dispatchEvent(new Event('change', { bubbles: true }));
            return {changed: true};
            """
        )
        if not isinstance(reset, dict):
            return False
        if reset.get("changed"):
            wait_for_page_reload(previous_query, 1)
        for page_number in range(1, total_pages + 1):
            try:
                if choose_on_page():
                    return True
            except TimeoutException:
                pass
            if page_number >= total_pages:
                break
            previous_query = driver.find_element(By.ID, "_btnQuery")
            if not _click_next_page_if_present(driver):
                return False
            wait_for_page_reload(previous_query, page_number + 1)
    except (TimeoutException, WebDriverException):
        return False
    return False


def _extract_selected_case_form(driver: webdriver.Chrome) -> dict[str, object]:
    script = """
    function valueOf(id) {
      const el = document.getElementById(id);
      return el ? String(el.value || el.innerText || '').trim() : '';
    }
    function selectedText(id) {
      const el = document.getElementById(id);
      if (!el || typeof el.selectedIndex !== 'number' || el.selectedIndex < 0) return valueOf(id);
      return String(el.options[el.selectedIndex].text || el.value || '').trim();
    }
    const rawPeople = valueOf('_areMan');
    const rawHiddenPeople = valueOf('_hidManId');
    const peopleSource = rawPeople || rawHiddenPeople;
    const people = peopleSource.split(/[\\n,，、\\s]+/)
      .map(x => x.trim())
      .filter(x => x && !/^\\d+$/.test(x))
      .filter(x => !/^[A-Z]\\d+/i.test(x) && !/^tyfd\\d+/i.test(x));
    return {
      case_date: valueOf('_txtDATE'),
      case_time_h: selectedText('_selTIMEH'),
      case_time_m: selectedText('_selTIMEM'),
      description: valueOf('_areDescription'),
      personnel_raw: rawPeople,
      personnel_hidden_raw: rawHiddenPeople,
      personnel: Array.from(new Set(people)),
    };
    """
    result = driver.execute_script(script)
    return dict(result or {})


def _attach_case_form_details(
    driver: webdriver.Chrome,
    cases: list[dict[str, str]],
    artifacts_dir: Path | None,
    previous_cases: dict[str, dict[str, object]] | None = None,
    deadline: float | None = None,
) -> list[dict[str, str]]:
    previous_cases = previous_cases or {}
    for index, case in enumerate(cases, start=1):
        if deadline is not None:
            _check_case_lookup_deadline(deadline, "reading case details")
        case_id = case.get("case_id", "")
        if not case_id:
            continue
        if case.get("personnel") or case.get("personnel_raw") or case.get("personnel_hidden_raw"):
            case["detail_status"] = "case_detail_from_choose_data"
            continue
        previous = previous_cases.get(case_id)
        if previous and (
            previous.get("personnel") or previous.get("personnel_raw") or previous.get("personnel_hidden_raw")
        ):
            for key in ("case_date", "case_time_h", "case_time_m", "description", "personnel", "personnel_raw", "personnel_hidden_raw"):
                if key in previous:
                    case[key] = previous[key]
            case["detail_status"] = "case_detail_cached"
            continue
        try:
            _case_lookup_log_step("read_detail", index=f"{index}/{len(cases)}", case_id=case_id)
            if not _try_switch_to_window_containing(driver, case_id):
                _open_case_query(driver)
            if not _try_switch_to_window_containing(driver, case_id):
                continue
            if not _click_case_choose(driver, case_id):
                continue
            time.sleep(1.5)
            _switch_to_work_log_form_for_case(driver, case)
            selected = _extract_selected_case_form(driver)
            case.update(selected)
            if artifacts_dir is not None:
                _save_artifacts(driver, artifacts_dir / "selenium", case_id, "selected_case")
        except TimeoutException:
            raise
        except WebDriverException:
            case["detail_status"] = "case_detail_failed"
    return cases


def _click_query_if_present(driver: webdriver.Chrome) -> None:
    previous_query = driver.find_element(By.ID, "_btnQuery")
    _click_by_text_or_id(driver, ["_btnQuery"], ["\u67e5\u8a62"])
    _wait_for_case_query_page(driver, expected_page=1, previous_query=previous_query)


def _wait_for_case_query_page(
    driver: webdriver.Chrome, expected_page: int,
    previous_query=None,
) -> dict[str, int | list[str]]:
    if previous_query is not None:
        WebDriverWait(driver, 12).until(
            EC.staleness_of(previous_query), "案件查詢或翻頁後文件尚未更新。",
        )
    state = WebDriverWait(driver, 12).until(
        lambda current: current.execute_script(
            r"""
            if (document.readyState !== 'complete' || !document.getElementById('_btnQuery')) return null;
            const text = document.body ? document.body.innerText : '';
            const noRecords = /QUY-(?:300|500)\s*[:：]\s*查無資料/.test(text);
            const expectedPage = arguments[0];
            // The portal returns QUY-000 on the initial query only.
            if (expectedPage === 1 && !/QUY-000/.test(text) && !noRecords) return null;
            if (expectedPage > 1 && /QUY-(?!000)\d{3}/.test(text)) return null;
            const match = text.match(/共\s*([0-9][0-9,]*)\s*筆/);
            const total = match ? Number(match[1].replace(/,/g, '')) : (noRecords ? 0 : NaN);
            if (!Number.isSafeInteger(total) || total < 0 || (noRecords && total !== 0)) return null;
            const totalPages = Math.max(1, Math.ceil(total / 10));
            const select = document.querySelector('select[name="pageSelect"]');
            const hidden = document.getElementById('selectedPage');
            const page = !select && totalPages === 1 && hidden?.value === '0' ? 1
              : Number(select?.value || hidden?.value || (totalPages === 1 ? 1 : NaN));
            if (!Number.isInteger(page) || page < 1 || page > totalPages || page !== expectedPage) return null;
            const caseIds = Array.from(document.querySelectorAll('tr'))
              .map(row => (row.cells[0]?.innerText || '').trim())
              .filter(value => /^\d{17}$/.test(value));
            return {page: page, total_pages: totalPages, total: total, case_ids: caseIds};
            """, expected_page,
        ),
        f"案件查詢第 {expected_page} 頁尚未取得完整正式回覆。",
    )
    if not isinstance(state, dict):
        raise WebDriverException("案件查詢回覆格式改變，無法確認完整分頁。")
    return state


def _case_query_start_at(request: AmbulanceReturnRequest) -> datetime | None:
    case_id = "".join(ch for ch in str(request.case_id or "") if ch.isdigit())
    if len(case_id) >= 14:
        try:
            case_at = datetime.strptime(case_id[:14], "%Y%m%d%H%M%S")
            return case_at - timedelta(minutes=1)
        except ValueError:
            pass
    case_hhmm = normalize_hhmm_local(request.case_time)
    if len(case_hhmm) != 4:
        return None
    try:
        case_at = request.service_case_date().replace(
            hour=int(case_hhmm[:2]),
            minute=int(case_hhmm[2:]),
            second=0,
            microsecond=0,
        )
    except (TypeError, ValueError):
        return None
    return case_at - timedelta(minutes=1)


def _set_case_query_date_range(
    driver: webdriver.Chrome,
    lookup_range: str = "24h",
    start_at: datetime | None = None,
) -> None:
    end_at = datetime.now()
    if start_at is None:
        start_at = end_at - timedelta(hours=24)
    start_date = _roc_date(start_at)
    end_date = _roc_date(end_at)
    driver.execute_script(
        """
        const startDate = arguments[0];
        const endDate = arguments[1];
        const startHour = arguments[2];
        const startMinute = arguments[3];
        const endHour = arguments[4];
        const endMinute = arguments[5];
        const pairs = [
          ['_txtSDATE', startDate],
          ['_txtEDATE', endDate],
          ['_selSTIMEH', startHour],
          ['_selSTIMEM', startMinute],
          ['_selETIMEH', endHour],
          ['_selETIMEM', endMinute],
        ];
        for (const [id, value] of pairs) {
          const el = document.getElementById(id);
          if (!el) continue;
          el.value = value;
          el.dispatchEvent(new Event('change', { bubbles: true }));
        }
        """,
        start_date,
        end_date,
        f"{start_at.hour:02d}",
        f"{start_at.minute:02d}",
        f"{end_at.hour:02d}",
        f"{end_at.minute:02d}",
    )


def _roc_date(value: datetime) -> str:
    return f"{value.year - 1911:03d}{value.month:02d}{value.day:02d}"


def _extract_emergency_cases(driver: webdriver.Chrome) -> list[dict[str, str]]:
    script = """
    function textOf(el) {
      return (el && (el.innerText || el.value || el.textContent) || '').trim().replace(/\\s+/g, ' ');
    }
    function hhmm(value) {
      const match = String(value || '').match(/(\\d{1,2}):(\\d{2})/);
      if (!match) return '';
      return match[1].padStart(2, '0') + match[2];
    }
    const cases = [];
    const rows = Array.from(document.querySelectorAll('tr'));
    for (let rowIndex = 0; rowIndex < rows.length; rowIndex++) {
      const row = rows[rowIndex];
      const cells = Array.from(row.querySelectorAll('td, th')).map(textOf).filter(Boolean);
      const category = cells.find(cell => cell.includes('緊急救護') || cell.includes('火災') || cell.includes('災害搶救') || cell.startsWith('其他-')) || '';
      const isSalvagedBody = category.includes('其他-打撈浮屍');
      const isSupportedCase = Boolean(category);
      if (!isSupportedCase) continue;
      const caseId = cells[0] || '';
      if (!/^\\d{17}$/.test(caseId)) continue;
      const choose = Array.from(row.querySelectorAll('input, button, a')).find(el => {
        const haystack = [el.value, el.innerText, el.title, el.id, el.name].map(x => String(x || '')).join(' ');
        return haystack.includes('選擇');
      });
      const chooseDataMatch = String(choose ? (choose.getAttribute('onclick') || '') : '').match(/choose\\('([\\s\\S]*)'\\)/);
      const chooseParts = chooseDataMatch ? chooseDataMatch[1].split('(^w^)') : [];
      const reason = isSalvagedBody ? '溺水' : (category.includes('-') ? category.split('-').slice(1).join('-').trim() : (category.includes('火災') ? '火災' : ''));
      const personnelRaw = chooseParts[34] || '';
      cases.push({
        row_index: String(rowIndex),
        case_id: caseId,
        report_time: cells[1] || '',
        return_time: cells[2] || '',
        case_time_hhmm: hhmm(cells[1] || ''),
        return_time_hhmm: hhmm(cells[2] || ''),
        category,
        reason,
        address: chooseParts[8] || cells[4] || '',
        choose_id: choose ? (choose.id || '') : '',
        choose_name: choose ? (choose.name || '') : '',
        case_date: chooseParts[1] || '',
        case_time_h: chooseParts[2] || '',
        case_time_m: chooseParts[3] || '',
        summary_type: category.includes('災害搶救') ? '災害搶救' : (category.includes('火災') ? '火災' : (category.includes('緊急救護') ? '救護' : (category.startsWith('其他-') ? '災害搶救' : ''))),
        description: chooseParts.length ? ['119案件', chooseParts[5] || '', `返隊時間:${chooseParts[35] || ''}`, `地點:${chooseParts[8] || ''}`].join('\\n') : '',
        personnel_raw: personnelRaw,
        personnel_hidden_raw: chooseParts[33] || '',
        personnel: personnelRaw ? Array.from(new Set(personnelRaw.split(/[\\n,，、\\s]+/).map(x => x.trim()).filter(Boolean))) : [],
      });
    }
    return cases;
    """
    cases = driver.execute_script(script)
    if not isinstance(cases, list):
        return []
    normalized = []
    for item in cases:
        row = {}
        for key, value in dict(item).items():
            if isinstance(value, list):
                row[str(key)] = [str(part or "") for part in value]
            else:
                row[str(key)] = str(value or "")
        normalized.append(row)
    return normalized


def _extract_all_emergency_cases(driver: webdriver.Chrome) -> list[dict[str, str]]:
    seen: set[str] = set()
    results: list[dict[str, str]] = []
    current = _wait_for_case_query_page(driver, expected_page=1)
    total, total_pages = current["total"], current["total_pages"]
    for page_number in range(1, total_pages + 1):
        if current["total_pages"] != total_pages or current["total"] != total:
            raise WebDriverException("案件清單翻頁期間總筆數已變動，請重新查詢。")
        # Count all official case IDs before the rescue/disaster category filter.
        case_ids = current["case_ids"]
        expected_count = min(10, total - (page_number - 1) * 10)
        if len(case_ids) != expected_count or len(set(case_ids)) != expected_count or seen.intersection(case_ids):
            raise WebDriverException(f"案件清單第 {page_number} 頁筆數不完整或出現重複案件，請重新查詢。")
        results.extend(_extract_emergency_cases(driver))
        seen.update(case_ids)
        if page_number == total_pages:
            break
        previous_query = driver.find_element(By.ID, "_btnQuery")
        if not _click_next_page_if_present(driver):
            raise WebDriverException(f"案件清單無法前往第 {page_number + 1} 頁，尚未完成全部查詢。")
        current = _wait_for_case_query_page(driver, expected_page=page_number + 1, previous_query=previous_query)
    return results


def _case_lookup_total_pages(driver: webdriver.Chrome) -> int:
    script = """
    const pageText = document.querySelector('.page')?.innerText || document.body?.innerText || '';
    const match = pageText.match(/共\\s*([0-9][0-9,]*)\\s*筆/);
    if (!match) return 1;
    const total = Number(match[1].replace(/,/g, ''));
    return Number.isFinite(total) ? Math.max(1, Math.ceil(total / 10)) : 1;
    """
    try:
        return max(1, int(driver.execute_script(script)))
    except (TypeError, ValueError, WebDriverException):
        return 1


def _click_next_page_if_present(driver: webdriver.Chrome) -> bool:
    script = """
    const pageText = document.querySelector('.page')?.innerText || document.body?.innerText || '';
    const totalMatch = pageText.match(/共\\s*([0-9][0-9,]*)\\s*筆/);
    const total = totalMatch ? Number(totalMatch[1].replace(/,/g, '')) : NaN;
    const totalPages = Number.isFinite(total) ? Math.max(1, Math.ceil(total / 10)) : 1;
    const pageSelect = document.querySelector('select[name="pageSelect"]');
    const pageField = document.getElementById('selectedPage');
    const selectedPage = Number.parseInt(pageSelect?.value || '', 10);
    const hiddenPage = Number.parseInt(pageField?.value || '', 10);
    const currentPage = Number.isFinite(selectedPage) && selectedPage >= 1
      ? selectedPage
      : (Number.isFinite(hiddenPage) && hiddenPage >= 1 ? hiddenPage : 1);
    const nextPage = currentPage + 1;
    if (nextPage > totalPages) return false;
    const controls = Array.from(document.querySelectorAll('input, button, a, label, [onclick]'));
    const target = controls.find(el => {
      const text = [el.value, el.innerText, el.title].map(x => String(x || '')).join(' ');
      const handler = [el.getAttribute('onclick'), el.getAttribute('href')].map(x => String(x || '')).join(' ');
      const pageMatch = handler.match(/pageSelect_1\\s*\\(\\s*['"]?(\\d+)/i);
      const disabled = el.disabled || el.getAttribute('aria-disabled') === 'true' || /\\bdisabled\\b/i.test(String(el.className || ''));
      return !disabled && text.includes('下一頁') && pageMatch && Number(pageMatch[1]) === nextPage;
    });
    if (target) {
      target.click();
      return true;
    }
    const option = pageSelect && Array.from(pageSelect.options).find(item => Number(item.value) === nextPage);
    if (!option) return false;
    pageSelect.value = String(nextPage);
    pageSelect.dispatchEvent(new Event('change', { bubbles: true }));
    return true;
    """
    try:
        return bool(driver.execute_script(script))
    except WebDriverException:
        return False


def _detail_with_failure_evidence(
    detail: str,
    driver: webdriver.Chrome,
    output_dir: Path,
    request: AmbulanceReturnRequest,
    site_key: str,
    exception: BaseException,
    target_url: str,
    started_at: float,
) -> str:
    try:
        evidence = capture_failure_artifacts(
            driver,
            output_dir,
            request.task_id,
            site_key,
            vehicle=request.vehicle,
            exception=exception,
            target_url=target_url,
            elapsed_seconds=max(0.0, time.monotonic() - started_at),
        )
        return augment_failure_detail(detail, evidence)
    except Exception as capture_exc:
        print(
            "[selenium] failure evidence capture skipped: "
            f"{capture_exc.__class__.__name__}",
            flush=True,
        )
        return f"{compact_failure_text(detail)} [failure_capture_error:{capture_exc.__class__.__name__}]"


def _save_artifacts(driver: webdriver.Chrome, output_dir: Path, task_id: str, site_key: str) -> None:
    with bounded_evidence_driver_commands(driver):
        try:
            output_dir.mkdir(parents=True, exist_ok=True)
            driver.save_screenshot(str(output_dir / f"{task_id}-{site_key}.png"))
        except Exception:
            pass
        try:
            (output_dir / f"{task_id}-{site_key}.html").write_text(driver.page_source, encoding="utf-8", errors="replace")
        except Exception:
            pass


def _task_text(request: AmbulanceReturnRequest) -> str:
    lines = [
        "\u6551\u8b77\u56de\u7a0b\u4efb\u52d9",
        "",
        request.summary,
        "",
        "\u8655\u7406\u60c5\u5f62",
        request.duty_status_text,
        "",
        "\u672c\u6a5f\u64cd\u4f5c\u6d41\u7a0b",
        "- \u6d88\u9632\u52e4\u52d9\u7ba1\u7406\u7cfb\u7d71",
        "- \u5de5\u4f5c\u7d00\u9304\u7c3f",
        "- \u65b0\u589e",
        "- \u7531\u6848\u4ef6\u5e36\u5165",
        "- \u4eba\u5de5\u9078\u64c7\u6848\u4ef6",
        "",
        "\u7b2c\u4e00\u7248\u4e0d\u6703\u81ea\u52d5\u6309\u6700\u5f8c\u5132\u5b58\u3002",
    ]
    lines.extend(f"- {site.name}: {site.url}" for site in SITE_DEFINITIONS)
    return "\n".join(lines)
