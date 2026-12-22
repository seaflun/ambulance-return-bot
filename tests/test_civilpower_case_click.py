import unittest
from unittest.mock import Mock, patch

from selenium.common.exceptions import ElementClickInterceptedException, TimeoutException
from selenium.webdriver.support.ui import WebDriverWait

import civilpower


class CaseSelectionTests(unittest.TestCase):
    def setUp(self):
        self.driver = Mock()
        self.window = Mock(id="new", text="案件選取\n共 3 筆")
        self.window.find_elements.return_value = []

    def open_case(self):
        return civilpower._open_selection_dialog(
            self.driver, WebDriverWait(self.driver, 0), "#btn_CaseSlt", "案件代入", dialog_title="案件選取"
        )

    @patch("civilpower._click")
    def test_new_case_window_with_plain_title_is_used_without_second_click(self, click):
        self.driver.find_elements.side_effect = [[], [self.window]]
        self.assertIs(self.open_case(), self.window)
        click.assert_called_once()

    @patch("civilpower._click", side_effect=ElementClickInterceptedException())
    def test_interception_can_resolve_to_new_case_dialog(self, click):
        self.driver.find_elements.side_effect = [[], [self.window]]
        self.assertIs(self.open_case(), self.window)
        click.assert_called_once()

    @patch("civilpower._click")
    def test_never_reuses_old_window_or_body_text_or_clicks_through(self, click):
        other = Mock(id="other", text="工作紀錄簿新增\n案件選取")
        other.find_elements.return_value = []
        self.driver.find_elements.side_effect = [[self.window], [self.window, other]]
        with self.assertRaises(TimeoutException):
            self.open_case()
        click.assert_called_once()
