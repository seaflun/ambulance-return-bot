import os
import inspect
import tempfile
import unittest
from datetime import datetime
from functools import wraps
from pathlib import Path
from unittest.mock import Mock, patch

import consumables_login as consumables_login_module
from ambulance_bot.duty_credentials import save_duty_automation_credentials
from ambulance_bot.duty_credentials import update_saved_credential_id_number
from ambulance_bot.models import AmbulanceReturnRequest
from consumables_login import (
    _assert_consumable_rows_match,
    _case_id_sid_fragments,
    _consumable_detail_vehicle_label,
    _consumable_sid_score,
    _distribute_consumables,
    _emm_temsis_id_from_href,
    _find_consumable_detail_href,
    _find_consumable_detail_hrefs,
    _click_next_consumable_page_if_present,
    _load_acs_credentials,
    _patient_sid_parts,
    _wait_for_consumable_detail_page,
    open_consumable_record_for_task,
    save_consumables_record_enabled,
)


def _ready_single_page_query(test):
    """Keep row-matching fixtures separate from the independently tested browser contract."""
    @wraps(test)
    def run(*args, **kwargs):
        with patch.object(consumables_login_module, "_consumable_list_ui_ready", return_value=True), patch.object(
            consumables_login_module, "_prepare_consumable_list_snapshot", return_value=True
        ), patch.object(consumables_login_module, "_click_next_consumable_page_if_present", return_value=False):
            return test(*args, **kwargs)
    return run


class ConsumablesLoginTests(unittest.TestCase):
    def test_only_missing_case_can_requery_once_before_detail(self):
        module = consumables_login_module
        missing = module._NoMatchingConsumableRow("missing")
        request = Mock(case_id="20260713080500001")
        for errors, expected, refresh in [
            ([["link"]], ["link"], 0),
            ([missing, ["link"]], ["link"], 1),
            ([missing, missing], None, 1),
            ([RuntimeError("inconsistent")], None, 0),
        ]:
            with self.subTest(expected=expected, refresh=refresh), patch.object(
                module, "_find_consumable_detail_hrefs", side_effect=errors,
            ) as find, patch.object(module, "_prepare_consumable_list_snapshot", return_value=True) as query, \
                    patch.object(module.time, "sleep"):
                if expected:
                    self.assertEqual(module._lookup_consumable_records(Mock(), request, Mock(), None, None), expected)
                else:
                    with self.assertRaises(RuntimeError):
                        module._lookup_consumable_records(Mock(), request, Mock(), None, None)
                self.assertEqual(query.call_count, refresh)
                self.assertEqual(find.call_count, len(errors))

    def test_missing_case_cancel_or_refresh_failure_never_opens_detail(self):
        module = consumables_login_module
        with patch.object(module, "_find_consumable_detail_hrefs",
                          side_effect=module._NoMatchingConsumableRow("missing")) as find, \
                patch.object(module, "_prepare_consumable_list_snapshot", return_value=False) as query, \
                patch.object(module.time, "sleep"):
            for case, cancel in [("", None), ("20260713080500001", Mock(side_effect=RuntimeError("cancel"))),
                                 ("20260713080500001", None)]:
                with self.assertRaises(RuntimeError):
                    module._lookup_consumable_records(Mock(), Mock(case_id=case), Mock(), cancel, None)
            self.assertEqual(query.call_count, 1)
            self.assertEqual(find.call_count, 3)

    def test_sso_official_lock_banner_without_alert_class_switches_to_backup_once(self):
        from ambulance_bot.duty_credentials import DutyCredential

        banner = "登入失敗3次以上，鎖定帳號15分鐘，15分鐘後可再重新登入"
        primary = DutyCredential("user8", "primary-test", actor_no="8", id_number="A123456789")
        backup = DutyCredential("backup19", "backup-test", actor_no="19", id_number="B123456789")
        driver = Mock()
        driver.find_elements.side_effect = lambda by, value: (
            [Mock(text=banner + "\n救急救難一站通\n驗證碼\n密碼管理辦法")]
            if by == consumables_login_module.By.TAG_NAME and value == "body" else []
        )

        def fill(_driver, _wait, account, _password, _attempt):
            driver.active_account = account

        with patch.object(consumables_login_module, "_acs_credential_attempts", return_value=[
            (primary, "同步帳號"), (backup, "備援同步帳號"),
        ]), patch.object(consumables_login_module, "_fill_login_form", side_effect=fill) as submit, patch.object(
            consumables_login_module, "_wait_until_sso_login_finished"
        ), patch.object(consumables_login_module, "_sso_login_succeeded",
                        side_effect=lambda d: d.active_account == backup.id_number):
            account, _wait = consumables_login_module._login_sso(driver, primary.id_number, primary.password, None, None)
        self.assertEqual(account, backup.id_number)
        self.assertEqual([call.args[2] for call in submit.call_args_list], [primary.id_number, backup.id_number])
        self.assertIn("備援同步帳號", driver._consumables_login_audit)

    def test_sso_lock_banner_is_not_misclassified_as_captcha_error(self):
        self.assertTrue(consumables_login_module._sso_credentials_rejected(
            "驗證碼錯誤後，登入失敗3次以上，鎖定帳號15分鐘"))
        self.assertTrue(consumables_login_module._sso_credentials_rejected("帳號鎖定中，請稍後再試"))
        self.assertFalse(consumables_login_module._sso_credentials_rejected("驗證碼錯誤，請重新輸入"))

    def test_sso_error_reader_returns_only_banner_not_footer_or_form_labels(self):
        banner = "登入失敗 3 次以上，鎖定帳號 15 分鐘，15 分鐘後可再重新登入"
        driver = Mock()
        driver.find_elements.side_effect = lambda by, value: (
            [Mock(text=banner + "\n驗證碼\n帳號被停用時將無法使用本系統")]
            if by == consumables_login_module.By.TAG_NAME and value == "body" else []
        )
        self.assertEqual(consumables_login_module._login_error_text(driver), banner)

    def test_sso_error_reader_ignores_general_password_policy(self):
        driver = Mock()
        driver.find_elements.side_effect = lambda by, value: (
            [Mock(text="救急救難一站通\n驗證碼\n帳號被停用時將無法使用本系統")]
            if by == consumables_login_module.By.TAG_NAME and value == "body" else []
        )
        self.assertEqual(consumables_login_module._login_error_text(driver), "")

    def test_sso_skips_missing_ids_and_duplicate_accounts_when_falling_back(self):
        from ambulance_bot.duty_credentials import DutyCredential

        credentials = [
            (DutyCredential("user8", "primary-test", actor_no="8", id_number="A123456789"), "同步帳號"),
            (DutyCredential("tyfd00788", "backup-test", actor_no="19"), "備援同步帳號"),
            (DutyCredential("alias8", "alias-test", actor_no="12", id_number="A123456789"), "任務司機"),
            (DutyCredential("person21", "person-test", actor_no="21", id_number="D123456789"), "出勤人員"),
        ]
        with patch.object(consumables_login_module, "_acs_credential_attempts", return_value=credentials), patch.object(
            consumables_login_module, "_fill_login_form"
        ) as fill, patch.object(consumables_login_module, "_wait_until_sso_login_finished"), patch.object(
            consumables_login_module, "_sso_login_succeeded", side_effect=[False, True]
        ), patch.object(consumables_login_module, "_login_error_text", return_value="帳號或密碼錯誤"):
            account, _wait = consumables_login_module._login_sso(Mock(), "A123456789", "primary-test", Mock(), None)
        self.assertEqual(account, "D123456789")
        self.assertEqual([call.args[2:4] for call in fill.call_args_list],
                         [("A123456789", "primary-test"), ("D123456789", "person-test")])

    def test_sso_page_timeout_does_not_try_another_account(self):
        from ambulance_bot.duty_credentials import DutyCredential
        from selenium.common.exceptions import TimeoutException

        backup = DutyCredential("tyfd00788", "backup-test", actor_no="19", id_number="B123456789")
        with patch.object(consumables_login_module, "_acs_credential_attempts", return_value=[
            (backup, "備援同步帳號"),
        ]), patch.object(consumables_login_module, "_fill_login_form") as fill, patch.object(
            consumables_login_module, "_wait_until_sso_login_finished", side_effect=TimeoutException("page timeout")
        ):
            with self.assertRaises(TimeoutException):
                consumables_login_module._login_sso(Mock(), "A123456789", "primary-test", None, None)
        self.assertEqual(fill.call_count, 1)

    def test_sso_uses_task_personnel_after_both_sync_accounts_are_rejected(self):
        from ambulance_bot.duty_credentials import DutyCredential

        credentials = [
            (DutyCredential("user8", "primary-test", actor_no="8", id_number="A123456789"), "同步帳號"),
            (DutyCredential("tyfd00788", "backup-test", actor_no="19", id_number="B123456789"), "備援同步帳號"),
            (DutyCredential("driver12", "driver-test", actor_no="12", id_number="C123456789"), "任務司機"),
            (DutyCredential("person21", "person-test", actor_no="21", id_number="D123456789"), "出勤人員"),
        ]
        driver = Mock()
        with patch.object(consumables_login_module, "_acs_credential_attempts", return_value=credentials), patch.object(
            consumables_login_module, "_fill_login_form"
        ) as fill, patch.object(consumables_login_module, "_wait_until_sso_login_finished"), patch.object(
            consumables_login_module, "_sso_login_succeeded", side_effect=[False, False, False, True]
        ), patch.object(consumables_login_module, "_login_error_text", return_value="帳號或密碼錯誤"):
            account, _wait = consumables_login_module._login_sso(driver, "A123456789", "primary-test", Mock(), None)
        self.assertEqual(account, "D123456789")
        self.assertEqual([call.args[2] for call in fill.call_args_list], [c.id_number for c, _source in credentials])
        self.assertIn("出勤人員", driver._consumables_login_audit)
        self.assertIn("21番", driver._consumables_login_audit)

    def test_consumables_result_includes_actual_backup_login_audit(self):
        driver = Mock()
        driver._consumables_login_audit = "登入帳號：耗材=備援同步帳號，19番 備援 - B12***789"
        with patch.object(consumables_login_module, "_open_consumable_record_for_task", return_value="已完成。"):
            result = open_consumable_record_for_task(driver, Mock())
        self.assertIn(driver._consumables_login_audit, result)
        self.assertIn("已完成。", result)

    def test_sso_rejected_primary_uses_backup_and_records_masked_actual_account(self):
        from ambulance_bot.duty_credentials import DutyCredential

        primary = DutyCredential("user8", "primary-test", actor_no="8", id_number="A123456789")
        backup = DutyCredential("tyfd00788", "backup-test", actor_no="19", id_number="B123456789")
        driver = Mock()
        progress = Mock()
        with patch.object(consumables_login_module, "_acs_credential_attempts", return_value=[
            (primary, "同步帳號"), (backup, "備援同步帳號"),
        ]), patch.object(consumables_login_module, "_fill_login_form") as fill, patch.object(
            consumables_login_module, "_wait_until_sso_login_finished"
        ), patch.object(consumables_login_module, "_sso_login_succeeded", side_effect=[False, True]), patch.object(
            consumables_login_module, "_login_error_text", return_value="帳號或密碼錯誤"
        ):
            account, _wait = consumables_login_module._login_sso(
                driver, primary.id_number, primary.password, None, progress)
        self.assertEqual(account, backup.id_number)
        self.assertEqual([call.args[2:4] for call in fill.call_args_list],
                         [(primary.id_number, primary.password), (backup.id_number, backup.password)])
        self.assertIn("備援同步帳號", driver._consumables_login_audit)
        self.assertIn("19番", driver._consumables_login_audit)
        for secret in (primary.password, backup.password, primary.id_number, backup.id_number):
            self.assertNotIn(secret, driver._consumables_login_audit)

    def test_sso_captcha_failure_retries_primary_without_switching_accounts(self):
        from ambulance_bot.duty_credentials import DutyCredential

        primary = DutyCredential("user8", "primary-test", actor_no="8", id_number="A123456789")
        backup = DutyCredential("tyfd00788", "backup-test", actor_no="19", id_number="B123456789")
        with patch.object(consumables_login_module, "_acs_credential_attempts", return_value=[
            (primary, "同步帳號"), (backup, "備援同步帳號"),
        ]), patch.object(consumables_login_module, "_fill_login_form") as fill, patch.object(
            consumables_login_module, "_wait_until_sso_login_finished"
        ), patch.object(consumables_login_module, "_sso_login_succeeded", return_value=False), patch.object(
            consumables_login_module, "_login_error_text", return_value="驗證碼錯誤"
        ):
            with self.assertRaisesRegex(RuntimeError, "一站通登入失敗"):
                consumables_login_module._login_sso(Mock(), primary.id_number, primary.password, None, None)
        self.assertEqual(fill.call_count, consumables_login_module.MAX_LOGIN_ATTEMPTS)
        self.assertTrue(all(call.args[2] == primary.id_number for call in fill.call_args_list))

    def test_consumables_operation_failure_captures_task_and_vehicle_evidence(self):
        request = AmbulanceReturnRequest(
            task_id="consumables-capture",
            created_at=datetime(2026, 7, 20, 15, 0),
            raw_text="",
            vehicle="新坡92",
        )
        driver = Mock()
        with tempfile.TemporaryDirectory() as tmp, patch.object(
            consumables_login_module,
            "_open_consumable_record_for_task",
            side_effect=RuntimeError("Timed out receiving message from renderer"),
        ), patch.object(
            consumables_login_module,
            "capture_failure_artifacts",
            return_value={"category": "web_renderer_timeout", "reason": "網頁卡住"},
            create=True,
        ) as capture:
            with self.assertRaisesRegex(RuntimeError, "browser_failure:web_renderer_timeout"):
                open_consumable_record_for_task(
                    driver,
                    request,
                    artifacts_dir=Path(tmp),
                )

        capture.assert_called_once()
        self.assertEqual(capture.call_args.args[2], request.task_id)
        self.assertEqual(capture.call_args.args[3], "consumables")
        self.assertEqual(capture.call_args.kwargs["vehicle"], request.vehicle)

    def test_consumable_maintenance_page_waits_for_target_before_retrying(self):
        class FakeElement:
            text = "救急救難一站通首頁"

        class FakeDriver:
            def __init__(self):
                self.current_url = "https://nfaemsap3.nfa.gov.tw/ACS/ACS13001"
                self.opened_urls = []

            def get(self, url):
                self.opened_urls.append(url)
                self.current_url = "https://nfaemsap3.nfa.gov.tw/ACS/ACS13001"

            def execute_script(self, _script):
                return "complete"

            def find_elements(self, _by, _value):
                return []

            def find_element(self, _by, _value):
                return FakeElement()

        class FakeWait:
            def __init__(self, driver):
                self.driver = driver
                self.calls = 0

            def until(self, predicate):
                self.calls += 1
                if predicate(self.driver):
                    return True
                self.driver.current_url = consumables_login_module.ACS_URL
                return predicate(self.driver)

        driver = FakeDriver()
        wait = FakeWait(driver)
        with patch.object(consumables_login_module.time, "sleep"):
            consumables_login_module._open_consumable_maintenance_page(driver, wait)

        self.assertEqual(driver.opened_urls, [consumables_login_module.ACS_URL])
        self.assertEqual(wait.calls, 1)

    def test_consumable_maintenance_page_rejects_detail_breadcrumb(self):
        driver = Mock(current_url="https://nfaemsap3.nfa.gov.tw/ACS/ACS15002?emmTemsisid=synthetic")
        driver.find_element.return_value.text = "耗材紀錄 救護紀錄表耗材維護 救護紀錄表列表"
        driver.find_elements.return_value = []
        driver.execute_script.return_value = "complete"

        self.assertFalse(consumables_login_module._is_consumable_maintenance_page_ready(driver))

    def test_consumable_maintenance_page_rejects_route_name_in_other_urls(self):
        for url in (
            "https://nfaemsap3.nfa.gov.tw/ACS/ACS15002?returnUrl=/ACS/ACS15001",
            "https://nfaemsap3.nfa.gov.tw/ACS/ACS15001-extra",
            "https://nfaemsap3.nfa.gov.tw/SSO/?next=ACS15001",
            "https://example.invalid/ACS/ACS15001",
        ):
            with self.subTest(url=url):
                driver = Mock(current_url=url)
                driver.find_element.return_value.text = "救護紀錄表耗材維護"
                driver.find_elements.return_value = [object()]
                driver.execute_script.return_value = "complete"

                self.assertFalse(consumables_login_module._is_consumable_maintenance_page_ready(driver))

    def test_consumable_maintenance_page_requires_complete_document_without_table_contract(self):
        for ready_state, has_table, expected in (
            ("loading", True, False),
            ("interactive", True, False),
            ("complete", False, True),
            ("complete", True, True),
        ):
            with self.subTest(ready_state=ready_state, has_table=has_table):
                driver = Mock(current_url=consumables_login_module.ACS_URL + "?page=1")
                driver.execute_script.return_value = ready_state
                driver.find_elements.return_value = [object()] if has_table else []

                self.assertEqual(
                    consumables_login_module._is_consumable_maintenance_page_ready(driver),
                    expected,
                )

    def test_consumable_maintenance_navigation_waits_for_complete_list_then_content_links(self):
        class FakeDriver:
            def __init__(self):
                self.current_url = "https://nfaemsap3.nfa.gov.tw/ACS/ACS15002?emmTemsisid=synthetic"
                self.ready_state = "complete"
                self.opened_urls = []

            def get(self, url):
                self.opened_urls.append(url)

            def find_element(self, _by, _value):
                return Mock(text="救護紀錄表耗材維護 救護紀錄表列表")

            def find_elements(self, _by, _value):
                return []

            def execute_script(self, _script):
                return self.ready_state

        class FakeWait:
            def __init__(self, driver):
                self.driver = driver
                self.observed_ready = []

            def until(self, predicate):
                self.observed_ready.append(bool(predicate(self.driver)))
                if self.observed_ready[-1]:
                    return True
                self.driver.current_url = consumables_login_module.ACS_URL
                self.driver.ready_state = "interactive"
                self.observed_ready.append(bool(predicate(self.driver)))
                self.driver.ready_state = "complete"
                self.observed_ready.append(bool(predicate(self.driver)))
                return self.observed_ready[-1]

        driver = FakeDriver()
        wait = FakeWait(driver)
        consumables_login_module._open_consumable_maintenance_page(driver, wait)

        self.assertEqual(wait.observed_ready, [False, False, True])
        self.assertEqual(driver.opened_urls, [consumables_login_module.ACS_URL])

        class ContentWait:
            def until(self, predicate):
                if predicate(driver):
                    raise AssertionError("empty list must not satisfy the content-link wait")
                raise consumables_login_module.TimeoutException("content links are not loaded")

        with patch.object(consumables_login_module, "WebDriverWait", return_value=ContentWait()), patch.object(
            consumables_login_module,
            "_collect_consumable_candidates",
        ) as collect:
            with self.assertRaises(consumables_login_module.TimeoutException):
                consumables_login_module._find_consumable_detail_hrefs(driver, Mock())
        collect.assert_not_called()

    def test_consumable_maintenance_navigation_error_includes_current_url(self):
        class FakeDriver:
            current_url = "https://nfaemsap3.nfa.gov.tw/ACS/ACS13001"

            def __init__(self):
                self.opened_urls = []

            def get(self, url):
                self.opened_urls.append(url)
                raise RuntimeError("Message:")

        driver = FakeDriver()
        with self.assertRaisesRegex(RuntimeError, "ACS15001.*ACS13001.*RuntimeError.*Message"):
            consumables_login_module._open_consumable_maintenance_page(driver, Mock())

        self.assertEqual(driver.opened_urls, [consumables_login_module.ACS_URL])

    def test_acs_system_waits_for_landing_page_before_clicking_card(self):
        class Card:
            def __init__(self, driver):
                self.driver = driver

            def click(self):
                self.driver.ready_state_at_click = self.driver.last_ready_state
                self.driver.current_url = "https://nfaemsap3.nfa.gov.tw/ACS/ACS13001"

        class FakeDriver:
            def __init__(self):
                self.current_url = "https://nfaemsap3.nfa.gov.tw/SSO/landing"
                self.last_ready_state = ""
                self.ready_state_at_click = ""
                self.ready_states = iter(("interactive", "complete", "complete"))
                self.card = Card(self)

            def execute_script(self, _script):
                self.last_ready_state = next(self.ready_states)
                return self.last_ready_state

            def find_elements(self, _by, value):
                if "ACS.jpg" in value:
                    return [self.card]
                return []

        class FakeWait:
            def __init__(self, driver):
                self.driver = driver

            def until(self, predicate):
                for _ in range(3):
                    result = predicate(self.driver)
                    if result:
                        return result
                raise AssertionError("condition did not become true")

        driver = FakeDriver()
        wait = FakeWait(driver)
        with patch.object(consumables_login_module, "_open_consumable_maintenance_page") as open_page, patch.object(
            consumables_login_module.time,
            "sleep",
        ):
            consumables_login_module._open_acs_system(driver, wait)

        self.assertEqual(driver.ready_state_at_click, "complete")
        open_page.assert_called_once_with(driver, wait)

    def test_consumables_case_identity_change_fails_before_opening_maintenance_page(self):
        previous = AmbulanceReturnRequest(
            task_id="consumables-case-change",
            created_at=datetime(2026, 7, 13, 8, 0),
            raw_text="",
            case_id="20260713080500001",
            case_date="2026-07-13",
            case_time="0805",
            vehicle="新坡92",
            consumables={"口罩": 2},
        )
        current = AmbulanceReturnRequest.from_dict(
            {
                **previous.to_dict(),
                "case_id": "20260713081000002",
                "case_time": "0810",
            }
        )
        context = {"previous_task": previous.to_dict(), "current_task": current.to_dict()}

        with patch.object(consumables_login_module, "_open_consumable_maintenance_page") as open_page:
            with self.assertRaisesRegex(RuntimeError, "manual correction"):
                consumables_login_module.open_consumable_record_for_task(
                    Mock(),
                    current,
                    update_context=context,
                )

        open_page.assert_not_called()

    def test_consumables_auto_save_requires_valid_official_case_id_before_opening_page(self):
        request = AmbulanceReturnRequest(
            task_id="consumables-missing-case-id",
            created_at=datetime(2026, 7, 13, 8, 0),
            raw_text="",
            case_id="",
            case_time="0805",
            vehicle="新坡92",
            consumables={"口罩": 2},
        )

        with (
            patch.object(consumables_login_module, "save_consumables_record_enabled", return_value=True),
            patch.object(consumables_login_module, "_open_consumable_maintenance_page") as open_page,
            patch.object(
                consumables_login_module,
                "_find_consumable_detail_hrefs",
                return_value=["/ACS/ACS15002?emmTemsisid=2026071310100308031901"],
            ),
            patch.object(consumables_login_module, "_write_current_consumable_page", return_value=""),
            patch.object(consumables_login_module, "_wait_for_consumable_detail_page", return_value=True),
            patch.object(consumables_login_module, "_consumable_detail_vehicle_label", return_value=request.vehicle),
            self.assertRaisesRegex(RuntimeError, "官方案件案號"),
        ):
            consumables_login_module.open_consumable_record_for_task(
                Mock(current_url="https://nfaemsap3.nfa.gov.tw/ACS/ACS15002?emmTemsisid=2026071310100308031901"),
                request,
            )

        open_page.assert_not_called()

    def test_cross_vehicle_consumables_update_fails_before_opening_maintenance_page(self):
        previous = AmbulanceReturnRequest(
            task_id="consumables-cross-vehicle",
            created_at=datetime(2026, 7, 13, 8, 0),
            raw_text="",
            vehicle="新坡92",
            consumables={"口罩": 2},
        )
        current = AmbulanceReturnRequest.from_dict(
            {**previous.to_dict(), "vehicle": "新坡93", "consumables": {"口罩": 1}}
        )
        context = {"previous_task": previous.to_dict(), "current_task": current.to_dict()}

        with patch.object(consumables_login_module, "_open_consumable_maintenance_page") as open_page:
            with self.assertRaisesRegex(RuntimeError, "manual correction"):
                consumables_login_module.open_consumable_record_for_task(
                    Mock(),
                    current,
                    update_context=context,
                )

        open_page.assert_not_called()
    def test_consumables_save_checks_cancellation_before_click(self):
        save = getattr(consumables_login_module, "_save_consumables")
        self.assertIn(
            "cancel_check",
            inspect.signature(save).parameters,
            "consumables save must expose a last-moment cancellation gate",
        )

        class Cancelled(RuntimeError):
            pass

        class FakeWait:
            def until(self, _predicate):
                return object()

        class FakeDriver:
            scripts: list[str] = []

            def execute_script(self, script, *_args):
                self.scripts.append(script)
                return True

        def cancel():
            raise Cancelled("stale claim")

        driver = FakeDriver()
        with self.assertRaises(Cancelled):
            save(driver, FakeWait(), cancel_check=cancel)

        self.assertFalse(any("button.click" in script for script in driver.scripts))

    def test_consumables_save_rejects_failure_alert(self):
        class FakeWait:
            def until(self, _predicate):
                return object()

        class FakeDriver:
            def execute_script(self, _script, *_args):
                return True

        with patch.object(
            consumables_login_module,
            "_accept_alert_if_present",
            return_value="儲存失敗：資料格式錯誤",
        ), patch.object(consumables_login_module.time, "sleep"):
            with self.assertRaisesRegex(RuntimeError, "耗材儲存失敗"):
                consumables_login_module._save_consumables(FakeDriver(), FakeWait())

    def test_consumables_save_allows_readback_after_missing_or_unknown_confirmation(self):
        class FakeWait:
            def until(self, _predicate):
                return object()

        class FakeDriver:
            def execute_script(self, _script, *_args):
                return True

        for alert_text in ("", "資料處理中，請稍候"):
            with self.subTest(alert_text=alert_text), patch.object(
                consumables_login_module,
                "_accept_alert_if_present",
                return_value=alert_text,
            ), patch.object(consumables_login_module.time, "sleep"):
                result = consumables_login_module._save_consumables(FakeDriver(), FakeWait())
                self.assertEqual(result, alert_text)

    def test_consumables_save_reopens_same_temsis_detail_before_readback(self):
        detail_url = "https://nfaemsap3.nfa.gov.tw/ACS/ACS15002?emmTemsisid=2026071310100308031901"
        expected = [{"itemId": "816", "quantity": "2", "name": "桃-口罩(片)"}]

        class FakeDriver:
            def __init__(self):
                self.current_url = detail_url
                self.reopened_urls = []

            def get(self, url):
                self.reopened_urls.append(url)
                self.current_url = url

            def find_element(self, *_args):
                return object()

            def execute_script(self, script, *_args):
                if "document.readyState" in script:
                    return "complete"
                if "document.querySelectorAll('.snu_one')" in script:
                    return [{"itemId": "816", "quantity": "2"}]
                return True

        class FakeWait:
            def __init__(self, driver):
                self.driver = driver

            def until(self, predicate):
                return predicate(self.driver)

        driver = FakeDriver()
        request = AmbulanceReturnRequest(
            task_id="task-readback",
            created_at=datetime.now(),
            raw_text="",
            consumables={"桃-口罩(片)": 2},
        )
        with patch.object(consumables_login_module, "_resolve_consumable_item_quantities", return_value=expected), patch.object(
            consumables_login_module, "_clear_existing_consumables"
        ), patch.object(consumables_login_module, "_inject_consumables_for_save"), patch.object(
            consumables_login_module, "_assert_consumable_rows_match"
        ), patch.object(consumables_login_module, "_accept_alert_if_present", return_value=""), patch.object(
            consumables_login_module.time, "sleep"
        ), patch.object(
            consumables_login_module, "_is_sso_page", return_value=False
        ):
            consumables_login_module._write_current_consumable_page(driver, FakeWait(driver), request)

        self.assertEqual(driver.reopened_urls, [detail_url])

    def test_consumables_save_rejects_noop_after_server_readback(self):
        detail_url = "https://nfaemsap3.nfa.gov.tw/ACS/ACS15002?emmTemsisid=2026071310100308031901"
        expected = [{"itemId": "816", "quantity": "2", "name": "桃-口罩(片)"}]

        class FakeDriver:
            def __init__(self):
                self.current_url = detail_url
                self.reopened = False

            def get(self, url):
                self.reopened = True
                self.current_url = url

            def execute_script(self, script, *_args):
                if "document.readyState" in script:
                    return "complete"
                if "document.querySelectorAll('.snu_one')" in script:
                    return [] if self.reopened else [{"itemId": "816", "quantity": "2"}]
                return True

        class FakeWait:
            def __init__(self, driver):
                self.driver = driver

            def until(self, predicate):
                return predicate(self.driver)

        driver = FakeDriver()
        request = AmbulanceReturnRequest(
            task_id="task-noop",
            created_at=datetime.now(),
            raw_text="",
            consumables={"桃-口罩(片)": 2},
        )
        with patch.object(consumables_login_module, "_resolve_consumable_item_quantities", return_value=expected), patch.object(
            consumables_login_module, "_clear_existing_consumables"
        ), patch.object(consumables_login_module, "_inject_consumables_for_save"), patch.object(
            consumables_login_module, "_assert_consumable_rows_match"
        ), patch.object(consumables_login_module, "_save_consumables", return_value="儲存成功"), patch.object(
            consumables_login_module, "_is_sso_page", return_value=False
        ):
            with self.assertRaisesRegex(RuntimeError, "耗材儲存後讀回不一致"):
                consumables_login_module._write_current_consumable_page(driver, FakeWait(driver), request)

        self.assertTrue(driver.reopened)

    def test_direct_consumables_save_rejects_same_count_wrong_server_rows(self):
        expected = [{"itemId": "816", "quantity": "2"}]

        class FakeDriver:
            def set_script_timeout(self, _seconds):
                pass

            def execute_async_script(self, _script, *_args):
                return {"ok": True, "payload": {"result": "success"}}

            def refresh(self):
                pass

            def execute_script(self, script, *_args):
                if "document.readyState" in script:
                    return "complete"
                if "select.acs_class_type" in script:
                    return 1
                if "document.querySelectorAll('.snu_one')" in script:
                    return [{"itemId": "999", "quantity": "2"}]
                return True

        class FakeWait:
            def __init__(self, driver):
                self.driver = driver

            def until(self, predicate):
                return predicate(self.driver)

        driver = FakeDriver()
        with patch.object(consumables_login_module, "_load_acs_credentials", return_value=("A123456789", "secret")), patch.object(
            consumables_login_module.time, "sleep"
        ):
            with self.assertRaisesRegex(RuntimeError, "耗材儲存後讀回不一致"):
                consumables_login_module._save_consumables_direct(driver, FakeWait(driver), expected)

    def test_multi_patient_consumables_propagates_task_cancellation_without_wrapping(self):
        cancellation_error = getattr(consumables_login_module, "TaskCancellationError", None)
        self.assertIsNotNone(cancellation_error, "TaskCancellationError is required for worker fencing")
        hrefs = [
            "/ACS/ACS15002?emmTemsisid=2026071310100308031901",
            "/ACS/ACS15002?emmTemsisid=2026071310100308031902",
        ]

        class FakeDriver:
            current_url = ""

            def get(self, url):
                self.current_url = url

        request = AmbulanceReturnRequest(
            task_id="task-cancel-consumables",
            created_at=__import__("datetime").datetime.now(),
            raw_text="",
            case_id="20260713080319001",
            vehicle="新坡93",
            consumables={"桃-9吋手套-L(雙)": 2},
        )
        signal = cancellation_error("stale claim")
        with patch.object(consumables_login_module, "_open_consumable_maintenance_page"), patch.object(
            consumables_login_module,
            "_find_consumable_detail_hrefs",
            return_value=hrefs,
        ), patch.object(
            consumables_login_module,
            "_wait_for_consumable_detail_page",
            return_value=True,
        ), patch.object(
            consumables_login_module,
            "_consumable_detail_vehicle_label",
            return_value="新坡93",
        ), patch.object(
            consumables_login_module,
            "_consumable_detail_case_id",
            return_value=request.case_id,
        ), patch.object(
            consumables_login_module,
            "_write_current_consumable_page",
            side_effect=signal,
        ), patch.object(consumables_login_module, "save_consumables_record_enabled", return_value=True):
            with self.assertRaises(cancellation_error):
                open_consumable_record_for_task(FakeDriver(), request)

    def test_distribute_consumables_splits_remainder_to_lower_suffix(self):
        self.assertEqual(
            _distribute_consumables({"桃-9吋手套-L(雙)": 3, "桃-口罩(片)": 3}, 2),
            [
                {"桃-9吋手套-L(雙)": 2, "桃-口罩(片)": 2},
                {"桃-9吋手套-L(雙)": 1, "桃-口罩(片)": 1},
            ],
        )

    def test_distribute_consumables_adds_one_glove_only_to_empty_pages(self):
        self.assertEqual(
            _distribute_consumables({"桃-口罩(片)": 2}, 5),
            [
                {"桃-口罩(片)": 1},
                {"桃-口罩(片)": 1},
                {"桃-9吋手套-L(雙)": 1},
                {"桃-9吋手套-L(雙)": 1},
                {"桃-9吋手套-L(雙)": 1},
            ],
        )

    def test_detail_vehicle_reads_custom_callsign_without_local_vehicle_settings(self):
        class FakeDriver:
            def execute_script(self, script):
                return {"hasCallNoField": True, "callNo": "新坡96"}

        with patch.object(consumables_login_module, "vehicle_ppe_names", return_value={"新坡92": "BXB-7593"}):
            self.assertEqual(_consumable_detail_vehicle_label(FakeDriver()), "新坡96")

    def test_detail_vehicle_prefers_selected_control_over_all_body_options(self):
        class FakeElement:
            text = "出勤單位 新坡91 BGV-2310 新坡92 BXB-7593 新坡93 BSL-9230"

        class FakeDriver:
            def find_element(self, by, value):
                return FakeElement()

            def execute_script(self, script):
                if "hasCallNoField" in script:
                    return {"hasCallNoField": True, "callNo": "新坡93 BSL-9230"}
                return "新坡91 BGV-2310 新坡92 BXB-7593 新坡93 BSL-9230"

        self.assertEqual(_consumable_detail_vehicle_label(FakeDriver()), "新坡93")

    def test_open_consumable_record_writes_every_patient_page_in_suffix_order(self):
        hrefs = [
            "/ACS/ACS15002?emmTemsisid=2026071310100308031901",
            "/ACS/ACS15002?emmTemsisid=2026071310100308031902",
        ]
        written = []

        class FakeDriver:
            current_url = ""

            def get(self, url):
                self.current_url = url

        request = AmbulanceReturnRequest(
            task_id="task-multi-write",
            created_at=__import__("datetime").datetime.now(),
            raw_text="",
            case_id="20260713080319001",
            vehicle="新坡93",
            consumables={"桃-9吋手套-L(雙)": 3, "桃-口罩(片)": 3},
        )

        def fake_write(driver, wait, page_request):
            written.append((_emm_temsis_id_from_href(driver.current_url)[-2:], dict(page_request.consumables)))
            return "saved"

        with patch.object(consumables_login_module, "_open_consumable_maintenance_page"), patch.object(
            consumables_login_module, "_find_consumable_detail_hrefs", return_value=hrefs
        ), patch.object(consumables_login_module, "_wait_for_consumable_detail_page", return_value=True), patch.object(
            consumables_login_module, "_consumable_detail_vehicle_label", return_value="新坡93"
        ), patch.object(
            consumables_login_module, "_consumable_detail_case_id", return_value=request.case_id
        ), patch.object(
            consumables_login_module, "_write_current_consumable_page", side_effect=fake_write, create=True
        ), patch.object(consumables_login_module, "save_consumables_record_enabled", return_value=True):
            detail = open_consumable_record_for_task(FakeDriver(), request)

        self.assertEqual(
            written,
            [
                ("01", {"桃-9吋手套-L(雙)": 2, "桃-口罩(片)": 2}),
                ("02", {"桃-9吋手套-L(雙)": 1, "桃-口罩(片)": 1}),
            ],
        )
        self.assertIn("辨識新坡93同案2位患者", detail)
        self.assertIn("01填入4件", detail)
        self.assertIn("02填入2件", detail)
        self.assertIn("兩頁均已儲存確認", detail)

    def test_open_consumable_record_reports_completed_suffix_when_later_page_fails(self):
        hrefs = [
            "/ACS/ACS15002?emmTemsisid=2026071310100308031901",
            "/ACS/ACS15002?emmTemsisid=2026071310100308031902",
        ]

        class FakeDriver:
            current_url = ""

            def get(self, url):
                self.current_url = url

        request = AmbulanceReturnRequest(
            task_id="task-multi-failure",
            created_at=__import__("datetime").datetime.now(),
            raw_text="",
            case_id="20260713080319001",
            vehicle="新坡93",
            consumables={"桃-9吋手套-L(雙)": 2, "桃-口罩(片)": 2},
        )
        writes = []

        def fake_write(driver, wait, page_request):
            suffix = _emm_temsis_id_from_href(driver.current_url)[-2:]
            writes.append(suffix)
            if suffix == "02":
                raise RuntimeError("耗材儲存後讀回不一致")
            return "saved"

        with patch.object(consumables_login_module, "_open_consumable_maintenance_page"), patch.object(
            consumables_login_module, "_find_consumable_detail_hrefs", return_value=hrefs
        ), patch.object(consumables_login_module, "_wait_for_consumable_detail_page", return_value=True), patch.object(
            consumables_login_module, "_consumable_detail_vehicle_label", return_value="新坡93"
        ), patch.object(
            consumables_login_module, "_consumable_detail_case_id", return_value=request.case_id
        ), patch.object(
            consumables_login_module, "_write_current_consumable_page", side_effect=fake_write
        ), patch.object(consumables_login_module, "save_consumables_record_enabled", return_value=True):
            with self.assertRaisesRegex(
                RuntimeError,
                "同案多患者耗材分配／確認失敗：成功=01；失敗=02；原因=耗材儲存後讀回不一致",
            ):
                open_consumable_record_for_task(FakeDriver(), request)

        self.assertEqual(writes, ["01", "02"])

    def test_open_consumable_record_rejects_missing_single_page_vehicle_before_writing(self):
        href = "/ACS/ACS15002?emmTemsisid=2026071310100322492901"

        class FakeDriver:
            current_url = ""

            def get(self, url):
                self.current_url = url

        request = AmbulanceReturnRequest(
            task_id="task-single-missing-vehicle",
            created_at=__import__("datetime").datetime.now(),
            raw_text="",
            case_id="20260713224929003",
            vehicle="新坡92",
        )
        with patch.object(consumables_login_module, "_open_consumable_maintenance_page"), patch.object(
            consumables_login_module, "_find_consumable_detail_hrefs", return_value=[href]
        ), patch.object(consumables_login_module, "_wait_for_consumable_detail_page", return_value=True), patch.object(
            consumables_login_module, "_consumable_detail_case_id", return_value=request.case_id
        ), patch.object(
            consumables_login_module, "_consumable_detail_vehicle_label", return_value=""
        ), patch.object(consumables_login_module, "_write_current_consumable_page") as write:
            with self.assertRaisesRegex(RuntimeError, "無法讀取耗材頁車輛"):
                open_consumable_record_for_task(FakeDriver(), request)

        write.assert_not_called()

    def test_open_consumable_record_rejects_detail_case_id_mismatch_before_writing(self):
        href = "/ACS/ACS15002?emmTemsisid=2026071310100322492901"

        class FakeDriver:
            current_url = ""

            def get(self, url):
                self.current_url = url

        request = AmbulanceReturnRequest(
            task_id="task-case-mismatch",
            created_at=__import__("datetime").datetime.now(),
            raw_text="",
            case_id="20260713224929003",
            vehicle="新坡92",
        )
        with patch.object(consumables_login_module, "_open_consumable_maintenance_page"), patch.object(
            consumables_login_module, "_find_consumable_detail_hrefs", return_value=[href]
        ), patch.object(consumables_login_module, "_wait_for_consumable_detail_page", return_value=True), patch.object(
            consumables_login_module, "_consumable_detail_case_id", return_value="20260713224929004", create=True
        ), patch.object(
            consumables_login_module, "_consumable_detail_vehicle_label", return_value="新坡92"
        ), patch.object(consumables_login_module, "_write_current_consumable_page") as write:
            with self.assertRaisesRegex(RuntimeError, "案件案號不符"):
                open_consumable_record_for_task(FakeDriver(), request)

        write.assert_not_called()

    def test_multi_patient_case_mismatch_stops_before_writing_wrong_page(self):
        hrefs = [
            "/ACS/ACS15002?emmTemsisid=2026071310100322492901",
            "/ACS/ACS15002?emmTemsisid=2026071310100322492902",
        ]
        writes = []

        class FakeDriver:
            current_url = ""

            def get(self, url):
                self.current_url = url

        request = AmbulanceReturnRequest(
            task_id="task-multi-case-mismatch",
            created_at=__import__("datetime").datetime.now(),
            raw_text="",
            case_id="20260713224929003",
            vehicle="新坡92",
            consumables={"桃-口罩(片)": 2},
        )

        def case_id_for_page(driver):
            return "20260713224929003" if driver.current_url.endswith("01") else "20260713224929004"

        def fake_write(driver, _wait, _page_request):
            writes.append(_emm_temsis_id_from_href(driver.current_url)[-2:])
            return "saved"

        with patch.object(consumables_login_module, "_open_consumable_maintenance_page"), patch.object(
            consumables_login_module, "_find_consumable_detail_hrefs", return_value=hrefs
        ), patch.object(consumables_login_module, "_wait_for_consumable_detail_page", return_value=True), patch.object(
            consumables_login_module, "_consumable_detail_case_id", side_effect=case_id_for_page, create=True
        ), patch.object(
            consumables_login_module, "_consumable_detail_vehicle_label", return_value="新坡92"
        ), patch.object(
            consumables_login_module, "_write_current_consumable_page", side_effect=fake_write
        ), patch.object(consumables_login_module, "save_consumables_record_enabled", return_value=True):
            with self.assertRaisesRegex(
                RuntimeError,
                "同案多患者耗材分配／確認失敗：成功=01；失敗=02；原因=.*案件案號不符",
            ):
                open_consumable_record_for_task(FakeDriver(), request)

        self.assertEqual(writes, ["01"])

    def test_patient_sid_parts_uses_last_two_digits(self):
        self.assertEqual(
            _patient_sid_parts("2026071310100308031901"),
            ("20260713101003080319", "01"),
        )
        with self.assertRaisesRegex(RuntimeError, "TEMSISID.*患者序號"):
            _patient_sid_parts("20260713101003080319AA")

    @_ready_single_page_query
    def test_consumable_detail_returns_all_same_vehicle_patient_pages(self):
        candidates = [
            {
                "href": "/ACS/ACS15002?emmTemsisid=2026071310100308031901",
                "sid": "2026071310100308031901",
                "text": "2026/07/13 08:05:05 桃園市中壢區月桃路一段和月山路的交叉路口 交通事故",
            },
            {
                "href": "/ACS/ACS15002?emmTemsisid=2026071310100308031902",
                "sid": "2026071310100308031902",
                "text": "2026/07/13 08:05:05 桃園市中壢區月桃路一段和月山路的交叉路口 交通事故",
            },
        ]

        class FakeWait:
            def __init__(self, driver, timeout):
                self.driver = driver

            def until(self, predicate):
                return predicate(self.driver)

        class FakeDriver:
            current_url = "https://nfaemsap3.nfa.gov.tw/ACS/ACS15001"

            def find_elements(self, by, value):
                return [] if value == "verificationCode" else [object()]

            def execute_script(self, script):
                if "a.btn_t02" in script:
                    return candidates
                sid = _emm_temsis_id_from_href(self.current_url)
                if "hasEmmTemsisidField" in script:
                    return {
                        "hasEmmTemsisidField": True,
                        "emmTemsisid": sid,
                        "hasCaseIdField": True,
                        "caseId": "20260713080319001",
                        "hasCallNoField": True,
                        "callNo": "新坡93 BSL-9230",
                    }
                if "hasCallNoField" in script:
                    return {"hasCallNoField": True, "callNo": "新坡93 BSL-9230"}
                if "#csNo" in script:
                    return "20260713080319001"
                if "document.readyState" in script:
                    return "complete"
                return ""

            def get(self, url):
                self.current_url = url

        request = AmbulanceReturnRequest(
            task_id="task-multi-patient",
            created_at=__import__("datetime").datetime.now(),
            raw_text="",
            case_id="20260713080319001",
            case_time="0805",
            vehicle="新坡93",
            case_address="桃園市中壢區月桃路一段和月山路的交叉路口",
            case_reason="交通事故",
        )
        with patch("consumables_login.WebDriverWait", FakeWait), patch("consumables_login.time.sleep"):
            hrefs = _find_consumable_detail_hrefs(FakeDriver(), request)

        self.assertEqual([_emm_temsis_id_from_href(href)[-2:] for href in hrefs], ["01", "02"])

    def test_consumable_detail_search_continues_to_next_result_page(self):
        page_one = [
            {
                "href": "/ACS/ACS15002?emmTemsisid=2026071310100399999901",
                "sid": "2026071310100399999901",
                "text": "2026/07/13 08:05:05 其他案件",
            }
        ]
        page_two = [
            {
                "href": "/ACS/ACS15002?emmTemsisid=2026071310100308031901",
                "sid": "2026071310100308031901",
                "text": "2026/07/13 08:05:05 桃園市觀音區案件",
            }
        ]

        class FakeWait:
            def __init__(self, driver, timeout):
                self.driver = driver

            def until(self, predicate):
                return predicate(self.driver)

        class FakeDriver:
            current_url = "https://nfaemsap3.nfa.gov.tw/ACS/ACS15001"

            def __init__(self):
                self.page = 0

            def find_elements(self, by, value):
                return [object()]

            def execute_script(self, script):
                if "#result-datatable_first" in script:
                    changed = self.page != 0
                    self.page = 0
                    return {"changed": changed}
                if "result-datatable_next" in script:
                    if self.page == 0:
                        self.page = 1
                        return True
                    return False
                if "a.btn_t02" in script:
                    return page_one if self.page == 0 else page_two
                return []

        request = AmbulanceReturnRequest(
            task_id="task-pagination",
            created_at=datetime.now(),
            raw_text="",
            case_id="20260713080319001",
            case_time="0805",
            vehicle="",
            case_address="桃園市觀音區案件",
            case_reason="急病",
        )

        with patch("consumables_login.WebDriverWait", FakeWait), patch("consumables_login.time.sleep"), patch.object(
            consumables_login_module, "_consumable_list_ui_ready", return_value=True
        ), patch.object(consumables_login_module, "_prepare_consumable_list_snapshot", return_value=True):
            hrefs = _find_consumable_detail_hrefs(FakeDriver(), request)

        self.assertEqual(hrefs, [page_two[0]["href"]])

    def test_consumable_detail_search_resets_first_and_checks_remaining_pages_after_match(self):
        page_one = [
            {
                "href": "/ACS/ACS15002?emmTemsisid=2026071308031900101",
                "sid": "2026071308031900101",
                "text": "2026/07/13 08:05:05 桃園市觀音區案件",
            }
        ]
        page_two = [
            {
                "href": "/ACS/ACS15002?emmTemsisid=2026071310100399999901",
                "sid": "2026071310100399999901",
                "text": "2026/07/13 08:05:05 其他案件",
            }
        ]

        class FakeWait:
            def __init__(self, driver, timeout):
                self.driver = driver

            def until(self, predicate):
                return predicate(self.driver)

        class FakeDriver:
            current_url = "https://nfaemsap3.nfa.gov.tw/ACS/ACS15001"

            def __init__(self):
                self.page = 1
                self.first_clicks = 0
                self.next_clicks = 0

            def find_elements(self, by, value):
                return [object()]

            def execute_script(self, script):
                if "#result-datatable_first" in script:
                    if self.page == 0:
                        return {"changed": False}
                    self.first_clicks += 1
                    self.page = 0
                    return {"changed": True}
                if "result-datatable_next" in script:
                    self.next_clicks += 1
                    return False
                if "a.btn_t02" in script:
                    return page_one if self.page == 0 else page_two
                return []

        request = AmbulanceReturnRequest(
            task_id="task-first-page-priority",
            created_at=datetime.now(),
            raw_text="",
            case_id="20260713080319001",
            case_time="0805",
            vehicle="",
            case_address="桃園市觀音區案件",
            case_reason="急病",
        )
        driver = FakeDriver()

        with patch("consumables_login.WebDriverWait", FakeWait), patch("consumables_login.time.sleep"), patch.object(
            consumables_login_module, "_consumable_list_ui_ready", return_value=True
        ), patch.object(consumables_login_module, "_prepare_consumable_list_snapshot", return_value=True):
            hrefs = _find_consumable_detail_hrefs(driver, request)

        self.assertEqual(hrefs, [page_one[0]["href"]])
        self.assertEqual(driver.first_clicks, 1)
        self.assertEqual(driver.next_clicks, 2)

    def test_consumable_next_page_click_stops_at_disabled_control(self):
        class FakeDriver:
            def execute_script(self, script):
                self.script = script
                return False

        driver = FakeDriver()

        self.assertFalse(_click_next_consumable_page_if_present(driver))
        self.assertIn("result-datatable_next", driver.script)
        self.assertIn("classList.contains('disabled')", driver.script)

    def test_ready_consumable_list_returns_without_fixed_sleep(self):
        rows = [{"href": "/ACS/ACS15002?emmTemsisid=test01", "sid": "test01", "text": "ready row"}]
        with patch.object(consumables_login_module, "_consumable_list_ui_ready", return_value=True), patch.object(
            consumables_login_module, "_read_consumable_candidates", return_value=rows
        ), patch.object(consumables_login_module.time, "sleep") as sleep:
            self.assertEqual(consumables_login_module._stable_consumable_candidates(Mock()), rows)
        sleep.assert_not_called()

    def test_consumable_list_waits_for_ajax_and_drawing_before_reading_rows(self):
        ready_states = iter((False, False, True))
        rows = [{"href": "/ACS/ACS15002?emmTemsisid=test01", "sid": "test01", "text": "ready row"}]
        class FakeWait:
            def __init__(self, driver, timeout):
                self.driver = driver
            def until(self, predicate):
                self_results = [predicate(self.driver), predicate(self.driver), predicate(self.driver)]
                if self_results != [False, False, True]:
                    raise AssertionError(self_results)
        with patch.object(consumables_login_module, "WebDriverWait", FakeWait), patch.object(
            consumables_login_module, "_consumable_list_ui_ready", side_effect=lambda d: next(ready_states)
        ), patch.object(consumables_login_module, "_read_consumable_candidates", return_value=rows) as read:
            self.assertEqual(consumables_login_module._stable_consumable_candidates(Mock()), rows)
        read.assert_called_once()

    def test_unproven_consumable_list_readiness_times_out_before_using_old_rows(self):
        class FakeWait:
            def __init__(self, driver, timeout):
                pass
            def until(self, predicate):
                raise consumables_login_module.TimeoutException("not ready")
        with patch.object(consumables_login_module, "WebDriverWait", FakeWait), patch.object(
            consumables_login_module, "_read_consumable_candidates"
        ) as read:
            with self.assertRaises(consumables_login_module.TimeoutException):
                consumables_login_module._stable_consumable_candidates(Mock())
        read.assert_not_called()

    def test_ready_marker_does_not_accept_incomplete_candidate_text(self):
        rows = [{"href": "/ACS/ACS15002?emmTemsisid=test01", "sid": "test01", "text": ""}]
        with patch.object(consumables_login_module, "_consumable_list_ui_ready", return_value=True), patch.object(
            consumables_login_module, "_read_consumable_candidates", return_value=rows
        ):
            with self.assertRaisesRegex(RuntimeError, "尚未完整載入"):
                consumables_login_module._stable_consumable_candidates(Mock())

    def test_proven_empty_consumable_list_has_no_artificial_observation(self):
        with patch.object(consumables_login_module, "_consumable_list_ui_ready", return_value=True), patch.object(
            consumables_login_module, "_read_consumable_candidates", return_value=[]
        ), patch.object(consumables_login_module.time, "sleep") as sleep:
            self.assertEqual(consumables_login_module._stable_consumable_candidates(Mock()), [])
        sleep.assert_not_called()

    def test_consumable_patient_group_rejects_multiple_temsis_bodies(self):
        scored = [
            (8, "/ACS/ACS15002?emmTemsisid=2026071310100308031901", ""),
            (8, "/ACS/ACS15002?emmTemsisid=2026071310100308031902", ""),
            (20, "/ACS/ACS15002?emmTemsisid=2026071310100399999901", ""),
        ]

        with self.assertRaisesRegex(RuntimeError, "多組.*TEMSISID"):
            consumables_login_module._select_consumable_patient_group(scored)

    @_ready_single_page_query
    def test_consumable_detail_partitions_two_vehicles_before_patients(self):
        base = "20260713101003080319"
        candidates = [
            {
                "href": f"/ACS/ACS15002?emmTemsisid={base}{suffix}",
                "sid": f"{base}{suffix}",
                "text": "2026/07/13 08:05:05 桃園市中壢區月桃路一段和月山路的交叉路口 交通事故",
            }
            for suffix in ("01", "02", "03", "04", "05")
        ]

        class FakeWait:
            def __init__(self, driver, timeout):
                self.driver = driver

            def until(self, predicate):
                return predicate(self.driver)

        class FakeDriver:
            current_url = "https://nfaemsap3.nfa.gov.tw/ACS/ACS15001"

            def find_elements(self, by, value):
                return [] if value == "verificationCode" else [object()]

            def execute_script(self, script):
                if "a.btn_t02" in script:
                    return candidates
                suffix = _emm_temsis_id_from_href(self.current_url)[-2:]
                call_no = "新坡92 BXB-7593" if suffix in {"01", "02"} else "新坡93 BSL-9230"
                if "hasEmmTemsisidField" in script:
                    return {
                        "hasEmmTemsisidField": True,
                        "emmTemsisid": _emm_temsis_id_from_href(self.current_url),
                        "hasCaseIdField": True,
                        "caseId": "20260713080319001",
                        "hasCallNoField": True,
                        "callNo": call_no,
                    }
                if "hasCallNoField" in script:
                    return {"hasCallNoField": True, "callNo": call_no}
                if "#csNo" in script:
                    return "20260713080319001"
                if "document.readyState" in script:
                    return "complete"
                return ""

            def get(self, url):
                self.current_url = url

        def request_for(vehicle):
            return AmbulanceReturnRequest(
                task_id=f"task-{vehicle}",
                created_at=__import__("datetime").datetime.now(),
                raw_text="",
                case_id="20260713080319001",
                case_time="0805",
                vehicle=vehicle,
                case_address="桃園市中壢區月桃路一段和月山路的交叉路口",
                case_reason="交通事故",
            )

        driver = FakeDriver()
        with patch("consumables_login.WebDriverWait", FakeWait), patch("consumables_login.time.sleep"):
            hrefs_92 = _find_consumable_detail_hrefs(driver, request_for("新坡92"))
            hrefs_93 = _find_consumable_detail_hrefs(driver, request_for("新坡93"))

        self.assertEqual([_emm_temsis_id_from_href(href)[-2:] for href in hrefs_92], ["01", "02"])
        self.assertEqual([_emm_temsis_id_from_href(href)[-2:] for href in hrefs_93], ["03", "04", "05"])

    @_ready_single_page_query
    def test_consumable_detail_keeps_patient_page_without_vehicle_text_when_detail_vehicle_matches(self):
        base = "20260713101003080319"
        candidates = [
            {
                "href": f"/ACS/ACS15002?emmTemsisid={base}01",
                "sid": f"{base}01",
                "text": "2026/07/13 08:05:05 桃園市中壢區月桃路一段和月山路的交叉路口 新坡92",
            },
            {
                "href": f"/ACS/ACS15002?emmTemsisid={base}02",
                "sid": f"{base}02",
                "text": "2026/07/13 08:05:05 桃園市中壢區月桃路一段和月山路的交叉路口",
            },
        ]

        class FakeWait:
            def __init__(self, driver, timeout):
                pass

            def until(self, predicate):
                return True

        class FakeDriver:
            current_url = ""

            def find_elements(self, by, value):
                return [] if value == "verificationCode" else [object()]

            def execute_script(self, script):
                if "a.btn_t02" in script:
                    return candidates
                if "hasCallNoField" in script and "hasEmmTemsisidField" not in script:
                    return {"hasCallNoField": True, "callNo": "新坡92"}
                if "hasEmmTemsisidField" in script:
                    return {
                        "hasEmmTemsisidField": True,
                        "emmTemsisid": _emm_temsis_id_from_href(self.current_url),
                        "hasCaseIdField": True,
                        "caseId": "20260713080319001",
                        "hasCallNoField": True,
                        "callNo": "新坡92",
                    }
                if "#csNo" in script:
                    return "20260713080319001"
                return "complete"

            def get(self, url):
                self.current_url = url

        request = AmbulanceReturnRequest(
            task_id="task-partial-row-vehicle",
            created_at=__import__("datetime").datetime.now(),
            raw_text="",
            case_id="20260713080319001",
            case_time="0805",
            vehicle="新坡92",
            case_address="桃園市中壢區月桃路一段和月山路的交叉路口",
        )
        with patch("consumables_login.WebDriverWait", FakeWait), patch("consumables_login.time.sleep"):
            hrefs = _find_consumable_detail_hrefs(FakeDriver(), request)

        self.assertEqual([_emm_temsis_id_from_href(href)[-2:] for href in hrefs], ["01", "02"])

    @_ready_single_page_query
    def test_consumable_detail_filters_candidate_with_wrong_official_case_id(self):
        candidates = [
            {
                "href": "/ACS/ACS15002?emmTemsisid=2026071310100322492901",
                "sid": "2026071310100322492901",
                "text": "2026/07/13 22:49:29 桃園市觀音區福山路三段476號",
            },
            {
                "href": "/ACS/ACS15002?emmTemsisid=2026071310100399999901",
                "sid": "2026071310100399999901",
                "text": "2026/07/13 22:49:29 桃園市觀音區福山路三段476號",
            },
        ]

        class FakeWait:
            def __init__(self, driver, timeout):
                pass

            def until(self, predicate):
                return True

        class FakeDriver:
            current_url = ""

            def find_elements(self, by, value):
                return [] if value == "verificationCode" else [object()]

            def execute_script(self, script):
                if "a.btn_t02" in script:
                    return candidates
                if "hasCallNoField" in script and "hasEmmTemsisidField" not in script:
                    return {"hasCallNoField": True, "callNo": "新坡92"}
                if "hasEmmTemsisidField" in script:
                    return {
                        "hasEmmTemsisidField": True,
                        "emmTemsisid": _emm_temsis_id_from_href(self.current_url),
                        "hasCaseIdField": True,
                        "caseId": "20260713224929003" if self.current_url.endswith("22492901") else "20260713999999001",
                        "hasCallNoField": True,
                        "callNo": "新坡92",
                    }
                if "#csNo" in script:
                    return "20260713224929003" if self.current_url.endswith("22492901") else "20260713999999001"
                return "complete"

            def get(self, url):
                self.current_url = url

        request = AmbulanceReturnRequest(
            task_id="task-official-case-filter",
            created_at=__import__("datetime").datetime.now(),
            raw_text="",
            case_id="20260713224929003",
            case_time="2249",
            vehicle="新坡92",
            case_address="桃園市觀音區福山路三段476號",
        )
        with patch("consumables_login.WebDriverWait", FakeWait), patch("consumables_login.time.sleep"):
            hrefs = _find_consumable_detail_hrefs(FakeDriver(), request)

        self.assertEqual(hrefs, [candidates[0]["href"]])

    @_ready_single_page_query
    def test_consumable_detail_fails_closed_when_one_patient_page_never_loads(self):
        base = "20260713101003080319"
        candidates = [
            {
                "href": f"/ACS/ACS15002?emmTemsisid={base}{suffix}",
                "sid": f"{base}{suffix}",
                "text": "2026/07/13 08:05:05 桃園市中壢區月桃路一段和月山路的交叉路口",
            }
            for suffix in ("01", "02")
        ]

        class FakeWait:
            def __init__(self, driver, timeout):
                pass

            def until(self, predicate):
                return True

        class FakeDriver:
            current_url = ""

            def find_elements(self, by, value):
                return [object()]

            def execute_script(self, script):
                if "a.btn_t02" in script:
                    return candidates
                return ""

            def get(self, url):
                self.current_url = url

        request = AmbulanceReturnRequest(
            task_id="task-partial-detail-timeout",
            created_at=__import__("datetime").datetime.now(),
            raw_text="",
            case_id="20260713080319001",
            case_time="0805",
            vehicle="新坡92",
            case_address="桃園市中壢區月桃路一段和月山路的交叉路口",
        )
        with (
            patch("consumables_login.WebDriverWait", FakeWait),
            patch("consumables_login.time.sleep"),
            patch("consumables_login._wait_for_consumable_detail_page", side_effect=[True, False]),
            patch("consumables_login._consumable_detail_case_id", return_value=request.case_id),
            patch("consumables_login._consumable_detail_vehicle_label", return_value=request.vehicle),
            self.assertRaisesRegex(RuntimeError, "無法載入.*患者序號 02"),
        ):
            _find_consumable_detail_hrefs(FakeDriver(), request)

    def test_assert_consumable_rows_match_allows_expected_rows(self):
        class FakeDriver:
            def execute_script(self, script):
                return [
                    {"itemId": "821", "quantity": "2"},
                    {"itemId": "816", "quantity": "02"},
                ]

        _assert_consumable_rows_match(
            FakeDriver(),
            [{"itemId": "816", "quantity": "2"}, {"itemId": "821", "quantity": "2"}],
            "耗材儲存前",
        )

    def test_assert_consumable_rows_match_rejects_extra_duplicate_row(self):
        class FakeDriver:
            def execute_script(self, script):
                return [
                    {"itemId": "816", "quantity": "2"},
                    {"itemId": "816", "quantity": "2"},
                    {"itemId": "821", "quantity": "2"},
                ]

        with self.assertRaisesRegex(RuntimeError, "停止儲存"):
            _assert_consumable_rows_match(
                FakeDriver(),
                [{"itemId": "816", "quantity": "2"}, {"itemId": "821", "quantity": "2"}],
                "耗材儲存前",
            )

    def test_save_consumables_record_flag_defaults_on(self):
        previous = os.environ.get("SAVE_CONSUMABLES_RECORD")
        try:
            os.environ.pop("SAVE_CONSUMABLES_RECORD", None)
            self.assertTrue(save_consumables_record_enabled())
            os.environ["SAVE_CONSUMABLES_RECORD"] = "0"
            self.assertFalse(save_consumables_record_enabled())
            os.environ["SAVE_CONSUMABLES_RECORD"] = "yes"
            self.assertTrue(save_consumables_record_enabled())
        finally:
            if previous is None:
                os.environ.pop("SAVE_CONSUMABLES_RECORD", None)
            else:
                os.environ["SAVE_CONSUMABLES_RECORD"] = previous

    def test_case_id_fragments_match_consumable_sid(self):
        self.assertEqual(
            _case_id_sid_fragments("20260602011652012"),
            ["20260602011652012", "20260602011652", "011652012", "011652"],
        )
        self.assertEqual(_consumable_sid_score("20260602011652012", "20260602101003011652"), 10)
        self.assertEqual(_consumable_sid_score("20260606163336003", "2026060610100316333603"), 10)
        self.assertEqual(_consumable_sid_score("20260606163336003", "20260606163336003"), 20)

    def test_extracts_emm_temsis_id_from_href(self):
        href = "/ACS/ACS15002?emmTemsisid=2026060210100301165202"
        self.assertEqual(_emm_temsis_id_from_href(href), "2026060210100301165202")

    @_ready_single_page_query
    def test_consumable_detail_prefers_matching_vehicle_text_for_two_vehicle_cases(self):
        class FakeWait:
            def __init__(self, driver, timeout):
                self.driver = driver

            def until(self, predicate):
                return predicate(self.driver)

        class FakeDriver:
            current_url = "https://nfaemsap3.nfa.gov.tw/ACS/ACS15001"

            def find_elements(self, by, value):
                return [] if value == "verificationCode" else [object()]

            def execute_script(self, script):
                candidates = [
                    {
                        "href": "/ACS/ACS15002?emmTemsisid=2026060201165201",
                        "sid": "2026060201165201",
                        "text": "01:16 \u65b0\u576191 \u6025\u75c5",
                    },
                    {
                        "href": "/ACS/ACS15002?emmTemsisid=2026060210100301165202",
                        "sid": "2026060210100301165202",
                        "text": "01:16 \u65b0\u576192 \u6025\u75c5",
                    },
                ]
                if "a.btn_t02" in script:
                    return candidates
                suffix = _emm_temsis_id_from_href(self.current_url)[-2:]
                call_no = "新坡91 BGV-2310" if suffix == "01" else "新坡92 BXB-7593"
                if "hasEmmTemsisidField" in script:
                    return {
                        "hasEmmTemsisidField": True,
                        "emmTemsisid": _emm_temsis_id_from_href(self.current_url),
                        "hasCaseIdField": True,
                        "caseId": "2026060201165201",
                        "hasCallNoField": True,
                        "callNo": call_no,
                    }
                if "hasCallNoField" in script:
                    return {"hasCallNoField": True, "callNo": call_no}
                if "#csNo" in script:
                    return "2026060201165201"
                return "complete"

            def get(self, url):
                self.current_url = url

        request = AmbulanceReturnRequest(
            task_id="task-1",
            created_at=__import__("datetime").datetime.now(),
            raw_text="",
            case_id="2026060201165201",
            case_time="0116",
            vehicle="\u65b0\u576192",
            case_reason="\u6025\u75c5",
        )
        with patch("consumables_login.WebDriverWait", FakeWait):
            href = _find_consumable_detail_href(FakeDriver(), request)

        self.assertEqual(href, "/ACS/ACS15002?emmTemsisid=2026060210100301165202")

    @_ready_single_page_query
    def test_consumable_detail_matches_vehicle_by_ppe_plate_text(self):
        class FakeWait:
            def __init__(self, driver, timeout):
                self.driver = driver

            def until(self, predicate):
                return predicate(self.driver)

        class FakeDriver:
            current_url = "https://nfaemsap3.nfa.gov.tw/ACS/ACS15001"

            def find_elements(self, by, value):
                return [] if value == "verificationCode" else [object()]

            def execute_script(self, script):
                candidates = [
                    {
                        "href": "/ACS/ACS15002?emmTemsisid=2026060210100301165201",
                        "sid": "2026060210100301165201",
                        "text": "01:16 BGV-2310 \u6025\u75c5",
                    },
                    {
                        "href": "/ACS/ACS15002?emmTemsisid=2026060210100301165202",
                        "sid": "2026060210100301165202",
                        "text": "01:16 BXB-7593 \u6025\u75c5",
                    },
                ]
                if "a.btn_t02" in script:
                    return candidates
                suffix = _emm_temsis_id_from_href(self.current_url)[-2:]
                call_no = "新坡91 BGV-2310" if suffix == "01" else "新坡92 BXB-7593"
                if "hasEmmTemsisidField" in script:
                    return {
                        "hasEmmTemsisidField": True,
                        "emmTemsisid": _emm_temsis_id_from_href(self.current_url),
                        "hasCaseIdField": True,
                        "caseId": "2026060201165201",
                        "hasCallNoField": True,
                        "callNo": call_no,
                    }
                if "hasCallNoField" in script:
                    return {"hasCallNoField": True, "callNo": call_no}
                if "#csNo" in script:
                    return "2026060201165201"
                return "complete"

            def get(self, url):
                self.current_url = url

        request = AmbulanceReturnRequest(
            task_id="task-1",
            created_at=__import__("datetime").datetime.now(),
            raw_text="",
            case_id="",
            case_time="0116",
            vehicle="\u65b0\u576192",
            case_reason="\u6025\u75c5",
        )
        with patch("consumables_login.WebDriverWait", FakeWait), patch("consumables_login.time.sleep"):
            href = _find_consumable_detail_href(FakeDriver(), request)

        self.assertEqual(href, "/ACS/ACS15002?emmTemsisid=2026060210100301165202")

    @_ready_single_page_query
    def test_consumable_detail_rejects_vehicle_only_old_case_match(self):
        class FakeWait:
            def __init__(self, driver, timeout):
                pass

            def until(self, predicate):
                return True

        class FakeDriver:
            def find_elements(self, by, value):
                return [object()]

            def execute_script(self, script):
                return [
                    {
                        "href": "/ACS/ACS15002?emmTemsisid=2026070610100316091001",
                        "sid": "2026070610100316091001",
                        "text": "2026/07/06 10:10:03 新坡93 車禍",
                    }
                ]

        request = AmbulanceReturnRequest(
            task_id="task-1",
            created_at=__import__("datetime").datetime.now(),
            raw_text="",
            case_id="20260708204710016",
            case_time="2047",
            vehicle="新坡93",
            case_address="桃園市中壢區月桃路一段270巷52號",
            case_reason="車禍",
        )
        with patch("consumables_login.WebDriverWait", FakeWait), self.assertRaisesRegex(RuntimeError, "耗材列表找不到符合案件"):
            _find_consumable_detail_href(FakeDriver(), request)

    @_ready_single_page_query
    def test_consumable_detail_rejects_old_case_even_when_time_and_vehicle_match(self):
        class FakeWait:
            def __init__(self, driver, timeout):
                pass

            def until(self, predicate):
                return True

        class FakeDriver:
            def find_elements(self, by, value):
                return [object()]

            def execute_script(self, script):
                return [
                    {
                        "href": "/ACS/ACS15002?emmTemsisid=2026070610100320471001",
                        "sid": "2026070610100320471001",
                        "text": "2026/07/06 20:47:03 \u65b0\u576193 \u8eca\u798d",
                    }
                ]

        request = AmbulanceReturnRequest(
            task_id="task-1",
            created_at=__import__("datetime").datetime.now(),
            raw_text="",
            case_id="20260708204710016",
            case_time="2047",
            vehicle="\u65b0\u576193",
            case_address="\u6843\u5712\u5e02\u4e2d\u58e2\u5340\u6708\u6843\u8def\u4e00\u6bb5270\u5df752\u865f",
            case_reason="\u8eca\u798d",
        )
        with patch("consumables_login.WebDriverWait", FakeWait), self.assertRaisesRegex(RuntimeError, "耗材列表找不到符合案件"):
            _find_consumable_detail_href(FakeDriver(), request)

    @_ready_single_page_query
    def test_consumable_detail_matches_case_row_created_after_midnight(self):
        class FakeWait:
            def __init__(self, driver, timeout):
                self.driver = driver

            def until(self, predicate):
                return predicate(self.driver)

        class FakeDriver:
            def __init__(self, row_text):
                self.candidate = {
                    "href": "/ACS/ACS15002?emmTemsisid=2026092610100323580901",
                    "sid": "2026092610100323580901",
                    "text": row_text,
                }

            def find_elements(self, by, value):
                return [object()]

            def execute_script(self, script):
                if "a.btn_t02" in script:
                    return [self.candidate]
                if "result-datatable_first" in script:
                    return {"changed": False}
                if "result-datatable_next" in script:
                    return False
                return []

        request = AmbulanceReturnRequest(
            task_id="task-midnight-rollover",
            created_at=datetime(2026, 9, 26, 23, 58),
            raw_text="",
            case_id="20260926235809002",
            case_time="2358",
        )
        with patch("consumables_login.WebDriverWait", FakeWait), patch("consumables_login.time.sleep"):
            href = _find_consumable_detail_href(
                FakeDriver("2026/09/27 00:00:26 新坡95"),
                request,
            )
            with self.assertRaisesRegex(RuntimeError, "耗材列表找不到符合案件"):
                _find_consumable_detail_href(
                    FakeDriver("2026/09/28 00:00:26 新坡95"),
                    request,
                )

        self.assertEqual(href, "/ACS/ACS15002?emmTemsisid=2026092610100323580901")

    @_ready_single_page_query
    def test_consumable_detail_rejects_single_candidate_without_case_evidence(self):
        class FakeWait:
            def __init__(self, driver, timeout):
                pass

            def until(self, predicate):
                return True

        class FakeDriver:
            def find_elements(self, by, value):
                return [object()]

            def execute_script(self, script):
                return [
                    {
                        "href": "/ACS/ACS15002?emmTemsisid=2026070610100316091001",
                        "sid": "2026070610100316091001",
                        "text": "2026/07/06 10:10:03 新坡91 車禍",
                    }
                ]

        request = AmbulanceReturnRequest(
            task_id="task-1",
            created_at=__import__("datetime").datetime.now(),
            raw_text="",
            case_id="20260708204710016",
            case_time="2047",
            vehicle="新坡93",
            case_address="桃園市中壢區月桃路一段270巷52號",
            case_reason="車禍",
        )
        with patch("consumables_login.WebDriverWait", FakeWait), self.assertRaisesRegex(RuntimeError, "耗材列表找不到符合案件"):
            _find_consumable_detail_href(FakeDriver(), request)

    @_ready_single_page_query
    def test_consumable_detail_can_use_colon_time_as_case_evidence(self):
        class FakeWait:
            def __init__(self, driver, timeout):
                self.driver = driver

            def until(self, predicate):
                return predicate(self.driver)

        class FakeDriver:
            current_url = "https://nfaemsap3.nfa.gov.tw/ACS/ACS15001"

            def find_elements(self, by, value):
                return [] if value == "verificationCode" else [object()]

            def execute_script(self, script):
                candidates = [
                    {
                        "href": "/ACS/ACS15002?emmTemsisid=2026060210100301165202",
                        "sid": "2026060210100301165202",
                        "text": "01:16 新坡92",
                    },
                ]
                if "a.btn_t02" in script:
                    return candidates
                if "hasEmmTemsisidField" in script:
                    return {
                        "hasEmmTemsisidField": True,
                        "emmTemsisid": _emm_temsis_id_from_href(self.current_url),
                        "hasCaseIdField": True,
                        "caseId": "2026060201165201",
                        "hasCallNoField": True,
                        "callNo": "新坡92 BXB-7593",
                    }
                if "hasCallNoField" in script:
                    return {"hasCallNoField": True, "callNo": "新坡92 BXB-7593"}
                if "#csNo" in script:
                    return "2026060201165201"
                return "complete"

            def get(self, url):
                self.current_url = url

        request = AmbulanceReturnRequest(
            task_id="task-1",
            created_at=__import__("datetime").datetime.now(),
            raw_text="",
            case_time="0116",
            vehicle="新坡92",
        )
        with patch("consumables_login.WebDriverWait", FakeWait):
            href = _find_consumable_detail_href(FakeDriver(), request)

        self.assertEqual(href, "/ACS/ACS15002?emmTemsisid=2026060210100301165202")

    @_ready_single_page_query
    def test_consumable_detail_checks_detail_page_vehicle_when_list_rows_are_ambiguous(self):
        class FakeWait:
            def __init__(self, driver, timeout):
                self.driver = driver

            def until(self, predicate):
                return predicate(self.driver)

        class FakeDriver:
            def __init__(self):
                self.current_url = ""

            def find_elements(self, by, value):
                return [] if value == "verificationCode" else [object()]

            def execute_script(self, script):
                candidates = [
                    {
                        "href": "/ACS/ACS15002?emmTemsisid=2026062510100312223801",
                        "sid": "2026062510100312223801",
                        "text": "2026/06/25 12:25:24 \u6843\u5712\u5e02\u89c0\u97f3\u5340\u4e0a\u798f\u8def116\u5df746\u865f",
                    },
                    {
                        "href": "/ACS/ACS15002?emmTemsisid=2026062510100312223802",
                        "sid": "2026062510100312223802",
                        "text": "2026/06/25 12:24:31 \u6843\u5712\u5e02\u89c0\u97f3\u5340\u4e0a\u798f\u8def116\u5df746\u865f",
                    },
                ]
                if "a.btn_t02" in script:
                    return candidates
                suffix = _emm_temsis_id_from_href(self.current_url)[-2:]
                call_no = "新坡92 BXB-7593" if suffix == "02" else "新坡91 BGV-2310"
                if "hasEmmTemsisidField" in script:
                    return {
                        "hasEmmTemsisidField": True,
                        "emmTemsisid": _emm_temsis_id_from_href(self.current_url),
                        "hasCaseIdField": True,
                        "caseId": "2026062512223801",
                        "hasCallNoField": True,
                        "callNo": call_no,
                    }
                if "hasCallNoField" in script:
                    return {"hasCallNoField": True, "callNo": call_no}
                if "#csNo" in script:
                    return "2026062512223801"
                return "complete"

            def get(self, url):
                self.current_url = url

        request = AmbulanceReturnRequest(
            task_id="task-1",
            created_at=__import__("datetime").datetime.now(),
            raw_text="",
            case_id="2026062512223801",
            case_time="1225",
            vehicle="\u65b0\u576192",
            case_address="\u6843\u5712\u5e02\u89c0\u97f3\u5340\u4e0a\u798f\u8def116\u5df746\u865f",
        )
        with patch("consumables_login.WebDriverWait", FakeWait), patch("consumables_login.time.sleep"):
            href = _find_consumable_detail_href(FakeDriver(), request)

        self.assertEqual(href, "/ACS/ACS15002?emmTemsisid=2026062510100312223802")

    @_ready_single_page_query
    def test_consumable_detail_checks_detail_vehicle_before_unique_sid_fallback(self):
        class FakeWait:
            def __init__(self, driver, timeout):
                self.driver = driver

            def until(self, predicate):
                return predicate(self.driver)

        class FakeDriver:
            def __init__(self):
                self.current_url = ""
                self.visited = []

            def find_elements(self, by, value):
                return [] if value == "verificationCode" else [object()]

            def execute_script(self, script):
                candidates = [
                    {
                        "href": "/ACS/ACS15002?emmTemsisid=2026070910100321364403",
                        "sid": "2026070910100321364403",
                        "text": "2026/07/09 21:40:25 桃園市觀音區廣大路542巷3弄7號 OHCA",
                    },
                    {
                        "href": "/ACS/ACS15002?emmTemsisid=2026070910100399999901",
                        "sid": "2026070910100399999901",
                        "text": "2026/07/09 21:40:17 桃園市觀音區廣大路542巷3弄7號 OHCA",
                    },
                ]
                if "a.btn_t02" in script:
                    return candidates
                call_no = (
                    "新坡92 BXB-7593"
                    if self.current_url.endswith("99999901")
                    else "新坡93 BSL-9230"
                )
                if "hasEmmTemsisidField" in script:
                    return {
                        "hasEmmTemsisidField": True,
                        "emmTemsisid": _emm_temsis_id_from_href(self.current_url),
                        "hasCaseIdField": True,
                        "caseId": "20260709213644003",
                        "hasCallNoField": True,
                        "callNo": call_no,
                    }
                if "hasCallNoField" in script:
                    return {"hasCallNoField": True, "callNo": call_no}
                if "#csNo" in script:
                    return "20260709213644003"
                return "complete"

            def get(self, url):
                self.current_url = url
                self.visited.append(url)

        driver = FakeDriver()
        request = AmbulanceReturnRequest(
            task_id="task-1",
            created_at=__import__("datetime").datetime.now(),
            raw_text="",
            case_id="20260709213644003",
            case_time="2140",
            vehicle="新坡92",
            case_address="桃園市觀音區廣大路542巷3弄7號",
        )
        with patch("consumables_login.WebDriverWait", FakeWait), patch("consumables_login.time.sleep"):
            href = _find_consumable_detail_href(driver, request)

        self.assertEqual(href, "/ACS/ACS15002?emmTemsisid=2026070910100399999901")
        self.assertEqual(
            driver.visited,
            [
                "https://nfaemsap3.nfa.gov.tw/ACS/ACS15002?emmTemsisid=2026070910100321364403",
                "https://nfaemsap3.nfa.gov.tw/ACS/ACS15002?emmTemsisid=2026070910100399999901",
            ],
        )

    @_ready_single_page_query
    def test_consumable_detail_rejects_single_candidate_with_different_detail_vehicle(self):
        class FakeWait:
            def __init__(self, driver, timeout):
                pass

            def until(self, predicate):
                return True

        class FakeElement:
            def __init__(self, text=""):
                self.text = text

        class FakeDriver:
            def __init__(self):
                self.current_url = ""
                self.visited = []

            def find_elements(self, by, value):
                return [] if value == "verificationCode" else [object()]

            def execute_script(self, script):
                if "a.btn_t02" in script:
                    return [
                        {
                            "href": "/ACS/ACS15002?emmTemsisid=2026070910100321364403",
                            "sid": "2026070910100321364403",
                            "text": "2026/07/09 21:40:25 桃園市觀音區廣大路542巷3弄7號 OHCA",
                        }
                    ]
                if "hasCallNoField" in script and "hasEmmTemsisidField" not in script:
                    return {"hasCallNoField": True, "callNo": "新坡93"}
                if "hasEmmTemsisidField" in script:
                    return {
                        "hasEmmTemsisidField": True,
                        "emmTemsisid": _emm_temsis_id_from_href(self.current_url),
                        "hasCaseIdField": True,
                        "caseId": "20260709213644003",
                        "hasCallNoField": True,
                        "callNo": "新坡93",
                    }
                if "#csNo" in script:
                    return "20260709213644003"
                return "complete"

            def get(self, url):
                self.current_url = url
                self.visited.append(url)

            def find_element(self, by, value):
                return FakeElement("出勤單位 新坡93 BSL-9230 救護人員 曾彥綸")

        driver = FakeDriver()
        request = AmbulanceReturnRequest(
            task_id="task-1",
            created_at=__import__("datetime").datetime.now(),
            raw_text="",
            case_id="20260709213644003",
            case_time="2140",
            vehicle="新坡92",
            case_address="桃園市觀音區廣大路542巷3弄7號",
        )
        with patch("consumables_login.WebDriverWait", FakeWait), patch("consumables_login.time.sleep"), self.assertRaisesRegex(
            RuntimeError, "同案件不同車輛"
        ) as captured:
            _find_consumable_detail_href(driver, request)

        self.assertEqual(captured.exception.expected_vehicle, "新坡92")
        self.assertEqual(captured.exception.candidates[0]["vehicle"], "新坡93")
        self.assertEqual(captured.exception.candidates[0]["source"], "一站通耗材")
        self.assertEqual(driver.visited, ["https://nfaemsap3.nfa.gov.tw/ACS/ACS15002?emmTemsisid=2026070910100321364403"])

    def test_consumable_sid_score_matches_temsis_event_key_across_official_case_suffixes(self):
        for case_id, temsis_id in (
            ("2026082410100319592101", "20260824195921012"),
            ("2026082410100317195401", "20260824171954017"),
            ("2026082010100315595901", "20260820155959012"),
            ("2026082010100315595902", "20260820155959012"),
        ):
            self.assertGreaterEqual(_consumable_sid_score(case_id, temsis_id), 100)
        self.assertEqual(
            _consumable_sid_score("2026082010100315595801", "20260820155959012"),
            0,
        )

    def test_open_consumable_record_rejects_single_vehicle_detail_mismatch_before_writing(self):
        class FakeElement:
            def __init__(self, text=""):
                self.text = text

        class FakeDriver:
            def __init__(self):
                self.current_url = ""

            def get(self, url):
                self.current_url = url

            def find_element(self, by, value):
                return FakeElement("出勤單位 新坡93 BSL-9230 救護人員 曾彥綸")

        request = AmbulanceReturnRequest(
            task_id="task-1",
            created_at=__import__("datetime").datetime.now(),
            raw_text="",
            case_id="20260709213644003",
            vehicle="新坡92",
        )
        with patch("consumables_login._open_consumable_maintenance_page"), patch(
            "consumables_login._find_consumable_detail_hrefs",
            return_value=["/ACS/ACS15002?emmTemsisid=2026070910100321364403"],
        ), patch("consumables_login._wait_for_consumable_detail_page", return_value=True), patch(
            "consumables_login._consumable_detail_case_id", return_value=request.case_id
        ), patch(
            "consumables_login._write_current_consumable_page",
        ) as write, self.assertRaisesRegex(RuntimeError, "車輛不符"):
            open_consumable_record_for_task(FakeDriver(), request)

        write.assert_not_called()

    def test_consumable_detail_wait_fails_when_session_returns_to_sso(self):
        class FakeElement:
            text = ""

        class FakeDriver:
            current_url = "https://nfaemsap3.nfa.gov.tw/SSO/login"

            def find_elements(self, by, value):
                if value == "verificationCode":
                    return [object()]
                return []

            def find_element(self, by, value):
                return FakeElement()

        class FakeWait:
            def until(self, predicate):
                return predicate(FakeDriver())

        self.assertFalse(_wait_for_consumable_detail_page(FakeDriver(), FakeWait()))

    def test_consumable_detail_waits_for_ajax_case_payload_before_returning(self):
        sid = "2026071310100322492901"

        class FakeDriver:
            current_url = f"https://nfaemsap3.nfa.gov.tw/ACS/ACS15002?emmTemsisid={sid}"

            def __init__(self):
                self.payload_checks = 0

            def execute_script(self, script, *_args):
                if "hasEmmTemsisidField" not in script:
                    return True
                self.payload_checks += 1
                return {
                    "hasEmmTemsisidField": True,
                    "emmTemsisid": "" if self.payload_checks == 1 else sid,
                    "hasCaseIdField": True,
                    "caseId": "20260713224929003",
                    "hasCallNoField": True,
                    "callNo": "新坡92",
                }

        class FakeWait:
            def __init__(self, driver):
                self.driver = driver

            def until(self, predicate):
                for _ in range(3):
                    result = predicate(self.driver)
                    if result:
                        return result
                raise AssertionError("detail page returned before AJAX payload was ready")

        driver = FakeDriver()
        with patch.object(consumables_login_module, "_is_sso_page", return_value=False):
            self.assertTrue(_wait_for_consumable_detail_page(driver, FakeWait(driver)))

        self.assertEqual(driver.payload_checks, 2)

    def test_consumable_detail_does_not_treat_missing_ajax_identity_field_as_ready(self):
        sid = "2026071310100322492901"

        class FakeDriver:
            current_url = f"https://nfaemsap3.nfa.gov.tw/ACS/ACS15002?emmTemsisid={sid}"

            def execute_script(self, _script, *_args):
                return {"hasEmmTemsisidField": False, "emmTemsisid": ""}

        self.assertFalse(consumables_login_module._consumable_detail_payload_ready(FakeDriver()))

    def test_consumable_detail_requires_case_and_vehicle_ajax_fields(self):
        sid = "2026071310100322492901"

        class FakeDriver:
            current_url = f"https://nfaemsap3.nfa.gov.tw/ACS/ACS15002?emmTemsisid={sid}"

            def __init__(self, state):
                self.state = state

            def execute_script(self, _script, *_args):
                return self.state

        base = {
            "hasEmmTemsisidField": True,
            "emmTemsisid": sid,
            "hasCaseIdField": True,
            "caseId": "20260713224929003",
            "hasCallNoField": True,
            "callNo": "新坡92",
        }
        invalid_states = [
            True,
            {**base, "caseId": ""},
            {**base, "callNo": ""},
        ]

        for state in invalid_states:
            with self.subTest(state=state):
                self.assertFalse(
                    consumables_login_module._consumable_detail_payload_ready(FakeDriver(state))
                )

    def test_load_acs_credentials_prioritizes_synced_account_before_task_people(self):
        with tempfile.TemporaryDirectory() as tmp:
            previous_path = os.environ.get("DUTY_SAVED_LOGIN_PATH")
            previous_override = os.environ.get("DUTY_SAVED_LOGIN_PATH_OVERRIDE")
            previous_account = os.environ.get("ACS_ACCOUNT")
            previous_password = os.environ.get("ACS_PASSWORD")
            os.environ["DUTY_SAVED_LOGIN_PATH"] = str(Path(tmp) / "saved_login.json")
            os.environ["DUTY_SAVED_LOGIN_PATH_OVERRIDE"] = "1"
            os.environ["ACS_ACCOUNT"] = "A123456789"
            os.environ["ACS_PASSWORD"] = "env-secret"
            try:
                save_duty_automation_credentials(
                    [
                        {
                            "actor_no": "8",
                            "user_id": "tyfd01510",
                            "password": "secret",
                            "display_name": "8番 曾彥綸",
                            "name": "曾彥綸",
                            "id_number": "B123017532",
                        },
                        {
                            "actor_no": "9",
                            "user_id": "tyfd00009",
                            "password": "selected-secret",
                            "display_name": "9番 測試員",
                            "name": "測試員",
                            "id_number": "C123456789",
                        }
                    ],
                    last_selected="9",
                )
                request = AmbulanceReturnRequest(
                    task_id="task-1",
                    created_at=__import__("datetime").datetime.now(),
                    raw_text="",
                    personnel_accounts=["tyfd01510"],
                )

                self.assertEqual(_load_acs_credentials(request), ("C123456789", "selected-secret"))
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
                    os.environ.pop("ACS_ACCOUNT", None)
                else:
                    os.environ["ACS_ACCOUNT"] = previous_account
                if previous_password is None:
                    os.environ.pop("ACS_PASSWORD", None)
                else:
                    os.environ["ACS_PASSWORD"] = previous_password

    def test_load_acs_credentials_prioritizes_synced_account_before_task_people(self):
        with tempfile.TemporaryDirectory() as tmp:
            previous_path = os.environ.get("DUTY_SAVED_LOGIN_PATH")
            previous_override = os.environ.get("DUTY_SAVED_LOGIN_PATH_OVERRIDE")
            os.environ["DUTY_SAVED_LOGIN_PATH"] = str(Path(tmp) / "saved_login.json")
            os.environ["DUTY_SAVED_LOGIN_PATH_OVERRIDE"] = "1"
            try:
                save_duty_automation_credentials(
                    [
                        {"actor_no": "8", "user_id": "tyfd00008", "id_number": "A123456789", "password": "sync"},
                        {"actor_no": "7", "user_id": "tyfd00007", "id_number": "B123017532", "password": "on-duty"},
                        {"actor_no": "12", "user_id": "tyfd00012", "id_number": "C123456789", "password": "driver"},
                        {"actor_no": "21", "user_id": "tyfd00021", "id_number": "D123456789", "password": "personnel"},
                    ],
                    last_selected="tyfd00008",
                    last_synced="tyfd00007",
                )
                request = AmbulanceReturnRequest(
                    task_id="acs-on-duty-priority",
                    created_at=datetime.now(),
                    raw_text="",
                    driver="任務司機",
                    personnel=["任務司機", "出勤人員"],
                    personnel_accounts=["tyfd00012", "tyfd00021"],
                )

                self.assertEqual(_load_acs_credentials(request), ("A123456789", "sync"))
            finally:
                if previous_path is None:
                    os.environ.pop("DUTY_SAVED_LOGIN_PATH", None)
                else:
                    os.environ["DUTY_SAVED_LOGIN_PATH"] = previous_path
                if previous_override is None:
                    os.environ.pop("DUTY_SAVED_LOGIN_PATH_OVERRIDE", None)
                else:
                    os.environ["DUTY_SAVED_LOGIN_PATH_OVERRIDE"] = previous_override

    def test_load_acs_credentials_auto_looks_up_and_remembers_synced_id_number(self):
        with tempfile.TemporaryDirectory() as tmp:
            previous_path = os.environ.get("DUTY_SAVED_LOGIN_PATH")
            previous_override = os.environ.get("DUTY_SAVED_LOGIN_PATH_OVERRIDE")
            os.environ["DUTY_SAVED_LOGIN_PATH"] = str(Path(tmp) / "saved_login.json")
            os.environ["DUTY_SAVED_LOGIN_PATH_OVERRIDE"] = "1"
            try:
                save_duty_automation_credentials(
                    [
                        {
                            "actor_no": "8",
                            "user_id": "tyfd01510",
                            "password": "secret",
                            "name": "曾彥綸",
                        }
                    ],
                    last_selected="8",
                )
                calls = []

                def fake_lookup():
                    calls.append(True)
                    update_saved_credential_id_number("tyfd01510", "B123017532")

                with patch.object(consumables_login_module, "_lookup_synced_credential_id_number_for_acs", side_effect=fake_lookup):
                    self.assertEqual(_load_acs_credentials(), ("B123017532", "secret"))
                    self.assertEqual(_load_acs_credentials(), ("B123017532", "secret"))

                self.assertEqual(len(calls), 1)
            finally:
                if previous_path is None:
                    os.environ.pop("DUTY_SAVED_LOGIN_PATH", None)
                else:
                    os.environ["DUTY_SAVED_LOGIN_PATH"] = previous_path
                if previous_override is None:
                    os.environ.pop("DUTY_SAVED_LOGIN_PATH_OVERRIDE", None)
                else:
                    os.environ["DUTY_SAVED_LOGIN_PATH_OVERRIDE"] = previous_override

    def test_missing_primary_acs_id_is_looked_up_before_using_a_ready_backup(self):
        from ambulance_bot.duty_credentials import DutyCredential

        primary = DutyCredential("example-08", "primary-pass")
        filled = DutyCredential("example-08", "primary-pass", id_number="A100000001")
        backup = DutyCredential("example-19", "backup-pass", id_number="B200000002")
        with (
            patch.object(consumables_login_module, "_acs_credential_attempts", side_effect=[
                [(primary, "同步帳號"), (backup, "備援同步帳號")],
                [(filled, "同步帳號"), (backup, "備援同步帳號")],
            ]),
            patch.object(consumables_login_module, "_lookup_synced_credential_id_number_for_acs") as lookup,
        ):
            self.assertEqual(_load_acs_credentials(), ("A100000001", "primary-pass"))
        lookup.assert_called_once()

    def test_load_acs_credentials_ignores_legacy_env_override(self):
        previous_account = os.environ.get("ACS_ACCOUNT")
        previous_password = os.environ.get("ACS_PASSWORD")
        previous_path = os.environ.get("DUTY_SAVED_LOGIN_PATH")
        previous_override = os.environ.get("DUTY_SAVED_LOGIN_PATH_OVERRIDE")
        os.environ["ACS_ACCOUNT"] = "A123456789"
        os.environ["ACS_PASSWORD"] = "env-secret"
        with tempfile.TemporaryDirectory() as tmp:
            os.environ["DUTY_SAVED_LOGIN_PATH"] = str(Path(tmp) / "saved_login.json")
            os.environ["DUTY_SAVED_LOGIN_PATH_OVERRIDE"] = "1"
            try:
                with self.assertRaisesRegex(RuntimeError, "值班台.*身分證字號.*同步"):
                    _load_acs_credentials()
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
                    os.environ.pop("ACS_ACCOUNT", None)
                else:
                    os.environ["ACS_ACCOUNT"] = previous_account
                if previous_password is None:
                    os.environ.pop("ACS_PASSWORD", None)
                else:
                    os.environ["ACS_PASSWORD"] = previous_password


if __name__ == "__main__":
    unittest.main()
