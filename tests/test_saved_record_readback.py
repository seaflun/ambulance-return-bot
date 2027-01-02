import unittest
import shutil
import json
import subprocess
import tempfile
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, patch

from ambulance_bot import selenium_local as runtime
from ambulance_bot.models import AmbulanceReturnRequest, VehicleEntry
from tests.test_vehicle_mileage_backfill import ScriptDriver


DUTY_PORTAL_LOGOUT_NOTICE = "不好意思,您已經被登出系統,請關掉視窗重新登入(沒有token)"


class FormScriptDriver:
    def __init__(self, elements):
        self.elements = elements
        self.get = Mock()
        self.switch_to = Mock()

    def execute_script(self, script, *args):
        harness = """
        const input = JSON.parse(require('fs').readFileSync(0, 'utf8'));
        global.document = {getElementById: id => input.elements[id] || null};
        process.stdout.write(JSON.stringify(new Function(input.script)(...input.args)));
        """
        result = subprocess.run([shutil.which("node"), "-e", harness],
                                input=json.dumps(dict(script=script, args=args, elements=self.elements)),
                                text=True, capture_output=True, encoding="utf-8", check=True)
        return json.loads(result.stdout)


class DutyQueryScriptDriver:
    def __init__(self, text, *, state="complete", pages=1, rows=None, query_button=True, login_form=False):
        self.get = Mock()
        self.find_elements = Mock(return_value=[Mock()])
        self.find_element = Mock()
        self.find_element.return_value.is_enabled.side_effect = runtime.StaleElementReferenceException("reloaded")
        self.page = dict(text=text, state=state, pages=pages, rows=rows or [],
                         query_button=query_button, login_form=login_form)

    def execute_script(self, script, *args):
        harness = """
        const input = JSON.parse(require('fs').readFileSync(0, 'utf8'));
        global.document = {
          readyState: input.page.state, body: {innerText: input.page.text},
          getElementById: id => (id === '_btnQuery' && !input.page.query_button)
            || (['_txtUsername', '_txtPassword'].includes(id) && !input.page.login_form)
            ? null : {value: '', options: Array(input.page.pages)},
          querySelectorAll: () => input.page.rows.map(action => ({getAttribute: () => action}))
        };
        process.stdout.write(JSON.stringify(new Function(input.script)(...input.args)));
        """
        result = subprocess.run([shutil.which("node"), "-e", harness],
                                input=json.dumps(dict(script=script, args=args, page=self.page)),
                                text=True, capture_output=True, encoding="utf-8", check=True)
        return json.loads(result.stdout)


class SavedRecordReadbackTests(unittest.TestCase):
    def _artifact_paths(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        output = Path(folder.name)
        return output, output / "summary.txt"

    @unittest.skipUnless(shutil.which("node"), "Node.js required for browser-script tests")
    def test_duty_query_accepts_official_no_records_response(self):
        real_wait = runtime.WebDriverWait
        for text, pages in [("QUY-300:查無資料 共0筆", 1), ("QUY-300:查無資料", 0),
                            ("QUY-300： 查無資料 共 0 筆", 0), ("QUY-500:查無資料", 0),
                            ("QUY-500：查無資料 共0筆", 1)]:
            with self.subTest(text=text, pages=pages), \
                 patch.object(runtime, "WebDriverWait", side_effect=lambda d, t: real_wait(d, 0.15, poll_frequency=0.001)), \
                 patch.object(runtime, "_click_by_text_or_id"):
                driver = DutyQueryScriptDriver(text, pages=pages)
                self.assertEqual([], runtime._query_duty_work_logs(driver, self.request()))

    @unittest.skipUnless(shutil.which("node"), "Node.js required for browser-script tests")
    def test_duty_token_notice_reopens_query_without_relogging_when_refresh_recovers(self):
        driver = DutyQueryScriptDriver(DUTY_PORTAL_LOGOUT_NOTICE, query_button=False)
        driver.find_elements.side_effect = lambda *_args: [Mock()] if driver.page["query_button"] else []
        def navigate(_url):
            if driver.get.call_count == 2:
                driver.page.update(text="QUY-500:查無資料 共0筆", query_button=True)
        driver.get.side_effect = navigate
        real_wait = runtime.WebDriverWait
        with patch.object(runtime, "WebDriverWait", side_effect=lambda d, t: real_wait(d, 0.15, poll_frequency=0.001)), \
             patch.object(runtime, "_ensure_duty_login") as login, \
             patch.object(runtime, "_click_by_text_or_id") as click:
            self.assertEqual([], runtime._query_duty_work_logs(driver, self.request()))
        self.assertEqual(driver.get.call_count, 2)
        login.assert_not_called()
        click.assert_called_once_with(driver, ["_btnQuery"], ["查詢"])

    @unittest.skipUnless(shutil.which("node"), "Node.js required for browser-script tests")
    def test_duty_token_alert_reloads_then_relogs_if_the_login_form_remains(self):
        driver = DutyQueryScriptDriver("登入", query_button=False, login_form=True)
        driver.find_elements.side_effect = lambda *_args: [Mock()] if driver.page["query_button"] else []
        alert = Mock(text="token被清除")
        driver.switch_to = Mock(alert=alert)
        def navigate(_url):
            if driver.get.call_count == 1:
                raise runtime.UnexpectedAlertPresentException("browser alert", alert_text=alert.text)
            if driver.get.call_count == 3:
                driver.page.update(text="QUY-500:查無資料 共0筆", query_button=True, login_form=False)
        driver.get.side_effect = navigate
        real_wait = runtime.WebDriverWait
        request = self.request()
        with patch.object(runtime, "WebDriverWait", side_effect=lambda d, t: real_wait(d, 0.15, poll_frequency=0.001)), \
             patch.object(runtime, "_ensure_duty_login", return_value=True) as login, \
             patch.object(runtime, "_click_by_text_or_id") as click:
            self.assertEqual([], runtime._query_duty_work_logs(driver, request))
        self.assertEqual(driver.get.call_count, 3)
        alert.accept.assert_called_once()
        login.assert_called_once_with(driver, request)
        click.assert_called_once_with(driver, ["_btnQuery"], ["查詢"])

    @unittest.skipUnless(shutil.which("node"), "Node.js required for browser-script tests")
    def test_duty_logout_notice_stops_before_query_when_relogin_fails(self):
        driver = DutyQueryScriptDriver(DUTY_PORTAL_LOGOUT_NOTICE, query_button=False)
        driver.find_elements.return_value = []
        request = self.request()
        real_wait = runtime.WebDriverWait
        with patch.object(runtime, "WebDriverWait", side_effect=lambda d, t: real_wait(d, 0.15, poll_frequency=0.001)), \
             patch.object(runtime, "_ensure_duty_login", return_value=False) as login, \
             patch.object(runtime, "_click_by_text_or_id") as click:
            with self.assertRaisesRegex(runtime.WebDriverException, "重新登入"):
                runtime._query_duty_work_logs(driver, request)
        self.assertEqual(driver.get.call_count, 2)
        login.assert_called_once_with(driver, request)
        click.assert_not_called()

    @unittest.skipUnless(shutil.which("node"), "Node.js required for browser-script tests")
    def test_duty_logout_notice_after_query_retries_only_the_read(self):
        driver = DutyQueryScriptDriver("工作紀錄查詢")
        def query(*_args):
            if click.call_count == 1:
                driver.page.update(text=DUTY_PORTAL_LOGOUT_NOTICE, query_button=False)
            else:
                driver.page.update(text="QUY-500:查無資料 共0筆", query_button=True)

        driver.get.side_effect = lambda _url: driver.page.update(text="工作紀錄查詢", query_button=True)
        real_wait = runtime.WebDriverWait
        with patch.object(runtime, "WebDriverWait", side_effect=lambda d, t: real_wait(d, 0.15, poll_frequency=0.001)), \
             patch.object(runtime, "_ensure_duty_login") as login, \
             patch.object(runtime, "_click_by_text_or_id", side_effect=query) as click:
            self.assertEqual([], runtime._query_duty_work_logs(driver, self.request()))
        self.assertEqual(2, driver.get.call_count)
        login.assert_not_called()
        self.assertEqual([(["_btnQuery"], ["查詢"])] * 2, [call.args[1:] for call in click.call_args_list])

    def test_duty_unknown_query_alert_is_not_accepted(self):
        driver = Mock()
        alert = Mock(text="請確認是否刪除")
        driver.switch_to.alert = alert
        driver.get.side_effect = runtime.UnexpectedAlertPresentException("browser alert", alert_text=alert.text)
        with self.assertRaises(runtime.UnexpectedAlertPresentException):
            runtime._query_duty_work_logs(driver, self.request())
        alert.accept.assert_not_called()
        self.assertEqual(driver.get.call_count, 1)

    @unittest.skipUnless(shutil.which("node"), "Node.js required for browser-script tests")
    def test_duty_no_records_does_not_accept_unready_or_contradictory_page(self):
        real_wait = runtime.WebDriverWait
        record = self.stored_duty_record()
        keys = ("record_id", "case_id", "work_at", "department", "unit", "item", "reason", "description", "status", "personnel")
        data = "(^w^)".join(record[key].replace("\n", "<BR>") for key in keys) + "(^w^)"
        action = f"Submit_SetSelectedRowData(frm,'wap119.RPS04060U','{data}');"
        for page in [dict(text=""), dict(text="共0筆"), dict(text="QUY-300:查詢失敗 共0筆"),
                     dict(text="QUY-300:查無資料 共0筆", state="loading"),
                     dict(text="QUY-300:查無資料 共0筆", query_button=False),
                     dict(text="QUY-300:查無資料 共1筆", rows=[action]),
                     dict(text="QUY-300:查無資料 共0筆", rows=["unexpected"]),
                     dict(text="QUY-300:查無資料 共0筆", pages=2),
                     dict(text="QUY-500:查詢失敗 共0筆"),
                     dict(text="QUY-500:查無資料 共1筆", rows=[action]),
                     dict(text="QUY-500:查無資料 共0筆", state="loading"),
                     dict(text="QUY-500:查無資料 共0筆", pages=2),
                     dict(text="QUY-000:查詢完成")]:
            with self.subTest(page=page), \
                 patch.object(runtime, "WebDriverWait", side_effect=lambda d, t: real_wait(d, 0.15, poll_frequency=0.001)), \
                 patch.object(runtime, "_click_by_text_or_id"), \
                 self.assertRaises((runtime.TimeoutException, RuntimeError)):
                runtime._query_duty_work_logs(DutyQueryScriptDriver(**page), self.request())

    @unittest.skipUnless(shutil.which("node"), "Node.js required for browser-script tests")
    def test_duty_first_record_continues_to_prefill_after_official_empty_query(self):
        real_wait = runtime.WebDriverWait
        for service_type in ("ems", "disaster"):
            request = self.request()
            request.service_type = service_type
            progress = []
            with self.subTest(service_type=service_type), tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
                stack.enter_context(patch.object(runtime, "WebDriverWait", side_effect=lambda d, t: real_wait(d, 0.15, poll_frequency=0.001)))
                for name, value in {"_ensure_duty_login": True, "_extract_all_emergency_cases": [],
                                    "_match_case_for_request": {"case_id": request.case_id}, "_click_case_choose": True,
                                    "_fill_duty_work_log_values": None, "_save_duty_work_log_enabled": False}.items():
                    stack.enter_context(patch.object(runtime, name, return_value=value))
                for name in ("_click_by_text_or_id", "_switch_to_window_containing", "_set_case_query_date_range",
                             "_click_query_if_present", "_switch_to_work_log_form_for_case", "_save_artifacts"):
                    stack.enter_context(patch.object(runtime, name))
                stack.enter_context(patch.object(runtime.time, "sleep"))
                save = stack.enter_context(patch.object(runtime, "_click_duty_work_log_save"))
                result = runtime._prepare_duty_work_log_form(DutyQueryScriptDriver("QUY-500:查無資料 共0筆"),
                    request, Path(tmp), Path(tmp) / "summary.txt", progress=progress.append)
            self.assertEqual("duty_work_log_prefilled", result.status)
            self.assertIn("新增工作紀錄", progress)
            save.assert_not_called()

    @unittest.skipUnless(shutil.which("node"), "Node.js required for browser-script tests")
    def test_duty_query_waits_for_complete_document_before_reading_rows(self):
        driver = Mock()
        driver.find_element.return_value.is_enabled.side_effect = runtime.StaleElementReferenceException("reloaded")
        document_state = "loading"
        blank_page_seen = False

        def execute(script, *args):
            nonlocal document_state, blank_page_seen
            harness = """
            const input = JSON.parse(require('fs').readFileSync(0, 'utf8'));
            global.document = {
              readyState: input.state === 'loading' ? 'loading' : 'complete',
              body: {innerText: input.state === 'blank' ? '' : 'QUY-000:查詢完成 共 ' + (input.state === 'complete' ? '0' : '1') + ' 筆'},
              getElementById: id => ({value: '', options: [1]}),
              querySelectorAll: () => []
            };
            process.stdout.write(JSON.stringify(new Function(input.script)(...input.args)));
            """
            completed = subprocess.run([shutil.which("node"), "-e", harness],
                                       input=json.dumps(dict(script=script, args=args, state=document_state)),
                                       text=True, capture_output=True, encoding="utf-8", check=True)
            result = json.loads(completed.stdout)
            if result is False:
                blank_page_seen = blank_page_seen or document_state == "blank"
                document_state = "blank" if document_state == "loading" else "complete"
            return result

        driver.execute_script.side_effect = execute
        with patch.object(runtime, "_click_by_text_or_id"):
            self.assertEqual([], runtime._query_duty_work_logs(driver, self.request()))
        self.assertEqual("complete", document_state)
        self.assertTrue(blank_page_seen)

    def test_duty_prequery_timeout_requeries_and_confirms_existing_without_insert(self):
        driver = Mock()
        with patch.object(runtime, "_ensure_duty_login", return_value=True), \
             patch.object(runtime, "_query_duty_work_logs", side_effect=[runtime.TimeoutException(),
                          [self.stored_duty_record()]]) as query, \
             patch.object(runtime, "_verify_saved_duty_work_log") as verify, \
             patch.object(runtime, "_click_by_text_or_id") as click:
            result = runtime._prepare_duty_work_log_form(driver, self.request(), *self._artifact_paths())
        self.assertEqual("duty_work_log_saved", result.status)
        self.assertEqual(2, query.call_count)
        verify.assert_called_once()
        click.assert_not_called()

    def test_duty_prequery_repeated_timeout_stops_before_insert(self):
        with patch.object(runtime, "_ensure_duty_login", return_value=True), \
             patch.object(runtime, "_query_duty_work_logs", side_effect=runtime.TimeoutException("等待 _btnQuery 更新逾時")) as query, \
             patch.object(runtime, "_detail_with_failure_evidence", return_value="網頁載入或等待元件逾時"), \
             patch.object(runtime, "_click_by_text_or_id") as click:
            result = runtime._prepare_duty_work_log_form(Mock(), self.request(), *self._artifact_paths())
        self.assertEqual("duty_work_log_failed", result.status)
        self.assertEqual(2, query.call_count)
        self.assertIn("等待 _btnQuery 更新逾時", result.detail)
        click.assert_not_called()

    def test_duty_prequery_unsafe_data_is_not_retried(self):
        with patch.object(runtime, "_ensure_duty_login", return_value=True), \
             patch.object(runtime, "_query_duty_work_logs", side_effect=RuntimeError("無法確認車輛")) as query, \
             patch.object(runtime, "_click_by_text_or_id") as click:
            result = runtime._prepare_duty_work_log_form(Mock(), self.request(), *self._artifact_paths())
        self.assertEqual("duty_work_log_failed", result.status)
        query.assert_called_once()
        click.assert_not_called()

    def test_duty_prequery_browser_disconnect_is_failed_with_evidence_and_no_insert(self):
        error = runtime.WebDriverException("invalid session id: disconnected: not connected to DevTools")
        driver = Mock()
        with patch.object(runtime, "_ensure_duty_login", return_value=True), \
             patch.object(runtime, "_query_duty_work_logs", side_effect=error) as query, \
             patch.object(runtime, "_detail_with_failure_evidence", return_value="[browser_failure:chrome_unresponsive]") as evidence, \
             patch.object(runtime, "_click_by_text_or_id") as click:
            result = runtime._prepare_duty_work_log_form(driver, self.request(), *self._artifact_paths())
        self.assertFalse(result.ok)
        self.assertEqual("duty_work_log_failed", result.status)
        self.assertIn("查詢既有工作紀錄", result.detail)
        self.assertIn("[browser_failure:chrome_unresponsive]", result.detail)
        query.assert_called_once()
        self.assertIs(error, evidence.call_args.args[5])
        click.assert_not_called()

    def test_duty_prequery_repeated_timeout_keeps_query_stage_and_evidence(self):
        error = runtime.TimeoutException("工作紀錄查詢結果確認逾時")
        with patch.object(runtime, "_ensure_duty_login", return_value=True), \
             patch.object(runtime, "_query_duty_work_logs", side_effect=error) as query, \
             patch.object(runtime, "_detail_with_failure_evidence", return_value="[browser_failure:web_page_timeout]") as evidence, \
             patch.object(runtime, "_click_by_text_or_id") as click:
            result = runtime._prepare_duty_work_log_form(Mock(), self.request(), *self._artifact_paths())
        self.assertFalse(result.ok)
        self.assertEqual("duty_work_log_failed", result.status)
        self.assertIn("查詢既有工作紀錄", result.detail)
        self.assertIn("[browser_failure:web_page_timeout]", result.detail)
        self.assertEqual(2, query.call_count)
        evidence.assert_called_once()
        click.assert_not_called()

    def test_duty_prequery_browser_failure_closes_driver_before_runner_retry(self):
        driver = Mock()
        with tempfile.TemporaryDirectory() as tmp, \
             patch.object(runtime, "_create_driver", return_value=driver), \
             patch.object(runtime, "mark_driver_operation_active"), \
             patch.object(runtime, "apply_tile"), \
             patch.object(runtime, "_set_window_size_if_enabled"), \
             patch.object(runtime, "_ensure_duty_login", return_value=True), \
             patch.object(runtime, "_query_duty_work_logs", side_effect=runtime.WebDriverException("invalid session id")), \
             patch.object(runtime, "_detail_with_failure_evidence", return_value="[browser_failure:chrome_unresponsive]"), \
             patch.object(runtime, "_quit_driver") as quit_driver, \
             patch.object(runtime, "_click_duty_work_log_save") as save:
            result = runtime.run_local_selenium_task(self.request(), Path(tmp),
                                                     use_session_lock=False, force_new_driver=True)
        self.assertFalse(result.ok)
        quit_driver.assert_called_once_with(driver)
        save.assert_not_called()

    def test_duty_prequery_timeout_with_dead_browser_probe_is_failed(self):
        with patch.object(runtime, "_ensure_duty_login", return_value=True), \
             patch.object(runtime, "_query_duty_work_logs", side_effect=runtime.TimeoutException()), \
             patch.object(runtime, "_detail_with_failure_evidence", return_value="[browser_failure:chromedriver_ended]"), \
             patch.object(runtime, "_click_by_text_or_id") as click:
            result = runtime._prepare_duty_work_log_form(Mock(), self.request(), *self._artifact_paths())
        self.assertFalse(result.ok)
        self.assertEqual("duty_work_log_failed", result.status)
        click.assert_not_called()

    def test_duty_prequery_retry_propagates_cancellation(self):
        with patch.object(runtime, "_ensure_duty_login", return_value=True), \
             patch.object(runtime, "_query_duty_work_logs", side_effect=[runtime.TimeoutException(),
                          runtime.TaskCancellationError("cancelled")]):
            with self.assertRaises(runtime.TaskCancellationError):
                runtime._prepare_duty_work_log_form(Mock(), self.request(), *self._artifact_paths())

    def test_duty_prequery_cancellation_is_not_swallowed_as_waiting(self):
        with patch.object(runtime, "_ensure_duty_login", return_value=True), \
             patch.object(runtime, "_query_duty_work_logs", side_effect=runtime.TaskCancellationError("cancelled")):
            with self.assertRaises(runtime.TaskCancellationError):
                runtime._prepare_duty_work_log_form(Mock(), self.request(), *self._artifact_paths())

    @unittest.skipUnless(shutil.which("node"), "Node.js required for browser-script tests")
    def test_duty_snapshot_reads_form_and_normalizes_blank_reason(self):
        elements = {key: {"value": value} for key, value in {
            "_txtDATE": "1150930", "_selTIMEH": "22", "_selTIMEM": "58",
            "_areDescription": "119案件\r\n救護", "_areStatus": "新坡92:甲", "_areMan": "甲,乙"}.items()}
        elements["_selList"] = {"value": "34", "selectedIndex": 0, "options": [{"text": "救護"}]}
        elements["_selList2"] = {"value": "", "selectedIndex": 0, "options": [{"text": "請選擇"}]}
        driver = FormScriptDriver(elements)
        snapshot = runtime._duty_work_log_snapshot(driver)
        self.assertEqual(("1150930 22:58", "", "119案件\n救護"),
                         (snapshot["work_at"], snapshot["reason"], snapshot["description"]))
        del elements["_txtDATE"]
        with self.assertRaises(runtime.WebDriverException):
            runtime._duty_work_log_snapshot(driver)

    def stored_duty_record(self):
        request = self.request()
        return {"record_id": "123", "case_id": request.case_id, "work_at": "1150930 22:58",
                "department": "第三大隊", "unit": "新坡分隊", "item": "救護", "reason": "急病",
                "description": "119案件\n救護\n返隊時間:2026/10/01 01:01:00\n地點:測試",
                "status": request.duty_status_text, "personnel": ""}

    def query_duty(self, records, pages=1, total=None, request=None):
        actions = []
        keys = ["record_id", "case_id", "work_at", "department", "unit", "item", "reason", "description", "status", "personnel"]
        for record in records:
            data = "(^w^)".join(record[key].replace("\n", "<BR>") for key in keys) + "(^w^)"
            actions.append(f"Submit_SetSelectedRowData(frm,'wap119.RPS04060U','{data}');")
        driver = Mock()
        driver.find_element.return_value.is_enabled.side_effect = runtime.StaleElementReferenceException("query reloaded")
        driver.execute_script.side_effect = [True, True, {"pages": pages, "rows": actions,
                                                       "total": len(actions) if total is None else total}]
        with patch.object(runtime, "_click_by_text_or_id"):
            return runtime._query_duty_work_logs(driver, request or self.request())

    def test_duty_query_separates_work_items_in_both_orders(self):
        for target_item, stored_item in [("火警", "救護"), ("救護", "火警")]:
            request = self.request()
            request.duty_item = target_item
            for status in ["新坡92:甲", "新坡95:乙", "車輛資料缺漏"]:
                record = dict(self.stored_duty_record(), item=stored_item, status=status)
                with self.subTest(target=target_item, stored=stored_item, status=status):
                    self.assertEqual([], self.query_duty([record], request=request))

    def test_duty_query_accepts_other_vehicle_without_numbered_prefix(self):
        for status in ["新坡95:乙", "新坡95司機：乙", "1.新坡95司機:乙、新坡11司機:丙\n2.處理完成",
                       "1.觀音11司機:乙\n2.處理完成"]:
            with self.subTest(status=status):
                self.assertEqual([], self.query_duty([dict(self.stored_duty_record(), status=status)]))

    def test_duty_query_considers_all_requested_vehicles(self):
        request = self.request()
        request.two_vehicle = True
        request.vehicle_entries = [VehicleEntry(vehicle="新坡92", driver="甲"),
                                   VehicleEntry(vehicle="新坡95", driver="乙")]
        record = dict(self.stored_duty_record(), status="新坡95:乙")
        self.assertEqual([record], self.query_duty([record], request=request))
        with patch.object(runtime, "_query_duty_work_logs", return_value=[record]):
            with self.assertRaisesRegex(RuntimeError, "新坡92"):
                runtime._verify_saved_duty_work_log(Mock(), request)

    def test_duty_query_recognizes_official_trailing_vehicle_driver_lines(self):
        request = self.request()
        request.service_type = "disaster"
        request.duty_item = "火警"
        request.vehicle_entries = [VehicleEntry(vehicle="新坡11", driver="甲"),
                                   VehicleEntry(vehicle="新坡15", driver="乙")]
        record = dict(self.stored_duty_record(), item="火警", record_id="4105061",
                      status="到達現場，出一水線執行滅火攻擊。\n新坡11 / 甲\n新坡15 / 乙")
        self.assertEqual([record], self.query_duty([record], request=request))
        with patch.object(runtime, "_query_duty_work_logs", return_value=[record]):
            runtime._verify_saved_duty_work_log(Mock(), request)

    def test_duty_query_slash_vehicle_lines_reject_missing_driver_and_mixed_assignments(self):
        for status in ["處理完成\n新坡92 / ", "新坡95:乙\n新坡92 / 甲",
                       "處理完成\n車輛不明 / 乙\n新坡92 / 甲",
                       "處理完成\n新坡95 / 乙\n未確認\n新坡92 / 甲"]:
            with self.subTest(status=status), self.assertRaises(RuntimeError):
                self.query_duty([dict(self.stored_duty_record(), status=status)])

    def test_duty_query_rejects_unknown_work_item_or_vehicle_assignments(self):
        for item, status in [("", "新坡95:乙"), ("救護", "1.指揮官:甲"),
                             ("救護", "新坡95:乙、車輛不明:丙"), ("救護", "新坡95:"),
                             ("救護", "新坡95: "), ("救護", "1.新坡95:乙\n2.新坡92:甲")]:
            with self.subTest(item=item, status=status), self.assertRaises(RuntimeError):
                self.query_duty([dict(self.stored_duty_record(), item=item, status=status)])

    def test_duty_same_work_duplicate_records_still_stop_saved_verification(self):
        record = self.stored_duty_record()
        rows = self.query_duty([record, dict(record, record_id="456")])
        self.assertEqual(2, len(rows))
        with patch.object(runtime, "_query_duty_work_logs", return_value=rows):
            with self.assertRaises(RuntimeError):
                runtime._verify_saved_duty_work_log(Mock(), self.request())

    def test_duty_query_parses_real_row_protocol_and_uses_accepted_case_id(self):
        stored = self.stored_duty_record()
        self.assertEqual([stored], self.query_duty([stored]))

    def manual_pair(self):
        request = self.request()
        request.personnel = ["甲", "乙"]
        request.driver = "甲"
        request.case_address = "測試路1號"
        shorthand = dict(self.stored_duty_record(), status="95車*丙\n人工摘要",
                         personnel="丙,丁")
        manual = dict(self.stored_duty_record(), record_id="456", case_id="",
                      work_at="1150930 23:00", personnel="甲,乙",
                      status="1.駕駛甲\n2.支援新坡95車勤務，由新坡95車送醫後返隊",
                      description="119案件\n緊急救護\n地點:測試路1號")
        return request, shorthand, manual

    def test_duty_query_identifies_manual_support_crew_without_case_id(self):
        request, shorthand, manual = self.manual_pair()
        self.assertEqual([manual], self.query_duty([shorthand, manual], request=request))

    def test_duty_query_identifies_short_vehicle_without_confusing_support_record(self):
        request, shorthand, manual = self.manual_pair()
        request.vehicle = "新坡95"
        request.driver = "丙"
        request.personnel = ["甲", "乙", "丙", "丁"]
        self.assertEqual([shorthand], self.query_duty([manual, shorthand], request=request))

    def test_duty_manual_identity_is_not_address_only(self):
        request, _, manual = self.manual_pair()
        for change in [{"case_id": "20260930225845016"}, {"item": "火警"},
                       {"unit": "觀音分隊"}, {"description": "地點:測試路10號"},
                       {"work_at": "1150930 23:04"}, {"work_at": "1151001 22:58"}]:
            with self.subTest(change=change):
                self.assertEqual([], self.query_duty([dict(manual, **change)], request=request))

    def test_duty_manual_incomplete_or_conflicting_crew_remains_uncertain(self):
        request, _, manual = self.manual_pair()
        for change in [{"personnel": "甲"}, {"personnel": "甲,丙"},
                       {"status": "駕駛不明\n支援新坡95車"}]:
            with self.subTest(change=change), self.assertRaises(RuntimeError):
                self.query_duty([dict(manual, **change)], request=request)

    def test_duty_manual_duplicate_candidates_still_require_confirmation(self):
        request, _, manual = self.manual_pair()
        rows = self.query_duty([manual, dict(manual, record_id="789")], request=request)
        self.assertEqual(2, len(rows))
        with patch.object(runtime, "_query_duty_work_logs", return_value=rows), \
             self.assertRaises(RuntimeError):
            runtime._verify_saved_duty_work_log(Mock(), request)

    def test_ems_existing_work_log_matches_dispatch_place_and_vehicle_driver(self):
        request = self.request()
        request.case_time = "1147"
        request.case_address = "測試路1199號"
        request.personnel = ["甲", "乙", "丙", "丁"]
        stored = dict(self.stored_duty_record(), case_id="", work_at="1150930 11:47",
                      description="119案件\n緊急救護\n返隊時間:2026/09/30 12:48:19\n地點：測試路1199號",
                      status="1.新坡92：甲 2.女1名", personnel="甲,乙")
        self.assertEqual([stored], self.query_duty([stored], request=request))
        linked = dict(stored, case_id=request.case_id)
        unclear_neighbor = dict(linked, record_id="456", status="車輛資料缺漏", work_at="1150930 11:48")
        self.assertEqual([linked], self.query_duty([unclear_neighbor, linked], request=request))
        self.assertEqual(2, len(self.query_duty([stored, dict(stored, record_id="789")], request=request)))
        for change in (
            {"work_at": "1150930 11:48"}, {"work_at": "1151001 11:47"},
            {"description": "地點:測試路119號"}, {"status": "1.新坡95:甲"},
            {"status": "1.新坡92:乙"},
        ):
            with self.subTest(change=change):
                self.assertEqual([], self.query_duty([dict(stored, **change)], request=request))
        with self.assertRaisesRegex(RuntimeError, "車輛／司機不符"):
            self.query_duty([dict(linked, status="1.新坡92:乙")], request=request)

    def test_ems_support_narrative_and_manual_ambulance_are_separate_records(self):
        request = self.request()
        request.vehicle = "新坡95"
        request.case_time = "1029"
        request.case_address = "測試路1號"
        request.personnel = ["甲", "乙", "丙", "丁"]
        stored = dict(self.stored_duty_record(), work_at="1150930 10:29",
                      description="119案件\n緊急救護\n地點:測試路1號",
                      status="95司機 甲\n女*1 送醫", personnel="乙,甲")
        for separator in (" ", "\n"):
            support = dict(stored, record_id="456", reason="", personnel="甲,乙,丙,丁",
                           status=f"1.15車於任務途中約10:49時,接獲新坡10來電表示,患者已脫困,不需支援{separator}2.15:丙")
            for case_id in (request.case_id, ""):
                with self.subTest(separator=separator, case_id=case_id):
                    other = dict(support, case_id=case_id)
                    manual = dict(stored, case_id=case_id)
                    self.assertEqual([], self.query_duty([other], request=request))
                    for rows in ([other, manual], [manual, other]):
                        self.assertEqual([manual], self.query_duty(rows, request=request))

    def test_ems_support_narrative_keeps_ambiguous_and_conflicting_rows_blocked(self):
        request = self.request()
        request.vehicle = "新坡95"
        request.case_time = "1029"
        request.case_address = "測試路1號"
        stored = dict(self.stored_duty_record(), work_at="1150930 10:29", description="地點:測試路1號")
        for status in ("1.15車不需支援 2.95:甲", "1.15車不需支援 2.15:",
                       "1.15車與95車支援 2.15:丙", "1.15車支援 2.95:甲 3.15:丙",
                       "15司機 丙\n95車*甲", "095司機 甲", "95司機 乙"):
            with self.subTest(status=status), self.assertRaises(RuntimeError):
                self.query_duty([dict(stored, status=status)], request=request)
        with self.assertRaises(RuntimeError):
            self.query_duty([dict(stored, unit="他隊分隊", status="95司機 甲")], request=request)
        manual = dict(stored, status="95司機 甲 女*1 送醫")
        for change in ({"work_at": "1150930 10:30"}, {"description": "地點:測試路2號"}):
            with self.subTest(change=change), self.assertRaises(RuntimeError):
                self.query_duty([dict(manual, **change)], request=request)
        duplicate = dict(manual, record_id="456")
        self.assertEqual([manual, duplicate], self.query_duty([manual, duplicate], request=request))

    def test_ems_fire_support_matches_address_without_dispatch_outcome_suffix(self):
        request = self.request()
        request.vehicle = "新坡95"
        request.duty_item = "火警"
        request.case_time = "2115"
        request.case_address = "測試路1169巷43-1號"
        stored = dict(
            self.stored_duty_record(), item="火警", work_at="1150930 21:15",
            description="119案件\n火災\n返隊時間:2026/09/30 21:44:11\n地點:測試路1169巷43-1號-未發現誤報\n出動人員:32人",
            status="新坡95:甲\n支援火警",
        )
        disaster = dict(stored, record_id="456", status="1.新坡11司機:乙、新坡15司機:丙\n2.到場未發現異狀")
        self.assertEqual([], self.query_duty([disaster], request=request))
        self.assertEqual([stored], self.query_duty([disaster, stored], request=request))

        different_number = dict(stored, description=stored["description"].replace("43-1號", "43-2號"))
        with self.assertRaisesRegex(RuntimeError, "地點"):
            self.query_duty([disaster, different_number], request=request)

    def test_duty_short_vehicle_needs_unique_unit_alias_and_driver(self):
        request, shorthand, _ = self.manual_pair()
        for change in [{"status": "95車*"}, {"unit": "觀音分隊"}]:
            with self.subTest(change=change), self.assertRaises(RuntimeError):
                self.query_duty([dict(shorthand, **change)], request=request)
        with patch.object(runtime, "vehicle_ppe_names", return_value={"新坡95", "觀音95"}), \
             self.assertRaises(RuntimeError):
            self.query_duty([shorthand], request=request)

    def test_duty_short_vehicle_mixed_assignments_remain_uncertain(self):
        request, shorthand, _ = self.manual_pair()
        for status in ["95車*丙\n2.新坡92:甲", "95車*丙\n92車*甲",
                       "95車*丙\n2.新坡92車*甲",
                       "95車*丙\n新坡92 / 甲", "95車*丙 / 新坡92 /甲",
                       "95車*丙、新坡92 /甲"]:
            with self.subTest(status=status), self.assertRaises(RuntimeError):
                self.query_duty([dict(shorthand, status=status)], request=request)

    def test_duty_manual_support_crew_is_part_of_shared_case_personnel(self):
        request, shorthand, manual = self.manual_pair()
        request.personnel = ["甲", "乙", "丙", "丁"]
        self.assertEqual([manual], self.query_duty([shorthand, manual], request=request))
        request.vehicle = "新坡95"
        request.driver = "丙"
        self.assertEqual([shorthand], self.query_duty([manual, shorthand], request=request))

    def test_duty_manual_multiple_vehicle_or_driver_assignments_require_confirmation(self):
        request, _, manual = self.manual_pair()
        request.personnel = ["甲", "乙", "丙", "丁"]
        for extra in ["2.新坡95司機:丙", "2.新坡95車*丙", "2.駕駛丙", "2.駕駛員:丙"]:
            with self.subTest(extra=extra), self.assertRaises(RuntimeError):
                self.query_duty([dict(manual, status="1.駕駛甲\n" + extra)], request=request)

    def test_duty_manual_crew_needs_its_driver_and_no_unknown_people(self):
        request, _, manual = self.manual_pair()
        request.personnel = ["甲", "乙", "丙", "丁"]
        for change in [{"personnel": "乙,丙"}, {"personnel": "甲,未知"}]:
            with self.subTest(change=change), self.assertRaises(RuntimeError):
                self.query_duty([dict(manual, **change)], request=request)

    def test_duty_manual_candidate_with_unknown_task_driver_requires_confirmation(self):
        request, _, manual = self.manual_pair()
        request.personnel = ["甲", "乙", "丙", "丁"]
        for driver in ["", "外案"]:
            request.driver = driver
            with self.subTest(driver=driver), self.assertRaises(RuntimeError):
                self.query_duty([manual], request=request)

    def test_duty_query_does_not_confuse_same_time_different_case(self):
        other = self.stored_duty_record()
        other["case_id"] = "20260930225845016"
        self.assertEqual([], self.query_duty([other]))

    def test_duty_query_does_not_treat_missing_row_controls_as_an_empty_result(self):
        with self.assertRaises(RuntimeError):
            self.query_duty([], total=1)

    def test_duty_query_rejects_remaining_pages_and_unknown_vehicle(self):
        for pages, status in [(2, "新坡92:甲"), (1, "車輛資料缺漏")]:
            stored = self.stored_duty_record()
            stored["status"] = status
            with self.subTest(pages=pages, status=status), self.assertRaises(RuntimeError):
                self.query_duty([stored], pages)

    def test_duty_verify_rejects_duplicates_and_saved_content_changes(self):
        stored = self.stored_duty_record()
        for rows in [[stored, dict(stored, record_id="456")], [dict(stored, status="新坡92:乙")]]:
            with self.subTest(rows=rows), patch.object(runtime, "_query_duty_work_logs", return_value=rows):
                with self.assertRaises(RuntimeError):
                    runtime._verify_saved_duty_work_log(Mock(), self.request(), {"status": self.request().duty_status_text})

    def test_duty_verify_existing_record_does_not_validate_manual_summary_content(self):
        stored = self.stored_duty_record()
        with patch.object(runtime, "_query_duty_work_logs", return_value=[stored]):
            runtime._verify_saved_duty_work_log(Mock(), self.request())
            stored["description"] = "返隊時間:無效"
            runtime._verify_saved_duty_work_log(Mock(), self.request())

    def disaster_existing_request_and_record(self):
        request = self.request()
        request.service_type = "disaster"
        request.duty_item = "火警"
        request.case_reason = "雜草(含廢棄物、墓地)"
        request.vehicle_entries = [VehicleEntry(vehicle="新坡11", driver="甲"),
                                   VehicleEntry(vehicle="新坡15", driver="乙")]
        request.personnel = ["甲", "乙", "丙"]
        request.commander = "丙"
        request.action_note = "到達現場，出一水線執行滅火攻擊，交由轄區分隊處理"
        record = dict(self.stored_duty_record(), record_id="456", item=request.duty_item,
                      reason=request.case_reason, personnel="甲,乙,丙",
                      status=request.action_note + "。\n新坡11 / 甲\n新坡15 / 乙")
        return request, record

    def test_disaster_readback_accepts_repeated_assignment_in_action_note(self):
        request, record = self.disaster_existing_request_and_record()
        assignment = request.duty_status_text.splitlines()[0]
        request.action_note = assignment + "\n2.處理完成"
        record["status"] = request.duty_status_text
        self.assertEqual([record], self.query_duty([record], request=request))
        with patch.object(runtime, "_query_duty_work_logs", return_value=[record]):
            runtime._verify_saved_duty_work_log(Mock(), request)
        conflicting = dict(record, status=record["status"].replace("2.1.新坡11司機:甲", "2.1.新坡11司機:丙"))
        with self.assertRaisesRegex(RuntimeError, "分列格式"):
            self.query_duty([conflicting], request=request)

    def test_disaster_existing_official_format_is_confirmed_without_insert_or_save(self):
        request, record = self.disaster_existing_request_and_record()
        with patch.object(runtime, "_ensure_duty_login", return_value=True), \
             patch.object(runtime, "_query_duty_work_logs", return_value=[record]), \
             patch.object(runtime, "_click_by_text_or_id") as insert, \
             patch.object(runtime, "_click_duty_work_log_save") as save:
            result = runtime._prepare_duty_work_log_form(Mock(), request, *self._artifact_paths())
        self.assertEqual("duty_work_log_saved", result.status)
        self.assertIn("已存在", result.detail)
        self.assertIn("456", result.detail)
        insert.assert_not_called()
        save.assert_not_called()

    def test_existing_records_preserve_manual_content_but_require_all_task_vehicles(self):
        request, record = self.disaster_existing_request_and_record()
        for changes, field in [
            ({"status": record["status"].replace("新坡15 / 乙", "新坡15 / 丙")}, "車輛／司機"),
            ({"status": record["status"].replace("新坡15 / 乙", "新坡11 / 甲")}, "缺少任務車輛"),
            ({"status": record["status"].replace("新坡15 / 乙", "新坡95 / 乙")}, "缺少任務車輛"),
            ({"status": record["status"].replace("不需支援", "需支援").replace("滅火攻擊", "警戒")}, "處置內容"),
            ({"status": request.action_note + "。\n指揮官:甲\n新坡11 / 甲\n新坡15 / 乙"}, "指揮官"),
            ({"personnel": "甲,乙"}, "服勤人員"),
            ({"reason": "一般火災"}, "事由"),
            ({"description": "返隊時間:無效"}, "返隊時間"),
        ]:
            for service_type in ["disaster", "ems"]:
                request.service_type = service_type
                with self.subTest(field=field, service_type=service_type), \
                     patch.object(runtime, "_ensure_duty_login", return_value=True), \
                     patch.object(runtime, "_query_duty_work_logs", return_value=[dict(record, **changes)]), \
                     patch.object(runtime, "_click_by_text_or_id") as insert, \
                     patch.object(runtime, "_click_duty_work_log_save") as save:
                    result = runtime._prepare_duty_work_log_form(Mock(), request, *self._artifact_paths())
                    partial = field == "缺少任務車輛" and service_type == "disaster"
                    self.assertEqual("duty_work_log_failed" if partial else "duty_work_log_saved", result.status)
                    if partial:
                        self.assertIn("新坡15", result.detail)
                    self.assertIn("已存在", result.detail)
                    self.assertIn("未新增或儲存", result.detail)
                    self.assertNotIn("已嘗試儲存", result.detail)
                    insert.assert_not_called()
                    save.assert_not_called()

    def test_disaster_existing_verification_cancellation_does_not_insert_or_save(self):
        request, record = self.disaster_existing_request_and_record()
        with patch.object(runtime, "_ensure_duty_login", return_value=True), \
             patch.object(runtime, "_query_duty_work_logs", side_effect=[
                 [record], runtime.TaskCancellationError("cancelled")]), \
             patch.object(runtime, "_click_by_text_or_id") as insert, \
             patch.object(runtime, "_click_duty_work_log_save") as save:
            with self.assertRaises(runtime.TaskCancellationError):
                runtime._prepare_duty_work_log_form(Mock(), request, *self._artifact_paths())
        insert.assert_not_called()
        save.assert_not_called()

    def test_disaster_post_save_readback_still_requires_exact_form_content(self):
        request, record = self.disaster_existing_request_and_record()
        with patch.object(runtime, "_query_duty_work_logs", return_value=[record]):
            with self.assertRaisesRegex(RuntimeError, "儲存前表單不一致"):
                runtime._verify_saved_duty_work_log(Mock(), request, {"status": request.duty_status_text})

    def test_readback_cancellation_propagates_before_navigation(self):
        for verify, args in [(runtime._query_duty_work_logs, ()), (runtime._verify_saved_fuel_record, ()),
                             (runtime._verify_saved_disinfection_record, ())]:
            driver = Mock()
            cancelled = runtime.TaskCancellationError("cancelled")
            with self.subTest(verify=verify.__name__), self.assertRaises(runtime.TaskCancellationError):
                runtime._verified_save_detail("test", "", lambda: verify(
                    driver, self.request(), *args, cancel_check=Mock(side_effect=cancelled),
                ))
            driver.get.assert_not_called()

    def duty_entry(self, rows, readback_error=None, *, save_alert="儲存成功", save_ok=True, save_page=""):
        driver = Mock()
        driver.execute_script.return_value = {"login": False, "text": save_page}
        with ExitStack() as stack:
            for name, value in {"_ensure_duty_login": True, "_query_duty_work_logs": rows,
                                "_duty_work_log_snapshot": {"case_id": self.request().case_id},
                                "_extract_all_emergency_cases": [{"case_id": self.request().case_id}],
                                "_click_case_choose": True, "_fill_duty_work_log_values": [],
                                "_save_duty_work_log_enabled": True,
                                "_click_duty_work_log_save": {"ok": save_ok, "alert": save_alert}}.items():
                stack.enter_context(patch.object(runtime, name, return_value=value, create=True))
            for name in ["_click_by_text_or_id", "_switch_to_window_containing", "_set_case_query_date_range",
                         "_click_query_if_present", "_switch_to_work_log_form_for_case", "_save_artifacts"]:
                stack.enter_context(patch.object(runtime, name))
            stack.enter_context(patch.object(runtime.time, "sleep"))
            verify = stack.enter_context(patch.object(runtime, "_verify_saved_duty_work_log",
                                                     side_effect=readback_error, create=True))
            save = runtime._click_duty_work_log_save
            result = runtime._prepare_duty_work_log_form(driver, self.request(), *self._artifact_paths())
            return result, save.call_count, verify.call_count

    def test_duty_success_message_without_saved_row_fails(self):
        result, saves, reads = self.duty_entry([], RuntimeError("回查沒有紀錄"))
        self.assertEqual("duty_work_log_failed", result.status)
        self.assertEqual((1, 1), (saves, reads))

    def test_duty_reload_exact_record_is_complete(self):
        result, saves, reads = self.duty_entry([])
        self.assertEqual("duty_work_log_saved", result.status)
        self.assertEqual((1, 1), (saves, reads))

    def test_duty_token_cleared_after_save_requires_readback_without_saving_again(self):
        for error, status in ((None, "duty_work_log_saved"),
                              (RuntimeError("回查沒有紀錄"), "duty_work_log_failed")):
            with self.subTest(status=status):
                for response in ({"save_alert": DUTY_PORTAL_LOGOUT_NOTICE}, {"save_page": DUTY_PORTAL_LOGOUT_NOTICE}):
                    result, saves, reads = self.duty_entry([], error, save_ok=False, **response)
                    self.assertEqual(status, result.status)
                    self.assertEqual(error is None, result.ok)
                    self.assertEqual((1, 1), (saves, reads))
                    if error:
                        self.assertIn("登入失效", result.detail)
                        self.assertIn("未再次送出", result.detail)

    def test_dual_ems_retry_checks_both_drivers_without_saving(self):
        request = AmbulanceReturnRequest.from_dict(dict(
            self.request().to_dict(), case_address="測試", case_time="2258", two_vehicle=True,
            vehicle_entries=[dict(vehicle="新坡92", driver="甲", patient_summary="男1名"),
                             dict(vehicle="新坡95", driver="乙", patient_summary="女1名")],
        ))
        record = dict(self.stored_duty_record(), status=request.duty_status_text + "\n3.義消 測試員")

        def match_row(row):
            data = "(^w^)".join(value.replace("\n", "<BR>") for value in row.values()) + "(^w^)"
            action = f"Submit_SetSelectedRowData(frm,'wap119.RPS04060U','{data}');"
            return runtime._match_duty_log_records({"rows": [action]}, request, request.case_id)

        rows = match_row(record)
        self.assertEqual(len(rows), 1)
        with ExitStack() as stack:
            stack.enter_context(patch.object(runtime, "_ensure_duty_login", return_value=True))
            stack.enter_context(patch.object(runtime, "_detail_with_failure_evidence", side_effect=lambda msg, *a: msg))
            query = stack.enter_context(patch.object(runtime, "_query_duty_work_logs", return_value=rows))
            add = stack.enter_context(patch.object(runtime, "_add_duty_work_log_entry"))
            save = stack.enter_context(patch.object(runtime, "_click_duty_work_log_save"))
            result = runtime._prepare_duty_work_log_form(Mock(), request, *self._artifact_paths())
            self.assertEqual(query.call_count, 2)
            add.assert_not_called()
            save.assert_not_called()
            self.assertEqual(result.status, "duty_work_log_saved", result.detail)
            runtime._verify_saved_duty_work_log(Mock(), request, {"status": record["status"]})
            for first, second, expected_ok in (
                (rows, rows, True), ([], [], False), (rows * 2, rows, False),
                (rows, [], False), (rows, rows * 2, False),
                ([dict(record, record_id="456")], rows, False),
                (rows, [dict(record, record_id="456")], False),
                (rows, [dict(record, case_id="")], False),
                (rows, [dict(record, status=record["status"].replace("95:乙", "95:丙"))], False),
                (rows, [dict(record, status=record["status"].replace("95:乙", "91:乙"))], False),
                (rows, [dict(record, work_at="1150930 22:59")], False),
                (rows, [dict(record, description="地點:其他")], False),
            ):
                query.side_effect = [first, second]
                result = runtime._prepare_duty_work_log_form(
                    Mock(), request, *self._artifact_paths(), verify_record_id="123",
                )
                self.assertEqual(result.ok, expected_ok, result.detail)
                add.assert_not_called()
                save.assert_not_called()
            query.side_effect = None
            with self.assertRaises(RuntimeError):
                runtime._verify_saved_duty_work_log(Mock(), request, {"status": "不同的處理情形"})
        with self.assertRaises(RuntimeError):
            match_row(dict(record, status=record["status"].replace("95:乙", "95:丙")))

    def test_duty_retry_existing_candidate_never_adds_another_record(self):
        result, saves, reads = self.duty_entry([{"record_id": "1"}], RuntimeError("內容尚未吻合"))
        self.assertEqual("duty_work_log_failed", result.status)
        self.assertEqual((0, 1), (saves, reads))

    def test_duty_retry_existing_verified_record_is_complete_without_save(self):
        result, saves, reads = self.duty_entry([{"record_id": "1"}])
        self.assertEqual("duty_work_log_saved", result.status)
        self.assertEqual((0, 1), (saves, reads))

    def request(self):
        return AmbulanceReturnRequest.from_dict({
            "task_id": "readback", "created_at": datetime.now().isoformat(),
            "case_id": "20260930225845015", "case_date": "2026/09/30", "case_time": "2356",
            "return_date": "2026/10/01", "return_time": "0101", "vehicle": "新坡92", "driver": "甲",
            "fuel_record": {"enabled": True, "date": "20260930", "time": "2359", "driver": "甲",
                            "product": "超級柴油", "quantity": "20.1", "unit_price": "30.0"},
        })

    def fuel_entry(self, saved_rows, *, stored_amount_ok=True):
        driver = Mock()
        driver.execute_script.return_value = stored_amount_ok
        with ExitStack() as stack:
            for name, value in {"_wait_for_ppe_fuel_record_page": True, "_ensure_fuel_query_period": "2026/09",
                                "_fuel_card_labels": ["synthetic-plate"], "_click_fuel_card_register": None,
                                "_wait_for_ppe_fuel_record_detail_page": True, "_load_fuel_detail_records": None,
                                "_click_fuel_add_row": None,
                                "_fill_fuel_grid_record": None, "_assert_fuel_grid_record_present": None,
                                "_save_fuel_record_enabled": True, "_save_fuel_record_form": "存檔完成"}.items():
                stack.enter_context(patch.object(runtime, name, return_value=value))
            matcher = stack.enter_context(patch.object(runtime, "_fuel_grid_matching_row_indices", side_effect=[[], saved_rows]))
            detail = runtime._prepare_fuel_record_form(driver, self.request())
        return detail, driver, matcher.call_count

    def test_fuel_success_message_without_saved_row_remains_waiting(self):
        detail, driver, reads = self.fuel_entry([])
        self.assertIn(runtime.WAITING_CONFIRMATION_MARKER, detail)
        self.assertEqual(2, reads)
        self.assertEqual(2, driver.get.call_count)

    def test_fuel_requires_unique_persisted_row_and_correct_amount(self):
        for rows, amount in [([0, 1], True), ([0], False)]:
            with self.subTest(rows=rows, amount=amount):
                detail, _, _ = self.fuel_entry(rows, stored_amount_ok=amount)
                self.assertIn(runtime.WAITING_CONFIRMATION_MARKER, detail)

    def test_fuel_reloaded_exact_record_is_complete(self):
        detail, driver, _ = self.fuel_entry([0])
        self.assertNotIn(runtime.WAITING_CONFIRMATION_MARKER, detail)
        self.assertIn("重新查詢", detail)
        self.assertEqual(2, driver.get.call_count)

    @unittest.skipUnless(shutil.which("node"), "Node.js required for browser-script tests")
    def test_fuel_readback_executes_matcher_and_persisted_amount_checks(self):
        row = {"FCUseID": 1, "FuelDate": "20260930", "FuelTime": "2359", "DriverName": "甲",
               "FuelTypeName": "超級柴油", "FuelQty": 20.1, "FuelPrice": 30, "FuelAmount": 603}
        for override, complete in [({}, True), ({"FCUseID": 0}, False), ({"FuelAmount": 602}, False),
                                   ({"FuelTime": "2358"}, False), ({"DriverName": "乙"}, False)]:
            driver = ScriptDriver([dict(row, **override)])
            driver.get = Mock()
            with self.subTest(override=override), patch.object(runtime, "_wait_for_ppe_fuel_record_page", return_value=True), \
                 patch.object(runtime, "_ensure_fuel_query_period", return_value="2026/09"), \
                 patch.object(runtime, "_fuel_card_labels", return_value=["synthetic"]), \
                 patch.object(runtime, "_click_fuel_card_register"), \
                 patch.object(runtime, "_wait_for_ppe_fuel_record_detail_page", return_value=True), \
                 patch.object(runtime, "_load_fuel_detail_records"):
                detail = runtime._verified_save_detail("加油", "", lambda: runtime._verify_saved_fuel_record(driver, self.request()))
            self.assertEqual(complete, runtime.WAITING_CONFIRMATION_MARKER not in detail)
            driver.get.assert_called_once()

    def disinfection_entry(self, stored_items):
        driver = Mock()
        driver.execute_script.return_value = stored_items
        with ExitStack() as stack:
            for name in ["_switch_to_disinfection_content_if_present", "_wait_for_disinfection_query_fields",
                         "_save_disinfection_progress_artifacts", "_assert_disinfection_not_login",
                         "_set_disinfection_query_date", "_wait_for_disinfection_query_completed",
                         "_wait_for_disinfection_detail_ready"]:
                stack.enter_context(patch.object(runtime, name))
            for name, value in {"_click_disinfection_query": True, "_open_disinfection_detail_for_case": True,
                                "_set_disinfection_item_statuses": 8, "_save_disinfection_record_enabled": True,
                                "_click_disinfection_save": True,
                                "_wait_for_disinfection_save_confirmations": ["存檔完成"]}.items():
                stack.enter_context(patch.object(runtime, name, return_value=value))
            detail = runtime._prepare_disinfection_record(driver, self.request(), Path("."))
        return detail, driver

    def test_disinfection_success_message_without_persisted_items_remains_waiting(self):
        detail, driver = self.disinfection_entry(False)
        self.assertIn(runtime.WAITING_CONFIRMATION_MARKER, detail)
        self.assertEqual(2, driver.get.call_count)

    def test_disinfection_reopens_accepted_time_vehicle_record_and_checks_items(self):
        detail, driver = self.disinfection_entry(True)
        self.assertNotIn(runtime.WAITING_CONFIRMATION_MARKER, detail)
        self.assertIn("重新查詢", detail)
        self.assertEqual(2, driver.get.call_count)

    @unittest.skipUnless(shutil.which("node"), "Node.js required for browser-script tests")
    def test_disinfection_readback_executes_saved_item_checks(self):
        request = self.request()
        ids = runtime._disinfection_item_ids(runtime._effective_disinfection_items(request.disinfection_items))
        for wrong_value in [None, "0", "missing"]:
            elements = {f"_selIVBALL_{identity}": {"value": "1"} for identity in ids}
            if wrong_value == "missing":
                del elements[f"_selIVBALL_{ids[0]}"]
            elif wrong_value is not None:
                elements[f"_selIVBALL_{ids[0]}"]["value"] = wrong_value
            driver = FormScriptDriver(elements)
            with self.subTest(wrong_value=wrong_value), ExitStack() as stack:
                for name in ["_switch_to_disinfection_content_if_present", "_wait_for_disinfection_query_fields",
                             "_assert_disinfection_not_login", "_set_disinfection_query_date",
                             "_wait_for_disinfection_query_completed", "_wait_for_disinfection_detail_ready"]:
                    stack.enter_context(patch.object(runtime, name))
                stack.enter_context(patch.object(runtime, "_click_disinfection_query", return_value=True))
                stack.enter_context(patch.object(runtime, "_open_disinfection_detail_for_case", return_value=True))
                detail = runtime._verified_save_detail("消毒", "", lambda: runtime._verify_saved_disinfection_record(driver, request))
            self.assertEqual(wrong_value is None, runtime.WAITING_CONFIRMATION_MARKER not in detail)


if __name__ == "__main__":
    unittest.main()
