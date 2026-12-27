"""Locate disinfection records, match the incident and inspect or fill item controls."""

from __future__ import annotations

from ambulance_bot import site_observation as _site
import re
import time
from datetime import datetime

from selenium import webdriver
from selenium.common.exceptions import TimeoutException, WebDriverException

from .models import AmbulanceReturnRequest, vehicle_ppe_names
from .selenium_forms import normalize_hhmm_local


def _set_disinfection_query_date(driver: webdriver.Chrome, date_text: str) -> None:
    from_value = f"{date_text} 00:00:00"
    to_value = f"{date_text} 23:59:59"
    _site.probe(driver, "selenium_disinfection._set_disinfection_query_date.1")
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
    _site.probe(driver, "selenium_disinfection._click_disinfection_query.1", ('_btnQuery',))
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
        _site.probe(driver, "selenium_disinfection._wait_for_disinfection_query_fields.1", ('_txtFromDate', '_txtToDate'))
        if driver.execute_script("return !!document.getElementById('_txtFromDate') && !!document.getElementById('_txtToDate');"):
            return
        time.sleep(0.2)
    raise TimeoutException("disinfection query fields did not appear")


def _wait_for_disinfection_query_completed(driver: webdriver.Chrome, timeout: float = 3) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        _site.probe(driver, "selenium_disinfection._wait_for_disinfection_query_completed.1")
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
        _site.probe(driver, "selenium_disinfection._wait_for_disinfection_detail_ready.1")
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
    _site.probe(driver, "selenium_disinfection._disinfection_detail_rows.1")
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
    _site.probe(driver, "selenium_disinfection._open_disinfection_detail_row.1")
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
    if not re.fullmatch(r"(?:[01][0-9]|2[0-3])[0-5][0-9]", digits):
        return []
    # Use the same row priority and ambiguity checks as the subsequent single-site run.
    indexed = [dict(row, index=i) for i, row in enumerate(rows) if isinstance(row, dict)]
    candidates: list[dict[str, str]] = []
    for vehicle in vehicle_ppe_names():
        if vehicle == request.vehicle:
            continue
        index = _select_disinfection_detail_row(
            indexed, digits, vehicle, case_at=case_at, dispatch_time=request.case_time,
        )
        if index is None:
            continue
        row = rows[index]
        text = str(row.get("text") or "")
        matched_time = digits
        if case_at and not _disinfection_text_matches_case_at(text, case_at):
            # A nearby timestamp alone does not establish a different vehicle as a candidate.
            dispatch = normalize_hhmm_local(request.case_time)
            if not re.fullmatch(r"(?:[01][0-9]|2[0-3])[0-5][0-9]", dispatch):
                continue
            dispatch_at = case_at.replace(hour=int(dispatch[:2]), minute=int(dispatch[2:]), second=0)
            dispatch_rows = [
                item["index"] for item in indexed
                if _disinfection_text_matches_vehicle(str(item.get("text") or ""), vehicle)
                and _disinfection_text_matches_case_at(str(item.get("text") or ""), dispatch_at, match_minute=True)
            ]
            if dispatch_rows != [index]:
                continue
            matched_time = dispatch
        row_index = row.get("index") if row.get("index") is not None else index
        candidates.append(
            {
                "vehicle": vehicle,
                "source": "緊急救護消毒",
                "record_id": f"{(case_at or request.service_case_date()):%Y%m%d}{matched_time}:{row_index}",
                "case_id": str(request.case_id or ""),
                "case_time": matched_time,
            }
        )
    return candidates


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


def _set_disinfection_item_statuses(driver: webdriver.Chrome, items: list[str], status_text: str) -> int:
    selected_ids = _disinfection_item_ids(items)
    if not selected_ids:
        return 0
    _site.probe(driver, "selenium_disinfection._set_disinfection_item_statuses.1")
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
