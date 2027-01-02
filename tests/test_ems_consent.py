import unittest
from types import SimpleNamespace as NS
from unittest.mock import patch
from ambulance_bot import ems_consent as ems


class CrewTests(unittest.TestCase):
    def test_only_authorized_crew_driver_first(self):
        req = NS(personnel=["甲", "乙"], driver="乙", personnel_accounts=[])
        rows = [NS(name=n, user_id=n, actor_no=str(i), id_number="") for i,n in enumerate("甲乙丙")]
        with patch.object(ems, "eligible", return_value=rows):
            self.assertIs(ems.choose(req), rows[1])
            req.personnel = ["甲"]
            self.assertIs(ems.choose(req), rows[0])
            req.personnel_accounts = ["tyfd99999"]
            self.assertIsNone(ems.choose(req))
            req.personnel = []
            self.assertIsNone(ems.choose(req))

    def test_no_duty_or_backup_or_unapproved_person(self):
        rows = [NS(name=n, user_id=uid, password="fixture") for n, uid in zip(
            "甲乙丙丁", ["tyfd99991", ems.dc.PRIMARY_SYNC_USER_ID, ems.dc.BACKUP_SYNC_USER_ID, "tyfd99994"])]
        with patch.object(ems, "_folder"), patch.object(ems, "_active_console", return_value=True), \
                patch.object(ems.dc, "load_recent_synced_duty_credential", return_value=rows[0]), \
                patch.object(ems.dc, "list_saved_duty_automation_credentials", return_value=rows), \
                patch.object(ems, "_factor", return_value=None) as factor:
            self.assertEqual(ems.eligible(), [])
            factor.assert_called_once_with(rows[3].user_id)
            factor.return_value = b"fixture"
            self.assertEqual(ems.eligible(), [rows[3]])

    def test_fresh_primary_heartbeat_and_matching_case_required(self):
        import app
        from datetime import datetime

        case = dict(case_id="123", personnel=["甲"], personnel_accounts=["tyfd99991"])
        task = NS(**case)
        pulse = dict(state="idle", lifecycle_state="enabled", received_at=datetime.now().isoformat(),
                     ems_approvals=ems.crew(case))
        with patch.object(app, "nas_record_folders_enabled", return_value=True), \
                patch.object(app, "_read_worker_heartbeats_unlocked", return_value={app.TASK_ENTRY_DUTY_WORKER_ID: pulse}), \
                patch.object(app, "read_case_lookup", return_value={"cases": [case]}):
            self.assertFalse(app.ems_paused(task, creating=True))
            task.personnel = ["乙"]
            self.assertTrue(app.ems_paused(task, creating=True))
            pulse["received_at"] = "2001-01-01T00:00:00"
            self.assertTrue(app.ems_paused(case))
