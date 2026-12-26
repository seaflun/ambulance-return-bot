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
               package_version=VERSION, authorized=True, signals=None, saved=False, evidence=None, worker=None):
        worker = worker or os.getenv("SINPO_DRILL_INSTANCE", "business-worker")
        task = self.store.create(AmbulanceReturnRequest(
            service_type="disaster" if site in ("duty_work_log", "vehicle_mileage") else "ems",
            task_id=uuid4().hex, created_at=datetime.fromisoformat("2026-12-06T10:00:00+08:00"), raw_text="",
            case_id="REPAIR-LAB-001" if lab else "CASE-001",
            case_address="SYNTHETIC-MUST-NOT-LEAK",
        ))
        self.store.queue_for_worker(task["task"]["task_id"])
        claimed = self.store.claim_next_for_worker(worker)
        task_id = claimed["task"]["task_id"]
        body = {
            "worker_id": worker,
            "claim_id": claimed["worker_queue"]["claim_id"],
            "status_event_id": event_id or uuid4().hex,
            "site_key": site,
            "status": f"{site}_saved" if saved else f"{site}_failed",
            "detail": "SYNTHETIC-MUST-NOT-LEAK",
            "package_version": package_version,
            "auto_repair_fixture": code,
        }
        if signals:
            body["ppe_signals"] = signals
        if evidence:
            body.update(evidence)
        url = f"/worker/tasks/{task_id}/status"
        headers = {"X-Worker-Token": "business-test"} if authorized else {}
        return self.client.post(url, headers=headers, json=body), url, headers, body

    def claim(self):
        return self.client.post("/api/auto-repair/claim",
                                headers={"X-Repair-Token": "repair-test"},
                                json={"worker_id": "repair-worker"})

    def test_instance_monitor(self):
        root = backend.artifacts_dir
        pin = json.loads(Path(auto_repair.__file__).with_name("shadow-sites.json").read_bytes())["worker"]
        flow, key = auto_repair.QUERY_POINTS["worker"]
        version = pin["version"]
        packet = {"revision": pin["revision"], "generation": pin["generation"], "flow": flow,
                  "rows": {key: ["a"*64, "b"*64, 100]}}
        def send(worker, data):
            response, *_ = self.report(flow, saved=True, lab=False, code=None, package_version=version,
                                       worker=worker, evidence=data)
            self.assertEqual(response.status_code, 200)
            response.close()

        def state(worker):
            return auto_repair.return_monitor(root, worker, version)

        self.assertEqual(state("north")["state"], "no_task")
        send("north", {})
        send("south", {"site_shadow": packet | {"revision": "0"*64}})
        self.assertEqual(state("north")["state"], "missing")
        self.assertEqual(state("south")["state"], "rejected")
        for worker in ("north", "south", "north", "north"):
            send(worker, {"site_shadow": packet})
        self.assertEqual([state(w)["accepted"] for w in ("north", "south")], [3, 1])
        self.assertEqual(state("south")["state"], "received")
        self.assertEqual(auto_repair.return_monitor(root, "south", "old")["state"], "version")
        for worker in ("north", "south"):
            record = {"area": "worker", "version": version, "instance": auto_repair.instance_key(worker)}
            self.assertEqual(auto_repair.query_baseline_ready(root, record), worker == "north")
        hearts = {name: {"worker_id": name, "package_version": version,
                         "received_at": datetime.now().isoformat()} for name in ("north", "south")}
        with patch.object(backend, "_read_worker_heartbeats_unlocked", return_value=hearts):
            monitor = backend.worker_heartbeat_admin_view([])["observations"]
        self.assertEqual([(s["worker"], s["accepted"]) for s in monitor], [("north", 3), ("south", 1)])
        self.assertNotIn(b"north", (root / "auto_repair/shadow-sites.sqlite3").read_bytes())

    def test_drill_stops_before_candidate(self):
        from unittest.mock import Mock

        from ambulance_bot import auto_repair_worker as runner

        raw = runner._QUERY_EDITS["worker"][1].encode()
        for reason in ("not_reproduced", "test_failed", "review_failed", "expired"):
            ticks = [100]
            db = auto_repair.QueryDrillStore(backend.artifacts_dir / (reason + ".sqlite3"),
                                             clock=lambda ticks=ticks: ticks[0])
            row = {"area": "worker", "event": "a"*64, "version": VERSION, "source": sha256(raw).hexdigest(),
                       "received": 100}
            proof = {"event": row["event"], "version": VERSION, "revision": BASE, "area": "worker",
                         "source": row["source"], "phase": "query", "submitted": False, "reason": "selector",
                         "blocker": "", "matches": 1, "ready": True, "unique": True, "reproductions": 2, "baseline": True}
            self.assertEqual(db.qualify(row, proof, raw, BASE), "qualified")
            verifier = Mock()
            verifier.reproduce.return_value = reason != "not_reproduced"
            verifier.validate.return_value = ({}, "")
            if reason == "test_failed":
                verifier.validate.side_effect = runner.RepairError(reason)
            if reason == "expired":
                ticks[0] += 3601
            review = Mock(return_value=None)
            runner.run_query_drill(db, {"worker": (BASE, raw)}, verifier, review)
            job, = db.snapshot()["jobs"]
            self.assertEqual(job["status"], "failed")
            self.assertEqual(job["outcome"], "timed_out" if reason == "expired" else reason)
            self.assertIsNone(job["candidate"])
            self.assertEqual(review.called, reason == "review_failed")

    def test_disabled_and_broken_intake_preserve_ack(self):
        root = backend.artifacts_dir
        pins = json.loads(Path(auto_repair.__file__).with_name("shadow-pins.json").read_text("utf8"))
        ver, digest = pins["WORKER"].split(":")
        for mode in ("", "shadow", "synthetic", "intake"):
            os.environ["AUTO_REPAIR_MODE"] = mode
            with patch.object(auto_repair.IntakeStore, "record", side_effect=OSError) as record:
                response, *_ = self.report("vehicle_mileage", lab=False, code=None, package_version=ver,
                                           evidence={"ppe_source_sha": digest,
                                                         "ppe_signals": {"mileage_query": "unconfirmed"}})
                self.assertEqual(response.status_code, 200)
                response.close()
                self.assertEqual(record.called, mode == "intake")
        self.assertFalse(auto_repair.intake_store(root).path.exists())

    def test_query_baseline_requires_three_distinct_verified_units(self):
        root = backend.artifacts_dir
        pin = json.loads(Path(auto_repair.__file__).with_name("shadow-sites.json").read_text("utf8"))["desktop"]
        flow, point = auto_repair.QUERY_POINTS["desktop"]
        record = {"area": "desktop", "version": pin["version"]}
        packet = {"flow": flow, "generation": pin["generation"], "revision": pin["revision"],
                  "rows": {point: ["a" * 64, "b" * 64, 110]}}
        for n in (1, 1, 2, 3):
            self.assertFalse(auto_repair.query_baseline_ready(root, record))
            body = {"site_shadow": packet, "record_type": flow, "snapshot": {"app_version": pin["version"]},
                    "status": "completed", "event_id": uuid4().hex, "occurred_at": f"2026-12-0{n}T08:00:00"}
            auto_repair._site_batch(root, body, None)
        self.assertTrue(auto_repair.query_baseline_ready(root, record))
        self.assertFalse(auto_repair.query_baseline_ready(root, record | {"version": "new"}))
        self.assertFalse(auto_repair.query_baseline_ready(root, record | {"area": "worker"}))

    def test_query_model_guard(self):
        from unittest.mock import Mock

        from ambulance_bot import auto_repair_worker as runner

        budget = runner.ModelBudget(backend.artifacts_dir, 60000, 60000, 60000)
        ticket = budget.reserve("first", 40000, 0)
        self.assertFalse(budget.available(40000))
        budget.record(ticket, 12000, "round-one")
        self.assertTrue(budget.available(40000))
        with self.assertRaises(runner.RepairError):
            budget.reserve("second", 50000, 0)
        with self.assertRaises(runner.RepairError):
            budget.record(ticket, 100, "fake")
        client = Mock()
        client.turn.return_value = runner.CodexTurn("round-two", 4000, '{"handler":"SaveProc"}')
        model = runner.DrillModel(client, budget, self.workspace)
        with self.assertRaisesRegex(runner.RepairError, "candidate_rejected"):
            model.propose("worker", "job", lambda: None)
        self.assertTrue(client.turn.call_args.kwargs["review"])
        client.turn.return_value = runner.CodexTurn("round-three", 2000, '{"verdict":"changes_needed","reason":"stop"}')
        with self.assertRaisesRegex(runner.RepairError, "review_failed"):
            model.review("worker", "job", "a"*64, lambda: None)
        client.turn.side_effect = runner.RepairError("timed_out")
        with self.assertRaisesRegex(runner.RepairError, "timed_out"):
            model.propose("worker", "job", lambda: None)
        with self.assertRaisesRegex(runner.RepairError, "budget"):
            model.propose("worker", "job", lambda: None)
        self.assertEqual(client.turn.call_count, 3)

    def test_drill_policy(self):
        root = backend.artifacts_dir
        db = auto_repair.QueryDrillStore(root / "drill.sqlite3", clock=lambda: 100)
        record = {"area": "desktop", "version": VERSION, "event": "1"*64,
                      "source": sha256(b"source").hexdigest(), "received": 95}
        proof = {"area": "desktop", "event": record["event"], "version": VERSION, "revision": BASE,
                     "source": record["source"], "phase": "query", "submitted": False, "reason": "selector",
                     "blocker": "", "matches": 1, "ready": True, "unique": True, "reproductions": 2, "baseline": True}
        for changes in ({"submitted": None}, {"submitted": True}, {"submitted": 0}):
            self.assertEqual(db.qualify(record, proof | changes, b"source", BASE), "verify")
        for changes in ({"matches": True}, {"matches": 2}, {"version": "old"}, {"area": "worker"},
                        {"reason": "network"}, {"reason": "login"}, {"blocker": "captcha"},
                        {"ready": False}, {"unique": False}, {"baseline": False}, {"reproductions": 1},
                        {"phase": "save"}, {"event": "2"*64}, {"extra": "untrusted"}):
            self.assertEqual(db.qualify(record, proof | changes, b"source", BASE), "stop")
        self.assertEqual(db.qualify(record, proof, b"other", BASE), "stop")
        self.assertEqual(db.qualify(record | {"received": -3600}, proof, b"source", BASE), "stop")
        self.assertFalse(db.claim("test"))
        for key in ("1"*64, "1"*64, "2"*64):
            self.assertEqual(db.qualify(record | {"event": key}, proof | {"event": key}, b"source", BASE),
                             "qualified")
        job = db.claim("test")
        self.assertEqual(job["event_count"], 2)
        self.assertEqual(job["scenario"], "保養查詢按鈕")
        self.assertFalse(db.claim("test"))
        with self.assertRaises(auto_repair.RepairConflict):
            db.decide(job["id"], "approve", "0"*64, "test")

    @unittest.skipUnless(os.environ.get("SINPO_QUERY_DRILL") == "1", "offline release fixtures only")
    def test_query_drill(self):
        import zipfile

        from selenium import webdriver
        from selenium.webdriver.chrome.service import Service

        from ambulance_bot import auto_repair_worker as runner

        self.test_intake()
        root = backend.artifacts_dir
        out = Path(os.environ["SINPO_DRILL_OUTPUT"])
        out.mkdir(exist_ok=False)
        store = auto_repair.QueryDrillStore(root / "drill.sqlite3")
        packages = Path(os.environ["SINPO_DRILL_PACKAGES"])
        sources = {}
        # 1400 isolated candidate trees and independently verified ZIP checksums.
        for area, filename, revision, path, checksum in (
            ("desktop", "sinposmart-public-package.zip", "6893178c92bd64ed16d0a9fba3ec0f48c0b6b2c5",
             "daily_vehicle_legacy/automation/ppe_selenium_daily.py",
             "f3d925b46ced745f265cb7f03797463d523a63f01d300cb48d73aec8545ed3ff"),
            ("worker", "ambulance-return-public-package.zip", "1f46401dfc3296dfd8b588a84fc616686f8a0c03",
             "ambulance_bot/selenium_local.py",
             "68d67399eee159e6e623f3875ad3136fa63585df72bb988bf4f99e73c9eeb3d8"),
        ):
            package = packages / area / filename
            self.assertEqual(sha256(package.read_bytes()).hexdigest(), checksum)
            with zipfile.ZipFile(package) as z:
                sources[area] = revision, z.read("WinPython_公務電腦使用包/" + path)
        options = webdriver.ChromeOptions()
        for arg in ("--headless=new", "--disable-background-networking", "--disable-extensions",
                    "--host-resolver-rules=MAP * ~NOTFOUND", "--proxy-server=http://127.0.0.1:1",
                    "--no-first-run", "--disable-sync", "--user-data-dir=" + str(root / "browser")):
            options.add_argument(arg)
        driver = webdriver.Chrome(service=Service(os.environ["SINPO_DRILL_DRIVER"]), options=options)
        self.addCleanup(driver.quit)
        model = None
        if os.getenv("SINPO_DRILL_MODEL") == "1":
            client = runner.CodexCli(Path(shutil.which("codex.exe")), os.environ["SINPO_CODEX_VERSION"])
            budget = runner.ModelBudget(out.parent, 60000, 180000, 240000)
            model = runner.DrillModel(client, budget, root / "model")
        notices = {}
        inbox = auto_repair.intake_store(root)
        self.assertEqual({row["instance"] for row in inbox.pending() if row["area"] == "worker"},
                         {auto_repair.instance_key(os.getenv("SINPO_DRILL_INSTANCE", "business-worker"))})
        witness = uuid4().hex
        evidence = {}
        for row in inbox.pending():
            area = row["area"]
            proof = {k: row[k] for k in ("area", "event", "version", "instance", "source")}
            proof.update(observed=int(store.clock()), revision=sources[area][0], submitted=False,
                         reason="selector", phase="query", blocker="", ready=True, unique=True,
                         form="QueryForm", tag="button", label="搜尋", kind="button", direct=True,
                         handler="QueryData();" if area == "desktop" else "Query();")
            evidence[row["event"]] = {"proof": proof, "signature": auto_repair.report_signature(witness, proof)}
        def process():
            return runner.process_intake(inbox, store, sources, evidence, witness, driver, notices.setdefault, model=model)
        held = process()
        self.assertEqual(held, ["baseline_missing"] * 3)
        self.assertEqual(store.snapshot()["jobs"], [])
        pins = json.loads(Path(auto_repair.__file__).with_name("shadow-sites.json").read_text("utf8"))
        for area, (flow, point) in auto_repair.QUERY_POINTS.items():
            pin = pins[area]
            packet = {"flow": flow, "generation": pin["generation"], "revision": pin["revision"],
                      "rows": {point: ["a" * 64, "b" * 64, 110]}}
            for day in range(1, 4):
                body = {"site_shadow": packet, "record_type": flow, "snapshot": {"app_version": pin["version"]},
                        "status": "completed", "event_id": uuid4().hex, "occurred_at": f"2026-12-0{day}T08:00:00"}
                task = None
                if area == "worker":
                    task = {"task": {"task_id": uuid4().hex}}
                    body.update(worker_id=os.getenv("SINPO_DRILL_INSTANCE", "business-worker"),
                                claim_id="mock", site_key=flow, status=flow + "_saved",
                                package_version=pin["version"], status_event_id=uuid4().hex)
                auto_repair._site_batch(root, body, task)
        pending = evidence.copy()
        evidence.clear()
        self.assertEqual(process(), ["verify"] * 3)
        for key, item in pending.items():
            evidence[key] = item | {"signature": "0" * 64}
        self.assertEqual(process(), ["stop"] * 3)
        for key, item in pending.items():
            proof = item["proof"] | {"submitted": True}
            evidence[key] = {"proof": proof, "signature": auto_repair.report_signature(witness, proof)}
        self.assertEqual(process(), ["verify"] * 3)
        self.assertFalse(store.snapshot()["jobs"])
        evidence.update(pending)
        decisions = process()
        if model:
            (out / "reviews.json").write_text(json.dumps(model.reviews, ensure_ascii=False), encoding="utf8")
        summary = [{k: j[k] for k in ("site", "status", "outcome", "tokens", "candidate")}
                   for j in store.snapshot()["jobs"]]
        (out / "outcomes.json").write_text(json.dumps(summary), encoding="utf8")
        self.assertEqual(decisions, ["qualified"] * 3)
        self.assertEqual(process(), ["duplicate"] * 3)
        self.assertEqual(len(notices), 2)
        self.assertTrue(all(n["allowed_mentions"] == {"parse": []} and "待人工核准" in n["content"]
                            for n in notices.values()))
        (out / "notifications.json").write_text(json.dumps(list(notices.values()), ensure_ascii=False),
                                                 encoding="utf8")
        self.assertIsNone(runner.run_query_drill(store, sources, None, None))
        jobs = store.snapshot(include_diff=True)["jobs"]
        self.assertEqual({j["site"] for j in jobs}, {"desktop", "worker"})
        for job in jobs:
            area = job["site"]
            if model:
                self.assertGreater(job["tokens"], 0)
            self.assertNotEqual(job["repair_session"], job["review_session"])
            candidate, diff = runner.drill_patch(area, sources[area][1])
            self.assertFalse(runner.review_query(area, sources[area][1], candidate+b"\npass\n", diff, root))
            self.assertEqual(sha256(diff.encode()).hexdigest(), job["candidate"])
            # The outer archive has no installable public-package root or updater entry point.
            source_zip = next((packages / area).glob("*-public-package.zip"))
            target = "WinPython_公務電腦使用包/" + runner._QUERY_EDITS[area][0]
            archive_path = out / (area + "-simulation.zip")
            with zipfile.ZipFile(source_zip) as src, zipfile.ZipFile(archive_path, "x", zipfile.ZIP_DEFLATED) as dst:
                self.assertEqual(src.read(target), sources[area][1])
                dst.writestr("DRILL-ONLY.txt", "隔離演練，禁止發布或安裝。")
                for name in src.namelist():
                    dst.writestr("simulation/" + name, candidate if name == target else src.read(name))
            with zipfile.ZipFile(source_zip) as src, zipfile.ZipFile(archive_path) as check_zip:
                self.assertIsNone(check_zip.testzip())
                self.assertEqual(len(check_zip.namelist()), len(src.namelist()) + 1)
                changed = [name for name in src.namelist() if src.read(name) != check_zip.read("simulation/" + name)]
                self.assertEqual(changed, [target])
                packaged = check_zip.read("simulation/" + target)
                self.assertEqual(packaged, candidate)
                compile(packaged, target, "exec")
                runner.check_query(driver, area, packaged, "old", 1)
                runner.check_query(driver, area, packaged, "current", 1)
            (out / (area + ".sha256")).write_text(sha256(archive_path.read_bytes()).hexdigest(), encoding="ascii")
            (out / (area + ".diff")).write_text(diff, encoding="utf8")
            (out / (area + ".json")).write_text(json.dumps({
                "site": area, "decision": job["status"], "base": job["base_sha"],
                "digest": job["candidate"], "tests": job["tests"], "simulation": True,
                "message": "隔離修正通過，待人工核准，未發布。"}, ensure_ascii=False), encoding="utf8")

        # Real command entry, separate Chrome profile, copied databases and non-installable diffs.
        snapshot = root / "snapshot"
        (snapshot / "auto_repair").mkdir(parents=True)
        for name in ("intake.sqlite3", "shadow-sites.sqlite3"):
            shutil.copyfile(root / "auto_repair" / name, snapshot / "auto_repair" / name)
        for area, (_, raw) in sources.items():
            source = snapshot / area / runner._QUERY_EDITS[area][0]
            source.parent.mkdir(parents=True)
            source.write_bytes(raw)
        manifest = {"revisions": {area: pair[0] for area, pair in sources.items()}, "evidence": evidence}
        (snapshot / "proofs.json").write_text(json.dumps(manifest), encoding="utf8")
        command = [sys.executable, "-B", "-X", "utf8", "-m", "ambulance_bot.auto_repair_worker",
                   "--isolated-intake", "--snapshot", str(snapshot), "--work-root", str(out / "review"),
                   "--driver", os.environ["SINPO_DRILL_DRIVER"]]
        for decision in ("qualified", "duplicate"):
            result = subprocess.run(command, cwd=Path(runner.__file__).parents[1], timeout=100,
                                    env=dict(os.environ, AUTO_REPAIR_WITNESS_KEY=witness),
                                    capture_output=True, text=True, encoding="utf8")
            self.assertEqual(result.returncode, 0, result.stderr[-450:])
            summary = json.loads(result.stdout)
            self.assertEqual(summary["decisions"], [decision] * 3)
            self.assertEqual(len(summary["notifications"]), 2 if decision == "qualified" else 0)
        self.assertEqual(len(list((out / "review").glob("*.diff"))), 2)

    def test_intake(self):
        root = backend.artifacts_dir
        pins = json.loads(Path(auto_repair.__file__).with_name("shadow-pins.json").read_text("utf8"))
        ver, digest = pins["WORKER"].split(":")
        os.environ.update(AUTO_REPAIR_MODE="intake", CREDENTIAL_SYNC_TOKEN="sync-token")
        registry = auto_repair.intake_store(root)
        proof = {"ppe_source_sha": digest, "ppe_signals": {"mileage_query": "unconfirmed"}}
        for code in ("invalid_credentials", "oa_credentials_rejected"):
            response, *_ = self.report("vehicle_mileage", lab=False, package_version=ver,
                                       evidence=proof | {"error_code": code}, code=None)
            response.close()
        for lab, saved, version in [(True, False, ver), (False, True, ver), (False, False, "old")]:
            response, *_ = self.report("vehicle_mileage", lab=lab, saved=saved,
                                       package_version=version, evidence=proof, code=None)
            response.close()
        self.assertFalse(registry.pending())
        for i in range(2):
            response, *_ = self.report("vehicle_mileage", lab=False, package_version=ver,
                                       evidence=proof, code=None)
            self.assertEqual(response.status_code, 200)
            response.close()
        record = {"tool_name": "daily_vehicle", "app_version": pins["DESKTOP"].split(":")[0],
                      "ppe_signals": {"maintenance_query": "unconfirmed"},
                      "daily_vehicle_report": {"ppe_source_sha": pins["DESKTOP"].split(":")[1], "verified": False}}
        data = {"record_type": "tool_action_finished", "status": "failed", "event_id": uuid4().hex,
                    "occurred_at": "2026-12-25T10:00:00", "snapshot": record}
        blocked = [{"snapshot": record | {"error_code": "invalid_credentials"}},
                   {"error": "帳號或密碼錯誤，已停止登入。"},
                   {"status": "pending"}, {"status": "completed"}, {"test": True},
                   {"synthetic": True}, {"snapshot": record | {"tool_name": "other"}},
                   {"snapshot": record | {"ppe_signals": {"maintenance_save": "unconfirmed"}}},
                   {"snapshot": record | {"daily_vehicle_report": record["daily_vehicle_report"] |
                                           {"ppe_signals": {"maintenance_query": "inline"}}}}]
        for changes in blocked:
            response = self.client.post("/api/sinposmart/events", json=data | {"event_id": uuid4().hex} | changes,
                                        headers={"X-Credential-Sync-Token": "sync-token"})
            response.close()
        self.assertEqual(len(registry.pending()), 2)
        for _ in range(2):
            response = self.client.post("/api/sinposmart/events", json=data,
                                        headers={"X-Credential-Sync-Token": "sync-token"})
            self.assertEqual(response.status_code, 200)
            response.close()
        rows = registry.pending()
        self.assertEqual(sorted(x["area"] for x in rows), ["desktop", "worker", "worker"])
        self.assertEqual(self.claim().status_code, 404)
        self.assertFalse(registry.claim("any"))
        self.assertNotIn(b"SYNTHETIC-MUST-NOT-LEAK", registry.path.read_bytes())
        self.assertNotIn(data["event_id"].encode(), registry.path.read_bytes())

    def test_worker_handoff_isolates_generations_and_keeps_desktop(self):
        root = backend.artifacts_dir
        folder = root / "auto_repair"
        folder.mkdir(exist_ok=True)
        source = Path(auto_repair.__file__).with_name("shadow-sites.json")
        pins = json.loads(source.read_bytes())
        new = pins["worker"]
        previous = new.get("previous") or {**new, "version": "2001.01.01.0000", "generation": "prior-001"}
        new["previous"] = previous
        older = new.get("older") or {**previous, "version": "2000.06.01.0000", "generation": "older-001"}
        new["older"] = older
        (folder / source.name).write_text(json.dumps(pins), encoding="utf8")
        flow = "vehicle_mileage"
        key = next(iter(set(new["approved"][flow]) & set(previous["approved"][flow])))
        for policy, version in ((older, older["version"]), (new, older["version"]),
                                (previous, previous["version"]), (new, new["version"]),
                                (new, previous["version"]), (previous, new["version"]),
                                (new, "2000.01.01.0000")):
            packet = {"revision": policy["revision"], "generation": policy["generation"],
                      "flow": flow, "rows": {key: ["a" * 64, "b" * 64, 100]}}
            task = {"task": {"task_id": uuid4().hex}}
            data = {"claim_id": "accepted", "status": "vehicle_mileage_saved", "site_key": flow,
                    "package_version": version, "status_event_id": uuid4().hex, "site_shadow": packet}
            auto_repair._site_batch(root, data, task)
        rows = auto_repair.site_shadow_summary(root)
        self.assertEqual(len(rows), 3)
        self.assertTrue(all(r["samples"] == 1 for r in rows))
        self.assertFalse(auto_repair.store_at(root).snapshot()["jobs"])

    def test_shadow_previous_version_is_separate(self):
        root = backend.artifacts_dir
        old = "2026.12.24.2158"
        new = "2026.12.25.1341"
        pins = {"LOGIN": new+":"+"a"*64, "previous": {"LOGIN": old+":"+"b"*64}}
        for version, digest in ((old, "a"), (old, "b"), (new, "a"), (new, "b")):
            data = dict(event_id=uuid4().hex, record_type="login", status="ok",
                        occurred_at="2026-12-25T10:00:00",
                        snapshot=dict(app_version=version, ppe_source_sha=digest*64, ppe_signals={"login": "native"}))
            auto_repair._observe_shadow(root, data, None, pins, 0)
        self.assertEqual(sorted((r["version"],r["events"]) for r in auto_repair.shadow_summary(root)),
                         [(old,1),(new,1)])

    def test_shadow_dual(self):
        import sqlite3
        from contextlib import closing
        root = backend.artifacts_dir
        digest = "a"*64
        os.environ.update(AUTO_REPAIR_MODE="shadow", AUTO_REPAIR_SHADOW_WORKER=VERSION+":"+digest)
        for i in range(5):
            evidence = dict(ppe_source_sha=digest, ppe_signals={"mileage_query": "inline"},
                            shadow_shape={"mileage_query": ["b"*64, "malformed", "c"*64, "b"*64, "d"*64][i]})
            response, *_ = self.report("vehicle_mileage", lab=False, saved=i!=2, evidence=evidence)
            self.assertEqual(response.status_code, 200)
        with closing(sqlite3.connect(root/"auto_repair"/"shadow.sqlite3")) as db:
            rows = db.execute("SELECT shape,setup_us,open_us,init_us,prune_us,record_us FROM shadow_detail").fetchall()
            self.assertEqual(len(rows), 5)
            self.assertEqual(sorted(r[0] for r in rows if r[0]), ["b"*64,"b"*64,"d"*64])
            self.assertTrue(all(min(r[1:]) >= 0 for r in rows))

    def test_shadow_manifest_only_observes_after_close(self):
        root = backend.artifacts_dir
        pins = root / "auto_repair" / "shadow-pins.json"
        pins.parent.mkdir(exist_ok=True)
        digest = "a"*64
        pins.write_text(json.dumps({"LOGIN": VERSION+":"+digest}), encoding="utf8")
        os.environ.update(AUTO_REPAIR_MODE="", CREDENTIAL_SYNC_TOKEN="sync-token")
        data = dict(event_id=uuid4().hex, record_type="login", status="ok",
                    occurred_at="2026-12-24T08:00:00",
                    snapshot=dict(app_version=VERSION, ppe_source_sha=digest, ppe_signals={"login": "native"}))
        result = self.client.post("/api/sinposmart/events", json=data,
                                  headers={"X-Credential-Sync-Token": "sync-token"})
        self.assertEqual(result.status_code, 200)
        self.assertFalse(auto_repair.shadow_summary(root))
        result.close()
        self.assertEqual(auto_repair.shadow_summary(root)[0]["samples"], 1)
        self.assertFalse(auto_repair.enabled())

    def test_shadow_login_requires_verified_dates_and_pinned_source(self):
        root = backend.artifacts_dir
        digest = "a"*64
        os.environ.update(AUTO_REPAIR_MODE="shadow", AUTO_REPAIR_SHADOW_LOGIN=VERSION+":"+digest,
                          CREDENTIAL_SYNC_TOKEN="sync-token")
        for i, day in enumerate((1, 1, 1, 1, 2, 3, 4)):
            data = dict(event_id=uuid4().hex, record_type="login", status="ok", test=i == 0,
                        occurred_at=f"2026-12-{day:02d}T08:00:00",
                        snapshot=dict(app_version=VERSION, ppe_source_sha="f"*64 if i == 1 else digest,
                                      ppe_signals={"login": "native" if day == 4 else "scripted"}))
            response = self.client.post("/api/sinposmart/events", json=data,
                                        headers={"X-Credential-Sync-Token": "sync-token"})
            self.assertEqual(response.status_code, 200)
            if i == 3:
                self.assertEqual(auto_repair.shadow_summary(root)[0]["samples"], 1)
        row, = auto_repair.shadow_summary(root)
        self.assertEqual((row["events"], row["baseline"], row["changes"]), (5, "scripted", 1))
        self.assertEqual(self.claim().status_code, 404)

    def test_shadow_extra_sites_are_pinned_and_task_scoped(self):
        import worker
        from unittest.mock import Mock
        from ambulance_bot import selenium_local as local
        root = backend.artifacts_dir
        os.environ["AUTO_REPAIR_MODE"] = "shadow"
        def observe(payload, task):
            auto_repair.shadow_response(None, root, payload, worker_task=task)
        for site in ("duty_work_log", "fuel_record", "disinfection", "volunteer_assist", "consumables"):
            @local.observe_site_task(site)
            def capture():
                driver = Mock()
                driver.execute_script.return_value = "input"
                local.observe_control(driver, site)
                self.assertFalse(local.site_evidence("other"))
                with patch.object(worker, "worker_status_outbox"), (
                    patch.object(worker, "_enqueue_worker_status_with_retry")
                ) as enqueue, patch.object(worker, "_flush_status_outbox_locked"):
                    worker.post_status("offline", "task", site+"_saved", "local", site)
                return enqueue.call_args.args[1]["body"]
            payload = capture()
            self.assertFalse(local.site_evidence(site))
            self.assertEqual(payload["ppe_signals"], {site: "input"})
            task = {"task": {"task_id": "first"}}
            payload.update(site_key=site, status=site+"_saved", package_version=VERSION,
                           status_event_id=uuid4().hex, claim_id="claim")
            observe(payload, task)
            self.assertEqual(len(auto_repair.shadow_summary(root)), 0)
        os.environ["AUTO_REPAIR_SHADOW_CONSUMABLES"] = VERSION+":"+payload["ppe_source_sha"]
        for day, variant in enumerate(("input", "input", "input", "button", "select")):
            task["task"]["task_id"] = str(day)
            payload.update(status_event_id=uuid4().hex, ppe_signals={site: variant})
            if day == 4:
                payload["status"] = site+"_failed"
            observe(payload, task)
        row, = auto_repair.shadow_summary(root)
        self.assertEqual((row["baseline"], row["changes"], row["verify"]), ("input", 1, 1))

    def test_shadow_separates_baselines_and_disables_repairs(self):
        root = backend.artifacts_dir
        digest = "b"*64
        os.environ.update(AUTO_REPAIR_MODE="shadow", AUTO_REPAIR_SHADOW_DESKTOP=VERSION+":"+digest,
                          AUTO_REPAIR_SHADOW_WORKER=VERSION+":"+digest, CREDENTIAL_SYNC_TOKEN="sync-token")
        self.assertEqual(self.claim().status_code, 404)
        headers = {"X-Credential-Sync-Token": "sync-token"}
        def send(day, variant, verified=True, sha=digest):
            data = dict(event_id=uuid4().hex, record_type="tool_action_finished",
                        occurred_at=datetime.now().isoformat(), status="completed" if verified else "failed",
                        snapshot=dict(app_version=VERSION, tool_name="daily_vehicle",
                                      ppe_signals={"maintenance_query": variant},
                                      daily_vehicle_report=dict(target_date=day, ppe_source_sha=sha,
                                                                verified=verified)))
            self.assertEqual(self.client.post("/api/sinposmart/events", headers=headers, json=data).status_code, 200)
        send("2026-12-01", "inline", sha="f"*64)
        send("2026-12-01", "inline")
        send("2026-12-01", "inline")
        send("2026-12-02", "inline")
        self.assertEqual(auto_repair.shadow_summary(root)[0]["samples"], 2)
        send("2026-12-03", "inline")
        self.assertEqual(auto_repair.shadow_summary(root)[0]["last"], "seed")
        send("2026-12-04", "delegated")
        self.assertEqual(auto_repair.shadow_summary(root)[0]["last"], "change")
        send("2026-12-05", "inline", False)
        row = auto_repair.shadow_summary(root)[0]
        self.assertEqual((row["last"], row["baseline"]), ("verify", "inline"))
        self.assertFalse((root / "auto_repair" / "jobs.sqlite3").exists())

    def test_worker_shadow_receives_scoped_outbox_and_rejects_untrusted_events(self):
        import worker
        from ambulance_bot import selenium_local as runtime
        from unittest.mock import Mock
        button = Mock()
        button.parent.execute_script.return_value = "delegated"

        @runtime.observe_mileage_task
        def emit():
            runtime.observe_mileage_button(button)
            worker.post_status("offline", "task", "vehicle_mileage_saved", "local", "vehicle_mileage")

        with patch.object(worker, "worker_status_outbox"), patch.object(worker, "_enqueue_worker_status_with_retry") as enqueue, \
                patch.object(worker, "_flush_status_outbox_locked"):
            emit()
        payload = enqueue.call_args.args[1]["body"]
        button.click.assert_not_called()
        evidence = {k: payload[k] for k in ("ppe_signals", "ppe_source_sha", "detail")}
        os.environ.update(AUTO_REPAIR_MODE="shadow", AUTO_REPAIR_SHADOW_WORKER=VERSION+":"+payload["ppe_source_sha"])
        root = backend.artifacts_dir
        self.assertEqual(self.report("vehicle_mileage", lab=False, saved=True, authorized=False,
                                     evidence=evidence)[0].status_code, 403)
        self.assertFalse(auto_repair.shadow_summary(root))
        for _ in range(3):
            result, url, headers, body = self.report("vehicle_mileage", lab=False, saved=True, evidence=evidence)
            self.assertEqual(result.status_code, 200)
            self.client.post(url, headers=headers, json=body)
        row, = auto_repair.shadow_summary(root)
        self.assertEqual((row["samples"], row["baseline"], row["events"]), (3, "delegated", 3))
        self.assertNotIn("local", str(row))
        self.assertEqual(self.claim().status_code, 404)

    def test_shadow_ignores_conflicting_samples_and_survives_storage_failure(self):
        root = backend.artifacts_dir
        sha = "b"*64
        os.environ.update(AUTO_REPAIR_MODE="shadow", AUTO_REPAIR_SHADOW_WORKER=VERSION+":"+sha)
        for variant in ("inline", "delegated", "delegated", "delegated"):
            self.report("vehicle_mileage", saved=True, lab=False,
                        evidence={"ppe_source_sha": sha, "ppe_signals": {"mileage_query": variant}})
        row, = auto_repair.shadow_summary(root)
        self.assertIsNone(row["baseline"])
        self.assertEqual(row["conflicts"], 3)
        with patch.object(auto_repair, "_shadow_store", side_effect=OSError("blocked")):
            with self.assertLogs(auto_repair.__name__, level="WARNING"):
                result = self.report("vehicle_mileage", saved=True, lab=False,
                                     evidence={"ppe_source_sha": sha, "ppe_signals": {"mileage_query": "inline"}})
            self.assertEqual(result[0].status_code, 200)
        self.assertEqual(auto_repair.shadow_summary(root), [row])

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


class SiteObservationTests(__import__("unittest").TestCase):
    def test_button_observation_needs_independent_confirmation(self):
        import tempfile
        from ambulance_bot import auto_repair as repair

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            folder = root / "auto_repair"
            folder.mkdir()
            pin = dict(version="2026.12.26.1031", revision="a" * 64,
                       flows=["login"], points=["login.1"])
            (folder / "shadow-sites.json").write_text(json.dumps({"desktop": pin}))
            def observe(i, signal, day=None, status="ok", digest="b"):
                values = [digest * 64, "c" * 64] + ([signal] if signal else []) + [30]
                packet = dict(flow="login", revision=pin["revision"], rows={"login.1": values})
                body = dict(snapshot={"app_version": pin["version"]}, status=status,
                            event_id=str(i), occurred_at=f"2026-12-{day or i:02}",
                            record_type="login", site_shadow=packet)
                repair._site_batch(root, body, None)
                return repair.site_shadow_summary(root)
            self.assertFalse(observe(1, "not_allowed"))
            for i in range(2, 5):
                observe(i, None)
            for i, signal, expected in ((5, "busy", "temporary"), (6, "busy", "temporary"),
                    (7, "blocked", "pending_blocked"), (8, None, "stable"),
                    (9, "covered", "pending_covered"), (10, "covered", "confirmed_covered"),
                    (11, "target", "pending_target"), (12, "target", "confirmed_target")):
                row, = observe(i, signal)
                self.assertEqual(row["last"], expected)
                if i == 9:
                    self.assertEqual(observe(99, signal, day=i)[0]["last"], expected)
            self.assertEqual(observe(13, "target", digest="e")[0]["last"], "pending_target")
            self.assertEqual(observe(14, "blocked", status="failed")[0]["last"], "verify")
            self.assertEqual(observe(15, "blocked")[0]["last"], "pending_blocked")

    def test_site_shadow_requires_independent_units_and_trusted_pins(self):
        import json
        import tempfile
        from pathlib import Path
        from ambulance_bot import auto_repair as repair

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            folder = root / "auto_repair"
            folder.mkdir()
            pin = dict(version="2026.12.25.1341", revision="a" * 64,
                       flows=["login"], points=["login.1"])
            info = dict(revision=pin["revision"], flow="login",
                        rows={"login.1": ["b" * 64, "c" * 64, 30]})
            body = dict(snapshot={"app_version": pin["version"]}, status="ok",
                        event_id="first", occurred_at="2026-12-01", record_type="login",
                        site_shadow=info)
            repair._site_batch(root, body, None)
            self.assertFalse(repair.site_shadow_summary(root))
            (folder / "shadow-sites.json").write_text(json.dumps({"desktop": pin}))
            for i, day in enumerate((1, 1, 2, 3, 4)):
                body.update(event_id=str(i), occurred_at=f"2026-12-{day:02}")
                repair._site_batch(root, body, None)
            row, = repair.site_shadow_summary(root)
            self.assertEqual((row["events"], row["samples"], row["last"]), (4, 3, "stable"))
            self.assertEqual(row["baseline_state"], "ready")
            # A new server-approved generation never inherits old samples.
            field = dict(pin, realm="field", generation="20261225-01",
                         approved={"login": ["login.1"]})
            (folder / "shadow-sites.json").write_text(json.dumps({"desktop": field}))
            body.update(event_id="new", occurred_at="2026-12-05")
            repair._site_batch(root, body, None)
            self.assertEqual(len(repair.site_shadow_summary(root)), 1)
            info["generation"] = field["generation"]
            repair._site_batch(root, body, None)
            rows = repair.site_shadow_summary(root)
            self.assertEqual({r["baseline_state"] for r in rows}, {"ready", "learning"})
            self.assertEqual(sum(r["samples"] for r in rows), 4)
            (folder / "shadow-sites.json").write_text(json.dumps({"desktop": pin}))
            info.pop("generation")
            info["rows"]["login.1"][0] = "d" * 64
            body.update(event_id="next", occurred_at="2026-12-05")
            repair._site_batch(root, body, None)
            self.assertIn("control", [r["last"] for r in repair.site_shadow_summary(root)])
            body.update(event_id="rejected", occurred_at="2026-12-06")
            info["revision"] = "e" * 64
            repair._site_batch(root, body, None)
            self.assertEqual(sum(r["events"] for r in repair.site_shadow_summary(root)), 6)

    def test_packaged_entrypoint_and_deferred_delivery(self):
        import tempfile
        from pathlib import Path
        from unittest.mock import Mock, patch
        from ambulance_bot import site_observation as site

        pin = dict(revision="a" * 64, points=["form.read.1"], realm="field",
                   generation="sample-1234", version="2026.12.25.1711")
        sampler = site.Sampler(pin)
        driver = Mock()
        driver.execute_script.return_value = ["kind", "structure"]

        @site.observed("query")
        def read_page():
            site.probe(driver, "form.read.1")
            return True

        with tempfile.TemporaryDirectory() as tmp, patch.object(site, "installed", return_value=sampler):
            with patch.object(site, "_queue_path", return_value=Path(tmp) / "test.db"):
                self.assertTrue(read_page())
                data = site.outgoing({"event_id": "next"})
                self.assertEqual(data["site_reports"][0]["packet"]["flow"], "query")
                self.assertEqual(data["site_reports"][0]["result"], "ok")
                self.assertNotIn("structure", str(data))
                site.acknowledge(data)
                self.assertNotIn("site_reports", site.outgoing({}))

    def test_rotating_thread_handoff_and_slow_probe(self):
        from ambulance_bot import site_observation as site
        from concurrent.futures import ThreadPoolExecutor
        from unittest.mock import Mock

        keys = ["form." + str(i) for i in range(20)]
        sampler = site.Sampler({"revision": "a" * 64, "points": keys})
        driver = Mock()
        driver.execute_script.return_value = ["input", "form"]
        seen = set()

        def collect():
            for key in keys:
                site.probe(driver, key)

        with ThreadPoolExecutor(max_workers=1) as pool:
            for i in range(3):
                ticks = iter(i * 61 + n // 2 for n in range(100))
                with sampler.run("login", clock=lambda: next(ticks)):
                    bound = site.bind(collect)
                    pool.submit(bound).result()
                    payload = {}
                    site.attach(payload)
                    seen.update(payload["site_shadow"]["rows"])
                count = driver.execute_script.call_count
                pool.submit(bound).result()
                pool.submit(collect).result()
                self.assertEqual(driver.execute_script.call_count, count)
        self.assertEqual(seen, set(keys))

    def test_shadow_sampling_is_bounded_and_context_local(self):
        from ambulance_bot import site_observation as site
        from unittest.mock import Mock

        driver = Mock()
        driver.execute_script.return_value = ["button", "form"]
        points = ["login." + str(i) for i in range(12)]
        sampler = site.Sampler({"revision": "a" * 64, "points": points})
        times = iter(i // 2 for i in range(200))
        payload = {}
        with sampler.run("login", clock=lambda: next(times)):
            for key in points:
                site.probe(driver, key)
            site.attach(payload)
        self.assertEqual(driver.execute_script.call_count, 8)
        self.assertEqual(len(payload["site_shadow"]["rows"]), 8)
        other = {}
        site.attach(other)
        self.assertEqual(other, {})
        with sampler.run("login", clock=lambda: 0):
            for key in points:
                site.probe(driver, key)
        self.assertEqual(driver.execute_script.call_count, 9)

    def test_isolation_and_consensus(self):
        from ambulance_bot import site_observation as site
        from unittest.mock import Mock

        driver = Mock()
        driver.execute_script.return_value = ["input", "form"]
        site.probe(driver, "login")
        driver.execute_script.assert_not_called()
        book = site.Book()
        for unit in ("a", "a", "b", "c", "d"):
            with book.session(unit):
                site.probe(driver, "login")
                site.probe(driver, "login")
        self.assertEqual(book.results[-1][-1], "stable")
        self.assertEqual(len(book.results), 4)
        for index, (signals, expected) in enumerate((
            (["button", "form"], "control"),
            (["input", "table"], "layout"),
            (["button", "table"], "both"),
            (None, "unknown"),
        )):
            driver.execute_script.return_value = signals
            with book.session(str(index)):
                site.probe(driver, "login")
            self.assertEqual(book.results[-1][-1], expected)
        driver.execute_script.side_effect = RuntimeError("private")
        with book.session("failed"):
            site.probe(driver, "login")
        self.assertEqual(book.results[-1][-1], "unknown")
        self.assertNotIn("private", repr(book.results))

    def test_conflicting_units_cannot_teach_the_detector(self):
        from ambulance_bot import site_observation as site

        book = site.Book()
        for unit, shape in enumerate(("a", "b", "a", "a")):
            with book.session(str(unit)):
                site.record("form", ["input", shape])
        self.assertEqual(book.results[-1][-1], "conflict")

    def test_scopes_and_failed_inputs(self):
        from ambulance_bot import site_observation as site

        book = site.Book()
        with self.assertRaises(ValueError):
            with book.session(""):
                pass
        with self.assertRaises(RuntimeError):
            with book.session("one"):
                site.record("login", ["a", ""])
                raise RuntimeError()
        site.record("disabled", ["input", "form"])
        self.assertEqual(book.results, [("login", (), "unknown")])


if __name__ == "__main__":
    unittest.main()
