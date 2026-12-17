from datetime import datetime
import unittest
from unittest.mock import Mock, patch

from ambulance_bot import selenium_local as runtime
from ambulance_bot.models import AmbulanceReturnRequest
from ambulance_bot.site_diagnostics import diagnostic_payload


class MileageConflictDetailsTests(unittest.TestCase):
    def request(self, **changes):
        values = dict(task_id="conflict-detail", created_at=datetime(2026, 10, 24), raw_text="",
                      service_type="disaster", vehicle="新坡11", driver="甲", mileage="35477",
                      case_date="2026/10/24", case_time="1336", return_date="2026/10/24",
                      return_time="1409", case_address="測試地點")
        return AmbulanceReturnRequest(**{**values, **changes})

    def blocked_detail(self, request, rows):
        with patch.object(runtime, "_vehicle_mileage_history", return_value=rows), \
             patch.object(runtime, "_load_vehicle_mileage_month", return_value=rows), \
             patch.object(runtime, "_write_vehicle_mileage_backfill") as write, \
             patch.object(runtime, "_save_vehicle_mileage_form") as save:
            with self.assertRaises(runtime.WebDriverException) as raised:
                runtime._add_vehicle_mileage_record(object(), request)
        write.assert_not_called()
        save.assert_not_called()
        detail = str(raised.exception)
        if "PPE " in detail:
            diagnosis = diagnostic_payload("vehicle_mileage", "vehicle_mileage_failed", detail)
            self.assertEqual("mileage_sequence", diagnosis["exception_type"])
            self.assertIn("紀錄 ", diagnosis["failure_reason"])
            self.assertIn("已停止寫入", diagnosis["failure_reason"])
        return detail

    def reversed_history(self):
        first = dict(Id=40, StartDay="20261024", StartTime="0803", EndDay="20261024",
                     EndTime="0905", StartMileage=8727, EndMileage=8744, month="2026/10")
        second = dict(first, Id=42, StartTime="0920", EndTime="0955", StartMileage=7844, EndMileage=7854)
        return first, second

    def test_ppe_regression_precedes_gap_errors_and_stops_even_below_limit(self):
        first, second = self.reversed_history()
        for end in (7854, 8734):
            with self.subTest(end=end):
                row = dict(second, StartMileage=end - 10, EndMileage=end)
                detail = self.blocked_detail(self.request(service_type="ems", mileage="8785"), [row, first])
                for expected in (f"PPE 里程倒退 {8744 - end} 公里", "紀錄 42", "09:05", "8744", "09:55", str(end)):
                    self.assertIn(expected, detail)

    def test_impossible_prior_trip_and_inconsistent_join_are_identified(self):
        first, second = self.reversed_history()
        for rows, warning in (
            ([dict(second, StartMileage=7890)], "PPE 里程倒退 36 公里"),
            ([dict(second, EndMileage=8155)], "PPE 單趟行駛 311 公里"),
            ([first, dict(second, StartMileage=8749, EndMileage=8754)], "PPE 里程未銜接 5 公里"),
        ):
            with self.subTest(warning=warning):
                detail = self.blocked_detail(self.request(service_type="ems", mileage="8785"), rows)
                self.assertIn(warning, detail)
                self.assertIn("紀錄 42", detail)

    def test_changed_history_on_refresh_cannot_fall_through_to_estimated_start(self):
        rows = list(self.reversed_history())
        with patch.object(runtime, "_vehicle_mileage_history", side_effect=[rows, []]) as history, \
             patch.object(runtime, "_write_vehicle_mileage_backfill") as write, \
             patch.object(runtime, "_save_vehicle_mileage_form") as save:
            with self.assertRaisesRegex(runtime.WebDriverException, "重查前後里程不一致"):
                runtime._add_vehicle_mileage_record(object(), self.request(service_type="ems", mileage="8785"))
        self.assertEqual(2, history.call_count)
        write.assert_not_called()
        save.assert_not_called()

    def test_edit_cannot_bypass_an_abnormal_ppe_row(self):
        first, second = self.reversed_history()
        bad = dict(second, StartMileage=8744, EndMileage=8740)
        previous = self.request(service_type="ems", case_time="0920", return_time="0955", mileage="8740")
        current = self.request(service_type="ems", case_time="0920", return_time="0955", mileage="8754")
        with patch.object(runtime, "_vehicle_mileage_history", return_value=[first, bad]), \
             patch.object(runtime, "_write_vehicle_mileage_backfill") as write, \
             patch.object(runtime, "_save_vehicle_mileage_form") as save:
            with self.assertRaisesRegex(runtime.WebDriverException, "PPE 里程倒退 4 公里"):
                runtime._add_vehicle_mileage_record(object(), current, previous_request=previous)
        write.assert_not_called()
        save.assert_not_called()

    def test_backfill_cannot_change_an_abnormal_following_row_in_another_month(self):
        first, second = self.reversed_history()
        after = dict(second, StartDay="20261101", EndDay="20261101", StartMileage=8900,
                     EndMileage=8800, month="2026/11")
        detail = self.blocked_detail(self.request(service_type="ems", mileage="8785"), [first, after])
        self.assertIn("PPE 里程倒退 100 公里", detail)

    def test_backfill_stops_if_following_start_is_not_explained_by_the_case(self):
        first, second = self.reversed_history()
        after = dict(second, StartTime="1500", EndTime="1530", StartMileage=8760, EndMileage=8790)
        detail = self.blocked_detail(self.request(service_type="ems", mileage="8785"), [first, after])
        self.assertIn("PPE 里程未銜接 16 公里", detail)
        self.assertIn("紀錄 42", detail)

    def test_old_resolved_reversal_does_not_block_later_consistent_trips(self):
        first, second = self.reversed_history()
        a = dict(second, Id=43, StartTime="1010", EndTime="1030", StartMileage=8754, EndMileage=8760)
        b = dict(second, Id=44, StartTime="1110", EndTime="1130", StartMileage=8760, EndMileage=8770)
        plan = runtime._vehicle_mileage_entry_plan(self.request(mileage="8785"), [a, first, b, second], None)
        self.assertEqual("8770", plan["start_mileage"])

    def test_inconsistent_distance_in_following_trip_cannot_be_repaired_by_backfill(self):
        first, second = self.reversed_history()
        after = dict(second, StartTime="1500", EndTime="1530", StartMileage=8744, EndMileage=8794, Mileage=999)
        detail = self.blocked_detail(self.request(service_type="ems", mileage="8785"), [first, after])
        for expected in ("PPE 行駛距離不符", "紀錄 42", "登載 999 公里", "起訖相差 50 公里"):
            self.assertIn(expected, detail)

    def test_gap_reports_actual_latest_predecessor_and_blocks_write(self):
        latest = dict(Id=42, StartDay="20261024", StartTime="0900", EndDay="20261024",
                      EndTime="1000", StartMileage=8040, EndMileage=8100, month="2026/10")
        older = dict(latest, Id=39, StartTime="0700", EndTime="0800", EndMileage=8040)
        detail = self.blocked_detail(self.request(service_type="ems", mileage="8501"), [latest, older])
        for expected in ("300 公里", "紀錄 42", "2026/10/24 10:00", "8100", "8501", "401 公里"):
            self.assertIn(expected, detail)

    def test_gap_recheck_must_not_discard_history_and_invent_start(self):
        row = dict(Id=42, StartDay="20261024", StartTime="0900", EndDay="20261024",
                   EndTime="1000", StartMileage=8040, EndMileage=8100, month="2026/10")
        with patch.object(runtime, "_vehicle_mileage_history", return_value=[row]), \
             patch.object(runtime, "_load_vehicle_mileage_month", return_value=[]), \
             patch.object(runtime, "_save_vehicle_mileage_enabled", return_value=False), \
             patch.object(runtime, "_write_vehicle_mileage_backfill") as write:
            with self.assertRaisesRegex(runtime.WebDriverException, "重查.*紀錄 42"):
                runtime._add_vehicle_mileage_record(object(), self.request(service_type="ems", mileage="8501"))
            write.assert_not_called()

    def test_remote_driver_without_chrome_commands_still_checks_history(self):
        class Remote:
            def execute_cdp_cmd(self, *args):
                raise AssertionError("remote session does not support CDP")

        with patch.object(runtime, "_vehicle_mileage_history", side_effect=runtime.WebDriverException("查詢失敗")):
            with self.assertRaisesRegex(runtime.WebDriverException, "查詢失敗"):
                runtime._add_vehicle_mileage_record(Remote(), self.request())

    def test_uncached_history_selects_recent_record_before_writing(self):
        class Browser:
            enabled = False
            disabled = False

            def execute_cdp_cmd(self, method, params):
                if method == "Network.enable":
                    self.enabled = True
                if method == "Network.setCacheDisabled" and self.enabled:
                    self.disabled = params["cacheDisabled"]

        browser = Mock(spec=runtime.webdriver.Chrome)
        state = Browser()
        browser.execute_cdp_cmd.side_effect = state.execute_cdp_cmd
        old = dict(Id=41, StartDay="20261023", StartTime="0900", EndDay="20261023",
                   EndTime="1000", StartMileage=8040, EndMileage=8100, month="2026/10")
        # A valid 300 km predecessor must still override the stale 401 km gap.
        recent = dict(old, Id=42, StartDay="20261024", EndDay="20261024", StartMileage=8100, EndMileage=8400)

        def load(*args):
            return [recent, old] if state.disabled else [old]

        with patch.object(runtime, "_vehicle_mileage_history", side_effect=load), \
             patch.object(runtime, "_load_vehicle_mileage_month", side_effect=load), \
             patch.object(runtime, "_save_vehicle_mileage_enabled", return_value=False), \
             patch.object(runtime, "_write_vehicle_mileage_backfill") as write:
            runtime._add_vehicle_mileage_record(browser, self.request(service_type="ems", mileage="8501"))
            self.assertEqual(42, write.call_args.args[2]["previous"]["Id"])
        self.assertFalse(state.disabled)

    def test_lower_than_predecessor_reports_case_and_official_record_for_the_car(self):
        before = dict(Id=180820, StartDay="20261024", StartTime="0933", EndDay="20261024",
                      EndTime="1002", StartMileage=35474, EndMileage=35480, Mileage=6,
                      Destination="其他地點", month="2026/10")
        detail = self.blocked_detail(self.request(), [before])
        for expected in ("本案結束里程小於前一筆結束里程", "新坡11", "13:36", "14:09",
                         "2026/10/24 10:02", "180820", "35480", "35477"):
            self.assertIn(expected, detail)

    def test_historical_case_above_following_end_reports_both_mileages_and_record(self):
        before = dict(Id=10, StartDay="20261023", StartTime="1204", EndDay="20261023",
                      EndTime="1257", StartMileage=35444, EndMileage=35465, Mileage=21,
                      Destination="其他地點", month="2026/10")
        following = dict(Id=20, StartDay="20261024", StartTime="0933", EndDay="20261024",
                         EndTime="0953", StartMileage=35465, EndMileage=35467, Mileage=2,
                         Destination="另一地點", month="2026/10")
        request = self.request(case_time="0837", return_time="0928", mileage="35481")
        detail = self.blocked_detail(request, [before, following])
        for expected in ("本案結束里程超過後一筆結束里程", "新坡11", "08:37", "09:28",
                         "2026/10/24 09:33", "09:53", "紀錄 20", "35467", "35481"):
            self.assertIn(expected, detail)


if __name__ == "__main__":
    unittest.main()
