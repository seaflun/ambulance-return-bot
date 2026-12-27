from __future__ import annotations

from contextlib import closing, contextmanager
import logging
from hashlib import sha256
import hmac
import json
import os
from pathlib import Path
import re
import sqlite3
import time
from typing import ClassVar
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
    scenarios = SCENARIOS
    error_code = FAILURE_CODE
    lock_timeout = 5

    def __init__(self, path: Path, *, clock=time.time):
        self.path = path
        self.clock = clock

    @contextmanager
    def _transaction(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.path, timeout=self.lock_timeout)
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

    def ingest(self, failure, version: str, *, deadline=None):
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
                    """INSERT INTO repair_jobs(id, site, version, base_sha, fingerprint, error_code, status, created, updated, deadline)
                       VALUES (?, ?, ?, ?, ?, ?, 'queued', ?, ?, ?)""",
                    (job_id, site, version, base_sha, fingerprint, self.error_code, now, now, deadline),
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
                """UPDATE repair_jobs SET status = ?, outcome = ?, updated = ?,
                   worker_id = NULL, claim = NULL, lease_until = NULL, stage = '' WHERE id = ?""",
                (status, "lease_expired" if recoverable else "timed_out", now, job["id"]),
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
                "claim": claim, "deadline": deadline, "event_count": count, "case_count": cases, "scenario": self.scenarios[row["site"]],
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
                job["site_name"] = (SITE_DEFINITION_BY_KEY[job["site"]].name if self.scenarios is SCENARIOS
                                    else self.scenarios[job["site"]])
                job["scenario"] = self.scenarios[job["site"]]
                job["tests"] = json.loads(job["tests"]) if job["tests"] else None
                job["elapsed_seconds"] = int(max(0, job["updated"] - job["created"]))
            audit = [dict(row) for row in db.execute(
                "SELECT * FROM repair_audit ORDER BY seq DESC LIMIT 150"
            )]
            return {"worker_online": bool(worker and now - worker["seen"] <= LEASE_SECONDS),
                    "jobs": jobs, "audit": audit}


class QueryDrillStore(RepairStore):
    """Local-only rehearsal. No Flask endpoints, release action or production claims."""

    scenarios: ClassVar[dict[str, str]] = {"desktop": "保養查詢按鈕", "worker": "里程查詢按鈕"}
    error_code = "selector"

    def decide(self, *args, **kwargs):
        raise RepairConflict("drill_only")

    def has_event(self, event):
        with self._transaction() as db:
            return db.execute("SELECT 1 FROM repair_events WHERE event_key=?", (event,)).fetchone() is not None

    def qualify(self, record, proof, source, revision):
        """Proof comes from the isolated verifier, never from the received event."""
        if not isinstance(proof, dict) or proof.get("submitted") is not False:
            return "verify"
        area = record["area"]
        if (area not in self.scenarios or not isinstance(source, bytes)
                or not re.fullmatch("[a-f0-9]{40}", revision)
                or not 0 <= self.clock() - record["received"] < 3600
                or not DIGEST.fullmatch(record["event"])
                or sha256(source).hexdigest() != record["source"]):
            return "stop"
        expected = {"event": record["event"], "version": record["version"], "revision": revision,
                        "area": area, "source": record["source"], "phase": "query", "submitted": False,
                        "reason": "selector", "blocker": "", "matches": 1, "ready": True,
                        "unique": True, "reproductions": 2, "baseline": True}
        if (proof.keys() != expected.keys()
                or any(type(proof[k]) is not type(v) or proof[k] != v for k, v in expected.items())):
            return "stop"
        fingerprint = sha256(json.dumps([area, record["version"], record["source"],
                                         "query_button_v1"]).encode()).hexdigest()
        self.ingest((record["event"], record["event"], area, fingerprint, revision), record["version"],
                    deadline=min(self.clock() + JOB_SECONDS, record["received"] + 3600))
        return "qualified"


QUERY_POINTS = {
    "desktop": ("ppe_selenium_daily.run_assigned_checks", "ppe_selenium_daily._query_grid_rows_once.2"),
    "worker": ("vehicle_mileage", "selenium_local._load_vehicle_mileage_month.1"),
}


def query_baseline_ready(root, record):
    """Read the exact query scope. A baseline never authorizes a write or proves failure."""
    try:
        area = record["area"]
        flow, point = QUERY_POINTS[area]
        directory = root / "auto_repair"
        path = directory / "shadow-sites.sqlite3"
        manifest = directory / "shadow-sites.json"
        if not manifest.is_file():
            manifest = Path(__file__).with_name("shadow-sites.json")
        pin = json.loads(manifest.read_text("utf-8-sig"))[area]
        if (pin["version"] != record["version"] or pin["realm"] != "field"
                or point not in pin["approved"][flow] or point not in pin["points"]):
            return False
        identity = [area, pin["version"], pin["revision"], flow, point, "field", pin["generation"]]
        if area == "worker":
            if not DIGEST.fullmatch(record.get("instance", "")):
                return False
            identity.append(record["instance"])
        scope = sha256(json.dumps(identity).encode()).hexdigest()
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.05)) as db:
            db.execute("PRAGMA query_only=ON")
            matched = db.execute("""
                SELECT count(DISTINCT h.sample) FROM site_history h JOIN site_baseline b USING(scope)
                WHERE h.scope=? AND h.source=? AND h.version=? AND h.flow=? AND h.point=?
                AND b.realm='field' AND b.generation=? AND b.state='ready' AND h.decision='seed'
                AND length(b.control)=64 AND length(b.layout)=64
                AND h.control=b.control AND h.layout=b.layout
            """, (scope, area, pin["version"], flow, point, pin["generation"])).fetchone()
            return matched[0] >= 3
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error):
        return False


# Keep this policy aligned with the standalone sender and the local scanner.
def credentials_rejected(*records):
    codes = ("invalid_credentials", "comparison_invalid_credentials", "oa_credentials_rejected",
             "account_sso_rejected", "DutyCredentialsRejectedError", "VehicleAccountRejectedError")
    for row in records:
        if not isinstance(row, dict):
            continue
        if any(row.get(k) in codes for k in ("error_code", "reason_code", "exception_type", "failure_code")):
            return True
        for field in ("error", "failure_reason", "detail"):
            value = row.get(field)
            if isinstance(value, str) and len(value) <= 256 and re.fullmatch(
                r"(?:(?:消防勤務)?(?:自動)?登入失敗[：:] *)?"
                r"(?:(?:帳密|帳號(?:或|與|及|/|、)?密碼|密碼)(?:有誤|錯誤|不正確)|invalid credentials|(?:invalid|incorrect) password)"
                r"(?:[，,。 ]*(?:已停止登入|已自動登出|請重新登入|請確認後再重新登入))*[。.!！]?", value.strip(), re.I
            ):
                return True
    return False


class IntakeStore(RepairStore):
    """Accepted reports are observations. An external client cannot claim them."""

    lock_timeout = 0.02

    @contextmanager
    def _inbox(self):
        with self._transaction() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS intake(
                event TEXT PRIMARY KEY, area TEXT NOT NULL, version TEXT NOT NULL,
                source TEXT NOT NULL, received REAL NOT NULL)""")
            if "instance" not in {r[1] for r in db.execute("PRAGMA table_info(intake)")}:
                db.execute("ALTER TABLE intake ADD COLUMN instance TEXT NOT NULL DEFAULT ''")
            yield db

    def record(self, data, task):
        if data.get("test") or data.get("synthetic") or data.get("auto_repair_fixture"):
            return
        snapshot = data.get("snapshot") or {}
        if not isinstance(snapshot, dict) or credentials_rejected(
            data, snapshot, snapshot.get("login_diagnostic"), snapshot.get("daily_vehicle_report")
        ):
            return
        if task is None:
            area, component = "desktop", "maintenance_query"
            info = snapshot.get("daily_vehicle_report") or {}
            if (data.get("record_type") != "tool_action_finished" or data.get("status") != "failed"
                    or snapshot.get("tool_name") != "daily_vehicle" or info.get("verified")
                    or "ppe_signals" in info
                    or snapshot.get("ppe_signals") != {component: "unconfirmed"}):
                return
            version, event = snapshot.get("app_version"), data.get("event_id")
        else:
            area, component = "worker", "mileage_query"
            info = data
            meta = task["task"]
            if (not data.get("claim_id") or data.get("vehicle_key")
                    or data.get("site_key") != "vehicle_mileage"
                    or data.get("status") != "vehicle_mileage_failed"
                    or (task.get("site_statuses", {}).get("vehicle_mileage") or {}).get("status") != data["status"]
                    or data.get("status_event_id") not in (task.get("recent_status_event_ids") or ())
                    or str(meta.get("case_id", "")).startswith("REPAIR-LAB-")
                    or not meta.get("task_id") or info.get("ppe_signals") != {component: "unconfirmed"}):
                return
            version, event = data.get("package_version"), data.get("status_event_id")
        source = info.get("ppe_source_sha")
        pins = json.loads(Path(__file__).with_name("shadow-pins.json").read_text("utf-8-sig"))
        if (not isinstance(event, str) or not 0 < len(event) <= 256
                or not isinstance(source, str) or not DIGEST.fullmatch(source)
                or not isinstance(version, str) or pins.get(area.upper()) != version + ":" + source):
            return
        instance = instance_key(data.get("worker_id")) if task is not None else ""
        if task is not None and not instance:
            return
        ref = sha256(json.dumps([area, version, event, instance]).encode()).hexdigest()
        with self._inbox() as db:
            db.execute("DELETE FROM intake WHERE received < ?", (self.clock() - 7 * 86400,))
            db.execute("INSERT OR IGNORE INTO intake VALUES(?,?,?,?,?,?)",
                       (ref, area, version, source, self.clock(), instance))

    def pending(self):
        with self._inbox() as db:
            return [dict(row) for row in db.execute(
                "SELECT * FROM intake WHERE received>=? ORDER BY received DESC LIMIT 256",
                (self.clock() - 86400,))]

    def claim(self, worker_id):
        return None


def intake_store(root):
    return IntakeStore(root / "auto_repair" / "intake.sqlite3")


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


def button_drift(baseline, variant, verified):
    """Observation only. A change never constitutes permission to edit or submit."""
    known = ("inline", "delegated", "class_only")
    if verified is not True or baseline not in known or variant not in known:
        return "unknown"
    return "stable" if baseline == variant else "change"


def _collect_signals(components, *sources):
    result = {}
    for component in components:
        values = [s[component] for s in sources if isinstance(s, dict) and component in s]
        if values:
            result[component] = values[0] if all(v == values[0] for v in values) else "ambiguous"
    return result


def _mileage_note(detail):
    prefix = "〔里程查詢按鈕："
    if not isinstance(detail, str) or prefix not in detail:
        return {}
    labels = {"舊版": "inline", "新版": "delegated", "樣式": "class_only",
              "未知": "unknown", "未確認": "unconfirmed", "混合": "ambiguous"}
    match = re.search(r"〔里程查詢按鈕：(舊版|新版|樣式|未知|未確認|混合)〕\Z", detail)
    value = labels[match[1]] if match and detail.count(prefix) == 1 else "ambiguous"
    return {"mileage_query": value}


_SHADOW_WORKER_SITES = ("duty_work_log", "fuel_record", "disinfection", "consumables", "volunteer_assist")
_SHADOW_TAGS = ("input", "hidden", "button", "select", "textarea")
_LOGIN_METHODS = ("scripted", "native")


def _shadow_store(root, source, version, data, task, event_id, signals, verified, pins, started):
    # Trusted pins come from the deployment manifest, never from the incident.
    component_key = next(iter(signals), "")
    extra = component_key in (*_SHADOW_WORKER_SITES, "login")
    known = (_LOGIN_METHODS if component_key == "login" else _SHADOW_TAGS) if extra else (
        "inline", "delegated", "class_only",
    )
    if source == "worker":
        info = data
        sample = task["task"].get("task_id")
        if not data.get("claim_id") or data.get("vehicle_key"):
            return
    else:
        if component_key == "login":
            info = data["snapshot"]
            from datetime import datetime
            sample = datetime.fromisoformat(str(data.get("occurred_at"))).date().isoformat()
        else:
            info = data["snapshot"]["daily_vehicle_report"]
            sample = info.get("target_date")
        if not isinstance(sample, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", sample):
            return
    digest = info.get("ppe_source_sha")
    pin_key = (component_key if extra else source).upper()
    pin = pins.get(pin_key)
    # The previous signed-off package may still be running until safe logout.
    if isinstance(pin, str) and not pin.startswith(version + ":"):
        pin = pins.get("previous", {}).get(pin_key)
        if source == "worker" and (not pin or not pin.startswith(version + ":")):
            for slot in ("older", "oldest"):
                pin = pins.get(slot, {}).get(pin_key)
                if pin and pin.startswith(version + ":"):
                    break
    if (not isinstance(sample, str) or not sample or not isinstance(digest, str)
            or not DIGEST.fullmatch(digest) or pin != version + ":" + digest
            or data.get("synthetic") or data.get("test") or not signals):
        return
    path = root / "auto_repair" / "shadow.sqlite3"
    path.parent.mkdir(parents=True, exist_ok=True)
    prepared = time.perf_counter_ns()
    with closing(sqlite3.connect(path, timeout=0)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        opened = time.perf_counter_ns()
        db.execute("""CREATE TABLE IF NOT EXISTS observations(
            event TEXT PRIMARY KEY, scope TEXT, source TEXT, component TEXT, version TEXT,
            sample TEXT, variant TEXT, decision TEXT, observed INTEGER)""")
        db.execute("CREATE INDEX IF NOT EXISTS observed_scope ON observations(scope,decision)")
        db.execute("CREATE TABLE IF NOT EXISTS anchors(scope TEXT PRIMARY KEY, variant TEXT)")
        now = int(time.time())
        db.execute("CREATE INDEX IF NOT EXISTS observed_at ON observations(observed)")
        db.execute("CREATE TABLE IF NOT EXISTS timing(event TEXT PRIMARY KEY, elapsed_us INTEGER)")
        db.execute("""CREATE TABLE IF NOT EXISTS shadow_detail(
            event TEXT PRIMARY KEY, shape TEXT, setup_us INTEGER, open_us INTEGER,
            init_us INTEGER, prune_us INTEGER, record_us INTEGER)""")
        initialized = time.perf_counter_ns()
        cutoff = now - 30 * 86400
        db.execute("DELETE FROM shadow_detail WHERE event IN (SELECT event FROM observations WHERE observed < ?)", (cutoff,))
        db.execute("DELETE FROM timing WHERE event IN (SELECT event FROM observations WHERE observed < ?)", (cutoff,))
        db.execute("DELETE FROM observations WHERE observed < ?", (cutoff,))
        pruned = time.perf_counter_ns()
        shapes = info.get("shadow_shape")
        for component, variant in signals.items():
            if variant not in (*known, "missing", "ambiguous", "unconfirmed", "unknown"):
                variant = "unknown"
            if source == "desktop" and variant == "class_only":
                variant = "unknown"
            scope = sha256(f"{source}:{component}:{pin}".encode()).hexdigest()
            key = sha256(f"{source}:{component}:{event_id}".encode()).hexdigest()
            unit = sha256(f"{scope}:{sample}".encode()).hexdigest()
            if db.execute("SELECT 1 FROM observations WHERE event=?", (key,)).fetchone():
                continue
            anchor = db.execute("SELECT variant FROM anchors WHERE scope=?", (scope,)).fetchone()
            decision = button_drift(anchor[0] if anchor else None, variant, verified)
            if not verified:
                decision = "verify"
            elif extra and anchor and variant in known:
                decision = "stable" if variant == anchor[0] else "change"
            elif not anchor and variant in known:
                decision = "seed"
                count, conflicts = db.execute("""SELECT count(DISTINCT sample),
                    coalesce(sum(variant<>?),0) FROM observations
                    WHERE scope=? AND decision IN ('seed','conflict') AND sample<>?""",
                    (variant, scope, unit)).fetchone()
                conflict = db.execute("""SELECT 1 FROM observations WHERE scope=?
                    AND sample=? AND variant<>? AND decision IN ('seed','conflict')""",
                    (scope, unit, variant)).fetchone()
                if conflicts or conflict:
                    decision = "conflict"
                elif count >= 2:
                    db.execute("INSERT INTO anchors VALUES (?,?)", (scope, variant))
            db.execute("INSERT INTO observations VALUES (?,?,?,?,?,?,?,?,?)",
                       (key, scope, source, component, version, unit, variant, decision, now))
            shape = shapes.get(component) if isinstance(shapes, dict) else None
            if not verified or not isinstance(shape, str) or not DIGEST.fullmatch(shape):
                shape = None
            # All durations are cumulative to this observation, excluding final commit.
            points = (started, prepared, opened, initialized, pruned, time.perf_counter_ns())
            ticks = [(t - started) // 1000 for t in points]
            stages = [end - begin for begin, end in zip(ticks, ticks[1:])]
            db.execute("INSERT INTO timing VALUES (?,?)", (key, ticks[-1]))
            db.execute("INSERT INTO shadow_detail VALUES (?,?,?,?,?,?,?)", (key, shape, *stages))


def shadow_summary(root):
    path = root / "auto_repair" / "shadow.sqlite3"
    if not path.is_file():
        return []
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.1)) as db:
        db.row_factory = sqlite3.Row
        return [dict(row) for row in db.execute("""SELECT o.source, o.component, o.version,
            substr(o.scope,1,12) AS scope_id, a.variant AS baseline,
            count(DISTINCT CASE WHEN o.decision='seed' THEN o.sample END) AS samples,
            count(*) AS events, sum(o.decision='change') AS changes,
            sum(o.decision='verify') AS verify, sum(o.decision='conflict') AS conflicts,
            (SELECT decision FROM observations WHERE scope=o.scope ORDER BY rowid DESC LIMIT 1) AS last
            FROM observations o LEFT JOIN anchors a ON a.scope=o.scope GROUP BY o.scope
            ORDER BY o.source, o.component, o.version""")]


def _observe_shadow(root, data, worker_task, pins, started):
    """Project accepted reports only. This database cannot feed the release runner."""
    snapshot = data.get("snapshot")
    site = data.get("site_key")
    if worker_task is not None and site in _SHADOW_WORKER_SITES:
        if (str(worker_task["task"].get("case_id", "")).startswith("REPAIR-LAB-")
                or data.get("status") not in (site+"_saved", site+"_failed", site+"_prefilled")):
            return
        source, event_id, version = "worker", data.get("status_event_id"), data.get("package_version")
        signals = data.get("ppe_signals")
        if not isinstance(signals, dict) or set(signals) != {site}:
            return
        verified = data["status"] == site+"_saved"
    elif worker_task is None and data.get("record_type") == "login" and isinstance(snapshot, dict):
        source, event_id, version = "desktop", data.get("event_id"), snapshot.get("app_version")
        signals = snapshot.get("ppe_signals")
        if not isinstance(signals, dict) or set(signals) != {"login"}:
            return
        verified = data.get("status") == "ok"
    elif worker_task is not None:
        if (str(worker_task["task"].get("case_id", "")).startswith("REPAIR-LAB-")
                or data.get("site_key") != "vehicle_mileage"
                or data.get("status") not in ("vehicle_mileage_saved", "vehicle_mileage_failed",
                                              "vehicle_mileage_prefilled")):
            return
        source, components = "worker", ("mileage_query",)
        event_id, version = data.get("status_event_id"), data.get("package_version")
        signals = _collect_signals(components, data.get("ppe_signals"), _mileage_note(data.get("detail")))
        verified = data["status"] == "vehicle_mileage_saved"
    else:
        snapshot = data.get("snapshot")
        if (data.get("record_type") != "tool_action_finished" or not isinstance(snapshot, dict)
                or snapshot.get("tool_name") != "daily_vehicle"
                or not isinstance(snapshot.get("daily_vehicle_report"), dict)):
            return
        source, components = "desktop", ("maintenance_query", "equipment_query", "maintenance_save")
        event_id, version = data.get("event_id"), snapshot.get("app_version")
        report = snapshot["daily_vehicle_report"]
        signals = _collect_signals(components, report.get("ppe_signals"), snapshot.get("ppe_signals"))
        verified = data.get("status") == "completed" and report.get("verified") is True
    if (not isinstance(signals, dict) or not isinstance(event_id, str) or not 0 < len(event_id) <= 256
            or not isinstance(version, str) or not re.fullmatch(r"[0-9]{4}\.[0-9]{2}\.[0-9]{2}\.[0-9]{4}", version)):
        return
    _shadow_store(root, source, version, data, worker_task, event_id, signals, verified, pins, started)


def _site_batch(root, data, worker_task, *, standalone=None):
    """Project accepted reports into shadow storage only. Never enqueue a repair."""
    from datetime import datetime, timedelta, timezone

    packet = data.get("site_shadow")
    if not isinstance(packet, dict) or set(packet) - {"generation"} != {"revision", "flow", "rows"}:
        return
    directory = root / "auto_repair"
    manifest = directory / "shadow-sites.json"
    if not manifest.is_file():
        manifest = Path(__file__).with_name("shadow-sites.json")
    if not manifest.is_file():
        return
    if standalone is not None:
        source, item = standalone
        flow = packet["flow"]
        event = item["id"]
        unit = datetime.strptime(item["day"], "%Y-%m-%d").date().isoformat()
        if (not re.fullmatch("[0-9a-f]{32}", event)
                or not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]*[.][a-zA-Z0-9_]+|unbound", flow)):
            return
        version = data["version"]
        verified = source == "desktop" and flow != "unbound" and item["result"] == "ok"
    elif worker_task is None:
        source = "desktop"
        flow = data.get("record_type")
        version = (data.get("snapshot") or {}).get("app_version")
        event = data.get("event_id")
        day = datetime.fromisoformat(data["occurred_at"])
        if day.tzinfo:
            day = day.astimezone(timezone(timedelta(hours=8)))
        unit = day.date().isoformat()
        verified = data.get("status") in ("ok", "completed")
    else:
        source = "worker"
        task = worker_task["task"]
        if (not data.get("claim_id") or data.get("vehicle_key")
                or str(task.get("case_id", "")).startswith("REPAIR-LAB-")):
            return
        flow = data.get("site_key")
        if data.get("status") not in (f"{flow}_saved", f"{flow}_failed", f"{flow}_prefilled"):
            return
        version = data.get("package_version")
        event = data.get("status_event_id")
        unit = task.get("task_id")
        verified = data["status"] == f"{flow}_saved"
    pin = json.loads(manifest.read_text(encoding="utf-8-sig"))[source]
    if pin.get("realm") == "field" and version != pin["version"]:
        slots = ("previous", "older", "oldest") if source == "worker" else ("previous",)
        pin = next((pin[k] for k in slots if isinstance(pin.get(k), dict)
                    and pin[k].get("realm") == "field" and pin[k].get("version") == version), None)
        if pin is None:
            return
    revision = packet["revision"]
    if (not all(isinstance(x, str) and 0 < len(x) <= 256 for x in (unit, event, version, flow))
            or version != pin["version"] or revision != pin["revision"]
            or not re.fullmatch("[0-9a-f]{64}", revision)
            or packet["flow"] != flow or flow not in pin["flows"]):
        return
    realm = pin.get("realm", "isolated")
    generation = pin.get("generation", "")
    points = set(pin["points"])
    if realm == "field":
        if (not isinstance(generation, str) or not re.fullmatch(r"[A-Za-z0-9_-]{8,48}", generation)
                or packet.get("generation") != generation):
            return
        points.intersection_update(pin.get("approved", {}).get(flow, []))
    elif realm != "isolated" or generation or "generation" in packet:
        return
    rows = packet["rows"]
    if not isinstance(rows, dict) or not 1 <= len(rows) <= 8:
        return
    for key, values in rows.items():
        if (key not in points or not isinstance(values, list) or len(values) not in (1, 3, 4)
                or (len(values) == 4 and values[2] not in ("busy", "blocked", "covered", "target"))
                or type(values[-1]) is not int or not 0 <= values[-1] <= 60000000
                or any(not isinstance(h, str) or not re.fullmatch("[0-9a-f]{64}", h) for h in values[:2] if len(values) > 1)):
            return

    directory.mkdir(exist_ok=True, parents=True)
    sample = sha256(unit.encode()).hexdigest()
    event_hash = sha256(event.encode()).hexdigest()
    with closing(sqlite3.connect(directory / "shadow-sites.sqlite3", timeout=0.05)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE IF NOT EXISTS site_history(
            scope TEXT, source TEXT, version TEXT, flow TEXT, point TEXT, sample TEXT,
            event TEXT, control TEXT, layout TEXT, elapsed_us INTEGER, decision TEXT,
            PRIMARY KEY(scope,event), UNIQUE(scope,sample))""")
        db.execute("""CREATE TABLE IF NOT EXISTS site_baseline(
            scope TEXT PRIMARY KEY, realm TEXT, generation TEXT, state TEXT,
            control TEXT, layout TEXT)""")
        for key, values in rows.items():
            identity = [source, version, revision, flow, key, realm, generation]
            if source == "worker" and instance_key(data.get("worker_id")):
                identity.append(instance_key(data["worker_id"]))
            scope = sha256(json.dumps(identity).encode()).hexdigest()
            a, b = values[:2] if len(values) >= 3 else (None, None)
            signal = values[2] if len(values) == 4 else None
            anchor = db.execute("SELECT state,control,layout FROM site_baseline WHERE scope=?",
                                (scope,)).fetchone()
            if not verified:
                status = "verify"
            elif signal == "busy":
                status = "temporary"
            elif signal:
                # Only consecutive, matching observations from independent units count.
                prior = db.execute("""SELECT decision,control,layout FROM site_history
                    WHERE scope=? ORDER BY rowid DESC LIMIT 1""", (scope,)).fetchone()
                repeated = (prior and prior[0] in ("pending_" + signal, "confirmed_" + signal)
                            and prior[1:] == (a, b))
                status = ("confirmed_" if repeated else "pending_") + signal
            elif not a:
                status = "unknown"
            elif not anchor or anchor[0] == "learning":
                status = "seed"
            elif anchor[0] == "conflict":
                status = "conflict"
            else:
                status = ("stable", "control", "layout", "both")[
                    (a != anchor[1]) + 2 * (b != anchor[2])
                ]
            inserted = db.execute("INSERT OR IGNORE INTO site_history VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                                  (scope, source, version, flow, key, sample, event_hash, a, b, values[-1], status))
            if not inserted.rowcount:
                continue
            if status == "seed":
                seeds = db.execute("""SELECT control,layout FROM site_history
                    WHERE scope=? AND decision='seed' LIMIT 3""", (scope,)).fetchall()
                state = "conflict" if len(set(seeds)) > 1 else "ready" if len(seeds) == 3 else "learning"
                db.execute("INSERT OR REPLACE INTO site_baseline VALUES(?,?,?,?,?,?)",
                           (scope, realm, generation, state, a if state == "ready" else None,
                            b if state == "ready" else None))
            elif not anchor:
                db.execute("INSERT OR IGNORE INTO site_baseline VALUES(?,?,?,'learning',NULL,NULL)",
                           (scope, realm, generation))

    return True


def site_shadow_summary(root):
    path = root / "auto_repair" / "shadow-sites.sqlite3"
    if not path.is_file():
        return []
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.1)) as db:
        db.row_factory = sqlite3.Row
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='site_baseline'").fetchone():
            db.execute("""CREATE TEMP VIEW site_baseline AS SELECT NULL AS scope, NULL AS state,
                       NULL AS realm, NULL AS generation WHERE 0""")
        return [dict(row) for row in db.execute("""SELECT source,version,flow,point AS component,
            coalesce(b.state,'legacy') AS baseline_state, b.realm, b.generation,
            substr(scope,1,12) AS scope_id,count(*) AS events,sum(decision='seed') AS samples,
            sum(decision IN ('control','layout','both')) AS changes,
            sum(decision='verify') AS verify,sum(decision='unknown') AS unknown,
            sum(decision='conflict') AS conflicts,avg(elapsed_us) AS mean_us,
            (SELECT decision FROM site_history WHERE scope=h.scope ORDER BY rowid DESC LIMIT 1) AS last
            FROM site_history h LEFT JOIN site_baseline b USING(scope) GROUP BY scope ORDER BY source,flow,point""")]


def instance_key(worker):
    if not isinstance(worker, str) or not 0 < len(worker.strip()) <= 128:
        return ""
    return sha256(("worker:" + worker.strip()).encode()).hexdigest()


def _track_return(root, data, task, accepted):
    version = data.get("package_version")
    instance = instance_key(data.get("worker_id"))
    flow = data.get("site_key")
    event = data.get("status_event_id")
    if (not instance or not data.get("claim_id") or data.get("vehicle_key")
            or not isinstance(event, str) or not 0 < len(event) <= 256
            or not isinstance(version, str) or not re.fullmatch(r"\d{4}\.\d{2}\.\d{2}\.\d{4}", version)
            or str(task["task"].get("case_id", "")).startswith("REPAIR-LAB-")
            or flow not in (*_SHADOW_WORKER_SITES, "vehicle_mileage")
            or data.get("status") not in (f"{flow}_saved", f"{flow}_failed", f"{flow}_prefilled")):
        return
    state = "received" if accepted else "rejected" if "site_shadow" in data else "missing"
    path = root / "auto_repair" / "shadow-sites.sqlite3"
    path.parent.mkdir(parents=True, exist_ok=True)
    now = int(time.time())
    with closing(sqlite3.connect(path, timeout=0.02)) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS worker_returns(
            instance TEXT, version TEXT, event TEXT, observed INTEGER, state TEXT,
            PRIMARY KEY(instance,version,event))""")
        db.execute("CREATE INDEX IF NOT EXISTS returns_age ON worker_returns(observed)")
        db.execute("DELETE FROM worker_returns WHERE observed < ?", (now - 30 * 86400,))
        db.execute("INSERT OR IGNORE INTO worker_returns VALUES(?,?,?,?,?)",
                   (instance, version, sha256(event.encode()).hexdigest(), now, state))


def observation_handoff_pin(current, source, version):
    """Read-only reports stay in their own signed-off version during a staged upgrade."""
    if current.get("version") == version:
        return current
    slots = ("previous", "older", "oldest") if source == "worker" else ("previous",)
    for key in slots:
        prior = current.get(key)
        if (isinstance(prior, dict) and current.get("realm") == prior.get("realm") == "field"
                and prior.get("version") == version and prior.get("points") == current.get("points")
                and prior.get("approved") == current.get("approved")):
            return prior
    return None


def return_monitor(root, worker, version):
    result = {"state": "no_task", "accepted": 0, "total": 0, "last": None}
    path = root / "auto_repair" / "shadow-sites.sqlite3"
    try:
        pin = json.loads(Path(__file__).with_name("shadow-sites.json").read_bytes())["worker"]
        if observation_handoff_pin(pin, "worker", version) is None:
            return result | {"state": "version"}
        if not path.is_file():
            return result
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.05)) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='worker_returns'").fetchone():
                return result
            rows = db.execute("""SELECT state, observed FROM worker_returns
                WHERE instance=? AND version=? AND observed>=? ORDER BY observed DESC,rowid DESC""",
                              (instance_key(worker), version, int(time.time()) - 30 * 86400)).fetchall()
            if rows:
                result.update(state=rows[0][0], total=len(rows),
                              accepted=sum(s == "received" for s, _ in rows),
                              last=next((ts for s, ts in rows if s == "received"), None))
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error):
        result["state"] = "unavailable"
    return result


def shadow_response(response, root, data, *, worker_task=None):
    """Only observe completed API calls. No repair queue or release interface."""
    if "site_reports" not in data and "site_shadow" not in data and not (data.get("record_type") in ("login", "tool_action_finished") if worker_task is None
            else data.get("site_key") in (*_SHADOW_WORKER_SITES, "vehicle_mileage")
            and data.get("claim_id")):
        return response

    def observe():
        started = time.perf_counter_ns()
        if data.get("synthetic") or data.get("test"):
            return
        if os.getenv("AUTO_REPAIR_MODE") == "intake":
            try:
                intake_store(root).record(data, worker_task)
            except Exception:  # noqa: BLE001 - never retry a business operation for diagnostics
                logging.getLogger(__name__).warning("Repair intake unavailable")
        deferred = False
        reports = data.get("site_reports")
        if isinstance(reports, list) and 0 < len(reports) <= 4:
            for item in reports:
                try:
                    if worker_task is None:
                        source, version = "desktop", data["snapshot"]["app_version"]
                    else:
                        if (not data.get("claim_id")
                                or str(worker_task["task"].get("case_id", "")).startswith("REPAIR-LAB-")):
                            continue
                        source, version = "worker", data["package_version"]
                    stored = _site_batch(root, {"version": version, "site_shadow": item["packet"],
                                                "worker_id": data.get("worker_id")},
                                         None, standalone=(source, item))
                    deferred = deferred or stored
                except (KeyError, TypeError, ValueError, OSError, sqlite3.Error):
                    logging.getLogger(__name__).warning("Deferred site observation unavailable")
        accepted = False
        if "site_shadow" in data:
            try:
                accepted = _site_batch(root, data, worker_task)
            except Exception:  # noqa: BLE001 - keep optional telemetry independent of legacy observations
                logging.getLogger(__name__).warning("Site shadow unavailable")
        if worker_task is not None:
            try:
                _track_return(root, data, worker_task, accepted or deferred)
            except Exception:
                logging.getLogger(__name__).warning("Worker observation monitor unavailable")
        try:
            if os.getenv("AUTO_REPAIR_MODE") == "shadow":
                pins = {k.removeprefix("AUTO_REPAIR_SHADOW_"): v for k, v in os.environ.items()
                        if k.startswith("AUTO_REPAIR_SHADOW_")}
            else:
                manifest = root / "auto_repair" / "shadow-pins.json"
                pins = json.loads(manifest.read_text(encoding="utf-8-sig")) if manifest.is_file() else {}
                bundled = Path(__file__).with_name("shadow-pins.json")
                if bundled.is_file():
                    shipped = json.loads(bundled.read_text(encoding="utf-8-sig"))
                    version = data.get("package_version") or (data.get("snapshot") or {}).get("app_version")
                    key = "WORKER" if worker_task is not None else "LOGIN"
                    if version and any(group.get(key, "").startswith(str(version) + ":")
                                       for group in (shipped, shipped.get("previous", {}), shipped.get("older", {}), shipped.get("oldest", {}))):
                        pins = shipped
            _observe_shadow(root, data, worker_task, pins, started)
        except Exception:
            logging.getLogger(__name__).warning("Shadow observation unavailable")

    if os.getenv("AUTO_REPAIR_MODE") == "shadow":
        observe()
    else:
        response.call_on_close(observe)
    return response
