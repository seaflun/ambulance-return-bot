import json
import inspect
import os
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

import ambulance_bot.selenium_local as selenium_local_module
from ambulance_bot.models import AmbulanceReturnRequest
from ambulance_bot.selenium_local import (
    _attach_case_form_details,
    _assert_disinfection_not_login,
    _click_disinfection_query,
    _click_disinfection_save,
    _click_case_choose,
    _click_fuel_card_register,
    _click_save_control,
    _click_vehicle_mileage_save,
    _create_driver,
    _disinfection_query_date,
    _duty_login_credential_attempts,
    _ensure_duty_login,
    _ensure_fuel_query_period,
    _fill_fuel_grid_record,
    _fill_vehicle_grid_values,
    _fuel_card_labels,
    _fuel_query_period,
    _fuel_query_results_refreshed,
    _id_number_from_cases_for_credential,
    _is_ppe_fuel_record_page,
    lookup_synced_credential_id_number,
    _open_disinfection_detail_for_case,
    _ppe_option_names,
    _ppe_option_records_from_script,
    _ppe_option_value,
    _set_disinfection_query_date,
    _ensure_ppe_vehicle_mileage_session,
    _create_local_driver_with_retry,
    _ppe_credentials,
    _prepare_duty_work_log_form,
    _previous_case_details,
    _profile_dir,
    cleanup_stale_selenium_profiles,
    _resolve_end_mileage,
    _set_case_query_date_range,
    _save_duty_work_log_enabled,
    _save_disinfection_probe_enabled,
    _save_disinfection_record_enabled,
    _save_vehicle_mileage_enabled,
    _select_vehicle_record,
    _vehicle_mileage_previous_request,
    _vehicle_mileage_driver_value,
    _vehicle_mileage_values,
    _wait_for_fuel_driver_value,
    _write_json_atomic,
    run_disinfection_task,
    run_fuel_record_task,
    run_local_selenium_task,
    run_vehicle_mileage_task,
    selenium_enabled,
)
from ambulance_bot.duty_credentials import load_synced_worker_credential, save_credential_sync_payload, save_duty_automation_credentials
from ambulance_bot.duty_credentials import DutyCredential


class SeleniumLocalTests(unittest.TestCase):
    def test_two_car_patient_lines(self):
        from ambulance_bot.selenium_work_log import _ems_work_log_identity
        record = dict(work_at="1160102 14:14", description="地點：測試路",
                      status="1.新坡92:甲 新坡95:乙\n2.新坡92:男1名 新坡95:女1名")
        expected = {("新坡92", "甲"), ("新坡95", "乙")}
        for separator in ("\n", " ", ""):
            row = dict(record, status=record["status"].replace("\n", separator))
            self.assertEqual(_ems_work_log_identity(row, {"新坡92", "新坡95"})[2], expected)
            row["status"] = row["status"].replace("95:乙", "95:丙")
            self.assertNotEqual(_ems_work_log_identity(row, {"新坡92", "新坡95"})[2], expected)

    def test_initialization_failure_only_releases_owned_driver(self):
        driver = Mock()
        driver.set_script_timeout.side_effect = RuntimeError("timeout setup")
        with patch.dict(os.environ, {"SELENIUM_REMOTE_URL":"http://example.invalid"}), \
                patch.object(selenium_local_module, "_wait_for_remote_selenium"), \
                patch.object(selenium_local_module, "_remote_browser_options"), \
                patch.object(selenium_local_module, "_create_remote_driver_with_retry", return_value=driver):
            with self.assertRaisesRegex(RuntimeError, "timeout setup"):
                selenium_local_module._create_driver(Path("."))
        driver.quit.assert_called_once_with()
        driver.reset_mock()
        with patch.dict(os.environ, {"SELENIUM_REMOTE_URL":""}), \
                patch.object(selenium_local_module, "worker_browser_in_background", return_value=False), \
                patch.object(selenium_local_module, "_connect_existing_chrome", return_value=driver):
            with self.assertRaisesRegex(RuntimeError, "timeout setup"):
                selenium_local_module._create_driver(Path("."), debugger_port=9222, attach_existing=True)
        driver.quit.assert_not_called()

    def test_vehicle_mileage_prefers_task_mileage_system_name(self):
        request = AmbulanceReturnRequest(
            task_id="task-disaster-mileage-system-name",
            created_at=datetime.now(),
            raw_text="",
            service_type="disaster",
            vehicle="新坡11",
            mileage_system_name="KEC-2608",
        )

        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(
                "KEC-2608",
                selenium_local_module.vehicle_mileage_record_label(request, Path(tmp)),
            )

    def test_saved_duty_edit_returns_manual_update_required_before_driver_start(self):
        request = AmbulanceReturnRequest(
            task_id="duty-update",
            created_at=datetime(2026, 7, 13, 8, 0),
            raw_text="",
            vehicle="新坡92",
        )
        context = {"previous_task": request.to_dict(), "current_task": request.to_dict()}

        with tempfile.TemporaryDirectory() as tmp, patch.object(selenium_local_module, "_create_driver") as create_driver:
            result = selenium_local_module.run_local_selenium_task(
                request,
                Path(tmp),
                update_context=context,
            )

        self.assertEqual(result.status, "duty_work_log_failed")
        self.assertIn("人工", result.detail)
        create_driver.assert_not_called()

    def test_disinfection_removed_item_returns_manual_update_required_before_driver_start(self):
        previous = AmbulanceReturnRequest(
            task_id="disinfection-update",
            created_at=datetime(2026, 7, 13, 8, 0),
            raw_text="",
            vehicle="新坡92",
            disinfection_items=["救護車體", "擔架床"],
        )
        current = AmbulanceReturnRequest.from_dict(
            {**previous.to_dict(), "disinfection_items": ["救護車體"]}
        )
        context = {"previous_task": previous.to_dict(), "current_task": current.to_dict()}

        with tempfile.TemporaryDirectory() as tmp, patch.object(selenium_local_module, "_create_driver") as create_driver:
            result = selenium_local_module.run_disinfection_task(
                current,
                Path(tmp),
                update_context=context,
            )

        self.assertEqual(result.status, "disinfection_waiting_confirmation")
        self.assertIn("人工", result.detail)
        create_driver.assert_not_called()

    def test_disinfection_case_time_change_returns_manual_update_required_before_driver_start(self):
        previous = AmbulanceReturnRequest(
            task_id="disinfection-time-update",
            created_at=datetime(2026, 7, 13, 8, 0),
            raw_text="",
            case_date="2026/07/13",
            case_time="0805",
            vehicle="新坡92",
            disinfection_items=["救護車體"],
        )
        current = AmbulanceReturnRequest.from_dict({**previous.to_dict(), "case_time": "0810"})
        context = {"previous_task": previous.to_dict(), "current_task": current.to_dict()}

        with tempfile.TemporaryDirectory() as tmp, patch.object(selenium_local_module, "_create_driver") as create_driver:
            result = selenium_local_module.run_disinfection_task(
                current,
                Path(tmp),
                update_context=context,
            )

        self.assertEqual(result.status, "disinfection_waiting_confirmation")
        self.assertIn("人工", result.detail)
        create_driver.assert_not_called()
    def test_work_log_case_match_uses_exact_case_id_when_metadata_changes(self):
        request = AmbulanceReturnRequest(
            task_id="match-exact",
            created_at=datetime(2026, 7, 13, 9, 0),
            raw_text="",
            case_id="20260713080500002",
            case_date="2026-07-13",
            case_time="0805",
            case_address="桃園市中壢區月桃路一段270巷52號",
        )
        cases = [
            {
                "case_id": "20260713080500001",
                "case_date": "1150713",
                "case_time_hhmm": "0955",
                "address": "桃園市中壢區月桃路一段270巷52號後方",
            },
            {
                "case_id": "20260713080500002",
                "case_date": "1150713",
                "case_time_hhmm": "0955",
                "address": "桃園市中壢區月桃路一段270巷52號後方",
            },
        ]

        matched = selenium_local_module._match_case_for_request(cases, request)

        self.assertIsNotNone(matched)
        self.assertEqual(matched["case_id"], request.case_id)

    def test_work_log_case_query_uses_case_id_timestamp_after_metadata_changes(self):
        request = AmbulanceReturnRequest(
            task_id="query-from-case-id",
            created_at=datetime(2026, 8, 23, 12, 0),
            raw_text="",
            case_id="20260713080500002",
            case_date="2026-08-23",
            case_time="1159",
        )

        query_start = selenium_local_module._case_query_start_at(request)

        self.assertEqual(datetime(2026, 7, 13, 8, 4), query_start)

    def test_click_case_choose_retries_when_button_is_not_ready_yet(self):
        class FakeDriver:
            def __init__(self):
                self.calls = 0

            def execute_script(self, _script, _case_id):
                self.calls += 1
                return self.calls >= 2

        driver = FakeDriver()
        with patch.object(selenium_local_module.time, "sleep"):
            self.assertTrue(_click_case_choose(driver, "20260814003659012"))
        self.assertGreaterEqual(driver.calls, 2)

    def test_work_log_case_match_does_not_fallback_when_case_id_is_unavailable(self):
        request = AmbulanceReturnRequest(
            task_id="match-missing",
            created_at=datetime(2026, 7, 13, 9, 0),
            raw_text="",
            case_id="20260713080599999",
            case_date="2026-07-13",
            case_time="0805",
            case_address="桃園市中壢區月桃路一段270巷52號",
        )
        cases = [
            {
                "case_id": "20260713080500001",
                "case_date": "1150713",
                "case_time_hhmm": "0805",
                "address": "桃園市中壢區月桃路一段270巷52號",
            }
        ]

        matched = selenium_local_module._match_case_for_request(cases, request)

        self.assertIsNone(matched)

    def test_work_log_case_match_does_not_replace_explicit_case_id(self):
        request = AmbulanceReturnRequest(
            task_id="match-conflicting-id",
            created_at=datetime(2026, 7, 14, 9, 0),
            raw_text="",
            case_id="20260713095447003",
            case_date="2026-07-13",
            case_time="2249",
            case_address="桃園市觀音區福山路三段476號",
        )
        cases = [
            {
                "case_id": "20260713095447003",
                "case_date": "1150713",
                "case_time_hhmm": "0954",
                "address": "桃園市觀音區福祥路一段333號-創傷拒送",
            },
            {
                "case_id": "20260713224929003",
                "case_date": "1150713",
                "case_time_hhmm": "2249",
                "address": "桃園市觀音區福山路三段476號-車禍拒送",
            },
        ]

        matched = selenium_local_module._match_case_for_request(cases, request)

        self.assertIsNotNone(matched)
        self.assertEqual(matched["case_id"], request.case_id)

    def test_work_log_case_match_rejects_unavailable_case_id_when_candidates_are_ambiguous(self):
        request = AmbulanceReturnRequest(
            task_id="match-ambiguous",
            created_at=datetime(2026, 7, 13, 9, 0),
            raw_text="",
            case_id="20260713080599999",
            case_date="2026-07-13",
            case_time="0805",
            case_address="桃園市中壢區月桃路一段270巷52號",
        )
        cases = [
            {
                "case_id": f"2026071308050000{index}",
                "case_date": "1150713",
                "case_time_hhmm": "0805",
                "address": "桃園市中壢區月桃路一段270巷52號",
            }
            for index in (1, 2)
        ]

        self.assertIsNone(selenium_local_module._match_case_for_request(cases, request))

    def test_work_log_case_match_ignores_candidate_address_when_case_id_matches(self):
        request = AmbulanceReturnRequest(
            task_id="match-address",
            created_at=datetime(2026, 7, 13, 9, 0),
            raw_text="",
            case_id="20260713080500002",
            case_date="2026-07-13",
            case_time="0805",
            case_address="No. 70 Zhongshan Road",
        )
        cases = [
            {
                "case_id": request.case_id,
                "case_date": "1150713",
                "case_time_hhmm": "0805",
                "address": "",
            }
        ]

        matched = selenium_local_module._match_case_for_request(cases, request)

        self.assertIsNotNone(matched)
        self.assertEqual(matched["case_id"], request.case_id)

    def test_work_log_case_match_ignores_neighboring_address_when_case_id_matches(self):
        request = AmbulanceReturnRequest(
            task_id="match-neighbor-address",
            created_at=datetime(2026, 7, 14, 9, 0),
            raw_text="",
            case_id="20260713095447003",
            case_date="2026-07-13",
            case_time="2249",
            case_address="桃園市觀音區福山路三段476號",
        )
        cases = [
            {
                "case_id": "20260713095447003",
                "case_date": "1150713",
                "case_time_hhmm": "0954",
                "address": "桃園市觀音區福祥路一段333號",
            },
            {
                "case_id": "20260713224929004",
                "case_date": "1150713",
                "case_time_hhmm": "2249",
                "address": "桃園市觀音區福山路三段476號之1",
            },
        ]

        matched = selenium_local_module._match_case_for_request(cases, request)

        self.assertIsNotNone(matched)
        self.assertEqual(matched["case_id"], request.case_id)

    def test_disinfection_selector_rejects_time_match_when_vehicle_mismatches(self):
        rows = [{"index": 0, "text": "2026/07/13 08:05:00 新坡93 明細"}]

        self.assertIsNone(selenium_local_module._select_disinfection_detail_row(rows, "0805", "新坡92"))

    def test_disinfection_candidate_uses_same_query_time_and_other_vehicle(self):
        request = AmbulanceReturnRequest(
            task_id="disinfection-candidate",
            created_at=datetime(2026, 8, 24, 20, 0),
            raw_text="",
            case_id="2026082410100319592101",
            case_date="2026-08-24",
            case_time="1959",
            vehicle="新坡92",
        )

        candidates = selenium_local_module._disinfection_vehicle_candidates(
            [
                {"index": 0, "text": "2026/08/24 19:59:21 新坡93 明細"},
                {"index": 1, "text": "2026/08/24 20:01:00 新坡91 明細"},
            ],
            request,
        )

        self.assertEqual(candidates[0]["vehicle"], "新坡93")
        self.assertEqual(candidates[0]["source"], "緊急救護消毒")
        self.assertEqual(candidates[0]["case_time"], "1959")

    def test_disinfection_candidate_requires_unique_row_on_the_right_day(self):
        request = AmbulanceReturnRequest(
            task_id="other-vehicle", created_at=datetime(2026, 8, 24, 3, 14), raw_text="",
            case_id="20260824024723001", case_date="2026-08-24", case_time="0248", vehicle="新坡92",
        )
        find = selenium_local_module._disinfection_vehicle_candidates
        row = {"index": 3, "text": "2026/08/24 02:48:07 新坡95 明細"}
        for other in ("2026/08/25 02:48:07 新坡95", "2026/08/24 02:47:20 新坡95",
                      "2026/08/24 02:48:07 新坡92", "2026/08/24 02:48:07 新坡951"):
            with self.subTest(other=other):
                self.assertEqual(find([{"text": other}], request), [])
        self.assertEqual(find([row, dict(row, index=4)], request), [])
        self.assertEqual(find([row, {"index": 4, "text": "2026/08/24 02:48:55 新坡95"}], request), [])
        exact = {"index": 8, "text": "2026/08/24 02:47:23 新坡95 明細"}
        self.assertEqual(find([row, exact], request)[0]["record_id"], "202608240247:8")

    def test_disinfection_waits_raise_when_required_page_state_never_appears(self):
        class FakeDriver:
            def execute_script(self, _script):
                return False

        for wait_function in (
            selenium_local_module._wait_for_disinfection_query_fields,
            selenium_local_module._wait_for_disinfection_query_completed,
            selenium_local_module._wait_for_disinfection_detail_ready,
        ):
            with self.subTest(wait_function=wait_function.__name__), self.assertRaises(
                selenium_local_module.TimeoutException
            ):
                wait_function(FakeDriver(), timeout=0)

    def test_disinfection_empty_query_is_reported_as_missing_case_detail(self):
        class FakeDriver:
            def execute_script(self, _script):
                return "查無資料。"

        with self.assertRaisesRegex(
            selenium_local_module.WebDriverException,
            "missing disinfection detail: query returned no data",
        ):
            selenium_local_module._wait_for_disinfection_query_completed(FakeDriver(), timeout=0.1)

    def test_disinfection_partial_item_update_stops_before_save(self):
        request = AmbulanceReturnRequest(
            task_id="partial-disinfection",
            created_at=datetime.now(),
            raw_text="",
            vehicle="新坡92",
            case_time="0805",
            disinfection_items=["救護車體", "擔架床"],
        )

        class SwitchTo:
            def default_content(self):
                pass

        class FakeDriver:
            switch_to = SwitchTo()

            def get(self, _url):
                pass

        with patch.object(selenium_local_module, "_switch_to_disinfection_content_if_present"), patch.object(
            selenium_local_module, "_wait_for_disinfection_query_fields"
        ), patch.object(selenium_local_module, "_set_disinfection_query_date"), patch.object(
            selenium_local_module, "_click_disinfection_query", return_value=True
        ), patch.object(selenium_local_module, "_wait_for_disinfection_query_completed"), patch.object(
            selenium_local_module, "_save_disinfection_progress_artifacts"
        ), patch.object(selenium_local_module, "_assert_disinfection_not_login"), patch.object(
            selenium_local_module, "_open_disinfection_detail_for_case", return_value=True
        ), patch.object(selenium_local_module, "_wait_for_disinfection_detail_ready"), patch.object(
            selenium_local_module, "_set_disinfection_item_statuses", return_value=1
        ), patch.object(selenium_local_module, "_save_disinfection_record_enabled", return_value=True), patch.object(
            selenium_local_module, "_click_disinfection_save", return_value=True
        ) as save:
            expected_count = len(selenium_local_module._effective_disinfection_items(request.disinfection_items))
            with self.assertRaisesRegex(
                selenium_local_module.WebDriverException,
                f"updated=1 expected={expected_count}",
            ):
                selenium_local_module._prepare_disinfection_record(FakeDriver(), request, Path("artifacts"))

        save.assert_not_called()

    def test_click_only_save_helpers_require_readback_after_silent_submit(self):
        class FakeDriver:
            current_url = "https://ppe.tyfd.gov.tw/CarRecord/List"
            page_source = ""

            def execute_script(self, _script, *_args):
                return True

        driver = FakeDriver()
        request = AmbulanceReturnRequest(
            task_id="save-no-confirm",
            created_at=datetime.now(),
            raw_text="",
            vehicle="新坡92",
        )
        with patch.object(selenium_local_module, "_accept_alert_if_present", return_value=""), patch.object(
            selenium_local_module, "_confirm_sweetalert_if_present", return_value=""
        ), patch.object(selenium_local_module, "_is_ppe_login_page", return_value=False), patch.object(
            selenium_local_module.time, "sleep"
        ):
            mileage = selenium_local_module._save_vehicle_mileage_form(driver)
            fuel = selenium_local_module._save_fuel_record_form(driver, request)

        self.assertIn("waiting_confirmation", mileage)
        self.assertIn("waiting_confirmation", fuel)
        self.assertIn("已填寫車輛里程", mileage)
        self.assertIn("加油已按儲存", fuel)
        self.assertEqual(
            selenium_local_module._confirmation_aware_status(
                "vehicle_mileage", mileage, save_enabled=True, prefilled_status="vehicle_mileage_prefilled"
            ),
            "vehicle_mileage_waiting_confirmation",
        )
        self.assertEqual(
            selenium_local_module._confirmation_aware_status(
                "fuel_record", fuel, save_enabled=True, prefilled_status="fuel_record_prefilled"
            ),
            "fuel_record_waiting_confirmation",
        )

    def test_click_only_save_helpers_keep_unknown_nonempty_confirmation_waiting(self):
        class FakeDriver:
            current_url = "https://ppe.tyfd.gov.tw/CarRecord/List"
            page_source = ""

            def execute_script(self, _script, *_args):
                return True

        driver = FakeDriver()
        request = AmbulanceReturnRequest(
            task_id="save-unknown-confirm",
            created_at=datetime.now(),
            raw_text="",
            vehicle="新坡92",
        )
        with patch.object(
            selenium_local_module, "_accept_alert_if_present", return_value="權限狀態不明"
        ), patch.object(
            selenium_local_module, "_confirm_sweetalert_if_present", return_value=""
        ), patch.object(
            selenium_local_module, "_is_ppe_login_page", return_value=False
        ), patch.object(selenium_local_module.time, "sleep"):
            mileage = selenium_local_module._save_vehicle_mileage_form(driver)
            fuel = selenium_local_module._save_fuel_record_form(driver, request)

        self.assertIn(selenium_local_module.WAITING_CONFIRMATION_MARKER, mileage)
        self.assertIn(selenium_local_module.WAITING_CONFIRMATION_MARKER, fuel)

    def test_vehicle_mileage_expected_update_prompt_is_saved_after_confirm(self):
        class FakeDriver:
            current_url = "https://ppe.tyfd.gov.tw/CarRecord/List"
            page_source = ""

            def execute_script(self, _script, *_args):
                return True

        prompt = "目前的里程數：54745 更新後里程數：54773 是否更新？"
        with patch.object(
            selenium_local_module,
            "_accept_alert_if_present",
            side_effect=[prompt, ""],
        ), patch.object(
            selenium_local_module,
            "_confirm_sweetalert_if_present",
            return_value="",
        ), patch.object(
            selenium_local_module,
            "_is_ppe_login_page",
            return_value=False,
        ), patch.object(selenium_local_module.time, "sleep"):
            detail = selenium_local_module._save_vehicle_mileage_form(FakeDriver())

        self.assertNotIn(selenium_local_module.WAITING_CONFIRMATION_MARKER, detail)
        self.assertIn("按下確認", detail)
        self.assertIn(prompt, detail)

    def test_vehicle_mileage_multiline_update_prompt_is_saved_after_confirm(self):
        class FakeDriver:
            current_url = "https://ppe.tyfd.gov.tw/CarRecord/List"
            page_source = ""

            def execute_script(self, _script, *_args):
                return True

        prompt = "目前的里程數：54745\n更新後里程數：54773\n是否更新？"
        with patch.object(
            selenium_local_module,
            "_accept_alert_if_present",
            side_effect=[prompt, ""],
        ), patch.object(
            selenium_local_module,
            "_confirm_sweetalert_if_present",
            return_value="",
        ), patch.object(
            selenium_local_module,
            "_is_ppe_login_page",
            return_value=False,
        ), patch.object(selenium_local_module.time, "sleep"):
            detail = selenium_local_module._save_vehicle_mileage_form(FakeDriver())

        self.assertNotIn(selenium_local_module.WAITING_CONFIRMATION_MARKER, detail)
        self.assertIn("按下確認", detail)
        self.assertIn(prompt, detail)

    def test_vehicle_mileage_expected_prompt_with_unknown_followup_stays_waiting(self):
        class FakeDriver:
            current_url = "https://ppe.tyfd.gov.tw/CarRecord/List"
            page_source = ""

            def execute_script(self, _script, *_args):
                return True

        prompt = "目前的里程數：54745 更新後里程數：54773 是否更新？"
        with patch.object(
            selenium_local_module,
            "_accept_alert_if_present",
            side_effect=[prompt, "權限狀態不明"],
        ), patch.object(
            selenium_local_module,
            "_confirm_sweetalert_if_present",
            return_value="",
        ), patch.object(
            selenium_local_module,
            "_is_ppe_login_page",
            return_value=False,
        ), patch.object(selenium_local_module.time, "sleep"):
            detail = selenium_local_module._save_vehicle_mileage_form(FakeDriver())

        self.assertIn(selenium_local_module.WAITING_CONFIRMATION_MARKER, detail)

    def test_disinfection_silent_submit_without_persisted_items_remains_waiting(self):
        request = AmbulanceReturnRequest(
            task_id="silent-disinfection",
            created_at=datetime.now(),
            raw_text="",
            vehicle="新坡92",
            case_time="0805",
            disinfection_items=["救護車體"],
        )

        class SwitchTo:
            def default_content(self):
                pass

        class FakeDriver:
            switch_to = SwitchTo()

            def get(self, _url):
                pass

            def execute_script(self, script, *args):
                return False

        with patch.object(selenium_local_module, "_switch_to_disinfection_content_if_present"), patch.object(
            selenium_local_module, "_wait_for_disinfection_query_fields"
        ), patch.object(selenium_local_module, "_set_disinfection_query_date"), patch.object(
            selenium_local_module, "_click_disinfection_query", return_value=True
        ), patch.object(selenium_local_module, "_wait_for_disinfection_query_completed"), patch.object(
            selenium_local_module, "_save_disinfection_progress_artifacts"
        ), patch.object(selenium_local_module, "_assert_disinfection_not_login"), patch.object(
            selenium_local_module, "_open_disinfection_detail_for_case", return_value=True
        ), patch.object(selenium_local_module, "_wait_for_disinfection_detail_ready"), patch.object(
            selenium_local_module, "_set_disinfection_item_statuses", return_value=1
        ), patch.object(selenium_local_module, "_save_disinfection_record_enabled", return_value=True), patch.object(
            selenium_local_module, "_click_disinfection_save", return_value=True
        ), patch.object(
            selenium_local_module, "_wait_for_disinfection_save_confirmations", return_value=[]
        ):
            detail = selenium_local_module._prepare_disinfection_record(
                FakeDriver(), request, Path("artifacts")
            )

        self.assertIn("waiting_confirmation", detail)
        self.assertIn("回查", detail)
        self.assertEqual(
            selenium_local_module._confirmation_aware_status(
                "disinfection", detail, save_enabled=True, prefilled_status="disinfection_prefilled"
            ),
            "disinfection_waiting_confirmation",
        )

    def test_disinfection_unknown_nonempty_confirmation_remains_waiting(self):
        request = AmbulanceReturnRequest(
            task_id="unknown-disinfection",
            created_at=datetime.now(),
            raw_text="",
            vehicle="新坡92",
            case_time="0805",
            disinfection_items=["救護車體"],
        )

        class SwitchTo:
            def default_content(self):
                pass

        class FakeDriver:
            switch_to = SwitchTo()

            def get(self, _url):
                pass

            def execute_script(self, script, *args):
                return False

        with patch.object(selenium_local_module, "_switch_to_disinfection_content_if_present"), patch.object(
            selenium_local_module, "_wait_for_disinfection_query_fields"
        ), patch.object(selenium_local_module, "_set_disinfection_query_date"), patch.object(
            selenium_local_module, "_click_disinfection_query", return_value=True
        ), patch.object(selenium_local_module, "_wait_for_disinfection_query_completed"), patch.object(
            selenium_local_module, "_save_disinfection_progress_artifacts"
        ), patch.object(selenium_local_module, "_assert_disinfection_not_login"), patch.object(
            selenium_local_module, "_open_disinfection_detail_for_case", return_value=True
        ), patch.object(selenium_local_module, "_wait_for_disinfection_detail_ready"), patch.object(
            selenium_local_module, "_set_disinfection_item_statuses", return_value=1
        ), patch.object(selenium_local_module, "_save_disinfection_record_enabled", return_value=True), patch.object(
            selenium_local_module, "_click_disinfection_save", return_value=True
        ), patch.object(
            selenium_local_module, "_wait_for_disinfection_save_confirmations", return_value=["權限狀態不明"]
        ):
            detail = selenium_local_module._prepare_disinfection_record(
                FakeDriver(), request, Path("artifacts")
            )

        self.assertIn(selenium_local_module.WAITING_CONFIRMATION_MARKER, detail)

    def test_all_record_submit_helpers_check_cancellation_before_driver_side_effect(self):
        helper_names = (
            "_click_duty_work_log_save",
            "_click_vehicle_mileage_save",
            "_save_fuel_record_form",
            "_click_disinfection_save",
        )
        for helper_name in helper_names:
            helper = getattr(selenium_local_module, helper_name)
            self.assertIn(
                "cancel_check",
                inspect.signature(helper).parameters,
                f"{helper_name} must expose a last-moment cancellation gate",
            )

        class Cancelled(RuntimeError):
            pass

        class FakeDriver:
            execute_calls = 0

            def execute_script(self, *_args):
                self.execute_calls += 1
                return True

        request = AmbulanceReturnRequest(
            task_id="cancel-before-save",
            created_at=datetime.now(),
            raw_text="",
            vehicle="新坡92",
        )

        def cancel():
            raise Cancelled("stale claim")

        for helper_name, invoke in (
            (
                "_click_duty_work_log_save",
                lambda driver: selenium_local_module._click_duty_work_log_save(driver, cancel_check=cancel),
            ),
            (
                "_click_vehicle_mileage_save",
                lambda driver: selenium_local_module._click_vehicle_mileage_save(driver, cancel_check=cancel),
            ),
            (
                "_save_fuel_record_form",
                lambda driver: selenium_local_module._save_fuel_record_form(driver, request, cancel_check=cancel),
            ),
            (
                "_click_disinfection_save",
                lambda driver: selenium_local_module._click_disinfection_save(driver, cancel_check=cancel),
            ),
        ):
            with self.subTest(helper=helper_name):
                driver = FakeDriver()
                with self.assertRaises(Cancelled):
                    invoke(driver)
                self.assertEqual(driver.execute_calls, 0)

    def test_vehicle_mileage_fallback_save_rechecks_cancellation_before_click(self):
        class Cancelled(RuntimeError):
            pass

        class FakeDriver:
            def __init__(self):
                self.execute_calls = 0

            def execute_script(self, *_args):
                self.execute_calls += 1
                return False

        checks = {"count": 0}

        def cancel():
            checks["count"] += 1
            if checks["count"] >= 2:
                raise Cancelled("stale claim while locating fallback save")

        driver = FakeDriver()
        with self.assertRaises(Cancelled):
            _click_vehicle_mileage_save(driver, cancel_check=cancel)

        self.assertEqual(checks["count"], 2)
        self.assertEqual(driver.execute_calls, 1)

    def test_disinfection_fallback_save_rechecks_cancellation_before_click(self):
        class Cancelled(RuntimeError):
            pass

        class FakeDriver:
            def __init__(self):
                self.execute_calls = 0

            def execute_script(self, *_args):
                self.execute_calls += 1
                return False

        checks = {"count": 0}

        def cancel():
            checks["count"] += 1
            if checks["count"] >= 2:
                raise Cancelled("stale claim while locating fallback save")

        driver = FakeDriver()
        with self.assertRaises(Cancelled):
            _click_disinfection_save(driver, cancel_check=cancel)

        self.assertEqual(checks["count"], 2)
        self.assertEqual(driver.execute_calls, 1)

    def test_selenium_site_wrappers_propagate_task_cancellation(self):
        cancellation_error = getattr(selenium_local_module, "TaskCancellationError", None)
        self.assertIsNotNone(cancellation_error, "TaskCancellationError is required for worker fencing")

        class FakeDriver:
            page_source = ""

            def implicitly_wait(self, _seconds):
                pass

        signal = cancellation_error("stale claim")
        request = AmbulanceReturnRequest(task_id="cancel-wrapper", created_at=datetime.now(), raw_text="")
        with tempfile.TemporaryDirectory() as temp_dir, patch.object(
            selenium_local_module,
            "mark_driver_operation_active",
        ), patch.object(selenium_local_module, "apply_tile"), patch.object(
            selenium_local_module,
            "_set_window_size_if_enabled",
        ):
            specs = (
                (
                    selenium_local_module.run_local_selenium_task,
                    "_prepare_duty_work_log_form",
                    {"force_new_driver": True},
                ),
                (
                    selenium_local_module.run_vehicle_mileage_task,
                    "_open_vehicle_mileage_page",
                    {"existing_driver": FakeDriver()},
                ),
                (
                    selenium_local_module.run_fuel_record_task,
                    "_open_fuel_record_page",
                    {"existing_driver": FakeDriver()},
                ),
                (
                    selenium_local_module.run_disinfection_task,
                    "_open_disinfection_page",
                    {"existing_driver": FakeDriver()},
                ),
            )
            for runner, inner_name, kwargs in specs:
                with self.subTest(runner=runner.__name__), patch.object(
                    selenium_local_module,
                    "_create_driver",
                    return_value=FakeDriver(),
                ), patch.object(selenium_local_module, inner_name, side_effect=signal):
                    with self.assertRaises(cancellation_error):
                        runner(request, Path(temp_dir), use_session_lock=False, **kwargs)

    def test_site_wrappers_do_not_mark_waiting_confirmation_as_saved(self):
        request = AmbulanceReturnRequest(
            task_id="wrapper-waiting",
            created_at=datetime.now(),
            raw_text="",
            vehicle="新坡92",
        )

        class FakeDriver:
            def implicitly_wait(self, _seconds):
                pass

        cases = (
            ("vehicle_mileage", selenium_local_module.run_vehicle_mileage_task, "_open_vehicle_mileage_page"),
            ("fuel_record", selenium_local_module.run_fuel_record_task, "_open_fuel_record_page"),
            ("disinfection", selenium_local_module.run_disinfection_task, "_open_disinfection_page"),
        )
        with tempfile.TemporaryDirectory() as tmp:
            for site_key, runner, open_name in cases:
                with self.subTest(site_key=site_key), patch.object(
                    selenium_local_module, open_name, return_value="waiting_confirmation: save response not confirmed"
                ), patch.object(selenium_local_module, "apply_tile"), patch.object(
                    selenium_local_module, "_set_window_size_if_enabled"
                ):
                    result = runner(
                        request,
                        Path(tmp),
                        existing_driver=FakeDriver(),
                        use_session_lock=False,
                    )
                expected = "vehicle_mileage_failed" if site_key == "vehicle_mileage" else f"{site_key}_waiting_confirmation"
                self.assertEqual(result.status, expected)

    def test_duty_work_log_silent_submit_fails_without_persisted_readback(self):
        request = AmbulanceReturnRequest(
            task_id="duty-waiting",
            created_at=datetime.now(),
            raw_text="",
            case_id="20260713080500001",
            case_date="2026/07/13",
            case_time="0805",
        )

        class FakeDriver:
            def get(self, _url):
                pass

            def execute_script(self, _script):
                return {"login": False, "text": ""}

        query_calls = []
        with patch.object(selenium_local_module, "_ensure_duty_login", return_value=True), patch.object(
            selenium_local_module, "_click_by_text_or_id"
        ), patch.object(selenium_local_module, "_switch_to_window_containing"), patch.object(
            selenium_local_module,
            "_set_case_query_date_range",
            side_effect=lambda *args, **kwargs: query_calls.append(kwargs),
        ), patch.object(selenium_local_module, "_click_query_if_present"), patch.object(
            selenium_local_module, "_extract_all_emergency_cases", return_value=[{"case_id": request.case_id}]
        ), patch.object(
            selenium_local_module, "_match_case_for_request", return_value={"case_id": request.case_id}
        ), patch.object(selenium_local_module, "_click_case_choose", return_value=True), patch.object(
            selenium_local_module, "_switch_to_work_log_form_for_case"
        ), patch.object(selenium_local_module, "_fill_duty_work_log_values", return_value=[]), patch.object(
            selenium_local_module, "_save_artifacts"
        ), patch.object(selenium_local_module, "_save_duty_work_log_enabled", return_value=True), patch.object(
            selenium_local_module, "_click_duty_work_log_save", return_value={"ok": True}
        ), patch.object(selenium_local_module, "_query_duty_work_logs", return_value=[]), patch.object(
            selenium_local_module, "_duty_work_log_snapshot", return_value={}
        ), patch.object(
            selenium_local_module, "_verify_saved_duty_work_log", side_effect=RuntimeError("no persisted row")
        ), patch.object(selenium_local_module.time, "sleep"):
            result = selenium_local_module._prepare_duty_work_log_form(
                FakeDriver(), request, Path("artifacts"), Path("summary.txt")
            )

        self.assertEqual(result.status, "duty_work_log_failed")
        self.assertEqual(query_calls[0]["start_at"], datetime(2026, 7, 13, 8, 4))

    def test_case_query_date_range_accepts_a_specific_start_time(self):
        class FakeDriver:
            def execute_script(self, script: str, *args):
                self.script = script
                self.args = args

        driver = FakeDriver()

        _set_case_query_date_range(driver, start_at=datetime(2026, 7, 13, 8, 4))

        self.assertEqual(driver.args[0], "1150713")
        self.assertEqual(driver.args[2:4], ("08", "04"))
        self.assertEqual(len(driver.args), 6)

    def test_duty_work_log_unknown_confirmation_fails_without_persisted_readback(self):
        request = AmbulanceReturnRequest(
            task_id="duty-unknown-confirm",
            created_at=datetime.now(),
            raw_text="",
            case_id="20260713080500001",
            case_time="0805",
        )

        class FakeDriver:
            def get(self, _url):
                pass

            def execute_script(self, _script):
                return {"login": False, "text": ""}

        with patch.object(selenium_local_module, "_ensure_duty_login", return_value=True), patch.object(
            selenium_local_module, "_click_by_text_or_id"
        ), patch.object(selenium_local_module, "_switch_to_window_containing"), patch.object(
            selenium_local_module, "_set_case_query_date_range"
        ), patch.object(selenium_local_module, "_click_query_if_present"), patch.object(
            selenium_local_module, "_extract_all_emergency_cases", return_value=[{"case_id": request.case_id}]
        ), patch.object(
            selenium_local_module, "_match_case_for_request", return_value={"case_id": request.case_id}
        ), patch.object(selenium_local_module, "_click_case_choose", return_value=True), patch.object(
            selenium_local_module, "_switch_to_work_log_form_for_case"
        ), patch.object(selenium_local_module, "_fill_duty_work_log_values", return_value=[]), patch.object(
            selenium_local_module, "_save_artifacts"
        ), patch.object(selenium_local_module, "_save_duty_work_log_enabled", return_value=True), patch.object(
            selenium_local_module,
            "_click_duty_work_log_save",
            return_value={"ok": True, "alert": "權限狀態不明"},
        ), patch.object(selenium_local_module, "_query_duty_work_logs", return_value=[]), patch.object(
            selenium_local_module, "_duty_work_log_snapshot", return_value={}
        ), patch.object(
            selenium_local_module, "_verify_saved_duty_work_log", side_effect=RuntimeError("no persisted row")
        ), patch.object(selenium_local_module.time, "sleep"):
            result = selenium_local_module._prepare_duty_work_log_form(
                FakeDriver(), request, Path("artifacts"), Path("summary.txt")
            )

        self.assertEqual(result.status, "duty_work_log_failed")

    def test_duty_work_log_save_waits_for_delayed_alert(self):
        class FakeDriver:
            def execute_script(self, _script, *_args):
                return {"ok": True}

        driver = FakeDriver()
        with patch.object(
            selenium_local_module,
            "_accept_alert_if_present",
            return_value="權限不足",
        ) as accept_alert:
            result = selenium_local_module._click_duty_work_log_save(driver)

        accept_alert.assert_called_once_with(driver, timeout=2)
        self.assertEqual(result["alert"], "權限不足")

    def test_connect_existing_chrome_falls_back_when_debugger_is_unavailable(self):
        with patch.object(
            selenium_local_module.webdriver,
            "Chrome",
            side_effect=selenium_local_module.WebDriverException("connection refused"),
        ):
            driver = selenium_local_module._connect_existing_chrome(9223)

        self.assertIsNone(driver)

    def test_other_disaster_propagates_non_alert_duty_item_failure(self):
        request = AmbulanceReturnRequest(
            task_id="other-disaster-selection-error",
            created_at=datetime.now(),
            raw_text="",
            duty_item="其他類災害",
        )

        class FakeDriver:
            def execute_script(self, script, *_args):
                if "return String(el.value || '')" in script:
                    return "119案件\n災害搶救"
                if "return selected ? [] : ['勤務項目'];" in script:
                    raise selenium_local_module.WebDriverException("duty item selector missing")
                return True

        with self.assertRaises(selenium_local_module.WebDriverException):
            selenium_local_module._fill_duty_work_log_values(FakeDriver(), request)

    def test_other_disaster_restores_imported_summary_after_accepting_duty_item_alert(self):
        request = AmbulanceReturnRequest(
            task_id="other-disaster-work-log",
            created_at=datetime.now(),
            raw_text="",
            duty_item="其他類災害",
            summary_type="災害搶救",
            case_reason="溺水",
            case_date="2026/07/25",
            return_date="2026/07/25",
            return_time="1306",
        )

        class Alert:
            text = "您目前所輸入的工作概述將會被取代"

            def __init__(self):
                self.accepted = False

            def accept(self):
                self.accepted = True

        class FakeDriver:
            def __init__(self):
                self.alert = Alert()
                self.switch_to = SimpleNamespace(alert=self.alert)
                self.scripts = []
                self.summary = "119案件\n災害搶救\n地點：桃園市觀音區"

            def execute_script(self, script, *args):
                self.scripts.append((script, args))
                if "return String(el.value || '')" in script or "return el ? String(el.value || '')" in script:
                    return self.summary
                if "return selected ? [] : ['勤務項目'];" in script:
                    return []
                if "const select = document.getElementById('_selList');" in script:
                    return True
                if "el.value = value;" in script:
                    self.summary = args[0]
                    return True
                if "return missing;" in script:
                    return []
                return None

            def find_elements(self, *_args):
                return [object(), object()]

        driver = FakeDriver()
        with patch.object(selenium_local_module.time, "sleep"), patch.object(
            selenium_local_module,
            "WebDriverWait",
            side_effect=lambda *_args, **_kwargs: SimpleNamespace(until=lambda condition: condition(driver)),
        ):
            missing = selenium_local_module._fill_duty_work_log_values(driver, request)

        self.assertEqual([], missing)
        self.assertTrue(driver.alert.accepted)
        self.assertFalse(any("_selList2" in script for script, _args in driver.scripts))
        self.assertTrue(
            any(
                args and args[0] == "溺水\n119案件\n災害搶救\n返隊時間:2026/07/25 13:06:00\n地點：桃園市觀音區"
                for _script, args in driver.scripts
            )
        )

    def test_work_log_summary_keeps_populated_return_time(self):
        summary = "119案件\n災害搶救\n返隊時間:2026/07/25 13:05:00\n地點：桃園市觀音區"

        updated = selenium_local_module._work_log_summary_with_return_time(
            summary,
            "返隊時間:2026/07/25 13:06:00",
        )

        self.assertEqual(summary, updated)

    def test_ems_restores_imported_summary_and_sets_reason_after_duty_item_change(self):
        request = AmbulanceReturnRequest(
            task_id="ems-work-log",
            created_at=datetime.now(),
            raw_text="",
            duty_item="救護",
            summary_type="救護",
            case_reason="溺水",
            case_date="2026/07/25",
            return_date="2026/07/25",
            return_time="1306",
        )

        class Alert:
            text = "您目前所輸入的工作概述將會被取代"

            def __init__(self):
                self.accepted = False

            def accept(self):
                self.accepted = True

        class FakeDriver:
            def __init__(self):
                self.alert = Alert()
                self.switch_to = SimpleNamespace(alert=self.alert)
                self.scripts = []
                self.summary = "119案件\n救護\n地點：桃園市觀音區"

            def execute_script(self, script, *args):
                self.scripts.append((script, args))
                if "return String(el.value || '')" in script or "return el ? String(el.value || '')" in script:
                    return self.summary
                if "return selected ? [] : ['勤務項目'];" in script:
                    return []
                if "return missing;" in script:
                    return []
                if "el.value = value;" in script:
                    self.summary = args[0]
                    return True
                return True

            def find_elements(self, *_args):
                return [object(), object()]

        driver = FakeDriver()
        with patch.object(selenium_local_module.time, "sleep"), patch.object(
            selenium_local_module,
            "WebDriverWait",
            side_effect=lambda *_args, **_kwargs: SimpleNamespace(until=lambda condition: condition(driver)),
        ):
            missing = selenium_local_module._fill_duty_work_log_values(driver, request)

        self.assertEqual([], missing)
        self.assertTrue(driver.alert.accepted)
        self.assertTrue(any("_selList2" in script for script, _args in driver.scripts))
        self.assertTrue(
            any(
                args and args[0] == "119案件\n救護\n返隊時間:2026/07/25 13:06:00\n地點：桃園市觀音區"
                for _script, args in driver.scripts
            )
        )

    def test_disaster_reason_is_added_as_first_line_without_rewriting_original_summary(self):
        summary = "119案件\n災害搶救\n返隊時間:2026/07/25 13:05:00\n地點：桃園市觀音區"

        updated = selenium_local_module._work_log_summary_with_disaster_reason(summary, "溺水")

        self.assertEqual("溺水\n" + summary, updated)

    def test_extract_emergency_cases_includes_other_false_alarm_as_disaster_rescue(self):
        class FakeDriver:
            def execute_script(self, script):
                self.script = script
                return [
                    {
                        "case_id": "20260723170000001",
                        "category": "其他-誤(謊)報",
                        "reason": "誤(謊)報",
                        "summary_type": "災害搶救",
                    }
                ]

        driver = FakeDriver()
        cases = selenium_local_module._extract_emergency_cases(driver)

        self.assertEqual(cases[0]["category"], "其他-誤(謊)報")
        self.assertEqual(cases[0]["summary_type"], "災害搶救")
        self.assertIn("startsWith('其他-')", driver.script)

    def test_operation_failure_after_driver_creation_is_not_chrome_start_failed(self):
        request = AmbulanceReturnRequest(
            task_id="operation-failed",
            created_at=datetime.now(),
            raw_text="",
        )

        class FakeDriver:
            def __init__(self):
                self.quit_calls = 0

            def implicitly_wait(self, _seconds):
                pass

            def quit(self):
                self.quit_calls += 1

        driver = FakeDriver()
        with tempfile.TemporaryDirectory() as tmp, patch.dict(
            os.environ, {"WORKER_KEEP_BROWSER_OPEN_ON_TASK": "true"}
        ), patch.object(
            selenium_local_module, "_create_driver", return_value=driver
        ), patch.object(selenium_local_module, "apply_tile"), patch.object(
            selenium_local_module, "_set_window_size_if_enabled"
        ), patch.object(
            selenium_local_module, "_prepare_duty_work_log_form", side_effect=RuntimeError("form changed")
        ), patch.object(selenium_local_module, "_save_artifacts"):
            result = selenium_local_module.run_local_selenium_task(
                request, Path(tmp), use_session_lock=False, force_new_driver=True
            )

        self.assertEqual(result.status, "duty_work_log_failed")
        self.assertEqual(driver.quit_calls, 1)

    def test_all_four_selenium_wrappers_capture_failure_evidence(self):
        request = AmbulanceReturnRequest(
            task_id="capture-five-sites",
            created_at=datetime.now(),
            raw_text="",
            vehicle="新坡92",
        )

        class FakeDriver:
            def implicitly_wait(self, _seconds):
                pass

        evidence = {
            "category": "web_renderer_timeout",
            "reason": "網頁轉譯程序逾時。",
        }
        cases = (
            (
                "duty_work_log",
                selenium_local_module.run_local_selenium_task,
                "_prepare_duty_work_log_form",
                {"force_new_driver": True},
            ),
            (
                "vehicle_mileage",
                selenium_local_module.run_vehicle_mileage_task,
                "_open_vehicle_mileage_page",
                {"existing_driver": FakeDriver()},
            ),
            (
                "fuel_record",
                selenium_local_module.run_fuel_record_task,
                "_open_fuel_record_page",
                {"existing_driver": FakeDriver()},
            ),
            (
                "disinfection",
                selenium_local_module.run_disinfection_task,
                "_open_disinfection_page",
                {"existing_driver": FakeDriver()},
            ),
        )
        with tempfile.TemporaryDirectory() as tmp, patch.object(
            selenium_local_module,
            "mark_driver_operation_active",
        ), patch.object(selenium_local_module, "apply_tile"), patch.object(
            selenium_local_module,
            "_set_window_size_if_enabled",
        ):
            for site_key, runner, open_name, kwargs in cases:
                with self.subTest(site_key=site_key), patch.object(
                    selenium_local_module,
                    "_create_driver",
                    return_value=FakeDriver(),
                ), patch.object(
                    selenium_local_module,
                    open_name,
                    side_effect=RuntimeError("Timed out receiving message from renderer"),
                ), patch.object(
                    selenium_local_module,
                    "capture_failure_artifacts",
                    return_value=evidence,
                    create=True,
                ) as capture:
                    result = runner(
                        request,
                        Path(tmp),
                        use_session_lock=False,
                        **kwargs,
                    )

                capture.assert_called_once()
                self.assertEqual(capture.call_args.args[2], request.task_id)
                self.assertEqual(capture.call_args.args[3], site_key)
                self.assertEqual(capture.call_args.kwargs["vehicle"], request.vehicle)
                self.assertIn("[browser_failure:web_renderer_timeout]", result.detail)

    def test_owned_fresh_drivers_close_after_site_failure(self):
        request = AmbulanceReturnRequest(
            task_id="close-failed-fresh-driver",
            created_at=datetime.now(),
            raw_text="",
            vehicle="新坡92",
        )

        class FakeDriver:
            def __init__(self):
                self.quit_calls = 0

            def implicitly_wait(self, _seconds):
                pass

            def quit(self):
                self.quit_calls += 1

        cases = (
            (selenium_local_module.run_local_selenium_task, "_prepare_duty_work_log_form"),
            (selenium_local_module.run_vehicle_mileage_task, "_open_vehicle_mileage_page"),
            (selenium_local_module.run_fuel_record_task, "_open_fuel_record_page"),
            (selenium_local_module.run_disinfection_task, "_open_disinfection_page"),
        )
        evidence = {"category": "chrome_unresponsive", "reason": "Chrome 無回應"}

        with tempfile.TemporaryDirectory() as tmp, patch.dict(
            os.environ, {"WORKER_KEEP_BROWSER_OPEN_ON_TASK": "true"}
        ), patch.object(
            selenium_local_module, "mark_driver_operation_active"
        ), patch.object(selenium_local_module, "apply_tile"), patch.object(
            selenium_local_module, "_set_window_size_if_enabled"
        ):
            for runner, open_name in cases:
                driver = FakeDriver()
                with self.subTest(runner=runner.__name__), patch.object(
                    selenium_local_module, "_create_driver", return_value=driver
                ), patch.object(
                    selenium_local_module,
                    open_name,
                    side_effect=RuntimeError("Chrome not reachable"),
                ), patch.object(
                    selenium_local_module,
                    "capture_failure_artifacts",
                    return_value=evidence,
                ):
                    result = runner(
                        request,
                        Path(tmp),
                        use_session_lock=False,
                        force_new_driver=True,
                    )

                self.assertFalse(result.ok)
                self.assertEqual(driver.quit_calls, 1)

    def test_existing_driver_closes_after_site_failure(self):
        request = AmbulanceReturnRequest(
            task_id="close-failed-existing-driver",
            created_at=datetime.now(),
            raw_text="",
            vehicle="新坡92",
        )

        class FakeDriver:
            def __init__(self):
                self.quit_calls = 0

            def implicitly_wait(self, _seconds):
                pass

            def quit(self):
                self.quit_calls += 1

        cases = (
            (selenium_local_module.run_vehicle_mileage_task, "_open_vehicle_mileage_page"),
            (selenium_local_module.run_fuel_record_task, "_open_fuel_record_page"),
            (selenium_local_module.run_disinfection_task, "_open_disinfection_page"),
        )
        evidence = {"category": "chrome_unresponsive", "reason": "Chrome 無回應"}

        with tempfile.TemporaryDirectory() as tmp, patch.dict(
            os.environ, {"WORKER_KEEP_BROWSER_OPEN_ON_TASK": "true"}
        ), patch.object(
            selenium_local_module, "mark_driver_operation_active"
        ), patch.object(selenium_local_module, "apply_tile"), patch.object(
            selenium_local_module, "_set_window_size_if_enabled"
        ):
            for runner, open_name in cases:
                driver = FakeDriver()
                with self.subTest(runner=runner.__name__), patch.object(
                    selenium_local_module,
                    open_name,
                    side_effect=RuntimeError("Chrome not reachable"),
                ), patch.object(
                    selenium_local_module,
                    "capture_failure_artifacts",
                    return_value=evidence,
                ):
                    result = runner(
                        request,
                        Path(tmp),
                        existing_driver=driver,
                        use_session_lock=False,
                    )

                self.assertFalse(result.ok)
                self.assertEqual(driver.quit_calls, 1)

    def test_ppe_option_records_decode_unicode_driver_names(self):
        source = 'dataSource: [{"DeptSeq":null,"Value":"2448","Text":"\\u90ED\\u570B\\u5075"}]'

        options = _ppe_option_records_from_script(source)

        self.assertEqual(_ppe_option_value(options, "郭國偵"), "2448")

    def test_ppe_option_value_accepts_reordered_fields_and_normalized_whitespace(self):
        options = [{"Text": " 郭  國偵 ", "DeptSeq": None, "Value": "2448"}]

        self.assertEqual(_ppe_option_value(options, "郭 國偵"), "2448")

    def test_ppe_option_value_rejects_partial_name_and_zero_id(self):
        self.assertEqual(_ppe_option_value([{"Text": "郭國偵", "Value": "2448"}], "郭國"), "")
        self.assertEqual(_ppe_option_value([{"Text": "郭國偵", "Value": "0"}], "郭國偵"), "")

    def test_ppe_option_names_are_unique_and_bounded(self):
        options = [
            {"Text": "郭國偵", "Value": "2448"},
            {"DriverName": "郭國偵", "Driver": "2448"},
            {"Name": "陳俊翰", "Id": "2481"},
        ]

        self.assertEqual(_ppe_option_names(options, limit=1), ["郭國偵"])

    def test_wait_for_fuel_driver_value_decodes_unicode_options(self):
        class FakeDriver:
            def execute_script(self, _script: str):
                return 'dataSource: [{"Value":"2448","Text":"\\u90ED\\u570B\\u5075"}]'

        self.assertEqual(_wait_for_fuel_driver_value(FakeDriver(), "郭國偵", timeout=0), "2448")

    def test_wait_for_fuel_driver_value_reports_requested_and_candidates(self):
        class FakeDriver:
            def execute_script(self, _script: str):
                return (
                    'dataSource: ['
                    '{"Value":"2448","Text":"\\u90ED\\u570B\\u5075"},'
                    '{"Value":"2481","Text":"\\u9673\\u4FCA\\u7FF0"}'
                    ']'
                )

        with self.assertRaisesRegex(
            selenium_local_module.WebDriverException,
            "missing fuel driver: requested=林志偉; candidates=郭國偵,陳俊翰",
        ):
            _wait_for_fuel_driver_value(FakeDriver(), "林志偉", timeout=0)

    def test_fill_fuel_grid_uses_resolved_driver_without_existing_rows(self):
        class FakeDriver:
            def __init__(self):
                self.driver_value = ""

            def execute_script(self, script: str, *args):
                if "return Array.from(document.scripts)" in script:
                    return 'dataSource: [{"Value":"2448","Text":"\\u90ED\\u570B\\u5075"}]'
                self.driver_value = str(args[1])
                return {"ok": True}

        request = AmbulanceReturnRequest.from_dict(
            {
                "vehicle": "新坡92",
                "driver": "郭國偵",
                "fuel_record": {
                    "enabled": True,
                    "date": "20260713",
                    "time": "1320",
                    "driver": "郭國偵",
                    "product": "超級柴油",
                    "quantity": "42.122",
                    "unit_price": "30.3",
                },
            }
        )
        driver = FakeDriver()

        _fill_fuel_grid_record(driver, request)

        self.assertEqual(driver.driver_value, "2448")

    def test_vehicle_mileage_driver_value_uses_exact_option(self):
        class FakeDriver:
            def execute_script(self, _script: str, _row_index: int):
                return {
                    "options": [
                        {"Text": "郭國偵", "Value": "2448"},
                        {"Text": "郭國", "Value": "9999"},
                    ],
                    "row_driver": "8888",
                    "row_driver_name": "其他人",
                }

        self.assertEqual(_vehicle_mileage_driver_value(FakeDriver(), "郭國偵"), "2448")

    def test_vehicle_mileage_driver_value_rejects_different_existing_row(self):
        class FakeDriver:
            def execute_script(self, _script: str, _row_index: int):
                return {
                    "options": [{"Text": "陳俊翰", "Value": "2481"}],
                    "row_driver": "8888",
                    "row_driver_name": "其他人",
                }

        with self.assertRaisesRegex(
            selenium_local_module.WebDriverException,
            "missing vehicle mileage driver: requested=郭國偵; candidates=陳俊翰",
        ):
            _vehicle_mileage_driver_value(FakeDriver(), "郭國偵")

    def test_fill_vehicle_grid_passes_exact_driver_id(self):
        class FakeDriver:
            def __init__(self):
                self.driver_value = ""

            def execute_script(self, script: str, *args):
                if "row_driver_name" in script:
                    return {
                        "options": [{"Text": "郭國偵", "Value": "2448"}],
                        "row_driver": "",
                        "row_driver_name": "",
                    }
                self.driver_value = str(args[2])
                return []

        driver = FakeDriver()
        values = {
            "開始日期": "20260713",
            "開始時間": "1101",
            "結束日期": "20260713",
            "結束時間": "1320",
            "開始里程": "20828",
            "結束里程": "20910",
            "事由": "急病",
            "前往地點": "新華路一段886號",
            "駕駛人": "郭國偵",
        }

        _fill_vehicle_grid_values(driver, values)

        self.assertEqual(driver.driver_value, "2448")

    def test_selenium_enabled_default_and_false(self):
        os.environ.pop("USE_LOCAL_SELENIUM", None)
        self.assertTrue(selenium_enabled())
        os.environ["USE_LOCAL_SELENIUM"] = "false"
        self.assertFalse(selenium_enabled())

    def test_save_flags_read_environment(self):
        previous_vehicle = os.environ.get("SAVE_VEHICLE_MILEAGE")
        previous_duty = os.environ.get("SAVE_DUTY_WORK_LOG")
        previous_disinfection = os.environ.get("SAVE_DISINFECTION_RECORD")
        previous_probe = os.environ.get("SAVE_DISINFECTION_PROBE")
        try:
            os.environ["SAVE_VEHICLE_MILEAGE"] = "true"
            os.environ["SAVE_DUTY_WORK_LOG"] = "yes"
            os.environ["SAVE_DISINFECTION_RECORD"] = "1"
            os.environ["SAVE_DISINFECTION_PROBE"] = "1"
            self.assertTrue(_save_vehicle_mileage_enabled())
            self.assertTrue(_save_duty_work_log_enabled())
            self.assertTrue(_save_disinfection_record_enabled())
            self.assertTrue(_save_disinfection_probe_enabled())
            os.environ.pop("SAVE_VEHICLE_MILEAGE", None)
            os.environ.pop("SAVE_DUTY_WORK_LOG", None)
            os.environ.pop("SAVE_DISINFECTION_RECORD", None)
            os.environ.pop("SAVE_DISINFECTION_PROBE", None)
            self.assertTrue(_save_vehicle_mileage_enabled())
            self.assertTrue(_save_duty_work_log_enabled())
            self.assertTrue(_save_disinfection_record_enabled())
            self.assertFalse(_save_disinfection_probe_enabled())
            os.environ["SAVE_VEHICLE_MILEAGE"] = "false"
            os.environ["SAVE_DUTY_WORK_LOG"] = "0"
            os.environ["SAVE_DISINFECTION_RECORD"] = "0"
            os.environ["SAVE_DISINFECTION_PROBE"] = "0"
            self.assertFalse(_save_vehicle_mileage_enabled())
            self.assertFalse(_save_duty_work_log_enabled())
            self.assertFalse(_save_disinfection_record_enabled())
            self.assertFalse(_save_disinfection_probe_enabled())
        finally:
            if previous_vehicle is None:
                os.environ.pop("SAVE_VEHICLE_MILEAGE", None)
            else:
                os.environ["SAVE_VEHICLE_MILEAGE"] = previous_vehicle
            if previous_duty is None:
                os.environ.pop("SAVE_DUTY_WORK_LOG", None)
            else:
                os.environ["SAVE_DUTY_WORK_LOG"] = previous_duty
            if previous_disinfection is None:
                os.environ.pop("SAVE_DISINFECTION_RECORD", None)
            else:
                os.environ["SAVE_DISINFECTION_RECORD"] = previous_disinfection
            if previous_probe is None:
                os.environ.pop("SAVE_DISINFECTION_PROBE", None)
            else:
                os.environ["SAVE_DISINFECTION_PROBE"] = previous_probe

    def test_vehicle_mileage_silent_save_requires_readback(self):
        driver = Mock()
        with patch.object(selenium_local_module, "_click_vehicle_mileage_save", return_value=True), patch.object(
            selenium_local_module, "_accept_alert_if_present", return_value=""
        ), patch.object(selenium_local_module, "_confirm_sweetalert_if_present", return_value=""), patch.object(
            selenium_local_module, "_is_ppe_login_page", return_value=False
        ):
            detail = selenium_local_module._save_vehicle_mileage_form(driver)
        self.assertIn(selenium_local_module.WAITING_CONFIRMATION_MARKER, detail)

    def test_vehicle_mileage_runs_even_without_fuel_record(self):
        request = AmbulanceReturnRequest(
            task_id="task-mileage-no-fuel",
            created_at=datetime.now(),
            raw_text="",
            vehicle="\u65b0\u576191",
            driver="\u694a\u4ef2\u8c6a",
            mileage="143635",
        )
        opened: dict[str, object] = {}

        def fake_open(driver, opened_request, output_dir, update_context=None, progress=None):
            opened["request"] = opened_request
            return "mileage ok"

        class FakeDriver:
            page_source = ""

            def implicitly_wait(self, seconds):
                self.wait_seconds = seconds

        original_open = selenium_local_module._open_vehicle_mileage_page
        original_save_enabled = selenium_local_module._save_vehicle_mileage_enabled
        original_apply_tile = selenium_local_module.apply_tile
        original_set_window = selenium_local_module._set_window_size_if_enabled
        try:
            selenium_local_module._open_vehicle_mileage_page = fake_open
            selenium_local_module._save_vehicle_mileage_enabled = lambda: True
            selenium_local_module.apply_tile = lambda _driver, _tile_name: None
            selenium_local_module._set_window_size_if_enabled = lambda _driver, _site_key: None
            with tempfile.TemporaryDirectory() as tmp:
                result = selenium_local_module.run_vehicle_mileage_task(
                    request,
                    Path(tmp),
                    existing_driver=FakeDriver(),
                    use_session_lock=False,
                )
        finally:
            selenium_local_module._open_vehicle_mileage_page = original_open
            selenium_local_module._save_vehicle_mileage_enabled = original_save_enabled
            selenium_local_module.apply_tile = original_apply_tile
            selenium_local_module._set_window_size_if_enabled = original_set_window

        self.assertEqual(result.status, "vehicle_mileage_saved")
        self.assertEqual(result.detail, "mileage ok")
        self.assertIs(opened["request"], request)

    def test_resolve_end_mileage_accepts_delta(self):
        self.assertEqual(_resolve_end_mileage("123400", "+50"), "123450")
        self.assertEqual(_resolve_end_mileage("123400", "123456"), "123456")

    def test_vehicle_mileage_previous_request_reads_update_context(self):
        previous = {
            "task_id": "task-old",
            "created_at": "2026-06-15T08:00:00",
            "raw_text": "",
            "vehicle": "\u65b0\u576191",
            "mileage": "142842",
        }

        request = _vehicle_mileage_previous_request({"previous_task": previous})

        self.assertIsNotNone(request)
        assert request is not None
        self.assertEqual(request.vehicle, "\u65b0\u576191")
        self.assertEqual(request.mileage, "142842")

    def test_vehicle_mileage_previous_request_maps_second_vehicle_by_stable_index(self):
        self.assertIn(
            "current_request",
            inspect.signature(_vehicle_mileage_previous_request).parameters,
            "multi-vehicle updates must identify the current vehicle request",
        )
        previous_task = {
            "task_id": "task-multi-old",
            "created_at": "2026-07-13T08:00:00",
            "two_vehicle": True,
            "vehicle_entries": [
                {"vehicle": "新坡92", "driver": "甲", "mileage": "101", "return_time": "0900"},
                {"vehicle": "新坡93", "driver": "乙", "mileage": "202", "return_time": "0910"},
            ],
        }
        current_task = {
            **previous_task,
            "vehicle_entries": [
                {"vehicle": "新坡92", "driver": "甲", "mileage": "101", "return_time": "0900"},
                {"vehicle": "新坡91", "driver": "乙", "mileage": "210", "return_time": "0910"},
            ],
        }
        current_second = AmbulanceReturnRequest.from_dict(current_task).vehicle_requests()[1]
        context = {
            "previous_task": previous_task,
            "current_task": current_task,
            "vehicle_index": 2,
            "vehicle_key": "新坡91",
        }

        previous_second = _vehicle_mileage_previous_request(context, current_second)

        self.assertIsNotNone(previous_second)
        assert previous_second is not None
        self.assertEqual(previous_second.vehicle, "新坡93")
        self.assertEqual(previous_second.mileage, "202")
        self.assertNotEqual(previous_second.vehicle, "新坡92")

    def test_vehicle_mileage_vehicle_change_fails_closed_before_delete_or_add(self):
        self.assertIn(
            "current_request",
            inspect.signature(_vehicle_mileage_previous_request).parameters,
            "multi-vehicle updates must identify the current vehicle request",
        )
        previous_task = {
            "task_id": "task-multi-edit",
            "created_at": "2026-07-13T08:00:00",
            "two_vehicle": True,
            "vehicle_entries": [
                {"vehicle": "新坡92", "driver": "甲", "mileage": "101", "return_time": "0900"},
                {"vehicle": "新坡93", "driver": "乙", "mileage": "202", "return_time": "0910"},
            ],
        }
        current_task = {
            **previous_task,
            "vehicle_entries": [
                {"vehicle": "新坡92", "driver": "甲", "mileage": "101", "return_time": "0900"},
                {"vehicle": "新坡91", "driver": "乙", "mileage": "210", "return_time": "0910"},
            ],
        }
        current_second = AmbulanceReturnRequest.from_dict(current_task).vehicle_requests()[1]
        context = {
            "previous_task": previous_task,
            "current_task": current_task,
            "vehicle_index": 2,
            "vehicle_key": "新坡91",
        }

        class FakeDriver:
            def get(self, _url):
                pass

        with patch.object(selenium_local_module, "_wait_for_ppe_vehicle_mileage_page", return_value=True), patch.object(
            selenium_local_module,
            "_click_text_if_present",
        ), patch.object(selenium_local_module.time, "sleep"), patch.object(
            selenium_local_module,
            "vehicle_ppe_names",
            return_value={"新坡92": "92牌", "新坡93": "93牌", "新坡91": "91牌"},
        ), patch.object(
            selenium_local_module,
            "_select_vehicle_record",
        ) as select_vehicle, patch.object(
            selenium_local_module,
            "_delete_vehicle_mileage_row",
        ) as delete_row, patch.object(
            selenium_local_module,
            "_save_vehicle_mileage_enabled",
            return_value=False,
        ), patch.object(
            selenium_local_module,
            "_add_vehicle_mileage_record",
        ) as add_row:
            with self.assertRaisesRegex(selenium_local_module.WebDriverException, "vehicle change requires manual correction"):
                selenium_local_module._prepare_vehicle_mileage_form(
                    FakeDriver(),
                    current_second,
                    Path("artifacts"),
                    update_context=context,
                )

        select_vehicle.assert_not_called()
        delete_row.assert_not_called()
        add_row.assert_not_called()

    def test_vehicle_mileage_unique_current_row_is_idempotent_before_update_or_add(self):
        from tests.test_vehicle_mileage_backfill import MileageBackfillTests, record
        request = MileageBackfillTests().request()
        rows = [record(1, "0800", "0900", 9980, 10000), record(2, "1000", "1100", 10000, 10020)]
        with patch.object(selenium_local_module, "_wait_for_ppe_vehicle_mileage_page", return_value=True), patch.object(
            selenium_local_module, "_click_text_if_present"
        ), patch.object(selenium_local_module.time, "sleep"), patch.object(
            selenium_local_module, "_vehicle_mileage_history", return_value=rows
        ), patch.object(selenium_local_module, "_save_vehicle_mileage_form") as save, patch.object(
            selenium_local_module, "_verify_vehicle_mileage_backfill"
        ) as verify:
            detail = selenium_local_module._prepare_vehicle_mileage_form(
                SimpleNamespace(get=lambda url: None), request, update_context={"previous_task": request.to_dict()},
            )
        self.assertIn("已存在", detail)
        save.assert_not_called()
        verify.assert_called_once()

    def test_vehicle_mileage_manual_identity_problem_returns_failed(self):
        request = AmbulanceReturnRequest(task_id="manual-mileage", created_at=datetime.now(), raw_text="")
        driver = Mock()
        with tempfile.TemporaryDirectory() as tmp, patch.object(selenium_local_module, "apply_tile"), \
             patch.object(selenium_local_module, "mark_driver_operation_active"), \
             patch.object(selenium_local_module, "_set_window_size_if_enabled"), \
             patch.object(selenium_local_module, "_open_vehicle_mileage_page",
                          side_effect=selenium_local_module.ManualUpdateRequiredError("月份搬移")):
            result = selenium_local_module.run_vehicle_mileage_task(
                request, Path(tmp), existing_driver=driver, use_session_lock=False,
            )
        self.assertEqual("vehicle_mileage_failed", result.status)
        self.assertIn("月份搬移", result.detail)

    def test_vehicle_mileage_ambiguous_current_rows_fail_before_mutation(self):
        from tests.test_vehicle_mileage_backfill import MileageBackfillTests, record
        request = MileageBackfillTests().request()
        rows = [record(1, "0800", "0900", 9980, 10000), record(2, "1000", "1100", 10000, 10020),
                record(3, "1000", "1100", 10000, 10020)]
        with patch.object(selenium_local_module, "_wait_for_ppe_vehicle_mileage_page", return_value=True), patch.object(
            selenium_local_module, "_click_text_if_present"
        ), patch.object(selenium_local_module.time, "sleep"), patch.object(
            selenium_local_module, "_vehicle_mileage_history", return_value=rows
        ), patch.object(selenium_local_module, "_save_vehicle_mileage_form") as save:
            with self.assertRaises(selenium_local_module.WebDriverException):
                selenium_local_module._prepare_vehicle_mileage_form(
                    SimpleNamespace(get=lambda url: None), request, update_context={"previous_task": request.to_dict()},
                )
        save.assert_not_called()

    def test_vehicle_mileage_values_keep_existing_start_mileage_for_update(self):
        request = AmbulanceReturnRequest(
            task_id="task-update",
            created_at=datetime(2026, 6, 15, 8, 0),
            raw_text="",
            case_date="2026/06/15",
            case_time="0830",
            return_date="2026/06/15",
            return_time="0910",
            mileage="142900",
            case_address="\u6843\u5712\u5e02\u89c0\u97f3\u5340",
            driver="\u66fe\u5f65\u7db8",
        )

        values = _vehicle_mileage_values(request, "142842")

        self.assertEqual(values["\u958b\u59cb\u91cc\u7a0b"], "142842")
        self.assertEqual(values["\u7d50\u675f\u91cc\u7a0b"], "142900")
        self.assertEqual(values["\u958b\u59cb\u6642\u9593"], "0830")

    def test_disinfection_cross_day_case_uses_case_id_for_second_dispatch(self):
        request = AmbulanceReturnRequest(
            task_id="20261001010447-ade053",
            created_at=datetime(2026, 10, 1, 1, 4, 47),
            raw_text="",
            vehicle="新坡92",
            case_id="20260930225845015",
            case_date="2026/09/30",
            case_time="2356",
            return_date="2026/10/01",
            return_time="0101",
        )

        class FakeDriver:
            switch_to = SimpleNamespace(default_content=lambda: None)
            clicked = []

            def get(self, _url):
                pass

            def execute_script(self, script, *args):
                if script == selenium_local_module._site._SCRIPT:
                    return ['button:query', 'table:results']
                if "querySelectorAll('tr')" in script and "tr, index" in script:
                    return [
                        {"index": 1, "text": "2026/09/30 22:58:45 新坡95"},
                        {"index": 2, "text": "2026/09/30 22:58:45 新坡92"},
                        {"index": 3, "text": "2026/09/30 23:56:00 新坡92"},
                        {"index": 4, "text": "2026/09/30 22:58:50 新坡92"},
                    ]
                self.clicked.append(args[0])
                return True

        driver = FakeDriver()
        helpers = (
            "_switch_to_disinfection_content_if_present",
            "_wait_for_disinfection_query_fields",
            "_wait_for_disinfection_query_completed",
            "_save_disinfection_progress_artifacts",
            "_assert_disinfection_not_login",
            "_wait_for_disinfection_detail_ready",
        )
        from contextlib import ExitStack

        with ExitStack() as stack:
            for helper in helpers:
                stack.enter_context(patch.object(selenium_local_module, helper))
            query_date = stack.enter_context(patch.object(selenium_local_module, "_set_disinfection_query_date"))
            stack.enter_context(patch.object(selenium_local_module, "_click_disinfection_query", return_value=True))
            stack.enter_context(patch.object(selenium_local_module, "_save_disinfection_record_enabled", return_value=False))
            stack.enter_context(patch.object(selenium_local_module, "_set_disinfection_item_statuses", return_value=8))
            detail = selenium_local_module._prepare_disinfection_record(driver, request, Path("artifacts"))

        query_date.assert_called_once_with(driver, "2026-09-30")
        self.assertEqual(driver.clicked, [2])
        self.assertIn("not saved", detail)
        self.assertEqual(request.case_time, "2356")
        self.assertEqual(request.return_time, "0101")

    def test_second_dispatch_keeps_mileage_and_civilpower_service_times(self):
        from civilpower import build_civilpower_task_plan

        request = AmbulanceReturnRequest(
            task_id="second-dispatch",
            created_at=datetime(2026, 10, 1, 1, 4, 47),
            raw_text="",
            vehicle="新坡92",
            case_id="20260930225845015",
            case_date="2026/09/30",
            case_time="2356",
            return_date="2026/10/01",
            return_time="0101",
            mileage="25066",
            volunteer_assist=True,
            volunteer_assist_member_id="test-member",
            volunteer_assist_member_name="測試義消",
        )
        values = _vehicle_mileage_values(request, "25052")
        self.assertEqual(values["開始日期"], "20260930")
        self.assertEqual(values["開始時間"], "2356")
        self.assertEqual(values["結束日期"], "20261001")
        self.assertEqual(values["結束時間"], "0101")
        plan = build_civilpower_task_plan(request)
        self.assertEqual((plan.out_date, plan.out_time), ("2026/09/30", "2356"))
        self.assertEqual((plan.in_date, plan.in_time), ("2026/10/01", "0101"))
        case = {"case_id": request.case_id, "case_time_hhmm": "2258"}
        self.assertEqual(selenium_local_module._match_case_for_request([case], request), case)

    def test_disinfection_query_date_uses_valid_case_id_date(self):
        request = AmbulanceReturnRequest(
            task_id="case-id-date",
            created_at=datetime(2026, 10, 1),
            raw_text="",
            case_id="20260930225845015",
            case_date="2026/10/01",
        )
        self.assertEqual(_disinfection_query_date(request), "2026-09-30")
        request.case_id = "20261330225845015"
        self.assertEqual(_disinfection_query_date(request), "2026-10-01")

    def test_disinfection_observed_nine_second_difference_crossing_minute(self):
        case_at = datetime(2026, 10, 3, 7, 7, 54)
        driver = Mock()

        def execute(script, *args):
            if "map((tr, index)" in script:
                return [{"index": 3, "text": "1 2026/10/03 07:08:03 新坡分隊 新坡92 明細"}]
            if "detail.click()" in script:
                return args == (3,)
            return None  # Optional observation does not consume a business response.

        driver.execute_script.side_effect = execute
        self.assertTrue(_open_disinfection_detail_for_case(
            driver, "0707", "新坡92", case_at=case_at,
        ))
        self.assertEqual(driver.execute_script.call_args.args[1], 3)

    def test_disinfection_dispatch_fallback_replays_november_11_failure(self):
        select = selenium_local_module._select_disinfection_detail_row
        case_at = datetime(2026, 11, 11, 7, 49)
        row = {"index": 1, "text": "1 2026/11/11 07:50:36 新坡分隊 新坡95 明細"}
        options = {"case_at": case_at, "dispatch_time": "0750"}
        self.assertEqual(select([row], "0749", "新坡95", **options), 1)
        self.assertIsNone(select([row], "0749", "新坡92", **options))
        self.assertIsNone(select([row], "0749", "", **options))
        self.assertIsNone(select([row, {**row, "index": 2}], "0749", "新坡95", **options))
        self.assertIsNone(select(
            [{**row, "text": row["text"].replace("11/11", "11/12")}],
            "0749", "新坡95", **options,
        ))
        primary = {**row, "index": 3, "text": row["text"].replace("07:50:36", "07:49:00")}
        self.assertEqual(select([row, primary], "0749", "新坡95", **options), 3)
        self.assertIsNone(select(
            [row, primary, {**primary, "index": 4}], "0749", "新坡95", **options,
        ))

    def test_disinfection_near_time_match_requires_unique_same_day_vehicle(self):
        case_at = datetime(2026, 10, 3, 7, 7, 54)
        row = {"index": 3, "text": "2026/10/03 07:08:03 新坡92 明細"}
        for rows, vehicle in (
            ([row, {"index": 4, "text": "2026/10/03 07:07:59 新坡92 明細"}], "新坡92"),
            ([row], "新坡95"), ([row], ""),
            ([{"index": 3, "text": "2026/10/03 07:08:54 新坡92 明細"}], "新坡92"),
            ([{"index": 3, "text": "2026/10/03 09:08:03 新坡92 明細"}], "新坡92"),
            ([{"index": 3, "text": "2026/10/04 07:08:03 新坡92 明細"}], "新坡92"),
        ):
            with self.subTest(rows=rows, vehicle=vehicle):
                self.assertIsNone(selenium_local_module._select_disinfection_detail_row(
                    rows, "0707", vehicle, case_at=case_at,
                ))
        self.assertIsNone(selenium_local_module._select_disinfection_detail_row(
            [{"index": 3, "text": "2026/10/04 00:00:03 新坡92 明細"}],
            "2359", "新坡92", case_at=datetime(2026, 10, 3, 23, 59, 54),
        ))

    def test_disinfection_unique_same_minute_vehicle_allows_different_seconds(self):
        case_at = datetime(2026, 8, 7, 14, 18, 22)
        rows = [{"index": 3, "text": "2026/08/07 14:18:28 新坡95 明細"}]
        self.assertEqual(selenium_local_module._select_disinfection_detail_row(
            rows, "1418", "新坡95", case_at=case_at,
        ), 3)

    def test_disinfection_second_fallback_rejects_ambiguous_or_wrong_identity(self):
        case_at = datetime(2026, 8, 7, 14, 18, 22)
        row = {"index": 3, "text": "2026/08/07 14:18:28 新坡95 明細"}
        for rows, vehicle in (
            ([row, {"index": 4, "text": "2026/08/07 14:18:35 新坡95 明細"}], "新坡95"),
            ([row], "新坡92"),
            ([row], ""),
            ([{"index": 3, "text": "2026/08/08 14:18:28 新坡95 明細"}], "新坡95"),
            ([{"index": 3, "text": "2026/08/07 14:19:28 新坡95 明細"}], "新坡95"),
        ):
            with self.subTest(rows=rows, vehicle=vehicle):
                self.assertIsNone(selenium_local_module._select_disinfection_detail_row(
                    rows, "1418", vehicle, case_at=case_at,
                ))

    def test_disinfection_exact_seconds_take_priority_over_minute_fallback(self):
        case_at = datetime(2026, 8, 7, 14, 18, 22)
        rows = [
            {"index": 3, "text": "2026/08/07 14:18:28 新坡95 明細"},
            {"index": 4, "text": "2026/08/07 14:18:22 新坡95 明細"},
        ]
        self.assertEqual(selenium_local_module._select_disinfection_detail_row(
            rows, "1418", "新坡95", case_at=case_at,
        ), 4)

    def test_disinfection_case_id_match_rejects_duplicate_vehicle_records(self):
        case_at = datetime(2026, 9, 30, 22, 58, 45)
        rows = [
            {"index": 1, "text": "2026/09/30 22:58:45 新坡92"},
            {"index": 2, "text": "2026/09/30 22:58:45 新坡92"},
        ]
        self.assertIsNone(selenium_local_module._select_disinfection_detail_row(
            rows, "2258", "新坡92", case_at=case_at,
        ))

    def test_disinfection_query_date_uses_case_date(self):
        request = AmbulanceReturnRequest(
            task_id="task-1",
            created_at=datetime(2026, 6, 7, 1, 0),
            raw_text="",
            case_date="1150606",
            case_time="2350",
            return_time="0010",
        )

        self.assertEqual(_disinfection_query_date(request), "2026-06-06")

    def test_set_disinfection_query_date_does_not_dispatch_field_events(self):
        class FakeDriver:
            script = ""
            args = ()

            def execute_script(self, script: str, *args):
                self.script = script
                self.args = args
                return [True, True]

        driver = FakeDriver()

        _set_disinfection_query_date(driver, "2026-06-06")

        self.assertEqual(driver.args, ("2026-06-06 00:00:00", "2026-06-06 23:59:59"))
        self.assertNotIn("dispatchEvent", driver.script)

    def test_click_disinfection_query_uses_real_button_id(self):
        class FakeDriver:
            script = ""

            def execute_script(self, script: str):
                self.script = script
                return True

        driver = FakeDriver()

        self.assertTrue(_click_disinfection_query(driver))
        self.assertIn("_btnQuery", driver.script)

    def test_open_disinfection_detail_prefers_matching_vehicle_when_times_match(self):
        class FakeDriver:
            def __init__(self):
                self.clicked: list[int] = []

            def execute_script(self, script: str, *args):
                if script == selenium_local_module._site._SCRIPT:
                    return ['button:query', 'table:results']
                if "querySelectorAll('tr')" in script and "tr, index" in script:
                    return [
                        {"index": 0, "text": "2026/06/02 01:16:52 \u65b0\u576191"},
                        {"index": 1, "text": "2026/06/02 01:16:52 \u65b0\u576192"},
                    ]
                if args and isinstance(args[0], int):
                    self.clicked.append(args[0])
                    return True
                self.clicked.append(0)
                return True

        driver = FakeDriver()

        self.assertTrue(_open_disinfection_detail_for_case(driver, "0116", "\u65b0\u576192"))
        self.assertEqual(driver.clicked, [1])

    def test_assert_disinfection_not_login_raises_on_login_page(self):
        class FakeDriver:
            current_url = "https://emsdt.tyfd.gov.tw/EmmWeb/login"
            page_source = ""

        with self.assertRaises(Exception) as context:
            _assert_disinfection_not_login(FakeDriver(), "entry")

        self.assertIn("entry", str(context.exception))

    def test_site_task_defaults_do_not_use_legacy_chrome_profile(self):
        self.assertEqual(inspect.signature(run_local_selenium_task).parameters["profile_name"].default, "duty_work_log_profile")
        self.assertEqual(inspect.signature(run_vehicle_mileage_task).parameters["profile_name"].default, "vehicle_mileage_profile")
        self.assertEqual(inspect.signature(run_fuel_record_task).parameters["profile_name"].default, "fuel_record_profile")
        self.assertEqual(inspect.signature(run_disinfection_task).parameters["profile_name"].default, "disinfection_profile")

    def test_named_profile_uses_configured_runtime_profile_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            previous = os.environ.get("CHROME_PROFILE_DIR")
            previous_root = os.environ.get("SELENIUM_PROFILE_ROOT")
            try:
                os.environ.pop("CHROME_PROFILE_DIR", None)
                os.environ["SELENIUM_PROFILE_ROOT"] = str(Path(tmp) / "runtime_profiles")

                self.assertEqual(_profile_dir("duty_work_log_profile"), Path(tmp) / "runtime_profiles" / "duty_work_log_profile")
                self.assertEqual(_profile_dir("vehicle_mileage_profile_task1"), Path(tmp) / "runtime_profiles" / "vehicle_mileage_profile_task1")
            finally:
                if previous is None:
                    os.environ.pop("CHROME_PROFILE_DIR", None)
                else:
                    os.environ["CHROME_PROFILE_DIR"] = previous
                if previous_root is None:
                    os.environ.pop("SELENIUM_PROFILE_ROOT", None)
                else:
                    os.environ["SELENIUM_PROFILE_ROOT"] = previous_root

    def test_legacy_chrome_profile_dir_is_only_used_as_profile_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            previous_profile = os.environ.get("CHROME_PROFILE_DIR")
            previous_root = os.environ.get("AMBULANCE_TEST_PROFILE_ROOT")
            previous_runtime_root = os.environ.get("SELENIUM_PROFILE_ROOT")
            try:
                os.environ["AMBULANCE_TEST_PROFILE_ROOT"] = tmp
                os.environ.pop("SELENIUM_PROFILE_ROOT", None)
                os.environ["CHROME_PROFILE_DIR"] = r"%AMBULANCE_TEST_PROFILE_ROOT%\legacy_chrome_data"

                self.assertEqual(_profile_dir("chrome_profile"), Path(tmp) / "chrome_profile")
                self.assertEqual(_profile_dir("disinfection_profile_task1"), Path(tmp) / "disinfection_profile_task1")
            finally:
                if previous_profile is None:
                    os.environ.pop("CHROME_PROFILE_DIR", None)
                else:
                    os.environ["CHROME_PROFILE_DIR"] = previous_profile
                if previous_root is None:
                    os.environ.pop("AMBULANCE_TEST_PROFILE_ROOT", None)
                else:
                    os.environ["AMBULANCE_TEST_PROFILE_ROOT"] = previous_root
                if previous_runtime_root is None:
                    os.environ.pop("SELENIUM_PROFILE_ROOT", None)
                else:
                    os.environ["SELENIUM_PROFILE_ROOT"] = previous_runtime_root

    def test_cleanup_stale_selenium_profiles_removes_only_generated_old_profiles(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            old_generated = [
                root / "chrome_profile",
                root / "case_lookup_profile_123",
                root / "disinfection_profile_task1",
            ]
            keep_unknown = root / "notes"
            keep_recent = root / "vehicle_mileage_profile_recent"
            keep_locked = root / "consumables_profile_old"
            keep_locked_main = root / "chrome_profile_locked"
            for path in [*old_generated, keep_unknown, keep_recent, keep_locked, keep_locked_main]:
                path.mkdir()
                (path / "cache.dat").write_text("x", encoding="utf-8")
            (keep_locked / "SingletonLock").write_text("", encoding="utf-8")
            (keep_locked_main / "SingletonLock").write_text("", encoding="utf-8")
            old_time = time.time() - 7200
            for path in [*old_generated, keep_unknown, keep_locked, keep_locked_main]:
                os.utime(path / "cache.dat", (old_time, old_time))
                os.utime(path, (old_time, old_time))

            removed = cleanup_stale_selenium_profiles(root, max_age_hours=1)

            self.assertEqual({path.name for path in removed}, {"chrome_profile", "case_lookup_profile_123", "disinfection_profile_task1"})
            for path in old_generated:
                self.assertFalse(path.exists())
            self.assertTrue(keep_unknown.exists())
            self.assertTrue(keep_recent.exists())
            self.assertTrue(keep_locked.exists())
            self.assertTrue(keep_locked_main.exists())

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            locked_main = root / "chrome_profile"
            locked_main.mkdir()
            (locked_main / "cache.dat").write_text("x", encoding="utf-8")
            (locked_main / "SingletonLock").write_text("", encoding="utf-8")
            old_time = time.time() - 7200
            os.utime(locked_main / "cache.dat", (old_time, old_time))
            os.utime(locked_main, (old_time, old_time))

            removed = cleanup_stale_selenium_profiles(root, max_age_hours=1)

            self.assertEqual(removed, [])
            self.assertTrue(locked_main.exists())

    def test_fresh_driver_cleans_matching_residue_and_disables_detach(self):
        class FakeDriver:
            def set_page_load_timeout(self, _seconds):
                pass

            def set_script_timeout(self, _seconds):
                pass

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "profiles"
            root.mkdir()
            with patch.dict(
                os.environ,
                {
                    "SELENIUM_PROFILE_ROOT": str(root),
                    "SELENIUM_REMOTE_URL": "",
                    "SELENIUM_DETACH": "true",
                },
            ), patch.object(
                selenium_local_module,
                "_create_local_driver_with_retry",
                return_value=FakeDriver(),
            ) as create_driver, patch.object(
                selenium_local_module,
                "cleanup_worker_chrome_residue",
                return_value=1,
            ) as cleanup, patch.object(
                selenium_local_module,
                "schedule_driver_auto_close",
            ):
                driver = _create_driver(
                    Path(tmp),
                    profile_name="vehicle_mileage_profile_task-new",
                    fresh_session=True,
                )

        self.assertIsInstance(driver, FakeDriver)
        options = create_driver.call_args.args[0]
        self.assertIn(
            f"--user-data-dir={root / 'vehicle_mileage_profile_task-new'}",
            options.arguments,
        )
        cleanup.assert_called_once_with(
            options,
            "vehicle_mileage_profile_task-new fresh session",
        )
        self.assertNotIn("detach", options.experimental_options)

    def test_create_driver_cleans_stale_profiles_before_starting_chrome(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "profiles"
            root.mkdir()
            old_profile = root / "case_lookup_profile_123"
            old_profile.mkdir()
            (old_profile / "cache.dat").write_text("x", encoding="utf-8")
            old_time = time.time() - 7200
            os.utime(old_profile / "cache.dat", (old_time, old_time))
            os.utime(old_profile, (old_time, old_time))
            previous_profile = os.environ.get("CHROME_PROFILE_DIR")
            previous_root = os.environ.get("SELENIUM_PROFILE_ROOT")
            previous_max_age = os.environ.get("SELENIUM_PROFILE_CLEANUP_MAX_AGE_HOURS")
            original_create = selenium_local_module._create_local_driver_with_retry

            class FakeDriver:
                def set_page_load_timeout(self, timeout):
                    self.page_timeout = timeout

                def set_script_timeout(self, timeout):
                    self.script_timeout = timeout

            try:
                os.environ.pop("CHROME_PROFILE_DIR", None)
                os.environ["SELENIUM_PROFILE_ROOT"] = str(root)
                os.environ["SELENIUM_PROFILE_CLEANUP_MAX_AGE_HOURS"] = "1"
                selenium_local_module._create_local_driver_with_retry = lambda options: FakeDriver()

                driver = _create_driver(Path(tmp), profile_name="disinfection_profile_task-new", headless=True)
            finally:
                selenium_local_module._create_local_driver_with_retry = original_create
                if previous_profile is None:
                    os.environ.pop("CHROME_PROFILE_DIR", None)
                else:
                    os.environ["CHROME_PROFILE_DIR"] = previous_profile
                if previous_root is None:
                    os.environ.pop("SELENIUM_PROFILE_ROOT", None)
                else:
                    os.environ["SELENIUM_PROFILE_ROOT"] = previous_root
                if previous_max_age is None:
                    os.environ.pop("SELENIUM_PROFILE_CLEANUP_MAX_AGE_HOURS", None)
                else:
                    os.environ["SELENIUM_PROFILE_CLEANUP_MAX_AGE_HOURS"] = previous_max_age

            self.assertIsNotNone(driver)
            self.assertFalse(old_profile.exists())
            self.assertTrue((root / "disinfection_profile_task-new").exists())

    def test_create_driver_schedules_auto_close_for_local_browser(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "profiles"
            previous_profile = os.environ.get("CHROME_PROFILE_DIR")
            previous_root = os.environ.get("SELENIUM_PROFILE_ROOT")
            previous_delay = os.environ.get("WORKER_BROWSER_AUTO_CLOSE_SECONDS")
            original_create = selenium_local_module._create_local_driver_with_retry
            original_schedule = selenium_local_module.schedule_driver_auto_close
            scheduled = []

            class FakeDriver:
                def set_page_load_timeout(self, timeout):
                    self.page_timeout = timeout

                def set_script_timeout(self, timeout):
                    self.script_timeout = timeout

            try:
                os.environ.pop("CHROME_PROFILE_DIR", None)
                os.environ["SELENIUM_PROFILE_ROOT"] = str(root)
                os.environ["WORKER_BROWSER_AUTO_CLOSE_SECONDS"] = "600"
                selenium_local_module._create_local_driver_with_retry = lambda options: FakeDriver()
                selenium_local_module.schedule_driver_auto_close = lambda driver, label="Chrome": scheduled.append((driver, label))

                driver = _create_driver(Path(tmp), profile_name="vehicle_mileage_profile_task1", headless=False)
            finally:
                selenium_local_module._create_local_driver_with_retry = original_create
                selenium_local_module.schedule_driver_auto_close = original_schedule
                if previous_profile is None:
                    os.environ.pop("CHROME_PROFILE_DIR", None)
                else:
                    os.environ["CHROME_PROFILE_DIR"] = previous_profile
                if previous_root is None:
                    os.environ.pop("SELENIUM_PROFILE_ROOT", None)
                else:
                    os.environ["SELENIUM_PROFILE_ROOT"] = previous_root
                if previous_delay is None:
                    os.environ.pop("WORKER_BROWSER_AUTO_CLOSE_SECONDS", None)
                else:
                    os.environ["WORKER_BROWSER_AUTO_CLOSE_SECONDS"] = previous_delay

            self.assertEqual(scheduled, [(driver, "vehicle_mileage_profile_task1")])

    def test_ppe_credentials_prefers_synced_worker_account(self):
        with tempfile.TemporaryDirectory() as tmp:
            previous_path = os.environ.get("DUTY_SAVED_LOGIN_PATH")
            previous_override = os.environ.get("DUTY_SAVED_LOGIN_PATH_OVERRIDE")
            previous_account = os.environ.get("DUTY_ACCOUNT")
            previous_password = os.environ.get("DUTY_PASSWORD")
            try:
                os.environ["DUTY_SAVED_LOGIN_PATH"] = str(Path(tmp) / "saved_login.json")
                os.environ["DUTY_SAVED_LOGIN_PATH_OVERRIDE"] = "1"
                os.environ["DUTY_ACCOUNT"] = "env-user"
                os.environ["DUTY_PASSWORD"] = "env-pass"
                save_duty_automation_credentials(
                    [{"actor_no": "8", "user_id": "tyfd00008", "password": "synced-pass"}],
                    last_selected="tyfd00008",
                )

                self.assertEqual(_ppe_credentials(), ("tyfd00008", "synced-pass"))
            finally:
                if previous_path is None:
                    os.environ.pop("DUTY_SAVED_LOGIN_PATH", None)
                else:
                    os.environ["DUTY_SAVED_LOGIN_PATH"] = previous_path
                if previous_override is None:
                    os.environ.pop("DUTY_SAVED_LOGIN_PATH_OVERRIDE", None)
                else:
                    os.environ["DUTY_SAVED_LOGIN_PATH_OVERRIDE"] = previous_override
                if previous_account is None:
                    os.environ.pop("DUTY_ACCOUNT", None)
                else:
                    os.environ["DUTY_ACCOUNT"] = previous_account
                if previous_password is None:
                    os.environ.pop("DUTY_PASSWORD", None)
                else:
                    os.environ["DUTY_PASSWORD"] = previous_password

    def test_ensure_ppe_vehicle_mileage_session_retries_when_login_returns_to_login_page(self):
        class FakeInput:
            def __init__(self):
                self.values: list[str] = []
                self.history: list[str] = []

            def clear(self):
                self.values.clear()

            def send_keys(self, value: str):
                self.values.append(value)
                self.history.append(value)

        class FakeDriver:
            def __init__(self):
                self.get_calls: list[str] = []
                self.inputs = {"Account": FakeInput(), "Password": FakeInput()}

            def get(self, url: str):
                self.get_calls.append(url)

            def find_element(self, by, value: str):
                return self.inputs[value]

        original_credentials = selenium_local_module._ppe_credential_attempts
        original_wait = selenium_local_module._wait_for_ppe_vehicle_mileage_page
        original_wait_login = selenium_local_module._wait_for_ppe_login_result
        original_is_login = selenium_local_module._is_ppe_login_page
        original_click = selenium_local_module._click_ppe_login
        original_sleep = selenium_local_module.time.sleep
        try:
            wait_results = iter([False, True])
            click_count = {"value": 0}
            selenium_local_module._ppe_credential_attempts = lambda request=None: [("tyfd00008", "pass")]
            selenium_local_module._wait_for_ppe_vehicle_mileage_page = lambda driver, timeout=12: next(wait_results)
            selenium_local_module._wait_for_ppe_login_result = lambda driver, timeout=12: True
            selenium_local_module._is_ppe_login_page = lambda driver: True
            selenium_local_module._click_ppe_login = lambda driver: click_count.__setitem__("value", click_count["value"] + 1)
            selenium_local_module.time.sleep = lambda seconds: None

            driver = FakeDriver()
            result = _ensure_ppe_vehicle_mileage_session(driver)
        finally:
            selenium_local_module._ppe_credential_attempts = original_credentials
            selenium_local_module._wait_for_ppe_vehicle_mileage_page = original_wait
            selenium_local_module._wait_for_ppe_login_result = original_wait_login
            selenium_local_module._is_ppe_login_page = original_is_login
            selenium_local_module._click_ppe_login = original_click
            selenium_local_module.time.sleep = original_sleep

        self.assertTrue(result)
        self.assertEqual(len(driver.get_calls), 2)
        self.assertEqual(click_count["value"], 1)
        self.assertEqual(driver.inputs["Account"].values, ["tyfd00008"])
        self.assertEqual(driver.inputs["Password"].values, ["pass"])

    def test_ppe_session_tries_driver_personnel_then_synced_account(self):
        class FakeInput:
            def __init__(self):
                self.values: list[str] = []
                self.history: list[str] = []

            def clear(self):
                self.values.clear()

            def send_keys(self, value: str):
                self.values.append(value)
                self.history.append(value)

        class FakeDriver:
            def __init__(self):
                self.get_calls: list[str] = []
                self.inputs = {"Account": FakeInput(), "Password": FakeInput()}

            def get(self, url: str):
                self.get_calls.append(url)

            def find_element(self, by, value: str):
                return self.inputs[value]

        previous_path = os.environ.get("DUTY_SAVED_LOGIN_PATH")
        previous_override = os.environ.get("DUTY_SAVED_LOGIN_PATH_OVERRIDE")
        request = AmbulanceReturnRequest(
            task_id="task-ppe-fallback",
            created_at=datetime.now(),
            raw_text="",
            driver="司機甲",
            personnel=["司機甲", "出勤乙"],
            personnel_accounts=["tyfd01111", "tyfd03333"],
        )
        original_wait = selenium_local_module._wait_for_ppe_vehicle_mileage_page
        original_wait_login = selenium_local_module._wait_for_ppe_login_result
        original_is_login = selenium_local_module._is_ppe_login_page
        original_click = selenium_local_module._click_ppe_login
        original_sleep = selenium_local_module.time.sleep
        try:
            with tempfile.TemporaryDirectory() as tmp:
                os.environ["DUTY_SAVED_LOGIN_PATH"] = str(Path(tmp) / "saved_login.json")
                os.environ["DUTY_SAVED_LOGIN_PATH_OVERRIDE"] = "1"
                save_duty_automation_credentials(
                    [
                        {"actor_no": "11", "name": "司機甲", "user_id": "tyfd01111", "password": "driver-pass"},
                        {"actor_no": "33", "name": "出勤乙", "user_id": "tyfd03333", "password": "personnel-pass"},
                        {"actor_no": "22", "name": "同步員", "user_id": "tyfd02222", "password": "synced-pass"},
                    ],
                    last_selected="tyfd02222",
                )
                page_checks = iter([False, False, False, False, False, True])
                login_results = iter([False, False, True])
                selenium_local_module._wait_for_ppe_vehicle_mileage_page = lambda driver, timeout=12: next(page_checks)
                selenium_local_module._wait_for_ppe_login_result = lambda driver, timeout=12: next(login_results)
                selenium_local_module._is_ppe_login_page = lambda driver: True
                selenium_local_module._click_ppe_login = lambda driver: None
                selenium_local_module.time.sleep = lambda seconds: None

                driver = FakeDriver()
                result = _ensure_ppe_vehicle_mileage_session(driver, request)
        finally:
            selenium_local_module._wait_for_ppe_vehicle_mileage_page = original_wait
            selenium_local_module._wait_for_ppe_login_result = original_wait_login
            selenium_local_module._is_ppe_login_page = original_is_login
            selenium_local_module._click_ppe_login = original_click
            selenium_local_module.time.sleep = original_sleep
            if previous_path is None:
                os.environ.pop("DUTY_SAVED_LOGIN_PATH", None)
            else:
                os.environ["DUTY_SAVED_LOGIN_PATH"] = previous_path
            if previous_override is None:
                os.environ.pop("DUTY_SAVED_LOGIN_PATH_OVERRIDE", None)
            else:
                os.environ["DUTY_SAVED_LOGIN_PATH_OVERRIDE"] = previous_override

        self.assertTrue(result)
        self.assertEqual(driver.inputs["Account"].history, ["tyfd01111", "tyfd03333", "tyfd02222"])
        self.assertEqual(driver.inputs["Password"].history, ["driver-pass", "personnel-pass", "synced-pass"])
        self.assertEqual(
            driver.get_calls,
            [
                "https://ppe.tyfd.gov.tw/CarRecord/List",
                "https://ppe.tyfd.gov.tw/CarRecord/List",
                "https://ppe.tyfd.gov.tw/CarRecord/List",
                "https://ppe.tyfd.gov.tw/CarRecord/List",
            ],
        )

    def test_case_lookup_runs_headless_and_closes_driver_after_login_failure(self):
        class FakeDriver:
            def implicitly_wait(self, seconds: int) -> None:
                pass

        calls: dict[str, object] = {"released": False}
        original_create_driver = selenium_local_module._create_driver
        original_acquire = selenium_local_module._acquire_selenium_session
        original_release = selenium_local_module._release_selenium_session
        original_quit = selenium_local_module._quit_driver
        original_ensure_login = selenium_local_module._ensure_duty_login
        original_save_artifacts = selenium_local_module._save_artifacts
        original_login_error = selenium_local_module._login_error_text
        try:
            fake_driver = FakeDriver()

            def fake_create_driver(*args, **kwargs):
                calls["create_kwargs"] = kwargs
                return fake_driver

            selenium_local_module._create_driver = fake_create_driver
            selenium_local_module._acquire_selenium_session = lambda reason: True
            selenium_local_module._release_selenium_session = lambda reason: calls.__setitem__("released", True)
            selenium_local_module._quit_driver = lambda driver: calls.__setitem__("quit_driver", driver)
            selenium_local_module._ensure_duty_login = lambda driver, preferred_user_ids=None: False
            selenium_local_module._save_artifacts = lambda *args, **kwargs: None
            selenium_local_module._login_error_text = lambda driver: "login failed"

            with tempfile.TemporaryDirectory() as tmp:
                result = selenium_local_module.query_duty_emergency_cases(Path(tmp), lookup_range="24h")
        finally:
            selenium_local_module._create_driver = original_create_driver
            selenium_local_module._acquire_selenium_session = original_acquire
            selenium_local_module._release_selenium_session = original_release
            selenium_local_module._quit_driver = original_quit
            selenium_local_module._ensure_duty_login = original_ensure_login
            selenium_local_module._save_artifacts = original_save_artifacts
            selenium_local_module._login_error_text = original_login_error

        self.assertEqual(result.status, "duty_login_failed")
        self.assertIs(calls["quit_driver"], fake_driver)
        self.assertTrue(calls["released"])
        self.assertTrue(calls["create_kwargs"]["headless"])

    def test_headless_driver_uses_default_arg_when_env_is_blank(self):
        class FakeDriver:
            def set_page_load_timeout(self, seconds: int) -> None:
                pass

            def set_script_timeout(self, seconds: int) -> None:
                pass

        calls = []
        original_create = selenium_local_module._create_local_driver_with_retry
        original_headless_arg = os.environ.get("SELENIUM_HEADLESS_ARG")
        try:
            os.environ["SELENIUM_HEADLESS_ARG"] = " "
            selenium_local_module._create_local_driver_with_retry = lambda options: calls.append(options) or FakeDriver()

            with tempfile.TemporaryDirectory() as tmp:
                selenium_local_module._create_driver(Path(tmp), profile_name="case_lookup_profile_test", headless=True)
        finally:
            selenium_local_module._create_local_driver_with_retry = original_create
            if original_headless_arg is None:
                os.environ.pop("SELENIUM_HEADLESS_ARG", None)
            else:
                os.environ["SELENIUM_HEADLESS_ARG"] = original_headless_arg

        arguments = list(getattr(calls[0], "arguments", []))
        self.assertIn("--headless=new", arguments)
        self.assertNotIn("", arguments)

    def test_headless_driver_keeps_headless_when_env_arg_is_not_headless(self):
        class FakeDriver:
            def set_page_load_timeout(self, seconds: int) -> None:
                pass

            def set_script_timeout(self, seconds: int) -> None:
                pass

        calls = []
        original_create = selenium_local_module._create_local_driver_with_retry
        original_headless_arg = os.environ.get("SELENIUM_HEADLESS_ARG")
        try:
            os.environ["SELENIUM_HEADLESS_ARG"] = "--disable-gpu"
            selenium_local_module._create_local_driver_with_retry = lambda options: calls.append(options) or FakeDriver()

            with tempfile.TemporaryDirectory() as tmp:
                selenium_local_module._create_driver(Path(tmp), profile_name="case_lookup_profile_test", headless=True)
        finally:
            selenium_local_module._create_local_driver_with_retry = original_create
            if original_headless_arg is None:
                os.environ.pop("SELENIUM_HEADLESS_ARG", None)
            else:
                os.environ["SELENIUM_HEADLESS_ARG"] = original_headless_arg

        arguments = list(getattr(calls[0], "arguments", []))
        self.assertIn("--headless=new", arguments)
        self.assertIn("--disable-gpu", arguments)

    def test_local_driver_retries_when_chrome_is_not_reachable(self):
        class FakeDriver:
            pass

        calls: dict[str, object] = {"count": 0, "sleep": []}
        original_webdriver_chrome = selenium_local_module.webdriver.Chrome
        original_sleep = selenium_local_module.time.sleep
        original_cleanup = selenium_local_module.cleanup_worker_chrome_residue
        original_attempts = os.environ.get("SELENIUM_LOCAL_SESSION_ATTEMPTS")
        cleanups = []
        options = object()
        try:
            os.environ["SELENIUM_LOCAL_SESSION_ATTEMPTS"] = "2"

            def fake_chrome(options=None):
                calls["count"] += 1
                if calls["count"] == 1:
                    raise selenium_local_module.WebDriverException("session not created: from chrome not reachable")
                return FakeDriver()

            selenium_local_module.webdriver.Chrome = fake_chrome
            selenium_local_module.time.sleep = lambda seconds: calls["sleep"].append(seconds)
            selenium_local_module.cleanup_worker_chrome_residue = lambda opts, label="Chrome": cleanups.append((opts, label)) or 1

            result = _create_local_driver_with_retry(options)
        finally:
            selenium_local_module.webdriver.Chrome = original_webdriver_chrome
            selenium_local_module.time.sleep = original_sleep
            selenium_local_module.cleanup_worker_chrome_residue = original_cleanup
            if original_attempts is None:
                os.environ.pop("SELENIUM_LOCAL_SESSION_ATTEMPTS", None)
            else:
                os.environ["SELENIUM_LOCAL_SESSION_ATTEMPTS"] = original_attempts

        self.assertIsInstance(result, FakeDriver)
        self.assertEqual(calls["count"], 2)
        self.assertEqual(calls["sleep"], [2])
        self.assertEqual(cleanups, [(options, "local selenium")])

    def test_local_driver_cleans_failed_user_data_dir_before_retry(self):
        class FakeDriver:
            pass

        with tempfile.TemporaryDirectory() as tmp:
            calls: dict[str, object] = {"count": 0, "sleep": []}
            profile_cleanups: list[tuple[Path, ...]] = []
            user_data_dir = Path(tmp) / "profiles" / "case_lookup_profile_test"
            options = selenium_local_module.Options()
            options.add_argument(f"--user-data-dir={user_data_dir}")
            original_webdriver_chrome = selenium_local_module.webdriver.Chrome
            original_sleep = selenium_local_module.time.sleep
            original_cleanup = selenium_local_module.cleanup_worker_chrome_residue
            original_profile_cleanup = selenium_local_module.cleanup_runtime_profiles_for_startup_failure
            original_attempts = os.environ.get("SELENIUM_LOCAL_SESSION_ATTEMPTS")
            try:
                os.environ["SELENIUM_LOCAL_SESSION_ATTEMPTS"] = "2"

                def fake_chrome(options=None):
                    calls["count"] += 1
                    if calls["count"] == 1:
                        raise selenium_local_module.WebDriverException("session not created: from chrome not reachable")
                    return FakeDriver()

                selenium_local_module.webdriver.Chrome = fake_chrome
                selenium_local_module.time.sleep = lambda seconds: calls["sleep"].append(seconds)
                selenium_local_module.cleanup_worker_chrome_residue = lambda opts, label="Chrome": 0
                selenium_local_module.cleanup_runtime_profiles_for_startup_failure = (
                    lambda dirs: profile_cleanups.append(tuple(Path(path) for path in dirs)) or []
                )

                result = _create_local_driver_with_retry(options)
            finally:
                selenium_local_module.webdriver.Chrome = original_webdriver_chrome
                selenium_local_module.time.sleep = original_sleep
                selenium_local_module.cleanup_worker_chrome_residue = original_cleanup
                selenium_local_module.cleanup_runtime_profiles_for_startup_failure = original_profile_cleanup
                if original_attempts is None:
                    os.environ.pop("SELENIUM_LOCAL_SESSION_ATTEMPTS", None)
                else:
                    os.environ["SELENIUM_LOCAL_SESSION_ATTEMPTS"] = original_attempts

        self.assertIsInstance(result, FakeDriver)
        self.assertEqual(calls["count"], 2)
        self.assertEqual(profile_cleanups, [(user_data_dir,)])

    def test_local_driver_recovers_when_chrome_start_times_out(self):
        class FakeDriver:
            pass

        calls: dict[str, object] = {"count": 0, "sleep": []}
        original_webdriver_chrome = selenium_local_module.webdriver.Chrome
        original_sleep = selenium_local_module.time.sleep
        original_cleanup = selenium_local_module.cleanup_worker_chrome_residue
        original_attempts = os.environ.get("SELENIUM_LOCAL_SESSION_ATTEMPTS")
        original_timeout = os.environ.get("SELENIUM_CHROME_START_TIMEOUT_SECONDS")
        cleanups = []
        options = object()
        try:
            os.environ["SELENIUM_LOCAL_SESSION_ATTEMPTS"] = "2"
            os.environ["SELENIUM_CHROME_START_TIMEOUT_SECONDS"] = "0.01"

            def fake_chrome(options=None):
                calls["count"] += 1
                if calls["count"] == 1:
                    original_sleep(0.05)
                return FakeDriver()

            selenium_local_module.webdriver.Chrome = fake_chrome
            selenium_local_module.time.sleep = lambda seconds: calls["sleep"].append(seconds) or original_sleep(0.06)
            selenium_local_module.cleanup_worker_chrome_residue = lambda opts, label="Chrome": cleanups.append((opts, label)) or 0

            result = _create_local_driver_with_retry(options)
        finally:
            selenium_local_module.webdriver.Chrome = original_webdriver_chrome
            selenium_local_module.time.sleep = original_sleep
            selenium_local_module.cleanup_worker_chrome_residue = original_cleanup
            if original_attempts is None:
                os.environ.pop("SELENIUM_LOCAL_SESSION_ATTEMPTS", None)
            else:
                os.environ["SELENIUM_LOCAL_SESSION_ATTEMPTS"] = original_attempts
            if original_timeout is None:
                os.environ.pop("SELENIUM_CHROME_START_TIMEOUT_SECONDS", None)
            else:
                os.environ["SELENIUM_CHROME_START_TIMEOUT_SECONDS"] = original_timeout

        self.assertIsInstance(result, FakeDriver)
        self.assertEqual(calls["count"], 2)
        self.assertEqual(cleanups, [(options, "local selenium")])

    def test_local_driver_retries_oserror_invalid_argument(self):
        class FakeDriver:
            pass

        calls: dict[str, object] = {"count": 0, "sleep": []}
        original_webdriver_chrome = selenium_local_module.webdriver.Chrome
        original_sleep = selenium_local_module.time.sleep
        original_cleanup = selenium_local_module.cleanup_worker_chrome_residue
        original_attempts = os.environ.get("SELENIUM_LOCAL_SESSION_ATTEMPTS")
        cleanups = []
        options = object()
        try:
            os.environ["SELENIUM_LOCAL_SESSION_ATTEMPTS"] = "2"

            def fake_chrome(options=None):
                calls["count"] += 1
                if calls["count"] == 1:
                    raise OSError(22, "Invalid argument")
                return FakeDriver()

            selenium_local_module.webdriver.Chrome = fake_chrome
            selenium_local_module.time.sleep = lambda seconds: calls["sleep"].append(seconds)
            selenium_local_module.cleanup_worker_chrome_residue = lambda opts, label="Chrome": cleanups.append((opts, label)) or 1

            result = _create_local_driver_with_retry(options)
        finally:
            selenium_local_module.webdriver.Chrome = original_webdriver_chrome
            selenium_local_module.time.sleep = original_sleep
            selenium_local_module.cleanup_worker_chrome_residue = original_cleanup
            if original_attempts is None:
                os.environ.pop("SELENIUM_LOCAL_SESSION_ATTEMPTS", None)
            else:
                os.environ["SELENIUM_LOCAL_SESSION_ATTEMPTS"] = original_attempts

        self.assertIsInstance(result, FakeDriver)
        self.assertEqual(calls["count"], 2)
        self.assertEqual(calls["sleep"], [2])
        self.assertEqual(cleanups, [(options, "local selenium")])

    def test_local_driver_retries_when_startup_cleanup_raises_oserror(self):
        class FakeDriver:
            pass

        calls: dict[str, object] = {"count": 0, "sleep": []}
        original_webdriver_chrome = selenium_local_module.webdriver.Chrome
        original_sleep = selenium_local_module.time.sleep
        original_cleanup = selenium_local_module.cleanup_worker_chrome_residue
        original_profile_cleanup = selenium_local_module.cleanup_runtime_profiles_for_startup_failure
        original_attempts = os.environ.get("SELENIUM_LOCAL_SESSION_ATTEMPTS")
        options = object()
        try:
            os.environ["SELENIUM_LOCAL_SESSION_ATTEMPTS"] = "2"

            def fake_chrome(options=None):
                calls["count"] += 1
                if calls["count"] == 1:
                    raise OSError(22, "Invalid argument")
                return FakeDriver()

            def fail_cleanup(*args, **kwargs):
                raise OSError(22, "Invalid argument")

            selenium_local_module.webdriver.Chrome = fake_chrome
            selenium_local_module.time.sleep = lambda seconds: calls["sleep"].append(seconds)
            selenium_local_module.cleanup_worker_chrome_residue = fail_cleanup
            selenium_local_module.cleanup_runtime_profiles_for_startup_failure = fail_cleanup

            result = _create_local_driver_with_retry(options)
        finally:
            selenium_local_module.webdriver.Chrome = original_webdriver_chrome
            selenium_local_module.time.sleep = original_sleep
            selenium_local_module.cleanup_worker_chrome_residue = original_cleanup
            selenium_local_module.cleanup_runtime_profiles_for_startup_failure = original_profile_cleanup
            if original_attempts is None:
                os.environ.pop("SELENIUM_LOCAL_SESSION_ATTEMPTS", None)
            else:
                os.environ["SELENIUM_LOCAL_SESSION_ATTEMPTS"] = original_attempts

        self.assertIsInstance(result, FakeDriver)
        self.assertEqual(calls["count"], 2)
        self.assertEqual(calls["sleep"], [2])

    def test_local_chrome_startup_error_treats_no_space_left_as_retryable(self):
        self.assertTrue(
            selenium_local_module._is_local_chrome_startup_error(
                OSError(28, "No space left on device")
            )
        )

    def test_case_lookup_closes_driver_after_success(self):
        class FakeDriver:
            def implicitly_wait(self, seconds: int) -> None:
                pass

        calls: dict[str, object] = {"released": False}
        original_create_driver = selenium_local_module._create_driver
        original_acquire = selenium_local_module._acquire_selenium_session
        original_release = selenium_local_module._release_selenium_session
        original_quit = selenium_local_module._quit_driver
        original_ensure_login = selenium_local_module._ensure_duty_login
        original_set_window = selenium_local_module._set_window_size_if_enabled
        original_open_case_query = selenium_local_module._open_case_query
        original_extract_cases = selenium_local_module._extract_all_emergency_cases
        original_attach_details = selenium_local_module._attach_case_form_details
        original_save_artifacts = selenium_local_module._save_artifacts
        try:
            fake_driver = FakeDriver()

            def fake_create_driver(*args, **kwargs):
                calls["create_kwargs"] = kwargs
                return fake_driver

            selenium_local_module._create_driver = fake_create_driver
            selenium_local_module._acquire_selenium_session = lambda reason: True
            selenium_local_module._release_selenium_session = lambda reason: calls.__setitem__("released", True)
            selenium_local_module._quit_driver = lambda driver: calls.__setitem__("quit_driver", driver)
            selenium_local_module._ensure_duty_login = lambda driver, preferred_user_ids=None: True
            selenium_local_module._set_window_size_if_enabled = lambda *args, **kwargs: None
            selenium_local_module._open_case_query = lambda *args, **kwargs: None
            selenium_local_module._extract_all_emergency_cases = lambda driver: [{"case_id": "case-1"}]
            selenium_local_module._attach_case_form_details = lambda driver, cases, artifacts_dir, previous_cases, deadline=None: cases
            selenium_local_module._save_artifacts = lambda *args, **kwargs: None

            with tempfile.TemporaryDirectory() as tmp:
                result = selenium_local_module.query_duty_emergency_cases(Path(tmp), lookup_range="24h")
        finally:
            selenium_local_module._create_driver = original_create_driver
            selenium_local_module._acquire_selenium_session = original_acquire
            selenium_local_module._release_selenium_session = original_release
            selenium_local_module._quit_driver = original_quit
            selenium_local_module._ensure_duty_login = original_ensure_login
            selenium_local_module._set_window_size_if_enabled = original_set_window
            selenium_local_module._open_case_query = original_open_case_query
            selenium_local_module._extract_all_emergency_cases = original_extract_cases
            selenium_local_module._attach_case_form_details = original_attach_details
            selenium_local_module._save_artifacts = original_save_artifacts

        self.assertEqual(result.status, "cases_loaded")
        self.assertEqual(result.detail, "已查到 1 筆 24 小時內案件，並讀取出勤人員。")
        self.assertIs(calls["quit_driver"], fake_driver)
        self.assertTrue(calls["released"])
        self.assertTrue(calls["create_kwargs"]["headless"])

    def test_case_lookup_total_pages_uses_the_portal_total_count(self):
        class FakeDriver:
            def execute_script(self, script: str):
                self.script = script
                return 3

        driver = FakeDriver()

        self.assertEqual(3, selenium_local_module._case_lookup_total_pages(driver))
        self.assertIn("共", driver.script)
        self.assertIn("Math.ceil(total / 10)", driver.script)

    def test_case_lookup_pagination_targets_the_next_page_control(self):
        class FakeDriver:
            def execute_script(self, script: str):
                self.script = script
                return True

        driver = FakeDriver()

        self.assertTrue(selenium_local_module._click_next_page_if_present(driver))
        self.assertIn("selectedPage", driver.script)
        self.assertIn('select[name="pageSelect"]', driver.script)
        self.assertIn("pageSelect_1", driver.script)
        self.assertIn("下一頁", driver.script)
        self.assertIn("dispatchEvent(new Event('change'", driver.script)
        self.assertIn("totalPages", driver.script)

    def test_extract_all_emergency_cases_continues_past_five_pages(self):
        pages = [[{"case_id": f"case-{index}"} for index in range(start, start + 10)]
                 for start in range(1, 61, 10)]
        state = {"page": 0}

        class FakeDriver:
            def execute_script(self, script: str):
                return 6

            def find_element(self, *args):
                return object()

        def extract_page(_driver):
            return pages[state["page"]]

        def click_next_page(_driver):
            state["page"] += 1
            return state["page"] < len(pages)

        with patch.object(selenium_local_module, "_extract_emergency_cases", side_effect=extract_page):
            with patch.object(selenium_local_module, "_click_next_page_if_present", side_effect=click_next_page):
                with patch.object(selenium_local_module, "_wait_for_case_query_page", side_effect=lambda driver, expected_page, **kwargs:
                                  {"page": expected_page, "total_pages": 6, "total": 60,
                                   "case_ids": [case["case_id"] for case in pages[expected_page - 1]]}):
                    cases = selenium_local_module._extract_all_emergency_cases(FakeDriver())

        self.assertEqual([f"case-{index}" for index in range(1, 61)], [case["case_id"] for case in cases])

    def test_click_save_control_uses_script_result(self):
        class FakeDriver:
            def __init__(self, result: bool):
                self.result = result
                self.script = ""

            def execute_script(self, script: str):
                self.script = script
                return self.result

        success_driver = FakeDriver(True)
        failed_driver = FakeDriver(False)

        self.assertTrue(_click_save_control(success_driver))
        self.assertFalse(_click_save_control(failed_driver))
        self.assertIn("btnsave", success_driver.script.lower())
        self.assertIn("submit", success_driver.script.lower())

    def test_site_specific_save_controls_use_real_button_signatures(self):
        class FakeDriver:
            def __init__(self, result: bool):
                self.result = result
                self.scripts: list[str] = []

            def execute_script(self, script: str):
                self.scripts.append(script)
                return self.result

        mileage_driver = FakeDriver(True)
        disinfection_driver = FakeDriver(True)

        self.assertTrue(_click_vehicle_mileage_save(mileage_driver))
        self.assertTrue(_click_disinfection_save(disinfection_driver))
        self.assertIn("SaveData", mileage_driver.scripts[0])
        self.assertIn("_btnSave", disinfection_driver.scripts[0])

    def test_fuel_record_save_never_uses_submit_action(self):
        source = Path(selenium_local_module.__file__).read_text(encoding="utf-8")

        self.assertIn("SaveData('save')", source)
        self.assertNotIn("SaveData('submit')", source)

    def test_fuel_grid_exact_match_uses_all_record_identity_fields(self):
        matcher = getattr(selenium_local_module, "_fuel_grid_matching_row_indices", None)
        self.assertIsNotNone(matcher, "fuel grid exact matcher is required for idempotent retries")

        class FakeDriver:
            def execute_script(self, _script):
                return [
                    {
                        "row_index": 0,
                        "date": "2026-07-13T09:15:00",
                        "time": "0915",
                        "driver": "甲",
                        "product": "超級柴油",
                        "quantity": "20.1",
                        "unit_price": "30.0",
                    },
                    {
                        "row_index": 1,
                        "date": "2026-07-13T09:15:00",
                        "time": "0915",
                        "driver": "甲",
                        "product": "超級柴油",
                        "quantity": "20.2",
                        "unit_price": "30.0",
                    },
                ]

        request = AmbulanceReturnRequest.from_dict(
            {
                "task_id": "fuel-match",
                "created_at": "2026-07-13T08:00:00",
                "vehicle": "新坡92",
                "fuel_record": {
                    "enabled": True,
                    "date": "20260713",
                    "time": "0915",
                    "driver": "甲",
                    "product": "超級柴油",
                    "quantity": "20.1",
                    "unit_price": "30.0",
                },
            }
        )

        self.assertEqual(matcher(FakeDriver(), request), [0])

    def test_fuel_prepare_treats_unique_current_record_as_already_saved(self):
        matcher = getattr(selenium_local_module, "_fuel_grid_matching_row_indices", None)
        self.assertIsNotNone(matcher, "fuel grid exact matcher is required for idempotent retries")
        request = AmbulanceReturnRequest.from_dict(
            {
                "task_id": "fuel-existing",
                "created_at": "2026-07-13T08:00:00",
                "vehicle": "新坡92",
                "fuel_record": {
                    "enabled": True,
                    "date": "20260713",
                    "time": "0915",
                    "driver": "甲",
                    "product": "超級柴油",
                    "quantity": "20.1",
                    "unit_price": "30.0",
                },
            }
        )
        with patch.object(selenium_local_module, "_wait_for_ppe_fuel_record_page", return_value=True), patch.object(
            selenium_local_module,
            "_ensure_fuel_query_period",
            return_value="2026/07",
        ), patch.object(selenium_local_module, "_click_fuel_card_register"), patch.object(
            selenium_local_module,
            "_wait_for_ppe_fuel_record_detail_page",
            return_value=True,
        ), patch.object(
            selenium_local_module,
            "_load_fuel_detail_records",
        ), patch.object(
            selenium_local_module,
            "_fuel_grid_matching_row_indices",
            return_value=[0],
        ), patch.object(selenium_local_module, "_click_fuel_add_row") as add_row, patch.object(
            selenium_local_module,
            "_fill_fuel_grid_record",
        ) as fill, patch.object(selenium_local_module, "_save_fuel_record_form") as save, patch.object(
            selenium_local_module, "_verify_saved_fuel_record"
        ) as verify:
            detail = selenium_local_module._prepare_fuel_record_form(
                SimpleNamespace(get=lambda _url: None),
                request,
                Path("artifacts"),
            )

        self.assertIn("已存在", detail)
        add_row.assert_not_called()
        fill.assert_not_called()
        save.assert_not_called()
        verify.assert_called_once()

    def test_fuel_update_changes_only_unique_previous_row_without_adding(self):
        matcher = getattr(selenium_local_module, "_fuel_grid_matching_row_indices", None)
        self.assertIsNotNone(matcher, "fuel grid exact matcher is required for idempotent updates")
        previous_task = self._fuel_update_task(quantity="20.1")
        current_task = self._fuel_update_task(quantity="25.5")
        request = AmbulanceReturnRequest.from_dict(current_task)
        context = {
            "previous_task": previous_task,
            "current_task": current_task,
            "vehicle_index": 1,
            "vehicle_key": "新坡92",
        }

        def match_rows(_driver, matched_request):
            return [1] if matched_request.fuel_record.quantity == "20.1" else []

        with patch.object(selenium_local_module, "_wait_for_ppe_fuel_record_page", return_value=True), patch.object(
            selenium_local_module,
            "_ensure_fuel_query_period",
            return_value="2026/07",
        ), patch.object(selenium_local_module, "_click_fuel_card_register"), patch.object(
            selenium_local_module,
            "_wait_for_ppe_fuel_record_detail_page",
            return_value=True,
        ), patch.object(
            selenium_local_module,
            "_load_fuel_detail_records",
        ), patch.object(
            selenium_local_module,
            "_fuel_grid_matching_row_indices",
            side_effect=match_rows,
        ), patch.object(selenium_local_module, "_click_fuel_add_row") as add_row, patch.object(
            selenium_local_module,
            "_fill_fuel_grid_record",
        ) as fill, patch.object(selenium_local_module, "_assert_fuel_grid_record_present"), patch.object(
            selenium_local_module,
            "_save_fuel_record_enabled",
            return_value=True,
        ), patch.object(
            selenium_local_module,
            "_save_fuel_record_form",
            return_value="saved",
        ), patch.object(selenium_local_module, "_verify_saved_fuel_record"):

            detail = selenium_local_module._prepare_fuel_record_form(
                SimpleNamespace(get=lambda _url: None),
                request,
                Path("artifacts"),
                update_context=context,
            )

        add_row.assert_not_called()
        fill.assert_called_once()
        self.assertEqual(fill.call_args.kwargs["row_index"], 1)
        self.assertIn("重新查詢", detail)

    def test_fuel_update_fails_closed_when_previous_row_is_missing_or_ambiguous(self):
        matcher = getattr(selenium_local_module, "_fuel_grid_matching_row_indices", None)
        self.assertIsNotNone(matcher, "fuel grid exact matcher is required for safe updates")
        previous_task = self._fuel_update_task(quantity="20.1")
        current_task = self._fuel_update_task(quantity="25.5")
        request = AmbulanceReturnRequest.from_dict(current_task)
        context = {
            "previous_task": previous_task,
            "current_task": current_task,
            "vehicle_index": 1,
            "vehicle_key": "新坡92",
        }
        for previous_matches in ([], [0, 1]):
            with self.subTest(previous_matches=previous_matches), patch.object(
                selenium_local_module,
                "_wait_for_ppe_fuel_record_page",
                return_value=True,
            ), patch.object(selenium_local_module, "_ensure_fuel_query_period", return_value="2026/07"), patch.object(
                selenium_local_module,
                "_click_fuel_card_register",
            ), patch.object(
                selenium_local_module,
                "_wait_for_ppe_fuel_record_detail_page",
                return_value=True,
            ), patch.object(
                selenium_local_module,
                "_load_fuel_detail_records",
            ), patch.object(
                selenium_local_module,
                "_fuel_grid_matching_row_indices",
                side_effect=[[], previous_matches],
            ), patch.object(selenium_local_module, "_click_fuel_add_row") as add_row:
                with self.assertRaisesRegex(selenium_local_module.WebDriverException, "previous fuel row"):
                    selenium_local_module._prepare_fuel_record_form(
                        SimpleNamespace(get=lambda _url: None),
                        request,
                        Path("artifacts"),
                        update_context=context,
                    )
                add_row.assert_not_called()

    def test_fuel_update_fails_closed_before_opening_card_when_vehicle_or_month_changed(self):
        current_task = self._fuel_update_task(quantity="25.5")
        request = AmbulanceReturnRequest.from_dict(current_task)
        scenarios: list[tuple[str, dict[str, object]]] = []
        changed_vehicle = self._fuel_update_task(quantity="20.1")
        changed_vehicle["vehicle"] = "新坡93"
        scenarios.append(("vehicle change", changed_vehicle))
        changed_month = self._fuel_update_task(quantity="20.1")
        changed_month["fuel_record"] = {**dict(changed_month["fuel_record"]), "date": "20260630"}
        scenarios.append(("period change", changed_month))

        for expected_error, previous_task in scenarios:
            context = {
                "previous_task": previous_task,
                "current_task": current_task,
                "vehicle_index": 1,
                "vehicle_key": "新坡92",
            }
            with self.subTest(expected_error=expected_error), patch.object(
                selenium_local_module,
                "_wait_for_ppe_fuel_record_page",
                return_value=True,
            ), patch.object(selenium_local_module, "_ensure_fuel_query_period", return_value="2026/07"), patch.object(
                selenium_local_module,
                "_click_fuel_card_register",
            ) as click_card, patch.object(selenium_local_module, "_fuel_grid_matching_row_indices") as matcher:
                with self.assertRaisesRegex(selenium_local_module.WebDriverException, expected_error):
                    selenium_local_module._prepare_fuel_record_form(
                        SimpleNamespace(get=lambda _url: None),
                        request,
                        Path("artifacts"),
                        update_context=context,
                    )
                click_card.assert_not_called()
                matcher.assert_not_called()

    @staticmethod
    def _fuel_update_task(*, quantity: str) -> dict[str, object]:
        return {
            "task_id": "fuel-update",
            "created_at": "2026-07-13T08:00:00",
            "vehicle": "新坡92",
            "driver": "甲",
            "fuel_record": {
                "enabled": True,
                "date": "20260713",
                "time": "0915",
                "driver": "甲",
                "product": "超級柴油",
                "quantity": quantity,
                "unit_price": "30.0",
            },
        }

    def test_fuel_card_register_uses_ems_plate_only_and_clicks_register_button(self):
        class FakeDriver:
            def __init__(self):
                self.labels = None

            def execute_script(self, script: str, labels: list[str]):
                self.labels = labels
                self.script = script
                return {"clicked": True, "rowMatched": True}

        driver = FakeDriver()

        request = AmbulanceReturnRequest(
            task_id="fuel-ems-plate",
            created_at=datetime.now(),
            raw_text="",
            vehicle="新坡91",
        )

        self.assertEqual(_fuel_card_labels(request), ["BGV-2310"])
        _click_fuel_card_register(driver, _fuel_card_labels(request))

        self.assertEqual(driver.labels, ["BGV-2310"])
        self.assertIn("登錄", driver.script)
        self.assertIn("送出審核", driver.script)

    def test_fuel_card_register_uses_disaster_task_plate_only(self):
        request = AmbulanceReturnRequest(
            task_id="fuel-disaster-plate",
            created_at=datetime.now(),
            raw_text="",
            service_type="disaster",
            vehicle="新坡11",
            mileage_system_name="KEC-2608",
        )

        self.assertEqual(_fuel_card_labels(request), ["KEC-2608"])

    def test_fuel_query_period_switches_to_task_month(self):
        class FakeDriver:
            def __init__(self):
                self.period = "2026/06"
                self.scripts: list[str] = []
                self.clicked_query = False

            def execute_script(self, script: str, *args):
                self.scripts.append(script)
                if "FuelUseYM" in script and "queryFCNo" in script:
                    self.period = args[0]
                    self.clicked_query = True
                    return {"changed": True, "clicked": True, "value": self.period}
                if "__sinpoFuelQueryState" in script:
                    return {"refreshed": True, "dataReady": True}
                if "FuelUseYM" in script:
                    return self.period
                return None

        driver = FakeDriver()

        self.assertEqual(_ensure_fuel_query_period(driver, "2026/07"), "2026/07")
        self.assertTrue(driver.clicked_query)

    def test_fuel_query_period_keeps_matching_month(self):
        class FakeDriver:
            def __init__(self):
                self.period = "2026/07"
                self.scripts: list[str] = []
                self.clicked_query = False

            def execute_script(self, script: str, *args):
                self.scripts.append(script)
                if "FuelUseYM" in script and "queryFCNo" in script:
                    self.period = args[0]
                    self.clicked_query = True
                    return {"changed": True, "clicked": True, "value": self.period}
                if "__sinpoFuelQueryState" in script:
                    return {"refreshed": True, "dataReady": True}
                return self.period

        driver = FakeDriver()

        self.assertEqual(_ensure_fuel_query_period(driver, "2026/07"), "2026/07")
        self.assertEqual(_fuel_query_period(driver), "2026/07")
        self.assertTrue(driver.clicked_query)

    def test_fuel_query_results_require_target_month_data(self):
        class FakeDriver:
            def execute_script(self, script: str, *args):
                self.script = script
                return {
                    "refreshed": True,
                    "dataReady": False,
                    "dataPeriods": ["202607"],
                }

        driver = FakeDriver()

        self.assertFalse(_fuel_query_results_refreshed(driver, "2026/08"))

    def test_fuel_record_query_page_requires_exact_route_and_month_control(self):
        class FakeDriver:
            def __init__(self, path: str, has_month_control: bool = True):
                self.path = path
                self.has_month_control = has_month_control
                self.script = ""

            def execute_script(self, script: str):
                self.script = script
                return self.path == "/FUC04100/Query" and self.has_month_control

        fuel_query_driver = FakeDriver("/FUC04100/Query")
        fuel_query_without_month = FakeDriver("/FUC04100/Query", has_month_control=False)
        fuel_management_query_driver = FakeDriver("/FUC05000/Query")

        self.assertTrue(_is_ppe_fuel_record_page(fuel_query_driver))
        self.assertFalse(_is_ppe_fuel_record_page(fuel_query_without_month))
        self.assertFalse(_is_ppe_fuel_record_page(fuel_management_query_driver))
        self.assertIn("path === '/FUC04100/Query'", fuel_query_driver.script)
        self.assertIn("document.getElementById('FuelUseYM')", fuel_query_driver.script)
        self.assertNotIn("text.includes", fuel_query_driver.script)

    def test_fuel_query_uses_page_specific_query_function_not_sidebar_link(self):
        from ambulance_bot import selenium_fuel

        query = inspect.getsource(selenium_fuel.ensure_fuel_query_period)
        self.assertIn("typeof window.queryFCNo !== 'function'", query)
        self.assertIn("window.queryFCNo();", query)
        for module in (selenium_local_module, selenium_fuel):
            source = inspect.getsource(module)
            self.assertNotIn("text.includes('查詢')", source)
            self.assertNotIn("text.includes('Query')", source)

    def test_disaster_fuel_record_uses_the_shared_fuel_record_flow(self):
        source = Path(selenium_local_module.__file__).read_text(encoding="utf-8")

        self.assertEqual(source.count("def _prepare_fuel_record_form("), 1)
        self.assertIn("_prepare_fuel_record_form(", source)

    def test_fuel_record_detail_page_rejects_query_page(self):
        class FakeDriver:
            def __init__(self, path: str, ready: bool = True):
                self.path = path
                self.ready = ready
                self.script = ""

            def execute_script(self, script: str):
                self.script = script
                return self.path == "/FUC04100/Detail" and self.ready

        query_driver = FakeDriver("/FUC04100/Query")
        detail_driver = FakeDriver("/FUC04100/Detail")
        loading_detail_driver = FakeDriver("/FUC04100/Detail", ready=False)

        self.assertFalse(selenium_local_module._is_ppe_fuel_record_detail_page(query_driver))
        self.assertTrue(selenium_local_module._is_ppe_fuel_record_detail_page(detail_driver))
        self.assertFalse(selenium_local_module._is_ppe_fuel_record_detail_page(loading_detail_driver))
        self.assertIn("/FUC04100/Detail", detail_driver.script)

    def test_fuel_register_waits_for_detail_page_before_filling_grid(self):
        source = Path(selenium_local_module.__file__).read_text(encoding="utf-8")

        self.assertIn("if not _wait_for_ppe_fuel_record_detail_page(driver, timeout=30):", source)

    def test_duty_work_log_login_passes_the_full_request_to_priority_selection(self):
        class FakeDriver:
            pass

        captured: dict[str, object] = {}
        original_ensure_login = selenium_local_module._ensure_duty_login
        original_save_artifacts = selenium_local_module._save_artifacts
        try:
            selenium_local_module._ensure_duty_login = (
                lambda driver, request_or_preferred=None: captured.__setitem__("request", request_or_preferred) or False
            )
            selenium_local_module._save_artifacts = lambda *args, **kwargs: None
            request = AmbulanceReturnRequest(
                task_id="task-1",
                created_at=datetime(2026, 6, 7, 1, 0),
                raw_text="",
                driver="Bob",
                personnel=["Alice", "Bob", "Carol"],
                personnel_accounts=["B123017532", "tyfd00008", "tyfd00009"],
            )

            result = _prepare_duty_work_log_form(FakeDriver(), request, Path("."), Path("task.txt"))
        finally:
            selenium_local_module._ensure_duty_login = original_ensure_login
            selenium_local_module._save_artifacts = original_save_artifacts

        self.assertEqual(result.status, "needs_duty_login")
        self.assertIs(captured["request"], request)

    def test_duty_login_credential_attempts_prioritize_task_people_then_sync_account(self):
        previous_path = os.environ.get("DUTY_SAVED_LOGIN_PATH")
        previous_override = os.environ.get("DUTY_SAVED_LOGIN_PATH_OVERRIDE")
        try:
            with tempfile.TemporaryDirectory() as tmp:
                os.environ["DUTY_SAVED_LOGIN_PATH"] = str(Path(tmp) / "saved_login.json")
                os.environ["DUTY_SAVED_LOGIN_PATH_OVERRIDE"] = "1"
                save_duty_automation_credentials(
                    [
                        {"actor_no": "7", "name": "OnDuty", "user_id": "tyfd00007", "password": "pass7"},
                        {"actor_no": "1", "name": "Alice", "user_id": "tyfd00001", "password": "pass1"},
                        {"actor_no": "2", "name": "Bob", "user_id": "tyfd00002", "password": "pass2"},
                        {"actor_no": "3", "name": "Carol", "user_id": "tyfd00003", "password": "pass3"},
                        {"actor_no": "8", "name": "Sync", "user_id": "tyfd01510", "password": "pass8"},
                    ],
                    last_selected="tyfd01510",
                    last_synced="tyfd00007",
                )
                request = AmbulanceReturnRequest(
                    task_id="task-1",
                    created_at=datetime(2026, 6, 7, 1, 0),
                    raw_text="",
                    driver="Bob",
                    personnel=["Alice", "Bob", "Carol"],
                    personnel_accounts=["tyfd00001", "tyfd00002", "tyfd00003"],
                )

                attempts = _duty_login_credential_attempts(request)
        finally:
            if previous_path is None:
                os.environ.pop("DUTY_SAVED_LOGIN_PATH", None)
            else:
                os.environ["DUTY_SAVED_LOGIN_PATH"] = previous_path
            if previous_override is None:
                os.environ.pop("DUTY_SAVED_LOGIN_PATH_OVERRIDE", None)
            else:
                os.environ["DUTY_SAVED_LOGIN_PATH_OVERRIDE"] = previous_override

        self.assertEqual(
            [credential.user_id for credential in attempts],
            ["tyfd00002", "tyfd00001", "tyfd00003", "tyfd01510"],
        )

    def test_case_lookup_login_uses_latest_synced_duty_account_before_fixed_sync_account(self):
        class FakeDriver:
            def implicitly_wait(self, seconds):
                self.wait_seconds = seconds

        previous_path = os.environ.get("DUTY_SAVED_LOGIN_PATH")
        previous_override = os.environ.get("DUTY_SAVED_LOGIN_PATH_OVERRIDE")
        previous_account = os.environ.get("DUTY_ACCOUNT")
        previous_password = os.environ.get("DUTY_PASSWORD")
        captured: dict[str, object] = {}
        original_acquire = selenium_local_module._acquire_selenium_session
        original_release = selenium_local_module._release_selenium_session
        original_create_driver = selenium_local_module._create_driver
        original_timeouts = selenium_local_module._set_case_lookup_driver_timeouts
        original_window = selenium_local_module._set_window_size_if_enabled
        original_ensure_login = selenium_local_module._ensure_duty_login
        original_login_error = selenium_local_module._login_error_text
        original_save_artifacts = selenium_local_module._save_artifacts
        original_quit_driver = selenium_local_module._quit_driver
        try:
            with tempfile.TemporaryDirectory() as tmp:
                os.environ["DUTY_SAVED_LOGIN_PATH"] = str(Path(tmp) / "saved_login.json")
                os.environ["DUTY_SAVED_LOGIN_PATH_OVERRIDE"] = "1"
                save_credential_sync_payload(
                    {
                        "actor_no": "12",
                        "user_id": "tyfd01212",
                        "accounts": [
                            {"actor_no": "19", "name": "司機甲", "user_id": "tyfd01919", "password": "pass19"},
                            {"actor_no": "12", "name": "出勤乙", "user_id": "tyfd01212", "password": "pass12"},
                            {"actor_no": "8", "name": "固定同步", "user_id": "tyfd01510", "password": "pass8"},
                        ],
                    }
                )
                selenium_local_module._acquire_selenium_session = lambda owner: True
                selenium_local_module._release_selenium_session = lambda owner: None
                selenium_local_module._create_driver = lambda *args, **kwargs: FakeDriver()
                selenium_local_module._set_case_lookup_driver_timeouts = lambda driver: None
                selenium_local_module._set_window_size_if_enabled = lambda driver, site_key: None
                selenium_local_module._login_error_text = lambda driver: ""
                selenium_local_module._save_artifacts = lambda *args, **kwargs: None
                selenium_local_module._quit_driver = lambda driver: None

                def fake_ensure_login(driver, preferred_user_ids=None):
                    captured["preferred"] = preferred_user_ids
                    return False

                selenium_local_module._ensure_duty_login = fake_ensure_login

                result = selenium_local_module.query_duty_emergency_cases(Path(tmp), lookup_range="24h")
        finally:
            selenium_local_module._acquire_selenium_session = original_acquire
            selenium_local_module._release_selenium_session = original_release
            selenium_local_module._create_driver = original_create_driver
            selenium_local_module._set_case_lookup_driver_timeouts = original_timeouts
            selenium_local_module._set_window_size_if_enabled = original_window
            selenium_local_module._ensure_duty_login = original_ensure_login
            selenium_local_module._login_error_text = original_login_error
            selenium_local_module._save_artifacts = original_save_artifacts
            selenium_local_module._quit_driver = original_quit_driver
            if previous_path is None:
                os.environ.pop("DUTY_SAVED_LOGIN_PATH", None)
            else:
                os.environ["DUTY_SAVED_LOGIN_PATH"] = previous_path
            if previous_override is None:
                os.environ.pop("DUTY_SAVED_LOGIN_PATH_OVERRIDE", None)
            else:
                os.environ["DUTY_SAVED_LOGIN_PATH_OVERRIDE"] = previous_override
            if previous_account is None:
                os.environ.pop("DUTY_ACCOUNT", None)
            else:
                os.environ["DUTY_ACCOUNT"] = previous_account
            if previous_password is None:
                os.environ.pop("DUTY_PASSWORD", None)
            else:
                os.environ["DUTY_PASSWORD"] = previous_password

        self.assertEqual(captured["preferred"], ["tyfd01212", "tyfd01510"])
        self.assertEqual(result.status, "needs_duty_login")

    def test_id_number_from_cases_matches_synced_actor_and_name(self):
        credential = DutyCredential(
            user_id="tyfd01510",
            password="pass8",
            actor_no="8",
            name="曾彥綸",
        )
        cases = [
            {
                "personnel_hidden_raw": "21番 張家和 S124774209\n8番 曾彥綸 B123017532",
                "personnel_raw": "張家和、曾彥綸",
            }
        ]

        self.assertEqual(_id_number_from_cases_for_credential(cases, credential), "B123017532")

    def test_one_portal_login_fills_multiple_saved_personnel_from_the_picker(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
            "DUTY_SAVED_LOGIN_PATH": str(Path(tmp) / "saved_login.json"),
            "DUTY_SAVED_LOGIN_PATH_OVERRIDE": "1",
        }):
            save_duty_automation_credentials([
                {"actor_no": "8", "user_id": "example-08", "name": "測試甲", "password": "pass"},
                {"actor_no": "19", "user_id": "example-19", "name": "測試乙", "password": "pass"},
                {"actor_no": "20", "user_id": "example-20", "name": "測試丙", "password": "pass",
                 "id_number": "C200000003"},
            ], last_selected="8")
            driver = Mock()
            driver.execute_script.return_value = [
                {"name": "測試甲", "id_number": "A100000001"},
                {"name": "測試乙", "id_number": "B200000002"},
                {"name": "測試丙", "id_number": "Z100000004"},
                {"name": "未儲存", "id_number": "Z200000005"},
            ]
            runtime = selenium_local_module
            with (
                patch.object(runtime, "_create_driver", return_value=driver),
                patch.object(runtime, "_ensure_duty_login", return_value=True) as login,
                patch.object(runtime, "_open_case_query") as open_cases,
                patch.object(runtime, "_click_by_text_or_id"),
                patch.object(runtime, "_acquire_selenium_session", return_value=False),
                patch.object(runtime, "_set_case_lookup_driver_timeouts"),
            ):
                result = lookup_synced_credential_id_number(Path(tmp))

            self.assertEqual(result.status, "id_number_saved")
            login.assert_called_once()
            open_cases.assert_not_called()
            stored = {row.user_id: row.id_number for row in runtime.list_saved_duty_automation_credentials()}
            self.assertEqual(stored, {
                "example-08": "A100000001",
                "example-19": "B200000002",
                "example-20": "C200000003",
            })
            self.assertFalse((Path(tmp) / "cases" / "latest.json").exists())

    def test_case_lookup_pairs_parallel_fields_and_rejects_conflicting_personnel_ids(self):
        from ambulance_bot.duty_credentials import DutyCredential

        target = DutyCredential("example-08", "pass", name="測試甲")
        matching = {"personnel_hidden_raw": "B200000002,A100000001", "personnel_raw": "測試乙、測試甲"}
        mismatch = {"personnel_hidden_raw": "A100000001,B200000002", "personnel_raw": "測試甲"}
        conflict = {"personnel_hidden_raw": "Z100000003", "personnel_raw": "測試甲"}
        shifted = {"personnel_hidden_raw": "B200000002,,A100000001", "personnel_raw": "測試乙、測試甲、"}

        self.assertEqual(_id_number_from_cases_for_credential([matching], target), "A100000001")
        self.assertEqual(_id_number_from_cases_for_credential([mismatch], target), "")
        self.assertEqual(_id_number_from_cases_for_credential([shifted], target), "")
        self.assertEqual(_id_number_from_cases_for_credential([matching, conflict], target), "")

    def test_lookup_synced_credential_id_number_updates_saved_account_from_case_lookup(self):
        previous_path = os.environ.get("DUTY_SAVED_LOGIN_PATH")
        previous_override = os.environ.get("DUTY_SAVED_LOGIN_PATH_OVERRIDE")
        original_query = selenium_local_module.query_duty_emergency_cases
        try:
            with tempfile.TemporaryDirectory() as tmp:
                os.environ["DUTY_SAVED_LOGIN_PATH"] = str(Path(tmp) / "saved_login.json")
                os.environ["DUTY_SAVED_LOGIN_PATH_OVERRIDE"] = "1"
                save_duty_automation_credentials(
                    [
                        {
                            "actor_no": "8",
                            "name": "曾彥綸",
                            "user_id": "tyfd01510",
                            "password": "pass8",
                        }
                    ],
                    last_selected="8",
                )
                selenium_local_module.query_duty_emergency_cases = lambda artifacts_dir, lookup_range="24h", **kwargs: SimpleNamespace(
                    personnel_ids={},
                    ok=True,
                    status="cases_loaded",
                    detail="loaded",
                    cases=[
                        {
                            "personnel_hidden_raw": "8番 曾彥綸 B123017532",
                            "personnel_raw": "曾彥綸",
                        }
                    ],
                    path=Path(tmp) / "cases" / "latest.json",
                )

                result = lookup_synced_credential_id_number(Path(tmp))
                selected = load_synced_worker_credential()
        finally:
            selenium_local_module.query_duty_emergency_cases = original_query
            if previous_path is None:
                os.environ.pop("DUTY_SAVED_LOGIN_PATH", None)
            else:
                os.environ["DUTY_SAVED_LOGIN_PATH"] = previous_path
            if previous_override is None:
                os.environ.pop("DUTY_SAVED_LOGIN_PATH_OVERRIDE", None)
            else:
                os.environ["DUTY_SAVED_LOGIN_PATH_OVERRIDE"] = previous_override

        self.assertTrue(result.ok)
        self.assertEqual(result.id_number, "B123017532")
        self.assertIsNotNone(selected)
        assert selected is not None
        self.assertEqual(selected.id_number, "B123017532")

    def test_ppe_login_error_page_is_not_treated_as_login_result(self):
        class FakeDriver:
            def execute_script(self, script):
                if "document.body" in script:
                    return "帳密錯誤"
                return False

        class FakeWait:
            def __init__(self, driver, timeout):
                self.driver = driver

            def until(self, predicate):
                return predicate(self.driver)

        with patch.object(selenium_local_module, "WebDriverWait", FakeWait):
            self.assertFalse(selenium_local_module._wait_for_ppe_login_result(FakeDriver(), timeout=1))

    def test_ppe_login_error_text_accepts_common_credential_failure_variants(self):
        for message in ("帳密錯誤", "帳號或密碼錯誤", "帳號、密碼錯誤或帳號不存在"):
            with self.subTest(message=message):
                self.assertTrue(selenium_local_module._is_ppe_login_error_text(message))

    def test_duty_login_tries_next_candidate_after_failure(self):
        class FakeDriver:
            def get(self, url):
                self.url = url

        attempted: list[str] = []
        original_attempts = selenium_local_module._duty_login_credential_attempts
        original_attempt_login = selenium_local_module._attempt_duty_login
        original_looks_logged_in = selenium_local_module._looks_logged_in
        original_sleep = selenium_local_module.time.sleep
        try:
            selenium_local_module._looks_logged_in = lambda driver: False
            selenium_local_module.time.sleep = lambda seconds: None
            selenium_local_module._duty_login_credential_attempts = lambda preferred_user_ids=None: [
                DutyCredential("driver", "driver-pass"),
                DutyCredential("other", "other-pass"),
                DutyCredential("sync", "sync-pass"),
            ]
            selenium_local_module._attempt_duty_login = (
                lambda driver, credential: attempted.append(credential.user_id) or credential.user_id == "sync"
            )

            result = _ensure_duty_login(FakeDriver(), ["driver", "other"])
        finally:
            selenium_local_module._duty_login_credential_attempts = original_attempts
            selenium_local_module._attempt_duty_login = original_attempt_login
            selenium_local_module._looks_logged_in = original_looks_logged_in
            selenium_local_module.time.sleep = original_sleep

        self.assertTrue(result)
        self.assertEqual(attempted, ["driver", "other", "sync"])

    def test_extract_emergency_cases_includes_fire_cases(self):
        class FakeDriver:
            def execute_script(self, script):
                self.script = script
                return [{"case_id": "20260610170000001", "category": "火災", "reason": "火災"}]

        driver = FakeDriver()
        cases = selenium_local_module._extract_emergency_cases(driver)

        self.assertEqual(cases[0]["category"], "火災")
        self.assertEqual(cases[0]["reason"], "火災")
        self.assertIn("includes('火災')", driver.script)
        self.assertIn("summary_type:", driver.script)
        self.assertIn("address: chooseParts[8] || cells[4] || ''", driver.script)

    def test_extract_emergency_cases_includes_disaster_rescue_cases(self):
        class FakeDriver:
            def execute_script(self, script):
                self.script = script
                return [{"case_id": "20260722170000001", "category": "災害搶救-輸電線路災害", "reason": "輸電線路災害"}]

        driver = FakeDriver()
        cases = selenium_local_module._extract_emergency_cases(driver)

        self.assertEqual(cases[0]["category"], "災害搶救-輸電線路災害")
        self.assertEqual(cases[0]["reason"], "輸電線路災害")
        self.assertIn("includes('災害搶救')", driver.script)
        self.assertIn("category.includes('災害搶救') ? '災害搶救'", driver.script)

    def test_extract_emergency_cases_includes_salvaged_body_as_drowning(self):
        class FakeDriver:
            def execute_script(self, script):
                self.script = script
                return [{"case_id": "20260710170000001", "category": "其他-打撈浮屍", "reason": "溺水"}]

        driver = FakeDriver()
        cases = selenium_local_module._extract_emergency_cases(driver)

        self.assertEqual(cases[0]["category"], "其他-打撈浮屍")
        self.assertEqual(cases[0]["reason"], "溺水")
        self.assertIn("includes('其他-打撈浮屍')", driver.script)
        self.assertIn("isSalvagedBody ? '溺水'", driver.script)

    def test_select_vehicle_record_reads_offscreen_kendo_rows(self):
        class FakeDriver:
            def __init__(self):
                self.script = ""

            def find_elements(self, *_args):
                return []

            def execute_script(self, script, *args):
                self.script = script
                self.args = args
                return True

        driver = FakeDriver()

        _select_vehicle_record(driver, "CDD-2171")

        self.assertEqual(("CDD-2171",), driver.args)
        self.assertIn("'License'", driver.script)
        self.assertIn("dataSource.data()", driver.script)
        self.assertIn("serverPaged", driver.script)
        self.assertIn("getBoundingClientRect().height", driver.script)
        self.assertIn("scrollIntoView", driver.script)
        self.assertIn("scrollTop", driver.script)

    def test_select_vehicle_record_retries_when_edit_button_is_obscured(self):
        class Button:
            def __init__(self):
                self.click_count = 0

            def click(self):
                self.click_count += 1
                if self.click_count == 1:
                    raise selenium_local_module.ElementClickInterceptedException(
                        "Other element: jquery-spinner"
                    )

        class FakeDriver:
            def __init__(self):
                self.button = Button()

            def find_elements(self, *_args):
                return [self.button]

        driver = FakeDriver()
        real_wait = selenium_local_module.WebDriverWait
        with patch.object(
            selenium_local_module,
            "WebDriverWait",
            side_effect=lambda current, _timeout: real_wait(current, 0.05, poll_frequency=0.001),
        ), patch.object(selenium_local_module.time, "sleep"):
            _select_vehicle_record(driver, "EPE-6126")

        self.assertEqual(2, driver.button.click_count)

    def test_select_vehicle_record_retries_after_server_paging(self):
        class FakeDriver:
            def __init__(self):
                self.calls = 0

            def find_elements(self, *_args):
                return []

            def execute_script(self, _script, *_args):
                if _script == selenium_local_module._site._SCRIPT:
                    return None
                self.calls += 1
                if self.calls == 1:
                    return {"ok": False, "vehicle_found": False, "needs_retry": True, "next_page": 2}
                return {"ok": True, "vehicle_found": True, "row_index": 1}

        driver = FakeDriver()

        _select_vehicle_record(driver, "CDD-2171")

        self.assertEqual(2, driver.calls)

    def test_attach_case_form_details_reuses_cached_personnel(self):
        cases = [{"case_id": "20260603080000001", "address": "新坡分隊"}]
        previous = {
            "20260603080000001": {
                "case_id": "20260603080000001",
                "personnel": ["曾彥綸"],
                "personnel_raw": "曾彥綸",
                "case_date": "1150603",
            }
        }

        result = _attach_case_form_details(None, cases, artifacts_dir=None, previous_cases=previous)

        self.assertEqual(result[0]["personnel"], ["曾彥綸"])
        self.assertEqual(result[0]["case_date"], "1150603")
        self.assertEqual(result[0]["detail_status"], "case_detail_cached")

    def test_write_json_atomic_and_previous_case_details(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "latest.json"
            _write_json_atomic(
                path=path,
                payload={"cases": [{"case_id": "20260603080000001", "personnel": ["曾彥綸"]}]},
            )

            with open(path, encoding="utf-8") as handle:
                self.assertEqual(json.load(handle)["cases"][0]["case_id"], "20260603080000001")
            details = _previous_case_details(path)
            self.assertEqual(details["20260603080000001"]["personnel"], ["曾彥綸"])

    def test_daily_vehicle_mileage_query_reads_without_preparing_or_saving_a_record(self):
        class FakeDriver:
            def implicitly_wait(self, _seconds):
                pass

            def get(self, _url):
                pass

        target = {"vehicle_key": "KEC-2608", "ppe_name": "KEC-2608", "labels": ["新坡91"]}
        driver = FakeDriver()
        with tempfile.TemporaryDirectory() as tmp, patch.object(
            selenium_local_module,
            "_acquire_selenium_session",
            return_value=True,
        ), patch.object(
            selenium_local_module,
            "_create_driver",
            return_value=driver,
        ), patch.object(
            selenium_local_module,
            "_ensure_ppe_vehicle_mileage_session",
            return_value=True,
        ), patch.object(
            selenium_local_module,
            "_wait_for_ppe_vehicle_mileage_page",
            return_value=True,
        ), patch.object(
            selenium_local_module,
            "_click_text_if_present",
        ), patch.object(
            selenium_local_module.time,
            "sleep",
        ), patch.object(
            selenium_local_module,
            "_select_vehicle_record",
        ) as select_vehicle, patch.object(
            selenium_local_module,
            "_select_daily_vehicle_mileage_month",
        ) as select_month, patch.object(
            selenium_local_module,
            "_wait_for_vehicle_mileage_detail",
            return_value=[],
        ) as detail_ready, patch.object(
            selenium_local_module,
            "_extract_latest_vehicle_mileage_record",
            return_value={"mileage": "12345", "record_end_date": "20260821", "record_end_time": "1800"},
        ), patch.object(
            selenium_local_module,
            "_prepare_vehicle_mileage_form",
        ) as prepare, patch.object(
            selenium_local_module,
            "_save_vehicle_mileage_form",
        ) as save, patch.object(
            selenium_local_module,
            "_release_selenium_session",
        ), patch.object(
            selenium_local_module,
            "_quit_driver",
        ) as quit_driver:
            results = selenium_local_module.query_daily_vehicle_mileages(
                [target],
                Path(tmp),
                now=datetime(2026, 8, 22, 6, 0),
            )

        self.assertEqual(
            [
                {
                    "vehicle_key": "KEC-2608",
                    "ppe_name": "KEC-2608",
                    "labels": ["新坡91"],
                    "status": "daily_vehicle_mileage_synced",
                    "mileage": "12345",
                    "record_end_date": "20260821",
                    "record_end_time": "1800",
                    "detail": "已讀取 PPE 最新里程。",
                }
            ],
            results,
        )
        select_month.assert_called_once_with(driver, "2026/08")
        select_vehicle.assert_called_once_with(driver, "KEC-2608")
        detail_ready.assert_called_once_with(driver, "2026/08")
        prepare.assert_not_called()
        save.assert_not_called()
        quit_driver.assert_called_once_with(driver)

    def test_daily_vehicle_mileage_uses_previous_month_when_current_month_is_empty(self):
        class FakeDriver:
            def implicitly_wait(self, _seconds):
                pass

            def get(self, _url):
                pass

        target = {"vehicle_key": "KEC-2608", "ppe_name": "KEC-2608", "labels": ["新坡91"]}
        driver = FakeDriver()
        with tempfile.TemporaryDirectory() as tmp, patch.object(
            selenium_local_module,
            "_acquire_selenium_session",
            return_value=True,
        ), patch.object(
            selenium_local_module,
            "_create_driver",
            return_value=driver,
        ), patch.object(
            selenium_local_module,
            "_ensure_ppe_vehicle_mileage_session",
            return_value=True,
        ), patch.object(
            selenium_local_module,
            "_wait_for_ppe_vehicle_mileage_page",
            return_value=True,
        ), patch.object(
            selenium_local_module,
            "_click_text_if_present",
        ), patch.object(
            selenium_local_module.time,
            "sleep",
        ), patch.object(
            selenium_local_module,
            "_select_vehicle_record",
        ), patch.object(
            selenium_local_module,
            "_extract_latest_vehicle_mileage_record",
            side_effect=[
                {"mileage": "", "record_end_date": "", "record_end_time": ""},
                {"mileage": "12345", "record_end_date": "20260731", "record_end_time": "1800"},
            ],
        ), patch.object(
            selenium_local_module,
            "_select_daily_vehicle_mileage_month",
        ) as select_month, patch.object(
            selenium_local_module,
            "_wait_for_vehicle_mileage_detail",
            return_value=[],
        ) as detail_ready, patch.object(
            selenium_local_module,
            "_release_selenium_session",
        ), patch.object(
            selenium_local_module,
            "_quit_driver",
        ):
            results = selenium_local_module.query_daily_vehicle_mileages(
                [target],
                Path(tmp),
                now=datetime(2026, 8, 22, 6, 0),
            )

        self.assertEqual("daily_vehicle_mileage_synced", results[0]["status"])
        self.assertEqual("12345", results[0]["mileage"])
        self.assertEqual("20260731", results[0]["record_end_date"])
        self.assertEqual("已讀取 PPE 2026/07 最新里程。", results[0]["detail"])
        self.assertEqual([call(driver, "2026/08"), call(driver, "2026/07")], detail_ready.call_args_list)
        self.assertEqual(
            [call(driver, "2026/08"), call(driver, "2026/07")],
            select_month.call_args_list,
        )

    def test_daily_vehicle_mileage_looks_back_up_to_six_previous_months_when_needed(self):
        target = {"vehicle_key": "KEC-2608", "ppe_name": "KEC-2608", "labels": ["新坡91"]}
        driver = object()
        empty_record = {"mileage": "", "record_end_date": "", "record_end_time": ""}
        recovered_record = {"mileage": "12345", "record_end_date": "20260228", "record_end_time": "1800"}

        with patch.object(
            selenium_local_module,
            "_read_daily_vehicle_mileage_for_month",
            side_effect=[empty_record, empty_record, empty_record, empty_record, empty_record, empty_record, recovered_record],
        ) as read_month:
            result = selenium_local_module._query_daily_vehicle_mileage(
                driver,
                target,
                query_now=datetime(2026, 8, 22, 6, 0),
            )

        self.assertEqual("daily_vehicle_mileage_synced", result["status"])
        self.assertEqual("12345", result["mileage"])
        self.assertEqual("已讀取 PPE 2026/02 最新里程。", result["detail"])
        self.assertEqual(
            [
                call(driver, target, "2026/08"),
                call(driver, target, "2026/07"),
                call(driver, target, "2026/06"),
                call(driver, target, "2026/05"),
                call(driver, target, "2026/04"),
                call(driver, target, "2026/03"),
                call(driver, target, "2026/02"),
            ],
            read_month.call_args_list,
        )

    def test_daily_vehicle_mileage_does_not_fallback_after_query_error(self):
        class FakeDriver:
            def implicitly_wait(self, _seconds):
                pass

            def get(self, _url):
                pass

        target = {"vehicle_key": "KEC-2608", "ppe_name": "KEC-2608", "labels": ["新坡91"]}
        driver = FakeDriver()
        with tempfile.TemporaryDirectory() as tmp, patch.object(
            selenium_local_module,
            "_acquire_selenium_session",
            return_value=True,
        ), patch.object(
            selenium_local_module,
            "_create_driver",
            return_value=driver,
        ), patch.object(
            selenium_local_module,
            "_ensure_ppe_vehicle_mileage_session",
            return_value=True,
        ), patch.object(
            selenium_local_module,
            "_wait_for_ppe_vehicle_mileage_page",
            return_value=True,
        ), patch.object(
            selenium_local_module,
            "_click_text_if_present",
        ), patch.object(
            selenium_local_module.time,
            "sleep",
        ), patch.object(
            selenium_local_module,
            "_select_vehicle_record",
        ), patch.object(
            selenium_local_module,
            "_extract_latest_vehicle_mileage_record",
            side_effect=selenium_local_module.WebDriverException("PPE grid unavailable"),
        ), patch.object(
            selenium_local_module,
            "_select_daily_vehicle_mileage_month",
        ) as select_month, patch.object(
            selenium_local_module,
            "_release_selenium_session",
        ), patch.object(
            selenium_local_module,
            "_quit_driver",
        ):
            results = selenium_local_module.query_daily_vehicle_mileages(
                [target],
                Path(tmp),
                now=datetime(2026, 8, 22, 6, 0),
            )

        self.assertEqual("daily_vehicle_mileage_failed", results[0]["status"])
        self.assertEqual([call(driver, "2026/08")], select_month.call_args_list)

    def test_daily_vehicle_mileage_previous_month_handles_year_boundary_and_roc_dates(self):
        self.assertEqual(
            "2025/12",
            selenium_local_module._daily_vehicle_mileage_previous_month(datetime(2026, 1, 1, 6, 0)),
        )
        self.assertTrue(
            selenium_local_module._daily_vehicle_mileage_record_matches_month(
                {"record_end_date": "1141231"},
                "2025/12",
            )
        )

    def test_daily_vehicle_mileage_period_switch_uses_live_kendo_period_picker(self):
        class FakeDriver:
            def execute_script(self, script, *args):
                if not args:
                    return True
                self.script = script
                self.target_month = args[0]
                return {"ok": True, "value": self.target_month}

        driver = FakeDriver()

        selenium_local_module._select_daily_vehicle_mileage_month(driver, "2026/07")

        self.assertEqual("2026/07", driver.target_month)
        self.assertIn("getElementById('period')", driver.script)
        self.assertIn("kendoDatePicker", driver.script)
        self.assertNotIn("query.click()", driver.script)


if __name__ == "__main__":
    unittest.main()
