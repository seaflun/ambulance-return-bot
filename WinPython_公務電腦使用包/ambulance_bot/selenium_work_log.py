"""勤務工作紀錄的案件比對、概述保留與表單填寫。"""

from __future__ import annotations

from ambulance_bot import site_observation as _site
import html
import re
import time
from datetime import datetime

from selenium import webdriver
from selenium.common.exceptions import TimeoutException, UnexpectedAlertPresentException
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait

from .models import AmbulanceReturnRequest, clean_case_address, parse_case_date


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


def _ems_short_assignment(record: dict[str, str], expected_vehicles: set[str]) -> tuple[str, str] | None:
    unit = re.fullmatch(r"(.+)分隊", record.get("unit", ""))
    if not unit or not all(re.sub(r"\d+$", "", label) == unit[1] for label in expected_vehicles):
        return None
    status = record["status"]
    # 支援車可能先敘述經過，第二項才列車號及司機。兩處車號必須一致。
    support = re.fullmatch(
        r"1[.．]\s*(?P<number>[1-9]\d{0,2})車(?P<note>.+?)2[.．]\s*(?P=number)\s*[:：]\s*(?P<driver>[一-鿿·・]{1,12})",
        status, re.S,
    )
    match = support or re.fullmatch(
        r"(?P<number>[1-9]\d{0,2})司機[ \t:：　]+(?P<driver>[一-鿿·・]{1,12})(?P<note>\s+.*)?", status, re.S,
    )
    if not match or re.search(r"\d+\s*(?:車|司機|[:：/＊*]\s*[一-鿿])|駕駛", match["note"] or ""):
        return None
    return unit[1] + match["number"], match["driver"]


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
    status = record["status"]
    # Dual EMS forms repeat the vehicle labels in item 2 for patient counts.
    if len(expected_vehicles) == 2:
        dual = re.match(
            rf"^\s*1[.．]\s*({labels})[:：]\s*([^\s:：]+)\s+"
            rf"({labels})[:：]\s*([^\s:：]+?)\s*2[.．]\s*(?=({labels})[:：])",
            status,
        )
        if dual and {dual[1], dual[3]} == expected_vehicles:
            status = status[:dual.end(4)]
    assignments = set(re.findall(
        rf"(?:^|[\s、,，])(?:\d+\.\s*)?({labels})(?:車)?(?:司機)?\s*[:：/＊*]\s*([^\s:：/＊*、,，]+)",
        status,
    ))
    if not assignments:
        short = _ems_short_assignment(record, expected_vehicles)
        if not short:
            return None
        assignments.add(short)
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
    _site.probe(driver, "selenium_work_log._fill_duty_work_log_return_time.1")
    summary = driver.execute_script(read_summary)
    if summary is None:
        return False
    try:
        corrected = _work_log_summary_with_return_time(summary, request.return_time_description_line)
    except ValueError:
        return False
    if corrected == summary:
        return True
    _site.probe(driver, "selenium_work_log._fill_duty_work_log_return_time.2", ('_areDescription',))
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
    _site.probe(driver, "selenium_work_log._fill_duty_work_log_return_time.3")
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


def _select_work_log_item(driver, request, duty_item, accept_alert):
    _site.probe(driver, "selenium_work_log._select_work_log_item.1", ('_areDescription',))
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
        _site.probe(driver, "selenium_work_log._select_work_log_item.2", ('_btnChangeList', '_selList'))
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
        item_missing = []
    if not item_missing:
        accept_alert(driver, timeout=4)
        try:
            _site.probe(driver, "selenium_work_log._select_work_log_item.3", ('_areDescription',))
            WebDriverWait(driver, 6).until(
                lambda current: current.execute_script(
                    "return document.readyState === 'complete' && !!document.getElementById('_areDescription');"
                )
            )
        except TimeoutException:
            time.sleep(1)
        _site.probe(driver, "selenium_work_log._select_work_log_item.4", ('_selList',))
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
            _site.probe(driver, "selenium_work_log._select_work_log_item.5", ('_areDescription',))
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
    return item_missing


def _select_work_log_reason(driver, request, item_missing, skip_reason):
    if not item_missing and not skip_reason:
        try:
            _site.probe(driver, "selenium_work_log._select_work_log_reason.1", ('_selList2',))
            WebDriverWait(driver, 6).until(
                lambda current: len(current.find_elements(By.CSS_SELECTOR, "#_selList2 option")) > 1
            )
        except TimeoutException:
            time.sleep(1)

    _site.probe(driver, "selenium_work_log._select_work_log_reason.2", ('_selList2',))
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
            _site.probe(driver, "selenium_work_log._select_work_log_reason.3", ('_areStatus',))
            WebDriverWait(driver, 6).until(
                lambda current: current.execute_script(
                    "return document.readyState === 'complete' && !!document.getElementById('_areStatus');"
                )
            )
        except TimeoutException:
            time.sleep(1)
    return reason_missing


def _set_work_log_status(driver, status_text):
    final_values = {
        "status": status_text,
    }
    _site.probe(driver, "selenium_work_log._set_work_log_status.1", ('_areStatus',))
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
    return missing


def fill_duty_work_log_values(
    driver: webdriver.Chrome, request: AmbulanceReturnRequest, *, accept_alert
) -> list[str]:
    status_text = request.duty_status_text
    duty_item = request.duty_item or ("火警" if request.service_type == "disaster" else "救護")
    skip_reason = duty_item == "其他類災害"
    item_missing = _select_work_log_item(driver, request, duty_item, accept_alert)
    reason_missing = _select_work_log_reason(driver, request, item_missing, skip_reason)
    missing = _set_work_log_status(driver, status_text)
    all_missing = list(item_missing or []) + list(reason_missing or []) + list(missing or [])
    if not _fill_duty_work_log_return_time(driver, request):
        all_missing.append("工作概述返隊時間")
    return [str(item) for item in all_missing]
