import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from ambulance_bot import selenium_local as local
from ambulance_bot.models import AmbulanceReturnRequest


class VolunteerEditTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.task = AmbulanceReturnRequest.from_dict(dict(
            case_id="20261223000000001", case_date="2026/12/23", case_time="1110",
            case_address="測試路", service_type="ems", vehicle="新坡91", driver="甲員",
            volunteer_assist=True, volunteer_assist_member_name="乙員"))
        self.old = self.task.duty_status_text.rsplit("\n", 1)[0]
        self.row = dict(record_id="123", case_id=self.task.case_id, unit="新坡分隊", item="救護",
                        work_at="1151223 11:10", description="地點:測試路", status=self.old,
                        reason="其他", personnel="甲員")
        self.saved = dict(self.row, status=self.task.duty_status_text)
        self.driver = Mock()
        for name, value in {
                "_create_driver": self.driver, "_ensure_duty_login": True,
                "_set_case_lookup_driver_timeouts": None, "_save_duty_work_log_enabled": True,
                "_query_duty_work_logs": [self.row], "_open_volunteer_edit": None,
                "_save_volunteer_update": None,
                "_quit_driver": None}.items():
            method = patch.object(local, name, return_value=value)
            setattr(self, name, method.start())
            self.addCleanup(method.stop)

    def run_query(self, edit=True):
        return local.query_duty_case_for_civilpower(self.task, self.root, append_volunteer=edit)

    def test_save_once_then_read_only(self):
        self._query_duty_work_logs.side_effect = [[self.row], [self.saved], [self.saved]]
        for _ in range(2):
            self.assertEqual(self.run_query()["record_id"], "123")
        self._save_volunteer_update.assert_called_once()
        self._open_volunteer_edit.assert_called_once()

    def test_conflicts_never_open_form(self):
        for rows in [[self.row, self.row], [dict(self.row, case_id="")],
                     [dict(self.row, status=self.old + "\n3.救護義消協勤:丙員")],
                     [dict(self.row, work_at="1151223 11:11")], [dict(self.row, description="地點:他處")]]:
            self._query_duty_work_logs.return_value = rows
            with self.assertRaises(RuntimeError):
                self.run_query()
        self._open_volunteer_edit.assert_not_called()
        self._save_volunteer_update.assert_not_called()

    def test_uncertain_save_never_clicks_again(self):
        self._query_duty_work_logs.side_effect = [[self.row], [dict(self.saved, record_id="456")], [self.row]]
        for _ in range(2):
            with self.assertRaises(RuntimeError):
                self.run_query()
        self._save_volunteer_update.assert_called_once()

    def test_read_only_and_dry_run(self):
        with self.assertRaises(local.VolunteerNotConfirmed):
            self.run_query(False)
        self._save_duty_work_log_enabled.return_value = False
        with self.assertRaises(RuntimeError):
            self.run_query()
        self._open_volunteer_edit.assert_not_called()
        self._save_volunteer_update.assert_not_called()
