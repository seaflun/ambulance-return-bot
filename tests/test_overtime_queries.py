"""Isolated SQLite transaction and month polling regression tests."""

import contextlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock


class OvertimeConcurrencyTests(unittest.TestCase):
    def test_overtime_simultaneous_readers_keep_results_and_expire_jobs_once(self):
        from concurrent.futures import ThreadPoolExecutor
        from flask import Flask
        from ambulance_bot import overtime_web as web
        import inspect
        import threading
        import time

        with tempfile.TemporaryDirectory() as folder:
            app = Flask("concurrent-read", static_folder=None)
            web.install_overtime(app, lambda: Path(folder), lambda: None, lambda: False)
            transaction = inspect.getclosurevars(app.view_functions["overtime_month"]).nonlocals["transaction"]
            now = int(time.time())
            with transaction() as db:
                db.execute("INSERT INTO months(month, job, state, updated) VALUES('115-12', 'job', 'running', ?)", (now,))
                db.execute("CREATE TABLE transitions (previous TEXT)")
                db.execute("CREATE TRIGGER record_expiry AFTER UPDATE ON months WHEN NEW.state='failed' "
                           "BEGIN INSERT INTO transitions VALUES(OLD.state); END")

            def reader(at, barrier):
                with transaction(read_at=at) as db:
                    state = db.execute("SELECT state FROM months WHERE month='115-12'").fetchone()[0]
                    if barrier:
                        barrier.wait(timeout=5)
                    return state

            with ThreadPoolExecutor(max_workers=4) as pool:
                overlap = threading.Barrier(4)
                reads = [pool.submit(reader, now, overlap) for _ in range(4)]
                self.assertEqual([future.result() for future in reads], ["running"] * 4)
                expired = [pool.submit(reader, now + 86400, None) for _ in range(4)]
                self.assertEqual([future.result() for future in expired], ["failed"] * 4)
            with transaction() as db:
                self.assertEqual([row[0] for row in db.execute("SELECT previous FROM transitions")], ["running"])
                self.assertEqual(db.execute("PRAGMA quick_check").fetchone()[0], "ok")


class OvertimeQueryTests(unittest.TestCase):
    def setUp(self):
        from flask import Flask
        from ambulance_bot import overtime_web as web
        import inspect
        import sqlite3
        from contextlib import nullcontext

        self.web = web
        self.folder = self.enterContext(tempfile.TemporaryDirectory())
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        app = Flask("overtime-test", static_folder=None)
        web.install_overtime(app, lambda: Path(self.folder), lambda: None, lambda: False)
        self.enterContext(mock.patch.object(web, "closing", nullcontext))
        self.enterContext(mock.patch.object(web, "sqlite3", wraps=sqlite3))
        web.sqlite3.Row = sqlite3.Row
        web.sqlite3.connect.return_value = self.db
        self.enterContext(app.test_request_context("/admin/overtime/month", method="POST"))
        actions = inspect.getclosurevars(app.view_functions["overtime_month"]).nonlocals
        self.transaction = actions["transaction"]
        self.read_month = actions["read_month"]
        with self.transaction():
            pass
        self.statements = []
        self.db.set_trace_callback(self.statements.append)

    def test_overtime_schema_warm_read_and_overdue_jobs(self):
        with self.transaction(read_at=2000) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM months").fetchone()[0], 0)
        self.assertNotIn("BEGIN IMMEDIATE", self.statements)
        self.assertFalse(any(s.startswith("CREATE TABLE") for s in self.statements))
        with self.transaction() as db:
            db.execute("INSERT INTO months(month,state,updated,lease) VALUES('115-12','running',700,'busy')")
        self.statements.clear()
        with self.transaction(read_at=2000) as db:
            row = db.execute("SELECT state,lease FROM months").fetchone()
            self.assertEqual(tuple(row), ("failed", ""))
        self.assertIn("BEGIN IMMEDIATE", self.statements)

    def test_overtime_schema_handles_a_different_partial_database(self):
        import sqlite3

        with contextlib.closing(sqlite3.connect(":memory:")) as other:
            other.execute("CREATE TABLE local_note (title TEXT)")
            self.web._ensure_schema(other)
            self.assertEqual(other.execute(self.web._SCHEMA_CHECK).fetchone()[0], 24)
            self.assertEqual(other.execute("SELECT COUNT(*) FROM local_note").fetchone()[0], 0)

    def test_overtime_batch_travel_preserves_individual_reviews(self):
        people = [dict(name="甲", personId=str(i), top=["休14","公4"], lower=["公14","公"],
                       details={}, public_leave={}, notices={"1":[]}) for i in range(30)]
        with mock.patch("ambulance_bot.overtime_attendance.travel_status", return_value="manual"):
            self.web.travel_review(self.db, "115-12", {"people":people}, {"index":7,"day":1,"confirm":True})
            self.statements.clear()
            self.web.travel_review(self.db, "115-12", {"people":people})
            self.assertEqual(sum("FROM travel_review" in stmt for stmt in self.statements), 1)
            self.assertEqual([p["personId"] for p in people if p["travel"]["1"] == "confirmed"], ["7"])
            people[7]["top"][0] = "休2"
            self.web.travel_review(self.db, "115-12", {"people":people})
            self.assertEqual(people[7]["travel"]["1"], "manual")

    def test_overtime_progress_reuses_only_unchanged_inputs(self):
        person = dict.fromkeys("plan stats approvals moves warnings workdays rest_total pending summary gaps capacity notes".split(), [])
        person.update(name="甲", role="隊員", number="2", personId="a"*32, top=["○"]*31,
                      lower=[""]*31, reports=[""]*3, details={})
        result = dict(month="115-12", people=[person], queried="test", rule={})
        row = dict(month="115-12", state="running", job="task", stamp=2, updated=3, info="", result=json.dumps(result))

        def poll(tag="", now=1797480000):
            return self.read_month(self.db, "115-12", row, now, known=tag).get_json()

        with mock.patch.object(self.web, "_enrich_month_result", wraps=self.web._enrich_month_result) as build:
            first = poll()
            tag = first["reportTag"]
            self.db.execute("INSERT INTO query_progress VALUES ('115-12','task',1,2,'reading',3,10,'2')")
            self.assertEqual(poll(tag)["progress"]["count"], 3)
            self.assertTrue(poll(tag)["progressOnly"])
            self.assertEqual(build.call_count, 1)
            self.db.execute("INSERT INTO hour_limits VALUES ('115', '{\"publicMin\":9}')")
            changed = poll(tag)
            self.assertEqual(changed["limits"]["publicMin"], 9)
            tag = changed["reportTag"]
            for query in (
                "INSERT INTO travel_review VALUES('115-12','2','甲',1,'sample')",
                "INSERT INTO public_reasons VALUES('115-11','甲','2',1,'note')",
                "INSERT INTO rest_reasons VALUES('115-12','甲','2',1,'note')",
                "INSERT INTO months(month,result) VALUES('116-01','{}')",
                "INSERT INTO rest_corrections(month,person,name,day,job,mode,confirmed,original,target) "
                "VALUES('115-12','else','乙',1,'a','x',1,'{}','{}')",
            ):
                count = build.call_count
                self.db.execute(query)
                tag = poll(tag)["reportTag"]
                self.assertEqual(build.call_count, count+1)
            for name in ("signed_hours.json", "office_calendar.json"):
                count = build.call_count
                (Path(self.folder)/"overtime"/name).write_text("{}", encoding="utf-8")
                tag = poll(tag)["reportTag"]
                self.assertEqual(build.call_count, count+1)
            count = build.call_count
            poll(tag, now=1801000000)
            self.assertEqual(build.call_count, count+1)
            row["state"] = "done"
            self.assertIn("result", poll(tag))

    def test_overtime_only_reports_progress_for_unchanged_active_month(self):
        row = dict(month="115-12", state="running", job="task", stamp=2, updated=3, info="同一次查詢", result="")
        def read(tag=None):
            return self.read_month(self.db, "115-12", row, 5, known=tag).get_json()
        self.assertNotIn("reportTag", read())
        first = read("")
        self.assertIn("result", first)
        small = read(first["reportTag"])
        self.assertTrue(small["progressOnly"])
        self.assertNotIn("result", small)
        row["info"] = "進度以外的內容已變更"
        self.assertIn("result", read(first["reportTag"]))
        row["info"] = "invalid-escape-\ud800"
        self.assertIn("result", read(first["reportTag"]))
        row["job"] = "new-job"
        self.assertIn("result", read(first["reportTag"]))
        row["state"] = "failed"
        self.assertIn("result", read(first["reportTag"]))
