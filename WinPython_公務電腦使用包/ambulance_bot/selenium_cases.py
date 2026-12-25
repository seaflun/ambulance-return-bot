"""Read incident query forms, dates, result rows and pagination controls."""

from __future__ import annotations

from ambulance_bot import site_observation as _site
from datetime import datetime, timedelta

from selenium import webdriver
from selenium.common.exceptions import WebDriverException

from .models import AmbulanceReturnRequest
from .selenium_forms import normalize_hhmm_local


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
    _site.probe(driver, "selenium_cases._extract_selected_case_form.1")
    result = driver.execute_script(script)
    return dict(result or {})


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
    _site.probe(driver, "selenium_cases._set_case_query_date_range.1")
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
    _site.probe(driver, "selenium_cases._extract_emergency_cases.1")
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


def _case_lookup_total_pages(driver: webdriver.Chrome) -> int:
    script = """
    const pageText = document.querySelector('.page')?.innerText || document.body?.innerText || '';
    const match = pageText.match(/共\\s*([0-9][0-9,]*)\\s*筆/);
    if (!match) return 1;
    const total = Number(match[1].replace(/,/g, ''));
    return Number.isFinite(total) ? Math.max(1, Math.ceil(total / 10)) : 1;
    """
    try:
        _site.probe(driver, "selenium_cases._case_lookup_total_pages.1")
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
        _site.probe(driver, "selenium_cases._click_next_page_if_present.1")
        return bool(driver.execute_script(script))
    except WebDriverException:
        return False
