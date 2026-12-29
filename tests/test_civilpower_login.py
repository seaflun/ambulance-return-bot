from __future__ import annotations

import json
import shutil
import subprocess
import unittest
from io import BytesIO
from unittest import mock

from selenium.common.exceptions import StaleElementReferenceException, TimeoutException

import civilpower
from ambulance_bot import worker_control
from civilpower import _wait_for_oa_login_result


class CivilpowerLoginTests(unittest.TestCase):
    def wait_for_states(self, states):
        driver = mock.Mock()
        # A loaded observation sampler also executes scripts, with extra arguments.
        pages = iter(states)
        driver.execute_script.side_effect = lambda script, *args: None if args else next(pages)
        wait = mock.Mock()
        outcomes = []

        def until(predicate):
            for _state in states:
                result = predicate(driver)
                outcomes.append(bool(result))
                if result:
                    return result
            raise TimeoutException()

        wait.until.side_effect = until
        return driver, wait, outcomes

    def login_dependencies(self):
        first = mock.Mock(user_id="one", password="fixture-first")
        second = mock.Mock(user_id="two", password="fixture-second")
        deps = self.enterContext(mock.patch.multiple(
            civilpower, runtime_profile_dir=mock.DEFAULT, add_worker_chrome_options=mock.DEFAULT,
            apply_tile=mock.DEFAULT, task_login_credential_attempts=mock.DEFAULT,
            create_chrome_driver_with_retry=mock.DEFAULT, open_civilpower_from_oa_dashboard=mock.DEFAULT,
            quit_managed_driver=mock.DEFAULT, os=mock.DEFAULT,
        ))
        deps["os"].getenv.side_effect = lambda key, default: default
        deps["task_login_credential_attempts"].return_value = [(first, "測試一"), (second, "測試二")]
        deps["runtime_profile_dir"].return_value = "synthetic-profile"
        deps["paused"] = self.enterContext(mock.patch.object(worker_control, "oa_access_paused", return_value=False))
        deps["driver"] = deps["create_chrome_driver_with_retry"].return_value
        return deps

    def test_submitted_unconfirmed_or_rejected_login_never_retries_or_switches_account(self):
        for state in (
            {"authorized": True, "loginPage": False, "dashboardReady": False, "error": ""},
            {"authorized": True, "loginPage": True, "error": "登入失敗"},
            {"authorized": True, "loginPage": False, "error": "驗證碼錯誤"},
        ):
            with self.subTest(state=state):
                deps = self.login_dependencies()
                attempts = []

                def submitted(_driver, account, _password, attempt):
                    attempts.append((account, attempt))
                    driver, wait, _ = self.wait_for_states([state])
                    _wait_for_oa_login_result(driver, wait)

                with mock.patch.object(civilpower, "_login_once", side_effect=submitted), \
                        self.assertRaises(RuntimeError) as error:
                    civilpower.login_civilpower_and_get_driver()
                self.assertEqual([("one", 1)], attempts)
                self.assertIsInstance(error.exception, civilpower.CivilpowerVerificationRequired)
                deps["quit_managed_driver"].assert_called_once_with(deps["driver"])

    def test_submitted_image_captcha_rejection_retries_only_same_account(self):
        deps = self.login_dependencies()
        attempts = []

        def submitted(_driver, account, _password, attempt):
            attempts.append((account, attempt))
            driver, wait, _ = self.wait_for_states([{"authorized": True, "loginPage": True, "error": "驗證碼錯誤"}])
            _wait_for_oa_login_result(driver, wait)

        with mock.patch.object(civilpower, "_login_once", side_effect=submitted), self.assertRaises(RuntimeError) as error:
            civilpower.login_civilpower_and_get_driver()
        self.assertEqual([("one", n) for n in range(1, civilpower.MAX_LOGIN_ATTEMPTS + 1)], attempts)
        self.assertIsInstance(error.exception, civilpower.CivilpowerVerificationRequired)
        deps["quit_managed_driver"].assert_called_once_with(deps["driver"])

    def test_sso_error_after_verified_login_does_not_repeat_credentials(self):
        deps = self.login_dependencies()
        deps["open_civilpower_from_oa_dashboard"].side_effect = TimeoutException("synthetic-detail")
        with mock.patch.object(civilpower, "_login_once") as login, self.assertRaises(RuntimeError) as error:
            civilpower.login_civilpower_and_get_driver()
        login.assert_called_once()
        self.assertIsInstance(error.exception, civilpower.CivilpowerVerificationRequired)
        self.assertNotIn("synthetic-detail", str(error.exception))
        deps["quit_managed_driver"].assert_called_once_with(deps["driver"])

    def test_remote_pause_stops_before_credentials_or_browser(self):
        deps = self.login_dependencies()
        deps["paused"].return_value = True
        with mock.patch.object(civilpower, "_login_once") as login, self.assertRaisesRegex(RuntimeError, "暫停"):
            civilpower.login_civilpower_and_get_driver()
        deps["task_login_credential_attempts"].assert_not_called()
        deps["create_chrome_driver_with_retry"].assert_not_called()
        login.assert_not_called()

    def test_remote_pause_during_failed_attempt_prevents_retries_and_account_switch(self):
        deps = self.login_dependencies()

        def first_attempt(*args):
            deps["paused"].return_value = True
            raise RuntimeError("synthetic-detail")

        with mock.patch.object(civilpower, "_login_once", side_effect=first_attempt) as login, \
                self.assertRaisesRegex(RuntimeError, "暫停") as error:
            civilpower.login_civilpower_and_get_driver()
        self.assertNotIn("synthetic-detail", str(error.exception))
        login.assert_called_once_with(deps["driver"], "one", "fixture-first", 1)
        deps["quit_managed_driver"].assert_called_once_with(deps["driver"])

    def test_visible_ga_2fa_pincode_is_mfa_even_beside_image_captcha_without_prompt(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("需要 Node 才能離線執行入口網頁面判斷")
        driver = mock.Mock()
        civilpower._oa_login_state(driver)
        script = driver.execute_script.call_args.args[0]
        fixture = r"""
const readState = new Function("location", "document", "getComputedStyle", require("fs").readFileSync(0, "utf8"));
const location = new URL("https://oa.tyfd.gov.tw/login.php");
function inspect(field) {
    const inputs = ["login_name", "password", "verify_code"].map(id => ({id, name: id}));
    if (field) inputs.push(field);
    const elements = [...inputs, {id: "loginBtn"}, {id: "checkcodeImg"}];
    for (const el of elements) el.getClientRects = () => el.hidden ? [] : [{}];
    const document = {body: {innerText: "圖片驗證碼"}, querySelectorAll(selector) {
        if (selector.startsWith("input:not")) return inputs;
        return elements.filter(el => selector.split(", ").includes("#" + el.id));
    }};
    const state = readState(location, document, () => ({visibility: "visible"}));
    return [state.loginPage, state.mfa || ""];
}
const pin = "ga_2fa_pincode";
console.log(JSON.stringify([inspect({id: pin}), inspect({name: pin}), inspect({id: pin, hidden: true}), inspect()]));
"""
        result = subprocess.run([node, "-e", fixture], input=script, capture_output=True,
                                encoding="utf-8", check=True, timeout=10)
        self.assertEqual(json.loads(result.stdout), [[True, "challenge"], [True, "challenge"], [True, ""], [True, ""]])

    def test_mfa_on_initial_page_stops_before_inputs_or_captcha(self):
        deps = self.login_dependencies()
        driver = deps["driver"]
        driver.execute_script.return_value = {"loginPage": True, "authorized": True, "mfa": "challenge"}
        with mock.patch.object(civilpower, "_set_input") as fill, \
                mock.patch.object(civilpower, "_click") as click, \
                mock.patch.object(civilpower, "Image") as image, \
                self.assertRaisesRegex(civilpower.CivilpowerVerificationRequired, "二階段認證"):
            civilpower.login_civilpower_and_get_driver()
        fill.assert_not_called()
        click.assert_not_called()
        image.open.assert_not_called()
        driver.get.assert_called_once_with(civilpower.OA_LOGIN_URL)
        deps["quit_managed_driver"].assert_called_once_with(driver)

    def test_mfa_binding_or_rejection_does_not_wait_dismiss_or_accept_a_dashboard(self):
        for state, authorized in (("challenge", True), ("rejected", True), ("redirect", True), ("", False)):
            with self.subTest(state=state, authorized=authorized):
                button = mock.Mock()
                driver, wait, _ = self.wait_for_states([{
                    "loginPage": False, "authorized": authorized, "mfa": state, "dashboardReady": True,
                    "passwordNotice": True, "deferButton": button, "error": "synthetic-detail",
                }])
                with mock.patch.object(civilpower, "WebDriverWait") as other_wait, \
                        self.assertRaisesRegex(civilpower.CivilpowerVerificationRequired, "二階段認證") as error:
                    _wait_for_oa_login_result(driver, wait)
                self.assertNotIn("synthetic-detail", str(error.exception))
                other_wait.assert_not_called()
                button.click.assert_not_called()
                driver.save_screenshot.assert_not_called()

    def test_mfa_stops_after_first_attempt_closes_driver_and_never_switches_actor(self):
        deps = self.login_dependencies()
        on_success = mock.Mock()
        failure = civilpower.CivilpowerVerificationRequired("需二階段認證")
        with mock.patch.object(civilpower, "_login_once", side_effect=failure) as login, \
                self.assertRaisesRegex(civilpower.CivilpowerVerificationRequired, "二階段認證"):
            civilpower.login_civilpower_and_get_driver(on_login_success=on_success)
        login.assert_called_once_with(deps["driver"], "one", "fixture-first", 1)
        deps["open_civilpower_from_oa_dashboard"].assert_not_called()
        deps["quit_managed_driver"].assert_called_once_with(deps["driver"])
        on_success.assert_not_called()

    def test_remote_pause_at_login_click_stops_before_submit_but_not_after_submit(self):
        for before_click in (True, False):
            with self.subTest(before_click=before_click):
                deps = self.login_dependencies()
                driver = deps["driver"]
                driver.execute_script.return_value = {"loginPage": True, "authorized": True, "loginPath": True}
                button = mock.Mock()
                fields = iter([mock.Mock(), mock.Mock(), mock.Mock(screenshot_as_png=b"fake"),
                               True, mock.Mock(), button])

                def next_control(condition):
                    if button.click.called:
                        return condition(driver)
                    field = next(fields)
                    if field is button and before_click:
                        deps["paused"].return_value = True
                    return field

                def on_click():
                    deps["paused"].return_value = True
                    driver.execute_script.return_value = {"loginPage": False, "authorized": True, "dashboardReady": True}

                button.click.side_effect = on_click
                with mock.patch.object(civilpower, "WebDriverWait") as waits, \
                        mock.patch.object(civilpower, "Image") as image, mock.patch.object(civilpower, "ocr") as ocr:
                    waits.return_value.until.side_effect = next_control
                    ocr.classification.return_value = "fixture"
                    if before_click:
                        with self.assertRaisesRegex(RuntimeError, "暫停"):
                            civilpower.login_civilpower_and_get_driver()
                        button.click.assert_not_called()
                        deps["quit_managed_driver"].assert_called_once_with(driver)
                    else:
                        self.assertIs(civilpower.login_civilpower_and_get_driver(), driver)
                        button.click.assert_called_once()
                        deps["open_civilpower_from_oa_dashboard"].assert_called_once()
                    save = image.open.return_value.convert.return_value.save
                    self.assertIsInstance(save.call_args.args[0], BytesIO)

    def test_defers_password_notice_once_and_waits_for_dashboard(self):
        defer_button = mock.Mock()
        notice = {"loginPage": False, "passwordNotice": True, "deferButton": defer_button,
                  "dashboardReady": True, "error": ""}
        loading = {"loginPage": False, "passwordNotice": False, "dashboardReady": False, "error": ""}
        dashboard = {**loading, "dashboardReady": True}
        driver, wait, outcomes = self.wait_for_states([notice, notice, loading, dashboard])

        _wait_for_oa_login_result(driver, wait)

        defer_button.click.assert_called_once_with()
        self.assertEqual([False, False, False, True], outcomes)

    def test_form_disappearing_is_not_success_without_visible_dashboard(self):
        driver, wait, outcomes = self.wait_for_states([
            {"loginPage": True, "dashboardReady": True},
            {"loginPage": False, "dashboardReady": False},
            {"loginPage": False, "dashboardReady": True},
        ])

        _wait_for_oa_login_result(driver, wait)

        self.assertEqual([False, False, True], outcomes)

    def test_forced_password_change_without_defer_button_is_explicit_failure(self):
        change_button = mock.Mock()
        driver, wait, outcomes = self.wait_for_states([
            {"loginPage": False, "passwordNotice": True, "dashboardReady": True,
             "deferButton": None, "changeButton": change_button},
        ])

        with self.assertRaisesRegex(RuntimeError, "未提供可用的「暫不變更」.*人工處理"):
            _wait_for_oa_login_result(driver, wait)

        self.assertEqual([False], outcomes)
        change_button.click.assert_not_called()

    def test_notice_remaining_after_click_is_not_success_or_repeated_click(self):
        defer_button = mock.Mock()
        notice = {"loginPage": False, "passwordNotice": True, "deferButton": defer_button,
                  "dashboardReady": True}
        driver, wait, outcomes = self.wait_for_states([notice, notice, notice])

        with self.assertRaisesRegex(RuntimeError, "已點選「暫不變更」.*提醒尚未消失"):
            _wait_for_oa_login_result(driver, wait)

        self.assertEqual([False, False, False], outcomes)
        defer_button.click.assert_called_once_with()

    def test_dismissed_notice_still_requires_dashboard_readiness(self):
        defer_button = mock.Mock()
        driver, wait, outcomes = self.wait_for_states([
            {"loginPage": False, "passwordNotice": True, "deferButton": defer_button},
            {"loginPage": False, "passwordNotice": False, "dashboardReady": False},
        ])

        with self.assertRaisesRegex(RuntimeError, "登入首頁未就緒"):
            _wait_for_oa_login_result(driver, wait)

        self.assertEqual([False, False], outcomes)

    def test_waits_until_defer_button_is_enabled(self):
        defer_button = mock.Mock()
        defer_button.is_enabled.side_effect = [False, True]
        notice = {"loginPage": False, "passwordNotice": True, "deferButton": defer_button}
        driver, wait, outcomes = self.wait_for_states([
            notice, notice, {"loginPage": False, "dashboardReady": True},
        ])

        _wait_for_oa_login_result(driver, wait)

        defer_button.click.assert_called_once_with()
        self.assertEqual([False, False, True], outcomes)

    def test_replaced_defer_button_is_rechecked_after_stale_element(self):
        stale_button = mock.Mock()
        stale_button.click.side_effect = StaleElementReferenceException()
        current_button = mock.Mock()
        driver, wait, outcomes = self.wait_for_states([
            {"loginPage": False, "passwordNotice": True, "deferButton": stale_button},
            {"loginPage": False, "passwordNotice": True, "deferButton": current_button},
            {"loginPage": False, "dashboardReady": True},
        ])

        _wait_for_oa_login_result(driver, wait)

        current_button.click.assert_called_once_with()
        self.assertEqual([False, False, True], outcomes)

    def test_disabled_defer_button_never_reports_success(self):
        defer_button = mock.Mock()
        defer_button.is_enabled.return_value = False
        driver, wait, outcomes = self.wait_for_states([
            {"loginPage": False, "passwordNotice": True, "deferButton": defer_button},
        ])

        with self.assertRaisesRegex(RuntimeError, "未提供可用的「暫不變更」"):
            _wait_for_oa_login_result(driver, wait)

        defer_button.click.assert_not_called()
        self.assertEqual([False], outcomes)

    def test_unreadable_page_state_is_not_assumed_authenticated(self):
        driver, wait, outcomes = self.wait_for_states([None, {}, {"loginPage": False}])

        with self.assertRaises(civilpower.CivilpowerVerificationRequired):
            _wait_for_oa_login_result(driver, wait)

        self.assertEqual([False, False, False], outcomes)


if __name__ == "__main__":
    unittest.main()
