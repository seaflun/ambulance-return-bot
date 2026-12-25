"""Read the active fuel period and edit or verify fuel grid rows."""

from __future__ import annotations

from ambulance_bot import site_observation as _site
import re
import time
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Callable

from selenium import webdriver
from selenium.common.exceptions import WebDriverException

from .models import AmbulanceReturnRequest, vehicle_ppe_names
from .selenium_forms import (
    _ppe_option_records_from_script,
    _ppe_option_value,
    _ppe_option_names,
    normalize_hhmm_local,
)


def _fuel_query_period(driver: webdriver.Chrome) -> str:
    try:
        _site.probe(driver, "selenium_fuel._fuel_query_period.1", ('FuelUseYM',))
        return str(
            driver.execute_script(
                "return document.getElementById('FuelUseYM') ? document.getElementById('FuelUseYM').value : '';"
            )
            or ""
        ).strip()
    except WebDriverException:
        return ""


def ensure_fuel_query_period(
    driver: webdriver.Chrome,
    target_period: str,
    *,
    read_period: Callable[[webdriver.Chrome], str],
    results_refreshed: Callable[[webdriver.Chrome, str], bool],
) -> str:
    _site.probe(driver, "selenium_fuel.ensure_fuel_query_period.1", ('FuelUseYM', 'grid'))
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
    latest_period = read_period(driver)
    while time.monotonic() < deadline:
        if latest_period == target_period and results_refreshed(driver, target_period):
            return latest_period
        time.sleep(0.5)
        latest_period = read_period(driver)
    if latest_period == target_period:
        raise WebDriverException(f"fuel query results did not refresh: period={target_period}")
    return latest_period


def _fuel_query_results_refreshed(driver: webdriver.Chrome, target_period: str) -> bool:
    try:
        _site.probe(driver, "selenium_fuel._fuel_query_results_refreshed.1")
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
        _site.probe(driver, "selenium_fuel._click_fuel_card_register.1")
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
    _site.probe(driver, "selenium_fuel._click_fuel_add_row.1")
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
        _site.probe(driver, "selenium_fuel._wait_for_fuel_driver_value.1")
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
    _site.probe(driver, "selenium_fuel._fuel_grid_matching_row_indices.1", ('grid',))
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
    _site.probe(driver, "selenium_fuel._fill_fuel_grid_record.1", ('grid',))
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
    _site.probe(driver, "selenium_fuel._assert_fuel_grid_record_present.1")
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
