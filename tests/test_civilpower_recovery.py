import tempfile
import unittest
from pathlib import Path
from datetime import datetime
from unittest.mock import Mock, patch

import civilpower
import worker
from ambulance_bot.adapters import SiteAutomationResult
from ambulance_bot.models import AmbulanceReturnRequest
from ambulance_bot.task_store import JsonTaskStore

SITE = "volunteer_assist"


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = JsonTaskStore(Path(tmp.name))
        self.key = "civil-retry"
        task = AmbulanceReturnRequest.from_dict(dict(
            task_id=self.key, created_at=datetime.now().isoformat(), service_type="ems",
            volunteer_assist=True, volunteer_assist_member_name="測試員", vehicle="新坡91",
        ))
        self.store.create(task)
        self.store.update_site_result(self.key, SiteAutomationResult(
            "duty_work_log", "工作", "duty_work_log_saved", "已回查"))
        self.store.queue_for_worker(self.key)
        self.claim = self.store.claim_next_for_worker("pc")

    def finish(self, result):
        args = dict(worker_id="pc", claim_id=self.claim["worker_queue"]["claim_id"])
        self.store.apply_worker_status(self.key, result=result, **args)
        return self.store.apply_worker_status(
            self.key, overall_status="desktop_fast_completed_with_errors", **args)[0]

    def timeout(self):
        return SiteAutomationResult(SITE, "民力", SITE + "_failed", "案件代入逾時",
            **civilpower._civilpower_failure_diagnostics("案件代入", civilpower.TimeoutException(), {}))

    def test_failure_stays_stopped_after_restart(self):
        queue = self.finish(self.timeout())["worker_queue"]
        self.assertEqual(queue["status"], "completed")
        self.assertNotIn("civil_due", queue)
        self.assertIsNone(JsonTaskStore(self.store.tasks_dir).claim_next_for_worker("pc"))

    def test_login_and_conflict_do_not_loop(self):
        for exc in (RuntimeError("帳密錯誤"), civilpower.CivilpowerRecordConflict("多筆")):
            info = civilpower._civilpower_failure_diagnostics("登入內部入口網", exc, {})
            self.assertNotIn("自動續跑", info["next_action"])
        result = SiteAutomationResult(SITE, "民力", SITE + "_failed", "資料衝突")
        self.assertEqual(self.finish(result)["worker_queue"]["status"], "completed")

    def test_dependency_is_not_reported_as_login(self):
        action = Mock()
        with patch.object(worker, "fetch_task_payload", return_value={"site_statuses": {}}), \
                patch.object(worker, "post_status") as post:
            _, errors = worker._run_worker_site_group("nas", self.key, [(SITE, action)])
        action.assert_not_called()
        self.assertEqual(errors[0].failure_stage, "第一站工作紀錄前置檢查")
        self.assertEqual(post.call_args.kwargs["failure_stage"], errors[0].failure_stage)

    def test_old_due_queue_cannot_be_claimed(self):
        payload = self.finish(self.timeout())
        payload["worker_queue"].update(status="queued", civil_owner="pc", run_site_key=SITE)
        payload["worker_queue"]["civil_due"] = "2000-01-01T00:00:00"
        self.store.save_payload(self.key, payload)
        self.assertIsNone(self.store.claim_next_for_worker("another"))
        self.assertIsNone(self.store.claim_next_for_worker("pc"))

    @patch.object(civilpower.worker_control, "VOLUNTEER_ASSIST_PAUSED", False)
    def test_pending_work_waits_then_finishes_without_resubmit(self):
        from tests.test_civilpower_manual_flow import CivilpowerManualFlowTests
        fixture = CivilpowerManualFlowTests()
        fixture.setUp()
        with fixture.context(), patch.object(civilpower, "_load_task_checkpoint",
                return_value={"work_log_save_state": "pending_verification"}):
            def run():
                return civilpower.run_civilpower_task(fixture.request, self.store.tasks_dir, driver=object())
            pending = run()
            self.assertEqual(pending.status, SITE + "_waiting_confirmation")
            self.assertEqual(pending.next_action, civilpower.CIVIL_VERIFY)
            fixture.portal_work.append(fixture.work)
            self.assertEqual(run().status, SITE + "_saved")
            fixture.work_save.assert_not_called()
            fixture.io_save.assert_not_called()

    @patch.object(civilpower.worker_control, "VOLUNTEER_ASSIST_PAUSED", False)
    def test_missing_checkpoint_fails_closed_on_verification_retry(self):
        from tests.test_civilpower import CivilpowerPlanTests
        with patch.object(civilpower, "login_civilpower_and_get_driver") as login:
            result = civilpower.run_civilpower_task(CivilpowerPlanTests._enabled_request(),
                self.store.tasks_dir, verification_retry=True)
        login.assert_not_called()
        self.assertEqual(result.status, SITE + "_failed")
        self.assertIn("續跑檢查", result.failure_stage)

    def test_volunteer_only_edit_uses_guarded_update_instead_of_insert(self):
        from tests.test_civilpower import CivilpowerPlanTests
        current = CivilpowerPlanTests._enabled_request().to_dict()
        previous = dict(current, volunteer_assist=False, volunteer_assist_member_name="")
        context = dict(previous_task=previous, current_task=current)
        with patch.object(worker, "query_duty_case_for_civilpower", return_value={"record_id": "101"}) as query, \
                patch.object(worker, "post_status"), patch.object(worker, "run_local_selenium_task") as submit:
            result = worker.run_task("nas", "pc", current, self.store.tasks_dir,
                                     update_overall=False, update_context=context)
            self.assertEqual(result.status, "duty_work_log_saved")
            query.assert_called_once()
            self.assertTrue(query.call_args.kwargs["append_volunteer"])
            submit.assert_not_called()
            previous["case_reason"] = "另一事由"
            self.assertFalse(worker._only_added_volunteer(context, current))

    def test_missing_volunteer_stops(self):
        from tests.test_civilpower import CivilpowerPlanTests
        current = CivilpowerPlanTests._enabled_request().to_dict()
        previous = dict(current, volunteer_assist=False, volunteer_assist_member_name="")
        context = dict(previous_task=previous, current_task=current)
        with patch.object(worker, "query_duty_case_for_civilpower",
                          side_effect=worker.VolunteerNotConfirmed("尚未確認本次協勤人員")), \
                patch.object(worker, "post_status"), patch.object(worker, "run_local_selenium_task") as submit:
            duty = worker.run_task("nas", "pc", current, self.store.tasks_dir,
                                   update_overall=False, update_context=context)
            submit.assert_not_called()
        self.assertEqual(duty.exception_type, "VolunteerNotConfirmed")
        self.store.update_site_result(self.key, duty)
        item = self.store.get(self.key)
        item["site_statuses"]["duty_work_log"]["update_context"] = context
        self.store.save_payload(self.key, item)
        with patch.object(worker, "fetch_task_payload", return_value=self.store.get(self.key)), \
                patch.object(worker, "post_status"):
            _, errors = worker._run_worker_site_group("nas", self.key, [(SITE, Mock())])
        payload = self.finish(errors[0])
        self.assertEqual(payload["worker_queue"]["status"], "completed")
        self.assertIsNone(self.store.claim_next_for_worker("pc"))

    def test_worker_status_to_nas_and_next_claim(self):
        import app
        import threading
        from contextlib import ExitStack

        def fetch(_url, key):
            item = self.store.get(key)
            item["worker_queue"].update(record_folders_source="nas",
                record_folders_claim_id=item["worker_queue"]["claim_id"])
            return item

        def deliver(_outbox, event):
            body = event["body"]
            body.update(worker_id="pc", claim_id=self.claim["worker_queue"]["claim_id"])
            with app.app.test_client() as client:
                response = client.post("/worker/tasks/civil-retry/status", json=body)
                self.assertEqual(response.status_code, 200)

        with ExitStack() as stack:
            for name, value in {"store": self.store, "worker_authorized": lambda: True,
                                "public_pc_report_for_task": lambda key: None,
                                "sync_public_pc_report_retry_task": Mock()}.items():
                stack.enter_context(patch.object(app, name, value))
            for name in ("worker_status_outbox", "_flush_status_outbox_locked", "maximize_worker_site_windows",
                         "collect_task_failure_evidence", "print_worker_completion_if_reached", "login_audit_for_site"):
                stack.enter_context(patch.object(worker, name, return_value=None))
            stack.enter_context(patch.object(worker, "_enqueue_worker_status_with_retry", side_effect=deliver))
            stack.enter_context(patch.object(worker, "fetch_task_payload", side_effect=fetch))
            run = stack.enter_context(patch.object(worker, "run_civilpower_task", side_effect=[
                self.timeout(), SiteAutomationResult(SITE, "民力", SITE + "_saved", "正式紀錄已核對")]))
            for trial in range(2):
                worker._run_all_sites_task_impl("nas", "pc", self.claim["task"], self.store.tasks_dir,
                    cancellation_event=threading.Event(), only_site_keys={SITE})
                item = self.store.get(self.key)
                if not trial:
                    self.assertEqual(item["worker_queue"]["status"], "completed")
                    self.assertIsNone(self.store.claim_next_for_worker("pc"))
                    self.store.queue_for_worker(self.key, run_site_key=SITE)
                    self.claim = self.store.claim_next_for_worker("pc")
            self.assertEqual(run.call_count, 2)
            self.assertEqual(item["site_statuses"][SITE]["status"], SITE + "_saved")
            self.assertEqual(item["worker_queue"]["status"], "completed")

    @patch.object(civilpower.worker_control, "VOLUNTEER_ASSIST_PAUSED", False)
    def test_each_pending_step_blocks_same_or_earlier_save(self):
        from tests.test_civilpower_manual_flow import CivilpowerManualFlowTests
        for marker in ("out", "in", "work_log"):
            fixture = CivilpowerManualFlowTests()
            fixture.setUp()
            with self.subTest(marker=marker), fixture.context(), patch.object(
                    civilpower, "_load_task_checkpoint", return_value={marker + "_save_state": "pending_verification"}):
                if marker == "out":
                    from dataclasses import replace
                    fixture.portal_io = [replace(fixture.out, at=fixture.window.start.replace(hour=9), status="服勤")]
                if marker == "in":
                    fixture.portal_io = [fixture.out]
                pending = civilpower.run_civilpower_task(fixture.request, self.store.tasks_dir,
                                                         driver=object(), verification_retry=True)
                self.assertEqual(pending.next_action, civilpower.CIVIL_VERIFY)
                fixture.io_save.assert_not_called()
                fixture.work_save.assert_not_called()

    def test_legacy_dependency_and_current_network_diagnostics(self):
        from ambulance_bot.site_diagnostics import merge_diagnostic_fields, CIVIL_DEPENDENCY
        legacy = merge_diagnostic_fields(dict(key=SITE, status=SITE + "_failed", detail=CIVIL_DEPENDENCY,
                                              failure_stage="登入內部入口網", exception_type="unknown"))
        self.assertEqual(legacy["failure_stage"], "第一站工作紀錄前置檢查")
        for code, retry in (("ERR_CONNECTION_RESET", True), ("ERR_CERT_DATE_INVALID", False)):
            info = civilpower._civilpower_failure_diagnostics("案件代入", civilpower.WebDriverException(code), {})
            self.assertEqual(info["next_action"] == civilpower.CIVIL_RETRY, retry)

    def test_legacy_schedule_cannot_be_claimed_directly(self):
        from ambulance_bot.task_store import WorkerClaimConflictError
        payload = self.finish(self.timeout())
        payload["worker_queue"].update(status="queued", civil_due="2000-01-01T00:00:00")
        self.store.save_payload(self.key, payload)
        with self.assertRaises(WorkerClaimConflictError):
            self.store.claim_task_for_worker(self.key, "pc")

    def test_manual_queue_keeps_uncertain_save_guard(self):
        result = SiteAutomationResult(SITE, "民力", SITE + "_waiting_confirmation",
                                      "儲存結果不明", next_action=civilpower.CIVIL_VERIFY)
        self.assertEqual(self.finish(result)["worker_queue"]["status"], "completed")
        self.assertIsNone(self.store.claim_next_for_worker("pc"))
        self.store.queue_for_worker(self.key, run_site_key=SITE)
        self.assertEqual(self.store.claim_next_for_worker("pc")["worker_queue"]["civil_verify"], "1")

    def test_browser_loss_does_not_rerun_volunteer_or_append(self):
        import threading
        task = dict(self.claim["task"], case_id="20261223000000001")
        previous = dict(task, volunteer_assist=False, volunteer_assist_member_name="")
        context = dict(previous_task=previous, current_task=task)
        payload = dict(task=task, site_statuses={"duty_work_log": dict(update_context=context)})
        for site in (SITE, "duty_work_log"):
            result = SiteAutomationResult(site, site, site + "_failed", "Message: invalid session id")
            runner = Mock(return_value=result)
            with patch.object(worker, "fetch_task_payload", return_value=payload), patch.object(worker, "post_status"):
                worker._run_worker_site_with_browser_recovery(
                    "nas", self.key, site, runner, payload, threading.Event())
            runner.assert_called_once()
