from datetime import datetime
import unittest
from unittest.mock import Mock, patch

from ambulance_bot import selenium_local as runtime
from ambulance_bot.models import AmbulanceReturnRequest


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
        return str(raised.exception)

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
        recent = dict(old, Id=42, StartDay="20261024", EndDay="20261024", EndMileage=8460)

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
