from __future__ import annotations

import re
import inspect
from dataclasses import is_dataclass, replace
from functools import wraps
from typing import Any

from .adapters import SITE_DEFINITIONS, SiteAutomationResult
from .failure_evidence import browser_network_error_code
from .task_cancellation import TaskCancellationError


DIAGNOSTIC_FIELDS = ("failure_stage", "failure_reason", "next_action", "exception_type")
UNKNOWN_FAILURE_STAGE = ""
BROWSER_STAGE_CATEGORIES = frozenset({
    "network_connection", "certificate_error", "web_renderer_timeout", "web_page_timeout", "renderer_timeout_unverified",
})

CIVIL_RETRY = "已停止。手動單獨重跑民力時會先回查正式紀錄，僅補齊缺少的步驟。"
CIVIL_VERIFY = "已停止。手動回查民力前請保留原送出紀錄，未確認前不重送。"
CIVIL_WAIT_DUTY = "已停止。請先核對第一站協勤人員，確認後再手動執行民力。"
CIVIL_DEPENDENCY = "民力系統需先完成第一站消防勤務工作紀錄，尚未開始登打。"

CIVILPOWER_STAGE_LABELS = {
    "chrome": "啟動 Chrome",
    "login": "登入內部入口網",
    "roster": "查詢義消名冊",
    "case_window_query": "查詢正式案件派遣與返隊時間",
    "io_reconcile": "核對本案完整出入時段",
    "requery_after_reply": "網站回覆後重新核對既有紀錄",
    "io_query": "查詢既有出／入登記",
    "io_add": "開啟出／入新增表單",
    "io_unit": "等待所屬單位重整",
    "io_person": "選取義消人員",
    "io_save_verify": "儲存並回查出／入登記",
    "io_save": "送出出／入登記",
    "io_verify": "回查出／入登記",
    "in_time_query": "查詢錯誤入時間",
    "in_edit": "按修改入登記",
    "in_edit_save": "儲存修改入時間",
    "in_edit_verify": "修改後回查入登記",
    "work_log_query": "查詢既有工作紀錄",
    "work_log_add": "開啟工作紀錄簿新增表單",
    "work_log_out_record": "選取救護出勤登記",
    "case_import": "案件代入",
    "case_verify": "驗證案件代入",
    "work_log_save": "儲存工作紀錄",
    "work_log_verify": "工作紀錄回查",
}
CIVILPOWER_STAGES = tuple(CIVILPOWER_STAGE_LABELS.values())
CIVILPOWER_STAGE_GROUPS = (
    (
        "登入與出／入登記",
        tuple(
            CIVILPOWER_STAGE_LABELS[key]
            for key in ("chrome", "login", "roster", "case_window_query", "io_reconcile", "requery_after_reply", "io_query", "io_add", "io_unit", "io_person", "io_save_verify", "io_save", "io_verify")
        ),
    ),
    (
        "返隊時間檢核",
        tuple(
            CIVILPOWER_STAGE_LABELS[key]
            for key in ("in_time_query", "in_edit", "in_edit_save", "in_edit_verify")
        ),
    ),
    (
        "工作紀錄",
        tuple(
            CIVILPOWER_STAGE_LABELS[key]
            for key in (
                "work_log_query",
                "work_log_add",
                "work_log_out_record",
                "case_import",
                "case_verify",
                "work_log_save",
                "work_log_verify",
            )
        ),
    ),
)

SITE_STAGE_DEFINITIONS = {
    "duty_work_log": [
        "啟動 Chrome",
        "登入勤務系統",
        "查詢既有工作紀錄",
        "核對既有工作紀錄",
        "新增工作紀錄",
        "由案件帶入",
        "查詢案件",
        "選取案件",
        "填寫勤務資料",
        "儲存",
        "確認勤務紀錄",
    ],
    "vehicle_mileage": [
        "啟動 Chrome",
        "登入 PPE",
        "開啟車輛里程",
        "選取車輛",
        "核對前後里程",
        "填寫返隊時間與里程",
        "儲存",
        "確認里程紀錄",
    ],
    "fuel_record": [
        "啟動 Chrome",
        "登入 PPE",
        "開啟登打油耗",
        "選取月份",
        "選取車輛",
        "填寫加油紀錄",
        "儲存",
        "確認加油紀錄",
    ],
    "consumables": [
        "啟動 Chrome",
        "登入一站通",
        "開啟耗材紀錄",
        "查詢案件",
        "選取患者頁",
        "填寫耗材品項",
        "儲存",
        "回查耗材紀錄",
    ],
    "disinfection": [
        "啟動 Chrome",
        "登入消毒系統",
        "查詢案件",
        "開啟消毒紀錄",
        "填寫消毒項目",
        "儲存",
        "確認消毒紀錄",
    ],
    "volunteer_assist": list(CIVILPOWER_STAGES),
}

SITE_STAGE_GROUPS = {
    "duty_work_log": (
        (
            "登入與案件",
            ("啟動 Chrome", "登入勤務系統", "查詢既有工作紀錄", "核對既有工作紀錄", "新增工作紀錄", "由案件帶入", "查詢案件", "選取案件"),
        ),
        ("填寫勤務", ("填寫勤務資料",)),
        ("儲存確認", ("儲存", "確認勤務紀錄")),
    ),
    "vehicle_mileage": (
        (
            "登入與車輛",
            ("啟動 Chrome", "登入 PPE", "開啟車輛里程", "選取車輛"),
        ),
        ("填寫里程", ("核對前後里程", "填寫返隊時間與里程")),
        ("儲存確認", ("儲存", "確認里程紀錄")),
    ),
    "fuel_record": (
        (
            "登入與車輛",
            ("啟動 Chrome", "登入 PPE", "開啟登打油耗", "選取月份", "選取車輛"),
        ),
        ("填寫加油", ("填寫加油紀錄",)),
        ("儲存確認", ("儲存", "確認加油紀錄")),
    ),
    "consumables": (
        (
            "登入與案件",
            ("啟動 Chrome", "登入一站通", "開啟耗材紀錄", "查詢案件", "選取患者頁"),
        ),
        ("填寫耗材", ("填寫耗材品項",)),
        ("儲存回查", ("儲存", "回查耗材紀錄")),
    ),
    "disinfection": (
        (
            "登入與案件",
            ("啟動 Chrome", "登入消毒系統", "查詢案件", "開啟消毒紀錄"),
        ),
        ("填寫消毒", ("填寫消毒項目",)),
        ("儲存確認", ("儲存", "確認消毒紀錄")),
    ),
    "volunteer_assist": CIVILPOWER_STAGE_GROUPS,
}

SITE_SHORT_NAMES = {
    "duty_work_log": "工作",
    "vehicle_mileage": "里程",
    "fuel_record": "加油",
    "consumables": "耗材",
    "disinfection": "消毒",
    "volunteer_assist": "民力系統",
}

SITE_STATUS_STAGE = {
    "needs_duty_login": "登入勤務系統",
    "duty_login_failed": "登入勤務系統",
    "case_picker_opened": "由案件帶入",
    "duty_case_not_found": "由案件帶入",
    "duty_case_choose_failed": "選取案件",
    "duty_work_log_prefill_partial": "填寫勤務資料",
    "duty_work_log_prefilled": "儲存",
    "duty_work_log_save_failed": "儲存",
    "vehicle_mileage_prefilled": "儲存",
    "fuel_record_prefilled": "儲存",
    "manual_captcha_required": "登入一站通",
    "consumables_prefilled": "儲存",
    "disinfection_session_ready": "儲存",
    "volunteer_assist_waiting_dependency": CIVILPOWER_STAGE_LABELS["io_query"],
    "volunteer_assist_running": CIVILPOWER_STAGE_LABELS["login"],
    "volunteer_assist_roster_failed": CIVILPOWER_STAGE_LABELS["roster"],
    "volunteer_assist_io_failed": CIVILPOWER_STAGE_LABELS["io_query"],
    "volunteer_assist_case_failed": CIVILPOWER_STAGE_LABELS["case_import"],
    "volunteer_assist_verify_failed": CIVILPOWER_STAGE_LABELS["work_log_verify"],
    "local_pc_ready": "啟動 Chrome",
    "chrome_start_failed": "啟動 Chrome",
}

SITE_DEFAULT_FAILURE_STAGE = {
    "duty_work_log": "登入勤務系統",
    "vehicle_mileage": "開啟車輛里程",
    "fuel_record": "開啟登打油耗",
    "consumables": "開啟耗材紀錄",
    "disinfection": "查詢案件",
    "volunteer_assist": CIVILPOWER_STAGE_LABELS["login"],
}


def civilpower_stage_from_detail(detail: str) -> str:
    detail_text = " ".join(str(detail or "").split())
    matches = [(detail_text.rfind(stage), stage) for stage in CIVILPOWER_STAGES if stage in detail_text]
    startup_pattern = (
        r"(?:^|[。|])\s*(?:民力系統:\s*)?(?:公務電腦\s+worker\s+|本機快速\s*)民力系統\s*[：:]\s*"
        r"(準備登入民力運用管理系統)(?=$|\s*\|)"
    )
    matches.extend((match.start(1), CIVILPOWER_STAGE_LABELS["login"])
                   for match in re.finditer(startup_pattern, detail_text))
    return max(matches, key=lambda match: match[0])[1] if matches else ""


def _detail_without_login_audit(detail: str) -> str:
    """Remove the account-audit prefix before classifying the actual failure."""

    return re.sub(r"登入帳號\s*[：:][^。\n]*(?:。|\n|$)", "", str(detail or ""), count=1).strip()


def site_stage_from_detail(site_key: str, detail: str) -> str:
    """Extract a live stage only from our structured progress detail."""
    detail_text = " ".join(str(detail or "").split())
    if not detail_text or site_key == "volunteer_assist":
        return ""
    if "worker" not in detail_text.lower() and "本機快速" not in detail_text:
        return ""
    stages = SITE_STAGE_DEFINITIONS.get(site_key, ())
    matches = [(detail_text.rfind(stage), stage) for stage in stages if stage in detail_text]
    if site_key == "vehicle_mileage":
        for reported, canonical in (
            ("依案件時間查詢前後里程", "核對前後里程"),
            ("本案與後一筆里程已核對", "確認里程紀錄"),
        ):
            pattern = rf"(?:公務電腦\s+worker\s+車輛里程|本機快速\s*車輛里程)\s*[：:]\s*({re.escape(reported)})"
            matches.extend((match.start(1), canonical) for match in re.finditer(pattern, detail_text))
    elif site_key == "duty_work_log":
        retry_pattern = (
            r"(?:^|[。|])\s*(?:消防勤務工作紀錄:\s*)?(?:公務電腦\s+worker\s+|本機快速\s*)消防勤務工作紀錄\s*[：:]\s*"
            r"(既有工作紀錄查詢逾時，重新查詢一次（尚未新增）)(?=$|\s*\|)"
        )
        matches.extend((match.start(1), "查詢既有工作紀錄")
                       for match in re.finditer(retry_pattern, detail_text))
    return max(matches, key=lambda match: match[0])[1] if matches else ""


def diagnostic_payload(site_key: str, status: str, detail: str, exception: BaseException | None = None) -> dict[str, str]:
    status_text = str(status or "")
    detail_text = str(detail or "")
    if site_key == "volunteer_assist" and CIVIL_DEPENDENCY in detail_text:
        return dict(failure_stage="第一站工作紀錄前置檢查", failure_reason="第一站尚未確認完成，民力尚未登入。",
                    next_action="先核對第一站的協勤人員及工作紀錄，再續跑民力。", exception_type="DutyRecordRequired")
    category = _diagnostic_category(site_key, status_text, detail_text, exception)
    if not category:
        return {field: "" for field in DIAGNOSTIC_FIELDS}
    stage = _stage_for(site_key, status_text, detail_text, category)
    next_action = _next_action_for(site_key, category)
    if site_key == "duty_work_log" and status_text == "duty_work_log_failed" and category in {
        "duty_existing_verify", "duty_prequery",
    }:
        next_action = "重跑勤務站時將先自動查詢既有紀錄，避免重複新增。"
    if stage == "查詢既有工作紀錄" and category != "duty_prequery":
        next_action += " 恢復後先重新查詢同案件、同勤務項目及車輛，確認既有紀錄；未確認前不要新增或重複儲存。"
    return {
        "failure_stage": stage,
        "failure_reason": _reason_for(category, status_text, detail_text),
        "next_action": next_action,
        "exception_type": exception.__class__.__name__ if exception is not None else category,
    }


def merge_diagnostic_fields(site: dict[str, Any]) -> dict[str, str]:
    site_key = str(site.get("key") or "")
    status = str(site.get("status") or "")
    detail = str(site.get("detail") or "")
    computed = diagnostic_payload(site_key, status, detail)
    if computed["exception_type"] == "DutyRecordRequired" and site.get("next_action") != CIVIL_WAIT_DUTY:
        return computed
    prefer_computed = computed["exception_type"] in {
        "duty_prequery",
        "duty_existing_verify",
        "case_not_closed",
        "case_detail",
        "network_connection",
        "ppe_driver",
        "web_renderer_timeout",
        "web_page_timeout",
        "renderer_timeout_unverified",
        "chrome_unresponsive",
        "chromedriver_ended",
        "civilpower_io_verify",
        "civilpower_io_form_timeout",
        "civilpower_case_verify",
        "civilpower_selection",
        "civilpower_io_query",
        "civilpower_work_log_verify",
        "stale_element",
        "element_intercepted",
        "vehicle_not_found",
        "mileage_overlap",
        "mileage_existing_conflict",
        "mileage_sequence",
        "element_missing",
        "case_not_found",
        "consumables_query_not_ready",
        "consumables_patient_set_changed",
        "consumables_patient_list_unverified",
    }

    def value_for(field: str) -> str:
        if field == "next_action" and "自動續跑" in str(site.get(field) or ""):
            if "未確認" in site[field]:
                return CIVIL_VERIFY
            return CIVIL_WAIT_DUTY if "第一站" in site[field] else CIVIL_RETRY
        if site_key == "volunteer_assist" and field == "next_action" and site.get(field) in (
            CIVIL_RETRY, CIVIL_VERIFY, CIVIL_WAIT_DUTY,
        ):
            return str(site[field])
        if field == "failure_stage" and site.get(field) == "階段未判定":
            return str(computed[field])
        if (field == "failure_stage" and computed["exception_type"] in BROWSER_STAGE_CATEGORIES
                and computed["failure_stage"] == UNKNOWN_FAILURE_STAGE):
            reported = str(site.get(field) or "")
            if reported in SITE_STAGE_DEFINITIONS.get(site_key, ()) or reported == UNKNOWN_FAILURE_STAGE:
                return reported
        if prefer_computed:
            return str(computed[field])
        return str(site.get(field) or computed[field])

    merged = {
        field: value_for(field)
        for field in DIAGNOSTIC_FIELDS
    }
    return merged if merged["failure_reason"] else {field: "" for field in DIAGNOSTIC_FIELDS}


def execution_stage_from_detail(site_key: str, detail: str) -> str:
    stages = set(re.findall(r"\[execution_stage:" + re.escape(site_key) + r":([^\]\r\n]{1,100})\]", detail))
    return next(iter(stages)) if len(stages) == 1 else ""


def _with_execution_stage(site_key: str, stage: str, detail: str) -> str:
    detail = re.sub(r"\[execution_stage:" + re.escape(site_key) + r":[^\]\r\n]*\]", "", detail).rstrip()
    return f"{detail} [execution_stage:{site_key}:{stage}]"


def track_site_execution(site_key: str):
    """Retain the executing step locally even when a progress delivery fails."""
    def decorate(function):
        signature = inspect.signature(function)
        name = next(site.name for site in SITE_DEFINITIONS if site.key == site_key)

        @wraps(function)
        def tracked(*args, **kwargs):
            arguments = signature.bind(*args, **kwargs)
            callback = arguments.arguments.get("progress")
            current_stage = "檢查執行設定"

            def progress(stage):
                nonlocal current_stage
                current_stage = (civilpower_stage_from_detail(stage) if site_key == "volunteer_assist" else
                                 site_stage_from_detail(site_key, f"本機快速 {name}：{stage}")) or str(stage).strip() or current_stage
                if callback is not None:
                    callback(stage)

            arguments.arguments["progress"] = progress
            try:
                result = function(*arguments.args, **arguments.kwargs)
            except TaskCancellationError:
                raise
            except Exception as exc:
                exc._site_execution_key = site_key
                exc._site_execution_stage = current_stage
                raise
            status = str(getattr(result, "status", ""))
            if is_dataclass(result) and ("failed" in status or "error" in status):
                result = replace(result, detail=_with_execution_stage(site_key, current_stage, result.detail))
                if isinstance(result, SiteAutomationResult):
                    result = replace(result, failure_stage=current_stage)
            return result
        return tracked
    return decorate


def browser_failure_stage_from_events(
    site_key: str, status: str, detail: str, events: list, *, vehicle_key: str = "",
) -> str:
    diagnosis = diagnostic_payload(site_key, status, detail)
    if diagnosis["exception_type"] not in BROWSER_STAGE_CATEGORIES:
        return ""
    runtime_stage = execution_stage_from_detail(site_key, detail)
    if runtime_stage:
        return runtime_stage
    parse = (lambda text: civilpower_stage_from_detail(text)) if site_key == "volunteer_assist" else (
        lambda text: site_stage_from_detail(site_key, text))
    reported = parse(detail)
    if reported:
        return reported
    for event in reversed(events):
        if not isinstance(event, dict):
            continue
        event_status = str(event.get("status") or "")
        if event_status in {"queued_for_worker", "claimed_by_worker", "task_run_requested"}:
            break
        if not event_status.startswith(site_key + "_"):
            continue
        if str(event.get("vehicle_key") or "") != vehicle_key:
            continue
        if event_status == site_key + "_running":
            return parse(str(event.get("detail") or "")) or UNKNOWN_FAILURE_STAGE
        break
    return diagnosis["failure_stage"] or UNKNOWN_FAILURE_STAGE


def result_with_diagnostics(
    result: SiteAutomationResult,
    exception: BaseException | None = None,
) -> SiteAutomationResult:
    computed = diagnostic_payload(result.key, result.status, result.detail, exception)
    values = {
        field: str(getattr(result, field, "") or computed[field])
        for field in DIAGNOSTIC_FIELDS
    }
    runtime_stage = execution_stage_from_detail(result.key, result.detail)
    if runtime_stage:
        values["failure_stage"] = runtime_stage
    elif values["failure_stage"] == "階段未判定":
        values["failure_stage"] = computed["failure_stage"]
    if not is_dataclass(result):
        for field, value in values.items():
            setattr(result, field, value)
        return result
    return replace(result, **values)


def make_site_result(
    site_key: str,
    site_name: str,
    status: str,
    detail: str,
    exception: BaseException | None = None,
    *,
    vehicle_candidates: tuple[dict[str, str], ...] = (),
    reconciliation_vehicle_key: str = "",
) -> SiteAutomationResult:
    if getattr(exception, "_site_execution_key", "") == site_key:
        detail = _with_execution_stage(site_key, exception._site_execution_stage, detail)
    return result_with_diagnostics(
        SiteAutomationResult(
            site_key,
            site_name,
            status,
            detail,
            vehicle_candidates=vehicle_candidates,
            reconciliation_vehicle_key=reconciliation_vehicle_key,
        ),
        exception,
    )


def _diagnostic_category(
    site_key: str,
    status: str,
    detail: str,
    exception: BaseException | None,
) -> str:
    raw_detail = detail or ""
    analysis_detail = _detail_without_login_audit(raw_detail)
    text = f"{status} {analysis_detail}".lower()
    if "running" in status or status in {"not_started", "created", "desktop_fast_completed", "completed_by_user"}:
        return ""
    if status.endswith("_saved"):
        return ""
    if "vehicle_candidate" in status:
        return "vehicle_candidate"
    for ended_category in ("chromedriver_ended", "chrome_unresponsive"):
        if f"[browser_failure:{ended_category}]" in text:
            return ended_category
    if browser_network_error_code(analysis_detail).startswith("ERR_CERT_"):
        return "certificate_error"
    if browser_network_error_code(analysis_detail):
        return "network_connection"
    for browser_category in (
        "certificate_error",
        "network_connection",
        "web_renderer_timeout",
        "web_page_timeout",
        "chrome_unresponsive",
        "chromedriver_ended",
    ):
        if f"[browser_failure:{browser_category}]" in text:
            return browser_category
    if "invalid session id" in text or "session deleted" in text:
        return "chrome_unresponsive"
    if site_key == "duty_work_log" and ("勤務紀錄已存在" in analysis_detail or "既有勤務內容未吻合任務" in analysis_detail):
        return "duty_existing_verify"
    if site_key == "duty_work_log" and "勤務紀錄新增前無法確認" in analysis_detail:
        return "duty_prequery"
    if "waiting_confirmation" in status:
        return "waiting_confirmation"
    if "prefilled" in status or "ready" in status or "captcha" in status or "未按儲存" in raw_detail:
        return "waiting_confirmation"
    if "timed out receiving message from renderer" in text:
        return "renderer_timeout_unverified"
    if "err_connection_timed_out" in text:
        return "network_connection"
    if "stale element reference" in text or "staleelementreferenceexception" in text:
        return "stale_element"
    if (
        "element click intercepted" in text
        or "elementclickinterceptedexception" in text
        or "登打按鈕仍被載入畫面遮擋" in raw_detail
    ):
        return "element_intercepted"
    if _is_invalid_argument_oserror(exception, text):
        return "chrome_session"
    if (
        "devtoolsactiveport" in text
        or "session not created" in text
        or "chrome not reachable" in text
        or "chrome failed to start" in text
        or "disconnected: not connected to devtools" in text
    ):
        return "chrome_session"
    if "讀取任務狀態失敗" in raw_detail or "worker api" in text or "http 403" in text or "nas" in text:
        return "worker_api"
    if "fuel card not found" in text or "fuel register button not found" in text:
        return "vehicle_not_found"
    if "fuel period mismatch" in text:
        return "fuel_period"
    if (
        "missing fuel driver" in text
        or "missing vehicle mileage driver" in text
        or ("fuel_record" in status and "missing driver" in text)
    ):
        return "ppe_driver"
    if "同案多患者耗材分配／確認失敗" in analysis_detail:
        return "multi_patient_consumables"
    if site_key == "consumables":
        if "耗材正式重新查詢結果尚未就緒，停止整批填寫" in analysis_detail:
            return "consumables_query_not_ready"
        if "耗材同案患者清單於正式重新查詢後變動或尚未完整，停止整批填寫" in analysis_detail:
            return "consumables_patient_list_unverified"
        if "耗材同案患者清單於正式重新查詢後變動，停止整批填寫" in analysis_detail:
            return "consumables_patient_set_changed"
    if (
        "耗材列表找不到符合案件的內容列" in analysis_detail
        or "missing disinfection detail: query returned no data" in text
        or ("耗材儲存後讀回不一致" in analysis_detail and "actual=[]" in analysis_detail)
    ):
        return "case_not_closed"
    if site_key == "volunteer_assist" and (
        "案件代入失敗" in analysis_detail
        or "案件代入後未帶入有效案件" in analysis_detail
        or "案件代入後欄位不符" in analysis_detail
    ):
        return "civilpower_case_verify"
    if site_key == "volunteer_assist" and "選取視窗" in analysis_detail:
        return "civilpower_selection"
    if site_key == "volunteer_assist" and "出入登記簿查詢結果未完成更新" in analysis_detail:
        return "civilpower_io_query"
    if "出入登記簿" in analysis_detail and ("儲存後回查不到" in analysis_detail or "找到多筆相同" in analysis_detail):
        return "civilpower_io_verify"
    if site_key == "volunteer_assist" and (
        "服勤單位或人員連動" in analysis_detail
        or (
            "民力系統確認救護" in analysis_detail
            and "出入登記" in analysis_detail
            and "逾時" in analysis_detail
        )
    ):
        return "civilpower_io_form_timeout"
    if site_key == "volunteer_assist" and "工作紀錄簿儲存後回查不到" in analysis_detail:
        return "civilpower_work_log_verify"
    if (
        "耗材內容頁找不到符合車輛的紀錄" in analysis_detail
        or "找不到符合車輛的紀錄" in analysis_detail
        or "vehicle not found" in text
        or "找不到車輛" in analysis_detail
    ):
        return "vehicle_not_found"
    if (
        "case not found" in text
        or "找不到符合案件" in analysis_detail
        or "未在前 24 小時案件清單找到" in analysis_detail
        or "未在案件查詢區間" in analysis_detail
    ):
        return "case_not_found"
    if "missing disinfection detail" in text or "無法開啟消毒紀錄" in analysis_detail:
        return "case_detail"
    if site_key == "vehicle_mileage" and any(message in analysis_detail for message in (
        "PPE 里程倒退", "PPE 單趟行駛", "PPE 後一筆預計行駛", "PPE 里程未銜接",
        "PPE 行駛距離不符", "PPE 重查前後里程不一致",
        "本案結束里程小於前一筆結束里程",
        "本案結束里程超過後一筆結束里程",
        "本案與前一筆結束里程相差不可超過 300 公里",
    )):
        return "mileage_sequence"
    if site_key == "vehicle_mileage" and "既有用車時間重疊" in analysis_detail:
        return "mileage_overlap"
    if site_key == "vehicle_mileage" and "相同案件時間已有不同內容的里程紀錄" in analysis_detail:
        return "mileage_existing_conflict"
    if "captcha" in text or "驗證碼" in analysis_detail or "sso" in text or "login" in text or "登入" in analysis_detail or "帳密" in analysis_detail:
        return "login"
    if "query failed" in text or "查詢" in analysis_detail:
        return "query"
    if "missing" in text or "not found" in text or "找不到" in analysis_detail or "無法按" in analysis_detail:
        return "element_missing"
    if "不一致" in analysis_detail or "停止儲存" in analysis_detail or "驗證" in analysis_detail:
        return "validation"
    if "save" in text or "儲存" in analysis_detail or "確認" in analysis_detail:
        return "save"
    if "failed" in status or "error" in status or exception is not None:
        return "unknown"
    return ""


def _is_invalid_argument_oserror(exception: BaseException | None, text: str) -> bool:
    if isinstance(exception, OSError):
        if getattr(exception, "errno", None) == 22:
            return True
        if "invalid argument" in str(exception).lower():
            return True
    return "[errno 22]" in text and "invalid argument" in text


def _stage_for(site_key: str, status: str, detail: str, category: str) -> str:
    runtime_stage = execution_stage_from_detail(site_key, detail)
    if runtime_stage:
        return runtime_stage
    if site_key == "duty_work_log" and ("勤務紀錄已存在" in detail or "既有勤務內容未吻合任務" in detail):
        return "核對既有工作紀錄"
    if site_key == "duty_work_log" and "勤務紀錄新增前無法確認" in detail:
        return "查詢既有工作紀錄"
    if category == "civilpower_case_verify":
        return CIVILPOWER_STAGE_LABELS["case_verify"]
    if category == "civilpower_selection":
        return _civilpower_selection_stage(detail)
    if category == "civilpower_io_query":
        return CIVILPOWER_STAGE_LABELS["io_query"]
    if category == "civilpower_work_log_verify":
        return CIVILPOWER_STAGE_LABELS["work_log_verify"]
    if site_key == "volunteer_assist":
        reported_stage = civilpower_stage_from_detail(detail)
        if reported_stage:
            return reported_stage
    if status in SITE_STATUS_STAGE:
        stage = SITE_STATUS_STAGE[status]
        if site_key == "disinfection" and status == "manual_captcha_required":
            return "登入消毒系統"
        return stage
    if category in {"chrome_session", "chrome_unresponsive", "chromedriver_ended"}:
        return "啟動 Chrome"
    if category in {"network_connection", "certificate_error", "web_renderer_timeout", "web_page_timeout", "renderer_timeout_unverified"}:
        return site_stage_from_detail(site_key, detail) or UNKNOWN_FAILURE_STAGE
    if category == "worker_api":
        return "讀取任務"
    if category == "multi_patient_consumables":
        return "同案多患者耗材確認"
    if category == "vehicle_candidate":
        return "開啟耗材紀錄" if site_key == "consumables" else "開啟消毒紀錄"
    if category == "ppe_driver":
        return "填寫加油紀錄" if site_key == "fuel_record" else "填寫返隊時間與里程"
    if category == "civilpower_io_verify":
        return CIVILPOWER_STAGE_LABELS["io_save_verify"] if site_key == "volunteer_assist" else "儲存"
    if category == "civilpower_io_form_timeout":
        return CIVILPOWER_STAGE_LABELS["io_unit"] if site_key == "volunteer_assist" else "新增出入登記"
    if category == "login":
        return _login_stage(site_key)
    if category == "case_not_found":
        if site_key == "duty_work_log":
            return "由案件帶入"
        return CIVILPOWER_STAGE_LABELS["case_import"] if site_key == "volunteer_assist" else "查詢案件"
    if category == "case_not_closed":
        if site_key == "consumables":
            return "開啟耗材紀錄"
        if site_key == "disinfection":
            return "開啟消毒紀錄"
        return "查詢案件"
    if category == "case_detail":
        return "開啟消毒紀錄"
    if category == "vehicle_not_found":
        if site_key == "vehicle_mileage":
            return "選取車輛"
        if site_key == "consumables":
            return "選取患者頁"
        if site_key == "fuel_record":
            return SITE_DEFAULT_FAILURE_STAGE.get(site_key, "開啟登打油耗")
        return "填寫返隊時間與里程"
    if category == "mileage_overlap":
        return "填寫返隊時間與里程"
    if category == "mileage_existing_conflict":
        return "核對前後里程"
    if category == "mileage_sequence":
        return "核對前後里程"
    if category == "fuel_period":
        return SITE_DEFAULT_FAILURE_STAGE.get(site_key, "開啟登打油耗")
    if category in {"query", "consumables_query_not_ready", "consumables_patient_set_changed", "consumables_patient_list_unverified"}:
        return "查詢案件"
    if category == "validation":
        if site_key == "consumables":
            return "填寫耗材品項"
        if site_key == "vehicle_mileage":
            return "填寫返隊時間與里程"
        if site_key == "fuel_record":
            return "填寫加油紀錄"
        if site_key == "disinfection":
            return "填寫消毒項目"
        if site_key == "volunteer_assist":
            return CIVILPOWER_STAGE_LABELS["io_add"]
        return "填寫勤務資料"
    if category == "save":
        return CIVILPOWER_STAGE_LABELS["work_log_save"] if site_key == "volunteer_assist" else "儲存"
    if category == "element_missing":
        return _field_stage(site_key, detail)
    if category == "stale_element":
        return _field_stage(site_key, detail)
    if category == "element_intercepted":
        if site_key in {"vehicle_mileage", "fuel_record"}:
            return "選取車輛"
        return _field_stage(site_key, detail)
    if category == "waiting_confirmation":
        return SITE_STATUS_STAGE.get(status) or "儲存"
    if category == "duty_prequery":
        return "查詢既有工作紀錄"
    return SITE_DEFAULT_FAILURE_STAGE.get(site_key, "執行流程")


def _civilpower_selection_stage(detail: str) -> str:
    detail_text = " ".join(str(detail or "").split())
    if "人員選取視窗" in detail_text:
        return CIVILPOWER_STAGE_LABELS["io_person"]
    if any(marker in detail_text for marker in ("救護出勤", "救護返隊", "確認救護出勤")):
        return CIVILPOWER_STAGE_LABELS["work_log_out_record"]
    return CIVILPOWER_STAGE_LABELS["case_import"]


def _login_stage(site_key: str) -> str:
    return {
        "duty_work_log": "登入勤務系統",
        "vehicle_mileage": "登入 PPE",
        "fuel_record": "登入 PPE",
        "consumables": "登入一站通",
        "disinfection": "登入消毒系統",
        "volunteer_assist": "登入內部入口網",
    }.get(site_key, "登入系統")


def _field_stage(site_key: str, detail: str) -> str:
    if site_key == "duty_work_log":
        return "填寫勤務資料"
    if site_key == "vehicle_mileage":
        return "填寫返隊時間與里程"
    if site_key == "fuel_record":
        return "填寫加油紀錄"
    if site_key == "consumables":
        return "填寫耗材品項"
    if site_key == "disinfection":
        if "detail" in detail.lower() or "開啟" in detail:
            return "開啟消毒紀錄"
        return "填寫消毒項目"
    if site_key == "volunteer_assist":
        return CIVILPOWER_STAGE_LABELS["io_add"]
    return "填寫資料"


# Copy only the numeric readings emitted by the mileage planner, never the surrounding browser or login text.
_MILEAGE_HISTORY = re.compile(
    r"PPE (?:里程倒退|單趟行駛|後一筆預計行駛|里程未銜接|行駛距離不符，相差) [0-9]{1,12} 公里（紀錄 [0-9]{1,12}）。"
    r"(?:(?:本案預計 )?[0-9/]{10} [0-9:]{5} (?:開始|結束) [0-9]{1,12} 公里，"
    r"[0-9/]{10} [0-9:]{5} (?:開始|結束) [0-9]{1,12} 公里。"
    r"|[0-9/]{10} [0-9:]{5} 登載 -?[0-9]{1,12} 公里，起訖相差 [0-9]{1,12} 公里。)"
)
_MILEAGE_GAP = re.compile(
    r"前一筆 ([0-9/]{10} [0-9:]{5})、紀錄 ([0-9]{1,12})、結束里程 ([0-9]{1,12})；"
    r"本案結束里程 ([0-9]{1,12})，相差 ([0-9]{1,12}) 公里。"
)


def _reason_for(category: str, status: str, detail: str) -> str:
    if category == "mileage_sequence":
        history = _MILEAGE_HISTORY.search(detail)
        if history:
            readings = history.group().replace("。", "。\n", 1).replace(" 公里，", " 公里\n")
            too_long = readings.startswith(("PPE 單趟行駛", "PPE 後一筆預計行駛"))
            stop = "超過 300 公里上限，已停止寫入。" if too_long else "已停止寫入。"
            return f"{readings}\n{stop}"
        gap = _MILEAGE_GAP.search(detail)
        if gap:
            at, record, previous, current, difference = gap.groups()
            return (f"PPE 前一筆 {at} 結束 {previous} 公里（紀錄 {record}）。"
                    f"本案 {current} 公里，相差 {difference} 公里，已停止寫入。")
    if category == "certificate_error":
        code = browser_network_error_code(detail)
        return f"網站 TLS 憑證驗證失敗（{code}）；登入頁被憑證警告阻擋。" if code else "網站 TLS 憑證驗證失敗。"
    network_code = browser_network_error_code(detail) if category == "network_connection" else ""
    if network_code:
        return f"網站連線逾時或中斷（{network_code}）；請確認分隊網路與該站連線。"
    return {
        "duty_prequery": "新增前無法確認既有工作紀錄的勤務項目或車輛，尚未新增或儲存。",
        "duty_existing_verify": "官網已有工作紀錄，但尚未確認唯一的同案件、同勤務項目與車輛紀錄；未新增或儲存。",
        "waiting_confirmation": "資料已開啟或預填，但尚未完成儲存確認。",
        "chrome_session": "Chrome 或 ChromeDriver 工作階段無法建立或已中斷。",
        "web_renderer_timeout": "網頁轉譯程序逾時；Chrome 與 ChromeDriver 仍可連線，較可能是網頁卡住。",
        "web_page_timeout": "網頁載入或等待元件逾時；Chrome 與 ChromeDriver 仍可連線。",
        "renderer_timeout_unverified": "網頁轉譯程序回應逾時；舊紀錄未執行即時 Chrome 健康探測，無法確定是網頁卡住或 Chrome 異常。",
        "chrome_unresponsive": "Google Chrome 無回應、頁籤崩潰，或 DevTools 連線已中斷。",
        "chromedriver_ended": "ChromeDriver 程序已結束，瀏覽器自動化工作階段無法繼續。",
        "worker_api": "公務電腦與 NAS 任務狀態同步失敗。",
        "civilpower_case_verify": "案件代入後未帶入有效案件派遣時間或返隊時間。",
        "login": "登入、帳密、SSO 或驗證碼尚未完成。",
        "case_not_found": "系統清單內找不到符合本案件時間或地址的資料。",
        "case_not_closed": "案件可能尚未在救護平板結案，耗材或消毒明細尚未產生。",
        "case_detail": "消毒清單未找到唯一匹配的同案同車明細，或明細未能開啟。",
        "network_connection": "網站連線逾時或中斷；請確認分隊網路與該站連線。",
        "vehicle_not_found": "頁面內找不到任務指定的救護車。",
        "civilpower_selection": "民力系統選取視窗在期限內找不到符合條件的案件、出勤登記或人員。",
        "civilpower_io_query": "民力出入登記簿查詢結果尚未完成更新，程式未安全判定既有紀錄。",
        "civilpower_work_log_verify": "民力工作紀錄簿已送出，但回查不到本次救護義消協勤紀錄。",
        "fuel_period": "加油頁月份與任務加油月份不一致，油卡清單尚未切到任務月份。",
        "ppe_driver": "PPE 駕駛清單找不到指定人員或有效代碼。",
        "civilpower_io_verify": "民力出入登記簿已送出，但查詢清單尚未出現可驗證的紀錄。",
        "civilpower_io_form_timeout": "民力出入登記的服勤單位或人員連動未在期限內完成。",
        "stale_element": "網頁正在重新整理，程式持有的舊頁面元件已失效。",
        "element_intercepted": "頁面載入遮罩或其他元素擋住了要按下的控制項，這次操作未完成。",
        "multi_patient_consumables": "同案多患者耗材頁的辨識、分配、儲存或讀回確認未全部完成。",
        "consumables_query_not_ready": "耗材正式重新查詢結果尚未就緒，程式已停止整批填寫，尚未寫入。",
        "consumables_patient_set_changed": "耗材同案患者清單於正式重新查詢後變動，程式已停止整批填寫，尚未寫入。",
        "consumables_patient_list_unverified": "耗材同案患者清單於正式重新查詢後變動或尚未完整，程式已停止整批填寫，尚未寫入。",
        "vehicle_candidate": "同案查到其他車輛，原車紀錄可能尚未同步；這不代表原車填錯，需由使用者選擇本次查找車輛。",
        "validation": "送出前資料檢查不一致，程式已停止避免寫入錯誤資料。",
        "mileage_overlap": "同一車輛已有用車紀錄與本案件時間重疊，程式已停止補登，避免覆蓋既有資料。",
        "mileage_existing_conflict": "同一案件時間的既有里程紀錄與任務內容不同，程式已停止新增或覆寫，避免重複登打。",
        "mileage_sequence": "本案里程與前後正式里程不連續，程式已停止寫入，避免修改錯誤里程。",
        "save": "填寫後的儲存動作未完成或未確認成功。",
        "query": "查詢案件時沒有取得可用結果。",
        "element_missing": "頁面按鈕或欄位與程式預期不同。",
        "unknown": "程式回報失敗，但未能歸類到明確原因。",
    }.get(category, "")


def _next_action_for(site_key: str, category: str) -> str:
    if category == "duty_existing_verify":
        return "依正式紀錄編號確認同案件、同勤務項目與車輛的既有紀錄；未確認前不要再次新增或儲存。"
    site_name = SITE_SHORT_NAMES.get(site_key, "該站")
    if category == "duty_prequery":
        return "先核對同案號的勤務項目與車輛；救災、救護各自確認，查明既有紀錄後只重跑工作站，避免重複新增。"
    if category == "waiting_confirmation":
        return f"在公務電腦確認{site_name}資料無誤後手動儲存；若要重跑，請回可操作的本機任務頁重新執行該站。"
    if category == "chrome_session":
        return "關閉殘留 Chrome/ChromeDriver，重啟 worker，再重新登打。"
    if category == "network_connection":
        return "網路恢復後先重新查詢，確認是否已保存，再單獨重跑；不要直接重複儲存。"
    if category == "certificate_error":
        return "確認網站已安裝與新憑證相符的中繼憑證鏈；不要略過憑證檢查或重送帳密。"
    if category == "web_renderer_timeout":
        return f"保留截圖，重新整理{site_name}頁面後單獨重跑；若持續發生再重啟 Chrome。"
    if category == "web_page_timeout":
        return f"查看截圖確認{site_name}頁面停在哪一步，再重新整理並單獨重跑。"
    if category == "renderer_timeout_unverified":
        return f"此舊紀錄沒有失敗截圖；更新後若再發生，後台會以即時探測結果區分網頁與 Chrome。"
    if category == "chrome_unresponsive":
        return f"關閉殘留 Chrome／ChromeDriver，重啟 Worker，再單獨重跑{site_name}。"
    if category == "chromedriver_ended":
        return f"重啟 Worker 以建立新的 Chrome 工作階段，再單獨重跑{site_name}。"
    if category == "worker_api":
        return "確認 NAS 網址與 WORKER_TOKEN，重啟 worker 後重試登打流程。"
    if category == "multi_patient_consumables":
        return "依患者序號查看成功與失敗頁面；修正一站通資料後可單獨重跑耗材。"
    if category in {"consumables_query_not_ready", "consumables_patient_set_changed", "consumables_patient_list_unverified"}:
        return "保持原登入帳號，先核對同案患者清單並確認查詢已完成，再重新查詢；未確認前不要填寫或儲存，保留既有資料。"
    if category == "vehicle_candidate":
        return "可選擇保留原車重新查找；只有確認車號有誤時才改選候選車輛，再以「單獨登打」重試此站。"
    if category == "civilpower_io_verify":
        return "等待民力出入登記簿清單刷新後確認剛儲存的紀錄；若仍找不到，再確認人員、日期、狀態與時間。"
    if category == "civilpower_io_form_timeout":
        return "保留截圖；重新開啟民力出入登記簿後單獨重跑，程式會先回查避免重複新增。"
    if category == "civilpower_selection":
        return "確認民力案件或出勤出入登記已存在且日期、時間、人員、單位一致，再單獨重跑民力系統。"
    if category == "civilpower_io_query":
        return "保持原登入帳號，重新整理出入登記簿並查詢；確認結果更新後再重試，避免重複新增。"
    if category == "civilpower_work_log_verify":
        return "保持原登入帳號查詢工作紀錄簿；確認已儲存後再重試，避免重複新增。"
    if category == "stale_element":
        return f"重新整理{site_name}頁面後單獨重跑；若持續發生，保留截圖與失敗時間回報。"
    if category == "element_intercepted":
        return f"等待{site_name}頁面載入完成後再單獨重跑；若持續發生，保留截圖回報頁面遮罩。"
    if category == "login":
        return f"到公務電腦完成{site_name}登入或驗證碼，再回任務頁按「單獨登打」重試。"
    if category == "case_not_found":
        return "確認案件時間、日期、地址是否正確；必要時重新查詢案件或人工選取。"
    if category == "case_not_closed":
        return "請先去救護平板結案，完成後再回本頁按「單獨登打」重試。"
    if category == "case_detail":
        return "核對消毒清單的日期、時間與車輛；有多筆候選時請人工確認明細，不要重複新增。"
    if category == "vehicle_not_found":
        if site_key == "consumables":
            return "確認案件已結案且患者頁含任務車輛後，再單獨重跑耗材。"
        return "確認任務車號與系統車輛名稱一致，必要時到救護各項設定修正後重試。"
    if category == "mileage_overlap":
        return "先核對 PPE 中該車輛的既有用車時間、案件時間與車號；若為重複案件保留既有紀錄，若資料有誤再修正後單獨重跑里程，勿直接覆寫重疊紀錄。"
    if category == "mileage_existing_conflict":
        return "依紀錄編號核對 PPE 的車輛、時間、地址、駕駛及里程；若確認此案已由人工登打，可勾選該車既有里程確認，只標示人工完成，不要重複新增或覆寫正式紀錄。"
    if category == "mileage_sequence":
        return "核對 PPE 月份、前後正式紀錄的時間與里程，確認正確後只重跑失敗車輛的里程。"
    if category == "civilpower_case_verify":
        return "確認案件代入後的派遣／返隊時間與第一站工作狀態，再單獨重跑民力系統。"
    if category == "fuel_period":
        return "將加油頁月份切到任務月份後重新查詢油卡；新版 Worker 會自動切換月份後再登打。"
    if category == "ppe_driver":
        return f"確認 PPE 人員清單包含任務駕駛後，再回任務頁單獨重跑{site_name}。"
    if category == "validation":
        return "先不要儲存；檢查畫面是否仍有舊資料或欄位對應錯誤，修正後再重試。"
    if category == "save":
        return f"檢查{site_name}頁面是否有彈窗、錯誤訊息或未按到儲存；必要時手動儲存。"
    if category == "query":
        return "確認查詢日期與案件時間，必要時重新查詢或人工開啟案件。"
    if category == "element_missing":
        return f"先人工完成{site_name}，保留畫面截圖後回報程式修正。"
    return f"查看公務電腦{site_name}畫面與執行紀錄，修正後再重試。"
