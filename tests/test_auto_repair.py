from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime
from hashlib import sha256
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
import tempfile
from threading import Thread
import unittest
from unittest.mock import patch
from uuid import uuid4

from werkzeug.serving import WSGIRequestHandler, make_server

import app as backend
from ambulance_bot import auto_repair
from ambulance_bot.auto_repair_runner import TestRunner
from ambulance_bot.auto_repair_worker import (
    BASELINE, CodexCli, RepairClient, RepairWorker, mx_sandbox, parse_codex_events,
)
from ambulance_bot.adapters import SITE_DEFINITIONS
from ambulance_bot.models import AmbulanceReturnRequest
from ambulance_bot.task_store import JsonTaskStore


BASE = "689f3f112cd6e993ada90dc8e4323a3b5fe3004a"
VERSION = "2026.12.02.0226"
SITE_KEYS = tuple(item.key for item in SITE_DEFINITIONS)


class AutoRepairApiTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.workspace = root / "repair-workspaces"
        self.store = JsonTaskStore(root / "tasks")
        self.enterContext(patch.multiple(backend, store=self.store, artifacts_dir=root))
        self.enterContext(patch.dict(os.environ, {
            "WORKER_TOKEN": "business-test",
            "AUTO_REPAIR_MODE": "synthetic",
            "AUTO_REPAIR_WORKER_TOKEN": "repair-test",
            "AUTO_REPAIR_RUNNER_KEY": "runner-test",
            "AUTO_REPAIR_BASE_SHA": BASE,
            "AUTO_REPAIR_PACKAGE_VERSION": VERSION,
            "PUBLIC_PC_REPORT_ENABLED": "false",
            "REMOTE_UPDATE_ADMIN_TOKEN": "admin-test",
        }))
        self.client = backend.app.test_client()

    def report(self, site, *, event_id=None, lab=True, code="pre_submit_query_not_ready",
               package_version=VERSION, authorized=True):
        task = self.store.create(AmbulanceReturnRequest(
            service_type="disaster" if site in ("duty_work_log", "vehicle_mileage") else "ems",
            task_id=uuid4().hex, created_at=datetime.fromisoformat("2026-12-06T10:00:00+08:00"), raw_text="",
            case_id="REPAIR-LAB-001" if lab else "CASE-001",
            case_address="SYNTHETIC-MUST-NOT-LEAK",
        ))
        self.store.queue_for_worker(task["task"]["task_id"])
        claimed = self.store.claim_next_for_worker("business-worker")
        task_id = claimed["task"]["task_id"]
        body = {
            "worker_id": "business-worker",
            "claim_id": claimed["worker_queue"]["claim_id"],
            "status_event_id": event_id or uuid4().hex,
            "site_key": site,
            "status": f"{site}_failed",
            "detail": "SYNTHETIC-MUST-NOT-LEAK",
            "package_version": package_version,
            "auto_repair_fixture": code,
        }
        url = f"/worker/tasks/{task_id}/status"
        headers = {"X-Worker-Token": "business-test"} if authorized else {}
        return self.client.post(url, headers=headers, json=body), url, headers, body

    def claim(self):
        return self.client.post("/api/auto-repair/claim",
                                headers={"X-Repair-Token": "repair-test"},
                                json={"worker_id": "repair-worker"})

    def test_only_accepted_lab_failures_enter_queue_and_status_is_deduplicated(self):
        response, url, headers, body = self.report("consumables")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(self.client.post(url, headers=headers, json=body).json["duplicate"])
        self.assertEqual(self.report("vehicle_mileage", lab=False)[0].status_code, 200)
        self.assertEqual(self.report("fuel_record", code="write_outcome_unknown")[0].status_code, 200)
        self.assertEqual(self.report("disinfection", package_version="unknown")[0].status_code, 200)
        self.assertEqual(self.report("duty_work_log", authorized=False)[0].status_code, 403)
        job = self.claim().json["job"]
        self.assertEqual(job["site"], "consumables")
        self.assertEqual(job["base_sha"], BASE)
        self.assertEqual(job["event_count"], 1)
        self.assertNotIn("SYNTHETIC-MUST-NOT-LEAK", str(job))
        self.assertIsNone(self.claim().json["job"])

    def test_distinct_business_events_count_once_per_failure_and_version(self):
        self.assertEqual(self.report("consumables")[0].status_code, 200)
        self.assertEqual(self.report("consumables")[0].status_code, 200)
        job = self.claim().json["job"]
        self.assertEqual(job["event_count"], 2)
        self.assertEqual(job["case_count"], 1)

    def test_separate_worker_credential_and_feature_default_off(self):
        self.assertEqual(self.client.post("/api/auto-repair/claim",
                                          headers={"X-Worker-Token": "business-test"}).status_code, 403)
        with patch.dict(os.environ, {"AUTO_REPAIR_MODE": ""}):
            self.assertEqual(self.report("consumables")[0].status_code, 200)
            self.assertEqual(self.claim().status_code, 404)

    def worker_status(self):
        response = self.client.get("/api/auto-repair/status", headers={"X-Repair-Admin-Token": "admin-test"})
        self.assertEqual(response.status_code, 200)
        return response.json

    def test_lease_recovery_stop_and_attempt_limit(self):
        self.report("consumables")
        now = [1_000_000.0]
        registry = auto_repair.RepairStore(
            backend.artifacts_dir / "auto_repair" / "jobs.sqlite3", clock=lambda: now[0]
        )
        first = registry.claim("worker")
        for attempt in range(1, 4):
            body = {"worker_id": "worker", "claim": first["claim"]}
            self.assertEqual(registry.update(first["id"], {**body, "action": "attempt"})["attempt"], attempt)
            now[0] += auto_repair.LEASE_SECONDS + 1
            next_job = registry.claim("worker")
            self.assertIsNone(registry.update(first["id"], {**body, "action": "heartbeat"}))
            if attempt == 3:
                self.assertIsNone(next_job)
            else:
                self.assertEqual(next_job["id"], first["id"])
                first = next_job
        self.assertEqual(registry.snapshot()["jobs"][0]["status"], "failed")
        self.report("fuel_record")
        job = registry.claim("worker")
        self.assertEqual(registry.decide(job["id"], "stop", None, "test-admin"), "stopped")
        self.assertIsNone(registry.update(job["id"], {
            "action": "heartbeat", "claim": job["claim"], "worker_id": "worker",
        }))

    def test_candidate_needs_independent_report_and_matching_human_approval(self):
        self.report("disinfection")
        job = self.claim().json["job"]
        claim = {"worker_id": "repair-worker", "claim": job["claim"]}
        endpoint = f"/api/auto-repair/tasks/{job['id']}"
        worker = {"X-Repair-Token": "repair-test"}
        admin = {"X-Repair-Admin-Token": "admin-test"}
        for action in [{"action": "attempt"}, {"action": "phase", "stage": "testing"},
                       {"action": "phase", "stage": "reviewing"}]:
            self.assertEqual(self.client.post(endpoint, headers=worker, json={**claim, **action}).status_code, 200)
        diff = "--- a/query.py\n+++ b/query.py\n+synthetic line\n"
        digest = sha256(diff.encode()).hexdigest()
        candidate = {**claim, "action": "candidate", "diff": diff, "repair_session": "repair",
                     "review_session": "review", "review": "clear", "tokens": 180}
        self.assertEqual(self.client.post(endpoint, headers=worker, json=candidate).status_code, 409)
        receipt = {"job": job["id"], "claim": job["claim"], "base_sha": BASE,
                   "candidate": digest, "checks": auto_repair.CHECKS}
        candidate.update(receipt=receipt, signature=auto_repair.report_signature("runner-test", receipt))
        repeated_review = {**candidate, "review_session": "repair"}
        self.assertEqual(self.client.post(endpoint, headers=worker, json=repeated_review).status_code, 409)
        self.assertEqual(self.client.post(endpoint, headers=worker, json=candidate).status_code, 200)
        self.assertEqual(self.worker_status()["jobs"][0]["status"], "pending_approval")
        form = self.client.get("/admin/auto-repair", auth=("nas-admin", "admin-test"))
        self.assertIn("核准此合成候選", form.text)
        self.assertEqual(self.client.post(f"/admin/auto-repair/tasks/{job['id']}/decision",
                                          auth=("nas-admin", "admin-test"),
                                          data={"action": "reject", "candidate": digest}).status_code, 403)
        self.assertEqual(self.client.post(f"{endpoint}/decision", headers=admin, json={
            "action": "approve", "candidate": "b" * 64,
        }).status_code, 409)
        for _ in range(2):
            self.assertEqual(self.client.post(f"{endpoint}/decision", headers=admin, json={
                "action": "approve", "candidate": digest,
            }).json["status"], "approved")
        audit = self.worker_status()["audit"]
        self.assertEqual(sum(row["action"] == "approved" for row in audit), 1)
        self.assertEqual(self.client.get("/admin/auto-repair").status_code, 401)
        dashboard = self.client.get("/admin/auto-repair", auth=("nas-admin", "admin-test"))
        self.assertEqual(dashboard.status_code, 200)
        self.assertIn(digest, dashboard.text)

    def test_all_six_sites_loop_over_http_with_one_failed_attempt(self):
        self._run_site_matrix(SITE_KEYS, FixtureCodex(), TestRunner(fixture_execute, "runner-test"))
        self.assertEqual(set(SITE_KEYS), set(auto_repair.SCENARIOS))
        jobs = self.worker_status()["jobs"]
        self.assertEqual({row["site"] for row in jobs}, set(SITE_KEYS))
        self.assertEqual(next(row["attempt"] for row in jobs if row["site"] == "consumables"), 2)

    @unittest.skipUnless(os.getenv("AUTO_REPAIR_E2E_LIVE_SITES"), "opt-in real Codex on Windows")
    def test_codex_cli_on_windows(self):
        executable = Path(shutil.which("codex") or "")
        version = os.environ["AUTO_REPAIR_E2E_CODEX_VERSION"]
        sites = tuple(os.environ["AUTO_REPAIR_E2E_LIVE_SITES"].split(","))
        self.assertTrue(set(sites) <= set(SITE_KEYS))
        runner = TestRunner(mx_sandbox(executable), "runner-test")
        runner.preflight(self.workspace)
        TestRunner(mx_sandbox(executable, write=True), "runner-test").preflight(self.workspace, writable=True)
        self._run_site_matrix(sites, CodexCli(executable, version), runner, progress=True)
        if report_path := os.getenv("AUTO_REPAIR_E2E_REPORT"):
            evidence = {
                "environment": "Windows loopback NAS with synthetic fixtures",
                "scope": "synthetic candidates only",
                "codex_cli": version,
                "base_sha": BASE,
                **self.worker_status(),
            }
            with Path(report_path).open("x", encoding="utf-8") as report:
                json.dump(evidence, report, ensure_ascii=False, indent=2)
                report.write("\n")


    def _run_site_matrix(self, sites, agent, runner, *, progress=False):
        for site in sites:
            self.assertEqual(self.report(site)[0].status_code, 200)
        with flask_server() as url:
            client = RepairClient(url, "repair-test", "windows-fixture")
            worker = RepairWorker(client, agent, runner, self.workspace, BASE, 120_000)
            for _ in sites:
                self.assertTrue(worker.run_once())
                jobs = self.worker_status()["jobs"]
                finished = [job for job in jobs if job["status"] != "queued"]
                if progress:
                    print("修復驗收", [(job["site"], job["status"], job["outcome"], job["tokens"])
                                       for job in finished], flush=True)
                self.assertTrue(all(job["status"] == "pending_approval" for job in finished), finished)
            self.assertFalse(worker.run_once())

        for job in self.worker_status()["jobs"]:
            self.assertEqual(job["status"], "pending_approval")
            self.assertNotEqual(job["repair_session"], job["review_session"])
            self.assertEqual(job["tests"], auto_repair.CHECKS)
            self.assertTrue(job["diff"].startswith("--- a/query.py"))
            self.assertNotIn("SYNTHETIC-MUST-NOT-LEAK", str(job))


class QuietHandler(WSGIRequestHandler):
    def log(self, *_args):
        pass


@contextmanager
def flask_server():
    server = make_server("127.0.0.1", 0, backend.app, threaded=True, request_handler=QuietHandler)
    thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


class FixtureCodex:
    def __init__(self):
        self.has_exercised_retry = False

    def turn(self, folder, prompt, *, review, timeout, heartbeat):
        if not review:
            if "site consumables." in prompt and not self.has_exercised_retry:
                # A real test failure, independent of the Agent's claimed success.
                candidate = BASELINE.replace("legacy-ready", "pending")
                self.has_exercised_retry = True
            else:
                candidate = BASELINE.replace(
                    '        and snapshot.get("state") == "legacy-ready"',
                    '        and snapshot.get("generation") == request["generation"]\n'
                    '        and snapshot.get("state") == "ready"',
                )
            (folder / "query.py").write_text(candidate, encoding="utf-8")
        messages = [
            {"type": "thread.started", "thread_id": uuid4().hex},
            {"type": "turn.started"},
            {"type": "item.completed", "item": {"type": "agent_message", "text": json.dumps({"verdict": "clear", "reason": "Verified synthetic behavior"})}},
            {"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 5}},
        ]
        return parse_codex_events("\n".join(map(json.dumps, messages)))


def fixture_execute(workspace, program, arguments, heartbeat):
    # Only fixed source from BASELINE/FixtureCodex reaches this deterministic test.
    result = subprocess.run([sys.executable, "-I", "-B", "-c", program, *arguments],
                            cwd=workspace, capture_output=True, text=True, timeout=5)
    return json.loads(result.stdout) if result.returncode == 0 else None


if __name__ == "__main__":
    unittest.main()
