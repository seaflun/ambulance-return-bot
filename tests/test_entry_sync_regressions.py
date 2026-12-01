import json
import os
import tempfile
import threading
import unittest
from contextlib import ExitStack
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import app as app_module
import worker as worker_module
from ambulance_bot.models import AmbulanceReturnRequest
from ambulance_bot.record_folders import RecordFolderError, confirmed_record_folders, ensure_ems_record_folders
from ambulance_bot.task_store import JsonTaskStore, WorkerClaimConflictError
from tests import test_web_app as web_fixtures


class SharedMileageTests(unittest.TestCase):
    def setUp(self):
        self.fixture = web_fixtures.WebAppTests(methodName="runTest")
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)

    def report(self, task_id, time, mileage):
        task = AmbulanceReturnRequest(task_id=task_id, created_at=datetime(2026, 10, 19, 19),
                                      raw_text="", vehicle="新坡95", case_date="2026/10/19",
                                      case_time=time, mileage=mileage).to_dict()
        return {"task_id": task_id, "task": task, "created_at": "2026-10-19T19:00:00",
                "site_statuses": {"vehicle_mileage": {"status": "vehicle_mileage_saved"}}}

    def write_reports(self, reports):
        app_module.write_json_atomic(app_module.public_pc_report_file(), {"tasks": reports})

    def test_first_nas_entry_includes_today_local_reports_and_preserves_earlier_case_reference(self):
        self.write_reports([self.report("later", "1758", "4886"), self.report("early", "0748", "4800")])
        path = app_module.public_pc_report_file()
        before = path.read_bytes()
        self.assertEqual("4886", app_module.last_vehicle_mileages()["新坡95"])
        self.assertEqual("4800", app_module.last_vehicle_mileages(before=datetime(2026, 10, 19, 12))["新坡95"])
        with app_module.app.test_request_context():
            history = app_module.vehicle_mileage_hint_history()["新坡95"]
        self.assertIn({"time": "202610190748", "mileage": "4800"}, history)
        self.assertEqual(before, path.read_bytes(), "Mileage reads must not prune or rewrite reports")

    def test_live_endpoint_observes_other_browser_new_case_without_exposing_case_data(self):
        for port in ("8080", "8091"):
            isolated_store = JsonTaskStore(Path(self.fixture.tmp.name) / port)
            with self.subTest(port=port), mock.patch.dict(os.environ, {"TASK_ENTRY_PORT": "8091"}), mock.patch.object(
                app_module, "store", isolated_store
            ):
                options = {"headers": {"Host": "nas.test:" + port}, "environ_overrides": {"SERVER_PORT": port}}
                self.write_reports([self.report("local", "1758", "4886")])
                first = self.fixture.client.get("/api/vehicle-mileages", **options)
                self.assertEqual(200, first.status_code)
                self.assertIn("no-store", first.headers["Cache-Control"])
                self.assertEqual("4886", first.json["mileages"]["新坡95"])
                isolated_store.create(AmbulanceReturnRequest.from_dict(self.report("nas", "2127", "4919")["task"]))
                isolated_store.update_site_result("nas", app_module.SiteAutomationResult(
                    "vehicle_mileage", "里程", "vehicle_mileage_saved", "里程已回查確認"))
                current = self.fixture.client.get("/api/vehicle-mileages", **options)
                self.assertEqual("4919", current.json["mileages"]["新坡95"])
                self.assertEqual("202610192127", current.json["times"]["新坡95"])
                self.assertEqual({"mileages", "times", "history"}, set(current.json))
                self.assertNotIn("task_id", json.dumps(current.json))

    def test_current_nas_task_wins_over_stale_report_with_same_task_id(self):
        self.write_reports([self.report("same", "1758", "4886")])
        self.fixture.store.create(AmbulanceReturnRequest.from_dict(self.report("same", "1758", "4890")["task"]))
        self.fixture.store.update_site_result("same", app_module.SiteAutomationResult(
            "vehicle_mileage", "里程", "vehicle_mileage_saved", "里程已回查確認"))
        self.assertEqual("4890", app_module.last_vehicle_mileages()["新坡95"])

    def test_mileage_polling_never_cleans_up_or_quarantines_task_files(self):
        path = self.fixture.store.tasks_dir / "isolated-malformed.json"
        path.write_text("{", encoding="utf-8")
        with mock.patch.object(self.fixture.store, "cleanup") as cleanup, mock.patch.object(
            self.fixture.store, "_read_payload_or_quarantine", side_effect=AssertionError("polling must only read")
        ) as quarantine:
            response = self.fixture.client.get("/api/vehicle-mileages")
        self.assertEqual(200, response.status_code)
        cleanup.assert_not_called()
        quarantine.assert_not_called()
        self.assertEqual("{", path.read_text(encoding="utf-8"))


class QueuedRecordFolderTests(unittest.TestCase):
    def request(self, task_id="isolated-queued-folders", *, service="ems"):
        return AmbulanceReturnRequest(
            task_id=task_id, created_at=datetime.now(), raw_text="", service_type=service,
            case_date="2026/10/19", case_time="2127", vehicle="新坡95", driver="甲", mileage="4919",
            case_address="測試路1號", summary_type="火災", case_reason="一般(集合)住宅",
            recorder_category="轄內A3", firecam_people=["甲"] if service == "disaster" else [],
        )

    def nas_environment(self, root):
        paths = {"EMS_RECORD_ROOT": root / "records",
                 "DISASTER_RECORD_ROOT": root / "disaster", "FIRECAM_RECORD_ROOT": root / "firecam"}
        for path in paths.values():
            path.mkdir(exist_ok=True)
        return mock.patch.dict(os.environ, {
            "NAS_RECORD_FOLDERS_ENABLED": "true", **{key: str(path) for key, path in paths.items()},
        })

    def run_queue(self, folder_root, *, service="ems", two_vehicles=False, nas=True, dispatch="queue"):
        request = self.request(service=service)
        store = JsonTaskStore(folder_root / "tasks",
                              prepare_worker_folders=app_module.prepare_nas_worker_folders if nas else None)
        if two_vehicles:
            request = AmbulanceReturnRequest.from_dict({**request.to_dict(), "two_vehicle": True, "vehicle_entries": [
                {"vehicle": "新坡95", "driver": "甲", "mileage": "4919"},
                {"vehicle": "新坡92", "driver": "乙", "mileage": "26020"}]})
        store.create(request, auto_start_mode="worker_queue" if dispatch == "scheduled" else "")
        calls = []

        def run_site(site_key, status):
            def run(*args, **kwargs):
                calls.append(site_key)
                return SimpleNamespace(ok=True, status=status, detail="isolated result")
            return run

        def post(_server, task_id, status, detail, **kwargs):
            store.set_overall_status(task_id, status, detail)

        with self.nas_environment(folder_root):
            if dispatch == "manual":
                payload = store.claim_task_for_worker(request.task_id, "isolated-worker")
            else:
                if dispatch == "scheduled":
                    waiting = store.get(request.task_id)
                    waiting["auto_start"]["due_at"] = "2000-01-01T00:00:00"
                    store.save_payload(request.task_id, waiting)
                    queued = store.queue_due_auto_start(request.task_id)
                else:
                    queued = store.queue_for_worker(request.task_id)
                if nas:
                    self.assertEqual("nas", queued["worker_queue"]["record_folders_source"])
                    self.assertTrue(confirmed_record_folders(queued))
                payload = store.claim_next_for_worker("isolated-worker")
            self.assertIsNotNone(payload)
            if nas:
                self.assertEqual("nas", payload["worker_queue"]["record_folders_source"])
                self.assertTrue(confirmed_record_folders(payload))

        with ExitStack() as stack:
            stack.enter_context(mock.patch.object(worker_module, "fetch_task_payload", side_effect=lambda *args: store.get(request.task_id)))
            stack.enter_context(mock.patch.object(worker_module, "post_status", side_effect=post))
            stack.enter_context(mock.patch.object(worker_module, "maximize_worker_site_windows"))
            stack.enter_context(mock.patch.object(worker_module, "print_worker_completion_if_reached"))
            folders = stack.enter_context(mock.patch.object(worker_module, "ensure_ems_record_folders", create=True,
                                                           side_effect=AssertionError("Worker must not create folders")))
            for name, site_key, status in [
                ("run_task", "duty_work_log", "duty_work_log_saved"),
                ("run_vehicle_task", "vehicle_mileage", "vehicle_mileage_saved"),
                ("run_consumables_worker_task", "consumables", "consumables_saved"),
                ("run_disinfection_worker_task", "disinfection", "disinfection_saved"),
            ]:
                stack.enter_context(mock.patch.object(worker_module, name, side_effect=run_site(site_key, status)))
            result = worker_module._run_all_sites_task_impl("http://isolated", "isolated-worker", request.to_dict(),
                                                           folder_root, cancellation_event=threading.Event())
        return result, calls, store.get(request.task_id), folders.call_count

    def test_queued_ems_creates_and_reports_folders_and_reuses_existing_ones(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for attempt in range(2):
                result, calls, payload, count = self.run_queue(root)
                self.assertEqual(0, count)
                self.assertEqual(4, len(calls))
                self.assertIsNotNone(result)
                self.assertEqual([str(root / "records/2026/10月/10192127-95").replace("\\", "/")],
                                 confirmed_record_folders(payload))
                self.assertTrue(all((root / "records/2026/10月/10192127-95" / child).is_dir() for child in ("1", "2", "車")))

    def test_worker_without_nas_confirmation_stops_before_official_sites(self):
        for service in ("ems", "disaster"):
            with self.subTest(service=service), tempfile.TemporaryDirectory() as tmp:
                result, calls, payload, count = self.run_queue(Path(tmp), service=service, nas=False)
                self.assertEqual(0, count)
                self.assertEqual([], calls)
                self.assertIn("NAS 尚未確認", result.detail)
                self.assertEqual([], confirmed_record_folders(payload))
                self.assertNotEqual("desktop_fast_completed", payload["overall_status"])

    def test_nas_folder_failure_records_no_claim_and_preserves_following_tasks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = JsonTaskStore(root / "tasks", prepare_worker_folders=app_module.prepare_nas_worker_folders)
            ems = self.request("missing-ems-mount")
            disaster = self.request("eligible-disaster", service="disaster")
            with self.nas_environment(root):
                with mock.patch.dict(os.environ, {"NAS_RECORD_FOLDERS_ENABLED": ""}):
                    for request in (ems, disaster):
                        store.create(request)
                        store.queue_for_worker(request.task_id)
                with mock.patch.dict(os.environ, {"EMS_RECORD_ROOT": str(root / "missing")}):
                    result = store.claim_next_for_worker("isolated-worker")
                    failed = store.get(ems.task_id)
                    with self.assertRaises(WorkerClaimConflictError) as error:
                        store.queue_for_worker(ems.task_id)
                self.assertEqual(disaster.task_id, result["task"]["task_id"])
                self.assertFalse(failed["worker_queue"]["claim_id"])
                self.assertEqual("completed", failed["worker_queue"]["status"])
                self.assertEqual("record_folders_failed", failed["events"][-1]["status"])
                self.assertEqual("record_folders_failed", error.exception.code)
                self.assertFalse((root / "missing").exists())
                self.assertEqual([], confirmed_record_folders(failed))

    def test_entry_http_dispatches_only_after_nas_has_created_media_folders(self):
        fixture = web_fixtures.WebAppTests(methodName="runTest")
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        root = Path(fixture.tmp.name)
        worker_host = "http://nas.test:8080"
        entry_host = "http://nas.test:8091"
        request = self.request()
        store = JsonTaskStore(root / "ready-tasks", prepare_worker_folders=app_module.prepare_nas_worker_folders)
        with self.nas_environment(root), mock.patch.object(app_module, "store", store), mock.patch.dict(
            os.environ, {"TASK_ENTRY_PORT": "8091", "WORKER_TOKEN": "fixture-worker"}
        ):
            store.create(request)
            response = fixture.client.post(
                f"/tasks/{request.task_id}/run", base_url=entry_host, environ_overrides={"SERVER_PORT": "8091"}
            )
            self.assertEqual(302, response.status_code)
            self.assertTrue((root / "records/2026/10月/10192127-95/車").is_dir())
            self.assertEqual(403, fixture.client.get("/worker/next-task", base_url=worker_host).status_code)
            with app_module._public_pc_report_lock:
                app_module._upsert_worker_heartbeat_unlocked({
                    "worker_id": "isolated", "package_version": "2026.12.01.0030",
                }, datetime.now())
            response = fixture.client.get(
                "/worker/next-task?worker_id=isolated", base_url=worker_host,
                headers={"X-Worker-Token": "fixture-worker"},
            )
        self.assertEqual(200, response.status_code)
        queue = response.json["payload"]["worker_queue"]
        self.assertEqual(("claimed", "nas"), (queue["status"], queue["record_folders_source"]))
        self.assertEqual(queue["claim_id"], queue["record_folders_claim_id"])

    def test_nas_leaves_task_queued_when_legacy_or_unidentified_workers_request_it(self):
        fixture = web_fixtures.WebAppTests(methodName="runTest")
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        root = Path(fixture.tmp.name)
        store = JsonTaskStore(root / "ready-tasks", prepare_worker_folders=app_module.prepare_nas_worker_folders)
        request = self.request()
        headers = {"X-Worker-Token": "fixture-worker"}
        claim_url = f"/worker/tasks/{request.task_id}/claim"
        with self.nas_environment(root), mock.patch.object(app_module, "store", store), mock.patch.dict(
            os.environ, {"WORKER_TOKEN": "fixture-worker"},
        ):
            store.create(request)
            store.queue_for_worker(request.task_id)
            queued = store.path_for(request.task_id).read_bytes()
            with app_module._public_pc_report_lock:
                app_module._upsert_worker_heartbeat_unlocked({
                    "worker_id": "backup", "package_version": "2026.11.30.1332",
                }, datetime.now())
                app_module._upsert_worker_heartbeat_unlocked({
                    "worker_id": "stale", "package_version": "2026.12.01.0030",
                }, datetime.now() - timedelta(minutes=2))
            for worker_id in ("backup", "unknown", "stale"):
                with self.subTest(worker_id=worker_id):
                    response = fixture.client.get(f"/worker/next-task?worker_id={worker_id}", headers=headers)
                    self.assertEqual({"ok": True, "task": None}, response.json)
                    response = fixture.client.post(claim_url, headers=headers, json={"worker_id": worker_id})
                    self.assertEqual(409, response.status_code)
                    self.assertEqual("worker_update_required", response.json["error"])
                    self.assertEqual(queued, store.path_for(request.task_id).read_bytes())
            next_task = fixture.client.get(
                "/worker/next-task?worker_id=new-worker&package_version=2026.11.30.2032", headers=headers,
            )
            self.assertEqual(200, next_task.status_code)
            first_claim = next_task.json["payload"]["worker_queue"]["claim_id"]
            response = fixture.client.post(claim_url, headers=headers, json={
                "worker_id": "new-worker", "package_version": "2026.11.30.2032",
            })
            self.assertEqual(200, response.status_code)
            queue = response.json["worker_queue"]
            self.assertEqual("new-worker", queue["worker_id"])
            self.assertEqual("1", queue["claim_attempt"])
            self.assertEqual(first_claim, queue["claim_id"])
            self.assertEqual(queue["claim_id"], queue["record_folders_claim_id"])

    def test_nas_primary_policy_blocks_even_an_updated_backup_before_claim(self):
        fixture = web_fixtures.WebAppTests(methodName="runTest")
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        root = Path(fixture.tmp.name)
        store = JsonTaskStore(root / "primary-tasks", prepare_worker_folders=app_module.prepare_nas_worker_folders)
        request = self.request()
        headers = {"X-Worker-Token": "fixture-worker"}
        version = "2026.12.01.0030"
        with self.nas_environment(root), mock.patch.object(app_module, "store", store), mock.patch.dict(
            os.environ, {"WORKER_TOKEN": "fixture-worker"},
        ):
            settings = app_module.artifacts_dir / "settings"
            settings.mkdir(parents=True, exist_ok=True)
            policy = settings / "worker_task_dispatch.json"
            policy.write_text('{"primary_worker_id":"primary"}', encoding="utf-8")
            self.assertEqual({"mode": "primary_only", "primary_worker_id": "primary"},
                             fixture.client.get("/status").json["task_dispatch"])
            store.create(request)
            store.queue_for_worker(request.task_id)
            original = store.path_for(request.task_id).read_bytes()
            claim_url = f"/worker/tasks/{request.task_id}/claim"
            blocked = fixture.client.get(f"/worker/next-task?worker_id=backup&package_version={version}", headers=headers)
            self.assertEqual({"ok": True, "task": None}, blocked.json)
            direct = fixture.client.post(claim_url, headers=headers, json={
                "worker_id": "backup", "package_version": version,
            })
            self.assertEqual(409, direct.status_code)
            self.assertEqual("worker_not_primary", direct.json["error"])
            policy.write_text("{}", encoding="utf-8")
            self.assertEqual("blocked", fixture.client.get("/status").json["task_dispatch"]["mode"])
            malformed = fixture.client.get(f"/worker/next-task?worker_id=primary&package_version={version}", headers=headers)
            self.assertIsNone(malformed.json["task"])
            self.assertEqual(original, store.path_for(request.task_id).read_bytes())
            policy.write_text('{"primary_worker_id":"primary"}', encoding="utf-8")
            allowed = fixture.client.get(f"/worker/next-task?worker_id=primary&package_version={version}", headers=headers)
            queue = allowed.json["payload"]["worker_queue"]
            self.assertEqual("primary", queue["worker_id"])
            self.assertEqual("1", queue["claim_attempt"])

    def test_due_ems_and_manual_disaster_are_prepared_before_claim(self):
        for service, dispatch in (("ems", "scheduled"), ("disaster", "manual")):
            with self.subTest(service=service, dispatch=dispatch), tempfile.TemporaryDirectory() as tmp:
                _, calls, _, count = self.run_queue(Path(tmp), service=service, dispatch=dispatch)
                self.assertEqual(0, count)
                self.assertCountEqual(["duty_work_log", "vehicle_mileage"] if service == "disaster" else
                                      ["duty_work_log", "vehicle_mileage", "consumables", "disinfection"], calls)

    def test_two_vehicle_queue_creates_both_original_folder_names_and_children(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, calls, _, count = self.run_queue(root, two_vehicles=True)
            self.assertEqual(0, count)
            self.assertEqual(4, len(calls))
            for vehicle in ("95", "92"):
                self.assertTrue(all((root / f"records/2026/10月/10192127-{vehicle}" / child).is_dir()
                                    for child in ("1", "2", "車")))

    def test_folder_creation_is_not_success_until_each_child_directory_is_verified(self):
        request = AmbulanceReturnRequest(task_id="isolated-verify", created_at=datetime(2026, 10, 19), raw_text="",
                                         case_date="2026/10/19", case_time="2127", vehicle="新坡95")
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(Path, "mkdir"):
            with self.assertRaises(RecordFolderError):
                ensure_ems_record_folders(request, Path(tmp) / "never-created")

    def test_disaster_folders_remain_owned_by_nas(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, calls, payload, count = self.run_queue(root, service="disaster")
            self.assertEqual(0, count)
            self.assertCountEqual(["duty_work_log", "vehicle_mileage"], calls)
            folders = confirmed_record_folders(payload)
            self.assertEqual(2, len(folders))
            self.assertTrue(all(Path(path).is_dir() for path in folders))
            self.assertTrue(any(Path(path).is_relative_to(root / "disaster") for path in folders))
            self.assertTrue(any(Path(path).is_relative_to(root / "firecam") for path in folders))


if __name__ == "__main__":
    unittest.main()
