import json
import shutil
import subprocess
import unittest
from unittest.mock import patch

from selenium.common.exceptions import TimeoutException

from ambulance_bot import selenium_local as runtime
from tests import test_vehicle_mileage_backfill as backfill


class MileageDetailDriver:
    def __init__(self, phases):
        self.phases = list(phases)
        self.current_url = "https://ppe.tyfd.gov.tw/CarRecord/List"

    def get(self, url):
        self.current_url = url

    def find_elements(self, by, selector):
        return []

    def execute_script(self, script, *args):
        if "return Boolean" in script:
            return True
        phase = self.phases.pop(0) if len(self.phases) > 1 else self.phases[0]
        harness = """
        const input = JSON.parse(require('fs').readFileSync(0, 'utf8'));
        const phase = input.phase;
        const rows = phase.rows.map(row => ({...row, toJSON() {return {...row};}}));
        const source = {data: () => rows, total: () => phase.total ?? rows.length,
          _requestInProgress: !!phase.pending};
        const grid = {dataSource: source};
        global.document = {readyState: phase.loading ? 'loading' : 'complete'};
        global.$ = global.jQuery = () => ({data: () => grid});
        jQuery.active = phase.active || 0;
        global.window = {$, jQuery};
        if (!phase.missing_payload) global.recordList = phase.server_rows || phase.rows;
        const value = new Function(input.script)(...input.args);
        process.stdout.write(JSON.stringify({value}));
        """
        result = subprocess.run([shutil.which("node"), "-e", harness],
                                input=json.dumps(dict(script=script, args=args, phase=phase)),
                                text=True, capture_output=True, encoding="utf-8", check=True)
        return json.loads(result.stdout)["value"]


@unittest.skipUnless(shutil.which("node"), "Node.js required for browser-script tests")
class MileageDetailLoadingTests(unittest.TestCase):
    def load(self, phases):
        driver = MileageDetailDriver(phases)
        real_wait = runtime.WebDriverWait

        def select(current, label):
            current.current_url = "https://ppe.tyfd.gov.tw/CarRecord/Edit?id=1524&period=2026/09"

        with patch.object(runtime, "WebDriverWait", side_effect=lambda d, t: real_wait(d, 0.25, poll_frequency=0.001)), \
             patch.object(runtime, "_wait_for_ppe_vehicle_mileage_page", return_value=True), \
             patch.object(runtime, "_select_daily_vehicle_mileage_month"), \
             patch.object(runtime, "_select_vehicle_record", side_effect=select), \
             patch.object(runtime, "vehicle_mileage_record_label", return_value="KES-5922"), \
             patch.object(runtime.EC, "element_to_be_clickable", return_value=lambda d: type("Button", (), {"click": lambda s: None})()):
            return runtime._load_vehicle_mileage_month(driver, backfill.MileageBackfillTests().request(), "2026/09")

    def test_loading_empty_grid_does_not_hide_persisted_previous_record(self):
        before = backfill.record(1, "0800", "0900", 9980, 10000)
        for phase in ({"loading": True}, {"active": 1}, {"pending": True}):
            with self.subTest(phase=phase):
                rows = self.load([dict(phase, rows=[]), {"rows": [before]}])
                self.assertEqual([before], rows)

    def test_unfinished_query_never_becomes_empty_history(self):
        with self.assertRaises(TimeoutException):
            self.load([{"active": 1, "rows": []}])

    def test_completed_empty_month_is_still_valid(self):
        self.assertEqual([], self.load([{"rows": []}]))

    def test_incomplete_history_remains_blocked(self):
        with self.assertRaises(runtime.WebDriverException):
            self.load([{"rows": [], "total": 1}])

    def test_grid_must_match_the_server_rendered_history_payload(self):
        before = backfill.record(1, "0800", "0900", 9980, 10000)
        for phase in [{"rows": [], "server_rows": [before]},
                      {"rows": [dict(before, Id=2)], "server_rows": [before]},
                      {"rows": [], "missing_payload": True}]:
            with self.subTest(phase=phase), self.assertRaises(runtime.WebDriverException):
                self.load([phase])


class MileageMonthRestoreTests(unittest.TestCase):
    class Driver:
        def __init__(self, *, never_ready=False):
            self.current_url = ""
            self.period = "2026/12"
            self.restore_pending = True
            self.never_ready = never_ready
            self.query_clicks = 0
            self.vehicle_clicks = 0

        def get(self, url):
            self.current_url = url

        def finish_restore(self):
            if self.restore_pending and not self.never_ready:
                self.period = "2026/12"
                self.restore_pending = False

        def execute_script(self, script, *args):
            if "targetMonth" in script:
                self.period = args[0]
                return {"ok": True, "value": self.period}
            if "recordList" in script:
                return {"rows": []}
            if "readyState" in script:
                if self.restore_pending:
                    self.finish_restore()
                    return False
                return True
            if "return Boolean" in script:
                return True
            raise AssertionError("unexpected browser script")

        def find_element(self, by, selector):
            if by != runtime.By.CSS_SELECTOR or "#QueryForm button[onclick='Query()']" not in selector.split(", "):
                raise AssertionError("unexpected query button")
            driver = self

            class QueryButton:
                def is_displayed(self):
                    return True

                def is_enabled(self):
                    return True

                def click(self):
                    driver.finish_restore()
                    driver.query_clicks += 1

            return QueryButton()

        def find_elements(self, by, selector):
            if selector == "#grid tbody":
                return []
            if by != runtime.By.XPATH or "TEST-1234" not in selector:
                return []
            driver = self

            class VehicleButton:
                def click(self):
                    driver.finish_restore()
                    driver.vehicle_clicks += 1
                    driver.current_url = (
                        "https://ppe.tyfd.gov.tw/CarRecord/Edit?id=1&period=" + driver.period
                    )

            return [VehicleButton()]

    def run_with_page(self, driver, action):
        real_wait = runtime.WebDriverWait
        with patch.object(runtime, "WebDriverWait", side_effect=lambda d, t: real_wait(d, 0.03, poll_frequency=0.001)), \
             patch.object(runtime, "_wait_for_ppe_vehicle_mileage_page", return_value=True), \
             patch.object(runtime, "vehicle_mileage_record_label", return_value="TEST-1234"):
            return action()

    def test_entry_history_selects_requested_month_after_delayed_restore(self):
        driver = self.Driver()
        rows = self.run_with_page(driver, lambda: runtime._load_vehicle_mileage_month(
            driver, backfill.MileageBackfillTests().request(), "2026/11"
        ))
        self.assertEqual([], rows)
        self.assertEqual(["2026/11"], runtime.parse_qs(runtime.urlsplit(driver.current_url).query)["period"])

    def test_daily_mileage_selects_requested_month_after_delayed_restore(self):
        driver = self.Driver()
        with patch.object(runtime, "_extract_latest_vehicle_mileage_record", return_value={"mileage": "10020"}):
            result = self.run_with_page(driver, lambda: runtime._read_daily_vehicle_mileage_for_month(
                driver, {"ppe_name": "TEST-1234"}, "2026/11"
            ))
        self.assertEqual("10020", result["mileage"])
        self.assertEqual(["2026/11"], runtime.parse_qs(runtime.urlsplit(driver.current_url).query)["period"])

    def test_unfinished_initial_query_never_opens_or_changes_a_record(self):
        driver = self.Driver(never_ready=True)
        with self.assertRaises(TimeoutException):
            self.run_with_page(driver, lambda: runtime._load_vehicle_mileage_month(
                driver, backfill.MileageBackfillTests().request(), "2026/11"
            ))
        self.assertEqual(0, driver.query_clicks)
        self.assertEqual(0, driver.vehicle_clicks)

    @unittest.skipUnless(shutil.which("node"), "Node.js required for browser-script tests")
    def test_month_switch_requires_loaded_page_idle_requests_and_initial_grid(self):
        phases = [
            {"ready": "loading", "jquery": True, "active": 0, "grid": True},
            {"ready": "complete", "jquery": False, "active": 0, "grid": True},
            {"ready": "complete", "jquery": True, "active": 1, "grid": True},
            {"ready": "complete", "jquery": True, "active": 0, "grid": False},
            {"ready": "complete", "jquery": True, "active": 0, "grid": True},
        ]

        class Driver:
            def __init__(self):
                self.checks = 0
                self.selected = ""

            def execute_script(self, script, *args):
                if args:
                    self.selected = args[0]
                    return {"ok": True, "value": self.selected}
                phase = phases[min(self.checks, len(phases) - 1)]
                self.checks += 1
                harness = """
                const input = JSON.parse(require('fs').readFileSync(0, 'utf8'));
                global.document = {readyState: input.phase.ready};
                global.jQuery = () => ({data: () => input.phase.grid ? {} : null});
                jQuery.active = input.phase.active;
                global.window = {jQuery: input.phase.jquery ? jQuery : null};
                const value = new Function(input.script)();
                process.stdout.write(JSON.stringify({value: Boolean(value)}));
                """
                result = subprocess.run([shutil.which("node"), "-e", harness],
                                        input=json.dumps(dict(script=script, phase=phase)),
                                        text=True, capture_output=True, encoding="utf-8", check=True)
                return json.loads(result.stdout)["value"]

        driver = Driver()
        real_wait = runtime.WebDriverWait
        with patch.object(runtime, "WebDriverWait", side_effect=lambda d, t: real_wait(d, 2, poll_frequency=0.001)):
            runtime._select_daily_vehicle_mileage_month(driver, "2026/11")
        self.assertEqual(len(phases), driver.checks)
        self.assertEqual("2026/11", driver.selected)

    def test_month_mismatch_reports_expected_and_actual_months(self):
        driver = self.Driver()
        driver.current_url = "https://ppe.tyfd.gov.tw/CarRecord/Edit?id=1&period=2026/12"
        with self.assertRaises(runtime.WebDriverException) as caught:
            runtime._wait_for_vehicle_mileage_detail(driver, "2026/11")
        self.assertIn("2026/11", str(caught.exception))
        self.assertIn("2026/12", str(caught.exception))

    def test_month_mismatch_does_not_include_unexpected_url_data(self):
        driver = self.Driver()
        driver.current_url = "https://ppe.tyfd.gov.tw/CarRecord/Edit?id=private&period=private"
        with self.assertRaises(runtime.WebDriverException) as caught:
            runtime._wait_for_vehicle_mileage_detail(driver, "2026/11")
        self.assertIn("格式不符", str(caught.exception))
        self.assertNotIn("private", str(caught.exception))


class MileageHistoryRecoveryTests(unittest.TestCase):
    def conflict_request(self):
        request = backfill.MileageBackfillTests().request()
        request.service_type, request.vehicle = "disaster", "新坡11"
        request.case_date, request.case_time = "2026/10/20", "1636"
        request.return_date, request.return_time = "2026/10/20", "1713"
        request.mileage = "35444"
        return request

    def conflict_rows(self):
        before = backfill.record(41, "1509", "1612", 35431, 35441, "2026/10")
        before.update(StartDay="20261020", EndDay="20261020")
        current = backfill.record(42, "1636", "1714", 35441, 35444, "2026/10")
        current.update(StartDay="20261020", EndDay="20261020")
        return before, current

    def test_overlap_rechecks_case_month_and_names_the_conflicting_record(self):
        before, conflict = self.conflict_rows()
        conflict.update(StartTime="1600", EndTime="1800")
        with patch.object(runtime, "_vehicle_mileage_history", return_value=[before, conflict]), \
             patch.object(runtime, "_load_vehicle_mileage_month", return_value=[before, conflict]) as load, \
             patch.object(runtime, "_write_vehicle_mileage_backfill") as write, \
             patch.object(runtime, "_save_vehicle_mileage_form") as save:
            with self.assertRaises(runtime.WebDriverException) as caught:
                runtime._add_vehicle_mileage_record(object(), self.conflict_request())
        load.assert_called_once()
        self.assertEqual("2026/10", load.call_args.args[2])
        for expected in ("新坡11", "紀錄 42", "2026/10/20 16:00", "2026/10/20 18:00"):
            self.assertIn(expected, str(caught.exception))
        write.assert_not_called()
        save.assert_not_called()

    def test_stale_overlap_can_recover_after_requery_without_overwriting_any_record(self):
        before, conflict = self.conflict_rows()
        conflict.update(StartTime="1600", EndTime="1800")
        with patch.object(runtime, "_vehicle_mileage_history", return_value=[before, conflict]), \
             patch.object(runtime, "_load_vehicle_mileage_month", return_value=[before]), \
             patch.object(runtime, "_write_vehicle_mileage_backfill") as write, \
             patch.object(runtime, "_save_vehicle_mileage_enabled", return_value=False), \
             patch.object(runtime, "_save_vehicle_mileage_form") as save:
            detail = runtime._add_vehicle_mileage_record(object(), self.conflict_request())
        self.assertIn("未按儲存", detail)
        self.assertEqual("35441", write.call_args.args[2]["start_mileage"])
        self.assertIsNone(write.call_args.args[2]["existing"])
        save.assert_not_called()

    def test_existing_record_difference_is_rechecked_and_reports_only_the_conflicting_field(self):
        before, current = self.conflict_rows()
        with patch.object(runtime, "_vehicle_mileage_history", return_value=[before, current]), \
             patch.object(runtime, "_load_vehicle_mileage_month", return_value=[before, current]) as load, \
             patch.object(runtime, "_write_vehicle_mileage_backfill") as write, \
             patch.object(runtime, "_save_vehicle_mileage_form") as save:
            with self.assertRaises(runtime.WebDriverException) as caught:
                runtime._add_vehicle_mileage_record(object(), self.conflict_request())
        load.assert_called_once()
        for expected in ("新坡11", "紀錄 42", "返隊時間", "2026/10/20 17:14", "2026/10/20 17:13"):
            self.assertIn(expected, str(caught.exception))
        self.assertNotIn("駕駛人：", str(caught.exception))
        write.assert_not_called()
        save.assert_not_called()

    def request(self):
        request = backfill.MileageBackfillTests().request()
        request.case_date, request.case_time = "2026/10/08", "2234"
        request.return_date, request.return_time = "2026/10/09", "0027"
        request.mileage = "25117"
        return request

    def rows(self):
        september = backfill.record(1, "0900", "1000", 25100, 25159)
        september.update(StartDay="20260930", EndDay="20260930")
        october = backfill.record(2, "0900", "1029", 25090, 25095, "2026/10")
        october.update(StartDay="20261008", EndDay="20261008")
        return september, october

    def test_previous_month_end_above_refreshed_trip_stops_without_writing(self):
        september, october = self.rows()
        with patch.object(runtime, "_vehicle_mileage_history", return_value=[september]), \
             patch.object(runtime, "_load_vehicle_mileage_month", return_value=[october]) as load, \
             patch.object(runtime, "_write_vehicle_mileage_backfill") as write, \
             patch.object(runtime, "_save_vehicle_mileage_form") as save:
            with self.assertRaisesRegex(runtime.WebDriverException, "PPE 里程倒退 64 公里（紀錄 2）"):
                runtime._add_vehicle_mileage_record(object(), self.request())
        load.assert_called_once()
        write.assert_not_called()
        save.assert_not_called()

    def test_invalid_plan_refreshes_case_month_before_deciding_history_is_wrong(self):
        september, october = self.rows()
        # Missing October initially creates a 327 km gap. The refreshed, continuous trips are valid.
        september.update(StartMileage=24780, EndMileage=24790, Mileage=10)
        trip = dict(october, Id=3, StartTime="0700", EndTime="0800", StartMileage=24790,
                    EndMileage=25090, Mileage=300)
        with patch.object(runtime, "_vehicle_mileage_history", return_value=[september]), \
             patch.object(runtime, "_load_vehicle_mileage_month", return_value=[october, trip]), \
             patch.object(runtime, "_write_vehicle_mileage_backfill") as write, \
             patch.object(runtime, "_save_vehicle_mileage_enabled", return_value=False):
            detail = runtime._add_vehicle_mileage_record(object(), self.request())
        self.assertIn("未按儲存", detail)
        self.assertEqual("25095", write.call_args.args[2]["start_mileage"])

    def test_real_mileage_conflict_still_stops_after_fresh_case_query(self):
        september, october = self.rows()
        october.update(EndMileage=25159, Mileage=69)
        with patch.object(runtime, "_vehicle_mileage_history", return_value=[september]), \
             patch.object(runtime, "_load_vehicle_mileage_month", return_value=[october]), \
             patch.object(runtime, "_write_vehicle_mileage_backfill") as write, \
             patch.object(runtime, "_save_vehicle_mileage_form") as save:
            with self.assertRaisesRegex(runtime.WebDriverException, "2026/10/08 10:29、紀錄 2、結束里程 25159"):
                runtime._add_vehicle_mileage_record(object(), self.request())
        write.assert_not_called()
        save.assert_not_called()

    def test_cancel_stops_before_refresh_and_any_write(self):
        september, _ = self.rows()
        with patch.object(runtime, "_vehicle_mileage_history", return_value=[september]), \
             patch.object(runtime, "_load_vehicle_mileage_month") as load, \
             patch.object(runtime, "_write_vehicle_mileage_backfill") as write:
            with self.assertRaises(runtime.TaskCancellationError):
                runtime._add_vehicle_mileage_record(object(), self.request(),
                    cancel_check=lambda: (_ for _ in ()).throw(runtime.TaskCancellationError("cancelled")))
        load.assert_not_called()
        write.assert_not_called()

    def test_cancel_during_final_refresh_stops_before_filling_the_grid(self):
        before = backfill.record(1, "0800", "0900", 9980, 10000)
        cancelled = [False]

        def refresh(*args):
            cancelled[0] = True
            return [before]

        def check():
            if cancelled[0]:
                raise runtime.TaskCancellationError("cancelled")

        with patch.object(runtime, "_vehicle_mileage_history", return_value=[before]), \
             patch.object(runtime, "_load_vehicle_mileage_month", side_effect=refresh), \
             patch.object(runtime, "_write_vehicle_mileage_backfill") as write, \
             patch.object(runtime, "_save_vehicle_mileage_enabled", return_value=False):
            with self.assertRaises(runtime.TaskCancellationError):
                runtime._add_vehicle_mileage_record(object(), backfill.MileageBackfillTests().request(), cancel_check=check)
        write.assert_not_called()
