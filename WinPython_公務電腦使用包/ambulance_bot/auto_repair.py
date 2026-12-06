from __future__ import annotations

from contextlib import contextmanager
from hashlib import sha256
import hmac
import json
import os
from pathlib import Path
import re
import sqlite3
import time
from uuid import uuid4

from flask import Blueprint, abort, jsonify, make_response, redirect, render_template, request, url_for

from .adapters import SITE_DEFINITION_BY_KEY


LEASE_SECONDS = 60
JOB_SECONDS = 1800
COOLDOWN_SECONDS = 86400
MAX_ATTEMPTS = 3
MAX_DIFF_BYTES = 48_000
FAILURE_CODE = "pre_submit_query_not_ready"
STAGES = ("reproducing", "repairing", "testing", "reviewing")
CHECKS = {
    "baseline": "expected_failure",
    "regression": "passed",
    "unit": "passed",
    "mock_site": "passed",
    "end_to_end": "passed",
}
ID = re.compile(r"[a-zA-Z0-9_-]{1,80}")
DIGEST = re.compile(r"[a-f0-9]{64}")
SCENARIOS = {
    "duty_work_log": "查詢既有工作紀錄",
    "vehicle_mileage": "查詢用車紀錄",
    "fuel_record": "查詢油卡",
    "consumables": "送出前重新查詢",
    "disinfection": "查詢消毒紀錄",
    "volunteer_assist": "查詢既有民力紀錄",
}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS repair_jobs (
    id TEXT PRIMARY KEY, site TEXT NOT NULL, version TEXT NOT NULL, base_sha TEXT NOT NULL,
    fingerprint TEXT NOT NULL, error_code TEXT NOT NULL,
    status TEXT NOT NULL, stage TEXT NOT NULL DEFAULT '', attempt INTEGER NOT NULL DEFAULT 0,
    created REAL NOT NULL, updated REAL NOT NULL, deadline REAL,
    worker_id TEXT, claim TEXT, lease_until REAL, candidate TEXT, diff TEXT,
    tests TEXT, repair_session TEXT, review_session TEXT, tokens INTEGER,
    outcome TEXT NOT NULL DEFAULT '', approved_by TEXT
);
CREATE INDEX IF NOT EXISTS repair_fingerprint ON repair_jobs(fingerprint, base_sha, created);
CREATE TABLE IF NOT EXISTS repair_events (
    event_key TEXT PRIMARY KEY, case_key TEXT NOT NULL, job_id TEXT NOT NULL,
    received REAL NOT NULL, FOREIGN KEY(job_id) REFERENCES repair_jobs(id)
);
CREATE TABLE IF NOT EXISTS repair_audit (
    seq INTEGER PRIMARY KEY, job_id TEXT NOT NULL, action TEXT NOT NULL,
    actor TEXT NOT NULL, received REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS repair_worker (
    id INTEGER PRIMARY KEY CHECK (id = 1), worker_id TEXT NOT NULL, seen REAL NOT NULL
);
"""


class RepairConflict(ValueError):
    pass


def enabled() -> bool:
    return os.getenv("AUTO_REPAIR_MODE") == "synthetic"


def report_signature(key: str, receipt: dict) -> str:
    data = json.dumps(receipt, sort_keys=True, separators=(",", ":")).encode()
    return hmac.new(key.encode(), data, sha256).hexdigest()


def projected_failure(payload: dict, status: dict) -> tuple[str, str, str, str, str] | None:
    """Build identifiers and a fixed scenario from an accepted lab status."""
    task = payload.get("task") or {}
    site = status.get("site_key")
    event_id = status.get("status_event_id")
    version = os.getenv("AUTO_REPAIR_PACKAGE_VERSION", "")
    base_sha = os.getenv("AUTO_REPAIR_BASE_SHA", "")
    if (
        not enabled()
        or not str(task.get("case_id", "")).startswith("REPAIR-LAB-")
        or not isinstance(site, str) or site not in SCENARIOS
        or status.get("status") != f"{site}_failed"
        or (payload.get("site_statuses", {}).get(site) or {}).get("status") != status.get("status")
        or status.get("auto_repair_fixture") != FAILURE_CODE
        or not isinstance(event_id, str) or not ID.fullmatch(event_id)
        or event_id not in (payload.get("recent_status_event_ids") or ())
        or not version or status.get("package_version") != version
        or not re.fullmatch(r"[a-f0-9]{40}", base_sha)
    ):
        return None
    case_key = hmac.new(os.getenv("AUTO_REPAIR_WORKER_TOKEN", "").encode(),
                       str(task["case_id"]).encode(), sha256).hexdigest()
    event_key = sha256(f'{task["task_id"]}/{event_id}'.encode()).hexdigest()
    fingerprint = sha256(f"{site}/{SCENARIOS[site]}/{FAILURE_CODE}".encode()).hexdigest()
    return event_key, case_key, site, fingerprint, base_sha


class RepairStore:
    def __init__(self, path: Path, *, clock=time.time):
        self.path = path
        self.clock = clock

    @contextmanager
    def _transaction(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.path, timeout=5)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("PRAGMA foreign_keys = ON")
            connection.executescript(_SCHEMA)
            connection.execute("BEGIN IMMEDIATE")
            with connection:
                yield connection
        finally:
            connection.close()

    @staticmethod
    def _audit(connection, job, action, actor, now):
        connection.execute(
            "INSERT INTO repair_audit(job_id, action, actor, received) VALUES (?, ?, ?, ?)",
            (job, action, actor, now),
        )

    def ingest(self, failure, version: str):
        event_key, case_key, site, fingerprint, base_sha = failure
        with self._transaction() as db:
            now = self.clock()
            if db.execute("SELECT 1 FROM repair_events WHERE event_key = ?", (event_key,)).fetchone():
                return
            job = db.execute(
                """SELECT id FROM repair_jobs WHERE fingerprint = ? AND base_sha = ?
                   AND (status IN ('queued','running','pending_approval','approved')
                        OR updated > ? OR attempt >= ?)
                   ORDER BY created DESC LIMIT 1""",
                (fingerprint, base_sha, now - COOLDOWN_SECONDS, MAX_ATTEMPTS),
            ).fetchone()
            job_id = job["id"] if job else uuid4().hex
            if job is None:
                db.execute(
                    """INSERT INTO repair_jobs(id, site, version, base_sha, fingerprint, error_code, status, created, updated)
                       VALUES (?, ?, ?, ?, ?, ?, 'queued', ?, ?)""",
                    (job_id, site, version, base_sha, fingerprint, FAILURE_CODE, now, now),
                )
            db.execute("INSERT INTO repair_events VALUES (?, ?, ?, ?)", (event_key, case_key, job_id, now))
            self._audit(db, job_id, "observed" if job else "queued", "nas", now)

    def _expire(self, db, now):
        for job in db.execute(
            """SELECT id, status, attempt, deadline FROM repair_jobs
               WHERE status IN ('queued','running') AND (deadline <= ? OR lease_until <= ?)""",
            (now, now),
        ).fetchall():
            recoverable = job["deadline"] > now and job["attempt"] < MAX_ATTEMPTS
            status = "queued" if recoverable else "failed"
            db.execute(
                """UPDATE repair_jobs SET status = ?, outcome = 'lease_expired', updated = ?,
                   worker_id = NULL, claim = NULL, lease_until = NULL, stage = '' WHERE id = ?""",
                (status, now, job["id"]),
            )
            self._audit(db, job["id"], "lease_expired" if recoverable else "timed_out", "nas", now)

    @staticmethod
    def _see_worker(db, worker_id, now):
        db.execute("INSERT OR REPLACE INTO repair_worker VALUES (1, ?, ?)", (worker_id, now))

    def claim(self, worker_id: str):
        with self._transaction() as db:
            now = self.clock()
            self._expire(db, now)
            self._see_worker(db, worker_id, now)
            if db.execute("SELECT 1 FROM repair_jobs WHERE status = 'running'").fetchone():
                return None
            row = db.execute("SELECT * FROM repair_jobs WHERE status = 'queued' ORDER BY created, id LIMIT 1").fetchone()
            if not row:
                return None
            claim = uuid4().hex
            deadline = row["deadline"] or now + JOB_SECONDS
            db.execute(
                """UPDATE repair_jobs SET status = 'running', stage = 'reproducing', worker_id = ?, claim = ?,
                   deadline = ?, lease_until = ?, updated = ?, outcome = '' WHERE id = ?""",
                (worker_id, claim, deadline, now + LEASE_SECONDS, now, row["id"]),
            )
            self._audit(db, row["id"], "claimed", worker_id, now)
            count, cases = db.execute(
                "SELECT COUNT(*), COUNT(DISTINCT case_key) FROM repair_events WHERE job_id = ?", (row["id"],)
            ).fetchone()
            return {
                **{key: row[key] for key in ("id", "site", "version", "base_sha", "fingerprint", "error_code", "attempt", "tokens")},
                "claim": claim, "deadline": deadline, "event_count": count, "case_count": cases, "scenario": SCENARIOS[row["site"]],
            }

    def update(self, job_id: str, body: dict):
        action = body.get("action")
        with self._transaction() as db:
            now = self.clock()
            self._expire(db, now)
            job = db.execute("SELECT * FROM repair_jobs WHERE id = ?", (job_id,)).fetchone()
            if not job or job["status"] != "running" or (
                job["worker_id"], job["claim"]
            ) != (body.get("worker_id"), body.get("claim")):
                return None
            attempt, stage, status = job["attempt"], job["stage"], "running"
            values = {}
            if action == "attempt":
                if attempt >= MAX_ATTEMPTS or stage not in {"reproducing", "testing"}:
                    raise RepairConflict("attempt_not_allowed")
                attempt += 1
                stage = "repairing"
            elif action == "phase":
                expected = {"repairing": "testing", "testing": "reviewing"}.get(stage)
                if body.get("stage") != expected or not expected:
                    raise RepairConflict("invalid_phase")
                stage = expected
            elif action == "usage":
                tokens = body.get("tokens")
                if type(tokens) is not int or not (job["tokens"] or 0) <= tokens <= 2**53:
                    raise RepairConflict("invalid_usage")
                values["tokens"] = tokens
            elif action == "failed":
                reason = body.get("reason")
                if reason not in ("not_reproduced", "test_failed", "review_failed", "budget",
                                  "timed_out", "runner_error", "codex_error", "candidate_rejected"):
                    raise RepairConflict("invalid_failure")
                values["outcome"] = reason
                status = "failed"
            elif action == "candidate":
                if stage != "reviewing":
                    raise RepairConflict("review_required")
                values = self._candidate(job, body)
                status = "pending_approval"
            elif action != "heartbeat":
                raise RepairConflict("invalid_action")
            values.update(status=status, stage=stage, attempt=attempt, updated=now,
                          lease_until=now + LEASE_SECONDS if status == "running" else None)
            db.execute(
                f"UPDATE repair_jobs SET {', '.join(f'{name} = ?' for name in values)} WHERE id = ?",
                (*values.values(), job_id),
            )
            self._see_worker(db, job["worker_id"], now)
            if action not in ("heartbeat", "usage"):
                self._audit(db, job_id, stage if action in ("phase", "attempt") else status, job["worker_id"], now)
            return {"status": status, "attempt": attempt}

    @staticmethod
    def _candidate(job, body):
        diff, receipt = body.get("diff"), body.get("receipt")
        key = os.getenv("AUTO_REPAIR_RUNNER_KEY", "")
        signature = body.get("signature")
        if not key or not isinstance(diff, str) or not diff or len(diff.encode()) > MAX_DIFF_BYTES:
            raise RepairConflict("invalid_diff")
        digest = sha256(diff.encode()).hexdigest()
        expected = {"job": job["id"], "claim": job["claim"], "base_sha": job["base_sha"],
                    "candidate": digest, "checks": CHECKS}
        if receipt != expected or not isinstance(signature, str) or not hmac.compare_digest(
            signature, report_signature(key, expected)
        ):
            raise RepairConflict("independent_tests_required")
        repair_session, review_session = body.get("repair_session"), body.get("review_session")
        if (
            not all(isinstance(item, str) and ID.fullmatch(item) for item in (repair_session, review_session))
            or repair_session == review_session or body.get("review") != "clear"
        ):
            raise RepairConflict("independent_review_required")
        tokens = body.get("tokens")
        if tokens is not None and (type(tokens) is not int or not 0 <= tokens <= 2**53):
            raise RepairConflict("invalid_usage")
        return dict(candidate=digest, diff=diff, tests=json.dumps(receipt["checks"]),
                    repair_session=repair_session, review_session=review_session, tokens=tokens)

    def decide(self, job_id, action, candidate, actor):
        with self._transaction() as db:
            now = self.clock()
            self._expire(db, now)
            job = db.execute("SELECT * FROM repair_jobs WHERE id = ?", (job_id,)).fetchone()
            if not job:
                raise RepairConflict("job_not_found")
            if action == "stop" and job["status"] in ("queued", "running"):
                status = "stopped"
            elif action in ("approve", "reject") and (
                job["status"] == "pending_approval" and isinstance(candidate, str) and DIGEST.fullmatch(candidate)
                and hmac.compare_digest(candidate, job["candidate"])
            ):
                status = {"approve": "approved", "reject": "rejected"}[action]
            elif (
                action == "approve" and job["status"] == "approved" and candidate == job["candidate"]
                and actor == job["approved_by"]
            ):
                return "approved"
            else:
                raise RepairConflict("decision_not_allowed")
            db.execute(
                "UPDATE repair_jobs SET status = ?, updated = ?, lease_until = NULL, approved_by = ? WHERE id = ?",
                (status, now, actor if status == "approved" else None, job_id),
            )
            self._audit(db, job_id, status, actor, now)
            return status

    def snapshot(self, *, include_diff=False):
        with self._transaction() as db:
            now = self.clock()
            self._expire(db, now)
            worker = db.execute("SELECT worker_id, seen FROM repair_worker WHERE id = 1").fetchone()
            columns = """id, site, version, status, stage, attempt, candidate, tests, tokens,
                         outcome, created, updated, base_sha, fingerprint, error_code, repair_session,
                         review_session, approved_by"""
            if include_diff:
                columns += ", diff"
            jobs = [dict(row) for row in db.execute(f"SELECT {columns} FROM repair_jobs ORDER BY created DESC LIMIT 50")]
            for job in jobs:
                job["site_name"] = SITE_DEFINITION_BY_KEY[job["site"]].name
                job["scenario"] = SCENARIOS[job["site"]]
                job["tests"] = json.loads(job["tests"]) if job["tests"] else None
                job["elapsed_seconds"] = int(max(0, job["updated"] - job["created"]))
            audit = [dict(row) for row in db.execute(
                "SELECT * FROM repair_audit ORDER BY seq DESC LIMIT 150"
            )]
            return {"worker_online": bool(worker and now - worker["seen"] <= LEASE_SECONDS),
                    "jobs": jobs, "audit": audit}


def store_at(artifacts_dir: Path) -> RepairStore:
    return RepairStore(artifacts_dir / "auto_repair" / "jobs.sqlite3")


def create_blueprint(get_store, get_admin_token):
    bp = Blueprint("auto_repair", __name__)

    def require(token, header):
        if not enabled():
            abort(404)
        supplied = request.headers.get(header, "")
        if not token or not hmac.compare_digest(supplied.encode(), token.encode()):
            abort(403)

    def worker():
        token = os.getenv("AUTO_REPAIR_WORKER_TOKEN", "")
        if token == os.getenv("WORKER_TOKEN", ""):
            token = ""
        require(token, "X-Repair-Token")

    def admin():
        require(get_admin_token(), "X-Repair-Admin-Token")

    def body():
        if not request.content_length or request.content_length > 150_000:
            abort(413)
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            abort(400)
        return data

    @bp.errorhandler(RepairConflict)
    def conflict(error):
        return jsonify(error=str(error)), 409

    @bp.errorhandler(sqlite3.Error)
    def storage_unavailable(_error):
        return jsonify(error="repair_storage_unavailable"), 503

    @bp.post("/api/auto-repair/claim")
    def claim():
        worker()
        worker_id = body().get("worker_id")
        if not isinstance(worker_id, str) or not ID.fullmatch(worker_id):
            abort(400)
        return jsonify(job=get_store().claim(worker_id))

    @bp.post("/api/auto-repair/tasks/<job_id>")
    def update(job_id):
        worker()
        result = get_store().update(job_id, body())
        return jsonify(result) if result is not None else (jsonify(error="stale_claim"), 409)

    @bp.get("/api/auto-repair/status")
    def status():
        admin()
        return jsonify(get_store().snapshot(include_diff=True))

    @bp.post("/api/auto-repair/tasks/<job_id>/decision")
    def decision(job_id):
        admin()
        data = body()
        actor = os.getenv("AUTO_REPAIR_ADMIN_ACTOR", "nas-admin")
        return jsonify(status=get_store().decide(job_id, data.get("action"), data.get("candidate"), actor))

    def browser_admin():
        if not enabled():
            abort(404)
        auth = request.authorization
        token = get_admin_token()
        if not auth or auth.type != "basic" or not token or not hmac.compare_digest(
            (auth.password or "").encode(), token.encode()
        ):
            abort(make_response(
                "請使用既有 NAS 管理員權限。", 401,
                {"WWW-Authenticate": 'Basic realm="SinpoSmart Auto Repair"'},
            ))
        return token

    def csrf_for(token, job_id):
        return report_signature(token, {"action": "auto_repair_decision", "job": job_id})

    @bp.get("/admin/auto-repair")
    def dashboard():
        token = browser_admin()
        snapshot = get_store().snapshot(include_diff=True)
        for job in snapshot["jobs"]:
            job["csrf"] = csrf_for(token, job["id"])
        response = make_response(render_template("admin_auto_repair.html", **snapshot))
        response.headers["Cache-Control"] = "no-store"
        return response

    @bp.post("/admin/auto-repair/tasks/<job_id>/decision")
    def dashboard_decision(job_id):
        token = browser_admin()
        if not hmac.compare_digest(request.form.get("csrf", "").encode(), csrf_for(token, job_id).encode()):
            abort(403)
        actor = os.getenv("AUTO_REPAIR_ADMIN_ACTOR", "nas-admin")
        get_store().decide(job_id, request.form.get("action"), request.form.get("candidate"), actor)
        return redirect(url_for("auto_repair.dashboard"), code=303)

    return bp
