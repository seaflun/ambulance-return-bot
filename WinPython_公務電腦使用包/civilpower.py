from __future__ import annotations

from ambulance_bot import site_observation as _site, worker_control
import hashlib
import json
import os
import re
import time
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
from typing import Callable
from uuid import uuid4

import ddddocr
from PIL import Image
from selenium import webdriver
from selenium.common.exceptions import ElementClickInterceptedException, NoAlertPresentException, NoSuchElementException, StaleElementReferenceException, TimeoutException, WebDriverException
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.common.by import By
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import Select, WebDriverWait

from ambulance_bot.adapters import SiteAutomationResult
from ambulance_bot.chrome_startup import (
    add_worker_chrome_options,
    create_chrome_driver_with_retry,
    mark_driver_operation_active,
    quit_managed_driver,
)
from ambulance_bot.civilpower_roster import HOME_RESCUE_UNIT, normalize_roster_members
from ambulance_bot.civilpower_records import (
    CivilpowerCaseWindow,
    CivilpowerIoDecision,
    CivilpowerIoRecord,
    CivilpowerRecordConflict,
    CivilpowerWorkRecord,
    find_civilpower_work_record,
    io_pair_for_work_record,
    plan_civilpower_io,
    taipei_datetime,
    taipei_minute,
    volunteer_in_status as _volunteer_in_status,
)
from ambulance_bot.duty_credentials import LOGIN_POLICY_CIVILPOWER, load_duty_credential, task_login_credential_attempts
from ambulance_bot.failure_evidence import (
    augment_failure_detail, browser_network_error_code, capture_failure_artifacts,
    compact_failure_text, is_browser_session_recovery_error,
)
from ambulance_bot.models import AmbulanceReturnRequest, clean_case_address, normalize_hhmm
from ambulance_bot.profile_paths import runtime_profile_dir
from ambulance_bot.site_diagnostics import CIVILPOWER_STAGE_LABELS, CIVIL_RETRY, CIVIL_VERIFY, track_site_execution
from ambulance_bot.task_cancellation import TaskCancellationError
from ambulance_bot.window_layout import apply_tile, worker_browser_in_background


from contextvars import ContextVar
from ambulance_bot import ems_consent

_ems_session = ContextVar("ems_session", default=None)
_EMS_FORM = """
// ems-consent-form: check the current account and form, return only a boolean.
if (window.top !== window || location.origin !== 'https://oa.tyfd.gov.tw' ||
    location.pathname !== '/login.php') return false;
const ids = ['login_name', 'password', 'ga_2fa_pincode', 'verify_code', 'loginBtn'];
const fields = ids.map(id => document.getElementById(id));
if (fields.some((el, i) => !el || document.querySelectorAll('#' + ids[i]).length !== 1 ||
    !el.getClientRects().length || el.disabled || el.readOnly ||
    getComputedStyle(el).visibility === 'hidden' || el.form !== fields[0].form)) return false;
const form = fields[0].form;
if (form && new URL(form.action, location.href).origin !== location.origin) return false;
if (fields[4].formAction && new URL(fields[4].formAction, location.href).origin !== location.origin)
    return false;
return (arguments[0] === null || fields[0].value === arguments[0]) && fields[1].type === 'password' &&
    fields[2].tagName === 'INPUT' && fields[2].type !== 'hidden';
"""

OA_LOGIN_URL = "https://oa.tyfd.gov.tw/login.php"
CIVILPOWER_BASE_URL = "https://civilpower.tyfd.gov.tw/TYCC/"
CIVILPOWER_SSO_LOGIN_URL = f"{CIVILPOWER_BASE_URL}Home/SSOLogin"
FIREMAN_URL = f"{CIVILPOWER_BASE_URL}Home/FireMan"
IO_WORK_LOG_URL = f"{CIVILPOWER_BASE_URL}Home/IOWorkLog"
WORK_LOG_URL = f"{CIVILPOWER_BASE_URL}Home/WorkLog"
SERVE_UNIT = "新坡分隊"
OUT_STATUS = "出"
IN_STATUS = "入"
OUT_REASON = "救護出勤"
IN_REASON = "救護返隊"
MAX_LOGIN_ATTEMPTS = 3
DEFAULT_WAIT_SECONDS = 15
IO_QUERY_SETTLE_SECONDS = 5
_SAVE_SUCCESS_MARKERS = ("新增成功", "編輯成功", "儲存成功", "存檔成功", "操作成功")
WORK_LOG_FORM_INITIAL_WAIT_SECONDS = 10
WORK_LOG_FORM_RETRY_WAIT_SECONDS = 5
_DATE_PATTERN = re.compile(r"(?<!\d)\d{1,4}[/-]\d{1,2}[/-]\d{1,2}(?!\d)")
_DATETIME_PATTERN = re.compile(r"(?<!\d)(\d{1,4})[/-](\d{1,2})[/-](\d{1,2})[ T]+(?:(上午|下午)[ T]*)?(\d{1,2})[:：](\d{1,2})(?!\d)")
WORK_LOG_LIST_SELECTORS = (
    "#txt_Date_S",
    "#txt_Date_E",
    "#btn_Add",
)
WORK_LOG_FORM_SELECTORS = (
    "#txt_IODate_S",
    "#txt_IODate_E",
    "#btn_AddSltIOWorkLog",
)
ocr = ddddocr.DdddOcr(show_ad=False)


class CivilpowerVerificationRequired(RuntimeError):
    """A manual challenge or untrusted login state must stop all credential attempts."""


class _CivilpowerCaptchaRejected(RuntimeError):
    """Only an explicit image CAPTCHA rejection permits another submission."""


class _CivilpowerAccessPaused(CivilpowerVerificationRequired):
    """A remote pause applies only to new OA logins."""


class _AmbiguousSelectionError(RuntimeError):
    pass


class _IncompleteQueryError(RuntimeError):
    pass


class _CivilpowerPrefilled(RuntimeError):
    pass


class _CivilpowerRecordsChanged(RuntimeError):
    pass


class _CivilpowerSaveReplyTimeout(RuntimeError):
    pass


class _CivilpowerReadbackMissing(RuntimeError):
    """No matching record yet after a save. Never submit the same step again."""


class _CivilpowerIOVerificationPending(RuntimeError):
    pass


class _CivilpowerSaveRejected(RuntimeError):
    def __init__(self, message: str):
        super().__init__(message)
        self.evidence: dict[str, object] = {}
        self.failure_stage = ""


def _civilpower_save_enabled() -> bool:
    truthy = {"1", "true", "yes", "on"}
    return (
        os.getenv("AUTOMATION_DRY_RUN", "false").strip().lower() not in truthy
        and os.getenv("SAVE_CIVILPOWER_RECORD", "true").strip().lower() in truthy
    )


def _require_civilpower_save_enabled(label: str) -> None:
    session = _ems_session.get()
    if session and not ems_consent.authorized(*session):
        raise CivilpowerVerificationRequired("救護民力授權已失效，已停止儲存。")
    if not _civilpower_save_enabled():
        raise _CivilpowerPrefilled(f"不儲存測試：已填寫並核對{label}，停在正式送出前。")


@dataclass(frozen=True, slots=True)
class CivilpowerTaskPlan:
    task_id: str
    case_id: str
    case_address: str
    member_id: str
    member_name: str
    member_title: str
    home_unit: str
    serve_unit: str
    out_date: str
    out_time: str
    in_date: str
    in_time: str
    out_reason: str
    in_reason: str
    duty_status_line: str
    case_reason: str = ""

    @property
    def case_search_start_hour(self) -> str:
        return self.out_time[:2]

    @property
    def case_search_end_hour(self) -> str:
        return self._case_search_end_datetime.strftime("%H")

    @property
    def case_search_end_date(self) -> str:
        return self._case_search_end_datetime.strftime("%Y/%m/%d")

    @property
    def _case_search_end_datetime(self) -> datetime:
        start = datetime.strptime(f"{self.out_date} {self.case_search_start_hour}", "%Y/%m/%d %H")
        end = datetime.strptime(f"{self.in_date} {self.in_time}", "%Y/%m/%d %H%M")
        boundary = end.replace(minute=0)
        if end.minute:
            boundary += timedelta(hours=1)
        return max(boundary, start + timedelta(hours=1))


def build_civilpower_task_plan(request: AmbulanceReturnRequest) -> CivilpowerTaskPlan:
    if request.service_type != "ems" or not request.volunteer_assist:
        raise ValueError("此任務未啟用義消協勤。")
    member_id = _clean_text(request.volunteer_assist_member_id)
    member_name = _clean_text(request.volunteer_assist_member_name)
    home_unit = _clean_text(request.volunteer_assist_member_unit) or HOME_RESCUE_UNIT
    if not member_id or not member_name:
        raise ValueError("義消協勤未選擇 NAS 名冊中的人員。")
    if home_unit != HOME_RESCUE_UNIT:
        raise ValueError(f"義消協勤人員所屬單位不符：預期={HOME_RESCUE_UNIT} 實際={home_unit}")
    out_time = normalize_hhmm(request.case_time)
    in_time = normalize_hhmm(request.return_time)
    if not _valid_hhmm(out_time):
        raise ValueError("義消協勤需要精準救護出勤時間。")
    if not _valid_hhmm(in_time):
        raise ValueError("義消協勤需要救護返隊時間。")
    out_date = request.service_case_date().strftime("%Y/%m/%d")
    in_date = request.service_return_date().strftime("%Y/%m/%d")
    return CivilpowerTaskPlan(
        task_id=_clean_text(request.task_id),
        case_id=_clean_text(request.case_id),
        case_address=clean_case_address(request.case_address),
        member_id=member_id,
        member_name=member_name,
        member_title=_clean_text(request.volunteer_assist_member_title),
        home_unit=home_unit,
        serve_unit=SERVE_UNIT,
        out_date=out_date,
        out_time=out_time,
        in_date=in_date,
        in_time=in_time,
        out_reason=OUT_REASON,
        in_reason=IN_REASON,
        duty_status_line=f"3.救護義消協勤:{member_name}",
        case_reason=_clean_text(request.case_reason),
    )


def civilpower_roster_refresh_due(
    artifacts_dir: Path,
    *,
    now: datetime | None = None,
    interval_seconds: int = 7 * 24 * 60 * 60,
) -> bool:
    path = Path(artifacts_dir) / "civilpower" / "roster_refresh.json"
    if not path.exists():
        return True
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        attempted_at = datetime.fromisoformat(str(payload.get("attempted_at") or ""))
    except (OSError, TypeError, ValueError, json.JSONDecodeError):
        return True
    if str(payload.get("status") or "") != "civilpower_roster_loaded":
        return True
    if payload.get("pagination_complete") is not True:
        return True
    current = now or datetime.now()
    return (current - attempted_at).total_seconds() >= max(int(interval_seconds), 60)


def refresh_civilpower_roster(
    artifacts_dir: Path,
    *,
    profile_name: str = "civilpower_roster_profile",
    tile_name: str = "volunteer_assist",
    driver=None,
) -> dict[str, object]:
    attempted_at = datetime.now().isoformat(timespec="seconds")
    active_driver = driver
    try:
        if active_driver is None:
            active_driver = login_civilpower_and_get_driver(
                profile_name=profile_name,
                tile_name=tile_name,
            )
        members = query_civilpower_roster(active_driver)
        if not members:
            raise RuntimeError("民力運用系統未找到可用的大園救護分隊義消名冊。")
        report = {
            "status": "civilpower_roster_loaded",
            "detail": f"已由民力運用系統更新 {len(members)} 位大園救護分隊可選義消。",
            "source": "public_duty_pc_worker",
            "attempted_at": attempted_at,
            "last_success_at": attempted_at,
            "pagination_complete": True,
            "members": members,
        }
    except Exception as exc:
        report = {
            "status": "civilpower_roster_failed",
            "detail": f"義消名冊更新失敗：{exc}",
            "source": "public_duty_pc_worker",
            "attempted_at": attempted_at,
            "members": [],
        }
    _write_json_atomic(Path(artifacts_dir) / "civilpower" / "roster_refresh.json", report)
    return report


@_site.observed("civilpower.query_civilpower_roster", completed=True)
def query_civilpower_roster(driver) -> list[dict[str, str]]:
    driver.get(FIREMAN_URL)
    _site.probe(driver, "civilpower.query_civilpower_roster.open.1")
    wait = WebDriverWait(driver, DEFAULT_WAIT_SECONDS)
    _wait_for_civilpower_page(driver, wait)
    _select_option_containing(wait, "#ddl_Prop", "救護", clear_others=True)
    _select_option_containing(wait, "#ddl_LV1Unit", "第三大隊")
    _select_option_containing(wait, "#ddl_Type3Unit", HOME_RESCUE_UNIT, wait_for_options=True)
    _click(wait, "#btn_Query")
    _wait_for_rows(driver, wait)
    raw_members = _read_civilpower_roster_page(driver)
    while _open_next_civilpower_roster_page(driver, wait):
        raw_members.extend(_read_civilpower_roster_page(driver))
    return normalize_roster_members(raw_members)


def _read_civilpower_roster_page(driver) -> list[dict[str, str]]:
    snapshot = _table_page_snapshot(driver)
    if snapshot is not None:
        raw_members = []
        for row in snapshot["rows"]:
            cells = [_clean_text(text) for text in row.get("cells", [])]
            if len(cells) >= 3:
                raw_members.append(dict(zip(("unit", "title", "name"), cells[:3])))
        return raw_members
    raw_members: list[dict[str, str]] = []
    for row in _table_rows(driver):
        cells = [_clean_text(cell.text) for cell in _row_cells(row)]
        if len(cells) < 3:
            continue
        unit, title, name = cells[:3]
        raw_members.append({"unit": unit, "title": title, "name": name})
    return raw_members


def _open_next_civilpower_roster_page(driver, wait: WebDriverWait) -> bool:
    _site.probe(driver, "civilpower._open_next_civilpower_roster_page.1", ('tableresult',))
    next_links = driver.find_elements(
        By.CSS_SELECTOR,
        "#tableresult .pagination li.PagedList-skipToNext a[rel='next']",
    )
    if not next_links:
        return False
    current_page = _civilpower_roster_page_marker(driver)
    next_links[0].click()
    _site.probe(wait, "civilpower._open_next_civilpower_roster_page.2")
    wait.until(lambda current: _civilpower_roster_page_marker(current) != current_page)
    _wait_for_rows(driver, wait)
    return True


def _civilpower_roster_page_marker(driver) -> str:
    _site.probe(driver, "civilpower._civilpower_roster_page_marker.1", ('tableresult',))
    active_pages = driver.find_elements(By.CSS_SELECTOR, "#tableresult .pagination li.active a")
    if active_pages:
        return _clean_text(active_pages[0].text)
    return str(getattr(driver, "current_url", "") or "")


def open_civilpower_from_oa_dashboard(driver, wait: WebDriverWait) -> None:
    _click(wait, "#moduleBox_other")
    _site.probe(wait, "civilpower.open_civilpower_from_oa_dashboard.1")
    sso_entry = wait.until(
        EC.element_to_be_clickable((By.CSS_SELECTOR, ".custom_icon[onclick*='SSOLogin']"))
    )
    existing_handles = set(driver.window_handles)
    sso_entry.click()
    _site.probe(wait, "civilpower.open_civilpower_from_oa_dashboard.2")
    wait.until(
        lambda current: any(handle not in existing_handles for handle in current.window_handles)
        or CIVILPOWER_SSO_LOGIN_URL in str(current.current_url or "")
    )
    new_handles = [handle for handle in driver.window_handles if handle not in existing_handles]
    if new_handles:
        driver.switch_to.window(new_handles[-1])
    _wait_for_civilpower_page(driver, wait)


def login_civilpower_and_get_driver(
    *,
    request: AmbulanceReturnRequest | None = None,
    profile_name: str = "civilpower_profile",
    debugger_port: int | None = None,
    tile_name: str = "",
    required_user_id: str = "",
    on_login_success: Callable[[str], None] | None = None,
) -> webdriver.Chrome:
    _require_oa_access()
    expected_user_id = _clean_text(required_user_id)
    scoped = bool(request and request.volunteer_assist)
    if scoped:
        chosen = ems_consent.choose(request)
        if not chosen or (expected_user_id and chosen.user_id != expected_user_id):
            raise CivilpowerVerificationRequired("目前無已授權的出勤人員，請去值班台設定帳號驗證。")
        credentials = [(chosen, "已授權出勤人員")]
    elif expected_user_id:
        required_credential = load_duty_credential(
            [expected_user_id],
            allow_default=False,
            duty_password=False,
        )
        if required_credential is None:
            raise RuntimeError("民力系統補打需要原登打帳號，但該帳號目前不可用。")
        credentials = [(required_credential, "原登打帳號")]
    else:
        credentials = task_login_credential_attempts(
            request,
            duty_password=False,
            login_policy=LOGIN_POLICY_CIVILPOWER,
        )
    if not credentials:
        raise RuntimeError("尚未取得可用 Worker 帳密，無法登入消防局內部入口網。")
    options = Options()
    options.add_argument("--window-size=1280,900")
    options.add_argument(f"--user-data-dir={runtime_profile_dir(profile_name)}")
    add_worker_chrome_options(options)
    if debugger_port and not worker_browser_in_background():
        options.add_argument(f"--remote-debugging-port={debugger_port}")
    options.add_experimental_option("detach", True)
    _require_oa_access()
    driver = create_chrome_driver_with_retry(options, "民力系統", fresh_session=True)
    timeout = int(os.getenv("SELENIUM_PAGE_LOAD_TIMEOUT_SECONDS", "45"))
    driver.set_page_load_timeout(timeout)
    driver.set_script_timeout(timeout)
    apply_tile(driver, tile_name)
    errors: list[str] = []
    try:
        for credential, source in credentials:
            captcha_rejected = False
            for attempt in range(1, MAX_LOGIN_ATTEMPTS + 1):
                try:
                    _require_oa_access()
                    if scoped:
                        try:
                            _login_once(driver, credential.user_id, credential.password, attempt, approval=request)
                        except Exception:
                            raise CivilpowerVerificationRequired("已授權出勤人員登入未完成，請核對入口網驗證，未重送或切換帳號。") from None
                    else:
                        _login_once(driver, credential.user_id, credential.password, attempt)
                except CivilpowerVerificationRequired:
                    raise
                except _CivilpowerCaptchaRejected:
                    captcha_rejected = True
                    continue
                except Exception as exc:
                    errors.append(f"{source}第 {attempt} 次：{compact_failure_text(exc, maximum=120)}")
                    continue
                try:
                    open_civilpower_from_oa_dashboard(driver, WebDriverWait(driver, DEFAULT_WAIT_SECONDS))
                    if on_login_success is not None:
                        on_login_success(credential.user_id)
                    return driver
                except Exception:
                    raise CivilpowerVerificationRequired("入口網已登入，開啟民力系統未完成，未重新送出登入。") from None
            if captcha_rejected:
                raise CivilpowerVerificationRequired("入口網圖形驗證碼錯誤，已停止重試，未切換帳號。")
        raise RuntimeError("內部入口網登入失敗，已依帳號優先順序重試：" + "；".join(errors))
    except Exception as exc:
        if isinstance(exc, CivilpowerVerificationRequired) or os.getenv(
            "CIVILPOWER_CLOSE_BROWSER_ON_LOGIN_FAILURE", "false"
        ).strip().lower() in {"1", "true", "yes", "on"}:
            quit_managed_driver(driver)
        raise


@track_site_execution("volunteer_assist")
def run_civilpower_task(
    request: AmbulanceReturnRequest,
    artifacts_dir: Path,
    *,
    profile_name: str = "civilpower_profile",
    debugger_port: int | None = None,
    tile_name: str = "volunteer_assist",
    cancel_check: Callable[[], None] | None = None,
    progress: Callable[[str], None] | None = None,
    driver=None,
    verification_retry: bool = False,
) -> SiteAutomationResult:
    scoped = request.volunteer_assist and worker_control.VOLUNTEER_ASSIST_PAUSED
    if scoped and (driver is not None or not ems_consent.choose(request)):
        return SiteAutomationResult(
            "volunteer_assist", "民力系統", "volunteer_assist_waiting_confirmation",
            "救護義消協勤自動登打已暫停，本次未登打，請去值班台設定帳號驗證或人工處理。",
        )
    started_at = time.monotonic()
    active_driver = driver
    checkpoint = {}
    current_stage = CIVILPOWER_STAGE_LABELS["login"]

    def report_stage(stage: str) -> None:
        nonlocal current_stage
        current_stage = stage
        _report_progress(progress, stage)

    mark_driver_operation_active(active_driver)
    scope = _ems_session.set(None)
    try:
        original_plan = build_civilpower_task_plan(request)
        if verification_retry:
            report_stage("民力續跑檢查")
        checkpoint = _load_task_checkpoint(artifacts_dir, original_plan)
        if verification_retry and not any(
            checkpoint.get(f"{key}_save_state") == "pending_verification" for key in ("out", "in", "work_log")
        ):
            raise CivilpowerRecordConflict("找不到同一筆送出待確認紀錄，已停止續跑，未重新送出。")
        current_stage = CIVILPOWER_STAGE_LABELS["login"]
        plan = original_plan
        login_account = ""

        def save_checkpoint() -> None:
            if _civilpower_save_enabled():
                _save_task_checkpoint(artifacts_dir, original_plan, checkpoint)

        def record_login_account(user_id: str) -> None:
            nonlocal login_account
            login_account = _clean_text(user_id)

        _raise_if_cancelled(cancel_check)
        if active_driver is None:
            report_stage(CIVILPOWER_STAGE_LABELS["login"])
            active_driver = login_civilpower_and_get_driver(
                request=request,
                profile_name=profile_name,
                debugger_port=debugger_port,
                tile_name=tile_name,
                required_user_id="",
                on_login_success=record_login_account,
            )
        mark_driver_operation_active(active_driver)

        if scoped:
            if not ems_consent.authorized(request, login_account):
                raise CivilpowerVerificationRequired("無法核對出勤人員授權。")
            _ems_session.set((request, login_account))
        plan, completion_detail = _reconcile_civilpower_task(
            active_driver, request, original_plan, checkpoint, artifacts_dir,
            login_account=login_account, cancel_check=cancel_check,
            progress=report_stage, save_checkpoint=save_checkpoint,
        )
        save_checkpoint()
        if not _civilpower_save_enabled():
            return SiteAutomationResult(
                "volunteer_assist", "民力系統", "volunteer_assist_prefilled",
                "不儲存測試：已查詢確認既有出入登記及工作紀錄，未送出正式資料。",
            )
        return SiteAutomationResult(
            "volunteer_assist",
            "民力系統",
            "volunteer_assist_saved",
            completion_detail,
        )
    except _CivilpowerPrefilled as exc:
        return SiteAutomationResult("volunteer_assist", "民力系統", "volunteer_assist_prefilled", str(exc))
    except TaskCancellationError:
        raise
    except Exception as exc:
        if isinstance(exc, _CivilpowerSaveRejected) and exc.failure_stage:
            current_stage = exc.failure_stage
        detail = _civilpower_failure_detail(current_stage, exc)
        evidence: dict[str, object] = dict(exc.evidence) if isinstance(exc, _CivilpowerSaveRejected) else {}
        if active_driver is not None and not isinstance(exc, CivilpowerVerificationRequired):
            try:
                if not evidence:
                    evidence = capture_failure_artifacts(
                        active_driver,
                        Path(artifacts_dir) / "selenium",
                        request.task_id,
                        "volunteer_assist",
                        exception=exc,
                        target_url=str(getattr(active_driver, "current_url", "") or CIVILPOWER_BASE_URL),
                        elapsed_seconds=time.monotonic() - started_at,
                    )
                detail = augment_failure_detail(detail, evidence)
                if current_stage not in detail:
                    detail = f"{current_stage}：{detail}"
            except Exception as capture_exc:
                print(
                    "[civilpower] failure evidence capture skipped: "
                    f"{capture_exc.__class__.__name__}",
                    flush=True,
                )
                detail = f"{compact_failure_text(detail)} [failure_capture_error:{capture_exc.__class__.__name__}]"
        diagnostics = _civilpower_failure_diagnostics(current_stage, exc, evidence)
        if diagnostics["next_action"] == CIVIL_RETRY and any(
            checkpoint.get(f"{key}_save_state") == "pending_verification" for key in ("out", "in", "work_log")
        ):
            diagnostics["next_action"] = CIVIL_VERIFY
        return SiteAutomationResult(
            "volunteer_assist",
            "民力系統",
            "volunteer_assist_waiting_confirmation" if isinstance(exc, _CivilpowerIOVerificationPending)
            else "volunteer_assist_failed",
            detail,
            **diagnostics,
        )
    finally:
        _ems_session.reset(scope)
        mark_driver_operation_active(active_driver, False)


def _civilpower_failure_detail(stage: str, exc: BaseException) -> str:
    if isinstance(exc, TimeoutException):
        context = _controlled_timeout_context(exc)
        if context:
            return f"民力系統{stage}逾時：{context}"
        return f"民力系統{stage}逾時，網頁未在 {DEFAULT_WAIT_SECONDS} 秒內完成預期操作。"
    message = compact_failure_text(exc, maximum=180)
    return f"民力系統{stage}失敗：{message or exc.__class__.__name__}"


def _civilpower_failure_diagnostics(
    stage: str,
    exc: BaseException,
    evidence: dict[str, object],
) -> dict[str, str]:
    browser_reason = _clean_text(evidence.get("reason"))
    browser_next_action = _clean_text(evidence.get("next_action"))
    if isinstance(exc, TimeoutException):
        reason = browser_reason or _controlled_timeout_context(exc) or f"民力網站在{stage}等待逾時，未出現預期的選取視窗或資料結果。"
        next_action = browser_next_action or "保留目前畫面與截圖，再單獨重跑民力系統；程式不會略過資料驗證。"
    else:
        reason = compact_failure_text(exc, maximum=180) or f"民力系統在{stage}發生未預期錯誤。"
        next_action = "保留目前畫面與截圖，確認資料無誤後單獨重跑民力系統。"
    network = browser_network_error_code(exc)
    if isinstance(exc, _CivilpowerAccessPaused):
        next_action = "請等候後台恢復入口網登入，再單獨執行民力。"
    elif isinstance(exc, CivilpowerVerificationRequired):
        next_action = "已停止自動登入。請由本人確認入口網二階段認證。"
    elif isinstance(exc, (_CivilpowerIOVerificationPending, _CivilpowerSaveReplyTimeout, _CivilpowerReadbackMissing)):
        next_action = CIVIL_VERIFY
    elif isinstance(exc, (CivilpowerRecordConflict, _CivilpowerSaveRejected)):
        next_action = "正式紀錄有衝突或網站拒絕儲存，停止自動送出，請確認案件與出入配對。"
    elif stage != CIVILPOWER_STAGE_LABELS["login"] and not network.startswith("ERR_CERT_") and (
        network or is_browser_session_recovery_error(exc)
        or isinstance(exc, (TimeoutException, ElementClickInterceptedException,
                            StaleElementReferenceException, NoSuchElementException))
    ):
        next_action = CIVIL_RETRY
    return {
        "failure_stage": stage,
        "failure_reason": reason,
        "next_action": next_action,
        "exception_type": exc.__class__.__name__,
    }


def _controlled_timeout_context(exc: TimeoutException) -> str:
    message = compact_failure_text(exc, maximum=180)
    if message.startswith("Message:"):
        message = message.removeprefix("Message:").strip()
    controlled_markers = (
        "工作紀錄簿頁面未完整載入",
        "選取按鈕未就緒",
        "選取視窗未出現",
        "案件代入未確認新的案件選取視窗",
    )
    if any(marker in message for marker in controlled_markers):
        return message
    return ""


def _require_oa_access() -> None:
    if worker_control.oa_access_paused():
        raise _CivilpowerAccessPaused("後台已暫停入口網登入，民力作業尚未登入。")


def _oa_login_state(current):
    try:
        state = current.execute_script(r"""
            const authorized = location.origin === 'https://oa.tyfd.gov.tw'
                && !location.username && !location.password && location.pathname !== '/sess_exceed.php';
            if (!authorized) return {loginPage: false, authorized, mfa: 'redirect'};
            const visible = element => Boolean(element.getClientRects().length)
                && getComputedStyle(element).visibility !== 'hidden';
            const text = (document.body?.innerText || '').replace(/\s+/g, ' ').trim();
            const loginPage = Array.from(document.querySelectorAll(
                '#login_name, #verify_code, #loginBtn'
            )).some(visible);
            const dashboardReady = Array.from(document.querySelectorAll('#moduleBox_other')).some(visible);
            const codeField = Array.from(document.querySelectorAll('input:not([type="hidden"])')).some(el =>
                visible(el) && (el.autocomplete === 'one-time-code'
                    || el.id === 'ga_2fa_pincode' || el.name === 'ga_2fa_pincode'
                    || [el.name, el.id].some(name => /^(?:txt)?(?:otp|totp|mfa|2fa|onetimepassword)(?:code|token|input|[0-9])?$/i
                        .test((name || '').replace(/[-_]/g, '')))));
            const binding = /動態密碼綁定|新增\s*TOTP\s*動態密碼|掃描完畢請輸入動態碼|綁定完成[，,]?\s*即將導向主頁/i.test(text);
            const prompt = /動態碼|動態密碼|一次性(?:密碼|驗證碼)|(?:二|兩|2|雙)(?:階段|步驟|因子|因素)(?:身分|身份)?(?:認證|驗證)|\b(?:OTP|TOTP|MFA|2FA)\b/i.test(text);
            const rejected = /(?:動態碼|動態密碼|OTP|驗證碼|認證碼).{0,12}(?:有誤|錯誤|失敗|過期|無效|不正確)|(?:invalid|expired|incorrect) (?:otp|code)/i.test(text);
            if (codeField || (!dashboardReady && (binding || prompt)) || (prompt && /請.{0,12}輸入動態碼/.test(text))) {
                return {loginPage, authorized, mfa: rejected ? 'rejected' : 'challenge'};
            }
            const passwordNotice = /密碼.{0,80}(到期|過期|失效)|(必須|強制|請先|需要).{0,20}(變更|更改|修改|重設)密碼/.test(text)
                || (!loginPage && Array.from(document.querySelectorAll('input[type="password"]')).some(visible));
            const deferButton = passwordNotice ? Array.from(document.querySelectorAll(
                'button, input[type="button"], input[type="submit"], a, [role="button"]'
            )).find(element => visible(element) && element.getAttribute('aria-disabled') !== 'true'
                && (element.innerText || element.value || element.textContent || '').replace(/\s+/g, ' ').trim() === '暫不變更') : null;
            const errors = Array.from(document.querySelectorAll(
                '.alert-danger, .swal2-popup, .sweet-alert, #error_msg, #errorMsg, [role="alert"]'
            )).filter(visible).map(element => element.innerText || '').join(' ');
            const loginPath = ['/login.php', '/login_main.php'].includes(location.pathname);
            const denied = /帳號.{0,8}密碼.{0,8}(錯誤|不正確)|登入失敗|驗證失敗|密碼錯誤|帳號.{0,8}(鎖定|停用)/.test(errors);
            const captchaError = /驗證碼.{0,8}(錯誤|不正確)/.test(errors);
            const imageCaptcha = loginPath && loginPage && Array.from(document.querySelectorAll('#checkcodeImg')).some(visible);
            const error = denied ? '登入失敗' : captchaError ? (imageCaptcha ? '驗證碼錯誤' : '登入失敗') : '';
            return {loginPage, authorized, loginPath, passwordNotice, deferButton, dashboardReady, error};
        """)
    except WebDriverException:
        raise CivilpowerVerificationRequired("無法確認入口網二階段認證狀態，已停止登入。") from None
    if isinstance(state, dict):
        if state.get("authorized") is False or state.get("mfa") == "redirect":
            raise CivilpowerVerificationRequired("入口網來源變更或登入已逾時，已停止二階段認證。")
        if state.get("mfa"):
            raise CivilpowerVerificationRequired("入口網要求二階段認證或綁定，已停止自動登入。")
    return state


def _login_once(driver, account: str, password: str, attempt: int, *, approval=None) -> None:
    expected = None

    def check_login_form():
        _require_oa_access()
        if approval is not None:
            if (not ems_consent.authorized(approval, account)
                    or driver.execute_script(_EMS_FORM, expected) is not True):
                raise CivilpowerVerificationRequired("無法確認救護民力授權或入口網表單。")
            return
        state = _oa_login_state(driver)
        if not isinstance(state, dict) or state.get("loginPath") is not True:
            raise CivilpowerVerificationRequired("入口網登入頁變更，無法確認二階段認證狀態，已停止登入。")

    driver.get(OA_LOGIN_URL)
    check_login_form()
    _site.probe(driver, "civilpower._login_once.open.1")
    wait = WebDriverWait(driver, DEFAULT_WAIT_SECONDS)
    _set_input(wait, "#login_name", account, before_input=check_login_form)
    expected = account
    _set_input(wait, "#password", password, before_input=check_login_form)
    _site.probe(wait, "civilpower._login_once.1")
    captcha = wait.until(EC.visibility_of_element_located((By.ID, "checkcodeImg")))
    _site.probe(wait, "civilpower._login_once.2")
    wait.until(lambda _driver: captcha.get_attribute("src") and captcha.size.get("width", 0) > 0)
    check_login_form()
    with BytesIO() as image:
        Image.open(BytesIO(captcha.screenshot_as_png)).convert("RGB").save(image, format="PNG")
        captcha_text = "".join(character for character in ocr.classification(image.getvalue()) if character.isalnum())
    if not captcha_text:
        raise RuntimeError("內部入口網驗證碼 OCR 未辨識到文字。")
    _set_input(wait, "#verify_code", captcha_text, before_input=check_login_form)
    if approval is not None:
        check_login_form()
        _set_input(wait, "#ga_2fa_pincode", ems_consent.code(approval, account), before_input=check_login_form)
    submitting = False

    def before_submit():
        nonlocal submitting
        check_login_form()
        submitting = True

    try:
        _click(wait, "#loginBtn", before_click=before_submit)
        # Once sent, finish verifying this login even if a new pause arrives.
        if approval is not None:
            wait.until(lambda current: current.current_url != OA_LOGIN_URL)
        _wait_for_oa_login_result(driver, wait)
    except (CivilpowerVerificationRequired, _CivilpowerCaptchaRejected):
        raise
    except Exception:
        if not submitting:
            raise
        raise CivilpowerVerificationRequired("入口網登入已嘗試送出，結果無法確認，已停止重送。") from None


def _wait_for_oa_login_result(driver, wait: WebDriverWait) -> None:
    notice_seen = False
    notice_deferred = False

    def ready(current):
        nonlocal notice_seen, notice_deferred
        state = _oa_login_state(current)
        if isinstance(state, dict) and isinstance(state.get("loginPage"), bool):
            _site.probe(current, "civilpower.ready.1", ('errorMsg', 'error_msg', 'loginBtn', 'login_name', 'moduleBox_other', 'verify_code'))
            if state.get("error"):
                if state["loginPage"] and state["error"] == "驗證碼錯誤":
                    raise _CivilpowerCaptchaRejected("入口網圖形驗證碼錯誤。")
                raise CivilpowerVerificationRequired("入口網登入遭拒，已停止重送。")
            if state.get("passwordNotice"):
                notice_seen = True
                defer_button = state.get("deferButton")
                if defer_button is not None and not notice_deferred:
                    try:
                        if defer_button.is_enabled():
                            defer_button.click()
                            notice_deferred = True
                    except StaleElementReferenceException:
                        return False
                return False
            return not state["loginPage"] and state.get("dashboardReady") is True
        return False

    try:
        _site.probe(wait, "civilpower._wait_for_oa_login_result.1")
        wait.until(ready)
    except TimeoutException:
        if notice_seen:
            if notice_deferred:
                raise CivilpowerVerificationRequired("內部入口網已點選「暫不變更」，但密碼提醒尚未消失或登入首頁未就緒。") from None
            raise CivilpowerVerificationRequired("內部入口網密碼到期／變更頁未提供可用的「暫不變更」按鈕，請人工處理密碼變更。") from None
        raise CivilpowerVerificationRequired("入口網登入結果確認逾時，已停止重送。") from None


def _is_oa_login_page(driver) -> bool:
    _site.probe(driver, "civilpower._is_oa_login_page.1", ('loginBtn', 'login_name', 'verify_code'))
    return bool(driver.find_elements(By.CSS_SELECTOR, "#login_name, #verify_code, #loginBtn"))


def _wait_for_civilpower_page(driver, wait: WebDriverWait) -> None:
    def ready(current) -> bool:
        if _is_oa_login_page(current) or _is_civilpower_login_page(current):
            return False
        _site.probe(current, "civilpower.ready.2")
        body_text = _clean_text(current.find_element(By.TAG_NAME, "body").text)
        return "民力運用" in body_text or "/TYCC/" in str(current.current_url or "")

    _site.probe(wait, "civilpower._wait_for_civilpower_page.1")
    wait.until(ready)


def _is_civilpower_login_page(driver) -> bool:
    return _clean_text(getattr(driver, "title", "")).lower() == "login"


def _resolve_official_case_plan(
    request: AmbulanceReturnRequest,
    plan: CivilpowerTaskPlan,
    artifacts_dir: Path,
    *,
    cancel_check: Callable[[], None] | None = None,
) -> tuple[CivilpowerTaskPlan, CivilpowerCaseWindow]:
    from ambulance_bot.selenium_local import query_duty_case_for_civilpower

    case = query_duty_case_for_civilpower(request, artifacts_dir, cancel_check=cancel_check)
    if str(case.get("case_id") or "").strip() != plan.case_id:
        raise CivilpowerRecordConflict("正式案件編號與本次任務不符，尚未新增民力資料。")
    if not str(case.get("record_id") or "").isdigit():
        raise CivilpowerRecordConflict("第一站正式紀錄識別缺漏，尚未新增民力資料。")
    description = str(case.get("description") or "")
    returned_at = _summary_datetime(description, "返隊時間")
    if returned_at is None:
        raise CivilpowerRecordConflict("第一站正式工作紀錄未提供有效返隊時間，尚未新增民力資料。")
    window = CivilpowerCaseWindow(plan.case_id, _record_datetime(str(case.get("work_at") or "")), returned_at,
                                  source_record_id=str(case.get("record_id") or ""),
                                  source_duty_item=str(case.get("item") or ""))
    address = re.search(r"(?:^|\n)地點\s*[:：]\s*([^\n]+)", description)
    return replace(
        plan,
        out_date=window.start.strftime("%Y/%m/%d"), out_time=window.start.strftime("%H%M"),
        in_date=window.end.strftime("%Y/%m/%d"), in_time=window.end.strftime("%H%M"),
        case_address=clean_case_address(address.group(1) if address else plan.case_address),
        case_reason=_clean_text(case.get("reason") or plan.case_reason),
    ), window


def _case_io_decision(driver, plan: CivilpowerTaskPlan, window: CivilpowerCaseWindow):
    for lookback in (1, 7, 30):
        records = _query_civilpower_records(driver, plan, window, kind="io", lookback_days=lookback)
        try:
            decision = plan_civilpower_io(records, window, name=plan.member_name,
                                         home_unit=plan.home_unit, serve_unit=plan.serve_unit, title=plan.member_title)
        except CivilpowerRecordConflict as exc:
            if exc.code == "missing_context" and lookback < 30:
                continue
            raise
        return records, decision, lookback
    raise CivilpowerRecordConflict("無法確認完整出入時段，尚未新增民力資料。")


def _matching_case_work_record(records, request, plan, window):
    return find_civilpower_work_record(records, window, name=plan.member_name, serve_unit=plan.serve_unit,
                                      address=plan.case_address, vehicle=_clean_text(request.vehicle))


def _assert_work_record_pair(work: CivilpowerWorkRecord, decision: CivilpowerIoDecision) -> None:
    if (decision.action != "reuse_pair" or decision.out is None or decision.inbound is None
            or work.io_out_at is None or work.io_in_at is None
            or taipei_minute(work.io_out_at) != taipei_minute(decision.out.at)
            or taipei_minute(work.io_in_at) != taipei_minute(decision.inbound.at)):
        raise CivilpowerRecordConflict("既有工作紀錄與目前出入登記不一致，尚未新增或修改紀錄。")


def _io_records_signature(records, plan: CivilpowerTaskPlan) -> str:
    rows = [asdict(row) for row in records
            if row.name == plan.member_name and row.home_unit == plan.home_unit and row.serve_unit == plan.serve_unit]
    rows.sort(key=lambda row: row["record_id"])
    return hashlib.sha256(json.dumps(rows, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")).hexdigest()


def _in_civilpower_query_tab(driver, operation):
    original = driver.current_window_handle
    query_handle = None
    try:
        driver.switch_to.new_window("tab")
        query_handle = driver.current_window_handle
        if query_handle == original:
            raise RuntimeError("無法建立送出前查核分頁，尚未送出民力資料。")
        return operation()
    finally:
        if query_handle is not None and query_handle != original:
            try:
                driver.switch_to.window(query_handle)
                driver.close()
            except WebDriverException:
                pass
        driver.switch_to.window(original)


def _guard_case_io_snapshot(driver, plan, window, records, lookback):
    def check():
        current = _query_civilpower_records(driver, plan, window, kind="io", lookback_days=lookback)
        if _io_records_signature(current, plan) != _io_records_signature(records, plan):
            raise _CivilpowerRecordsChanged("送出前有人變更出入登記，已取消本次送出並重新核對。")
    _in_civilpower_query_tab(driver, check)


def _civilpower_verification(checkpoint, window, decision, work, *, created_out: bool, created_in: bool):
    checkpoint["verification"] = {
        "case_id": window.case_id,
        "dispatch_at": taipei_datetime(window.dispatch_at).isoformat(),
        "return_at": taipei_datetime(window.return_at).isoformat(),
        "out": {"record_id": decision.out.record_id, "at": decision.out.at.isoformat(), "operator": decision.out.operator},
        "in": {"record_id": decision.inbound.record_id, "at": decision.inbound.at.isoformat(), "operator": decision.inbound.operator},
        "work_log_id": work.record_id,
        "source_duty_record_id": window.source_record_id,
        "work_log_operator": work.operator,
        "work_log_fingerprint": work.fingerprint,
        "created_out": created_out, "created_in": created_in,
        "checked_by": checkpoint.get("current_login_account", ""),
        "verified_at": datetime.now(timezone(timedelta(hours=8))).isoformat(timespec="seconds"),
    }
    for marker in ("out", "in", "work_log"):
        checkpoint[f"{marker}_verified"] = True
        checkpoint[f"{marker}_save_state"] = "verified"
    work_identity = f"#{work.record_id}" if work.record_id else f"核對碼 {work.fingerprint[:12]}"
    return (f"已回查出 #{decision.out.record_id}（{decision.out.at:%m/%d %H:%M}）、"
            f"入 #{decision.inbound.record_id}（{decision.inbound.at:%m/%d %H:%M}）及工作紀錄 {work_identity}。")


def _prepare_rejection_requery(driver, request, artifacts_dir, exc: _CivilpowerSaveRejected, stage: str):
    exc.failure_stage = stage
    try:
        exc.evidence = capture_failure_artifacts(
            driver, Path(artifacts_dir) / "selenium", request.task_id, "volunteer_assist",
            exception=exc, target_url=str(getattr(driver, "current_url", "") or CIVILPOWER_BASE_URL),
        )
    except Exception as capture_exc:
        print(f"[civilpower] rejected-save evidence unavailable: {capture_exc.__class__.__name__}", flush=True)
    try:
        alert = driver.switch_to.alert
        if isinstance(alert.text, str) and not _civilpower_save_reply_is_success(alert.text):
            alert.dismiss()
    except (NoAlertPresentException, AttributeError):
        pass


def _reconcile_civilpower_task(
    driver, request, original_plan, checkpoint, artifacts_dir, *, login_account,
    cancel_check, progress, save_checkpoint,
):
    _report_progress(progress, CIVILPOWER_STAGE_LABELS["case_window_query"])
    checkpoint["current_login_account"] = login_account
    plan, window = _resolve_official_case_plan(request, original_plan, artifacts_dir, cancel_check=cancel_check)
    checkpoint["official_case_window"] = {"dispatch_at": window.dispatch_at.isoformat(), "return_at": window.return_at.isoformat(),
                                          "source_record_id": window.source_record_id}
    created_out = created_in = False
    rejections: dict[int, _CivilpowerSaveRejected] = {}

    def remember_rejection(rank: int, exc: _CivilpowerSaveRejected, stage: str):
        _prepare_rejection_requery(driver, request, artifacts_dir, exc, stage)
        rejections[rank] = exc
        checkpoint.setdefault("save_rejections", []).append({"stage": stage, "detail": str(exc)})
        save_checkpoint()
        _report_progress(progress, CIVILPOWER_STAGE_LABELS["requery_after_reply"])

    def require_new_action(rank: int):
        if rejections and rank <= max(rejections):
            raise rejections[max(rejections)]
        for index, marker in enumerate(("out", "in", "work_log")):
            if index >= rank and checkpoint.get(f"{marker}_save_state") == "pending_verification":
                stage = "work_log_verify" if marker == "work_log" else "io_verify"
                _report_progress(progress, CIVILPOWER_STAGE_LABELS[stage])
                label = ("出勤登記", "返隊登記", "工作紀錄")[index]
                raise _CivilpowerIOVerificationPending(f"{label}先前已嘗試儲存，尚未回查到對應正式紀錄，不重送。")

    for _attempt in range(5):
        _raise_if_cancelled(cancel_check)
        _report_progress(progress, CIVILPOWER_STAGE_LABELS["work_log_query"])
        work = _matching_case_work_record(_query_civilpower_records(driver, plan, window, kind="work"), request, plan, window)
        _report_progress(progress, CIVILPOWER_STAGE_LABELS["io_reconcile"])
        if work is not None:
            records = _query_civilpower_records(driver, plan, window, kind="io")
            decision = io_pair_for_work_record(records, window, work, name=plan.member_name,
                                               home_unit=plan.home_unit, serve_unit=plan.serve_unit, title=plan.member_title)
            _assert_work_record_pair(work, decision)
            latest_work = _matching_case_work_record(_query_civilpower_records(driver, plan, window, kind="work"), request, plan, window)
            if latest_work is None or latest_work.fingerprint != work.fingerprint:
                raise CivilpowerRecordConflict("完成回查前工作紀錄已變更，尚未宣告成功；未重複新增。")
            detail = _civilpower_verification(checkpoint, window, decision, work, created_out=created_out, created_in=created_in)
            save_checkpoint()
            return plan, detail
        records, decision, lookback = _case_io_decision(driver, plan, window)
        if decision.action == "reuse_pair":
            require_new_action(2)
            try:
                work = _submit_verified_work_log(driver, request, plan, window, decision, records, lookback,
                                                checkpoint, cancel_check=cancel_check, progress=progress,
                                                save_checkpoint=save_checkpoint)
            except _CivilpowerRecordsChanged:
                continue
            except _CivilpowerSaveRejected as exc:
                remember_rejection(2, exc, CIVILPOWER_STAGE_LABELS["work_log_save"])
                continue
            _assert_work_record_pair(work, decision)
            detail = _civilpower_verification(checkpoint, window, decision, work, created_out=created_out, created_in=created_in)
            save_checkpoint()
            return plan, detail
        status = OUT_STATUS if decision.action == "create_pair" else IN_STATUS
        require_new_action(0 if status == OUT_STATUS else 1)
        if window.start == window.end:
            raise CivilpowerRecordConflict("正式派遣與返隊在同一分鐘，無法安全建立新的出入配對，請先確認紀錄。")

        def before_save():
            _guard_case_io_snapshot(driver, plan, window, records, lookback)
            _raise_if_cancelled(cancel_check)
            if login_account:
                checkpoint["last_submit_account"] = login_account
                marker = "out" if status == OUT_STATUS else "in"
                checkpoint[f"{marker}_submit_account"] = login_account
                if status == OUT_STATUS:
                    checkpoint["civilpower_login_account"] = login_account

        try:
            created = _ensure_io_record(driver, plan, status, checkpoint, cancel_check=cancel_check,
                                        progress=progress, before_save=before_save, save_checkpoint=save_checkpoint,
                                        case_window=window, lookback_days=lookback)
        except _CivilpowerRecordsChanged:
            continue
        except _CivilpowerSaveRejected as exc:
            remember_rejection(0 if status == OUT_STATUS else 1, exc, CIVILPOWER_STAGE_LABELS["io_save_verify"])
            continue
        if status == OUT_STATUS:
            created_out = created_out or created
        else:
            created_in = created_in or created
        save_checkpoint()
    raise CivilpowerRecordConflict("民力資料持續變動，已停止後續送出，請確認目前出入及工作紀錄。")


def _case_io_record_exists(
    driver, plan: CivilpowerTaskPlan, status: str, window: CivilpowerCaseWindow,
    *, lookback_days: int = 1, wait_for_match: bool = False,
) -> bool:
    date_text, time_text = ((plan.out_date, plan.out_time) if status == OUT_STATUS else (plan.in_date, plan.in_time))
    expected = datetime.strptime(date_text + time_text, "%Y/%m/%d%H%M")

    def found(_driver):
        records = _query_civilpower_records(driver, plan, window, kind="io", lookback_days=lookback_days)
        matches = [row for row in records if row.name == plan.member_name and row.home_unit == plan.home_unit
                   and row.serve_unit == plan.serve_unit and row.title == plan.member_title
                   and row.status == status and taipei_minute(row.at) == expected]
        if len(matches) > 1:
            raise CivilpowerRecordConflict("本案同一時間有多筆出入登記，尚未再次新增或確認完成。")
        return bool(matches)

    if found(driver):
        return True
    if not wait_for_match:
        return False
    try:
        _site.probe(driver, "civilpower._case_io_record_exists.1")
        return bool(WebDriverWait(driver, DEFAULT_WAIT_SECONDS).until(found))
    except TimeoutException:
        return False


def _ensure_io_record(
    driver,
    plan: CivilpowerTaskPlan,
    status: str,
    checkpoint: dict[str, object],
    *,
    cancel_check: Callable[[], None] | None,
    require_lookup_confirmation: bool = False,
    progress: Callable[[str], None] | None = None,
    before_save: Callable[[], None] | None = None,
    save_checkpoint: Callable[[], None] | None = None,
    case_window: CivilpowerCaseWindow | None = None,
    lookback_days: int = 1,
) -> bool:
    marker = "out" if status == OUT_STATUS else "in"
    lookup_kwargs = {"raise_on_timeout": True} if require_lookup_confirmation else {}
    _raise_if_cancelled(cancel_check)
    _report_progress(progress, CIVILPOWER_STAGE_LABELS["io_query"])
    if case_window is not None:
        exists = _case_io_record_exists(driver, plan, status, case_window, lookback_days=lookback_days)
    else:
        exists = _find_io_record(driver, plan, status, wait_for_match=False,
                                 require_query_confirmation=True, **lookup_kwargs)
    if exists:
        checkpoint[f"{marker}_verified"] = True
        checkpoint[f"{marker}_save_state"] = "verified"
        return False
    wait = WebDriverWait(driver, DEFAULT_WAIT_SECONDS)
    _report_progress(progress, CIVILPOWER_STAGE_LABELS["io_add"])
    _click(wait, "#btn_Add")
    _wait_visible(wait, "#jqxAddWindow")
    _select_jqx_combobox(driver, wait, "#txt_AddUnit", plan.home_unit)
    _report_progress(progress, CIVILPOWER_STAGE_LABELS["io_unit"])
    _wait_for_io_form_dependencies(driver, wait, plan)
    _select_jqx_combobox(driver, wait, "#txt_AddServeUnit", plan.serve_unit)
    _report_progress(progress, CIVILPOWER_STAGE_LABELS["io_person"])
    _select_io_person(driver, wait, plan)
    date_text = plan.out_date if status == OUT_STATUS else plan.in_date
    time_text = plan.out_time if status == OUT_STATUS else plan.in_time
    _set_input(wait, "#txt_AddLogDate", date_text)
    _set_input(wait, "#txt_AddLogHour", time_text[:2])
    _set_input(wait, "#txt_AddLogMin", time_text[2:])
    _select_jqx_combobox(driver, wait, "#txt_AddServeUnit", plan.serve_unit)
    _select_option_containing(wait, "#ddl_AddIO", status)
    _set_input(wait, "#txt_AddReason", plan.out_reason if status == OUT_STATUS else plan.in_reason)
    _wait_for_io_record_form_values(driver, wait, plan, status)
    _raise_if_cancelled(cancel_check)
    _require_civilpower_save_enabled("救護出勤出入登記" if status == OUT_STATUS else "救護返隊出入登記")
    _report_progress(progress, CIVILPOWER_STAGE_LABELS["io_save"])
    if before_save is not None:
        before_save()
        _wait_for_io_record_form_values(driver, wait, plan, status)
        _require_civilpower_save_enabled("出／入登記")
        _raise_if_cancelled(cancel_check)
    checkpoint[f"{marker}_save_state"] = "pending_verification"
    if save_checkpoint is not None:
        save_checkpoint()
    _click(wait, "#btn_IOWorkLogAdd")
    reply_timed_out = False
    try:
        _wait_after_save(driver, wait, "#jqxAddWindow")
    except (TimeoutException, _CivilpowerSaveReplyTimeout):
        reply_timed_out = True
    _raise_if_cancelled(cancel_check)
    _report_progress(progress, CIVILPOWER_STAGE_LABELS["io_verify"])
    try:
        if case_window is not None:
            verified = _case_io_record_exists(
                driver, plan, status, case_window, lookback_days=lookback_days, wait_for_match=True,
            )
        else:
            verified = _find_io_record(
                driver, plan, status, wait_for_match=True, reload_page=reply_timed_out, **lookup_kwargs,
            )
    except TimeoutException as exc:
        raise _CivilpowerIOVerificationPending("出入登記已送出，但回查逾時，待確認。") from exc
    if not verified and reply_timed_out:
        raise _CivilpowerIOVerificationPending("出入登記儲存畫面逾時，回查未確認同一筆紀錄，待確認。")
    if not verified:
        raise _CivilpowerReadbackMissing(f"出入登記簿儲存後回查不到{status}／{plan.out_reason if status == OUT_STATUS else plan.in_reason}紀錄。")
    checkpoint[f"{marker}_verified"] = True
    checkpoint[f"{marker}_save_state"] = "verified"
    return True


def _open_io_work_log(driver) -> None:
    driver.get(IO_WORK_LOG_URL)
    _site.probe(driver, "civilpower._open_io_work_log.open.1")
    _wait_for_civilpower_page(driver, WebDriverWait(driver, DEFAULT_WAIT_SECONDS))


def _find_io_record(
    driver,
    plan: CivilpowerTaskPlan,
    status: str,
    *,
    wait_for_match: bool = False,
    reload_page: bool = True,
    raise_on_timeout: bool = False,
    require_query_confirmation: bool = False,
) -> bool:
    return _find_io_record_row(
        driver,
        plan,
        status,
        wait_for_match=wait_for_match,
        reload_page=reload_page,
        raise_on_timeout=raise_on_timeout,
        require_query_confirmation=require_query_confirmation,
    ) is not None


def _find_io_record_row(
    driver,
    plan: CivilpowerTaskPlan,
    status: str,
    *,
    wait_for_match: bool = False,
    reload_page: bool = True,
    raise_on_timeout: bool = False,
    require_query_confirmation: bool = False,
):
    if reload_page:
        _open_io_work_log(driver)
    wait = WebDriverWait(driver, DEFAULT_WAIT_SECONDS)
    date_text = plan.out_date if status == OUT_STATUS else plan.in_date
    time_text = plan.out_time if status == OUT_STATUS else plan.in_time
    _set_if_present(driver, wait, "#txt_Name", plan.member_name)
    _set_if_present(driver, wait, "#txt_Date_S", date_text)
    _set_if_present(driver, wait, "#txt_Date_E", date_text)
    _select_option_containing_if_present(driver, wait, "#ddl_IO", status)
    previous_result_signature = _io_result_grid_signature(driver)
    previous_result_sentinel = _io_result_grid_sentinel(driver)
    _click_if_present(driver, wait, "#btn_Query")
    tokens = [
        plan.member_name,
        plan.home_unit,
        plan.serve_unit,
        plan.out_reason if status == OUT_STATUS else plan.in_reason,
        _datetime_token(date_text, time_text),
    ]
    query_result_confirmed = _wait_for_io_query_result_grid(
        driver,
        tokens,
        previous_result_signature,
        previous_result_sentinel,
    )
    if not query_result_confirmed:
        if require_query_confirmation or raise_on_timeout:
            raise RuntimeError("出入登記簿查詢結果未完成更新，為避免重複新增，請保持原登入帳號後重試。")
        return None
    rows = _find_paginated_table_rows(driver, wait, tokens)
    if not rows and wait_for_match:
        try:
            _site.probe(wait, "civilpower._find_io_record_row.1")
            rows = wait.until(lambda current: _find_paginated_table_rows(current, wait, tokens) or False)
        except TimeoutException:
            if raise_on_timeout:
                raise RuntimeError(f"出入登記簿查詢逾時，無法確認{status}紀錄；請保持原登入帳號後重試。")
            return None
    if len(rows) > 1:
        raise RuntimeError(f"出入登記簿找到多筆相同{status}紀錄，無法安全判定。")
    return rows[0] if rows else None


def _record_datetime(value: str) -> datetime:
    raw = _clean_text(value)
    packed = re.fullmatch(r"(\d{3,4})(\d{2})(\d{2})([ T].*)", raw)
    if packed:
        raw = f"{packed.group(1)}/{packed.group(2)}/{packed.group(3)}{packed.group(4)}"
    match = _DATETIME_PATTERN.match(raw)
    parts = _datetime_parts(match) if match is not None else None
    if parts is None:
        raise CivilpowerRecordConflict(f"民力紀錄未提供有效日期時間：{raw or '空白'}")
    try:
        return taipei_datetime(datetime.fromisoformat(raw.replace("/", "-")))
    except ValueError:
        pass
    suffix = raw[match.end():]
    second_match = re.fullmatch(r":(\d{1,2})", suffix) if suffix else None
    if suffix and (second_match is None or int(second_match.group(1)) > 59):
        raise CivilpowerRecordConflict(f"民力紀錄的日期時間格式無法確認：{raw}")
    return datetime(*parts, int(second_match.group(1)) if second_match else 0)


def _summary_datetime(summary: str, label_pattern: str) -> datetime | None:
    labels = list(re.finditer(label_pattern + r"\s*[:：]\s*", summary))
    if len(labels) > 1:
        raise CivilpowerRecordConflict("工作概述包含重複的時間標示，無法唯一核對。")
    if not labels:
        return None
    value = summary[labels[0].end():]
    match = _DATETIME_PATTERN.match(value)
    if match is None:
        return None
    suffix = value[match.end():]
    seconds = re.match(r":\d{1,2}(?!\d)", suffix)
    return _record_datetime(match.group(0) + (seconds.group(0) if seconds else ""))


def _io_record_from_columns(columns: dict[str, str], record_id: str) -> CivilpowerIoRecord:
    status = columns["狀態"]
    if status not in {"服勤", "退勤", OUT_STATUS, IN_STATUS}:
        raise CivilpowerRecordConflict("出入登記包含無法辨識的狀態，尚未新增資料。")
    return CivilpowerIoRecord(
        record_id=record_id,
        at=_record_datetime(columns["時間"]),
        serve_unit=columns["服勤單位"],
        home_unit=columns["所屬單位"],
        name=columns["姓名"],
        title=columns["職稱"],
        status=status,
        reason=columns.get("事由", ""),
        operator=columns.get("值班人員", ""),
        signed=bool(columns.get("簽核人員", "")),
    )


def _work_record_from_columns(columns: dict[str, str], record_id: str) -> CivilpowerWorkRecord:
    summary = columns["工作概述"]
    case_ids = set(re.findall(r"(?:案件編號|案件號碼)\s*[:：]\s*(\d{17})(?!\d)", summary))
    if columns.get("案件編號"):
        case_ids.add(columns["案件編號"])
    if len(case_ids) > 1:
        raise CivilpowerRecordConflict("工作紀錄包含多個案件編號，尚未確認完成。")
    return CivilpowerWorkRecord(
        record_id=record_id,
        at=_record_datetime(columns["時間"]),
        serve_unit=columns["協勤單位"],
        volunteers=tuple(name for name in re.split(r"[,，、;；\s]+", columns["協勤人員"]) if name),
        summary=summary,
        handling=columns["處理情形"],
        official_return_at=_summary_datetime(summary, "返隊時間"),
        io_out_at=_summary_datetime(summary, r"協勤時間\s*[（(]\s*出\s*[）)]"),
        io_in_at=_summary_datetime(summary, r"協勤時間\s*[（(]\s*入\s*[）)]"),
        case_id=next(iter(case_ids), ""),
        operator=columns.get("建檔者", ""),
        kind=columns["服勤項目"],
    )


def _record_row_id(row) -> str:
    _site.probe(row, "civilpower._record_row_id.1")
    elements = row.find_elements(By.CSS_SELECTOR, "input[type='checkbox'][value], [data-id]")
    identifiers = {
        value for element in elements
        if (value := _clean_text(element.get_attribute("data-id") or element.get_attribute("value"))).isdigit()
    }
    if len(identifiers) > 1:
        raise CivilpowerRecordConflict("同一列表列出現不同登記識別，尚未確認完成。")
    return next(iter(identifiers), "")


def _typed_record_page(driver, *, kind: str) -> tuple[list, tuple]:
    _site.probe(driver, "civilpower._typed_record_page.1", ('tableresult',))
    grid = driver.find_element(By.CSS_SELECTOR, "#tableresult")
    snapshot = _table_page_snapshot(grid)
    if snapshot is None:
        raise _IncompleteQueryError("民力結果表無法完整讀取，尚未確認紀錄不存在。")
    required = (
        {"時間", "服勤單位", "所屬單位", "姓名", "職稱", "狀態"}
        if kind == "io" else {"時間", "協勤單位", "協勤人員", "服勤項目", "工作概述", "處理情形"}
    )
    parser = _io_record_from_columns if kind == "io" else _work_record_from_columns
    headers = None
    records = []
    signature = []
    for row in snapshot["rows"]:
        cells = [_clean_text(value) for value in row.get("cells", [])]
        if required.issubset(cells):
            named_headers = [value for value in cells if value]
            if len(named_headers) != len(set(named_headers)):
                raise _IncompleteQueryError("民力結果表出現重複欄位，尚未確認完成。")
            if headers is not None and headers != cells:
                raise _IncompleteQueryError("民力結果表欄位不一致，尚未確認完成。")
            headers = cells
            continue
        if headers is None or len(cells) != len(headers):
            raise _IncompleteQueryError("民力結果表欄位改變或資料不完整，尚未確認紀錄不存在。")
        record_id = _record_row_id(row["element"])
        columns = {key: value for key, value in zip(headers, cells) if key}
        records.append(parser(columns, record_id))
        signature.append((tuple(cells), record_id))
    if headers is None:
        raise _IncompleteQueryError("民力結果表缺少必要欄位，尚未確認紀錄不存在。")
    return records, tuple(signature)


def _read_typed_record_pages(driver, *, kind: str) -> list:
    if kind not in {"io", "work"}:
        raise ValueError("Unknown civil-power record kind")
    wait = WebDriverWait(driver, DEFAULT_WAIT_SECONDS)
    result = []
    signatures = []
    identifiers = set()
    while True:
        records, signature = _typed_record_page(driver, kind=kind)
        if signature in signatures and records:
            raise _IncompleteQueryError("民力查詢重複回到已讀頁面，尚未確認完成。")
        signatures.append(signature)
        for record in records:
            identifier = record.record_id or getattr(record, "fingerprint", "")
            if identifier in identifiers:
                raise _IncompleteQueryError("民力分頁出現重複紀錄識別，請重新查詢。")
            identifiers.add(identifier)
            result.append(record)
        has_next = bool(_pagination_links(driver, "next"))
        if not records and (has_next or len(signatures) > 1):
            raise _IncompleteQueryError("民力分頁含空白資料頁，尚未確認完整結果。")
        if not has_next:
            break
        if len(signatures) >= 100:
            raise _IncompleteQueryError("民力查詢超過 100 頁，尚未確認紀錄不存在。")
        _change_result_page(driver, wait, "next")
    for expected in reversed(signatures[:-1]):
        _change_result_page(driver, wait, "prev")
        _records, signature = _typed_record_page(driver, kind=kind)
        if signature != expected:
            raise _IncompleteQueryError("民力查詢翻頁期間資料已變動，尚未新增或確認完成。")
    return result


def _assert_civilpower_query_unfiltered(driver) -> None:
    _site.probe(driver, "civilpower._assert_civilpower_query_unfiltered.1")
    selected = driver.execute_script("""
        return ['ddl_IO','ddl_Kind','ddl_isSign','ddl_LV1Unit','ddl_LV2Unit','ddl_Type1Unit','ddl_Type2Unit','ddl_Type3Unit']
            .flatMap(id => Array.from(document.getElementById(id)?.selectedOptions || [])
                .filter(option => option.value && !option.textContent.includes('請選擇'))
                .map(option => option.textContent.trim()));
    """)
    if not isinstance(selected, list) or selected:
        raise _IncompleteQueryError("民力查詢仍有其他篩選條件，無法確認全部既有紀錄；尚未新增資料。")


def _query_civilpower_records(
    driver,
    plan: CivilpowerTaskPlan,
    window: CivilpowerCaseWindow,
    *,
    kind: str,
    lookback_days: int = 1,
) -> list:
    wait = _open_io_work_log(driver) if kind == "io" else _open_work_log_form(driver)
    if wait is None:
        wait = WebDriverWait(driver, DEFAULT_WAIT_SECONDS)
    from ambulance_bot.selenium_local import observe_control
    observe_control(driver, "volunteer_assist")
    start = window.start - timedelta(days=lookback_days) if kind == "io" else window.start
    end = window.end + timedelta(days=1) if kind == "io" else window.end
    values = {"#txt_Name": plan.member_name, "#txt_Date_S": start.strftime("%Y/%m/%d"), "#txt_Date_E": end.strftime("%Y/%m/%d")}
    for selector, value in values.items():
        _set_input(wait, selector, value)
        if not _same_value(_control_value(driver, selector), value):
            raise _IncompleteQueryError("民力查詢條件未正確帶入，尚未新增資料。")
    if kind == "io":
        _select_option_containing(wait, "#ddl_IO", "請選擇", clear_others=True)
    _assert_civilpower_query_unfiltered(driver)
    previous = _io_result_grid_signature(driver)
    sentinel = _io_result_grid_sentinel(driver)
    _click(wait, "#btn_Query")
    if not _wait_for_io_query_result_grid(driver, [], previous, sentinel):
        raise _IncompleteQueryError("民力查詢結果未完成更新，尚未確認紀錄不存在；已停止避免重複新增。")
    return _read_typed_record_pages(driver, kind=kind)


def _io_result_grid_signature(driver) -> str | None:
    find_element = getattr(driver, "find_element", None)
    if not callable(find_element):
        return None
    try:
        result_grid = find_element(By.CSS_SELECTOR, "#tableresult")
        return str(result_grid.get_attribute("innerHTML") or "")
    except (NoSuchElementException, StaleElementReferenceException):
        return None


def _io_result_grid_sentinel(driver):
    find_elements = getattr(driver, "find_elements", None)
    if not callable(find_elements):
        return None
    try:
        children = find_elements(By.CSS_SELECTOR, "#tableresult > *")
    except (NoSuchElementException, StaleElementReferenceException):
        return None
    if not isinstance(children, (list, tuple)) or not children:
        return None
    return children[0]


def _wait_for_io_query_result_grid(
    driver,
    tokens: list[str],
    previous_signature: str | None,
    previous_sentinel=None,
) -> bool:
    # Existing rows are not evidence that the latest query has finished.
    if previous_signature is None and previous_sentinel is None:
        return False

    def sentinel_replaced() -> bool:
        if previous_sentinel is None:
            return False
        try:
            return bool(EC.staleness_of(previous_sentinel)(driver))
        except (NoSuchElementException, StaleElementReferenceException):
            return True

    def query_result_ready(current) -> bool:
        execute_script = getattr(current, "execute_script", None)
        if callable(execute_script) and execute_script("return Boolean(window.jQuery && window.jQuery.active);") is True:
            return False
        if sentinel_replaced():
            return True
        current_signature = _io_result_grid_signature(current)
        return previous_signature is not None and current_signature is not None and current_signature != previous_signature

    try:
        _site.probe(driver, "civilpower._wait_for_io_query_result_grid.1")
        WebDriverWait(driver, IO_QUERY_SETTLE_SECONDS, poll_frequency=0.2).until(query_result_ready)
        return True
    except TimeoutException:
        return False


def _ensure_correct_in_io_record(
    driver,
    plan: CivilpowerTaskPlan,
    original_plan: CivilpowerTaskPlan,
    checkpoint: dict[str, object],
    *,
    cancel_check: Callable[[], None] | None,
    can_create_in_record: bool,
    progress: Callable[[str], None] | None = None,
) -> None:
    if plan.in_date == original_plan.in_date and plan.in_time == original_plan.in_time:
        if not can_create_in_record:
            _report_progress(progress, CIVILPOWER_STAGE_LABELS["io_query"])
            if _find_io_record_row(
                driver,
                plan,
                IN_STATUS,
                wait_for_match=False,
                raise_on_timeout=True,
                require_query_confirmation=True,
            ) is not None:
                checkpoint["in_verified"] = True
                return
            raise RuntimeError("救護返隊出入登記尚未建立，請以原登打帳號補打。")
        _ensure_io_record(
            driver,
            plan,
            IN_STATUS,
            checkpoint,
            cancel_check=cancel_check,
            require_lookup_confirmation=True,
            progress=progress,
        )
        return
    _report_progress(progress, CIVILPOWER_STAGE_LABELS["io_query"])
    if _find_io_record_row(
        driver,
        plan,
        IN_STATUS,
        wait_for_match=False,
        raise_on_timeout=True,
    ) is not None:
        checkpoint["in_verified"] = True
        return
    _report_progress(progress, CIVILPOWER_STAGE_LABELS["in_time_query"])
    original_row = _find_io_record_row(
        driver,
        original_plan,
        IN_STATUS,
        wait_for_match=False,
        reload_page=False,
        raise_on_timeout=True,
        require_query_confirmation=True,
    )
    if original_row is None:
        if not can_create_in_record:
            raise RuntimeError("救護返隊出入登記尚未建立，請以原登打帳號補打。")
        _ensure_io_record(
            driver,
            plan,
            IN_STATUS,
            checkpoint,
            cancel_check=cancel_check,
            require_lookup_confirmation=True,
            progress=progress,
        )
        return
    _edit_io_record_time(
        driver,
        original_row,
        plan,
        source_plan=original_plan,
        cancel_check=cancel_check,
        progress=progress,
    )
    _report_progress(progress, CIVILPOWER_STAGE_LABELS["in_edit_verify"])
    if _find_io_record_row(
        driver,
        plan,
        IN_STATUS,
        wait_for_match=True,
        reload_page=False,
        raise_on_timeout=True,
    ) is None:
        raise RuntimeError("救護返隊出入登記修正後回查不到正式返隊時間。")
    checkpoint["in_verified"] = True


def _edit_io_record_time(
    driver,
    row,
    plan: CivilpowerTaskPlan,
    *,
    source_plan: CivilpowerTaskPlan | None = None,
    cancel_check: Callable[[], None] | None,
    progress: Callable[[str], None] | None = None,
) -> None:
    _report_progress(progress, CIVILPOWER_STAGE_LABELS["in_edit"])
    if not _click_dialog_row_action(driver, row, "修改"):
        source = source_plan or plan
        _report_progress(progress, CIVILPOWER_STAGE_LABELS["in_time_query"])
        refreshed_row = _find_io_record_row(
            driver,
            source,
            IN_STATUS,
            wait_for_match=True,
            raise_on_timeout=True,
            require_query_confirmation=True,
        )
        if refreshed_row is None or not _click_dialog_row_action(driver, refreshed_row, "修改"):
            raise RuntimeError("救護返隊出入登記的「修改」按鈕無法穩定定位，請保持原登打帳號後重試。")
        _report_progress(progress, CIVILPOWER_STAGE_LABELS["in_edit"])
    wait = WebDriverWait(driver, DEFAULT_WAIT_SECONDS)
    _wait_visible(wait, "#jqxEditWindow")
    _set_input(wait, "#txt_EditLogDate", plan.in_date)
    _set_input(wait, "#txt_EditLogHour", plan.in_time[:2])
    _set_input(wait, "#txt_EditLogMin", plan.in_time[2:])
    _select_jqx_combobox(driver, wait, "#txt_EditServeUnit", plan.serve_unit)
    _wait_for_io_edit_form_values(driver, wait, plan)
    _raise_if_cancelled(cancel_check)
    _require_civilpower_save_enabled("救護返隊時間修改")
    _report_progress(progress, CIVILPOWER_STAGE_LABELS["in_edit_save"])
    _click(wait, "#btn_IOWorkLogEdit")
    _wait_after_save(driver, wait, "#jqxEditWindow")
    _raise_if_cancelled(cancel_check)


def _select_io_person(driver, wait: WebDriverWait, plan: CivilpowerTaskPlan) -> None:
    _click(wait, "#btn_AddSltMan")
    tokens = [plan.home_unit, plan.member_name]
    if plan.member_title:
        tokens.append(plan.member_title)
    dialog, row = _wait_for_io_person_dialog_row(driver, wait, tokens)
    _click_dialog_row(driver, row)
    _confirm_dialog(driver, wait, dialog)
    _wait_for_io_person_value(driver, wait, plan.member_name)


def _ensure_work_log(
    driver,
    request: AmbulanceReturnRequest,
    plan: CivilpowerTaskPlan,
    checkpoint: dict[str, object],
    *,
    cancel_check: Callable[[], None] | None,
    progress: Callable[[str], None] | None = None,
    reconcile_inbound: Callable[[CivilpowerTaskPlan], None] | None = None,
    before_save: Callable[[], None] | None = None,
) -> CivilpowerTaskPlan:
    _raise_if_cancelled(cancel_check)
    _report_progress(progress, CIVILPOWER_STAGE_LABELS["work_log_query"])
    if _find_work_log_record(driver, _work_log_lookup_plan(plan, checkpoint)):
        checkpoint["work_log_verified"] = True
        checkpoint["work_log_save_state"] = "verified"
        return plan
    wait = WebDriverWait(driver, DEFAULT_WAIT_SECONDS)
    _report_progress(progress, CIVILPOWER_STAGE_LABELS["work_log_add"])
    _click(wait, "#btn_Add")
    _wait_visible(wait, "#jqxAddWindow")
    _wait_for_work_log_add_controls(driver, wait)
    _report_progress(progress, CIVILPOWER_STAGE_LABELS["work_log_out_record"])
    _select_out_io_record_for_work_log(driver, wait, plan)
    _raise_if_cancelled(cancel_check)
    _report_progress(progress, CIVILPOWER_STAGE_LABELS["case_import"])
    _import_work_log_case(driver, wait, plan)
    _report_progress(progress, CIVILPOWER_STAGE_LABELS["case_verify"])
    imported_plan = _assert_imported_work_log_values(driver, plan, allow_return_mismatch=True, checkpoint=checkpoint)
    if imported_plan.in_date != plan.in_date or imported_plan.in_time != plan.in_time:
        if reconcile_inbound is None:
            _assert_imported_work_log_return_matches(plan, imported_plan)
        _report_progress(progress, CIVILPOWER_STAGE_LABELS["in_time_query"])
        reconcile_inbound(imported_plan)
        return _ensure_work_log(
            driver,
            request,
            imported_plan,
            checkpoint,
            cancel_check=cancel_check,
            progress=progress,
            reconcile_inbound=None,
            before_save=before_save,
        )
    _raise_if_cancelled(cancel_check)
    _require_civilpower_save_enabled("工作紀錄簿")
    _report_progress(progress, CIVILPOWER_STAGE_LABELS["work_log_save"])
    checkpoint["work_log_save_state"] = "pending_verification"
    if before_save is not None:
        before_save()
    _click(wait, "#btn_WorkLogAdd")
    _wait_after_save(driver, wait, "#jqxAddWindow")
    _raise_if_cancelled(cancel_check)
    _report_progress(progress, CIVILPOWER_STAGE_LABELS["work_log_verify"])
    if not _find_work_log_record(driver, _work_log_lookup_plan(plan, checkpoint), wait_for_match=True):
        raise RuntimeError("工作紀錄簿儲存後回查不到本次救護義消協勤紀錄。")
    checkpoint["work_log_verified"] = True
    checkpoint["work_log_save_state"] = "verified"
    return plan


def _select_out_io_record_for_work_log(
    driver, wait: WebDriverWait, plan: CivilpowerTaskPlan, *, record_id: str = "",
) -> None:
    _set_input(wait, "#txt_IODate_S", plan.out_date)
    _set_input(wait, "#txt_IODate_E", plan.out_date)
    dialog = _open_selection_dialog(
        driver,
        wait,
        "#btn_AddSltIOWorkLog",
        "救護出勤登記",
    )
    if record_id:
        _site.probe(wait, "civilpower._select_out_io_record_for_work_log.1")
        wait.until(lambda current: current.execute_script("""
            return Boolean(arguments[0].querySelector('table')) && !Boolean(window.jQuery && window.jQuery.active);
        """, dialog))
        rows = _find_paginated_table_rows(
            dialog, wait,
            [plan.member_name, plan.home_unit, plan.serve_unit, _datetime_token(plan.out_date, plan.out_time)],
            row_filter=lambda row: _record_row_id(row) == record_id,
        )
        if len(rows) != 1:
            raise _CivilpowerRecordsChanged("原出勤已被使用或配對已變更，已停止選取並重新查核工作紀錄。")
        checkboxes = rows[0].find_elements(By.CSS_SELECTOR, "input[type='checkbox']")
        if len(checkboxes) != 1 or not checkboxes[0].is_enabled():
            raise CivilpowerRecordConflict("該出勤尚無可選取的完整返隊配對，尚未新增工作紀錄。")
        _click_dialog_row(driver, rows[0])
    else:
        _select_dialog_row(
            driver,
            wait,
            dialog,
            [plan.member_name, plan.home_unit, plan.serve_unit, plan.out_reason, _datetime_token(plan.out_date, plan.out_time)],
        )
    _confirm_dialog(driver, wait, dialog)
    selected = _control_value(driver, "#hf_AddIOLogIDs")
    if not selected:
        raise RuntimeError("工作紀錄簿未選取救護出勤的出入登記。")
    if record_id and set(filter(None, re.split(r"[,;\s]+", selected))) != {record_id}:
        raise CivilpowerRecordConflict("工作紀錄選取的出勤識別與本案不符，尚未送出。")


def _validate_case_work_form(driver, plan, window, decision, checkpoint):
    imported = _read_imported_work_log_plan(driver, plan, checkpoint=checkpoint)
    dispatch_time = _time_from_parts(_control_value(driver, "#txt_AddDisHour"), _control_value(driver, "#txt_AddDisMin"))
    if dispatch_time != window.start.strftime("%H%M"):
        raise CivilpowerRecordConflict("案件代入後派遣時間與正式案件不同，尚未送出工作紀錄。")
    if imported.in_date != window.end.strftime("%Y/%m/%d") or imported.in_time != window.end.strftime("%H%M"):
        raise CivilpowerRecordConflict("案件代入後返隊時間已變更，請重新查核正式時段；未修改人工出入紀錄。")
    selected = set(filter(None, re.split(r"[,;\s]+", _control_value(driver, "#hf_AddIOLogIDs"))))
    if selected != {decision.out.record_id}:
        raise CivilpowerRecordConflict("送出前出勤識別已變更，尚未送出工作紀錄。")


def _guard_case_work_log(driver, request, plan, window, decision, records, lookback):
    def check():
        current = _query_civilpower_records(driver, plan, window, kind="io", lookback_days=lookback)
        if _io_records_signature(current, plan) != _io_records_signature(records, plan):
            raise _CivilpowerRecordsChanged("送出工作紀錄前出入登記已變更，已取消送出並重新核對。")
        work = _matching_case_work_record(_query_civilpower_records(driver, plan, window, kind="work"), request, plan, window)
        if work is not None:
            _assert_work_record_pair(work, decision)
        return work
    return _in_civilpower_query_tab(driver, check)


def _submit_verified_work_log(
    driver, request, plan, window, decision, records, lookback, checkpoint,
    *, cancel_check, progress, save_checkpoint,
) -> CivilpowerWorkRecord:
    _raise_if_cancelled(cancel_check)
    current = _matching_case_work_record(_query_civilpower_records(driver, plan, window, kind="work"), request, plan, window)
    if current is not None:
        _assert_work_record_pair(current, decision)
        return current
    wait = WebDriverWait(driver, DEFAULT_WAIT_SECONDS)
    _report_progress(progress, CIVILPOWER_STAGE_LABELS["work_log_add"])
    _click(wait, "#btn_Add")
    _wait_visible(wait, "#jqxAddWindow")
    _wait_for_work_log_add_controls(driver, wait)
    io_plan = replace(plan, out_date=decision.out.at.strftime("%Y/%m/%d"), out_time=decision.out.at.strftime("%H%M"))
    _report_progress(progress, CIVILPOWER_STAGE_LABELS["work_log_out_record"])
    _select_out_io_record_for_work_log(driver, wait, io_plan, record_id=decision.out.record_id)
    _raise_if_cancelled(cancel_check)
    _report_progress(progress, CIVILPOWER_STAGE_LABELS["case_import"])
    _import_work_log_case(driver, wait, plan)
    _report_progress(progress, CIVILPOWER_STAGE_LABELS["case_verify"])
    _validate_case_work_form(driver, plan, window, decision, checkpoint)
    current = _guard_case_work_log(driver, request, plan, window, decision, records, lookback)
    if current is not None:
        # Discard this unsaved form; another person completed the same case.
        current = _matching_case_work_record(_query_civilpower_records(driver, plan, window, kind="work"), request, plan, window)
        if current is None:
            raise _CivilpowerRecordsChanged("剛完成的工作紀錄再次變動，尚未確認完成。")
        _assert_work_record_pair(current, decision)
        return current
    _raise_if_cancelled(cancel_check)
    _validate_case_work_form(driver, plan, window, decision, checkpoint)
    _require_civilpower_save_enabled("工作紀錄簿")
    checkpoint["work_log_save_state"] = "pending_verification"
    checkpoint["work_log_submit_account"] = checkpoint.get("current_login_account", "")
    save_checkpoint()
    _report_progress(progress, CIVILPOWER_STAGE_LABELS["work_log_save"])
    _click(wait, "#btn_WorkLogAdd")
    _wait_after_save(driver, wait, "#jqxAddWindow")
    _raise_if_cancelled(cancel_check)
    _report_progress(progress, CIVILPOWER_STAGE_LABELS["work_log_verify"])
    current = _matching_case_work_record(_query_civilpower_records(driver, plan, window, kind="work"), request, plan, window)
    if current is None:
        raise _CivilpowerReadbackMissing("儲存後回查不到本案正式工作紀錄，待確認，不重送。")
    _assert_work_record_pair(current, decision)
    latest = _query_civilpower_records(driver, plan, window, kind="io", lookback_days=lookback)
    latest_decision = plan_civilpower_io(latest, window, name=plan.member_name, home_unit=plan.home_unit,
                                       serve_unit=plan.serve_unit, title=plan.member_title)
    _assert_work_record_pair(current, latest_decision)
    if latest_decision.out.record_id != decision.out.record_id or latest_decision.inbound.record_id != decision.inbound.record_id:
        raise CivilpowerRecordConflict("工作紀錄回查時出入識別已改變，尚未確認完成。")
    return current


def _import_work_log_case(driver, wait: WebDriverWait, plan: CivilpowerTaskPlan) -> None:
    _site.probe(wait, "civilpower._import_work_log_case.1", ('cb_SearchCase',))
    checkbox = wait.until(EC.presence_of_element_located((By.CSS_SELECTOR, "#cb_SearchCase")))
    if not checkbox.is_selected():
        _site.probe(driver, "civilpower._import_work_log_case.2")
        driver.execute_script("arguments[0].click();", checkbox)
    _set_input(wait, "#txt_SearchDate_S", plan.out_date)
    _set_input(wait, "#txt_SearchDate_S_H", plan.case_search_start_hour)
    _set_input(wait, "#txt_SearchDate_E", plan.case_search_end_date)
    _set_input(wait, "#txt_SearchDate_E_H", plan.case_search_end_hour)
    dialog = _open_selection_dialog(
        driver,
        wait,
        "#btn_CaseSlt",
        "案件代入",
        dialog_title="案件選取",
    )
    candidates: list[list[str]] = []
    if plan.case_id:
        candidates.append([plan.case_id])
    if plan.case_address:
        candidates.append([plan.case_address, _datetime_token(plan.out_date, plan.out_time)])
    if plan.case_reason:
        candidates.append([plan.case_reason, _datetime_token(plan.out_date, plan.out_time)])
    last_error: RuntimeError | None = None
    for tokens in candidates:
        try:
            row = _wait_for_dialog_row(wait, dialog, tokens)
            break
        except (_AmbiguousSelectionError, _IncompleteQueryError):
            raise
        except RuntimeError as exc:
            last_error = exc
    else:
        if last_error is not None:
            raise last_error
        raise RuntimeError("案件代入缺少可比對的案件資料。")
    if _case_identity_conflicts(row, plan.case_id):
        raise RuntimeError("案件選取結果的案件編號與本次任務不同，已停止代入。")
    if _click_dialog_row_action(driver, row, "選取"):
        _wait_for_dialog_close(wait, dialog)
        return
    _click_dialog_row(driver, row)
    _confirm_dialog(driver, wait, dialog)


def _assert_imported_work_log_values(
    driver,
    plan: CivilpowerTaskPlan,
    *,
    allow_return_mismatch: bool = False,
    checkpoint: dict[str, object] | None = None,
) -> CivilpowerTaskPlan:
    imported_plan = _read_imported_work_log_plan(driver, plan, checkpoint=checkpoint)
    if not allow_return_mismatch:
        _assert_imported_work_log_return_matches(plan, imported_plan)
    return imported_plan


def _read_imported_work_log_plan(
    driver, plan: CivilpowerTaskPlan, *, checkpoint: dict[str, object] | None = None
) -> CivilpowerTaskPlan:
    actual_dispatch_date = _control_value(driver, "#txt_AddDisDate")
    if not _same_value(actual_dispatch_date, plan.out_date):
        raise RuntimeError(
            f"案件代入後欄位不符：#txt_AddDisDate 預期={plan.out_date} 實際={actual_dispatch_date or '空白'}"
        )
    dispatch_time = _time_from_parts(
        _control_value(driver, "#txt_AddDisHour"), _control_value(driver, "#txt_AddDisMin")
    )
    if not _valid_hhmm(dispatch_time):
        raise RuntimeError("案件代入後未帶入有效案件派遣時間。")
    status_text = _control_value(driver, "#txt_AddStat")
    if not _volunteer_in_status(status_text, plan.member_name):
        raise RuntimeError(f"案件代入後未帶入第一站工作紀錄的 {plan.duty_status_line}。")
    imported_in_date = _normalized_civilpower_date(_control_value(driver, "#txt_AddBackDate"), "#txt_AddBackDate")
    imported_in_time = _time_from_parts(
        _control_value(driver, "#txt_AddBackHour"), _control_value(driver, "#txt_AddBackMin")
    )
    if not _valid_hhmm(imported_in_time):
        raise RuntimeError("案件代入後未帶入有效案件返隊時間。")
    if checkpoint is not None:
        checkpoint["civilpower_dispatch_time"] = dispatch_time
    return replace(plan, in_date=imported_in_date, in_time=imported_in_time)


def _assert_imported_work_log_return_matches(
    plan: CivilpowerTaskPlan,
    imported_plan: CivilpowerTaskPlan,
) -> None:
    if imported_plan.in_date != plan.in_date:
        raise RuntimeError(
            f"案件代入後欄位不符：#txt_AddBackDate 預期={plan.in_date} 實際={imported_plan.in_date or '空白'}"
        )
    if imported_plan.in_time[:2] != plan.in_time[:2]:
        raise RuntimeError(
            f"案件代入後欄位不符：#txt_AddBackHour 預期={plan.in_time[:2]} 實際={imported_plan.in_time[:2] or '空白'}"
        )
    if not _same_minute(imported_plan.in_time[2:], plan.in_time[2:]):
        raise RuntimeError(
            f"案件代入後欄位不符：#txt_AddBackMin 預期={plan.in_time[2:]} 實際={imported_plan.in_time[2:] or '空白'}"
        )


def _find_work_log_record(
    driver,
    plan: CivilpowerTaskPlan,
    *,
    wait_for_match: bool = False,
) -> bool:
    wait = _open_work_log_form(driver)
    _set_if_present(driver, wait, "#txt_Date_S", plan.out_date)
    _set_if_present(driver, wait, "#txt_Date_E", plan.in_date)
    previous_signature = _io_result_grid_signature(driver)
    previous_sentinel = _io_result_grid_sentinel(driver)
    _click_if_present(driver, wait, "#btn_Query")
    if not _wait_for_io_query_result_grid(driver, [], previous_signature, previous_sentinel):
        raise RuntimeError("工作紀錄簿查詢結果未完成更新，為避免重複新增，請稍後重試。")
    case_datetime = _datetime_token(plan.out_date, plan.out_time)
    candidates: list[list[str]] = []
    if plan.case_id:
        candidates.append([plan.member_name, plan.case_id, plan.out_date])
    if plan.case_address:
        candidates.append([plan.member_name, plan.case_address, case_datetime])
    if plan.case_reason:
        candidates.append([plan.member_name, plan.case_reason, case_datetime])
    candidates.append([plan.member_name, plan.out_reason, case_datetime])
    candidates.append([plan.member_name, case_datetime])
    def find_record(current) -> bool:
        rows = _find_paginated_table_rows(
            current, wait, candidates[0], alternative_tokens=candidates[1:],
            row_filter=lambda row: not _case_identity_conflicts(row, plan.case_id),
        )
        if len(rows) > 1:
            raise RuntimeError("工作紀錄簿找到多筆相同義消協勤紀錄，無法安全判定。")
        return bool(rows)

    matched = find_record(driver)
    if matched or not wait_for_match:
        return matched
    try:
        _site.probe(wait, "civilpower._find_work_log_record.1")
        return bool(wait.until(find_record))
    except TimeoutException:
        return False


def _work_log_lookup_plan(plan: CivilpowerTaskPlan, checkpoint: dict[str, object]) -> CivilpowerTaskPlan:
    dispatch_time = _clean_text(checkpoint.get("civilpower_dispatch_time"))
    return replace(plan, out_time=dispatch_time) if _valid_hhmm(dispatch_time) else plan


def _case_identity_conflicts(row, expected_case_id: str) -> bool:
    if not re.fullmatch(r"\d{17}", expected_case_id):
        return False
    visible_ids = re.findall(r"(?<!\d)\d{17}(?!\d)", _clean_text(row.text))
    return bool(visible_ids and expected_case_id not in visible_ids)


def _open_selection_dialog(
    driver,
    wait: WebDriverWait,
    selector: str,
    label: str,
    *,
    dialog_title: str = "",
):
    previous_dialog_ids = _visible_dialog_ids(driver)

    def visible_dialog(active_wait: WebDriverWait):
        options: dict[str, object] = {}
        if previous_dialog_ids:
            options["previous_dialog_ids"] = previous_dialog_ids
        if dialog_title:
            options["title_text"] = dialog_title
        return _visible_dialog(driver, active_wait, **options)

    if selector == "#btn_CaseSlt" and dialog_title == "案件選取":
        # A late case picker can cover its own trigger. Never click through it.
        try:
            _click_selection_trigger(driver, wait, selector, label)
        except ElementClickInterceptedException:
            pass
        try:
            return visible_dialog(wait)
        except TimeoutException as exc:
            raise TimeoutException("案件代入未確認新的案件選取視窗，已停止代入。") from exc

    _click_selection_trigger(driver, wait, selector, label)
    try:
        return visible_dialog(wait)
    except TimeoutException:
        _click_selection_trigger(driver, wait, selector, label)
        retry_wait = WebDriverWait(driver, min(5, DEFAULT_WAIT_SECONDS))
        try:
            return visible_dialog(retry_wait)
        except TimeoutException as exc:
            raise TimeoutException(f"{label}選取視窗未出現，已安全重試一次。") from exc


def _open_work_log_form(driver) -> WebDriverWait:
    driver.get(WORK_LOG_URL)
    _site.probe(driver, "civilpower._open_work_log_form.open.1")
    initial_wait = WebDriverWait(driver, min(WORK_LOG_FORM_INITIAL_WAIT_SECONDS, DEFAULT_WAIT_SECONDS))
    _wait_for_civilpower_page(driver, initial_wait)
    try:
        _wait_for_work_log_controls(driver, initial_wait)
    except TimeoutException:
        driver.refresh()
        _site.probe(driver, "civilpower._open_work_log_form.open.2")
        retry_wait = WebDriverWait(driver, min(WORK_LOG_FORM_RETRY_WAIT_SECONDS, DEFAULT_WAIT_SECONDS))
        _wait_for_civilpower_page(driver, retry_wait)
        try:
            _wait_for_work_log_controls(driver, retry_wait)
        except TimeoutException as exc:
            raise TimeoutException(_incomplete_work_log_page_message(driver)) from exc
    return WebDriverWait(driver, DEFAULT_WAIT_SECONDS)


def _wait_for_work_log_controls(driver, wait: WebDriverWait) -> None:
    _site.probe(wait, "civilpower._wait_for_work_log_controls.1")
    wait.until(
        lambda current: all(
            current.find_elements(By.CSS_SELECTOR, selector)
            for selector in WORK_LOG_LIST_SELECTORS
        )
    )


def _wait_for_work_log_add_controls(driver, wait: WebDriverWait) -> None:
    _site.probe(wait, "civilpower._wait_for_work_log_add_controls.1")
    wait.until(
        lambda current: all(
            current.find_elements(By.CSS_SELECTOR, selector)
            for selector in WORK_LOG_FORM_SELECTORS
        )
    )


def _incomplete_work_log_page_message(driver) -> str:
    try:
        _site.probe(driver, "civilpower._incomplete_work_log_page_message.1")
        missing = [
            selector
            for selector in WORK_LOG_LIST_SELECTORS
            if not driver.find_elements(By.CSS_SELECTOR, selector)
        ]
    except Exception:
        missing = list(WORK_LOG_LIST_SELECTORS)
    page_url = _clean_text(str(getattr(driver, "current_url", "") or ""))
    location = page_url[:120] or "未知頁面"
    controls = "、".join(missing) or "必要欄位"
    return f"工作紀錄簿頁面未完整載入（缺少 {controls}；頁面={location}）。"


def _click_selection_trigger(driver, wait: WebDriverWait, selector: str, label: str) -> None:
    try:
        _click(wait, selector)
    except TimeoutException as exc:
        page_url = _clean_text(str(getattr(driver, "current_url", "") or ""))
        location = page_url[:120] or "未知頁面"
        raise TimeoutException(f"{label}選取按鈕未就緒（{selector}；頁面={location}）。") from exc


def _visible_dialog(
    driver,
    wait: WebDriverWait,
    *,
    title_text: str = "",
    previous_dialog_ids: set[str] | None = None,
):
    expected_title = _clean_text(title_text)
    prior_ids = previous_dialog_ids or set()

    def find_dialog(current):
        _site.probe(current, "civilpower.find_dialog.1")
        candidates = current.find_elements(By.CSS_SELECTOR, ".jqx-window, [role='dialog']")
        visible = [candidate for candidate in candidates if candidate.is_displayed()]
        if prior_ids:
            newly_opened = [candidate for candidate in visible if _dialog_identity(candidate) not in prior_ids]
            if not newly_opened:
                return False
            visible = newly_opened
        if expected_title:
            titled = [candidate for candidate in visible if _dialog_has_title(candidate, expected_title)]
            if expected_title == "案件選取":
                return titled[0] if len(titled) == 1 else False
            return titled[-1] if titled else False
        return visible[-1] if visible else False

    _site.probe(wait, "civilpower._visible_dialog.1")
    return wait.until(find_dialog)


def _visible_dialog_ids(driver) -> set[str]:
    try:
        _site.probe(driver, "civilpower._visible_dialog_ids.1")
        candidates = list(driver.find_elements(By.CSS_SELECTOR, ".jqx-window, [role='dialog']"))
    except Exception:
        return set()
    dialog_ids: set[str] = set()
    for candidate in candidates:
        try:
            if candidate.is_displayed():
                dialog_id = _dialog_identity(candidate)
                if dialog_id:
                    dialog_ids.add(dialog_id)
        except Exception:
            continue
    return dialog_ids


def _dialog_identity(dialog) -> str:
    try:
        return _clean_text(str(getattr(dialog, "id", "") or ""))
    except Exception:
        return ""


def _dialog_has_title(dialog, expected_title: str) -> bool:
    try:
        _site.probe(dialog, "civilpower._dialog_has_title.1")
        headers = dialog.find_elements(By.CSS_SELECTOR, ".jqx-window-header, .modal-title, [role='heading']")
    except Exception:
        return False
    for header in headers:
        try:
            if expected_title in _clean_text(header.text):
                return True
        except Exception:
            continue
    if expected_title == "案件選取" and not headers:
        try:
            return dialog.text.strip().splitlines()[:1] == [expected_title]
        except StaleElementReferenceException:
            return False
    return False


def _wait_for_io_person_dialog_row(driver, wait: WebDriverWait, tokens: list[str]):
    def find_row(current):
        _site.probe(current, "civilpower.find_row.1", ('jqxSltWindow',))
        dialogs = [
            dialog
            for dialog in current.find_elements(By.CSS_SELECTOR, "#jqxSltWindow")
            if dialog.is_displayed()
        ]
        if not dialogs:
            return False
        dialog = dialogs[-1]
        rows = _find_paginated_table_rows(dialog, wait, tokens)
        if len(rows) > 1:
            raise RuntimeError("人員選取視窗找到多筆符合條件的紀錄，無法安全選取：" + "、".join(tokens))
        if not rows:
            return False
        return dialog, rows[0]

    _site.probe(wait, "civilpower._wait_for_io_person_dialog_row.1")
    return wait.until(find_row)


def _wait_for_io_person_value(driver, wait: WebDriverWait, member_name: str) -> None:
    _site.probe(wait, "civilpower._wait_for_io_person_value.1", ('txt_AddVolFMan',))
    wait.until(lambda current: member_name in _control_value(current, "#txt_AddVolFMan"))


def _select_dialog_row(driver, wait: WebDriverWait, dialog, required_tokens: list[str]) -> None:
    row = _wait_for_dialog_row(wait, dialog, required_tokens)
    _click_dialog_row(driver, row)


def _wait_for_dialog_row(wait: WebDriverWait, dialog, required_tokens: list[str]):
    def find_row(_current):
        rows = _find_paginated_table_rows(dialog, wait, required_tokens)
        if len(rows) > 1:
            raise _AmbiguousSelectionError("選取視窗找到多筆符合條件的紀錄，無法安全選取：" + "、".join(required_tokens))
        return rows[0] if rows else False

    try:
        _site.probe(wait, "civilpower._wait_for_dialog_row.1")
        row = wait.until(find_row)
    except TimeoutException as exc:
        raise RuntimeError(
            f"選取視窗在 {DEFAULT_WAIT_SECONDS} 秒內找不到符合條件的紀錄：" + "、".join(required_tokens)
        ) from exc
    return row


def _click_dialog_row_action(driver, row, action_text: str) -> bool:
    expected_text = _clean_text(action_text).replace(" ", "")
    try:
        _site.probe(row, "civilpower._click_dialog_row_action.1")
        candidates = row.find_elements(
            By.CSS_SELECTOR,
            "input[type='button'], input[type='submit'], button, a, [role='button'], .jqx-button",
        )
    except (NoSuchElementException, StaleElementReferenceException):
        return False
    for candidate in candidates:
        try:
            candidate_texts = [
                str(candidate.get_attribute(attribute) or "")
                for attribute in ("value", "title", "aria-label", "innerText", "textContent")
            ]
            candidate_texts.append(str(candidate.text or ""))
            selectable = candidate.is_displayed() and candidate.is_enabled()
        except Exception:
            continue
        if not selectable or not any(
            _clean_text(candidate_text).replace(" ", "") == expected_text
            for candidate_text in candidate_texts
        ):
            continue
        try:
            candidate.click()
        except Exception:
            try:
                _site.probe(driver, "civilpower._click_dialog_row_action.2", target=candidate)
                clicked = driver.execute_script("arguments[0].click(); return true;", candidate)
            except Exception as exc:
                raise RuntimeError(f"選取視窗的「{action_text}」按鈕無法點選。") from exc
            if not clicked:
                raise RuntimeError(f"選取視窗的「{action_text}」按鈕無法點選。")
        return True
    return False


def _click_dialog_row(driver, row) -> None:
    _site.probe(row, "civilpower._click_dialog_row.1")
    controls = row.find_elements(By.CSS_SELECTOR, "input[type='checkbox'], input[type='radio'], button, input[type='button']")
    for control in controls:
        try:
            if control.is_displayed() and control.is_enabled():
                control.click()
                return
        except Exception:
            continue
    try:
        row.click()
        return
    except Exception:
        pass
    try:
        _site.probe(driver, "civilpower._click_dialog_row.2")
        dispatched = driver.execute_script(
            """
            const row = arguments[0];
            const cells = Array.from(row.querySelectorAll("[role='gridcell'], .jqx-grid-cell"));
            const target = cells.find((cell) => cell.getClientRects().length) || row;
            if (!target || !target.isConnected) return false;
            target.scrollIntoView({block: 'center', inline: 'nearest'});
            for (const type of ['mousedown', 'mouseup', 'click']) {
              target.dispatchEvent(new MouseEvent(type, {
                bubbles: true,
                cancelable: true,
                view: window,
                button: 0,
                buttons: type === 'mousedown' ? 1 : 0,
              }));
            }
            return true;
            """,
            row,
        )
        if dispatched:
            return
    except Exception as exc:
        raise RuntimeError("選取視窗的符合紀錄無法選取。") from exc
    raise RuntimeError("選取視窗的符合紀錄無法選取。")


def _confirm_dialog(driver, wait: WebDriverWait, dialog) -> None:
    if _is_stale(dialog) or not dialog.is_displayed():
        return
    _site.probe(driver, "civilpower._confirm_dialog.1")
    candidates = driver.find_elements(
        By.CSS_SELECTOR,
        "input[type='button'], input[type='submit'], button, a, [role='button'], .jqx-button",
    )
    for candidate in candidates:
        try:
            text = _clean_text(
                " ".join(
                    str(candidate.get_attribute(attribute) or "")
                    for attribute in ("value", "title", "aria-label")
                )
                + " "
                + str(candidate.text or "")
            )
            selectable = candidate.is_displayed() and candidate.is_enabled()
        except Exception:
            continue
        if selectable and "確認選取" in text.replace(" ", ""):
            try:
                candidate.click()
            except Exception:
                try:
                    _site.probe(driver, "civilpower._confirm_dialog.2", target=candidate)
                    clicked = driver.execute_script("arguments[0].click(); return true;", candidate)
                except Exception as exc:
                    raise RuntimeError("選取視窗的確認按鈕無法點選。") from exc
                if not clicked:
                    raise RuntimeError("選取視窗的確認按鈕無法點選。")
            _wait_for_dialog_close(wait, dialog)
            return
    raise RuntimeError("選取視窗找不到「確認選取」按鈕。")


def _wait_for_dialog_close(wait: WebDriverWait, dialog) -> None:
    _site.probe(wait, "civilpower._wait_for_dialog_close.1")
    wait.until(lambda _current: _is_stale(dialog) or not dialog.is_displayed())


def _civilpower_save_reply_is_success(message: str) -> bool:
    negatives = ("失敗", "錯誤", "無法", "尚未", "未成功", "未新增", "未儲存", "未編輯", "未存檔", "未完成", "不能", "不可", "不允許")
    return any(marker in message for marker in _SAVE_SUCCESS_MARKERS) and not any(token in message for token in negatives)


def _check_civilpower_save_reply(driver) -> bool:
    native_success = False
    try:
        alert = driver.switch_to.alert
        message = alert.text
        if isinstance(message, str):
            if not _civilpower_save_reply_is_success(message):
                raise _CivilpowerSaveRejected("民力網站未接受儲存：" + _clean_text(message))
            alert.accept()
            native_success = True
    except (NoAlertPresentException, AttributeError):
        pass
    _site.probe(driver, "civilpower._check_civilpower_save_reply.1")
    for popup in driver.find_elements(By.CSS_SELECTOR, ".swal2-popup, .sweet-alert, [role='alertdialog']"):
        if popup.is_displayed():
            message = _clean_text(popup.text)
            if message and not _civilpower_save_reply_is_success(message):
                raise _CivilpowerSaveRejected("民力網站未接受儲存：" + message)
    return native_success or _visible_save_success_dialog(driver) is not None


def _wait_after_save(driver, wait: WebDriverWait, modal_selector: str) -> None:
    try:
        _site.probe(wait, "civilpower._wait_after_save.1")
        wait.until(lambda current: _check_civilpower_save_reply(current) or not _element_displayed(current, modal_selector))
    except TimeoutException as exc:
        if not _check_civilpower_save_reply(driver):
            _site.probe(driver, "civilpower._wait_after_save.2")
            body_text = _clean_text(driver.find_element(By.TAG_NAME, "body").text)
            if any(token in body_text for token in ("失敗", "錯誤", "請輸入", "必填", "無法", "尚未", "未位於")):
                raise _CivilpowerSaveRejected("民力網站未接受儲存：" + body_text[-300:]) from exc
            raise _CivilpowerSaveReplyTimeout("儲存視窗未關閉且無成功回覆，尚未確認網站接受資料；未繼續送出。") from exc
    _dismiss_save_success_dialog(driver, wait)
    if _element_displayed(driver, modal_selector):
        try:
            _site.probe(wait, "civilpower._wait_after_save.3")
            wait.until(lambda current: not _element_displayed(current, modal_selector))
        except TimeoutException as exc:
            raise _CivilpowerSaveReplyTimeout("成功提示關閉後儲存視窗仍未關閉，尚未確認完成。") from exc


def _dismiss_save_success_dialog(driver, wait: WebDriverWait) -> None:
    dialog = _visible_save_success_dialog(driver)
    if dialog is None:
        try:
            short_wait = WebDriverWait(driver, min(3, DEFAULT_WAIT_SECONDS))
            _site.probe(short_wait, "civilpower._dismiss_save_success_dialog.1")
            dialog = short_wait.until(lambda current: _visible_save_success_dialog(current) or False)
        except TimeoutException:
            return
    try:
        clicked = _click_dialog_row_action(driver, dialog, "確定")
    except RuntimeError as exc:
        raise RuntimeError("民力系統新增成功提示的「確定」按鈕無法點選。") from exc
    if not clicked:
        raise RuntimeError("民力系統顯示新增成功，但找不到「確定」按鈕。")
    _wait_for_dialog_close(wait, dialog)


def _visible_save_success_dialog(driver):
    _site.probe(driver, "civilpower._visible_save_success_dialog.1")
    candidates = driver.find_elements(By.CSS_SELECTOR, ".swal2-popup, .sweet-alert, [role='dialog']")
    for candidate in candidates:
        try:
            text = _clean_text(candidate.text)
            if candidate.is_displayed() and _civilpower_save_reply_is_success(text):
                return candidate
        except Exception:
            continue
    return None


def _pagination_links(root, direction: str) -> list[object]:
    finder = getattr(root, "find_elements", None)
    if not callable(finder):
        return []
    links = finder(By.CSS_SELECTOR, f".pagination li:not(.disabled) a[rel='{direction}']")
    return [link for link in links if link.is_displayed()] if isinstance(links, (list, tuple)) else []


def _pagination_signature(root) -> tuple:
    snapshot = _table_page_snapshot(root)
    if snapshot is not None:
        return tuple(row["text"] for row in snapshot["rows"]), tuple(snapshot["pages"])
    _site.probe(root, "civilpower._pagination_signature.1")
    pages = root.find_elements(By.CSS_SELECTOR, ".pagination .active")
    return tuple(row.text for row in _table_rows(root)), tuple(page.text for page in pages)


def _change_result_page(root, wait: WebDriverWait, direction: str) -> None:
    links = _pagination_links(root, direction)
    if len(links) != 1:
        raise _IncompleteQueryError("民力查詢翻頁按鈕無法唯一定位，已停止避免漏查或重複新增。")
    previous = _pagination_signature(root)
    links[0].click()

    def ready(driver):
        try:
            _site.probe(driver, "civilpower.ready.3")
            if driver.execute_script("return Boolean(window.jQuery && window.jQuery.active);") is True:
                return False
            return _pagination_signature(root) != previous
        except (NoSuchElementException, StaleElementReferenceException):
            return False

    try:
        _site.probe(wait, "civilpower._change_result_page.1")
        wait.until(ready)
    except TimeoutException as exc:
        raise _IncompleteQueryError("民力查詢翻頁後資料未完成更新，已停止避免漏查或重複新增。") from exc


def _find_paginated_table_rows(
    root, wait: WebDriverWait, required_tokens: list[str], *, row_filter=None,
    alternative_tokens: list[list[str]] | None = None,
) -> list[object]:
    candidates = [required_tokens, *(alternative_tokens or [])]

    def matching_rows():
        snapshot = _table_page_snapshot(root) if len(candidates) > 1 else None
        matches = []
        for tokens in candidates:
            rows = (
                [row["element"] for row in snapshot["rows"]
                 if all(_token_matches(row["text"], token) for token in tokens if token)]
                if snapshot is not None else _matching_table_rows(root, tokens)
            )
            matches.append([row for row in rows if row_filter(row)] if row_filter is not None else rows)
        return matches

    matches = matching_rows()
    if not _pagination_links(root, "next"):
        return next((rows for rows in matches if rows), [])
    matched_counts = [len(rows) for rows in matches]
    matched_pages = [0 if rows else None for rows in matches]
    page = 0
    signatures = [_pagination_signature(root)]
    seen = {signatures[0]}
    while _pagination_links(root, "next"):
        if page >= 99:
            raise _IncompleteQueryError("民力查詢超過 100 頁，請縮小日期範圍後重試；尚未確認紀錄不存在。")
        _change_result_page(root, wait, "next")
        page += 1
        signature = _pagination_signature(root)
        if signature in seen:
            raise _IncompleteQueryError("民力查詢翻頁重複回到已讀頁面，已停止避免漏查。")
        seen.add(signature)
        signatures.append(signature)
        matches = matching_rows()
        for index, rows in enumerate(matches):
            if rows:
                matched_counts[index] += len(rows)
                matched_pages[index] = page
        if len(candidates) == 1 and matched_counts[0] > 1:
            raise _AmbiguousSelectionError("民力查詢找到多筆符合條件的紀錄，無法安全選取：" + "、".join(required_tokens))
    chosen = next((index for index, count in enumerate(matched_counts) if count), 0)
    matched_count, matched_page = matched_counts[chosen], matched_pages[chosen]
    if matched_count > 1:
        raise _AmbiguousSelectionError("民力查詢找到多筆符合條件的紀錄，無法安全選取：" + "、".join(candidates[chosen]))
    # Selenium rows from earlier pages are stale. Return to the match and acquire it again.
    # A miss returns to the starting page so a different lookup criterion can scan all pages.
    target_page = matched_page if matched_page is not None else 0
    while page > target_page:
        _change_result_page(root, wait, "prev")
        page -= 1
        if _pagination_signature(root) != signatures[page]:
            raise _IncompleteQueryError("民力查詢翻頁期間資料已變動，請重新查詢；尚未確認紀錄不存在。")
    if not matched_count:
        return []
    rows = matching_rows()[chosen]
    if len(rows) != 1:
        raise _IncompleteQueryError("民力查詢返回符合頁面後資料已變動，請重新查詢；尚未確認紀錄不存在。")
    return rows


def _matching_table_rows(driver, required_tokens: list[str]) -> list[object]:
    matches: list[object] = []
    for _ in range(2):
        matches = []
        refreshed = False
        try:
            snapshot = _table_page_snapshot(driver)
            if snapshot is not None:
                return [row["element"] for row in snapshot["rows"]
                        if all(_token_matches(row["text"], token) for token in required_tokens if token)]
            table_rows = _table_rows(driver)
        except StaleElementReferenceException:
            continue
        for row in table_rows:
            try:
                row_text = _clean_text(row.text)
            except StaleElementReferenceException:
                refreshed = True
                continue
            if all(_token_matches(row_text, token) for token in required_tokens if token):
                matches.append(row)
        if not refreshed:
            return matches
    return matches


def _table_page_snapshot(root) -> dict | None:
    browser = root if callable(getattr(root, "execute_script", None)) else getattr(root, "parent", None)
    execute_script = getattr(browser, "execute_script", None)
    if not callable(execute_script):
        return None
    scope = None if browser is root else root
    try:
        snapshot = execute_script("""
            const root = arguments[0] || document;
            const visible = element => {
                if (!element.getClientRects().length) return false;
                for (let current = element; current; current = current.parentElement) {
                    const style = getComputedStyle(current);
                    if (style.display === 'none' || style.visibility === 'hidden'
                        || style.visibility === 'collapse' || Number(style.opacity) === 0) return false;
                }
                return true;
            };
            const rows = Array.from(root.querySelectorAll(
                "table tbody tr, table tr, [role='row'], .jqx-grid-row"
            )).map((element, index) => ({element, index, visible: visible(element),
                text: element.innerText || '',
                cells: Array.from(element.querySelectorAll("td, [role='gridcell'], .jqx-grid-cell"))
                    .map(cell => visible(cell) ? (cell.innerText || '') : '')
            })).filter(row => row.visible && row.cells.length);
            return {rows, pages: Array.from(root.querySelectorAll('.pagination .active'))
                .map(element => element.innerText || '')};
        """, scope)
    except StaleElementReferenceException:
        raise
    except (WebDriverException, TypeError, AttributeError):
        return None
    if not isinstance(snapshot, dict) or not isinstance(snapshot.get("rows"), list) or not isinstance(snapshot.get("pages"), list):
        return None
    if any(not isinstance(row, dict) or row.get("element") is None
           or not isinstance(row.get("text"), str) or row.get("visible") is not True
           for row in snapshot["rows"]):
        return None
    for row in snapshot["rows"]:
        row["text"] = _clean_text(row["text"])
    return snapshot


def _table_rows(driver) -> list[object]:
    snapshot = _table_page_snapshot(driver)
    if snapshot is not None:
        return [row["element"] for row in snapshot["rows"]]
    rows: list[object] = []
    selectors = "table tbody tr, table tr, [role='row'], .jqx-grid-row"
    seen_ids: set[str] = set()
    _site.probe(driver, "civilpower._table_rows.1")
    for row in driver.find_elements(By.CSS_SELECTOR, selectors):
        try:
            row_id = str(getattr(row, "id", "") or "")
            if row_id and row_id in seen_ids:
                continue
            if row_id:
                seen_ids.add(row_id)
            if row.is_displayed() and _row_cells(row):
                rows.append(row)
        except StaleElementReferenceException:
            raise
        except Exception:
            continue
    return rows


def _row_cells(row) -> list[object]:
    _site.probe(row, "civilpower._row_cells.1")
    return row.find_elements(By.CSS_SELECTOR, "td, [role='gridcell'], .jqx-grid-cell")


def _wait_for_rows(driver, wait: WebDriverWait) -> None:
    _site.probe(wait, "civilpower._wait_for_rows.1")
    wait.until(lambda current: bool(_table_rows(current)))


def _wait_for_io_form_dependencies(
    driver,
    wait: WebDriverWait,
    plan: CivilpowerTaskPlan,
) -> None:
    _wait_for_jqx_combobox_option(driver, wait, "#txt_AddServeUnit", plan.serve_unit)
    _site.probe(wait, "civilpower._wait_for_io_form_dependencies.1", ('btn_AddSltMan',))
    wait.until(EC.element_to_be_clickable((By.CSS_SELECTOR, "#btn_AddSltMan")))


def _wait_for_jqx_combobox_option(driver, wait: WebDriverWait, selector: str, text: str) -> None:
    _site.probe(wait, "civilpower._wait_for_jqx_combobox_option.1")
    wait.until(lambda current: _jqx_combobox_option_ready(current, selector, text))


def _jqx_combobox_option_ready(driver, selector: str, text: str) -> bool:
    try:
        _site.probe(driver, "civilpower._jqx_combobox_option_ready.1")
        element = driver.find_element(By.CSS_SELECTOR, selector)
    except NoSuchElementException:
        return False
    try:
        _site.probe(driver, "civilpower._jqx_combobox_option_ready.2")
        return bool(
            driver.execute_script(
                """
                const outer = arguments[0];
                const expected = arguments[1].replace(/\\s+/g, ' ').trim();
                const clean = (value) => String(value || '').replace(/\\s+/g, ' ').trim();
                if (!window.jQuery || !window.jQuery.fn || !window.jQuery.fn.jqxComboBox) return true;
                try {
                  const widget = window.jQuery(outer);
                  if (widget.jqxComboBox('disabled')) return false;
                  const items = widget.jqxComboBox('getItems') || [];
                  return items.some((item) => clean(item.label) === expected || clean(item.value) === expected);
                } catch (_) {
                  return false;
                }
                """,
                element,
                text,
            )
        )
    except StaleElementReferenceException:
        return False


def _select_jqx_combobox(driver, wait: WebDriverWait, selector: str, text: str) -> None:
    _wait_for_jqx_combobox_option(driver, wait, selector, text)
    def select_option(current) -> bool:
        try:
            _site.probe(current, "civilpower.select_option.1")
            element = current.find_element(By.CSS_SELECTOR, selector)
            _site.probe(current, "civilpower.select_option.2")
            return bool(
                current.execute_script(
                    """
                    const outer = arguments[0];
                    const expected = arguments[1].replace(/\\s+/g, ' ').trim();
                    const clean = (value) => String(value || '').replace(/\\s+/g, ' ').trim();
                    const input = outer.matches('input') ? outer : outer.querySelector('input');
                    if (window.jQuery && window.jQuery.fn && window.jQuery.fn.jqxComboBox) {
                      const widget = window.jQuery(outer);
                      try {
                        if (widget.jqxComboBox('disabled')) return false;
                        const items = widget.jqxComboBox('getItems') || [];
                        const item = items.find((candidate) => clean(candidate.label) === expected || clean(candidate.value) === expected);
                        if (!item) return false;
                        widget.jqxComboBox('selectItem', item);
                        widget.jqxComboBox('val', item.value);
                        if (input) input.dispatchEvent(new Event('change', {bubbles: true}));
                        return true;
                      } catch (_) {
                        return false;
                      }
                    }
                    if (input) {
                      input.focus();
                      input.value = expected;
                      input.dispatchEvent(new Event('input', {bubbles: true}));
                      input.dispatchEvent(new Event('change', {bubbles: true}));
                      input.blur();
                      return true;
                    }
                    return false;
                    """,
                    element,
                    text,
                )
            )
        except (NoSuchElementException, StaleElementReferenceException):
            return False

    _site.probe(wait, "civilpower._select_jqx_combobox.1")
    wait.until(select_option)
    _site.probe(wait, "civilpower._select_jqx_combobox.2")
    wait.until(lambda current: _token_matches(_control_value(current, selector), text))


def _wait_for_io_record_form_values(
    driver,
    wait: WebDriverWait,
    plan: CivilpowerTaskPlan,
    status: str,
) -> None:
    expected_values = {
        "#txt_AddLogDate": plan.out_date if status == OUT_STATUS else plan.in_date,
        "#txt_AddLogHour": plan.out_time[:2] if status == OUT_STATUS else plan.in_time[:2],
        "#txt_AddLogMin": plan.out_time[2:] if status == OUT_STATUS else plan.in_time[2:],
        "#txt_AddUnit": plan.home_unit,
        "#txt_AddServeUnit": plan.serve_unit,
        "#txt_AddReason": plan.out_reason if status == OUT_STATUS else plan.in_reason,
    }
    for selector, expected_value in expected_values.items():
        _site.probe(wait, "civilpower._wait_for_io_record_form_values.1")
        wait.until(
            lambda current, selector=selector, expected_value=expected_value: _same_value(
                _control_value(current, selector),
                expected_value,
            )
        )
    _site.probe(wait, "civilpower._wait_for_io_record_form_values.2", ('txt_AddVolFMan',))
    wait.until(lambda current: plan.member_name in _control_value(current, "#txt_AddVolFMan"))
    _site.probe(wait, "civilpower._wait_for_io_record_form_values.3", ('ddl_AddIO',))
    wait.until(lambda current: _selected_option_text(current, "#ddl_AddIO") == status)


def _wait_for_io_edit_form_values(
    driver,
    wait: WebDriverWait,
    plan: CivilpowerTaskPlan,
) -> None:
    expected_values = {
        "#txt_EditLogDate": plan.in_date,
        "#txt_EditLogHour": plan.in_time[:2],
        "#txt_EditLogMin": plan.in_time[2:],
        "#txt_EditReason": plan.in_reason,
    }
    for selector, expected_value in expected_values.items():
        _site.probe(wait, "civilpower._wait_for_io_edit_form_values.1")
        wait.until(
            lambda current, selector=selector, expected_value=expected_value: _same_value(
                _control_value(current, selector),
                expected_value,
            )
        )
    _site.probe(wait, "civilpower._wait_for_io_edit_form_values.2", ('txt_EditVolFMan',))
    wait.until(lambda current: plan.member_name in _control_value(current, "#txt_EditVolFMan"))
    _site.probe(wait, "civilpower._wait_for_io_edit_form_values.3", ('ddl_EditIO',))
    wait.until(lambda current: _selected_option_text(current, "#ddl_EditIO") == IN_STATUS)


def _selected_option_text(driver, selector: str) -> str:
    try:
        _site.probe(driver, "civilpower._selected_option_text.1")
        return _clean_text(Select(driver.find_element(By.CSS_SELECTOR, selector)).first_selected_option.text)
    except NoSuchElementException:
        return ""


def _select_option_containing(
    wait: WebDriverWait, selector: str, text: str, *, clear_others: bool = False,
    wait_for_options: bool = False,
) -> None:
    locator = (By.CSS_SELECTOR, selector)

    def select_matching(element) -> bool:
        select = Select(element)
        if clear_others and select.is_multiple:
            select.deselect_all()
        matches = [option for option in select.options if _token_matches(_clean_text(option.text), text)]
        if len(matches) != 1:
            return False
        select.select_by_visible_text(matches[0].text)
        return True

    detail = f"下拉選單找不到唯一選項：{selector}={text}"
    if wait_for_options:
        def ready(driver):
            try:
                _site.probe(driver, "civilpower.ready.4")
                return select_matching(driver.find_element(*locator))
            except StaleElementReferenceException:
                return False

        try:
            _site.probe(wait, "civilpower._select_option_containing.1")
            wait.until(ready)
        except TimeoutException as exc:
            raise RuntimeError(detail) from exc
    elif not select_matching(wait.until(EC.presence_of_element_located(locator))):
        raise RuntimeError(detail)


def _select_option_containing_if_present(driver, wait: WebDriverWait, selector: str, text: str) -> None:
    _site.probe(driver, "civilpower._select_option_containing_if_present.1")
    if driver.find_elements(By.CSS_SELECTOR, selector):
        _select_option_containing(wait, selector, text)


def _set_input(wait: WebDriverWait, selector: str, value: str, *, before_input=None) -> None:
    _site.probe(wait, "civilpower._set_input.1")
    element = wait.until(EC.element_to_be_clickable((By.CSS_SELECTOR, selector)))
    if before_input is not None:
        before_input()
    element.clear()
    element.send_keys(value)
    element.send_keys("\t")


def _set_if_present(driver, wait: WebDriverWait, selector: str, value: str) -> None:
    _site.probe(driver, "civilpower._set_if_present.1")
    if driver.find_elements(By.CSS_SELECTOR, selector):
        _set_input(wait, selector, value)


def _click(wait: WebDriverWait, selector: str, *, before_click=None) -> None:
    _site.probe(wait, "civilpower._click.1")
    button = wait.until(EC.element_to_be_clickable((By.CSS_SELECTOR, selector)))
    if before_click is not None:
        before_click()
    button.click()


def _click_if_present(driver, wait: WebDriverWait, selector: str) -> None:
    _site.probe(driver, "civilpower._click_if_present.1")
    if driver.find_elements(By.CSS_SELECTOR, selector):
        _click(wait, selector)


def _wait_visible(wait: WebDriverWait, selector: str):
    _site.probe(wait, "civilpower._wait_visible.1")
    return wait.until(EC.visibility_of_element_located((By.CSS_SELECTOR, selector)))


def _control_value(driver, selector: str) -> str:
    try:
        _site.probe(driver, "civilpower._control_value.1")
        element = driver.find_element(By.CSS_SELECTOR, selector)
    except NoSuchElementException:
        return ""
    value = element.get_attribute("value")
    if value:
        return _clean_text(value)
    if selector.startswith("#txt_"):
        nested = element.find_elements(By.CSS_SELECTOR, "input")
        if nested:
            return _clean_text(nested[0].get_attribute("value"))
    return _clean_text(element.text)


def _element_displayed(driver, selector: str) -> bool:
    _site.probe(driver, "civilpower._element_displayed.1")
    elements = driver.find_elements(By.CSS_SELECTOR, selector)
    return any(element.is_displayed() for element in elements)


def _same_value(actual: str, expected: str) -> bool:
    actual_date = _date_parts(actual)
    expected_date = _date_parts(expected)
    if actual_date is not None and expected_date is not None:
        return actual_date == expected_date
    clean_actual = _clean_text(actual)
    clean_expected = _clean_text(expected)
    if clean_actual.isdigit() and clean_expected.isdigit():
        return int(clean_actual) == int(clean_expected)
    return clean_actual == clean_expected


def _same_minute(actual: str, expected: str) -> bool:
    try:
        actual_minute = int(_clean_text(actual))
        expected_minute = int(_clean_text(expected))
    except ValueError:
        return False
    return 0 <= actual_minute < 60 and actual_minute == expected_minute


def _date_parts(value: object) -> tuple[int, int, int] | None:
    match = re.fullmatch(r"(\d{1,4})\D+(\d{1,2})\D+(\d{1,2})", _clean_text(value))
    if match is None:
        return None
    year, month, day = map(int, match.groups())
    if year == 0:
        return None
    # List rows use ROC years; query controls and imported fields use Gregorian years.
    if len(match.group(1)) < 4:
        year += 1911
    try:
        parsed = datetime(year, month, day)
    except ValueError:
        return None
    return parsed.year, parsed.month, parsed.day


def _datetime_parts(match) -> tuple[int, int, int, int, int] | None:
    parts = _date_parts("/".join(match.groups()[:3]))
    meridiem = match.group(4) or ""
    hour, minute = map(int, match.groups()[4:])
    if meridiem:
        if not 1 <= hour <= 12:
            return None
        if meridiem == "上午":
            hour = 0 if hour == 12 else hour
        else:
            hour = 12 if hour == 12 else hour + 12
    if parts is None or not (0 <= hour < 24 and 0 <= minute < 60):
        return None
    return (*parts, hour, minute)


def _normalized_civilpower_date(value: object, selector: str) -> str:
    parts = _date_parts(value)
    if parts is None:
        raise RuntimeError(f"案件代入後未帶入有效日期：{selector}={_clean_text(value) or '空白'}")
    year, month, day = parts
    return f"{year:04d}/{month:02d}/{day:02d}"


def _token_matches(text: str, token: str) -> bool:
    actual = _clean_text(text)
    expected = _clean_text(token)
    if not expected:
        return True
    expected_datetime = _DATETIME_PATTERN.fullmatch(expected)
    if expected_datetime:
        parts = _datetime_parts(expected_datetime)
        return parts is not None and any(
            _datetime_parts(match) == parts for match in _DATETIME_PATTERN.finditer(actual)
        )
    expected_date = _date_parts(expected)
    if expected_date:
        return any(_date_parts(match.group()) == expected_date for match in _DATE_PATTERN.finditer(actual))
    if _valid_hhmm(expected):
        times = re.findall(r"(?<![\d:/])([01]?\d|2[0-3])[:：]([0-5]?\d)(?!\d)", actual)
        return any(_time_from_parts(hour, minute) == expected for hour, minute in times) or expected in actual.split()
    if expected.isdigit():
        return re.search(r"(?<!\d)" + re.escape(expected) + r"(?!\d)", actual) is not None
    return expected in actual


def _datetime_token(date_text: str, hhmm: str) -> str:
    return f"{date_text} {hhmm[:2]}:{hhmm[2:]}"


def _time_from_parts(hour: str, minute: str) -> str:
    hour, minute = _clean_text(hour), _clean_text(minute)
    if not re.fullmatch(r"\d{1,2}", hour) or not re.fullmatch(r"\d{1,2}", minute):
        return ""
    if int(hour) > 23 or int(minute) > 59:
        return ""
    return f"{int(hour):02d}{int(minute):02d}"


def _valid_hhmm(value: str) -> bool:
    return bool(re.fullmatch(r"([01]\d|2[0-3])[0-5]\d", value))


def _clean_text(value: object) -> str:
    return " ".join(str(value or "").split())


def _raise_if_cancelled(cancel_check: Callable[[], None] | None) -> None:
    if cancel_check is not None:
        cancel_check()


def _report_progress(progress: Callable[[str], None] | None, stage: str) -> None:
    if progress is not None:
        progress(stage)


def _task_checkpoint_path(artifacts_dir: Path, task_id: str) -> Path:
    safe_task_id = re.sub(r"[^\w.-]+", "_", task_id).strip("._") or "unknown_task"
    return Path(artifacts_dir) / "civilpower" / "tasks" / f"{safe_task_id}.json"


def _plan_fingerprint(plan: CivilpowerTaskPlan) -> str:
    raw = json.dumps(asdict(plan), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _load_task_checkpoint(artifacts_dir: Path, plan: CivilpowerTaskPlan) -> dict[str, object]:
    path = _task_checkpoint_path(artifacts_dir, plan.task_id)
    fingerprint = _plan_fingerprint(plan)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        payload = {}
    if not isinstance(payload, dict) or payload.get("fingerprint") != fingerprint:
        return {"fingerprint": fingerprint, "created_at": datetime.now().isoformat(timespec="seconds")}
    return payload


def _save_task_checkpoint(artifacts_dir: Path, plan: CivilpowerTaskPlan, checkpoint: dict[str, object]) -> None:
    checkpoint["updated_at"] = datetime.now().isoformat(timespec="seconds")
    _write_json_atomic(_task_checkpoint_path(artifacts_dir, plan.task_id), checkpoint)


def _write_json_atomic(path: Path, payload: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    try:
        temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        temporary.replace(path)
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


def _is_stale(element) -> bool:
    try:
        _ = element.is_displayed()
        return False
    except Exception:
        return True
