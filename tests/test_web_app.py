import base64
import html
import hashlib
import http.client
import contextlib
import io
import json
import os
import re
import shutil
import struct
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.error
import zlib
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from werkzeug.datastructures import MultiDict

import app as app_module
import ambulance_bot.selenium_local as selenium_local_module
from ambulance_bot.credential_envelope import open_credential_payload
from ambulance_bot.civilpower_roster import roster_member_id
from ambulance_bot.manual_task_lock import (
    clear_manual_task_lock,
    manual_task_lock_active,
    manual_task_lock_owner,
    manual_task_lock_path,
    set_manual_task_lock,
)
from ambulance_bot.models import AmbulanceReturnRequest, FuelRecord
from ambulance_bot.selenium_local import DutyCaseLookupResult
from ambulance_bot.task_cancellation import task_cancellation_marker_path, task_cancellation_requested
from ambulance_bot.task_runner import TaskRunner
from ambulance_bot.task_store import JsonTaskStore


class FakeDesktopRunner:
    def __init__(self, store):
        self.store = store
        self.started: list[str] = []
        self.started_sites: list[tuple[str, str]] = []

    def start_existing(self, task_id: str, *, auto_start: bool = False) -> str:
        if auto_start and not self.store.begin_auto_start(task_id, mode="desktop_fast"):
            return task_id
        if not auto_start:
            self.store.cancel_auto_start(task_id)
        self.started.append(task_id)
        self.store.set_overall_status(task_id, "desktop_fast_running", "本機快速執行已啟動。")
        return task_id

    def start_site(self, task_id: str, site_key: str) -> str:
        self.started_sites.append((task_id, site_key))
        self.store.set_overall_status(task_id, "desktop_fast_running", f"{site_key} running")
        return task_id

    def wait_for_idle(self, timeout_seconds: float = 5.0) -> bool:
        return True


def stylesheet_text(response):
    """Compare CSS on both LF checkouts and CRLF Windows release packages."""
    return response.get_data(as_text=True).replace("\r\n", "\n")


class TaskDisplayTests(unittest.TestCase):
    def test_case_lookup_stops_after_matching_vehicle(self):
        seen = []
        def rows(limit, *, case_id):
            self.assertEqual(case_id, "sample")
            for vehicle in ("1", "2", "3"):
                seen.append(vehicle)
                yield {"task":{"case_id":"sample", "vehicles":[vehicle]}}
        with mock.patch.object(app_module.store, "iter_recent", side_effect=rows), \
                mock.patch.object(app_module, "task_vehicle_identifiers", side_effect=lambda task: task["vehicles"]):
            result = app_module.existing_task_for_case("sample", vehicles=["2"])
        self.assertEqual(result["task"]["vehicles"], ["2"])
        self.assertEqual(seen, ["1", "2"])


    def test_task_display_retains_manual_confirmation_instead_of_marking_success(self):
        for status in ("manual_confirmation_required", "fuel_waiting_confirmation"):
            with self.subTest(status=status):
                self.assertEqual(app_module.status_label(status), "待人工確認")
                self.assertEqual(app_module.status_class(status), "waiting")
                self.assertFalse(app_module.site_is_complete(status))

    def test_task_display_missing_events_do_not_imply_a_zero_duration(self):
        report = {"task": {"service_type": "disaster"}, "events": []}
        timing = app_module.task_entry_timing(report)
        self.assertIsNone(timing["total_seconds"])
        self.assertEqual(list(timing["sites"]), app_module.SITE_RUN_ORDER)
        self.assertEqual(app_module.public_pc_event_rows(report), [])
        self.assertEqual(app_module.public_pc_site_failure_history(report, "vehicle_mileage"), [])


class WebAppTests(unittest.TestCase):
    def test_notice_password_ajax_reports_safe_progress_and_keeps_existing_request(self):
        os.environ["WORKER_TOKEN"] = "fixture-worker-envelope-key-32-characters"
        endpoint = "/admin/sinposmart/notice-credentials"
        form = {"workstation": "TEST-DUTY-PC", "password": "fixture-ajax-password",
                "csrf_token": app_module.remote_update_csrf_token(), "admin_token": "test-admin-token"}
        headers = {"Accept": "application/json"}
        response = self.client.post(endpoint, data=form, headers=headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        payload = response.get_json()
        self.assertIs(payload["ok"], True)
        self.assertEqual(payload["notice_credentials"]["status"], "pending")
        self.assertEqual(payload["notice_credentials"]["workstation"], "TEST-DUTY-PC")
        self.assertNotIn("password", response.get_data(as_text=True))
        self.assertNotIn("sealed_payload", response.get_data(as_text=True))
        path = app_module.notice_credentials_command_path("TEST-DUTY-PC")
        original = path.read_bytes()
        self.assertEqual(self.client.post(endpoint, data=form, headers=headers).status_code, 409)
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(self.client.post(endpoint, data={**form, "admin_token": "wrong"}, headers=headers).status_code, 403)

    def test_notice_password_pending_page_explains_wait_and_offers_refresh_without_password(self):
        os.environ["WORKER_TOKEN"] = "fixture-worker-envelope-key-32-characters"
        command = app_module.create_notice_credentials_command("TEST-DUTY-PC", "fixture-render-password")
        view = app_module.duty_gui_health_view()
        view["gui"]["workstation"] = "TEST-DUTY-PC"
        with mock.patch.object(app_module, "duty_gui_health_view", return_value=view):
            body = self.client.get("/admin/sinposmart").get_data(as_text=True)
        self.assertIn('id="notice-credentials-progress"', body)
        self.assertIn("待電腦接收", body)
        self.assertEqual(body.count('id="notice-remote-credentials"'), 1)
        combined = body.split('id="notice-section"', 1)[1].split('</section>', 1)[0]
        self.assertIn('id="notice-remote-credentials"', combined)
        self.assertNotRegex(body, r'<details\b[^>]*id="notice-remote-credentials"[^>]*\sopen[ >]')
        self.assertIn(command["request_id"], body)
        self.assertRegex(body, r'<form\b[^>]*id="notice-credentials-form"[^>]* hidden')
        self.assertRegex(body, r'<button\b[^>]*id="notice-credentials-refresh"[^>]*type="button"[^>]*>更新進度</button>')
        self.assertNotIn("fixture-render-password", body)

    def test_notice_password_browser_feedback_refresh_errors_and_duplicate_clicks(self):
        if not shutil.which("node"):
            self.skipTest("Node.js required for notice password interaction tests")
        template = Path(__file__).resolve().parents[1] / "WinPython_公務電腦使用包/templates/admin_sinposmart.html"
        source = re.search(r"(?s)<script>\s*(\(\(\) => \{.*?let inFlight.*?</script>)", template.read_text(encoding="utf-8"))
        self.assertIsNotNone(source)
        script = r"""
const source = JSON.parse(require('fs').readFileSync(0, 'utf8')), assert = require('assert');
const nodes = {}, intervals = [], queue = [], calls = [];
for (const id of ['notice-remote-credentials', 'notice-credentials-form', 'notice-credentials-submit',
  'notice-credentials-refresh', 'notice-credentials-feedback', 'notice-credentials-label',
  'notice-credentials-progress', 'notice-credentials-request', 'notice-credentials-updated']) {
  nodes[id] = {dataset: {}, hidden: false, disabled: false, textContent: '', handlers: {},
    addEventListener(type, callback) {this.handlers[type] = callback;}};
}
const panel = nodes['notice-remote-credentials'], form = nodes['notice-credentials-form'];
const send = nodes['notice-credentials-submit'], feedback = nodes['notice-credentials-feedback'];
panel.dataset = {enabled: 'true', workstation: 'TEST-DUTY-PC', status: ''};
form.action = '/admin/sinposmart/notice-credentials';
form.elements = {workstation: {value: 'TEST-DUTY-PC'}, password: {value: 'fixture-password'}, admin_token: {value: 'fixture-admin'}};
const view = status => ({workstation: 'TEST-DUTY-PC', status, request_id: status ? 'request-one' : '',
  updated_at: '2026-10-28T16:30:00+08:00', status_label: status === 'verified' ? '登入驗證成功' : status || '尚未送出遠端修改'});
const response = (status, data) => ({ok: status === 200, status, json: async () => data});
const health = status => response(200, {ok: true, gui: {}, installer: {}, installation: {}, notice_credentials: view(status)});
const context = {document: {getElementById: id => nodes[id] || null, querySelectorAll: () => []},
  window: {location: {search: ''}}, URLSearchParams, URL, AbortController,
  FormData: class {constructor(target) {assert.strictEqual(target, form);}},
  setInterval: callback => intervals.push(callback), setTimeout: () => 1, clearTimeout() {},
  fetch: async (url, options) => {calls.push({url, options}); const next = queue.shift();
    if (next instanceof Error) throw next; assert(next, 'unexpected request'); return await next;}};
require('vm').runInNewContext(source, context);
const submit = () => form.handlers.submit({preventDefault() {}});
const flush = () => new Promise(resolve => setImmediate(resolve));
(async () => {
  let resolvePost;
  queue.push(new Promise(resolve => {resolvePost = resolve;}));
  const sending = submit();
  assert(send.disabled); assert.strictEqual(send.textContent, '傳送中…');
  assert(feedback.textContent.includes('傳送中'));
  await submit(); assert.strictEqual(calls.length, 1, 'duplicate click sent another command');
  resolvePost(response(200, {ok: true, notice_credentials: view('pending')})); await sending;
  assert(form.hidden); assert(send.disabled); assert.strictEqual(form.elements.password.value, '');
  assert.strictEqual(form.elements.admin_token.value, '');
  assert.strictEqual(calls[0].options.headers.Accept, 'application/json');
  queue.push(health('stored')); nodes['notice-credentials-refresh'].handlers.click(); await flush();
  assert(nodes['notice-credentials-progress'].textContent.includes('已儲存')); assert(form.hidden);
  queue.push(health('verified')); await intervals[0]();
  assert.strictEqual(nodes['notice-credentials-progress'].textContent, '驗證成功'); assert(!form.hidden); assert(!send.disabled);
  queue.push(response(403)); await submit(); assert(feedback.textContent.includes('管理密碼')); assert(!send.disabled);
  queue.push(new Error('fixture offline')); await submit();
  assert(feedback.textContent.includes('連線失敗')); assert(form.hidden); assert(send.disabled);
  queue.push(health('')); nodes['notice-credentials-refresh'].handlers.click(); await flush(); assert(!form.hidden); assert(!send.disabled);
  queue.push(response(409)); await submit(); assert(feedback.textContent.includes('已有待處理請求')); assert(form.hidden);
  queue.push(health('')); await intervals[0](); assert(!form.hidden);
  let resolveHealth;
  queue.push(new Promise(resolve => {resolveHealth = resolve;})); const stale = intervals[0]();
  queue.push(response(200, {ok: true, notice_credentials: view('pending')})); await submit();
  resolveHealth(health('')); await stale; assert(form.hidden, 'older health response undid a successful send');
  process.stdout.write(JSON.stringify({scenarios: 8, safe: true}));
})().catch(error => {process.stderr.write(error.stack); process.exitCode = 1;});
"""
        result = subprocess.run([shutil.which("node"), "-e", script],
                                input=json.dumps(source.group(1).removesuffix("</script>")),
                                text=True, encoding="utf-8", capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {"scenarios": 8, "safe": True})

    def test_notice_password_requires_admin_csrf_origin_and_does_not_overwrite_active_request(self):
        os.environ["CREDENTIAL_SYNC_TOKEN"] = "sync-token"
        os.environ["WORKER_TOKEN"] = "fixture-worker-envelope-key-32-characters"
        endpoint = "/admin/sinposmart/notice-credentials"
        form = {"workstation": "TEST-DUTY-PC", "password": "fixture-first-password",
                "csrf_token": app_module.remote_update_csrf_token(), "admin_token": "test-admin-token"}
        for changes in ({"admin_token": "wrong"}, {"csrf_token": "wrong"}):
            self.assertEqual(self.client.post(endpoint, data={**form, **changes}).status_code, 403)
        self.assertEqual(self.client.post(endpoint, data=form, headers={"Origin": "https://foreign.invalid"}).status_code, 403)
        for changes in ({"workstation": "../outside"}, {"password": ""}, {"password": "x\ny"}):
            response = self.client.post(endpoint, data={**form, **changes})
            self.assertEqual(response.status_code, 400)
            self.assertNotIn(form["password"], response.get_data(as_text=True))
        self.assertEqual(self.client.post(endpoint, data=form).status_code, 302)
        path = app_module.notice_credentials_command_path("TEST-DUTY-PC")
        original = path.read_bytes()
        self.assertEqual(self.client.post(endpoint, data={**form, "password": "fixture-second-password"}).status_code, 409)
        self.assertEqual(path.read_bytes(), original)

    def test_notice_password_expiry_clears_sealed_data_and_ack_cannot_skip_or_change_request(self):
        os.environ["CREDENTIAL_SYNC_TOKEN"] = "sync-token"
        os.environ["WORKER_TOKEN"] = "fixture-worker-envelope-key-32-characters"
        command = app_module.create_notice_credentials_command("TEST-DUTY-PC", "fixture-password")
        headers = {"X-Credential-Sync-Token": "sync-token"}
        endpoint = "/api/sinposmart/notice-credentials/TEST-DUTY-PC"
        for changes in ({"status": "verified"}, {"status": []}, {"result_code": []}, {"request_id": "other"}):
            result = self.client.post(endpoint + "/ack", headers=headers,
                json={"request_id": command["request_id"], "status": "stored", **changes})
            self.assertIn(result.status_code, (400, 409))
        path = app_module.notice_credentials_command_path("TEST-DUTY-PC")
        record = json.loads(path.read_text(encoding="utf-8"))
        record["created_at"] = (datetime.now().astimezone() - timedelta(hours=24, seconds=1)).isoformat()
        path.write_text(json.dumps(record), encoding="utf-8")
        app_module.cleanup_notice_credentials_commands()
        expired = self.client.get(endpoint, headers=headers).get_json()["request"]
        self.assertEqual(expired["status"], "expired")
        self.assertNotIn("password", expired)
        self.assertNotIn("sealed_payload", json.loads(path.read_text(encoding="utf-8")))

    def test_notice_password_failure_clears_payload_and_unconfigured_sealing_stores_nothing(self):
        os.environ["CREDENTIAL_SYNC_TOKEN"] = "sync-token"
        os.environ["WORKER_TOKEN"] = "fixture-worker-envelope-key-32-characters"
        command = app_module.create_notice_credentials_command("TEST-DUTY-PC", "fixture-password")
        result = self.client.post("/api/sinposmart/notice-credentials/TEST-DUTY-PC/ack",
            headers={"X-Credential-Sync-Token": "sync-token"},
            json={"request_id": command["request_id"], "status": "failed", "result_code": "storage_failed"})
        self.assertEqual(result.status_code, 200)
        record = json.loads(app_module.notice_credentials_command_path("TEST-DUTY-PC").read_text(encoding="utf-8"))
        self.assertEqual(record["status"], "failed")
        self.assertNotIn("sealed_payload", record)
        os.environ["WORKER_TOKEN"] = "short"
        form = {"workstation": "OTHER-PC", "password": "fixture-should-not-persist",
                "csrf_token": app_module.remote_update_csrf_token(), "admin_token": "test-admin-token"}
        response = self.client.post("/admin/sinposmart/notice-credentials", data=form)
        self.assertEqual(response.status_code, 503)
        self.assertFalse(app_module.notice_credentials_command_path("OTHER-PC").exists())

    def test_notice_password_remote_command_is_sealed_targeted_and_acknowledged(self):
        os.environ["CREDENTIAL_SYNC_TOKEN"] = "sync-token"
        os.environ["WORKER_TOKEN"] = "fixture-worker-envelope-key-32-characters"
        password = "fixture-notice-remote-password"
        response = self.client.post("/admin/sinposmart/notice-credentials", data={
            "workstation": "TEST-DUTY-PC", "password": password,
            "csrf_token": app_module.remote_update_csrf_token(), "admin_token": "test-admin-token"})
        self.assertEqual(response.status_code, 302)
        path = app_module.artifacts_dir / "sinposmart/notice_credentials/TEST-DUTY-PC.json"
        self.assertNotIn(password, path.read_text(encoding="utf-8"))
        headers = {"X-Credential-Sync-Token": "sync-token"}
        endpoint = "/api/sinposmart/notice-credentials/TEST-DUTY-PC"
        self.assertEqual(self.client.get(endpoint).status_code, 403)
        payload = self.client.get(endpoint, headers=headers)
        self.assertEqual(payload.headers["Cache-Control"], "no-store")
        command = payload.get_json()["request"]
        self.assertEqual(command["password"], password)
        self.assertEqual(command["account"], "tyfd01214")
        other = self.client.get(endpoint.replace("TEST-DUTY-PC", "OTHER-PC"), headers=headers)
        self.assertIsNone(other.get_json()["request"])
        ack = {"request_id": command["request_id"], "status": "stored"}
        stored = self.client.post(endpoint + "/ack", json=ack, headers=headers)
        self.assertEqual(stored.status_code, 200)
        self.assertNotIn("sealed_payload", json.loads(path.read_text(encoding="utf-8")))
        self.assertNotIn("password", self.client.get(endpoint, headers=headers).get_json()["request"])
        ack["status"] = "verified"
        self.assertEqual(self.client.post(endpoint + "/ack", json=ack, headers=headers).status_code, 200)
        self.assertEqual(self.client.post(endpoint + "/ack", json=ack, headers=headers).status_code, 200)
        self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["status"], "verified")
        self.assertNotIn(password, self.client.get("/admin/sinposmart").get_data(as_text=True))

    @staticmethod
    def _diagnostic_package(extra_name=None, manifest_changes=None):
        buffer = io.BytesIO()
        manifest = {"schema_version": 1, "sanitized": True,
                    "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
                    "workstation": "TEST-DUTY-PC", "target_date": "1151028", "session_actor": "21",
                    "action_key": "handoff:0800", "action_kind": "handoff_preflight",
                    "error_code": "unknown_error", "duty_status": "交接預檢失敗", "result_ref": "failure.json"}
        manifest.update(manifest_changes or {})
        with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False))
            archive.writestr("runtime_outputs/form_tests/failure.json",
                             '{"stage":"failed","exception":{"type":"ValueError","message":"driver disconnected"}}')
            if extra_name:
                archive.writestr(extra_name, "not allowed")
        return buffer.getvalue()

    def test_sinposmart_diagnostics_are_authenticated_idempotent_and_downloadable(self):
        raw = self._diagnostic_package()
        digest = hashlib.sha256(raw).hexdigest()
        endpoint = "/api/sinposmart/diagnostics/" + digest
        self.assertEqual(self.client.post(endpoint, data=raw, content_type="application/zip").status_code, 404)
        os.environ["CREDENTIAL_SYNC_TOKEN"] = "sync-token"
        self.assertEqual(self.client.post(endpoint, data=raw, content_type="application/zip").status_code, 403)
        previous_day = (datetime.now() - timedelta(days=1)).date().isoformat()
        app_module.sinposmart_store().upsert_event({"event_id": "previous-day-only", "record_type": "login",
            "fire_day": previous_day, "occurred_at": previous_day + "T10:00:00", "status": "ok"})
        headers = {"X-Credential-Sync-Token": "sync-token"}
        result = self.client.post(endpoint, data=raw, content_type="application/zip", headers=headers)
        self.assertEqual(result.status_code, 200)
        receipt = result.get_json()
        self.assertEqual(receipt["ack_id"], digest)
        second = self.client.post(endpoint, data=raw, content_type="application/zip", headers=headers)
        self.assertEqual(second.get_json()["ack_id"], digest)
        saved = list((app_module.artifacts_dir / "sinposmart" / "diagnostics").rglob("*.zip"))
        self.assertEqual(len(saved), 1)
        self.assertEqual(saved[0].read_bytes(), raw)
        page = self.client.get("/admin/sinposmart?fire_day=" + receipt["fire_day"]).get_data(as_text=True)
        self.assertIn("下載問題包", page)
        self.assertIn("交接預檢失敗", page)
        self.assertIn("TEST-DUTY-PC", page)
        url = f'/admin/sinposmart/diagnostics/{receipt["fire_day"]}/{digest}.zip'
        self.assertIn(url, page)
        self.assertIn(url, self.client.get("/admin/sinposmart").get_data(as_text=True))
        downloaded = self.client.get(url)
        self.assertEqual(downloaded.status_code, 200)
        self.assertEqual(downloaded.data, raw)
        self.assertIn("attachment", downloaded.headers["Content-Disposition"])
        self.assertEqual(downloaded.headers["Cache-Control"], "no-store")
        downloaded.close()
        self.assertEqual(self.client.get(url.replace(digest, "0" * 64)).status_code, 404)

    def test_sinposmart_diagnostics_are_last_with_or_without_duty_days(self):
        store = app_module.sinposmart_store()
        fire_day = "2026-10-28"
        report = {"fire_day": fire_day, "sha256": "a" * 64,
                  "created_at": fire_day + "T10:00:00+08:00", "workstation": "TEST-DUTY-PC"}
        for days in ([], [{"fire_day": fire_day, "admin_view": {}}]):
            with self.subTest(has_duty_days=bool(days)), \
                    mock.patch.object(app_module, "sinposmart_store", return_value=store), \
                    mock.patch.object(store, "list_days", return_value=days), \
                    mock.patch.object(store, "list_diagnostics", return_value=[report]), \
                    mock.patch.object(app_module, "sinposmart_admin_version_info", return_value={}):
                response = self.client.get("/admin/sinposmart")
                self.assertEqual(response.status_code, 200)
                body = response.get_data(as_text=True)
                diagnostic = re.search(r'<details\b[^>]*id="diagnostic-reports"[^>]*>.*?</details>', body, re.S)
                self.assertIsNotNone(diagnostic)
                self.assertEqual(body.count('id="notice-section"'), 1)
                self.assertLess(body.index('id="notice-section"'), diagnostic.start())
                self.assertRegex(body[diagnostic.end():], r'^\s*</section>\s*</main>\s*<script>')
                self.assertIn("下載問題包", diagnostic.group(0))

    def test_sinposmart_diagnostics_reject_unsafe_or_unconfirmed_contents(self):
        os.environ["CREDENTIAL_SYNC_TOKEN"] = "sync-token"
        headers = {"X-Credential-Sync-Token": "sync-token"}
        for raw in (b"not a ZIP", self._diagnostic_package("../outside.txt"),
                    self._diagnostic_package(".env"), self._diagnostic_package(manifest_changes={"sanitized": False}),
                    self._diagnostic_package(manifest_changes={"password": "never-store"})):
            with self.subTest(size=len(raw)):
                digest = hashlib.sha256(raw).hexdigest()
                response = self.client.post("/api/sinposmart/diagnostics/" + digest,
                    data=raw, content_type="application/zip", headers=headers)
                self.assertEqual(response.status_code, 400)
        valid = self._diagnostic_package()
        mismatch = self.client.post("/api/sinposmart/diagnostics/" + "0" * 64,
            data=valid, content_type="application/zip", headers=headers)
        self.assertEqual(mismatch.status_code, 400)
        oversized = self.client.post("/api/sinposmart/diagnostics/" + "0" * 64,
            data=b"x" * (8 * 1024 * 1024 + 1), content_type="application/zip", headers=headers)
        self.assertEqual(oversized.status_code, 413)
        self.assertFalse(list((app_module.artifacts_dir / "sinposmart").rglob("*.zip")))

    def test_sinposmart_diagnostic_upload_also_cleans_expired_archives(self):
        os.environ["CREDENTIAL_SYNC_TOKEN"] = "sync-token"
        root = app_module.artifacts_dir / "sinposmart/diagnostics/2020-01-01"
        root.mkdir(parents=True)
        for suffix in (".zip", ".json"):
            (root / ("a" * 64 + suffix)).write_bytes(b"expired")
        raw = self._diagnostic_package()
        digest = hashlib.sha256(raw).hexdigest()

        response = self.client.post("/api/sinposmart/diagnostics/" + digest,
            data=raw, content_type="application/zip", headers={"X-Credential-Sync-Token": "sync-token"})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["ack_id"], digest)
        self.assertFalse(root.exists())
        saved = app_module.sinposmart_store().diagnostic_path(response.get_json()["fire_day"], digest)
        self.assertEqual(saved.read_bytes(), raw)

    def test_admin_shows_seven_duty_days_and_preserves_older_diagnostics(self):
        from ambulance_bot import sinposmart_backend

        os.environ["CREDENTIAL_SYNC_TOKEN"] = "sync-token"
        now = datetime(2026, 11, 8, 9, tzinfo=sinposmart_backend.TAIPEI_TIMEZONE)
        fire_day_for = sinposmart_backend.sinposmart_fire_day_for
        reports = []
        with mock.patch.object(sinposmart_backend, "sinposmart_fire_day_for",
                               side_effect=lambda value=None: fire_day_for(value or now)):
            for age in range(14):
                created_at = (now - timedelta(days=age)).isoformat(timespec="seconds")
                raw = self._diagnostic_package(manifest_changes={"created_at": created_at})
                digest = hashlib.sha256(raw).hexdigest()
                result = self.client.post("/api/sinposmart/diagnostics/" + digest,
                    data=raw, content_type="application/zip", headers={"X-Credential-Sync-Token": "sync-token"})
                self.assertEqual(result.status_code, 200)
                fire_day = result.get_json()["fire_day"]
                reports.append((fire_day, digest))
                if age < 7:
                    app_module.sinposmart_store().upsert_event({
                        "event_id": "login-" + fire_day, "record_type": "login", "occurred_at": created_at,
                    }, now=now)

            page = self.client.get("/admin/sinposmart").get_data(as_text=True)
            oldest_day, oldest_digest = reports[-1]
            with self.client.get(f"/admin/sinposmart/diagnostics/{oldest_day}/{oldest_digest}.zip") as download:
                self.assertEqual(download.status_code, 200)
                self.assertEqual(hashlib.sha256(download.data).hexdigest(), oldest_digest)

        self.assertIn("保留 14 天", page)
        day_links = re.findall(r'href="/admin/sinposmart\?fire_day=(\d{4}-\d{2}-\d{2})"', page)
        self.assertEqual(day_links, [fire_day for fire_day, _digest in reports[:7]])

    def test_admin_overlap_manual_confirmation_requires_ack_token_and_syncs_exact_vehicle(self):
        os.environ["WORKER_TOKEN"] = "0123456789abcdef0123456789abcdef"
        task = app_module.AmbulanceReturnRequest.from_dict({
            "task_id": "manual-overlap-api", "created_at": datetime.now().isoformat(),
            "service_type": "disaster", "vehicle_entries": [{"vehicle": "新坡11"}, {"vehicle": "新坡15"}],
        })
        self.store.create(task)
        self.store.update_site_result(task.task_id, app_module.SiteAutomationResult(
            "vehicle_mileage", "里程", "vehicle_mileage_failed", "案件與既有用車時間重疊，停止補登。"), vehicle_key="新坡11")
        self.store.update_site_result(task.task_id, app_module.SiteAutomationResult(
            "vehicle_mileage", "里程", "vehicle_mileage_saved", "原成功"), vehicle_key="新坡15")
        payload = self.store.get(task.task_id)
        app_module.upsert_public_pc_report({"task_id": task.task_id, "task": payload["task"],
            "site_statuses": payload["site_statuses"], "status": "vehicle_mileage_failed", "event_id": "overlap-baseline"})
        body = self.client.get("/admin/disaster").get_data(as_text=True)
        self.assertIn("確認新坡11既有里程", body)
        self.assertNotIn("確認新坡15既有里程", body)
        endpoint = f"/tasks/{task.task_id}/sites/vehicle_mileage/complete"
        data = {"vehicle_key": "新坡11", "return_service": "disaster",
                "confirmation_token": app_module.site_manual_complete_token(task.task_id, "vehicle_mileage", "新坡11")}
        self.assertEqual(409, self.client.post(endpoint, data=data).status_code)
        self.assertEqual(403, self.client.post(endpoint, data=dict(data, confirmation_token="bad", confirmed_existing_mileage="1")).status_code)
        response = self.client.post(endpoint, data=dict(data, confirmed_existing_mileage="1"))
        self.assertEqual(302, response.status_code)
        self.assertTrue(response.headers["Location"].endswith("/admin/disaster"))
        report = app_module.public_pc_report_for_task(task.task_id)
        results = report["site_statuses"]["vehicle_mileage"]["vehicle_results"]
        self.assertEqual("completed_by_user", results["新坡11"]["status"])
        self.assertEqual(payload["site_statuses"]["vehicle_mileage"]["vehicle_results"]["新坡15"], results["新坡15"])
        self.assertIn("PPE", results["新坡11"]["detail"])
        completed = self.store.get(task.task_id)
        self.assertEqual(409, self.client.post(endpoint, data=dict(data, confirmed_existing_mileage="1")).status_code)
        self.assertEqual(completed, self.store.get(task.task_id))

    def test_sinposmart_civilpower_roster_is_read_only_and_requires_sync_authorization(self):
        os.environ["CREDENTIAL_SYNC_TOKEN"] = "test-duty-roster"
        self.assertEqual(self.client.get("/api/sinposmart/civilpower-roster").status_code, 403)
        roster = {"members": [{"member_id": "m1", "name": "測試義消", "unit": "大園救護分隊",
                               "title": "隊員", "password": "must-not-leak"}],
                  "last_success_at": "2026-09-23T09:00:00"}
        with mock.patch.object(app_module, "read_civilpower_roster", return_value=roster), \
                mock.patch.object(app_module, "load_frequent_member_ids", return_value=["m1"]):
            response = self.client.get("/api/sinposmart/civilpower-roster",
                                       headers={"X-Credential-Sync-Token": "test-duty-roster"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["frequent_member_ids"], ["m1"])
        self.assertEqual(response.json["members"][0]["member_id"], "m1")
        self.assertNotIn("password", response.json["members"][0])
        self.assertEqual(self.client.post("/api/sinposmart/civilpower-roster").status_code, 405)

    def setUp(self):
        os.environ["OPEN_LOCAL_BROWSER_ON_RUN"] = "false"
        os.environ["USE_LOCAL_SELENIUM"] = "false"
        self.tmp = tempfile.TemporaryDirectory()
        self.original_worker_token = os.environ.get("WORKER_TOKEN")
        self.original_remote_update_admin_token = os.environ.get("REMOTE_UPDATE_ADMIN_TOKEN")
        self.original_credential_sync_token = os.environ.get("CREDENTIAL_SYNC_TOKEN")
        self.original_credential_sync_ttl = os.environ.get("CREDENTIAL_SYNC_TTL_SECONDS")
        self.original_duty_saved_login_path = os.environ.get("DUTY_SAVED_LOGIN_PATH")
        self.original_duty_saved_login_path_override = os.environ.get("DUTY_SAVED_LOGIN_PATH_OVERRIDE")
        self.original_duty_account = os.environ.get("DUTY_ACCOUNT")
        self.original_duty_password = os.environ.get("DUTY_PASSWORD")
        self.original_desktop_fast_mode = os.environ.get("DESKTOP_FAST_MODE")
        self.original_task_execution_mode = os.environ.get("TASK_EXECUTION_MODE")
        self.original_public_pc_report_enabled = os.environ.get("PUBLIC_PC_REPORT_ENABLED")
        self.original_worker_server_url = os.environ.get("WORKER_SERVER_URL")
        self.original_start_local_case_lookup = app_module.start_local_case_lookup
        self.original_write_case_lookup_request = app_module.write_case_lookup_request
        self.original_local_host_candidates = app_module.local_host_candidates
        self.original_run_case_lookup_query = getattr(app_module, "run_case_lookup_query", None)
        self.original_cleanup_worker_chrome_residue = app_module.cleanup_worker_chrome_residue
        self.original_subprocess_run = getattr(getattr(app_module, "subprocess", subprocess), "run", subprocess.run)
        self.original_query_duty_emergency_cases = selenium_local_module.query_duty_emergency_cases
        os.environ["WORKER_TOKEN"] = ""
        os.environ["REMOTE_UPDATE_ADMIN_TOKEN"] = "test-admin-token"
        os.environ["CREDENTIAL_SYNC_TOKEN"] = ""
        os.environ.pop("CREDENTIAL_SYNC_TTL_SECONDS", None)
        os.environ.pop("DUTY_SAVED_LOGIN_PATH", None)
        os.environ.pop("DUTY_SAVED_LOGIN_PATH_OVERRIDE", None)
        os.environ.pop("DUTY_ACCOUNT", None)
        os.environ.pop("DUTY_PASSWORD", None)
        os.environ["DESKTOP_FAST_MODE"] = "0"
        os.environ["TASK_EXECUTION_MODE"] = "worker_queue"
        os.environ["PUBLIC_PC_REPORT_ENABLED"] = "false"
        os.environ["WORKER_SERVER_URL"] = ""
        self.original_artifacts_dir = app_module.artifacts_dir
        app_module.artifacts_dir = Path(self.tmp.name)
        self.store = JsonTaskStore(Path(self.tmp.name) / "tasks")
        app_module.store = self.store
        app_module.runner = TaskRunner(Path(self.tmp.name), store=self.store)
        app_module.desktop_runner = FakeDesktopRunner(self.store)
        app_module._case_lookup_start_error = ""
        app_module.app.config.update(TESTING=True)
        self.client = app_module.app.test_client()

    def post_remote_update(self):
        return self.client.post(
            "/admin/public-pc/remote-update",
            data={
                "csrf_token": app_module.remote_update_csrf_token(),
                "admin_token": os.environ.get("REMOTE_UPDATE_ADMIN_TOKEN", ""),
            },
        )

    def post_worker_control(self, payload: dict, token: str = "test-token"):
        return self.client.post(
            "/worker/control",
            headers={"X-Worker-Token": token},
            json=payload,
        )

    def _gui_heartbeat_payload(self, **changes):
        from tests.test_sinposmart_backend import DutyGuiHeartbeatTests
        server = self.client.get("/api/sinposmart/identity", headers={
            "X-Credential-Sync-Token": "sync-token"}).get_json()["server"]
        payload = DutyGuiHeartbeatTests.pulse()
        payload["route"]["instance_id"] = server["instance_id"]
        payload.update(changes)
        return payload

    def test_notice_sheet_redirect_resolves_selected_calendar_month_with_server_only_auth(self):
        sheet_id = "verified-monthly-sheet-202610"
        payload = {"status": "success", "year": 2026, "month": 10, "spreadsheetId": sheet_id,
                   "spreadsheetUrl": f"https://docs.google.com/spreadsheets/d/{sheet_id}/edit"}
        with mock.patch.dict(os.environ, {"CREDENTIAL_SYNC_TOKEN": "sync-token", "SINPOSMART_NOTICE_COLLECTION_SYNC_KEY": ""}), \
                mock.patch.object(app_module.urllib.request, "urlopen", return_value=io.BytesIO(json.dumps(payload).encode())) as opened:
            response = self.client.get("/admin/sinposmart/notices/spreadsheet?notice_day=2026-10-24")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.location, payload["spreadsheetUrl"])
        sent = opened.call_args.args[0]
        body = json.loads(sent.data)
        self.assertEqual((body["action"], body["year"], body["month"]), ("getMonthlySpreadsheetLink", 2026, 10))
        self.assertEqual(len(body["sync_key"]), 64)
        self.assertNotIn("sync-token", sent.full_url + response.location + response.get_data(as_text=True))
        self.assertEqual(opened.call_args.kwargs["timeout"], 15)

    def test_notice_sheet_redirect_rejects_unverified_url_identity_month_and_payload(self):
        sheet_id = "verified-monthly-sheet-202610"
        valid = {"status": "success", "year": 2026, "month": 10, "spreadsheetId": sheet_id,
                 "spreadsheetUrl": f"https://docs.google.com/spreadsheets/d/{sheet_id}/edit"}
        invalid = [{**valid, "spreadsheetUrl": url} for url in (
            "https://evil.example/", "javascript:alert(1)",
            "https://docs.google.com.evil.example/spreadsheets/d/verified-monthly-sheet-202610/edit",
            "https://user:secret@docs.google.com/spreadsheets/d/verified-monthly-sheet-202610/edit",
            valid["spreadsheetUrl"] + "?token=private", valid["spreadsheetUrl"] + "#private")]
        invalid += [{**valid, "month": 11}, {**valid, "year": True}, {**valid, "spreadsheetId": "different-sheet-id"}, [], {}, {"status": "error", "error": []}, {"status": "error", "error": {}}]
        for payload in invalid:
            with self.subTest(payload=payload), mock.patch.dict(os.environ, {"CREDENTIAL_SYNC_TOKEN": "sync-token", "SINPOSMART_NOTICE_COLLECTION_SYNC_KEY": ""}), \
                    mock.patch.object(app_module.urllib.request, "urlopen", return_value=io.BytesIO(json.dumps(payload).encode())):
                response = self.client.get("/admin/sinposmart/notices/spreadsheet?notice_day=2026-10-24")
                self.assertEqual(response.status_code, 502)
                self.assertIsNone(response.location)

    def test_notice_sheet_redirect_distinguishes_missing_ambiguous_and_transport_failure(self):
        for error, status in (("spreadsheet_not_found", 404), ("ambiguous_spreadsheet", 409),
                              ("invalid_spreadsheet", 409), ("lookup_failed", 502), ("unauthorized", 502)):
            with self.subTest(error=error), mock.patch.dict(os.environ, {"CREDENTIAL_SYNC_TOKEN": "sync-token", "SINPOSMART_NOTICE_COLLECTION_SYNC_KEY": ""}), \
                    mock.patch.object(app_module.urllib.request, "urlopen", return_value=io.BytesIO(json.dumps({"status": "error", "error": error}).encode())):
                response = self.client.get("/admin/sinposmart/notices/spreadsheet?notice_day=2026-10-24")
                self.assertEqual(response.status_code, status)
                self.assertIsNone(response.location)
        for failure in (urllib.error.URLError("private-secret"), http.client.BadStatusLine("private-secret"),
                        http.client.IncompleteRead(b"private-secret", 30)):
            with self.subTest(failure=type(failure).__name__), mock.patch.dict(os.environ, {"CREDENTIAL_SYNC_TOKEN": "sync-token", "SINPOSMART_NOTICE_COLLECTION_SYNC_KEY": ""}), \
                    mock.patch.object(app_module.urllib.request, "urlopen", side_effect=failure):
                response = self.client.get("/admin/sinposmart/notices/spreadsheet?notice_day=2026-10-24")
                self.assertEqual(response.status_code, 502)
                self.assertNotIn("private-secret", response.get_data(as_text=True))

    def test_notice_sheet_redirect_invalid_date_or_missing_notice_auth_makes_no_request(self):
        with mock.patch.object(app_module.urllib.request, "urlopen") as opened, \
                mock.patch.dict(os.environ, {"CREDENTIAL_SYNC_TOKEN": "", "WORKER_TOKEN": "worker-only", "SINPOSMART_NOTICE_COLLECTION_SYNC_KEY": ""}):
            for day in ("bad", "2026-02-30", "20261024", "2026-10-24T00:00:00"):
                self.assertEqual(self.client.get("/admin/sinposmart/notices/spreadsheet", query_string={"notice_day": day}).status_code, 400)
            self.assertEqual(self.client.get("/admin/sinposmart/notices/spreadsheet?notice_day=2026-10-24").status_code, 503)
            opened.assert_not_called()

    def test_notice_sheet_redirect_default_uses_taipei_calendar_and_explicit_notice_auth(self):
        sheet_id = "verified-monthly-sheet-202601"
        payload = {"status": "success", "year": 2026, "month": 1, "spreadsheetId": sheet_id,
                   "spreadsheetUrl": f"https://docs.google.com/spreadsheets/d/{sheet_id}/edit"}
        with mock.patch.dict(os.environ, {"CREDENTIAL_SYNC_TOKEN": "", "SINPOSMART_NOTICE_COLLECTION_SYNC_KEY": "notice-key"}), \
                mock.patch.object(app_module, "datetime", wraps=datetime) as clock, \
                mock.patch.object(app_module.urllib.request, "urlopen", return_value=io.BytesIO(json.dumps(payload).encode())) as opened:
            clock.now.return_value = datetime(2026, 1, 1, 0, 10, tzinfo=timezone(timedelta(hours=8)))
            response = self.client.get("/admin/sinposmart/notices/spreadsheet")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(clock.now.call_args.args[0].utcoffset(None), timedelta(hours=8))
        self.assertEqual(json.loads(opened.call_args.args[0].data), {
            "action": "getMonthlySpreadsheetLink", "year": 2026, "month": 1, "sync_key": "notice-key"})
        self.assertNotIn("notice-key", response.get_data(as_text=True))
        self.assertEqual(response.headers["Cache-Control"], "no-store")

    def test_notice_sheet_redirect_rejects_oversize_or_non_json_without_disclosure(self):
        for raw in (b"not-json private-secret", b"\xff", b" " * 65537):
            with self.subTest(length=len(raw)), mock.patch.dict(os.environ, {"CREDENTIAL_SYNC_TOKEN": "sync-token", "SINPOSMART_NOTICE_COLLECTION_SYNC_KEY": ""}), \
                    mock.patch.object(app_module.urllib.request, "urlopen", return_value=io.BytesIO(raw)):
                response = self.client.get("/admin/sinposmart/notices/spreadsheet?notice_day=2026-10-24")
                self.assertEqual(response.status_code, 502)
                self.assertNotIn("private-secret", response.get_data(as_text=True))

    def test_gui_heartbeat_requires_sync_identity_auth_and_strict_small_body(self):
        self.assertEqual(self.client.get("/api/sinposmart/identity").status_code, 403)
        self.assertEqual(self.client.post("/api/sinposmart/heartbeat", json={}).status_code, 403)
        os.environ["CREDENTIAL_SYNC_TOKEN"] = "sync-token"
        os.environ["WORKER_TOKEN"] = "worker-token"
        wrong = self.client.get("/api/sinposmart/identity", headers={"X-Worker-Token": "worker-token"})
        self.assertEqual(wrong.status_code, 403)
        headers = {"X-Credential-Sync-Token": "sync-token"}
        payload = self._gui_heartbeat_payload()
        response = self.client.post("/api/sinposmart/heartbeat", headers=headers, json=payload)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.get_json()["accepted"])
        self.assertEqual(response.get_json()["server"]["instance_id"], payload["route"]["instance_id"])
        for invalid in ([], {**payload, "password": "private"}, {**payload, "sequence": True}):
            self.assertEqual(self.client.post("/api/sinposmart/heartbeat", headers=headers, json=invalid).status_code, 400)
        oversized = self.client.post("/api/sinposmart/heartbeat", headers=headers,
                                     data=" " * 4097, content_type="application/json")
        self.assertEqual(oversized.status_code, 413)
        encoded = json.dumps(payload).encode("utf-8")
        at_limit = self.client.post("/api/sinposmart/heartbeat", headers=headers,
                                    data=encoded + b" " * (4096 - len(encoded)), content_type="application/json")
        self.assertEqual(at_limit.status_code, 200)
        self.assertFalse(at_limit.get_json()["accepted"])
        self.assertNotIn("private", app_module.duty_gui_heartbeat_store().path.read_text(encoding="utf-8"))

    def test_gui_heartbeat_health_never_claims_expires_or_changes_control_and_events(self):
        os.environ["CREDENTIAL_SYNC_TOKEN"] = "sync-token"
        command = {"request_id": "dddddddd-dddd-4ddd-8ddd-dddddddddddd", "target": "duty_gui",
                   "status": "pending", "requested_at": "2020-01-01T00:00:00", "updated_at": "2020-01-01T00:00:00",
                   "worker_id": "", "installed_version": "", "detail": "private detail"}
        path = app_module.remote_update_command_file("duty_gui")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(command), encoding="utf-8")
        before = path.read_bytes()
        response = self.client.post("/api/sinposmart/heartbeat", headers={"X-Credential-Sync-Token": "sync-token"},
                                    json=self._gui_heartbeat_payload())
        self.assertEqual(response.status_code, 200)
        health = self.client.get("/api/sinposmart/health")
        self.assertEqual(health.status_code, 200)
        self.assertEqual(health.headers["Cache-Control"], "no-store")
        view = health.get_json()
        self.assertTrue(view["gui"]["alive"])
        self.assertFalse(view["installer"]["alive"])
        self.assertFalse(view["installation"]["verified"])
        self.assertNotIn("private", health.data.decode("utf-8"))
        self.assertEqual(path.read_bytes(), before)
        self.assertFalse((app_module.artifacts_dir / "sinposmart").exists())

    def test_gui_installation_proof_requires_request_exit_version_and_live_gui(self):
        os.environ["CREDENTIAL_SYNC_TOKEN"] = "sync-token"
        headers = {"X-Credential-Sync-Token": "sync-token"}
        request_id = "dddddddd-dddd-4ddd-8ddd-dddddddddddd"
        pulse = self._gui_heartbeat_payload(update_request_id=request_id)
        self.client.post("/api/sinposmart/heartbeat", headers=headers, json=pulse)
        command = {"request_id": request_id, "target": "duty_gui", "status": "completed",
                   "exit_code": 0, "worker_id": "SP-TEST", "installed_version": pulse["app_version"]}
        path = app_module.remote_update_command_file("duty_gui")
        for changes, verified in (({}, True), ({"exit_code": None}, False), ({"exit_code": True}, False),
                                  ({"status": "applying"}, False), ({"installed_version": "2026.10.18.1400"}, False),
                                  ({"request_id": "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee"}, False)):
            with self.subTest(changes=changes):
                path.write_text(json.dumps({**command, **changes}), encoding="utf-8")
                self.assertEqual(self.client.get("/api/sinposmart/health").get_json()["installation"]["verified"], verified)

    def test_gui_liveness_is_visible_without_business_events_and_poll_failure_clears_online(self):
        os.environ["REMOTE_UPDATE_ADMIN_TOKEN"] = ""
        with mock.patch.object(app_module, "sinposmart_admin_version_info", return_value={}):
            body = self.client.get("/admin/sinposmart").data.decode("utf-8")
        self.assertIn('aria-label="值班台存活狀態"', body)
        self.assertIn("尚未收到心跳／狀態未知", body)
        for title in ("公務電腦狀態", "更新安裝器"):
            self.assertIn(title, body)
        self.assertNotIn('data-health-status="worker"', body)
        self.assertNotIn("救護 Worker", body)
        self.assertNotIn("!health.worker", body)
        self.assertIn('fetch("/api/sinposmart/health"', body)
        self.assertIn("setInterval(refreshHealth, 10000)", body)
        self.assertIn("狀態未知／重新連線中", body)
        self.assertIn('endsWith(".last_known_label")', body)
        self.assertIn("以下為最後回報", body)
        self.assertNotIn(".innerHTML", body)

    def test_admin_status_uses_shared_layout_without_mixing_update_targets(self):
        os.environ["WORKER_TOKEN"] = "test-token"
        for route in ("/admin/sinposmart", "/admin/ems", "/admin/disaster"):
            with self.subTest(route=route):
                body = html.unescape(self.client.get(route).data.decode("utf-8"))
                overview_class = "system-overview-card"
                self.assertIn(f'<section class="{overview_class}" aria-label="系統狀態">', body)
                self.assertIn('href="/static/admin-system-status.css"', body)
                self.assertIn('class="system-health-card', body)
                self.assertIn('class="remote-update-secret"', body)
                if route == "/admin/sinposmart":
                    self.assertIn('action="/admin/sinposmart/remote-update"', body)
                    self.assertIn('name="fire_day"', body)
                    self.assertNotIn('name="target" value="ambulance_worker"', body)
                else:
                    self.assertIn('action="/admin/public-pc/remote-update"', body)
                    self.assertIn('name="target" value="ambulance_worker"', body)
                    self.assertIn(f'name="return_service" value="{route.rsplit("/", 1)[-1]}"', body)

    def test_duty_status_shares_rescue_card_structure_and_visible_update_controls(self):
        os.environ["WORKER_TOKEN"] = "test-token"
        with mock.patch.object(app_module, "package_version", return_value="2026.10.18.2100"):
            body = self.client.get("/admin/sinposmart").get_data(as_text=True)
        self.assertEqual(self.client.get("/api/sinposmart/health").get_json()["installer"]["status_label"], "未執行更新")
        cards = re.findall(r'<section class="system-health-card".*?</section>', body, re.S)
        self.assertEqual(len(cards), 1)
        card = cards[0]
        detail = re.search(r'<details class="system-health-details">(.*?)</details>', card, re.S)
        self.assertIsNotNone(detail)
        primary = card[:detail.start()]
        self.assertIn("公務電腦狀態", primary)
        self.assertIn("NAS 後台版本：2026.10.18.2100", primary)
        for key in ("gui", "installer"):
            self.assertIn(f'data-health-status="{key}"', primary)
            self.assertIn(f'data-health-field="{key}.instance_id"', detail.group(1))
            self.assertIn(f'data-health-field="{key}.phase_label"', detail.group(1))
        for field in ("gui.app_version", "gui.login_label", "gui.last_seen_label", "installer.progress_label"):
            self.assertIn(f'data-health-field="{field}"', primary)
        self.assertIn("未執行更新", primary)
        diagnostics = re.search(r'<details class="installer-diagnostics"([^>]*)>(.*?)</details>', card, re.S)
        self.assertIsNotNone(diagnostics)
        self.assertNotRegex(diagnostics.group(1), r'\bopen\b')
        for field in ("installer.instance_id", "installer.update_request_id", "installer.phase_label"):
            self.assertIn(f'data-health-field="{field}"', diagnostics.group(2))
        for field in ("installer.result_label", "installer.target_version", "installer.last_seen_label"):
            self.assertIn(f'data-health-field="{field}"', card[:diagnostics.start()])
        self.assertIn('data-health-field="gui.workstation" data-health-empty="尚未辨識"', primary)
        self.assertNotIn("system-overview-card--compact", body)
        self.assertNotIn("system-update-details", body)
        update = re.search(r'<section class="remote-update-card".*?</section>', body, re.S).group(0)
        for field in ("csrf_token", "fire_day", "admin_token"):
            self.assertIn(f'name="{field}"', update)
        self.assertIn('action="/admin/sinposmart/remote-update"', update)
        fields = re.findall(r'data-health-field="([^"]+)"', body)
        self.assertEqual(len(fields), len(set(fields)))
        rescue = self.client.get("/admin/ems").get_data(as_text=True)
        self.assertEqual(len(re.findall(r'<section class="system-health-card"', rescue)), 1)
        self.assertIn('<section class="system-overview-card" aria-label="系統狀態">', rescue)

    def test_duty_heartbeat_page_and_poll_use_taipei_labels_across_midnight(self):
        from tests.test_sinposmart_backend import DutyGuiHeartbeatTests
        received = datetime(2026, 10, 24, 18, 40, 10, tzinfo=timezone.utc)
        started = received - timedelta(seconds=10)
        store = app_module.duty_gui_heartbeat_store()
        for component in ("gui", "installer"):
            fields = {"component": component, "process_started_at": started.isoformat()}
            if component == "installer":
                fields.update(login_state="unknown", update_request_id="dddddddd-dddd-4ddd-8ddd-dddddddddddd")
            store.upsert(DutyGuiHeartbeatTests.pulse(**fields),
                         server_instance_id=DutyGuiHeartbeatTests.SERVER, now=received)
        persisted = store.path.read_bytes()
        with mock.patch.object(app_module, "sinposmart_admin_version_info", return_value={}):
            body = self.client.get("/admin/sinposmart").get_data(as_text=True)
        health = self.client.get("/api/sinposmart/health").get_json()
        for component in ("gui", "installer"):
            for field, expected in (("last_seen_label", "2026-10-25 02:40:10"),
                                    ("process_started_label", "2026-10-25 02:40:00")):
                self.assertEqual(health[component][field], expected)
                self.assertRegex(body, rf'data-health-field="{component}\.{field}"[^>]*>{expected}</span>')
            for raw_field in ("last_seen_at", "process_started_at"):
                self.assertNotIn(f'data-health-field="{component}.{raw_field}"', body)
            self.assertEqual(health[component]["last_seen_at"], received.isoformat(timespec="seconds"))
            self.assertEqual(health[component]["process_started_at"], started.isoformat(timespec="seconds"))
        self.assertIn("最後心跳（台灣時間）", body)
        self.assertEqual(store.path.read_bytes(), persisted)

    def test_admin_status_active_updates_disable_both_password_and_submit(self):
        os.environ["WORKER_TOKEN"] = "test-token"
        self.post_remote_update()
        self.client.post("/admin/sinposmart/remote-update", data={
            "csrf_token": app_module.remote_update_csrf_token(), "admin_token": "test-admin-token",
        })
        for route in ("/admin/sinposmart", "/admin/ems"):
            with self.subTest(route=route):
                body = self.client.get(route).data.decode("utf-8")
                self.assertRegex(body, r'<input class="remote-update-secret"[^>]* required disabled>')
                self.assertRegex(body, r'<button[^>]*type="submit"[^>]* disabled aria-disabled="true">')
                self.assertIn("更新命令進行中", body)

    def test_gui_heartbeat_store_unavailable_is_safe_503(self):
        os.environ["CREDENTIAL_SYNC_TOKEN"] = "sync-token"
        payload = self._gui_heartbeat_payload()
        with mock.patch.object(app_module.DutyGuiHeartbeatStore, "upsert", side_effect=OSError("private /path token=value")):
            response = self.client.post("/api/sinposmart/heartbeat", headers={"X-Credential-Sync-Token": "sync-token"}, json=payload)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.get_json(), {"ok": False, "error": "heartbeat_unavailable"})

    def test_worker_installation_requires_matching_receipt_and_fresh_verified_heartbeat(self):
        import hashlib

        now = datetime.now().replace(microsecond=0)
        stamp = lambda offset: (now + timedelta(seconds=offset)).isoformat()
        worker = self._valid_control_payload(route={"name": "lan", "identity_status": "verified"})
        worker["process_started_at"] = stamp(-2)
        receipt = dict(request_id="synthetic-request", target="ambulance_worker", status="completed",
                       requested_at=stamp(-10), completed_at=stamp(-3), worker_id=worker["worker_id"],
                       installed_version=worker["package_version"], exit_code=0)
        path = app_module.remote_update_command_file()
        for changes, heartbeat, offset, expected in [
            ({}, {}, 0, True),
            ({}, {"process_started_at": (now - timedelta(hours=8, seconds=2)).isoformat() + "+00:00"}, 0, True),
            ({"exit_code": False}, {}, 0, False),
            ({"status": "pending"}, {}, 0, False),
            ({"worker_id": "other"}, {}, 0, False),
            ({"installed_version": "old"}, {}, 0, False),
            ({"completed_at": stamp(5)}, {}, 0, False),
            ({"completed_at": "invalid"}, {}, 0, False),
            ({}, {"route": {"identity_status": "unverified"}}, 0, False),
            ({}, {"process_started_at": stamp(-30)}, 0, False),
            ({}, {"state": "starting"}, 0, False),
            ({"requested_at": stamp(-300), "completed_at": stamp(-200)}, {"process_started_at": stamp(-210)}, -120, False),
        ]:
            with self.subTest(changes=changes, heartbeat=heartbeat, offset=offset):
                app_module._upsert_worker_heartbeat_unlocked({**worker, **heartbeat}, now + timedelta(seconds=offset))
                app_module.write_json_atomic(path, {**receipt, **changes})
                before = path.read_bytes()
                with mock.patch.object(app_module, "_archive_remote_update_diagnostics",
                                       side_effect=AssertionError("health check must not save diagnostics")):
                    public = self.client.get("/api/sinposmart/health").get_json()["worker"]
                self.assertIs(public["installation_confirmed"], expected)
                self.assertEqual(public["installation_ref"], hashlib.sha256(b"synthetic-request").hexdigest()[:16])
                self.assertNotIn("synthetic-request", str(public))
                self.assertNotIn(worker["worker_id"], str(public))
                self.assertEqual(path.read_bytes(), before)

    def test_gui_health_worker_and_business_events_are_independent_sources(self):
        worker = self._valid_control_payload()
        app_module._upsert_worker_heartbeat_unlocked(worker, datetime.now())
        app_module.sinposmart_store().upsert_event({"event_id": "old-business", "record_type": "login",
                                                  "occurred_at": datetime.now().isoformat(),
                                                  "snapshot": {"app_version": "2026.10.18.1350"}})
        view = self.client.get("/api/sinposmart/health").get_json()
        self.assertEqual(view["worker"]["status_label"], "在線")
        self.assertFalse(view["gui"]["alive"])
        self.assertFalse(view["installer"]["alive"])
        self.assertIn("狀態未知", view["gui"]["status_label"])

    def _valid_control_payload(self, *, route: dict | None = None) -> dict:
        return {
            "worker_id": "PC-01",
            "package_version": "2026.07.15.1326",
            "pid": 321,
            "process_started_at": "2026-07-15T15:00:00",
            "execution_mode": "gui",
            "package_path": "C:/Ambulance/WinPython_公務電腦使用包",
            "state": "idle",
            "activity": "",
            "busy_reason": "",
            "route": route or {"name": "lan", "identity_status": "unverified", "instance_id": ""},
        }

    def _create_legacy_public_pc_task(self, task_id: str) -> dict:
        request = AmbulanceReturnRequest(
            task_id=task_id,
            created_at=datetime.now(),
            raw_text="",
            vehicle="新坡92",
        )
        payload = self.store.create(request)
        payload["overall_status"] = "desktop_fast_completed_with_errors"
        payload["site_statuses"]["duty_work_log"].update(
            status="duty_work_log_waiting_confirmation",
            detail="waiting_confirmation: 已按下儲存，但未收到儲存成功回應；請人工確認。",
        )
        self.store.save_payload(task_id, payload)
        return self.store.get(task_id)

    def tearDown(self):
        app_module.runner.wait_for_idle()
        app_module.desktop_runner.wait_for_idle()
        app_module.artifacts_dir = self.original_artifacts_dir
        if self.original_worker_token is None:
            os.environ.pop("WORKER_TOKEN", None)
        else:
            os.environ["WORKER_TOKEN"] = self.original_worker_token
        if self.original_remote_update_admin_token is None:
            os.environ.pop("REMOTE_UPDATE_ADMIN_TOKEN", None)
        else:
            os.environ["REMOTE_UPDATE_ADMIN_TOKEN"] = self.original_remote_update_admin_token
        if self.original_desktop_fast_mode is None:
            os.environ.pop("DESKTOP_FAST_MODE", None)
        else:
            os.environ["DESKTOP_FAST_MODE"] = self.original_desktop_fast_mode
        if self.original_task_execution_mode is None:
            os.environ.pop("TASK_EXECUTION_MODE", None)
        else:
            os.environ["TASK_EXECUTION_MODE"] = self.original_task_execution_mode
        if self.original_public_pc_report_enabled is None:
            os.environ.pop("PUBLIC_PC_REPORT_ENABLED", None)
        else:
            os.environ["PUBLIC_PC_REPORT_ENABLED"] = self.original_public_pc_report_enabled
        self._restore_env("WORKER_SERVER_URL", self.original_worker_server_url)
        app_module.start_local_case_lookup = self.original_start_local_case_lookup
        app_module.write_case_lookup_request = self.original_write_case_lookup_request
        app_module.local_host_candidates = self.original_local_host_candidates
        if self.original_run_case_lookup_query is None:
            if hasattr(app_module, "run_case_lookup_query"):
                delattr(app_module, "run_case_lookup_query")
        else:
            app_module.run_case_lookup_query = self.original_run_case_lookup_query
        app_module.cleanup_worker_chrome_residue = self.original_cleanup_worker_chrome_residue
        if hasattr(app_module, "subprocess"):
            app_module.subprocess.run = self.original_subprocess_run
        app_module._case_lookup_start_error = ""
        selenium_local_module.query_duty_emergency_cases = self.original_query_duty_emergency_cases
        self._restore_env("CREDENTIAL_SYNC_TOKEN", self.original_credential_sync_token)
        self._restore_env("CREDENTIAL_SYNC_TTL_SECONDS", self.original_credential_sync_ttl)
        self._restore_env("DUTY_SAVED_LOGIN_PATH", self.original_duty_saved_login_path)
        self._restore_env("DUTY_SAVED_LOGIN_PATH_OVERRIDE", self.original_duty_saved_login_path_override)
        self._restore_env("DUTY_ACCOUNT", self.original_duty_account)
        self._restore_env("DUTY_PASSWORD", self.original_duty_password)
        self.tmp.cleanup()

    def _restore_env(self, name: str, value: str | None) -> None:
        if value is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = value

    def create_saved_mileage_reference(self, task_request):
        payload = self.store.create(task_request)
        self.store.update_site_result(task_request.task_id, app_module.SiteAutomationResult(
            "vehicle_mileage", "里程", "vehicle_mileage_saved", "里程已回查確認"))
        return payload

    def valid_task_data(self, **overrides):
        data = {
            "case_id": "case-test-001",
            "vehicle": "\u65b0\u576191",
            "driver": "\u66fe\u5f65\u7db8",
            "mileage": "12345",
            "case_date": "2026-06-07",
            "case_time": "1024",
            "return_date": "2026-06-07",
            "return_time": "1119",
            "case_address": "\u6843\u5712\u5e02\u89c0\u97f3\u5340\u4e2d\u5c71\u8def1\u865f",
            "case_reason": "\u6025\u75c5",
            "patient_summary": "\u7537\u4e00\u540d",
            "consumables": "\u6843-\u53e3\u7f69(\u7247)=2",
        }
        data.update(overrides)
        return data

    def rendered_form_errors(self, response):
        initial_errors = re.search(r"const initialErrors = (.+);", response.get_data(as_text=True))
        self.assertIsNotNone(initial_errors)
        return json.loads(initial_errors.group(1))

    def import_case_for_form(self, case: dict) -> None:
        cases_dir = app_module.artifacts_dir / "cases"
        cases_dir.mkdir(parents=True, exist_ok=True)
        app_module.write_json_atomic(
            cases_dir / "latest.json",
            {
                "status": "cases_loaded",
                "updated_at": "2026-06-03T08:00:00",
                "cases": [case],
            },
        )
        response = self.client.post("/cases/import", data={"case_id": case["case_id"]}, follow_redirects=False)
        self.assertEqual(response.status_code, 302)

    def credential_sync_payload(self) -> dict:
        return {
            "sync_code": "sync-test-1",
            "user_id": "user9",
            "accounts": [
                {"actor_no": "8", "name": "王小明", "user_id": "user8", "password": "pass8"},
                {"actor_no": "9", "user_id": "user9", "password": "pass9"},
            ],
        }

    def test_credential_sync_endpoint_requires_source_token(self):
        os.environ["CREDENTIAL_SYNC_TOKEN"] = "sync-token"

        response = self.client.post("/api/credential-sync", json=self.credential_sync_payload())

        self.assertEqual(response.status_code, 403)

    def test_credential_sync_rejects_short_worker_secret_without_persisting_plaintext(self):
        os.environ["CREDENTIAL_SYNC_TOKEN"] = "sync-token"
        os.environ["WORKER_TOKEN"] = "short-worker-token"

        response = self.client.post(
            "/api/credential-sync",
            json=self.credential_sync_payload(),
            headers={"X-Credential-Sync-Token": "sync-token"},
        )

        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.get_json()["error"], "credential_sealing_unavailable")
        self.assertFalse(app_module.credential_sync_relay_file().exists())

    def test_credential_sync_default_ttl_is_fifteen_minutes(self):
        os.environ.pop("CREDENTIAL_SYNC_TTL_SECONDS", None)

        self.assertEqual(app_module.credential_sync_ttl_seconds(), 900)

    def test_credential_sync_relay_rejects_oversized_file_before_json_read(self):
        path = app_module.credential_sync_relay_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x" * (app_module.MAX_CREDENTIAL_RELAY_FILE_BYTES + 1))

        with mock.patch.object(
            Path,
            "read_text",
            side_effect=AssertionError("oversized relay must not be read into memory"),
        ):
            self.assertEqual(app_module.read_credential_sync_relay(), {})

        self.assertFalse(path.exists())

    def test_verification_status_only_updates_admin_without_relay_or_account_overwrite(self):
        os.environ["CREDENTIAL_SYNC_TOKEN"] = "sync-token"
        account = dict(name="測試人員", actor_no="08", duty_pc_save_status="saved")
        body = dict(verification_status="saved", name="測試人員", actor_no="8", observed_at=100)
        headers = {"X-Credential-Sync-Token": "sync-token"}
        endpoint = "/api/credential-sync"
        view = lambda: app_module.credential_sync_admin_view()["accounts"][0]
        self.assertEqual(self.client.post(endpoint, json=body).status_code, 403)
        for invalid in (dict(body, password="forbidden"), dict(body, verification_status="secret"),
                        dict(body, actor_no=""), dict(body, observed_at=True)):
            self.assertEqual(self.client.post(endpoint, json=invalid, headers=headers).status_code, 400)
        self.assertEqual(self.client.post(endpoint, json=body, headers=headers).status_code, 200)
        record = dict(request_id="fixture", created_at="2026-12-29T12:00:00", account_profiles=[account])
        app_module._record_credential_sync_attempt_unlocked(record)
        app_module._record_credential_sync_result_unlocked(record, "saved")
        self.assertEqual(view()["verification_label"], "已儲存")
        self.client.post(endpoint, json=dict(body, name="其他人員", observed_at=110), headers=headers)
        self.assertEqual(view()["verification_label"], "未回報")
        self.client.post(endpoint, json=dict(body, verification_status="not_saved", observed_at=120), headers=headers)
        self.client.post(endpoint, json=body, headers=headers)
        self.assertEqual(view()["verification_label"], "未儲存")
        self.assertEqual(view()["last_status"], "saved")
        self.assertEqual(view()["duty_pc_save_status"], "saved")
        self.assertFalse(app_module.credential_sync_relay_file().exists())

    def test_credential_sync_endpoint_queues_for_worker_without_local_save(self):
        os.environ["CREDENTIAL_SYNC_TOKEN"] = "sync-token"
        worker_token = "0123456789abcdef0123456789abcdef"
        os.environ["WORKER_TOKEN"] = worker_token
        saved_login = Path(self.tmp.name) / "nas_should_not_save.json"
        os.environ["DUTY_SAVED_LOGIN_PATH"] = str(saved_login)
        os.environ["DUTY_SAVED_LOGIN_PATH_OVERRIDE"] = "1"

        response = self.client.post(
            "/api/credential-sync",
            json=self.credential_sync_payload(),
            headers={"X-Credential-Sync-Token": "sync-token"},
        )
        response_body = response.data.decode("utf-8")
        relay_path = app_module.credential_sync_relay_file()
        relay_text = relay_path.read_text(encoding="utf-8")
        record = json.loads(relay_text)

        self.assertEqual(response.status_code, 200)
        self.assertNotIn("pass9", response_body)
        self.assertEqual(response.get_json()["ack_id"], "sync-test-1")
        self.assertEqual(response.get_json()["count"], 2)
        self.assertTrue(response.get_json()["queued"])
        self.assertEqual(record["status"], "pending")
        self.assertEqual(record["account_count"], 2)
        self.assertNotIn("selected_user_id", record)
        self.assertNotIn("payload", record)
        self.assertIn("sealed_payload", record)
        self.assertNotIn("pass8", relay_text)
        self.assertNotIn("pass9", relay_text)
        self.assertFalse(saved_login.exists())

        worker_response = self.client.get("/worker/credential-sync", headers={"X-Worker-Token": worker_token})
        worker_payload = worker_response.get_json()["request"]
        self.assertEqual(worker_response.status_code, 200)
        self.assertEqual(worker_payload["request_id"], "sync-test-1")
        self.assertNotIn("payload", worker_payload)
        self.assertEqual(
            open_credential_payload(worker_payload["sealed_payload"], worker_token)["accounts"][1]["password"],
            "pass9",
        )

        ack_response = self.client.post(
            "/worker/credential-sync/sync-test-1/ack",
            json={"status": "saved", "detail": "saved"},
            headers={"X-Worker-Token": worker_token},
        )
        self.assertEqual(ack_response.status_code, 200)
        self.assertFalse(relay_path.exists())

        empty_response = self.client.get("/worker/credential-sync", headers={"X-Worker-Token": worker_token})
        self.assertIsNone(empty_response.get_json()["request"])

    def test_credential_sync_failed_ack_retains_pending_request_without_plaintext(self):
        worker_token = "0123456789abcdef0123456789abcdef"
        os.environ["CREDENTIAL_SYNC_TOKEN"] = "sync-token"
        os.environ["WORKER_TOKEN"] = worker_token
        queued = self.client.post(
            "/api/credential-sync",
            json=self.credential_sync_payload(),
            headers={"X-Credential-Sync-Token": "sync-token"},
        )
        self.assertEqual(queued.status_code, 200)

        failed = self.client.post(
            "/worker/credential-sync/sync-test-1/ack",
            json={"status": "failed", "detail": "disk busy"},
            headers={"X-Worker-Token": worker_token},
        )
        record = app_module.read_credential_sync_relay()
        raw = app_module.credential_sync_relay_file().read_text(encoding="utf-8")

        self.assertEqual(failed.status_code, 200)
        self.assertTrue(failed.get_json()["retained"])
        self.assertEqual(record["status"], "pending")
        self.assertEqual(record["attempt_count"], 1)
        self.assertEqual(record["last_error_code"], "worker_save_failed")
        self.assertNotIn("disk busy", record["last_error"])
        self.assertNotIn("disk busy", raw)
        self.assertIn("sealed_payload", record)
        self.assertNotIn("pass8", raw)
        self.assertNotIn("pass9", raw)

    def test_credential_sync_retains_consecutive_logins_until_each_worker_ack(self):
        worker_token = "0123456789abcdef0123456789abcdef"
        os.environ["CREDENTIAL_SYNC_TOKEN"] = "sync-token"
        os.environ["WORKER_TOKEN"] = worker_token
        source_headers = {"X-Credential-Sync-Token": "sync-token"}
        worker_headers = {"X-Worker-Token": worker_token}

        for request_id, actor in (("fixture-first", "12"), ("fixture-second", "18")):
            payload = {
                "sync_code": request_id,
                "accounts": [{"actor_no": actor, "user_id": f"fixture{actor}", "password": "fixture-password",
                              "name": f"人員{actor}", "duty_pc_save_status": "saved"}],
            }
            self.assertEqual(self.client.post("/api/credential-sync", json=payload, headers=source_headers).status_code, 200)

        for request_id in ("fixture-first", "fixture-second"):
            received = self.client.get("/worker/credential-sync", headers=worker_headers).get_json()["request"]
            self.assertEqual(received["request_id"], request_id)
            response = self.client.post(f"/worker/credential-sync/{request_id}/ack", headers=worker_headers)
            self.assertEqual(response.status_code, 200)
        self.assertIsNone(self.client.get("/worker/credential-sync", headers=worker_headers).get_json()["request"])
        accounts = app_module.credential_sync_admin_view()["accounts"]
        self.assertEqual([(row["actor_no"], row["last_status"]) for row in accounts], [("12", "saved"), ("18", "saved")])

    def test_credential_sync_old_ack_does_not_complete_same_accounts_newer_request(self):
        worker_token = "0123456789abcdef0123456789abcdef"
        os.environ["CREDENTIAL_SYNC_TOKEN"] = "sync-token"
        os.environ["WORKER_TOKEN"] = worker_token
        source_headers = {"X-Credential-Sync-Token": "sync-token"}
        worker_headers = {"X-Worker-Token": worker_token}
        payload = self.credential_sync_payload()
        for request_id in ("fixture-original", "fixture-newer"):
            payload["sync_code"] = request_id
            self.assertEqual(self.client.post("/api/credential-sync", json=payload, headers=source_headers).status_code, 200)

        response = self.client.post("/worker/credential-sync/fixture-original/ack", headers=worker_headers)
        self.assertEqual(response.status_code, 200)
        accounts = app_module.credential_sync_admin_view()["accounts"]
        self.assertTrue(accounts)
        self.assertEqual({row["last_status"] for row in accounts}, {"pending"})

    def test_credential_sync_full_queue_and_duplicate_keep_existing_request(self):
        worker_token = "0123456789abcdef0123456789abcdef"
        os.environ["CREDENTIAL_SYNC_TOKEN"] = "sync-token"
        os.environ["WORKER_TOKEN"] = worker_token
        source_headers = {"X-Credential-Sync-Token": "sync-token"}
        payload = self.credential_sync_payload()
        request_id = payload["sync_code"]
        with mock.patch.object(app_module, "MAX_PENDING_CREDENTIAL_SYNC_REQUESTS", 1):
            for _ in range(2):
                response = self.client.post("/api/credential-sync", json=payload, headers=source_headers)
                self.assertEqual(response.status_code, 200)
            payload["sync_code"] = "fixture-overflow"
            response = self.client.post("/api/credential-sync", json=payload, headers=source_headers)
            self.assertEqual(response.status_code, 503)
            self.assertEqual(response.get_json()["error"], "credential_sync_queue_full")

        self.assertEqual(app_module.read_credential_sync_relay()["request_id"], request_id)

    def test_credential_sync_failed_ack_does_not_extend_absolute_ttl(self):
        worker_token = "0123456789abcdef0123456789abcdef"
        os.environ["WORKER_TOKEN"] = worker_token
        created_at = datetime.now() - timedelta(seconds=600)
        app_module.write_credential_sync_relay(
            {
                "request_id": "absolute-ttl",
                "created_at": created_at.isoformat(timespec="seconds"),
                "status": "pending",
                "sealed_payload": app_module.seal_credential_payload(
                    self.credential_sync_payload(),
                    worker_token,
                ),
            }
        )

        failed = self.client.post(
            "/worker/credential-sync/absolute-ttl/ack",
            json={"status": "failed", "detail": "temporary failure"},
            headers={"X-Worker-Token": worker_token},
        )
        self.assertEqual(failed.status_code, 200)
        self.assertTrue(app_module.credential_sync_relay_file().exists())

        after_absolute_expiry = created_at.timestamp() + app_module.credential_sync_ttl_seconds() + 1
        with mock.patch.object(app_module.time, "time", return_value=after_absolute_expiry):
            self.assertEqual(app_module.read_credential_sync_relay(), {})

        self.assertFalse(app_module.credential_sync_relay_file().exists())

    def test_credential_sync_worker_get_expires_pending_account_status(self):
        os.environ["CREDENTIAL_SYNC_TOKEN"] = "sync-token"
        os.environ["WORKER_TOKEN"] = "0123456789abcdef0123456789abcdef"
        payload = self.credential_sync_payload()
        payload["accounts"][0]["duty_pc_save_status"] = "saved"
        queued = self.client.post(
            "/api/credential-sync", json=payload,
            headers={"X-Credential-Sync-Token": "sync-token"},
        )
        self.assertEqual(queued.status_code, 200)
        before = json.loads(app_module.credential_sync_status_file().read_text(encoding="utf-8"))["accounts"][0]
        expired_at = datetime.fromisoformat(before["last_sent_at"]).timestamp() + 901

        with mock.patch.object(app_module.time, "time", return_value=expired_at):
            response = self.client.get(
                "/worker/credential-sync", headers={"X-Worker-Token": os.environ["WORKER_TOKEN"]},
            )

        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.get_json()["request"])
        self.assertFalse(app_module.credential_sync_relay_file().exists())
        row = json.loads(app_module.credential_sync_status_file().read_text(encoding="utf-8"))["accounts"][0]
        self.assertEqual(row["last_status"], "expired")
        self.assertEqual(row["last_sent_at"], before["last_sent_at"])
        self.assertEqual(row["duty_pc_save_status"], "saved")
        self.assertTrue(row["last_completed_at"])

    def test_credential_sync_admin_keeps_unexpired_pending_request(self):
        now = datetime.now()
        sent_at = (now - timedelta(seconds=899)).isoformat(timespec="seconds")
        status_path = app_module.credential_sync_status_file()
        app_module.write_json_atomic(status_path, {"accounts": [{
            "name": "尚在等待", "last_sent_at": sent_at, "last_completed_at": "",
            "last_status": "pending", "duty_pc_save_status": "saved",
        }]})
        before = status_path.read_bytes()

        with mock.patch.object(app_module.time, "time", return_value=now.timestamp()):
            row = app_module.credential_sync_admin_view()["accounts"][0]

        self.assertEqual(row["last_status"], "pending")
        self.assertEqual(row["status_label"], "等待 Worker 回覆")
        self.assertEqual(row["status_class"], "running")
        self.assertEqual(status_path.read_bytes(), before)

    def test_credential_sync_admin_expires_stale_pending_without_relay(self):
        now = datetime.now()
        app_module.sinposmart_store().upsert_event({
            "event_id": "expiry-view-login", "record_type": "login", "status": "ok",
            "occurred_at": now.isoformat(timespec="seconds"), "display_name": "8番 已逾時",
        })
        for sent_at in (
            (now - timedelta(seconds=901)).isoformat(timespec="seconds"),
            (now - timedelta(seconds=901)).astimezone().isoformat(timespec="seconds"),
        ):
            with self.subTest(sent_at=sent_at):
                status_path = app_module.credential_sync_status_file()
                app_module.write_json_atomic(status_path, {"accounts": [{
                    "name": "已逾時", "last_sent_at": sent_at, "last_completed_at": "",
                    "last_status": "pending", "duty_pc_save_status": "saved",
                }]})
                self.assertFalse(app_module.credential_sync_relay_file().exists())

                with mock.patch.object(app_module.time, "time", return_value=now.timestamp()):
                    response = self.client.get("/admin/sinposmart")
                    row = app_module.credential_sync_admin_view()["accounts"][0]

                self.assertEqual(response.status_code, 200)
                self.assertTrue("Worker：同步逾時" in response.get_data(as_text=True), "未顯示同步逾時")
                self.assertEqual(row["last_status"], "expired")
                self.assertEqual(row["status_class"], "failed")
                self.assertEqual(row["last_sent_at"], sent_at)
                self.assertEqual(row["duty_pc_save_status"], "saved")
                self.assertTrue(row["last_completed_at"])
                persisted = json.loads(status_path.read_text(encoding="utf-8"))["accounts"][0]
                self.assertEqual(persisted["last_status"], "expired")
                before = status_path.read_bytes()
                app_module.credential_sync_admin_view()
                self.assertEqual(status_path.read_bytes(), before)

    def test_credential_sync_admin_expiry_preserves_new_batch_and_completed_accounts(self):
        now = datetime.now()
        old_sent_at = (now - timedelta(seconds=901)).isoformat(timespec="seconds")
        new_sent_at = now.isoformat(timespec="seconds")
        rows = [
            {"name": "舊批次", "last_sent_at": old_sent_at, "last_status": "pending"},
            {"name": "新批次", "last_sent_at": new_sent_at, "last_status": "pending"},
            {"name": "已成功", "last_sent_at": old_sent_at, "last_status": "saved"},
            {"name": "已失敗", "last_sent_at": old_sent_at, "last_status": "failed"},
            {"name": "缺少時間", "last_sent_at": "", "last_status": "pending"},
            {"name": "無效時間", "last_sent_at": "invalid-time", "last_status": "pending"},
        ]
        for row in rows:
            row.update(last_completed_at="kept" if row["last_status"] in {"saved", "failed"} else "",
                       duty_pc_save_status="saved")
        status_path = app_module.credential_sync_status_file()
        app_module.write_json_atomic(status_path, {"accounts": rows})
        app_module.write_credential_sync_relay({
            "request_id": "newer-batch", "created_at": new_sent_at, "status": "pending",
        })
        relay_before = app_module.credential_sync_relay_file().read_bytes()

        with mock.patch.object(app_module.time, "time", return_value=now.timestamp()):
            view = {row["name"]: row for row in app_module.credential_sync_admin_view()["accounts"]}

        self.assertEqual(view["舊批次"]["last_status"], "expired")
        for row in rows[1:]:
            for field in ("last_sent_at", "last_completed_at", "last_status", "duty_pc_save_status"):
                self.assertEqual(view[row["name"]][field], row[field])
        self.assertEqual(app_module.credential_sync_relay_file().read_bytes(), relay_before)

    def test_credential_sync_worker_expiry_clears_relay_when_status_write_fails(self):
        os.environ["WORKER_TOKEN"] = "0123456789abcdef0123456789abcdef"
        sent_at = (datetime.now() - timedelta(seconds=901)).isoformat(timespec="seconds")
        app_module.write_json_atomic(app_module.credential_sync_status_file(), {"accounts": [{
            "name": "過期帳號", "last_sent_at": sent_at, "last_status": "pending",
        }]})
        app_module.write_credential_sync_relay({
            "request_id": "expired-status-write-failed", "created_at": sent_at, "status": "pending",
        })

        with mock.patch.object(app_module, "_write_credential_sync_status_unlocked", side_effect=OSError("unavailable")):
            response = self.client.get(
                "/worker/credential-sync", headers={"X-Worker-Token": os.environ["WORKER_TOKEN"]},
            )

        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.get_json()["request"])
        self.assertFalse(app_module.credential_sync_relay_file().exists())

    def test_credential_sync_admin_shows_expiry_when_status_write_fails(self):
        now = datetime.now()
        app_module.sinposmart_store().upsert_event({
            "event_id": "expiry-write-failed-login", "record_type": "login", "status": "ok",
            "occurred_at": now.isoformat(timespec="seconds"), "display_name": "8番 已逾時",
        })
        app_module.write_json_atomic(app_module.credential_sync_status_file(), {"accounts": [{
            "name": "已逾時", "last_sent_at": (now - timedelta(seconds=901)).isoformat(timespec="seconds"),
            "last_status": "pending", "duty_pc_save_status": "saved",
        }]})

        with mock.patch.object(app_module, "_write_credential_sync_status_unlocked", side_effect=OSError("unavailable")):
            response = self.client.get("/admin/sinposmart")

        self.assertEqual(response.status_code, 200)
        self.assertTrue("Worker：同步逾時" in response.get_data(as_text=True), "未顯示同步逾時")

    def test_worker_get_migrates_legacy_plaintext_relay_to_sealed_storage(self):
        worker_token = "0123456789abcdef0123456789abcdef"
        os.environ["WORKER_TOKEN"] = worker_token
        app_module.write_credential_sync_relay(
            {
                "request_id": "legacy-sync",
                "created_at": datetime.now().isoformat(timespec="seconds"),
                "status": "pending",
                "payload": self.credential_sync_payload(),
            }
        )

        response = self.client.get(
            "/worker/credential-sync",
            headers={"X-Worker-Token": worker_token},
        )
        record = app_module.read_credential_sync_relay()
        raw = app_module.credential_sync_relay_file().read_text(encoding="utf-8")

        self.assertEqual(response.status_code, 200)
        self.assertNotIn("payload", record)
        self.assertIn("sealed_payload", record)
        self.assertNotIn("pass8", raw)
        self.assertNotIn("pass9", raw)

    def test_web_startup_migrates_legacy_plaintext_relay_before_serving(self):
        worker_token = "0123456789abcdef0123456789abcdef"
        os.environ["WORKER_TOKEN"] = worker_token
        app_module.write_credential_sync_relay(
            {
                "request_id": "legacy-at-startup",
                "created_at": datetime.now().isoformat(timespec="seconds"),
                "status": "pending",
                "payload": self.credential_sync_payload(),
            }
        )

        with mock.patch("waitress.serve") as serve:
            app_module.run_web_app(host="127.0.0.1", port=18080)

        record = app_module.read_credential_sync_relay()
        raw = app_module.credential_sync_relay_file().read_text(encoding="utf-8")
        serve.assert_called_once()
        self.assertNotIn("payload", record)
        self.assertIn("sealed_payload", record)
        self.assertNotIn("pass8", raw)

    def test_reconcile_legacy_public_pc_tasks_reports_only_changed_tasks(self):
        os.environ["PUBLIC_PC_REPORT_ENABLED"] = "true"
        eligible = self._create_legacy_public_pc_task("legacy-eligible")
        explicit_request = AmbulanceReturnRequest(
            task_id="legacy-explicit-failure",
            created_at=datetime.now(),
            raw_text="",
            vehicle="新坡92",
        )
        explicit = self.store.create(explicit_request)
        explicit["overall_status"] = "desktop_fast_completed_with_errors"
        explicit["site_statuses"]["consumables"].update(
            status="consumables_failed",
            detail="耗材頁車輛候選不符：新坡92。",
        )
        self.store.save_payload(explicit_request.task_id, explicit)
        completed_request = AmbulanceReturnRequest(
            task_id="legacy-already-corrected",
            created_at=datetime.now(),
            raw_text="",
            vehicle="新坡92",
        )
        completed = self.store.create(completed_request)
        completed["site_statuses"]["duty_work_log"].update(
            status="duty_work_log_saved",
            detail="已儲存。",
        )
        self.store.save_payload(completed_request.task_id, completed)

        with mock.patch.object(self.store, "list_recent", wraps=self.store.list_recent) as list_recent:
            with mock.patch.object(app_module, "report_public_pc_task_event") as report:
                with contextlib.redirect_stdout(io.StringIO()):
                    changed_count = app_module.reconcile_legacy_public_pc_tasks()

        self.assertEqual(changed_count, 1)
        list_recent.assert_called_once_with(limit=500)
        report.assert_called_once()
        reported_payload, action = report.call_args.args
        self.assertEqual(reported_payload["task"]["task_id"], eligible["task"]["task_id"])
        self.assertEqual(
            reported_payload["site_statuses"]["duty_work_log"]["status"],
            "duty_work_log_saved",
        )
        self.assertEqual(action, "舊版無提示儲存狀態自動校正")
        self.assertEqual(
            self.store.get(explicit_request.task_id)["site_statuses"]["consumables"]["status"],
            "consumables_failed",
        )

    def test_reconcile_legacy_public_pc_tasks_is_idempotent_and_skips_missing_task(self):
        os.environ["PUBLIC_PC_REPORT_ENABLED"] = "true"
        eligible = self._create_legacy_public_pc_task("legacy-idempotent")

        with mock.patch.object(
            self.store,
            "list_recent",
            side_effect=[
                [{"task": {"task_id": "missing-task"}}, eligible],
                self.store.list_recent(limit=500),
            ],
        ):
            with mock.patch.object(app_module, "report_public_pc_task_event") as report:
                with contextlib.redirect_stdout(io.StringIO()):
                    first_count = app_module.reconcile_legacy_public_pc_tasks()
                    second_count = app_module.reconcile_legacy_public_pc_tasks()

        self.assertEqual(first_count, 1)
        self.assertEqual(second_count, 0)
        report.assert_called_once()

    def test_reconcile_legacy_public_pc_tasks_skips_corrupt_task_and_continues(self):
        os.environ["PUBLIC_PC_REPORT_ENABLED"] = "true"
        corrupt = self._create_legacy_public_pc_task("legacy-corrupt-events")
        corrupt["events"] = {}
        self.store.save_payload("legacy-corrupt-events", corrupt)
        eligible = self._create_legacy_public_pc_task("legacy-after-corrupt")

        with mock.patch.object(
            self.store,
            "list_recent",
            return_value=[self.store.get("legacy-corrupt-events"), eligible],
        ):
            with mock.patch.object(app_module, "report_public_pc_task_event") as report:
                with contextlib.redirect_stdout(io.StringIO()):
                    changed_count = app_module.reconcile_legacy_public_pc_tasks()

        self.assertEqual(changed_count, 1)
        report.assert_called_once()
        self.assertEqual(report.call_args.args[0]["task"]["task_id"], "legacy-after-corrupt")
        self.assertEqual(
            self.store.get("legacy-corrupt-events")["site_statuses"]["duty_work_log"]["status"],
            "duty_work_log_waiting_confirmation",
        )

    def test_reconcile_legacy_public_pc_tasks_retries_persisted_report_marker(self):
        os.environ["PUBLIC_PC_REPORT_ENABLED"] = "true"
        self._create_legacy_public_pc_task("legacy-report-retry")

        with mock.patch.object(
            app_module,
            "report_public_pc_task_event",
            side_effect=OSError("pending path unavailable"),
        ) as failed_report:
            with contextlib.redirect_stdout(io.StringIO()):
                first_count = app_module.reconcile_legacy_public_pc_tasks()

        after_failure = self.store.get("legacy-report-retry")
        marker = after_failure["legacy_silent_save_report"]
        self.assertEqual(first_count, 1)
        self.assertTrue(marker["pending"])
        self.assertEqual(failed_report.call_args.kwargs["event_id"], marker["event_id"])

        with mock.patch.object(app_module, "report_public_pc_task_event", return_value=True) as retry_report:
            with contextlib.redirect_stdout(io.StringIO()):
                retry_count = app_module.reconcile_legacy_public_pc_tasks()

        self.assertEqual(retry_count, 0)
        retry_report.assert_called_once()
        self.assertEqual(retry_report.call_args.kwargs["event_id"], marker["event_id"])
        self.assertFalse(self.store.get("legacy-report-retry")["legacy_silent_save_report"]["pending"])

        with mock.patch.object(app_module, "report_public_pc_task_event") as duplicate_report:
            with contextlib.redirect_stdout(io.StringIO()):
                final_count = app_module.reconcile_legacy_public_pc_tasks()
        self.assertEqual(final_count, 0)
        duplicate_report.assert_not_called()

    def test_reconcile_legacy_public_pc_tasks_survives_semantically_corrupt_cleanup_task(self):
        os.environ["PUBLIC_PC_REPORT_ENABLED"] = "true"
        corrupt_request = AmbulanceReturnRequest(
            task_id="legacy-corrupt-fuel-site",
            created_at=datetime.now(),
            raw_text="",
            vehicle="新坡92",
        )
        corrupt = self.store.create(corrupt_request)
        corrupt["site_statuses"]["fuel_record"] = 1
        self.store.save_payload(corrupt_request.task_id, corrupt)
        self._create_legacy_public_pc_task("legacy-after-corrupt-cleanup")

        with mock.patch.object(app_module, "report_public_pc_task_event", return_value=True) as report:
            with contextlib.redirect_stdout(io.StringIO()):
                changed_count = app_module.reconcile_legacy_public_pc_tasks()

        self.assertEqual(changed_count, 1)
        report.assert_called_once()
        self.assertEqual(report.call_args.args[0]["task"]["task_id"], "legacy-after-corrupt-cleanup")
        self.assertEqual(self.store.get(corrupt_request.task_id)["site_statuses"]["fuel_record"], 1)

    def test_reconcile_legacy_public_pc_tasks_queues_report_when_nas_is_offline(self):
        self._create_legacy_public_pc_task("legacy-offline")
        with mock.patch.dict(
            os.environ,
            {
                "PUBLIC_PC_REPORT_ENABLED": "true",
                "PUBLIC_PC_REPORT_SERVER_URL": "http://nas.test",
            },
            clear=False,
        ):
            with mock.patch.object(
                app_module,
                "_post_public_pc_report",
                side_effect=urllib.error.URLError("offline"),
            ):
                with contextlib.redirect_stdout(io.StringIO()):
                    changed_count = app_module.reconcile_legacy_public_pc_tasks()

        pending = app_module._load_pending_public_pc_reports()
        self.assertEqual(changed_count, 1)
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["task_id"], "legacy-offline")
        self.assertEqual(pending[0]["action"], "舊版無提示儲存狀態自動校正")

    def test_reconcile_legacy_public_pc_tasks_flushes_durable_outbox_on_next_startup(self):
        os.environ["PUBLIC_PC_REPORT_ENABLED"] = "true"
        os.environ["PUBLIC_PC_REPORT_SERVER_URL"] = "http://nas.test"
        self._create_legacy_public_pc_task("legacy-offline-recovery")

        with mock.patch.object(
            app_module,
            "_post_public_pc_report",
            side_effect=urllib.error.URLError("offline"),
        ):
            with contextlib.redirect_stdout(io.StringIO()):
                first_count = app_module.reconcile_legacy_public_pc_tasks()

        marker = self.store.get("legacy-offline-recovery")["legacy_silent_save_report"]
        pending = app_module._load_pending_public_pc_reports()
        self.assertEqual(first_count, 1)
        self.assertFalse(marker["pending"])
        self.assertEqual(len(pending), 1)

        sent_event_ids: list[str] = []

        def acknowledge(_server_url: str, payload: dict) -> dict:
            sent_event_ids.append(payload["event_id"])
            return {"ack_id": payload["event_id"]}

        with mock.patch.object(app_module, "_post_public_pc_report", side_effect=acknowledge):
            with contextlib.redirect_stdout(io.StringIO()):
                retry_count = app_module.reconcile_legacy_public_pc_tasks()

        self.assertEqual(retry_count, 0)
        self.assertEqual(sent_event_ids, [marker["event_id"]])
        self.assertFalse(app_module.public_pc_pending_report_file().exists())

    def test_public_pc_report_is_durable_before_non_network_send_failure(self):
        task_payload = {
            "task": {"task_id": "durable-report", "case_reason": "急病"},
            "overall_status": "desktop_fast_completed",
            "site_statuses": {},
            "events": [{"status": "legacy_silent_save_reconciled", "detail": "已校正。"}],
            "created_at": "2026-07-14T12:00:00",
        }
        with mock.patch.dict(
            os.environ,
            {
                "PUBLIC_PC_REPORT_ENABLED": "true",
                "PUBLIC_PC_REPORT_SERVER_URL": "http://nas.test",
            },
            clear=False,
        ):
            with mock.patch.object(
                app_module,
                "_post_public_pc_report",
                side_effect=UnicodeDecodeError("utf-8", b"x", 0, 1, "bad response"),
            ):
                accepted = app_module.report_public_pc_task_event(
                    task_payload,
                    "舊版無提示儲存狀態自動校正",
                    event_id="stable-reconciliation-event",
                )

        pending = app_module._load_pending_public_pc_reports()
        self.assertTrue(accepted)
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["event_id"], "stable-reconciliation-event")
        self.assertEqual(pending[0]["task_id"], "durable-report")
        self.assertFalse(pending[0]["completion"]["all_complete"])

    def test_public_pc_report_requires_explicit_matching_ack(self):
        task_payload = {
            "task": {"task_id": "explicit-ack", "case_reason": "急病"},
            "overall_status": "desktop_fast_completed",
            "site_statuses": {},
            "events": [{"status": "completed", "detail": "完成"}],
            "created_at": "2026-07-14T12:00:00",
        }
        with mock.patch.dict(
            os.environ,
            {
                "PUBLIC_PC_REPORT_ENABLED": "true",
                "PUBLIC_PC_REPORT_SERVER_URL": "http://nas.test",
            },
            clear=False,
        ):
            with mock.patch.object(app_module, "_post_public_pc_report", return_value={}):
                accepted = app_module.report_public_pc_task_event(
                    task_payload,
                    "舊版無提示儲存狀態自動校正",
                    event_id="explicit-ack-event",
                )

        pending = app_module._load_pending_public_pc_reports()
        self.assertTrue(accepted)
        self.assertEqual([entry["event_id"] for entry in pending], ["explicit-ack-event"])

    def test_public_pc_report_preserves_malformed_pending_file(self):
        task_payload = {
            "task": {"task_id": "strict-outbox", "case_reason": "急病"},
            "overall_status": "created",
            "site_statuses": {},
            "events": [{"status": "created", "detail": "建立"}],
            "created_at": "2026-07-14T12:00:00",
        }
        path = app_module.public_pc_pending_report_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        original = b'{"event_id":"old-event"}\nnot-json\n'
        path.write_bytes(original)

        with mock.patch.dict(
            os.environ,
            {
                "PUBLIC_PC_REPORT_ENABLED": "true",
                "PUBLIC_PC_REPORT_SERVER_URL": "http://nas.test",
            },
            clear=False,
        ):
            with mock.patch.object(app_module, "_post_public_pc_report") as post:
                with contextlib.redirect_stdout(io.StringIO()):
                    accepted = app_module.report_public_pc_task_event(
                        task_payload,
                        "建立任務",
                        event_id="strict-outbox-new-event",
                    )

        self.assertTrue(accepted)
        post.assert_not_called()
        self.assertEqual(path.read_bytes(), original)
        spool_files = list(app_module.public_pc_pending_report_spool_dir().glob("*.json"))
        self.assertEqual(len(spool_files), 1)
        self.assertEqual(json.loads(spool_files[0].read_text(encoding="utf-8"))["event_id"], "strict-outbox-new-event")

        sent_event_ids: list[str] = []

        def acknowledge(_server_url: str, payload: dict) -> dict:
            sent_event_ids.append(payload["event_id"])
            return {"ack_id": payload["event_id"]}

        with mock.patch.dict(
            os.environ,
            {
                "PUBLIC_PC_REPORT_ENABLED": "true",
                "PUBLIC_PC_REPORT_SERVER_URL": "http://nas.test",
            },
            clear=False,
        ):
            with mock.patch.object(app_module, "_post_public_pc_report", side_effect=acknowledge):
                with contextlib.redirect_stdout(io.StringIO()):
                    all_queues_flushed = app_module.flush_pending_public_pc_reports()

        self.assertFalse(all_queues_flushed)
        self.assertEqual(sent_event_ids, ["strict-outbox-new-event"])
        self.assertEqual(path.read_bytes(), original)
        retained_spool = list(app_module.public_pc_pending_report_spool_dir().glob("*.json"))
        self.assertEqual(len(retained_spool), 1)
        self.assertTrue(json.loads(retained_spool[0].read_text(encoding="utf-8"))["_spool_checkpoint_acked"])

        app_module._write_pending_public_pc_reports(
            [{"event_id": "repaired-older-event", "task_id": "strict-outbox", "action": "建立任務"}]
        )
        sent_event_ids.clear()
        with mock.patch.dict(
            os.environ,
            {
                "PUBLIC_PC_REPORT_ENABLED": "true",
                "PUBLIC_PC_REPORT_SERVER_URL": "http://nas.test",
            },
            clear=False,
        ):
            with mock.patch.object(app_module, "_post_public_pc_report", side_effect=acknowledge):
                self.assertTrue(app_module.flush_pending_public_pc_reports())

        self.assertEqual(sent_event_ids, ["repaired-older-event", "strict-outbox-new-event"])
        self.assertEqual(list(app_module.public_pc_pending_report_spool_dir().glob("*.json")), [])

    def test_public_pc_report_does_not_write_when_pending_read_fails(self):
        task_payload = {
            "task": {"task_id": "outbox-read-failure", "case_reason": "急病"},
            "overall_status": "created",
            "site_statuses": {},
            "events": [{"status": "created", "detail": "建立"}],
            "created_at": "2026-07-14T12:00:00",
        }
        with mock.patch.dict(
            os.environ,
            {
                "PUBLIC_PC_REPORT_ENABLED": "true",
                "PUBLIC_PC_REPORT_SERVER_URL": "http://nas.test",
            },
            clear=False,
        ):
            with mock.patch.object(
                app_module,
                "_load_pending_public_pc_reports",
                side_effect=OSError("temporarily locked"),
            ):
                with mock.patch.object(app_module, "_write_pending_public_pc_reports") as write_pending:
                    with contextlib.redirect_stdout(io.StringIO()):
                        accepted = app_module.report_public_pc_task_event(
                            task_payload,
                            "建立任務",
                            event_id="outbox-read-failure-event",
                        )

        self.assertTrue(accepted)
        write_pending.assert_not_called()
        spool_files = list(app_module.public_pc_pending_report_spool_dir().glob("*.json"))
        self.assertEqual(len(spool_files), 1)

        with mock.patch.dict(
            os.environ,
            {
                "PUBLIC_PC_REPORT_ENABLED": "true",
                "PUBLIC_PC_REPORT_SERVER_URL": "http://nas.test",
            },
            clear=False,
        ):
            with mock.patch.object(
                app_module,
                "_post_public_pc_report",
                side_effect=lambda _server_url, payload: {"ack_id": payload["event_id"]},
            ):
                with contextlib.redirect_stdout(io.StringIO()):
                    self.assertTrue(app_module.flush_pending_public_pc_reports())

        self.assertEqual(list(app_module.public_pc_pending_report_spool_dir().glob("*.json")), [])

    def test_public_pc_report_spools_until_server_url_becomes_available(self):
        task_payload = {
            "task": {"task_id": "server-url-later", "case_reason": "急病"},
            "overall_status": "created",
            "site_statuses": {},
            "events": [{"status": "created", "detail": "建立"}],
            "created_at": "2026-07-14T12:00:00",
        }
        with mock.patch.object(app_module, "public_pc_reporting_enabled", return_value=True):
            with mock.patch.object(app_module, "public_pc_report_server_url", return_value=""):
                accepted = app_module.report_public_pc_task_event(
                    task_payload,
                    "建立任務",
                    event_id="server-url-later-event",
                )

        self.assertTrue(accepted)
        self.assertEqual(len(list(app_module.public_pc_pending_report_spool_dir().glob("*.json"))), 1)

        with mock.patch.object(app_module, "public_pc_reporting_enabled", return_value=True):
            with mock.patch.object(app_module, "public_pc_report_server_url", return_value="http://nas.test"):
                with mock.patch.object(
                    app_module,
                    "_post_public_pc_report",
                    side_effect=lambda _server_url, payload: {"ack_id": payload["event_id"]},
                ):
                    self.assertTrue(app_module.flush_pending_public_pc_reports())

        self.assertEqual(list(app_module.public_pc_pending_report_spool_dir().glob("*.json")), [])

    def test_public_pc_spool_waits_for_older_main_outbox_event(self):
        older = {"event_id": "older-main-event", "task_id": "older", "action": "建立任務"}
        newer = {"event_id": "newer-spool-event", "task_id": "newer", "action": "修改任務"}
        app_module._write_pending_public_pc_reports([older])
        app_module._persist_public_pc_report_spool(newer)
        attempted: list[str] = []

        def defer_older(_server_url: str, payload: dict) -> dict:
            attempted.append(payload["event_id"])
            return {"ack_id": "not-the-expected-event"}

        with mock.patch.object(app_module, "public_pc_reporting_enabled", return_value=True):
            with mock.patch.object(app_module, "public_pc_report_server_url", return_value="http://nas.test"):
                with mock.patch.object(app_module, "_post_public_pc_report", side_effect=defer_older):
                    self.assertFalse(app_module.flush_pending_public_pc_reports())

        self.assertEqual(attempted, ["older-main-event"])
        self.assertEqual(len(list(app_module.public_pc_pending_report_spool_dir().glob("*.json"))), 1)

        attempted.clear()

        def acknowledge(_server_url: str, payload: dict) -> dict:
            attempted.append(payload["event_id"])
            return {"ack_id": payload["event_id"]}

        with mock.patch.object(app_module, "public_pc_reporting_enabled", return_value=True):
            with mock.patch.object(app_module, "public_pc_report_server_url", return_value="http://nas.test"):
                with mock.patch.object(app_module, "_post_public_pc_report", side_effect=acknowledge):
                    self.assertTrue(app_module.flush_pending_public_pc_reports())

        self.assertEqual(attempted, ["older-main-event", "newer-spool-event"])

    def test_new_report_does_not_overtake_older_spooled_report(self):
        older_payload = {
            "task": {"task_id": "same-task", "case_reason": "急病"},
            "overall_status": "created",
            "site_statuses": {},
            "events": [{"status": "created", "detail": "older"}],
            "created_at": "2026-07-14T12:00:00",
        }
        newer_payload = {
            **older_payload,
            "overall_status": "desktop_fast_completed",
            "events": [{"status": "completed", "detail": "newer"}],
        }
        with mock.patch.object(app_module, "public_pc_reporting_enabled", return_value=True):
            with mock.patch.object(app_module, "public_pc_report_server_url", return_value=""):
                self.assertTrue(
                    app_module.report_public_pc_task_event(
                        older_payload,
                        "建立任務",
                        event_id="older-spooled-event",
                    )
                )

        attempted: list[str] = []

        def acknowledge(_server_url: str, payload: dict) -> dict:
            attempted.append(payload["event_id"])
            return {"ack_id": payload["event_id"]}

        with mock.patch.object(app_module, "public_pc_reporting_enabled", return_value=True):
            with mock.patch.object(app_module, "public_pc_report_server_url", return_value="http://nas.test"):
                with mock.patch.object(app_module, "_post_public_pc_report", side_effect=acknowledge):
                    self.assertTrue(
                        app_module.report_public_pc_task_event(
                            newer_payload,
                            "人工確認站別完成",
                            event_id="newer-spooled-event",
                        )
                    )

        self.assertEqual(attempted, ["older-spooled-event", "newer-spooled-event"])
        self.assertEqual(list(app_module.public_pc_pending_report_spool_dir().glob("*.json")), [])

    def test_main_outbox_unlink_failure_retains_newer_spool_checkpoint(self):
        main_path = app_module.public_pc_pending_report_file()
        older = {"event_id": "unlink-older-main", "task_id": "same-task", "action": "建立任務"}
        newer = {
            "event_id": "unlink-newer-spool",
            "task_id": "same-task",
            "action": "人工確認站別完成",
            "_spool_checkpoint_acked": True,
        }
        app_module._write_pending_public_pc_reports([older])
        spool_path = app_module._persist_public_pc_report_spool(newer)
        attempted: list[str] = []

        def acknowledge(_server_url: str, payload: dict) -> dict:
            attempted.append(payload["event_id"])
            return {"ack_id": payload["event_id"]}

        original_unlink = Path.unlink
        failed_once = {"value": False}

        def fail_first_main_unlink(path: Path, *args, **kwargs):
            if path == main_path and not failed_once["value"]:
                failed_once["value"] = True
                raise PermissionError("pending outbox is temporarily locked")
            return original_unlink(path, *args, **kwargs)

        with mock.patch.object(app_module, "public_pc_reporting_enabled", return_value=True):
            with mock.patch.object(app_module, "public_pc_report_server_url", return_value="http://nas.test"):
                with mock.patch.object(app_module, "_post_public_pc_report", side_effect=acknowledge):
                    with mock.patch.object(Path, "unlink", new=fail_first_main_unlink):
                        with contextlib.redirect_stdout(io.StringIO()):
                            self.assertFalse(app_module.flush_pending_public_pc_reports())

        self.assertEqual(attempted, ["unlink-older-main"])
        self.assertTrue(main_path.exists())
        self.assertTrue(spool_path.exists())

        attempted.clear()
        with mock.patch.object(app_module, "public_pc_reporting_enabled", return_value=True):
            with mock.patch.object(app_module, "public_pc_report_server_url", return_value="http://nas.test"):
                with mock.patch.object(app_module, "_post_public_pc_report", side_effect=acknowledge):
                    self.assertTrue(app_module.flush_pending_public_pc_reports())

        self.assertEqual(attempted, ["unlink-older-main", "unlink-newer-spool"])
        self.assertFalse(main_path.exists())
        self.assertFalse(spool_path.exists())

    def test_start_public_pc_legacy_reconciliation_is_gated_and_daemon(self):
        with mock.patch.object(app_module.threading, "Thread") as thread_class:
            os.environ["PUBLIC_PC_REPORT_ENABLED"] = "false"
            self.assertIsNone(app_module.start_public_pc_legacy_reconciliation())
            thread_class.assert_not_called()

            os.environ["PUBLIC_PC_REPORT_ENABLED"] = "true"
            thread = app_module.start_public_pc_legacy_reconciliation()

        self.assertIs(thread, thread_class.return_value)
        thread_class.assert_called_once_with(
            target=app_module.reconcile_legacy_public_pc_tasks,
            name="public-pc-legacy-reconciliation",
            daemon=True,
        )
        thread_class.return_value.start.assert_called_once_with()

    def test_start_public_pc_pending_report_flusher_is_gated_and_daemon(self):
        with mock.patch.object(app_module.threading, "Thread") as thread_class:
            os.environ["PUBLIC_PC_REPORT_ENABLED"] = "false"
            self.assertIsNone(app_module.start_public_pc_pending_report_flusher())
            thread_class.assert_not_called()

            os.environ["PUBLIC_PC_REPORT_ENABLED"] = "true"
            thread = app_module.start_public_pc_pending_report_flusher()

        self.assertIs(thread, thread_class.return_value)
        thread_class.assert_called_once_with(
            target=app_module._run_public_pc_pending_report_flush_loop,
            name="public-pc-pending-report-flusher",
            daemon=True,
        )
        thread_class.return_value.start.assert_called_once_with()

    def test_public_pc_pending_report_flusher_retries_reconciliation_while_enabled(self):
        os.environ["PUBLIC_PC_REPORT_ENABLED"] = "true"

        def reconcile_once() -> int:
            os.environ["PUBLIC_PC_REPORT_ENABLED"] = "false"
            return 0

        def stop_after_wait(_seconds: float) -> None:
            os.environ["PUBLIC_PC_REPORT_ENABLED"] = "false"

        with mock.patch.object(app_module, "reconcile_legacy_public_pc_tasks", side_effect=reconcile_once) as reconcile:
            with mock.patch.object(app_module.time, "sleep", side_effect=stop_after_wait) as sleep:
                app_module._run_public_pc_pending_report_flush_loop()

        sleep.assert_called_once_with(app_module.PUBLIC_PC_PENDING_REPORT_FLUSH_INTERVAL_SECONDS)
        reconcile.assert_called_once_with()

    def test_public_pc_pending_report_flusher_recovers_marker_after_spool_failure(self):
        os.environ["PUBLIC_PC_REPORT_ENABLED"] = "true"
        os.environ["PUBLIC_PC_REPORT_SERVER_URL"] = "http://nas.test"
        self._create_legacy_public_pc_task("legacy-marker-background-retry")

        with mock.patch.object(
            app_module,
            "_persist_public_pc_report_spool",
            side_effect=OSError("spool locked"),
        ):
            with contextlib.redirect_stdout(io.StringIO()):
                first_count = app_module.reconcile_legacy_public_pc_tasks()

        first_marker = self.store.get("legacy-marker-background-retry")["legacy_silent_save_report"]
        self.assertEqual(first_count, 1)
        self.assertTrue(first_marker["pending"])

        def acknowledge(_server_url: str, payload: dict) -> dict:
            return {"ack_id": payload["event_id"]}

        with mock.patch.object(app_module, "_post_public_pc_report", side_effect=acknowledge):
            with contextlib.redirect_stdout(io.StringIO()):
                retry_count = app_module.retry_pending_public_pc_reports()

        recovered = self.store.get("legacy-marker-background-retry")
        self.assertEqual(retry_count, 0)
        self.assertFalse(recovered["legacy_silent_save_report"]["pending"])
        self.assertFalse(app_module.public_pc_pending_report_file().exists())

    def test_start_public_pc_legacy_reconciliation_worker_exception_does_not_escape(self):
        os.environ["PUBLIC_PC_REPORT_ENABLED"] = "true"
        target_started = threading.Event()

        def fail_in_worker():
            target_started.set()
            raise RuntimeError("worker failed")

        with mock.patch.object(app_module, "reconcile_legacy_public_pc_tasks", side_effect=fail_in_worker):
            with mock.patch.object(app_module.threading, "excepthook") as excepthook:
                thread = app_module.start_public_pc_legacy_reconciliation()
                assert thread is not None
                thread.join(timeout=1)

        self.assertTrue(target_started.is_set())
        self.assertFalse(thread.is_alive())
        excepthook.assert_called_once()

    def test_web_startup_starts_legacy_reconciliation_only_for_public_pc(self):
        with mock.patch.object(app_module, "credential_sync_record_for_worker"):
            with mock.patch.object(app_module, "start_public_pc_legacy_reconciliation") as start:
                with mock.patch.object(app_module, "start_public_pc_pending_report_flusher") as start_flusher:
                    with mock.patch("waitress.serve") as serve:
                        os.environ["PUBLIC_PC_REPORT_ENABLED"] = "false"
                        with contextlib.redirect_stdout(io.StringIO()):
                            app_module.run_web_app(host="127.0.0.1", port=18080)
                        start.assert_not_called()
                        start_flusher.assert_not_called()

                        os.environ["PUBLIC_PC_REPORT_ENABLED"] = "true"
                        with contextlib.redirect_stdout(io.StringIO()):
                            app_module.run_web_app(host="127.0.0.1", port=18081)

        start.assert_called_once_with()
        start_flusher.assert_called_once_with()
        self.assertEqual(serve.call_count, 2)

    def test_credential_sync_legacy_missing_created_at_preserves_original_mtime_on_failed_ack(self):
        worker_token = "0123456789abcdef0123456789abcdef"
        os.environ["WORKER_TOKEN"] = worker_token
        path = app_module.credential_sync_relay_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {
                    "request_id": "legacy-no-created-at",
                    "status": "pending",
                    "sealed_payload": app_module.seal_credential_payload(
                        self.credential_sync_payload(),
                        worker_token,
                    ),
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        original_mtime = time.time() - 600
        os.utime(path, (original_mtime, original_mtime))

        failed = self.client.post(
            "/worker/credential-sync/legacy-no-created-at/ack",
            json={"status": "failed", "detail": "temporary"},
            headers={"X-Worker-Token": worker_token},
        )
        retained = app_module.read_credential_sync_relay()

        self.assertEqual(failed.status_code, 200)
        self.assertAlmostEqual(
            datetime.fromisoformat(retained["created_at"]).timestamp(),
            original_mtime,
            delta=1,
        )
        with mock.patch.object(
            app_module.time,
            "time",
            return_value=original_mtime + app_module.credential_sync_ttl_seconds() + 1,
        ):
            self.assertEqual(app_module.read_credential_sync_relay(), {})

    def test_credential_sync_ack_does_not_delete_a_newer_pending_request(self):
        os.environ["WORKER_TOKEN"] = "worker-token"
        relay_path = app_module.credential_sync_relay_file()
        app_module.write_credential_sync_relay({"request_id": "request-a", "status": "pending"})
        original_unlink = Path.unlink
        ack_at_unlink = threading.Event()
        release_ack = threading.Event()
        writer_finished = threading.Event()
        responses: list[int] = []
        errors: list[BaseException] = []

        def gated_unlink(path, *args, **kwargs):
            if Path(path) == relay_path and threading.current_thread().name == "credential-ack":
                ack_at_unlink.set()
                if not release_ack.wait(2):
                    raise TimeoutError("test did not release credential ack")
            return original_unlink(path, *args, **kwargs)

        def ack_old_request() -> None:
            try:
                with app_module.app.test_client() as client:
                    response = client.post(
                        "/worker/credential-sync/request-a/ack",
                        headers={"X-Worker-Token": "worker-token"},
                    )
                    responses.append(response.status_code)
            except BaseException as exc:  # pragma: no cover - asserted below
                errors.append(exc)

        def write_new_request() -> None:
            try:
                app_module.write_credential_sync_relay({"request_id": "request-b", "status": "pending"})
            except BaseException as exc:  # pragma: no cover - asserted below
                errors.append(exc)
            finally:
                writer_finished.set()

        with mock.patch.object(Path, "unlink", new=gated_unlink):
            ack_thread = threading.Thread(target=ack_old_request, name="credential-ack")
            writer_thread = threading.Thread(target=write_new_request, name="credential-writer")
            ack_thread.start()
            self.assertTrue(ack_at_unlink.wait(1))
            writer_thread.start()
            writer_was_serialized = not writer_finished.wait(0.1)
            try:
                release_ack.set()
                ack_thread.join(2)
                writer_thread.join(2)
            finally:
                release_ack.set()

        self.assertTrue(writer_was_serialized)
        self.assertFalse(ack_thread.is_alive())
        self.assertFalse(writer_thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(responses, [200])
        self.assertEqual(app_module.read_credential_sync_relay().get("request_id"), "request-b")

    def test_artifact_route_only_serves_selenium_png_and_html_diagnostics(self):
        allowed_dir = app_module.artifacts_dir / "selenium"
        allowed_dir.mkdir(parents=True, exist_ok=True)
        (allowed_dir / "diagnostic.png").write_bytes(b"png")
        (allowed_dir / "diagnostic.html").write_text("<html>diagnostic</html>", encoding="utf-8")
        sensitive_paths = [
            app_module.artifacts_dir / "credential_sync" / "pending.json",
            app_module.artifacts_dir / "tasks" / "task-1.json",
            app_module.artifacts_dir / "public_pc" / "pending_events.jsonl",
            app_module.artifacts_dir / "settings" / "vehicles.json",
            app_module.artifacts_dir / "cases" / "latest.json",
            allowed_dir / "task-summary.txt",
            allowed_dir / "disinfection_probe" / "controls.json",
        ]
        for path in sensitive_paths:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("DUMMY_SECRET", encoding="utf-8")

        png_response = self.client.get("/artifacts/selenium/diagnostic.png")
        html_response = self.client.get("/artifacts/selenium/diagnostic.html")
        self.assertEqual(png_response.status_code, 200)
        self.assertEqual(html_response.status_code, 200)
        png_response.close()
        html_response.close()
        for path in sensitive_paths:
            relative = path.relative_to(app_module.artifacts_dir).as_posix()
            response = self.client.get(f"/artifacts/{relative}")
            self.assertEqual(response.status_code, 404, relative)
            self.assertNotIn(b"DUMMY_SECRET", response.data)

    def test_app_page_loads(self):
        response = self.client.get("/app")

        self.assertEqual(response.status_code, 200)
        self.assertTrue(app_module.app.config["TEMPLATES_AUTO_RELOAD"])
        body = html.unescape(response.data.decode("utf-8"))
        workspace_response = self.client.get("/static/sinposmart-workspace.css")
        self.assertEqual(workspace_response.status_code, 200)
        workspace_css = stylesheet_text(workspace_response)
        self.assertIn("SinpoSmart - 救護Worker", body)
        self.assertIn("救護各項設定", body)
        self.assertIn('href="/admin/vehicles"', body)
        self.assertNotIn('href="/admin/public-pc"', body)
        self.assertNotIn('href="/admin/sinposmart"', body)
        self.assertNotIn("SinpoSmart - 救災救護Worker 後台", body)
        self.assertNotIn("值班後台", body)
        self.assertNotIn('id="task-form" autocomplete="off" novalidate', body)
        self.assertIn("請先從上方案件按「帶入」", body)
        self.assertNotIn("6 : \u5433\u5b97\u8015", body)
        self.assertNotIn('placeholder="1420"', body)
        self.assertNotIn('placeholder="1505"', body)
        self.assertNotIn('placeholder="12345"', body)
        self.assertNotIn('name="mileage" inputmode="numeric" pattern="[0-9]*"', body)
        self.assertNotIn('type="text" name="case_date" inputmode="numeric" autocomplete="off" placeholder="YYYY/MM/DD"', body)
        self.assertNotIn('type="text" name="return_date" id="return-date" inputmode="numeric" autocomplete="off" placeholder="YYYY/MM/DD"', body)
        self.assertNotIn('type="date" name="case_date"', body)
        self.assertIn('const categoryPlaceholder = "\u985e\u5225\u9078\u64c7";', body)
        self.assertIn('const consumablePlaceholder = "\u8acb\u9078\u64c7";', body)
        self.assertIn("查詢案件", body)
        self.assertNotIn("查詢24小時案件", body)
        self.assertNotIn('button.textContent = "查詢中"', body)
        self.assertIn(".form-section-divider { border-top: 1px solid var(--line); margin-top: 18px; padding-top: 18px; }", body)
        self.assertNotIn('<section class="consumables form-section-divider">', body)
        self.assertNotIn('<label class="form-section-divider">消毒項目</label>', body)
        self.assertNotIn('name="case_address"', body)
        self.assertNotIn('name="work_note"', body)
        self.assertIn("const defaultConsumables = {};", body)
        self.assertIn("const baselineConsumablesLoaded = false;", body)
        self.assertIn("const selectedConsumablePackages = [];", body)
        self.assertNotIn('name="consumable_packages" id="consumable-packages-value" value=""', body)
        self.assertNotIn('name="baseline_consumables_loaded" value=""', body)
        self.assertIn('consumablePackagesValue.value = Array.from(activeConsumablePackages).join(",");', body)
        self.assertIn("selectedConsumablePackages.forEach((packageKey) => {", body)
        self.assertNotIn(" checked>", body)
        self.assertIn("main { max-width: 1080px;", body)
        self.assertIn("--text-md: 17px;", body)
        self.assertIn(".check-grid { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr));", body)
        self.assertIn(".check-item input { width: 20px; height: 20px; min-height: 20px; margin: 0; transform: scale(1.35);", body)
        self.assertIn(".disinfection-grid .check-item { min-height: 46px; padding: 8px 12px;", body)
        self.assertIn(".case-card button { min-width: 88px; min-height: 50px;", body)
        self.assertIn(".case-card,\n    .recent-card {", body)
        self.assertIn(".case-title,\n    .recent-title {\n      color: var(--ink);", body)
        self.assertIn(".recent-main { display: grid; gap: 3px; min-width: 0; }", body)
        self.assertIn(".case-meta,\n    .recent-time,\n    .recent-meta,\n    .recent-progress {\n      color: var(--muted);", body)
        self.assertIn(".workspace-page--task .case-card,\n.workspace-page--task .recent-card {", workspace_css)
        self.assertIn(".workspace-page--task .case-title,\n.workspace-page--task .recent-title {", workspace_css)
        self.assertIn(".workspace-page--task .case-meta,\n.workspace-page--task .recent-time,\n.workspace-page--task .recent-progress {", workspace_css)
        self.assertIn(".workspace-page--task .recent-main > * + * {", workspace_css)
        self.assertIn(".consumable-list { display: grid; gap: 10px; align-items: start; }", body)
        self.assertIn(".consumable-row { display: grid; grid-template-columns: 38px 142px minmax(0, 1fr) 196px 50px;", body)
        self.assertIn('<span class="consumable-index"></span>', body)
        self.assertIn("function renumberConsumables()", body)
        self.assertIn(".qty-button,", body)
        self.assertIn(".icon-button { height: 48px; min-height: 48px; padding: 0; align-self: end; line-height: 1; font-size: 21px; display: inline-flex; align-items: center; justify-content: center;", body)
        self.assertIn(".qty-button { min-width: 48px; color: var(--accent); }", body)
        self.assertIn(".icon-button { width: 50px; min-width: 50px; justify-self: start; color: var(--failed); }", body)
        self.assertIn(".form-actions { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr));", body)
        self.assertIn(".form-actions button:only-child { grid-column: 1 / -1; }", body)
        self.assertIn("repeating-linear-gradient", body)
        self.assertNotIn('id="field-summary"', body)
        self.assertIn('const formErrors = [];', body)
        self.assertIn('const requiredTaskFields = [', body)
        self.assertNotIn('data-field-name="return_time"', body)
        self.assertNotIn('data-field-name="vehicle"', body)
        self.assertNotIn('data-field-name="driver"', body)
        self.assertNotIn('data-field-name="patient_summary"', body)
        self.assertNotIn('data-field-name="mileage"', body)
        self.assertIn(".field-visual.is-pending .field-error-mark", body)
        self.assertIn(".field-visual.has-error .field-error-mark", body)
        self.assertNotIn('class="field-label-title"', body)
        self.assertNotIn('class="field-error-mark" aria-hidden="true">*</span>', body)
        self.assertNotIn("background: #fffaf0", body)
        self.assertNotIn("background: #fff7f6", body)
        self.assertNotIn(".field-visual.has-error input", body)
        self.assertNotIn("field-status-text", body)
        self.assertNotIn("data-field-status-text", body)
        self.assertNotIn("待補：", body)
        self.assertNotIn("待填：", body)
        self.assertIn('setFieldState(field.name, "pending");', body)

    def test_ems_and_disaster_entry_pages_keep_24h_lookup_without_date_field(self):
        ems_body = html.unescape(self.client.get("/app").data.decode("utf-8"))
        disaster_body = html.unescape(self.client.get("/app/disaster").data.decode("utf-8"))

        for body in (ems_body, disaster_body):
            self.assertIn('action="/cases/query"', body)
            self.assertNotIn('name="lookup_date"', body)
            self.assertNotIn('class="lookup-date"', body)

    def test_lookup_submit_locks_existing_import_buttons(self):
        cases_dir = app_module.artifacts_dir / "cases"
        cases_dir.mkdir(parents=True, exist_ok=True)
        app_module.write_json_atomic(
            cases_dir / "latest.json",
            {
                "status": "cases_loaded",
                "updated_at": "2026-06-03T08:00:00",
                "cases": [{"case_id": "case-1", "title": "救護", "case_time": "1010"}],
            },
        )

        response = self.client.get("/app")
        body = html.unescape(response.data.decode("utf-8"))

        self.assertIn('<form method="post" action="/cases/import">', body)
        self.assertIn('document.querySelectorAll(\'.case-card form[action="/cases/import"] button[type="submit"]\')', body)
        self.assertIn("importButton.disabled = true;", body)

    def test_lookup_submit_locks_query_button_and_prevents_reentry(self):
        for endpoint in ("/app", "/app/disaster"):
            with self.subTest(endpoint=endpoint):
                body = html.unescape(self.client.get(endpoint).data.decode("utf-8"))
                self.assertIn('let lookupSubmitted = false;', body)
                self.assertIn('if (lookupSubmitted) {', body)
                self.assertIn('event.preventDefault();', body)
                self.assertIn('lookupForm.classList.add("is-submitting");', body)
                self.assertIn('lookupForm.setAttribute("aria-busy", "true");', body)
                self.assertIn('button.setAttribute("aria-disabled", "true");', body)
                self.assertIn('button.textContent = "查詢中…";', body)

        workspace_css = self.client.get("/static/sinposmart-workspace.css").data.decode("utf-8")
        self.assertIn(".workspace-page--task .lookup-form button:disabled", workspace_css)
        self.assertIn(".workspace-page--task .lookup-form.is-submitting button", workspace_css)

    def test_query_cases_does_not_replace_active_lookup_request(self):
        first_request = app_module.write_case_lookup_request("24h", source="test", mode="worker_queue")

        response = self.client.post("/cases/query", follow_redirects=False)

        current_request = app_module.read_case_lookup_request()
        self.assertEqual(response.status_code, 302)
        self.assertEqual(current_request["request_id"], first_request["request_id"])
        self.assertEqual(current_request["requested_at"], first_request["requested_at"])

    def test_local_index_redirects_to_task_entry(self):
        response = self.client.get("/", follow_redirects=False)

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["Location"], "/task-entry")

    def test_task_entry_shows_disaster_and_ems_cards(self):
        response = self.client.get("/task-entry")
        body = html.unescape(response.data.decode("utf-8"))

        self.assertEqual(200, response.status_code)
        self.assertIn('<html lang="zh-Hant" data-ui="task-console">', body)
        self.assertIn("<title>SinpoSmart - 救災救護Worker</title>", body)
        self.assertIn("<h1>SinpoSmart - 救災救護Worker</h1>", body)
        self.assertIn('href="/static/sinposmart-ui.css"', body)
        self.assertNotIn("<style>", body)
        self.assertIn("救災登打", body)
        self.assertIn('href="/app/disaster"', body)
        self.assertIn("救護登打", body)
        self.assertIn('href="/app"', body)
        self.assertIn("工作紀錄、車輛里程、加油紀錄、消毒記錄、救護耗材、民力系統、NAS 資料夾建立", body)
        self.assertNotIn("entry-card-action", body)

    def test_task_entry_cards_use_same_portal_card_height_as_home(self):
        body = html.unescape(self.client.get("/task-entry").data.decode("utf-8"))

        self.assertEqual(2, body.count('class="choice-card portal-card'))

    @mock.patch.dict(os.environ, {"NAS_RECORD_FOLDERS_ENABLED": "true", "TASK_ENTRY_PORT": "8091"})
    def test_nas_task_entry_blocks_forms_until_the_duty_desk_is_online(self):
        nas = "http://10.18.65.30:8091"
        backup = {"worker_id": "backup-duty-desk", "state": "idle"}
        primary = {"worker_id": "sinposmart-duty-desk", "state": "busy"}
        with app_module._public_pc_report_lock:
            app_module._upsert_worker_heartbeat_unlocked(backup, datetime.now())
            app_module._upsert_worker_heartbeat_unlocked(
                primary, datetime.now(timezone.utc) - timedelta(seconds=46)
            )

        landing = self.client.get("/task-entry", base_url=nas)
        body = landing.get_data(as_text=True)
        self.assertEqual(200, landing.status_code)
        self.assertEqual("no-store", landing.headers["Cache-Control"])
        self.assertLess(body.index("公務電腦狀態"), body.index("請選擇勤務類型"))
        self.assertIn('data-worker-state="offline"', body)
        self.assertIn("請值班人員開啟 SinpoSmart 值班台", body)
        self.assertEqual(2, body.count('aria-disabled="true"'))
        self.assertNotIn('href="/app"', body)
        self.assertNotIn('href="/app/disaster"', body)

        for origin in (nas, "http://10.18.65.30:8080", "http://localhost:8080"):
            for method, path in (("GET", "/app"), ("GET", "/app/disaster"),
                                 ("POST", "/tasks"), ("POST", "/tasks/disaster")):
                with self.subTest(origin=origin, method=method, path=path):
                    blocked = self.client.open(path, base_url=origin, method=method)
                    self.assertEqual(303, blocked.status_code)
                    self.assertEqual("/task-entry", blocked.headers["Location"])

        with app_module._public_pc_report_lock:
            app_module._upsert_worker_heartbeat_unlocked(primary, datetime.now(timezone.utc))

        body = self.client.get("/task-entry", base_url=nas).get_data(as_text=True)
        self.assertIn('data-worker-state="online"', body)
        self.assertNotIn("請值班人員開啟 SinpoSmart 值班台", body)
        self.assertNotIn('aria-disabled="true"', body)
        self.assertIn('href="/app"', body)
        self.assertIn('href="/app/disaster"', body)
        for path in ("/app", "/app/disaster"):
            self.assertEqual(200, self.client.get(path, base_url=nas).status_code)

    @mock.patch.dict(os.environ, {"NAS_RECORD_FOLDERS_ENABLED": "true", "TASK_ENTRY_PORT": "8091"})
    def test_nas_task_entry_refuses_missing_or_stopping_duty_desk(self):
        nas = "http://10.18.65.30:8091"
        stopping = {"worker_id": "sinposmart-duty-desk", "state": "stopping"}
        self.assertIn('data-worker-state="offline"', self.client.get("/task-entry", base_url=nas).get_data(as_text=True))
        with app_module._public_pc_report_lock:
            app_module._upsert_worker_heartbeat_unlocked(stopping, datetime.now())
        self.assertEqual(303, self.client.get("/app", base_url=nas).status_code)
        app_module.worker_heartbeat_file().write_bytes(bytes([255]))
        self.assertEqual(303, self.client.get("/app/disaster", base_url=nas).status_code)
        self.assertEqual({"ok": True, "mode": "task_entry"}, self.client.get(
            "/task-entry/health", base_url=nas,
        ).get_json())

    def test_shared_ui_stylesheet_supports_touch_and_accessibility_states(self):
        response = self.client.get("/static/sinposmart-ui.css")
        try:
            css = stylesheet_text(response)

            self.assertEqual(200, response.status_code)
            self.assertIn("--control-height: 48px", css)
            self.assertIn(".button:active", css)
            self.assertIn(".page-chrome {\n    align-items: stretch;\n    flex-direction: column;", css)
            self.assertIn(".page-chrome__actions .button {\n    width: 100%;", css)
            self.assertIn("@media (prefers-reduced-motion: reduce)", css)
        finally:
            response.close()

    def test_mobile_headers_keep_eyebrows_visible(self):
        css = self.client.get("/static/sinposmart-ui.css").data.decode("utf-8")
        headers = {"Host": "100.114.126.58:8080"}
        ems_settings = html.unescape(
            self.client.get("/admin/vehicles", headers=headers).data.decode("utf-8")
        )
        disaster_settings = html.unescape(
            self.client.get("/admin/disaster-vehicles", headers=headers).data.decode("utf-8")
        )

        self.assertNotIn(".app-header__eyebrow {\n    display: none;", css)
        self.assertIn('<p class="page-chrome__eyebrow">救護登打設定</p>', ems_settings)
        self.assertIn('<p class="page-chrome__eyebrow">救災登打設定</p>', disaster_settings)

    def test_home_portal_cards_use_destination_colors(self):
        response = self.client.get("/static/sinposmart-ui.css")
        try:
            css = stylesheet_text(response)

            self.assertEqual(200, response.status_code)
            self.assertIn(".portal-card--duty {\n  --choice-color: #7657c8;", css)
            self.assertIn(".portal-card--disaster {\n  --choice-color: var(--disaster);", css)
            self.assertIn(".portal-card--ems {\n  --choice-color: var(--ems);", css)
            self.assertIn(".portal-card--entry {\n  --choice-color: var(--brand);", css)
            self.assertIn(".portal-card--vehicle {\n  --choice-color: #b46b00;", css)
            self.assertIn(".portal-card--updates {\n  --choice-color: #984267;", css)
        finally:
            response.close()

    def test_workspace_stylesheet_defines_shared_apple_design_surface(self):
        response = self.client.get("/static/sinposmart-workspace.css")
        try:
            css = stylesheet_text(response)

            self.assertEqual(200, response.status_code)
            self.assertIn(".workspace-page .app-content > form", css)
            self.assertIn("max-width: 1120px", css)
            self.assertNotIn(".workspace-page .page-chrome", css)
            self.assertNotIn(".workspace-page main > header", css)
            self.assertIn(".workspace-page .panel", css)
            self.assertIn("--workspace-type-body: var(--type-body);", css)
            self.assertIn("--workspace-type-label: var(--type-body);", css)
            self.assertIn(".workspace-page h3 {\n  margin: 16px 0 8px;", css)
            self.assertIn(".workspace-page .field-label-helper {", css)
            self.assertIn(
                ".workspace-page .vehicle-card-label,\n.workspace-page .vehicle-card-title {",
                css,
            )
            self.assertIn("@media (prefers-reduced-motion: reduce)", css)
        finally:
            response.close()

    def test_workspace_pages_use_destination_colors(self):
        response = self.client.get("/static/sinposmart-workspace.css")
        try:
            css = stylesheet_text(response)

            self.assertEqual(200, response.status_code)
            self.assertIn("body.workspace-page--duty {\n  --accent: #7657c8;", css)
            self.assertIn("body.workspace-page--disaster-task,\nbody.workspace-page--disaster-settings {\n  --accent: #d84a3f;", css)
            self.assertIn("--page-tint: #fff4f2;", css)
            self.assertIn("body.workspace-page--ems-task,\nbody.workspace-page--ems-settings {\n  --accent: #1677d2;", css)
            self.assertIn("--page-tint: #f1f7ff;", css)
            self.assertIn("linear-gradient(180deg, var(--page-tint) 0, #f5f5f7 34rem)", css)
            with self.client.get("/static/sinposmart-ui.css") as shared_response:
                shared_css = stylesheet_text(shared_response)
            self.assertIn(".app-shell {", shared_css)
            self.assertIn("width: min(1120px, 100%);", shared_css)
        finally:
            response.close()

    def test_workspace_headers_show_service_specific_eyebrows(self):
        duty_body = html.unescape(self.client.get("/admin/sinposmart").data.decode("utf-8"))
        ems_body = html.unescape(self.client.get("/app").data.decode("utf-8"))
        disaster_body = html.unescape(self.client.get("/app/disaster").data.decode("utf-8"))

        self.assertIn('<p class="page-chrome__eyebrow">值班任務管理</p>', duty_body)
        self.assertIn('<p class="page-chrome__eyebrow">救護勤務登打中心</p>', ems_body)
        self.assertIn('<p class="page-chrome__eyebrow">救災勤務登打中心</p>', disaster_body)

    def test_primary_workspace_pages_share_semantic_chrome_and_entry_theme(self):
        headers = {"Host": "100.114.126.58:8080"}
        pages = (
            ("/app", "ems", "救護勤務登打中心"),
            ("/app/disaster", "disaster", "救災勤務登打中心"),
            ("/admin/vehicles", "ems", "救護登打設定"),
            ("/admin/disaster-vehicles", "disaster", "救災登打設定"),
        )

        for path, accent, eyebrow in pages:
            with self.subTest(path=path):
                body = html.unescape(self.client.get(path, headers=headers).data.decode("utf-8"))
                self.assertIn(f'<header class="page-chrome" data-page-accent="{accent}">', body)
                self.assertIn(f'<p class="page-chrome__eyebrow">{eyebrow}</p>', body)

    def test_base_pages_share_page_chrome(self):
        headers = {"Host": "100.114.126.58:8080"}

        pages = ("/", "/task-entry", "/admin/public-pc", "/admin/ems", "/admin/disaster",
                 "/admin/sinposmart", "/app", "/app/disaster", "/admin/vehicles",
                 "/admin/disaster-vehicles", "/updates")
        for path in pages:
            with self.subTest(path=path):
                response = self.client.get(path, headers=headers)
                body = html.unescape(response.get_data(as_text=True))
                self.assertEqual(200, response.status_code)
                self.assertEqual(1, body.count('<main class="app-shell">'))
                self.assertEqual(1, body.count('<section class="app-content">'))
                self.assertEqual(1, body.count('class="page-chrome"'))
                self.assertEqual(1, body.count('<h1>'))
                self.assertEqual(1, body.count('filename="sinposmart-ui.css"') + body.count('href="/static/sinposmart-ui.css"'))
                if 'sinposmart-workspace.css' in body:
                    self.assertLess(body.index('sinposmart-ui.css'), body.index('sinposmart-workspace.css'))
                if '<style>' in body and 'sinposmart-workspace.css' in body:
                    self.assertLess(body.index('<style>'), body.index('sinposmart-ui.css'))

    def test_page_chrome_navigation_uses_one_shared_style_and_stable_scrollbar_gutter(self):
        headers = {"Host": "100.114.126.58:8080"}
        css = self.client.get("/static/sinposmart-ui.css").data.decode("utf-8")

        self.assertIn("scrollbar-gutter: stable;", css)
        self.assertIn(".page-chrome__actions .header-navigation-button {", css)
        for path in ("/task-entry", "/admin/disaster", "/admin/ems", "/admin/sinposmart"):
            with self.subTest(path=path):
                body = html.unescape(self.client.get(path, headers=headers).data.decode("utf-8"))
                self.assertIn('class="button secondary header-navigation-button"', body)

    def test_service_filtered_admin_pages_keep_their_entry_theme(self):
        headers = {"Host": "100.114.126.58:8080"}

        for path, accent in (("/admin/disaster", "disaster"), ("/admin/ems", "ems")):
            with self.subTest(path=path):
                body = html.unescape(self.client.get(path, headers=headers).data.decode("utf-8"))
                self.assertIn(f'<header class="page-chrome" data-page-accent="{accent}">', body)

    def test_page_chrome_keeps_mobile_and_accessibility_treatments(self):
        css = stylesheet_text(self.client.get("/static/sinposmart-ui.css"))

        self.assertIn("@media (max-width: 760px)", css)
        self.assertIn(".page-chrome {\n    align-items: stretch;\n    flex-direction: column;", css)
        self.assertIn(".page-chrome__actions .button {\n    width: 100%;", css)
        self.assertIn(".page-chrome h1 {\n  margin: 0;\n  color: var(--page-accent);", css)
        self.assertIn("@media (prefers-reduced-transparency: reduce)", css)
        self.assertIn(".page-chrome,\n  .choice-card {", css)

    def test_workspace_header_navigation_uses_shared_apple_material_style(self):
        headers = {"Host": "100.114.126.58:8080"}
        duty_body = html.unescape(self.client.get("/admin/sinposmart", headers=headers).data.decode("utf-8"))
        ems_body = html.unescape(self.client.get("/app", headers=headers).data.decode("utf-8"))
        disaster_body = html.unescape(self.client.get("/app/disaster", headers=headers).data.decode("utf-8"))
        base_css = stylesheet_text(self.client.get("/static/sinposmart-ui.css"))
        workspace_css = stylesheet_text(self.client.get("/static/sinposmart-workspace.css"))

        self.assertIn('class="button secondary header-navigation-button" href="/">返回首頁</a>', duty_body)
        self.assertEqual(2, ems_body.count("header-navigation-button"))
        self.assertEqual(2, disaster_body.count("header-navigation-button"))
        self.assertIn(
            ".page-chrome .page-chrome__actions .header-navigation-button {\n"
            "  min-height: var(--control-height);\n"
            "  padding: 0 18px;\n"
            "  border-radius: 999px;",
            base_css,
        )
        self.assertIn(
            ".page-chrome .page-chrome__actions .header-navigation-button {\n"
            "    min-height: var(--control-height);\n"
            "    padding: 0 14px;",
            base_css,
        )
        self.assertNotIn(
            ".workspace-page .page-chrome__actions .header-navigation-button {",
            workspace_css,
        )
        self.assertNotIn(".workspace-page .page-chrome h1 {", workspace_css)
        self.assertNotIn(".workspace-page .page-chrome__actions .button.secondary {", workspace_css)
        self.assertIn("backdrop-filter: blur(18px) saturate(150%);", base_css)

    def test_workspace_package_controls_are_compact_and_keep_selected_state(self):
        css_response = self.client.get("/static/sinposmart-workspace.css")
        css = stylesheet_text(css_response)
        css_response.close()
        self.import_case_for_form(
            {
                "case_id": "package-visual-state",
                "case_date": "2026/07/24",
                "case_time": "0915",
                "return_time": "1000",
                "address": "桃園市觀音區中山路1號",
                "personnel": ["甲"],
            }
        )
        disaster_body = html.unescape(self.client.get("/app/disaster").data.decode("utf-8"))

        self.assertIn(".workspace-page .package-buttons button {\n  min-height: 42px;", css)
        self.assertIn("font-size: var(--workspace-type-control-small);", css)
        self.assertIn(".workspace-page .package-buttons .package-button.is-active,", css)
        self.assertIn('data-action-text="現場待命"', disaster_body)
        self.assertNotIn('data-action-text="現場待命" aria-pressed=', disaster_body)
        self.assertNotIn("syncActionPackageButtons", disaster_body)
        self.assertIn("SinpoSmart - 值班後台", html.unescape(self.client.get("/admin/sinposmart").data.decode("utf-8")))

    def test_workspace_stylesheet_separates_date_selection_and_pads_duty_cards(self):
        response = self.client.get("/static/sinposmart-workspace.css")
        try:
            css = stylesheet_text(response)

            self.assertEqual(200, response.status_code)
            self.assertIn(
                ".workspace-page .day-link {\n"
                "  min-height: 40px;\n"
                "  border-color: transparent;\n"
                "  background: transparent;\n"
                "  color: var(--ink);",
                css,
            )
            self.assertIn(".workspace-page .event-card,\n.workspace-page .summary-card,\n"
                          ".workspace-page .empty {\n  padding: var(--card-padding);", css)
            self.assertIn(".workspace-page--duty .section {\n  padding: var(--card-padding);", css)
            self.assertIn("body.workspace-page--duty :is(.section-note, .event-title) { overflow-wrap: anywhere; }", css)
            self.assertIn(".workspace-page--duty .section {\n    padding: var(--card-padding);", css)
        finally:
            response.close()

    def test_workspace_secondary_controls_restore_visible_foreground_colors(self):
        response = self.client.get("/static/sinposmart-workspace.css")
        try:
            css = stylesheet_text(response)

            self.assertEqual(200, response.status_code)
            self.assertIn(".workspace-page .clear-button,\n.workspace-page .icon-button", css)
            self.assertIn("color: var(--failed);", css)
            self.assertIn(".workspace-page .qty-button,\n.workspace-page .clock-button", css)
            self.assertIn("color: var(--accent);", css)
        finally:
            response.close()

    def test_task_entry_only_shows_back_button_on_nas(self):
        nas_body = html.unescape(
            self.client.get("/task-entry", headers={"Host": "100.114.126.58:8080"}).data.decode("utf-8")
        )
        local_body = html.unescape(
            self.client.get("/task-entry", headers={"Host": "127.0.0.1:8090"}).data.decode("utf-8")
        )

        self.assertIn('<a class="button secondary header-navigation-button" href="/">返回首頁</a>', nas_body)
        self.assertNotIn('<a class="button secondary header-navigation-button" href="/">返回首頁</a>', local_body)

    def test_task_entry_explains_that_both_workflows_create_nas_folders(self):
        body = html.unescape(self.client.get("/task-entry").data.decode("utf-8"))

        self.assertIn("工作紀錄、車輛里程、加油紀錄、NAS 資料夾建立", body)
        self.assertIn("工作紀錄、車輛里程、加油紀錄、消毒記錄、救護耗材、民力系統、NAS 資料夾建立", body)

    def test_admin_filters_and_home_links_use_apple_control_styles(self):
        task_entry_body = html.unescape(
            self.client.get("/task-entry", headers={"Host": "100.114.126.58:8080"}).data.decode("utf-8")
        )
        disaster_body = html.unescape(self.client.get("/admin/disaster").data.decode("utf-8"))
        ems_body = html.unescape(self.client.get("/admin/ems").data.decode("utf-8"))

        for body in (task_entry_body, disaster_body, ems_body):
            self.assertIn('class="button secondary header-navigation-button"', body)

        ui_response = self.client.get("/static/sinposmart-ui.css")
        admin_response = self.client.get("/static/sinposmart-admin.css")
        ui_css = ui_response.data.decode("utf-8").replace("\r\n", "\n")
        admin_css = admin_response.data.decode("utf-8").replace("\r\n", "\n")
        self.assertIn(".page-chrome__actions .button.secondary {", ui_css)
        self.assertIn("backdrop-filter: blur(18px) saturate(150%);", ui_css)
        self.assertIn(".result-filters {\n  display: flex;\n  flex-wrap: wrap;\n  width: fit-content;", admin_css)
        self.assertIn("gap: 4px;\n  margin-bottom: 14px;\n  padding: 5px;", admin_css)
        self.assertIn(".result-filter {\n  min-height: 40px;", admin_css)
        self.assertIn("border-color: transparent;\n  border-radius: 11px;\n  background: transparent;", admin_css)
        self.assertIn(
            '.result-filters[aria-label="執行結果分類"] {\n'
            "    display: grid;\n"
            "    width: 100%;\n"
            "    grid-template-columns: repeat(2, minmax(0, 1fr));",
            admin_css,
        )
        ui_response.close()
        admin_response.close()

    def test_ems_and_disaster_pages_use_service_specific_worker_titles(self):
        ems_body = html.unescape(self.client.get("/app").data.decode("utf-8"))
        disaster_body = html.unescape(self.client.get("/app/disaster").data.decode("utf-8"))

        self.assertIn("<title>SinpoSmart - 救護Worker</title>", ems_body)
        self.assertIn("<h1>SinpoSmart - 救護Worker</h1>", ems_body)
        self.assertIn("<title>SinpoSmart - 救災Worker</title>", disaster_body)
        self.assertIn("<h1>SinpoSmart - 救災Worker</h1>", disaster_body)

    def test_disaster_page_uses_approved_layout_and_dynamic_vehicle_cards(self):
        self.import_case_for_form(
            {
                "case_id": "fire-layout",
                "case_date": "2026/07/22",
                "case_time": "1207",
                "return_time": "1300",
                "address": "桃園市觀音區金華路31號",
                "personnel": ["甲", "乙", "丙"],
            }
        )
        response = self.client.get("/app/disaster")
        body = html.unescape(response.data.decode("utf-8"))
        workspace_css_response = self.client.get("/static/sinposmart-workspace.css")
        workspace_css = stylesheet_text(workspace_css_response)
        workspace_css_response.close()

        self.assertEqual(200, response.status_code)
        self.assertIn('<html lang="zh-Hant" data-ui="task-console">', body)
        self.assertNotIn('<a class="button secondary" href="/task-entry">返回上一頁</a>', body)
        self.assertLess(body.index("案件地址"), body.index("案件時間"))
        self.assertLess(body.index("案件時間"), body.index("案件類型"))
        self.assertLess(body.index("出動車輛"), body.index("工作紀錄"))
        self.assertIn("轄內A2", body)
        self.assertIn("轄內A3", body)
        self.assertIn("新增車輛", body)
        self.assertNotIn("<h3>處理情形補充</h3>", body)
        self.assertIn('處理情形補充 <small class="field-label-helper">（可以自行輸入增減）</small>', body)
        self.assertNotIn("<h3>處理情形套餐</h3>", body)
        self.assertNotIn("服勤人員</label>", body)
        self.assertNotIn('name="duty_item"', body)
        self.assertLess(body.index("指揮官"), body.index("出動車輛"))
        self.assertLess(body.index("將建立的 NAS 資料夾名稱"), body.index("行車紀錄器分類"))
        self.assertIn('class="field-visual is-pending"', body)
        self.assertIn('class="field-error-mark" aria-hidden="true">*</span>', body)
        self.assertIn('id="client-form-errors"', body)
        self.assertNotIn("救災車設定", body)
        self.assertIn('.time-field { display: grid; grid-template-columns: minmax(0, 1fr) 104px 52px;', body)
        self.assertIn('#disaster-form .grid { column-gap: 10px; row-gap: 0; }', body)
        self.assertIn('class="clock-button" id="now-time" aria-label="帶入現在時間"', body)
        self.assertIn('data-vehicle-return-now aria-label="帶入現在時間"', body)
        self.assertIn('<strong class="vehicle-card-title" data-vehicle-title>', body)
        self.assertIn(".workspace-page .vehicle-card-title {\n  color: var(--accent);", workspace_css)
        self.assertNotIn("[data-required-message=\"請填寫處理情形\"] .field-label-title", body)
        self.assertIn("return vehicle&&driver?`${vehicle}司機:${driver}`:'';", body)
        self.assertIn("const assignmentText=assignments.length?assignments.join('、'):'尚未選擇車輛／司機／指揮官';", body)
        self.assertNotIn("帶隊官:${teamLeader}", body)
        self.assertIn("card.querySelector('[data-vehicle-return-now]').addEventListener('click'", body)

    def test_disaster_processing_controls_keep_readable_text_and_setting_page_actions_horizontal(self):
        self.import_case_for_form(
            {
                "case_id": "fire-processing-controls",
                "case_date": "2026/07/22",
                "case_time": "1207",
                "address": "桃園市觀音區",
                "personnel": ["甲"],
            }
        )

        disaster_body = html.unescape(self.client.get("/app/disaster").data.decode("utf-8"))
        workspace_css_response = self.client.get("/static/sinposmart-workspace.css")
        workspace_css = stylesheet_text(workspace_css_response)
        workspace_css_response.close()
        settings_body = html.unescape(
            self.client.get("/admin/disaster-vehicles", headers={"Host": "100.114.126.58:8080"}).data.decode("utf-8")
        )

        self.assertIn(".workspace-page .package-cluster {", workspace_css)
        self.assertIn(".workspace-page .package-group-label {", workspace_css)
        self.assertIn(".workspace-page .package-buttons button {\n  min-height: 42px;", workspace_css)
        self.assertNotIn("#disaster-form .package-buttons button", disaster_body)
        self.assertNotIn("<h3>處理情形補充</h3>", disaster_body)
        self.assertNotIn("<h3>處理情形套餐</h3>", disaster_body)
        self.assertIn('<span class="package-group-label">套餐帶入</span>', disaster_body)
        self.assertIn('class="package-buttons" aria-label="處理情形套餐"', disaster_body)
        package_label_index = disaster_body.index('<span class="package-group-label">套餐帶入</span>')
        package_buttons_index = disaster_body.index('<div class="package-buttons" aria-label="處理情形套餐">')
        self.assertLess(package_label_index, package_buttons_index)
        self.assertIn('data-required-message="請填寫處理情形"', disaster_body)
        self.assertIn("處理情形補充 <small class=\"field-label-helper\">（可以自行輸入增減）</small>", disaster_body)
        self.assertIn('class="field-label-title processing-section-title">處理情形補充', disaster_body)
        self.assertIn('<h3 class="processing-section-title">處理情形預覽</h3>', disaster_body)
        self.assertIn(".workspace-page .field-label-helper {", workspace_css)
        self.assertIn(
            ".workspace-page--disaster-task .processing-section-title {\n"
            "  font-size: var(--type-subsection);\n"
            "  font-weight: var(--weight-heading);\n"
            "  letter-spacing: -.01em;\n"
            "  line-height: 1.35;",
            workspace_css,
        )
        self.assertIn(
            ".workspace-page--disaster-task #action-note,\n"
            ".workspace-page--disaster-task #processing-preview {\n"
            "  font-family: inherit;\n"
            "  font-size: var(--workspace-type-body);\n"
            "  font-weight: var(--weight-body);\n"
            "  line-height: var(--leading-body);",
            workspace_css,
        )
        self.assertIn("return vehicle&&driver?`${vehicle}司機:${driver}`:'';", disaster_body)
        self.assertIn("const assignmentText=assignments.length?assignments.join('、'):'尚未選擇車輛／司機／指揮官';", disaster_body)
        self.assertIn(
            "document.getElementById('processing-preview').textContent=`1.${assignmentText}\\n2.${document.getElementById('action-note').value}`;",
            disaster_body,
        )
        self.assertIn(
            ".workspace-page .package-cluster {\n"
            "  display: flex;\n"
            "  align-items: center;\n"
            "  flex-wrap: nowrap;",
            workspace_css,
        )
        self.assertIn("  flex: 1 1 0;\n  flex-wrap: wrap;", workspace_css)
        self.assertIn(
            ".workspace-page--disaster-task .package-cluster {\n  margin-bottom: 12px;",
            workspace_css,
        )
        self.assertIn("textarea { width: 100%; min-height: 240px;", settings_body)
        self.assertIn("#action-packages { min-height: 360px; }", settings_body)
        self.assertIn('id="action-packages" name="action_packages" rows="12"', settings_body)
        self.assertIn(".delete-form { display: flex; align-items: center; justify-content: flex-end; min-height: 44px;", settings_body)
        self.assertIn("white-space: nowrap;", settings_body)

    def test_disaster_page_hides_form_until_case_is_imported(self):
        body = html.unescape(self.client.get("/app/disaster").data.decode("utf-8"))

        self.assertNotIn('id="disaster-form"', body)
        self.assertIn("請先從上方案件按「帶入」，下方輸入欄位才會開啟。", body)

    def test_disaster_page_uses_ems_lookup_bubble_and_control_dimensions(self):
        cases_dir = app_module.artifacts_dir / "cases"
        cases_dir.mkdir(parents=True, exist_ok=True)
        app_module.write_json_atomic(
            cases_dir / "latest.json",
            {
                "status": "cases_loaded",
                "detail": "已查到 6 筆 24 小時內案件，並讀取出勤人員。",
                "lookup_range": "24h",
                "cases": [{"case_id": "fire-1", "title": "火警", "case_time": "1207"}],
            },
        )

        body = html.unescape(self.client.get("/app/disaster").data.decode("utf-8"))

        self.assertIn('class="lookup-message" role="status"', body)
        self.assertIn("已查到 6 筆 24 小時內案件，並讀取出勤人員。", body)
        self.assertIn("#disaster-form input,", body)
        self.assertIn("#disaster-form select { min-height: 46px; padding: 10px 12px; }", body)
        self.assertIn(".lookup-form button { min-width: 148px; }", body)
        self.assertIn(".case-card button { min-width: 88px; min-height: 50px;", body)
        self.assertIn(".case-card,\n    .recent-card {", body)
        self.assertIn(".case-title,\n    .recent-title {\n      color: var(--ink);", body)
        self.assertIn(".recent-main { display: grid; gap: 3px; min-width: 0; }", body)
        self.assertIn(".case-meta,\n    .recent-time,\n    .recent-meta,\n    .recent-progress {\n      color: var(--muted);", body)

    def test_disaster_clear_and_ems_case_data_layout_use_compact_fuel_controls(self):
        self.import_case_for_form(
            {
                "case_id": "layout-adjustments",
                "case_date": "2026/07/22",
                "case_time": "1207",
                "return_time": "1300",
                "address": "桃園市觀音區金華路31號",
                "personnel": ["甲"],
            }
        )
        disaster_body = html.unescape(self.client.get("/app/disaster").data.decode("utf-8"))
        self.client.post(
            "/cases/import",
            data={"return_to": "ems", "case_id": "layout-adjustments"},
            follow_redirects=False,
        )
        ems_body = html.unescape(self.client.get("/app").data.decode("utf-8"))

        self.assertIn('class="address-row"', disaster_body)
        self.assertIn('formaction="/cases/clear"', disaster_body)
        self.assertIn('name="return_to" value="disaster"', disaster_body)
        self.assertIn(">清除</button>", disaster_body)
        self.assertIn('class="check-item fuel-record-toggle full"', disaster_body)
        self.assertIn(".fuel-record-toggle input { width: 18px; height: 18px; min-height: 18px;", disaster_body)

        self.assertIn('<section class="site-card" data-site-card="work-record">', ems_body)
        self.assertIn('<div class="site-card-heading">', ems_body)
        self.assertIn('<h2>案件資料</h2>', ems_body)
        self.assertIn("案件地址", ems_body)
        self.assertNotIn("案發地址", ems_body)
        self.assertNotIn("使用耗材", ems_body)
        self.assertNotIn('<section class="site-card" data-site-card="mileage">', ems_body)
        work_record_start = ems_body.index('data-site-card="work-record"')
        first_section_end = ems_body.index("</section>", work_record_start)
        self.assertLess(ems_body.index('name="mileage"', work_record_start), first_section_end)
        self.assertLess(ems_body.index('data-last-mileage-for="vehicle"', work_record_start), first_section_end)
        self.assertIn("#task-form .fuel-record-toggle input,", ems_body)
        self.assertIn("#task-form .disinfection-grid .check-item input { width: 18px; height: 18px; min-height: 18px;", ems_body)

    def test_fuel_totals_are_displayed_without_decimal_places(self):
        self.import_case_for_form(
            {
                "case_id": "fuel-total-format",
                "case_date": "2026/07/22",
                "case_time": "1207",
                "return_time": "1300",
                "address": "桃園市觀音區",
                "personnel": ["甲"],
            }
        )

        disaster_body = html.unescape(self.client.get("/app/disaster").data.decode("utf-8"))
        self.client.post(
            "/cases/import",
            data={"return_to": "ems", "case_id": "fuel-total-format"},
            follow_redirects=False,
        )
        ems_body = html.unescape(self.client.get("/app").data.decode("utf-8"))

        for body in (ems_body, disaster_body):
            self.assertIn("最終總價：0", body)
            self.assertNotIn("最終總價：0.00", body)
            self.assertIn("Math.round", body)

    def test_disaster_case_lookup_and_import_return_to_disaster_page(self):
        cases_dir = app_module.artifacts_dir / "cases"
        cases_dir.mkdir(parents=True, exist_ok=True)
        app_module.write_json_atomic(
            cases_dir / "latest.json",
            {
                "status": "cases_loaded",
                "updated_at": "2026-07-22T12:00:00",
                "cases": [{"case_id": "fire-1", "title": "火警", "case_time": "1207"}],
            },
        )

        page = self.client.get("/app/disaster")
        body = html.unescape(page.data.decode("utf-8"))
        self.assertIn('action="/cases/query"', body)
        self.assertIn('name="return_to" value="disaster"', body)
        self.assertIn('action="/cases/import"', body)

        query = self.client.post("/cases/query", data={"return_to": "disaster"})
        self.assertEqual("/app/disaster", query.headers["Location"])

        imported = self.client.post(
            "/cases/import",
            data={"return_to": "disaster", "case_id": "fire-1"},
        )
        self.assertEqual("/app/disaster#disaster-form", imported.headers["Location"])

    def test_ems_import_uses_case_type_and_keeps_reason_selectable(self):
        cases = (
            ("緊急救護-急病", "救護"),
            ("火災-雜草火警", "火災"),
            ("災害搶救-水域搜救", "災害搶救"),
        )
        for index, (category, summary_type) in enumerate(cases, start=1):
            with self.subTest(category=category):
                self.import_case_for_form(
                    {
                        "case_id": f"duty-item-{index}",
                        "case_date": "2026/07/25",
                        "case_time_hhmm": "1153",
                        "return_time_hhmm": "1306",
                        "address": "桃園市觀音區",
                        "category": category,
                        "reason": "急病",
                        "personnel": ["甲"],
                    }
                )

                body = html.unescape(self.client.get("/app").data.decode("utf-8"))

                self.assertIn(
                    f'<option value="{summary_type}" selected>{summary_type}</option>',
                    body,
                )
                self.assertIn('<select name="summary_type" id="summary-type"', body)
                self.assertIn('name="case_reason" id="case-reason" required', body)
                self.assertNotIn('name="case_reason" id="case-reason" disabled', body)

    def test_ems_template_remains_renderable_during_controller_restart_gap(self):
        real_render_template = app_module.render_template

        def render_with_pre_case_type_controller(template_name, **context):
            context.pop("disaster_reason_options_by_type", None)
            return real_render_template(template_name, **context)

        with mock.patch.object(app_module, "render_template", side_effect=render_with_pre_case_type_controller):
            response = self.client.get("/app")

        self.assertEqual(200, response.status_code)
        body = html.unescape(response.data.decode("utf-8"))
        self.assertIn("const reasonOptionsByType = {", body)

    def test_duty_case_not_found_is_an_actionable_failure(self):
        self.assertEqual("找不到案件", app_module.status_label("duty_case_not_found"))
        self.assertEqual("failed", app_module.status_class("duty_case_not_found"))

    def test_disaster_form_shows_full_case_date_and_type_specific_reasons(self):
        self.import_case_for_form(
            {
                "case_id": "rescue-reasons",
                "case_date": "2026/07/22",
                "case_time_hhmm": "1207",
                "return_time_hhmm": "1300",
                "address": "桃園市觀音區",
                "category": "災害搶救-輸電線路災害",
                "summary_type": "災害搶救",
                "reason": "輸電線路災害",
                "personnel": ["甲"],
            }
        )

        body = html.unescape(self.client.get("/app/disaster").data.decode("utf-8"))

        self.assertIn('name="case_date" inputmode="numeric" autocomplete="off" placeholder="YYYY/MM/DD" value="2026/07/22"', body)
        self.assertIn('type="text" name="return_date" id="return-date" inputmode="numeric" autocomplete="off" placeholder="YYYY/MM/DD" value="2026/07/22"', body)
        self.assertIn('<option value="救護">救護</option>', body)
        summary_select = body[body.index('<select name="summary_type"'):]
        summary_select = summary_select[:summary_select.index("</select>")]
        self.assertNotIn('<option value="其他">其他</option>', summary_select)
        self.assertIn('<option value="輸電線路災害" selected>輸電線路災害</option>', body)
        self.assertIn('<option value="溺水">溺水</option>', body)
        self.assertIn('<option value="公用氣體及油類管路災害">公用氣體及油類管路災害</option>', body)
        self.assertIn("summaryType.addEventListener('change'", body)

    def test_disaster_import_normalizes_ems_case_type_and_keeps_lookup_reason(self):
        self.import_case_for_form(
            {
                "case_id": "ems-in-disaster",
                "case_date": "2026/07/22",
                "case_time_hhmm": "1207",
                "return_time_hhmm": "1300",
                "address": "桃園市觀音區",
                "category": "緊急救護-特殊救護事由",
                "reason": "特殊救護事由",
                "personnel": ["甲"],
            }
        )

        body = html.unescape(self.client.get("/app/disaster").data.decode("utf-8"))

        self.assertIn('<option value="救護" selected>救護</option>', body)
        self.assertIn('<option value="特殊救護事由" selected>特殊救護事由</option>', body)

    def test_other_false_alarm_import_is_classified_as_disaster_rescue(self):
        self.import_case_for_form(
            {
                "case_id": "other-false-alarm",
                "case_date": "2026/07/22",
                "case_time_hhmm": "1207",
                "return_time_hhmm": "1300",
                "address": "桃園市觀音區",
                "category": "其他-誤(謊)報",
                "reason": "誤(謊)報",
                "personnel": ["甲"],
            }
        )

        body = html.unescape(self.client.get("/app/disaster").data.decode("utf-8"))

        self.assertIn('<option value="災害搶救" selected>災害搶救</option>', body)
        self.assertIn('<option value="誤(謊)報" selected>誤(謊)報</option>', body)

    def test_disaster_false_alarm_uses_false_alarm_recorder_folder(self):
        self.import_case_for_form(
            {
                "case_id": "fire-false-alarm",
                "case_date": "2026/07/22",
                "case_time_hhmm": "1207",
                "return_time_hhmm": "1300",
                "address": "桃園市觀音區",
                "category": "火災-誤(謊)報",
                "summary_type": "火災",
                "reason": "誤(謊)報",
                "personnel": ["甲"],
            }
        )

        body = html.unescape(self.client.get("/app/disaster").data.decode("utf-8"))

        self.assertIn('<option value="誤報">誤報</option>', body)
        self.assertIn("const localFalseAlarm=summaryType.value==='火災'&&['誤報','誤(謊)報'].includes(reason.value);", body)
        self.assertIn("const falseAlarmCategories=new Set(['轄內其他案件','支援他轄']);", body)
        self.assertIn("if(localFalseAlarm&&!falseAlarmCategories.has(category.value)) category.value='轄內其他案件';", body)
        self.assertIn("const localFalseAlarmOther=localFalseAlarm&&category.value==='轄內其他案件';", body)
        self.assertIn("subcategoryInput.value='誤報';", body)
        self.assertNotIn("\n      category.disabled=true;", body)
        self.assertNotIn('name="team_leader"', body)
        self.assertNotIn("帶隊官", body)

    def _run_disaster_driver_options(self, initial, actions):
        if not shutil.which("node"):
            self.skipTest("Node.js required for disaster driver behavior tests")
        template = Path(__file__).resolve().parents[1] / "WinPython_公務電腦使用包" / "templates" / "disaster_task.html"
        source = template.read_text(encoding="utf-8")
        block = re.search(r"(?ms)^  function (?:updateDriverOptions|bindCard)\(.*?(?=^  function updatePreview\()", source)
        self.assertIsNotNone(block)
        script = r"""
const input = JSON.parse(require('fs').readFileSync(0, 'utf8'));
const vm = require('vm');
function control(value = '', values = null) {
  const field = {value, type: 'text', checked: false, hidden: false, handlers: {},
    addEventListener(type, fn) {(this.handlers[type] ||= []).push(fn);},
    fire(type) {for (const fn of this.handlers[type] || []) fn({target: this});}};
  if (values) {
    field.options = values.map(value => ({value, hidden: false, disabled: false}));
    Object.defineProperty(field, 'selectedIndex', {set(index) {this.value = this.options[index].value;}});
  }
  return field;
}
let cards = [];
function card(driver) {
  const fields = {'[name="driver"]': control(driver, ['', '甲', '乙', '丙', '丁']),
    '[name="vehicle"]': control('車輛', ['', '車輛']), '.fuel-toggle': control(),
    '[name="vehicle_return_date"]': control(), '[name="vehicle_return_time"]': control(),
    '[name="fuel_quantity"]': control(), '[name="fuel_unit_price"]': control(),
    '[data-vehicle-title]': control(), '[data-vehicle-return-now]': control(),
    '.remove-vehicle': control(), '.fuel-fields': {hidden: true}};
  fields['.fuel-toggle'].type = 'checkbox';
  const item = {dataset: {}, fields, querySelector: selector => fields[selector],
    querySelectorAll(selector) {
      if (selector === 'select') return [fields['[name="vehicle"]'], fields['[name="driver"]']];
      if (selector === 'input') return ['.fuel-toggle', '[name="vehicle_return_date"]',
        '[name="vehicle_return_time"]', '[name="fuel_quantity"]', '[name="fuel_unit_price"]'].map(key => fields[key]);
      return [fields['[name="fuel_quantity"]'], fields['[name="fuel_unit_price"]']];
    },
    remove() {cards.splice(cards.indexOf(this), 1);},
    cloneNode() {
      const copy = card(fields['[name="driver"]'].value);
      copy.dataset.bound = this.dataset.bound;
      copy.fields['[name="driver"]'].options = fields['[name="driver"]'].options.map(option => ({...option}));
      return copy;
    }};
  return item;
}
cards = input.initial.map(card);
const list = {get children() {return cards;}, get firstElementChild() {return cards[0];},
  querySelectorAll: selector => selector === '.vehicle-card' ? cards : cards.map(item => item.fields['[name="driver"]']),
  appendChild: item => cards.push(item)};
const add = control(), commander = control('甲', ['', '甲', '乙', '丙', '丁']);
const noop = () => {};
const context = {list, document: {getElementById: () => add}, form: {elements: {commander}},
  topReturnDate: {value: '2026/10/18'}, topReturn: {value: '1200'}, updateFuelFields: noop,
  updateLastMileageHint: noop, updateCurrentPackages: noop, updateRequiredHints: noop,
  updatePreview: noop, updateFolderPreview: noop, updateFuelTotal: noop, dateNow: noop, hhmmNow: noop};
vm.runInNewContext(input.source, context);
context.reindexCards();
const snapshot = () => ({values: cards.map(item => item.fields['[name="driver"]'].value),
  options: cards.map(item => Object.fromEntries(item.fields['[name="driver"]'].options.map(option =>
    [option.value, [option.hidden, option.disabled]]))),
  commander: {value: commander.value, options: commander.options}});
const states = [snapshot()];
for (const [type, index, value] of input.actions) {
  if (type === 'change') {const field = cards[index].fields['[name="driver"]']; field.value = value; field.fire('change');}
  if (type === 'remove') cards[index].fields['.remove-vehicle'].fire('click');
  if (type === 'add') add.fire('click');
  states.push(snapshot());
}
process.stdout.write(JSON.stringify(states));
"""
        result = subprocess.run([shutil.which("node"), "-e", script],
                                input=json.dumps(dict(source=block.group(0), initial=initial, actions=actions)),
                                text=True, encoding="utf-8", capture_output=True, timeout=10)
        self.assertEqual(0, result.returncode, result.stderr)
        return json.loads(result.stdout)

    def test_disaster_driver_choices_are_mutually_exclusive_for_every_vehicle(self):
        states = self._run_disaster_driver_options(["", "", ""],
                                                   [("change", 0, "甲"), ("change", 1, "乙"), ("change", 2, "丙")])
        self.assertEqual([True, True], states[1]["options"][2]["甲"])
        self.assertEqual([True, True], states[2]["options"][2]["乙"])
        self.assertEqual(["甲", "乙", "丙"], states[-1]["values"])
        for index, own in enumerate(("甲", "乙", "丙")):
            self.assertEqual([False, False], states[-1]["options"][index][own])
            self.assertEqual([False, False], states[-1]["options"][index][""])
            for other in {"甲", "乙", "丙"} - {own}:
                self.assertEqual([True, True], states[-1]["options"][index][other])
        self.assertEqual(states[0]["commander"], states[-1]["commander"])

    def test_disaster_driver_change_and_clear_release_choices_without_changing_other_drivers(self):
        states = self._run_disaster_driver_options(["甲", "乙", "丙"], [("change", 0, "丁"), ("change", 1, "")])
        self.assertEqual(["丁", "乙", "丙"], states[1]["values"])
        self.assertEqual([False, False], states[1]["options"][1]["甲"])
        self.assertEqual([True, True], states[1]["options"][2]["丁"])
        self.assertEqual(["丁", "", "丙"], states[2]["values"])
        self.assertEqual([False, False], states[2]["options"][0]["乙"])

    def test_disaster_driver_remove_and_new_clone_recalculate_options(self):
        states = self._run_disaster_driver_options(["甲", "乙", "丙"],
                                                   [("remove", 1), ("add",), ("change", 2, "乙"), ("add",)])
        self.assertEqual(["甲", "丙"], states[1]["values"])
        self.assertEqual([False, False], states[1]["options"][0]["乙"])
        self.assertEqual(["甲", "丙", ""], states[2]["values"])
        self.assertEqual([True, True], states[2]["options"][2]["甲"])
        self.assertEqual([True, True], states[2]["options"][2]["丙"])
        self.assertEqual(["甲", "丙", "乙", ""], states[-1]["values"])
        self.assertEqual([True, True], states[-1]["options"][3]["乙"])
        self.assertEqual([False, False], states[-1]["options"][3]["丁"])

    def test_disaster_duplicate_prefilled_driver_clears_only_later_duplicate(self):
        state = self._run_disaster_driver_options(["甲", "甲", "乙"], [])[0]
        self.assertEqual(["甲", "", "乙"], state["values"])
        self.assertEqual([False, False], state["options"][0]["甲"])
        self.assertEqual([True, True], state["options"][1]["甲"])

    def _run_disinfection_counts(self, counts, actions=(), *, initialize=True, checked=None):
        if not shutil.which("node"):
            self.skipTest("Node.js required for disinfection count behavior tests")
        template = Path(__file__).resolve().parents[1] / "WinPython_公務電腦使用包" / "templates" / "new_task.html"
        source = template.read_text(encoding="utf-8")
        block = re.search(r"(?ms)^    function patientSummaryFromCounts\(.*?(?=^    function taskFieldValue)", source)
        self.assertIsNotNone(block)
        script = r"""
const input = JSON.parse(require('fs').readFileSync(0, 'utf8'));
const fields = {}, boxes = {};
for (const suffix of ['', '_2']) {
  for (const [index, name] of ['patient_male_count', 'patient_female_count', 'refusal_male_count', 'refusal_female_count'].entries()) {
    fields[name + suffix] = {value: String(input.counts[suffix][index]), listeners: {},
      addEventListener(type, fn) {this.listeners[type] = fn;}};
  }
  for (const name of ['patient_summary', 'refusal_summary']) fields[name + suffix] = {value: ''};
  boxes['disinfection_items' + suffix] = input.items.map((value, index) => ({value, checked: input.checked.includes(index + 1)}));
}
const context = {disinfectionItemOptions: input.items, autoCheckedDisinfectionItems: new Map(),
  autoCheckedDisinfectionItems2: new Map(), updateFieldVisualHints() {}, document: {
    querySelector(selector) {return fields[selector.match(/name="([^"]+)"/)[1]] || null;},
    querySelectorAll(selector) {return boxes[selector.match(/name="([^"]+)"/)[1]] || [];}
  }};
require('vm').runInNewContext(input.source, context);
for (const suffix of ['', '_2']) {
  context.bindPatientSummaryCounts(suffix);
  if (input.initialize) context.applyDisinfectionCountRule(suffix);
}
const snapshot = () => Object.fromEntries(Object.entries(boxes).map(([key, list]) =>
  [key, list.flatMap((box, index) => box.checked ? [index + 1] : [])]));
const states = [snapshot()];
for (const [field, value] of input.actions) {
  fields[field].value = String(value);
  fields[field].listeners.change();
  states.push(snapshot());
}
process.stdout.write(JSON.stringify(states));
"""
        result = subprocess.run([shutil.which("node"), "-e", script],
                                input=json.dumps(dict(source=block.group(0), items=app_module.DISINFECTION_ITEM_OPTIONS,
                                                      counts=counts, actions=actions, initialize=initialize,
                                                      checked=checked or [])),
                                text=True, encoding="utf-8", capture_output=True, timeout=10)
        self.assertEqual(0, result.returncode, result.stderr)
        return json.loads(result.stdout)

    def test_disinfection_counts_switch_between_transport_refusal_and_no_patient(self):
        states = self._run_disinfection_counts({"": [1, 0, 0, 0], "_2": [0, 0, 0, 0]},
            [("refusal_female_count", 1), ("patient_male_count", 0), ("refusal_female_count", 0),
             ("patient_female_count", 2)])
        for index in (0, 1, 4):
            self.assertEqual([1, 2, 3, 9, 10, 17, 18, 19], states[index]["disinfection_items"])
        self.assertEqual([1, 9, 10, 17, 18, 19], states[2]["disinfection_items"])
        self.assertEqual([1], states[3]["disinfection_items"])

    def test_disinfection_counts_are_independent_and_keep_selected_items_in_submission(self):
        states = self._run_disinfection_counts({"": [0, 0, 0, 0], "_2": [0, 0, 2, 0]},
                                               [("patient_female_count_2", 1)])
        self.assertEqual([1], states[0]["disinfection_items"])
        self.assertEqual([1, 9, 10, 17, 18, 19], states[0]["disinfection_items_2"])
        self.assertEqual([1], states[1]["disinfection_items"])
        self.assertEqual([1, 2, 3, 9, 10, 17, 18, 19], states[1]["disinfection_items_2"])
        for state in states:
            data = MultiDict([("two_vehicle", "1"), ("vehicle", "新坡95"), ("vehicle_2", "新坡92")])
            for field, numbers in state.items():
                for number in numbers:
                    data.add(field, app_module.DISINFECTION_ITEM_OPTIONS[number - 1])
            request = app_module.request_from_form(data)
            self.assertEqual([app_module.DISINFECTION_ITEM_OPTIONS[number - 1] for number in state["disinfection_items"]], request.disinfection_items)
            self.assertEqual([app_module.DISINFECTION_ITEM_OPTIONS[number - 1] for number in state["disinfection_items_2"]], request.vehicle_entries[1].disinfection_items)

    def test_disinfection_edit_keeps_saved_selection_until_counts_change(self):
        states = self._run_disinfection_counts({"": [0, 0, 0, 0], "_2": [0, 0, 0, 0]},
                                               [("refusal_male_count", 1)], initialize=False, checked=[1, 20])
        self.assertEqual([1, 20], states[0]["disinfection_items"])
        self.assertEqual([1, 9, 10, 17, 18, 19], states[1]["disinfection_items"])
        self.assertEqual([1, 20], states[1]["disinfection_items_2"])

    def test_disinfection_count_initialization_only_applies_to_new_forms(self):
        body = self.client.get("/app").get_data(as_text=True)
        self.assertIn("const initializeDisinfectionFromCounts = true;", body)
        response = self.client.post("/tasks", data=self.valid_task_data(case_address="桃園市觀音區"))
        task_id = response.headers["Location"].rstrip("/").split("/")[-1]
        body = self.client.get(f"/tasks/{task_id}/edit").get_data(as_text=True)
        self.assertIn("const initializeDisinfectionFromCounts = false;", body)
        response = self.client.post("/tasks", data=self.valid_task_data(mileage=""))
        self.assertIn("const initializeDisinfectionFromCounts = false;", response.get_data(as_text=True))

    def _run_disaster_action_text(self, initial, additions):
        if not shutil.which("node"):
            self.skipTest("Node.js required for disaster action text behavior tests")
        template = Path(__file__).resolve().parents[1] / "WinPython_公務電腦使用包" / "templates" / "disaster_task.html"
        block = re.search(r"(?ms)^  function appendActionText\(text\)\{.*?^  \}", template.read_text(encoding="utf-8"))
        self.assertIsNotNone(block)
        script = r"""
const input = JSON.parse(require('fs').readFileSync(0, 'utf8'));
const note = {value: input.initial}, noop = () => {};
const context = {document: {getElementById: () => note}, updatePreview: noop, updateRequiredHints: noop};
require('vm').runInNewContext(input.source, context);
const states = [];
for (const text of input.additions) {context.appendActionText(text); states.push(note.value);}
process.stdout.write(JSON.stringify(states));
"""
        result = subprocess.run([shutil.which("node"), "-e", script],
                                input=json.dumps(dict(source=block.group(0), initial=initial, additions=additions)),
                                text=True, encoding="utf-8", capture_output=True, timeout=10)
        self.assertEqual(0, result.returncode, result.stderr)
        return json.loads(result.stdout)

    def test_disaster_rank_package_leaves_one_space_for_typing_and_joins_next_name(self):
        for rank in ("分隊長", "小隊長", "隊員"):
            with self.subTest(rank=rank):
                self.assertEqual([rank + " ", rank + " 甲"], self._run_disaster_action_text("", [rank, "甲"]))
                self.assertEqual(["現場處理，" + rank + " ", "現場處理，" + rank + " 甲"],
                                 self._run_disaster_action_text("現場處理", [rank, "甲"]))
        self.assertEqual(["分隊長 小隊長 ", "分隊長 小隊長 乙"],
                         self._run_disaster_action_text("分隊長 ", ["小隊長", "乙"]))

    def test_disaster_package_spacing_keeps_commas_and_internal_handwritten_spaces(self):
        self.assertEqual(["現場處理，乙", "現場處理，乙，乙"], self._run_disaster_action_text("現場處理", ["乙", "乙"]))
        self.assertEqual(["既有   手打 分隊長 甲"], self._run_disaster_action_text("  既有   手打 分隊長   ", ["  甲  "]))
        self.assertEqual(["", "甲", "甲"], self._run_disaster_action_text("  ", ["", "  甲  ", "   "]))
        self.assertEqual(["分隊長 "], self._run_disaster_action_text("分隊長 ", [""]))

    def test_disaster_false_alarm_rejects_categories_other_than_local_other_or_support(self):
        task_request = AmbulanceReturnRequest(
            task_id="false-alarm-category",
            created_at=datetime.now(),
            raw_text="",
            service_type="disaster",
            summary_type="火災",
            case_reason="誤(謊)報",
            recorder_category="轄內A3",
        )

        errors = app_module.validate_disaster_task_form(task_request)

        self.assertIn("誤(謊)報僅可選擇轄內其他案件或支援他轄", errors)

    def test_disaster_task_accepts_rescue_and_ems_case_types(self):
        base = [
            ("case_date", "2026/07/22"), ("case_time", "1207"),
            ("return_time", "1300"), ("case_address", "桃園市觀音區"),
            ("personnel", "甲"), ("commander", "甲"), ("action_note", "現場處理"),
            ("recorder_category", "轄內A3"),
            ("vehicle", "新坡11"), ("driver", "甲"), ("vehicle_return_time", "1300"), ("mileage", "100"),
        ]
        for case_id, summary_type, reason in (("RESCUE-TYPE", "災害搶救", "輸電線路災害"), ("EMS-TYPE", "救護", "特殊救護事由")):
            with self.subTest(summary_type=summary_type):
                data = MultiDict(base + [("case_id", case_id), ("summary_type", summary_type), ("case_reason", reason)])
                with mock.patch.object(app_module, "ensure_disaster_media_folders", return_value=[]):
                    response = self.client.post("/tasks/disaster", data=data, follow_redirects=False)
                self.assertEqual(302, response.status_code)

    def test_disaster_vehicle_settings_page_saves_recorder_code(self):
        nas_headers = {"Host": "100.114.126.58:8080"}
        page = self.client.get("/admin/disaster-vehicles", headers=nas_headers)
        body = html.unescape(page.data.decode("utf-8"))
        self.assertIn("救災各項設定", body)
        self.assertIn("行車紀錄器車號", body)
        self.assertNotIn('name="vehicle_type"', body)
        self.assertNotIn("現有車輛皆為內建；建立自訂車輛後才可刪除。", body)
        for retired_vehicle in ("新坡16", "新坡91", "新坡92", "新坡93"):
            self.assertNotIn(retired_vehicle, body)
        self.assertIn("main { max-width: 960px;", body)
        self.assertIn("repeating-linear-gradient", body)
        self.assertIn('class="vehicle-row header-row"', body)
        self.assertIn('class="button secondary header-navigation-button"', body)

        response = self.client.post(
            "/admin/disaster-vehicles",
            data={
                "label": "新坡71",
                "ppe_name": "FIRE-71",
                "recorder_code": "CAM71",
                "vehicle_type": "內建",
            },
            headers=nas_headers,
        )
        self.assertEqual(200, response.status_code)
        body = html.unescape(response.data.decode("utf-8"))
        self.assertIn("新坡71", body)
        self.assertIn("CAM71", body)
        self.assertIn('action="/admin/disaster-vehicles/delete"', body)
        settings = json.loads(
            (Path(self.tmp.name) / "settings" / "disaster_vehicles.json").read_text(encoding="utf-8")
        )
        saved_vehicle = next(item for item in settings["vehicles"] if item["label"] == "新坡71")
        self.assertEqual("自訂", saved_vehicle["vehicle_type"])

        self.import_case_for_form(
            {
                "case_id": "fire-vehicle-settings",
                "case_date": "2026/07/22",
                "case_time": "1207",
                "address": "桃園市觀音區",
                "personnel": ["甲"],
            }
        )
        disaster_page = self.client.get("/app/disaster")
        self.assertIn("新坡71", html.unescape(disaster_page.data.decode("utf-8")))

    def test_vehicle_settings_pages_share_columns_and_grow_for_large_text(self):
        nas_headers = {"Host": "100.114.126.58:8080"}
        ems_body = html.unescape(self.client.get("/admin/vehicles", headers=nas_headers).data.decode("utf-8"))
        disaster_body = html.unescape(
            self.client.get("/admin/disaster-vehicles", headers=nas_headers).data.decode("utf-8")
        )
        vehicle_headers = [
            "車輛代號",
            "車牌號碼",
            "行車紀錄器車號",
            "最新里程",
            "同步狀態",
            "操作",
        ]

        self.assertIn("救護登打設定", ems_body)
        self.assertIn("救護各項設定", ems_body)
        self.assertIn("救災登打設定", disaster_body)
        self.assertIn("救災各項設定", disaster_body)
        for body in (ems_body, disaster_body):
            self.assertNotIn('name="vehicle_type"', body)
            self.assertNotIn("現有車輛皆為內建；建立自訂車輛後才可刪除。", body)
            self.assertIn("--vehicle-row-height: 68px;", body)
            self.assertIn("--vehicle-card-height: 300px;", body)
            self.assertIn(".vehicle-row:not(.header-row) { min-height: var(--vehicle-row-height); height: auto; }", body)
            self.assertIn("min-height: var(--vehicle-card-height);", body)
            self.assertNotIn("height: var(--vehicle-card-height);\n", body.replace("min-height: var(--vehicle-card-height);\n", ""))
            self.assertIn("grid-template-rows: repeat(3, minmax(68px, auto)) minmax(52px, auto);", body)
            self.assertIn('"action action";', body)
            self.assertIn(".vehicle-sync .vehicle-value {", body)
            self.assertIn(".mileage-query-message {", body)
            self.assertNotIn('data-field="類型"', body)
            self.assertNotIn("vehicle-kind", body)
            for heading in vehicle_headers:
                self.assertIn(heading, body)
                self.assertIn(f'data-field="{heading}"', body)
        self.assertNotIn('action="/admin/vehicles/delete"', ems_body)
        self.assertNotIn('action="/admin/disaster-vehicles/delete"', disaster_body)

    def test_remote_current_vehicles_remain_built_in_when_legacy_snapshot_marks_them_custom(self):
        settings = app_module.normalize_remote_vehicle_settings(
            {
                "ems_vehicles": [
                    {"label": "新坡91", "ppe_name": "BGV-2310", "vehicle_type": "自訂"},
                    {"label": "自訂救護車", "ppe_name": "CUSTOM-EMS", "vehicle_type": "自訂"},
                ],
                "disaster_vehicles": [
                    {
                        "label": "新坡15",
                        "ppe_name": "FIRE-15",
                        "recorder_code": "15",
                        "vehicle_type": "自訂",
                    }
                ],
                "disaster_action_packages": ["現場待命"],
            }
        )

        self.assertIsNotNone(settings)
        assert settings is not None
        self.assertEqual("內建", settings["ems_vehicles"][0]["vehicle_type"])
        self.assertFalse(settings["ems_vehicles"][0]["is_custom"])
        self.assertEqual("自訂", settings["ems_vehicles"][1]["vehicle_type"])
        self.assertEqual("內建", settings["disaster_vehicles"][0]["vehicle_type"])

    def test_record_folder_preview_uses_shared_ems_and_disaster_rules(self):
        blank_disaster = self.client.post(
            "/api/record-folder-preview",
            data={"service_type": "disaster"},
        )
        self.assertEqual(200, blank_disaster.status_code)
        self.assertEqual([], blank_disaster.get_json()["paths"])
        self.assertIn("請先完成案件與車輛資料", blank_disaster.get_json()["detail"])

        ems = self.client.post(
            "/api/record-folder-preview",
            data={
                "service_type": "ems",
                "case_date": "2026/07/22",
                "case_time": "1207",
                "vehicle": "新坡91",
            },
        )
        self.assertEqual(["2026/7月/07221207-91"], ems.get_json()["paths"])

        disaster = self.client.post(
            "/api/record-folder-preview",
            data=MultiDict(
                [
                    ("service_type", "disaster"),
                    ("case_date", "2026/07/21"),
                    ("case_time", "1207"),
                    ("case_address", "桃園市觀音區金華路31號"),
                    ("summary_type", "火災"),
                    ("case_reason", "一般(集合)住宅"),
                    ("recorder_category", "轄內A3"),
                    ("vehicle", "新坡11"),
                    ("driver", "甲"),
                ]
            ),
        )
        self.assertEqual(
            ["115年/轄內A3/202607211207桃園市觀音區金華路31號(住宅火警)-11"],
            disaster.get_json()["paths"],
        )
        self.assertEqual(disaster.get_json()["paths"], disaster.get_json()["recorder_paths"])
        self.assertEqual([], disaster.get_json()["firecam_paths"])

        false_alarm = self.client.post(
            "/api/record-folder-preview",
            data=MultiDict(
                [
                    ("service_type", "disaster"),
                    ("case_date", "2026/07/21"),
                    ("case_time", "1207"),
                    ("case_address", "桃園市觀音區金華路31號"),
                    ("summary_type", "火災"),
                    ("case_reason", "誤(謊)報"),
                    ("recorder_category", "轄內其他案件"),
                    ("recorder_subcategory", "其他"),
                    ("vehicle", "新坡11"),
                    ("driver", "甲"),
                ]
            ),
        )
        self.assertEqual(
            ["115年/轄內其他案件/誤報/202607211207桃園市觀音區金華路31號(誤報)-11"],
            false_alarm.get_json()["paths"],
        )

        false_alarm_support = self.client.post(
            "/api/record-folder-preview",
            data=MultiDict(
                [
                    ("service_type", "disaster"),
                    ("case_date", "2026/07/21"),
                    ("case_time", "1207"),
                    ("case_address", "桃園市觀音區金華路31號"),
                    ("summary_type", "火災"),
                    ("case_reason", "誤(謊)報"),
                    ("recorder_category", "支援他轄"),
                    ("vehicle", "新坡11"),
                    ("driver", "甲"),
                ]
            ),
        )
        self.assertEqual(
            ["115年/支援他轄/202607211207桃園市觀音區金華路31號(誤報)-11"],
            false_alarm_support.get_json()["paths"],
        )

        missing_category = self.client.post(
            "/api/record-folder-preview",
            data=MultiDict(
                [
                    ("service_type", "disaster"),
                    ("case_date", "2026/07/21"),
                    ("case_time", "1207"),
                    ("case_address", "桃園市觀音區金華路31號"),
                    ("case_reason", "火災"),
                    ("vehicle", "新坡11"),
                    ("driver", "甲"),
                ]
            ),
        )
        self.assertEqual(200, missing_category.status_code)
        self.assertEqual([], missing_category.get_json()["paths"])
        self.assertEqual("請選擇行車紀錄器分類。", missing_category.get_json()["detail"])

    def test_disaster_task_detail_hides_ems_cards_and_shows_commander_and_processing(self):
        task = AmbulanceReturnRequest(
            task_id="disaster-detail",
            created_at=datetime.now(),
            raw_text="",
            service_type="disaster",
            case_date="2026/07/22",
            case_time="1207",
            return_time="1300",
            case_address="桃園市觀音區",
            case_reason="雜草(含廢棄物、墓地)",
            commander="指揮官甲",
            action_note="現場待命",
            vehicle_entries=[{"vehicle": "新坡11", "driver": "司機甲", "mileage": "100", "return_time": "1300"}],
        )
        self.store.create(task)

        body = html.unescape(self.client.get("/tasks/disaster-detail").data.decode("utf-8"))

        self.assertIn("指揮官甲", body)
        self.assertIn("現場待命", body)
        self.assertNotIn("<h3>耗材</h3>", body)
        self.assertNotIn("<h3>消毒</h3>", body)
        self.assertIn('href="/app/disaster"', body)
        self.assertNotIn("返回編輯", body)

        edit_get = self.client.get("/tasks/disaster-detail/edit")
        edit_post = self.client.post("/tasks/disaster-detail/edit", data={})
        self.assertEqual(409, edit_get.status_code)
        self.assertEqual(409, edit_post.status_code)
        self.assertIn("救災案件不使用救護編輯頁", edit_get.get_data(as_text=True))

    def test_disaster_mileage_hides_success_detail_and_keeps_failure_reason(self):
        task = AmbulanceReturnRequest(
            task_id="disaster-mileage-display", created_at=datetime.now(), raw_text="",
            service_type="disaster",
            vehicle_entries=[{"vehicle": "新坡11"}, {"vehicle": "新坡15"}],
        )
        self.store.create(task)
        payload = self.store.get(task.task_id)
        payload["site_statuses"]["vehicle_mileage"].update(
            status="vehicle_mileage_failed",
            vehicle_results={
                "新坡11": {
                    "status": "vehicle_mileage_saved",
                    "detail": "登入帳號：里程=任務司機。里程已重新查詢並核對儲存內容。",
                },
                "新坡15": {"status": "vehicle_mileage_failed", "detail": "里程紀錄時間重複"},
            },
        )
        self.store.save_payload(task.task_id, payload)

        page = self.client.get(f"/tasks/{task.task_id}")
        self.assertEqual(page.status_code, 200)
        body = page.get_data(as_text=True)
        self.assertNotIn("里程已重新查詢並核對儲存內容", body)
        self.assertIn('<span class="status complete">完成</span>', body)
        self.assertIn("里程紀錄時間重複", body)

    def test_ems_form_shows_folder_preview_and_live_fuel_total_without_changing_entry_route(self):
        self.import_case_for_form(
            {
                "case_id": "case-preview",
                "case_date": "2026/07/22",
                "case_time": "1207",
                "address": "桃園市觀音區",
                "personnel": ["甲"],
            }
        )
        response = self.client.get("/app")
        body = html.unescape(response.data.decode("utf-8"))

        for site_key in ("work-record", "mileage", "fuel", "consumables", "disinfection"):
            self.assertIn(f'data-site-card="{site_key}"', body)
        self.assertIn('id="record-folder-preview"', body)
        self.assertIn('class="site-card record-folder-preview"', body)
        self.assertIn('data-fuel-total', body)
        self.assertIn('/api/record-folder-preview', body)
        self.assertIn('action="/tasks"', body)
        self.assertIn('formAction.endsWith("/cases/clear")', body)
        self.assertIn('submitButton.disabled = true', body)

    def test_ems_and_disaster_time_inputs_show_hhmm_hint(self):
        self.import_case_for_form(
            {
                "case_id": "case-time-hints",
                "case_date": "2026/07/22",
                "case_time": "1207",
                "address": "獢?撣??喳?",
                "category": "緊急救護-急病",
                "personnel": ["A", "B", "C", "D"],
            }
        )

        ems_body = html.unescape(self.client.get("/app").data.decode("utf-8"))
        for field_name in ("case_time", "return_time", "fuel_time", "return_time_2", "fuel_time_2"):
            self.assertRegex(ems_body, rf'name="{field_name}"[^>]*placeholder="hhmm"')

        self.client.post(
            "/cases/import",
            data={"case_id": "case-time-hints", "return_to": "disaster"},
            follow_redirects=False,
        )
        disaster_body = html.unescape(self.client.get("/app/disaster").data.decode("utf-8"))
        for field_name in ("case_time", "return_time", "vehicle_return_time"):
            self.assertRegex(disaster_body, rf'name="{field_name}"[^>]*placeholder="hhmm"')

    def test_rest_history_only_verified_and_fresh(self):
        import sqlite3
        from ambulance_bot import overtime_web as web
        db=sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.row_factory=sqlite3.Row
        web.ensure_corrections(db)
        p=dict(personId="a"*32,name="甲",number="2",top=["休2","○停2休0"],
               details={"1":[["休息","08–10","2",""]],"2":[["休息","06–06","0",""]]})
        team=dict(month="115-12",mode="rest",job="one")
        items=[dict(no=2,day=d,name="甲",personId="a"*32,hours=[30,31],before=web.rest_signature(p,d))
               for d in (1,2)]
        web.log_corrections(db,team,items,[],10)
        def lookup(month,person):
            return web.correction_histories(db,month,[person]).get((person["name"],person.get("personId")))
        self.assertFalse(lookup("115-12",p))
        web.log_corrections(db,team,items,[[2,1],[2,1],[8,2]],11)
        def history():return lookup("115-12",p)
        self.assertEqual(list(history()),["1"])
        self.assertIsNone(history()["1"][0]["current"])
        p["number"]="25"
        p["details"]["1"]=[["休息","06–08","2",""]]
        def refresh(command):
            web.compare_corrections(db,dict(month="115-12",people=[p]),command,20)
        refresh(dict(action="query"))
        self.assertEqual(history()["1"][0]["current"],[30,31])
        p["details"]["1"]=[["休息","08–10","2",""]]
        refresh(dict(action="verify",index=0))
        refresh(dict(action="query",teamDays=[[25,"甲",2]]))
        self.assertEqual(history()["1"][0]["current"],[30,31])
        refresh(dict(action="duty",index=0))
        self.assertEqual(history()["1"][0]["current"],[8,9])
        self.assertFalse(lookup("115-12",dict(p,personId="b"*32)))
        self.assertFalse(lookup("115-12",dict(p,name="乙")))
        self.assertFalse(lookup("116-12",p))
        web.log_corrections(db,dict(team,job="two"),items,[[2,1]],30)
        self.assertEqual(len(history()["1"]),2)
        self.assertIsNone(history()["1"][0]["current"])
        web.log_corrections(db,dict(team,job="three",mode="rotation"),items,[[2,2]],31)
        p["top"][1]="○停2"
        p["details"]["2"]=[["停休","08–10","2",""]]
        refresh(dict(action="query"))
        self.assertEqual(history()["2"][0]["current"],"none")
        p["top"][1]="○停2休0"
        p["details"]["2"].append(["休息","06–06","0",""])
        refresh(dict(action="query"))
        self.assertEqual(history()["2"][0]["current"],[])
        self.assertEqual(history()["2"][0]["after"],"none")

    def test_rest_settlement(self):
        from ambulance_bot.overtime_web import correction_items, settle_rest
        for old in (0,1):
            p=dict(number="6",name="甲",role="隊員",top=[f"休{old}"],lower=[""],moves=[],
                   details={"1":[["休息",f"06-0{6+old}",str(old),""]]},workdays=1,rest_total=old,
                   rest_changes=[[1,list(range(30+old,32)),"missed","救護","2026-12-02",""]],
                   rest_sheet=[[1,2-old,"救護",0]])
            def items():
                return list(correction_items([p],[(6,"甲",{1:[30,31]})],"rest",115,closed=True).values())
            self.assertEqual(items()[0]["hours"],[30,31])
            self.assertEqual(items()[0]["old"],old)
            p["details"]["1"][0][3]="人工"
            self.assertFalse(items())
            p["details"]["1"]=[["休息","06-08","2",""]]
            p.update(top=["休2"],rest_total=2)
            self.assertFalse(items())
            settle_rest(p)
            self.assertEqual(p["rest_changes"][0][2],"away")
            self.assertEqual(p["rest_sheet"],[])

    def test_overtime_calendar_changes(self):
        from ambulance_bot.overtime_web import correction_items
        r=[1,[29],"return","救護","2026-11-27","2026-12-02"]
        p=dict(number="6",name="甲",role="隊員",top=["休3","休4"],lower=["",""],moves=[],
               details={"1":[["休息","05-08","3",""]]},workdays=2,rest_total=7,rest_changes=[r])
        def items():return list(correction_items([p],[(6,"甲",{1:[29,30,31]})],"rest",115).values())
        self.assertEqual(items()[0]["hours"],[30,31])
        from ambulance_bot.overtime_web import over_budget
        self.assertIsNone(over_budget(items()))
        self.assertEqual(over_budget(items()*2),6)
        r[2]="missed"
        r[1]=[29,30]
        self.assertEqual(items()[0]["hours"],[31])
        r[1]=[29]
        r[2]="return"
        p["rest_changes"]*=2
        self.assertFalse(items())
        p.update(top=["休2","休4"],rest_total=6,details={"1":[["休息","06-08","2",""]]})
        p["rest_changes"]=[r]
        self.assertFalse(items())
        p.update(top=["休3","休4"],rest_total=7,details={"1":[["休息","05-08","3","更正"]]})
        self.assertFalse(items())

    def test_overtime_captain_warnings(self):
        from ambulance_bot.overtime_web import identity_warnings
        captain=dict(role="分隊長",number="9",personId="",warnings=[
            "固定身分待核，已略過本人補查","統計查詢未確認"])
        member=dict(captain,role="隊員",number="1")
        self.assertEqual(identity_warnings(captain),["統計查詢未確認"])
        self.assertIn("固定身分待核，未連結跨月資料",identity_warnings(member))
        self.assertEqual(len(captain["warnings"]),2)

    def test_overtime_staff_identity(self):
        from ambulance_bot.overtime_web import staff_key, bind_legacy, check_person, correction_items
        import sqlite3
        from werkzeug.exceptions import Conflict
        db=sqlite3.connect(":memory:")
        db.execute("CREATE TABLE public_reasons(month,name,number,day,reason,PRIMARY KEY(month,name,number,day))")
        db.execute("CREATE TABLE rest_reasons(month,name,number,day,reason,PRIMARY KEY(month,name,number,day))")
        db.execute("CREATE TABLE travel_review(month,number,name,day,digest,PRIMARY KEY(month,number,name,day))")
        db.execute("INSERT INTO rest_reasons VALUES('115-12','甲','6',1,'火警')")
        db.execute("INSERT INTO travel_review VALUES('115-12','6','甲',2,'digest')")
        a,b="a"*32,"b"*32
        p=dict(name="甲",number="6",role="隊員",top=["休2"],lower=[""],moves=[],details={"1":[["休息","18–20","2",""]]})
        result=dict(month="115-12",people=[p])
        bind_legacy(db,result,[a])
        changed=dict(p,number="17")
        self.assertEqual(staff_key(p),staff_key(changed))
        self.assertNotEqual(staff_key(p),staff_key(dict(p,personId=b)))
        self.assertNotEqual(staff_key(p),staff_key(dict(p,name="乙")))
        self.assertEqual(db.execute("SELECT reason FROM rest_reasons WHERE number=?",(a,)).fetchone()[0],"火警")
        self.assertEqual(db.execute("SELECT digest FROM travel_review WHERE number=?",(a,)).fetchone()[0],"digest")
        self.assertEqual(check_person(result,dict(index=0,personId=a)),0)
        with self.assertRaises(Conflict):check_person(result,dict(index=0,personId=b))
        items=correction_items([p],[(6,"乙",{1:[10,11]}),(17,"甲",{1:[16,17]})],"rest",115)
        item,=items.values()
        self.assertEqual((item["no"],item["personId"]),(17,a))
        db.close()

    def test_office_public_notice_uses_approved_work_only(self):
        from ambulance_bot.overtime_web import approved_public_hours, keep_public_notice
        import copy
        ref=dict(state="符合",source="example",hours=["09-12","13-18"],title="訓練")
        self.assertEqual(approved_public_hours([ref]),8)
        self.assertEqual(approved_public_hours([dict(ref,hours=["09-12","13-17"])]),7)
        self.assertIsNone(approved_public_hours([dict(ref,hours=["09-13","12-16"])]))
        self.assertIsNone(approved_public_hours([dict(ref,state="通報衝突")]))
        p=dict(personId="a"*32,name="甲",top=["休1公3休1公5休14"],lower=["公11"],
               notices={"1":[ref]},public_leave={"1":["08-19"]},details={})
        after=dict(p,top=["連公"],notices={},details={"1":[["連休(公假)","08–20","8",""]]})
        def check(**changes):
            fresh=copy.deepcopy(dict(after,**changes))
            keep_public_notice(dict(people=[p]),dict(people=[fresh]))
            return fresh["notices"]
        self.assertEqual(check(),p["notices"])
        self.assertFalse(check(personId="b"*32))
        self.assertFalse(check(public_leave={"1":["08-17"]}))
        self.assertFalse(check(lower=["公10"]))
        self.assertFalse(check(top=["公5"]))
        self.assertEqual(check(notices={"1":[dict(state="通報衝突")]})["1"][0]["state"],"通報衝突")

    def test_overtime_stop_evidence(self):
        from ambulance_bot.overtime_web import confirmed_stop
        p=dict(top=["○停1"],lower=["停1"],stats={"1":[[1,1]]},details={"1":[["停休","08–09","1",""]]})
        self.assertTrue(confirmed_stop(p,1))
        import sqlite3
        from ambulance_bot.overtime_rules import stop_settings
        from ambulance_bot.overtime_web import _ensure_schema
        db=sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        _ensure_schema(db)
        person=dict(p,stats={},name="甲",personId="a"*32)
        def choice():
            return list(stop_settings(db,"115-12",[person]))[0][2]
        ref=choice()["ref"]
        db.execute("insert into monthly_annotations values(?,?,?,1)",("115-12",ref,"補休"))
        self.assertTrue(choice()["fallback"])
        person["stats"]=p["stats"]
        self.assertFalse(list(stop_settings(db,"115-12",[person])))
        person["stats"]={"1":[[1,0]]}
        self.assertFalse(list(stop_settings(db,"115-12",[person])))
        self.assertEqual(db.execute("SELECT text FROM monthly_annotations WHERE ref=?",(ref,)).fetchone()[0],"補休")
        for change in [dict(details={}),dict(lower=["停2"]),dict(approvals={"1":[[1,"補休"]]}),
                       dict(stats={"1":[[1,None]]}),dict(stats={"1":[[1,0],[1,1]]})]:
            self.assertFalse(confirmed_stop(dict(p,**change),1))

    def test_overtime_manual_times_yield_to_personal_records(self):
        from unittest.mock import patch
        import sqlite3
        from ambulance_bot import overtime_web as web
        db=sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.execute("CREATE TABLE monthly_annotations(month,ref,text,revision)")
        member=dict(name="甲",top=["補8休12","公6"],lower=["補8","公9"],details={})
        with patch.object(web,"unit_month_members",return_value={"member":member}):
            first,second=web.leave_settings(db,"115-12",{})
            with self.assertRaises(ValueError):
                web.normalize_leave_times("08-16",second["hours"])
            db.execute("INSERT INTO monthly_annotations VALUES(?,?,?,?)",("115-12",first["ref"],"12-20",1))
            member["hourly_leave"]={"1":["11-19"]}
            result=web.leave_settings(db,"115-12",{})[0]
            self.assertTrue(result["conflict"])
            self.assertEqual(member["hourly_leave"]["1"],["11-19"])
            member["top"][0]="補8休10"
            self.assertFalse(web.leave_settings(db,"115-12",{})[0]["text"])

    def test_overtime_monthly_limit_override(self):
        import sqlite3, json
        from contextlib import closing
        from ambulance_bot import overtime_web as web
        os.environ["REMOTE_UPDATE_ADMIN_TOKEN"]="admin-test"
        headers={"X-Sinpo-Overtime":"1"}
        self.client.post("/admin/overtime/access",headers=headers,
                         json=dict(action="setup",username="lead01",password="synthetic-test",admin="admin-test"))
        def post(month,action="read",**kw):
            return self.client.post("/admin/overtime/month",headers=headers,json=dict(month=month,action=action,**kw))
        path=app_module.artifacts_dir/"overtime/audit.sqlite"
        rule=dict(member=2,officer=4,monthly=3,extra=0)
        base=dict(duty=288,overtime=112,leaveDays=7,compCredit=12)
        # The installed version predates monthly overrides. Reproduce its exact stored format.
        with closing(sqlite3.connect(path)) as db,db:
            db.execute("INSERT INTO annual_rules VALUES('116',?)",(json.dumps(rule),))
            db.execute("INSERT INTO hour_limits VALUES('116',?)",(json.dumps(base),))
        self.assertEqual(post("116-02").json["limits"],base)
        web.apply_festival_limit(path)
        web.apply_festival_limit(path)
        for m in range(1,13):
            limits=post(f"116-{m:02}").json["limits"]
            self.assertEqual(limits,dict(base,overtime=172 if m==2 else 112,
                                         annualOvertime=112,monthlyOvertime={"02":172}))
        self.assertEqual(post("117-02").json["limits"],{})
        with closing(sqlite3.connect(path)) as db:
            self.assertEqual(db.execute("SELECT prior,actual FROM ot_operations WHERE month='116-02'").fetchall(),
                             [("112","172")])
        def change(changes,previous=None,period="116-02",**overrides):
            return post(period,"rules",rule=rule,limits=dict(base,monthlyOvertime=changes,**overrides),
                        previousMonthlyOvertime={"02":172} if previous is None else previous)
        for bad in ([],{"2":172},{"00":172},{"13":172},{"02":True},{"02":-1},{"02":745},{"02":None}):
            self.assertEqual(change(bad).status_code,400)
        self.assertEqual(change({"02":168},{}).status_code,409)
        self.assertEqual(change({"02":172,"03":140}).status_code,409)
        self.assertEqual(post("116-02","rules",rule=rule,limits=dict(base,overtime=172)).status_code,409)
        with mock.patch("ambulance_bot.overtime_month_commands.apply_annual_rule") as update:
            self.assertTrue(change({"02":172,"03":140},period="116-03").json["saved"])
            update.assert_not_called()
        self.assertEqual(post("116-03").json["limits"]["overtime"],140)
        self.assertEqual(change({}).status_code,409)
        self.assertTrue(change({"03":140},{"02":172,"03":140}).json["saved"])
        self.assertTrue(change({},{"03":140},period="116-03").json["saved"])
        web.apply_festival_limit(path)
        self.assertEqual(post("116-02").json["limits"],base)
        self.assertEqual(post("116-01").json["limits"],base)
        with closing(sqlite3.connect(path)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM months").fetchone()[0],0)
            stored=json.loads(db.execute("SELECT limits FROM hour_limits WHERE year='116'").fetchone()[0])
            self.assertNotIn("annualOvertime",stored)
            self.assertEqual(stored["monthlyOvertime"],{})

    def test_overtime_public_note_edit(self):
        import sqlite3, json
        os.environ["REMOTE_UPDATE_ADMIN_TOKEN"]="admin-test"
        headers={"X-Sinpo-Overtime":"1"}
        self.client.post("/admin/overtime/access",headers=headers,
                         json=dict(action="setup",username="lead01",password="synthetic-test",admin="admin-test"))
        def post(action="publicNote",**kw):
            return self.client.post("/admin/overtime/month",headers=headers,
                                    json=dict(action=action,month="115-12",**kw))
        p=dict(name="甲",role="隊員",number="3",personId="a"*32,plan={},notes={},capacity={},gaps={},
               workdays=0,rest_total=0,reports=[""]*3,top=["休2"]*31,lower=[""]*31,stats={},approvals={},
               moves=[],warnings=[],pending=[],summary=[],details={})
        p["top"][16:20]=["公3休1公3補2","連公","連公","●"]
        p["lower"][16:21]=["公10","公8","公8","公2","公3"]
        p["details"]={"17":[["公假","09–12","3","共識營"],["公假","13–16","3","共識營"],["補休","18–20","2",""]],
                      "18":[["連休(公假)","08–16","8","課程"]],
                      "19":[["連休(公假)","08–16","8","課程"]],
                      "20":[["公假","08–10","2","健康檢查"]],
                      "23":[["輪休公假","08–10","2","甲班"],["公假","10–11","1","乙班"]]}
        other=dict(p,name="乙",number="8",personId="b"*32)
        raw=json.dumps(dict(month="115-12",people=[p,other],queried="test",rule={},redDays=[]),ensure_ascii=False)
        db=sqlite3.connect(app_module.artifacts_dir/"overtime/audit.sqlite")
        try:
            db.execute("INSERT INTO months VALUES(?, 'job','done','',1,'{}',?,7,'')",("115-12",raw))
            db.commit()
            def notes():
                return [p["publicNotes"] for p in post("read").json["result"]["people"]]
            a,b=notes()
            self.assertEqual(set(a),{"17","18","19","20","21","23"})
            self.assertEqual([len(a["17"]),len(a["23"])],[1,2])
            self.assertEqual(a["21"][0]["kind"],"")
            self.assertNotEqual(a["23"][0]["ref"],a["23"][1]["ref"])
            def pick(x,original):
                return dict(ref=x["ref"],revision=x["revision"],original=original)
            original="公假6小時(09-12、13-16)   共識營"
            item=pick(a["17"][0],original)
            data=dict(job="job",stamp=7,text="公假訓練後補休",items=[item])
            for bad in (dict(text=" "),dict(text="甲\n乙"),dict(text="訓"*161),dict(items=[]),dict(items=[item,item])):
                self.assertEqual(post(**dict(data,**bad)).status_code,400)
            for stale in (dict(stamp=8),dict(items=[dict(item,original="其他")]),dict(items=[dict(item,ref="1"*64)]),
                          dict(items=[item,pick(b["17"][0],original)])):
                self.assertEqual(post(**dict(data,**stale)).status_code,409)
            self.assertEqual(post(**data).status_code,200)
            self.assertEqual(post(**data).status_code,409)
            a,b=notes()
            self.assertEqual(a["17"][0]["text"],data["text"])
            self.assertFalse(b["17"][0]["custom"])
            self.assertEqual(post(**dict(data,text="",items=[pick(a["17"][0],original)])).status_code,200)
            self.assertFalse(notes()[0]["17"][0]["custom"])
            batch=[pick(a[d][0],"連休公假 課程") for d in ("18","19")]
            self.assertEqual(post(**dict(data,items=[batch[0],dict(batch[1],revision=1)])).status_code,409)
            self.assertFalse(notes()[0]["18"][0]["custom"])
            self.assertEqual(post(**dict(data,items=batch)).status_code,200)
            self.assertTrue(all(notes()[0][d][0]["custom"] for d in ("18","19")))
            self.assertEqual(db.execute("SELECT result FROM months").fetchone()[0],raw)
            log=db.execute("SELECT day,prior,actual,job FROM ot_operations WHERE kind='公假備註' ORDER BY rowid").fetchall()
            self.assertEqual([x[:3] for x in log[:2]],[(17,original,data["text"]),(17,data["text"],original)])
            self.assertEqual([x[0] for x in log],[17,17,18,19])
            self.assertEqual(log[2][3],log[3][3])
            db.execute("UPDATE months SET result=?",(raw.replace("課程","改課"),))
            db.commit()
            changed=notes()[0]["18"][0]
            self.assertTrue(changed["custom"])
            self.assertTrue(changed["sourceChanged"])
            self.assertEqual(changed["text"],data["text"])
            self.assertEqual(post(**dict(data,items=[dict(batch[0],revision=1)])).status_code,409)
        finally:
            db.close()

    def test_overtime_training_leave_over_rotation_needs_verified_calendar_and_duty(self):
        from ambulance_bot.overtime_attendance import office_leave
        top=["連公"]*4+["連○"]*2+["連公"]*2
        person=dict(top=top,lower=["公"]*8,details={str(d):[["連休(輪休)","08–20","8",""]] for d in (5,6)},
                    training={str(d):dict(during=True,title="TP訓",public=d not in (5,6),
                              start="2026-04-13",end="2026-12-18") for d in range(1,9)})
        def check(red=(5,6),**extra):
            row=office_leave(dict(person,**extra),"115-12",red,None,None)
            return row.get("coveredRests",[])
        self.assertEqual(check(),[5,6])
        self.assertEqual(check(None),[])
        self.assertEqual(check(training={}),[])
        self.assertEqual(check(calendarConflicts={5}),[6])
        self.assertEqual(check(red=(6,)),[6])
        self.assertEqual(check(travel={"5":"manual"}),[6])
        self.assertEqual(check(notices={"5":[dict(state="通報衝突")]}),[6])
        self.assertEqual(check(details={"6":[["連休(輪休)","08–20","7",""]]}),[])
        self.assertEqual(check(lower=["公"]*4+["公2"]+["公"]*3),[])

    def test_overtime_training_management(self):
        import sqlite3, json
        from contextlib import closing
        os.environ["REMOTE_UPDATE_ADMIN_TOKEN"]="admin-test"
        def post(action,month="115-12",**kw):
            return self.client.post("/admin/overtime/month",headers={"X-Sinpo-Overtime":"1"},
                                    json=dict(action=action,month=month,**kw))
        self.assertEqual(post("trainingSave").status_code,403)
        self.client.post("/admin/overtime/access",headers={"X-Sinpo-Overtime":"1"},
                         json=dict(action="setup",username="lead01",password="synthetic-test",admin="admin-test"))
        p=dict.fromkeys("stats approvals moves warnings pending summary".split(),[])
        p.update(name="甲",role="隊員",number="22",personId="a"*32,details={},plan={},notes={},capacity={},gaps={},
                 workdays=0,rest_total=0,reports=[""]*3,top=["連公"]*18+["連○"]*2+["連△"]*4+["連○"]*3+["○","⊙","○","⊙"],lower=[""]*31)
        db=sqlite3.connect(app_module.artifacts_dir/"overtime/audit.sqlite")
        self.addCleanup(db.close)
        old=[]
        for month in ("115-12","115-11"):
            person=p if month=="115-12" else dict(p,number="6",top=["休2"]*28+["連公"]*2,lower=[""]*30)
            saved=json.dumps(dict(month=month,people=[person,dict(person,name="乙",number="23",personId="b"*32)],
                                  queried="test",rule={},redDays=[19,20,25,26,27]))
            old.append(saved)
            db.execute("INSERT INTO months VALUES(?, 'job','done','',1,'{}',?,7,'')",(month,saved))
        db.commit()
        db.close()
        fields=dict(job="job",stamp=7,title="TP訓",start="2026-11-29",end="2026-12-18",
                    members=["a"*32],reference="核准通報第1號",hours=None,rests=["2026-12-19"],
                    restricted=True,checks={"a"*32:dict(dates=["2026-12-21"],reason="救護科申請，已查證")})
        for bad in (dict(start="2026-12-31"),dict(members=["c"*32]),dict(hours=0),dict(checks={"a"*32:{"dates":["2026-12-21"],"reason":""}}),dict(stamp=6)):
            self.assertIn(post("trainingSave",**dict(fields,**bad)).status_code,(400,409))
        self.assertEqual(post("trainingSave",**fields).status_code,200)
        self.assertEqual(post("trainingSave",**fields).status_code,409)
        result=post("read").json["result"]
        rec,=result["trainings"]
        a,b=result["people"]
        key=dict(job="job",stamp=7,ref=a["leaveTimes"]["1"]["ref"],revision=0)
        for invalid in ("07-10","08-12、11-14","08:30-12","08-08、08-09","abc"):
            self.assertEqual(post("leaveTimes",text=invalid,**key).status_code,400)
        self.assertEqual(post("leaveTimes",text="22-02、08-12",**key).status_code,200)
        self.assertEqual(post("leaveTimes",text="",**key).status_code,409)
        view=post("read").json["result"]["people"]
        self.assertEqual(view[0]["public_leave"]["1"],["08-12","22-02"])
        self.assertFalse(view[1]["leaveTimes"]["1"]["text"])
        self.assertEqual(post("operations",filters={"junk":""}).status_code,400)
        filters={"kind":"請假時段","day":"1"}
        row,=post("operations",filters=filters).json["rows"]
        self.assertNotEqual(row["before"],row["after"])
        self.assertIn("22-02",row["after"])
        self.assertEqual(row["target"],row["after"])
        self.assertNotIn(key["ref"],str(row))
        import base64,io,openpyxl
        binary=base64.b64decode(post("operations",filters=filters,export=True).json["workbook"])
        self.assertEqual(openpyxl.load_workbook(io.BytesIO(binary)).active.max_row,2)
        self.assertEqual(post("leaveTimes",text="",**dict(key,revision=1)).status_code,200)
        self.assertNotIn("1",post("read").json["result"]["people"][0].get("public_leave",{}))
        self.assertTrue(a["training"]["19"]["rest"])
        self.assertNotIn("training",b)
        self.assertNotIn("21",a["office"]["pending"])
        self.assertIn("22",a["office"]["pending"])
        self.assertNotIn("28",a["training"])
        head,=a["office"]["labels"]
        self.assertEqual((head["span"],head["text"]),("11/29-12/27","TP訓練公假後接著請假達內勤連續休假（跨月）"))
        self.assertEqual(a["training"]["18"]["end"],"2026-12-18")
        self.assertEqual((head["start"],head["end"]),("2026-11-29","2026-12-27"))
        note=dict(job="job",stamp=7,ref=head["ref"],revision=0,text="自訂連假後接續訓練後接續請假",
                  start="2026-04-08",end="2026-12-28")
        for invalid in (dict(start="2026-02-29"),dict(end="2026-04-01"),dict(start=None)):
            self.assertEqual(post("officeNote",**dict(note,**invalid)).status_code,400)
        self.assertEqual(post("officeNote",**dict(note,text="一\n二")).status_code,400)
        self.assertEqual(post("officeNote",**dict(note,stamp=6)).status_code,409)
        self.assertEqual(post("officeNote",**note).status_code,200)
        self.assertEqual(post("officeNote",**note).status_code,409)
        updated,other=post("read").json["result"]["people"]
        self.assertEqual(updated["office"]["labels"][0]["text"],"自訂連假後接著訓練後接著請假")
        self.assertEqual(updated["office"]["labels"][0]["span"],"04/08-12/28")
        self.assertEqual(updated["training"],a["training"])
        self.assertEqual(updated["office"]["days"],a["office"]["days"])
        self.assertNotIn("04/08-12/28",str(other))
        self.assertNotIn("自訂連假",str(other))
        self.assertEqual(post("officeNote",**dict(note,text="",revision=1)).status_code,200)
        restored=post("read").json["result"]["people"][0]["office"]["labels"][0]
        self.assertEqual((restored["text"],restored["span"]),(head["text"],head["span"]))
        self.assertEqual(post("read","115-11").json["result"]["people"][0]["training"]["29"]["title"],"TP訓")
        edit=dict(fields,id=rec["id"],revision=rec["revision"],members=["a"*32,"b"*32])
        self.assertEqual(post("trainingSave",**edit).status_code,200)
        self.assertEqual(post("trainingSave",**edit).status_code,409)
        a,b=post("read").json["result"]["people"]
        self.assertIn("training",b)
        self.assertIn("21",b["office"]["pending"])
        self.assertNotIn("21",a["office"]["pending"])
        from ambulance_bot.overtime_attendance import attach_training
        fresh=dict(p,lower=[""]*20+["補8"]+[""]*10)
        attach_training({"people":[fresh]},[rec],"115-12")
        self.assertNotIn("21",fresh["training"])
        changed=dict(p,top=p["top"][:20]+["連補"]+p["top"][21:])
        attach_training({"people":[changed]},[rec],"115-12")
        self.assertNotIn("21",changed["training"])
        self.assertEqual(post("trainingArchive",job="job",stamp=7,id=rec["id"],revision=2).status_code,200)
        self.assertNotIn("training",post("read").json["result"]["people"][0])
        with closing(sqlite3.connect(app_module.artifacts_dir/"overtime/audit.sqlite")) as db:
            self.assertCountEqual(old,[r[0] for r in db.execute("SELECT result FROM months")])
            self.assertEqual(db.execute("SELECT COUNT(*) FROM team").fetchone()[0],0)

        # A verified roster name is sufficient for training, never for personal login.
        with closing(sqlite3.connect(app_module.artifacts_dir/"overtime/audit.sqlite")) as db:
            def replace_people(**extra):
                for raw in old:
                    data=json.loads(raw)
                    member=data["people"][0]
                    member.update(personId="",historyCodes={str(i+1):"" for i in range(len(member["top"]))},
                                  warnings=["固定身分待核，已略過本人補查"])
                    member.update(extra)
                    db.execute("UPDATE months SET result=? WHERE month=?",(json.dumps(data),data["month"]))
                db.commit()
            replace_people()
            member=post("read").json["result"]["people"][0]
            self.assertFalse(member["personId"])
            self.assertEqual(member["warnings"],["未連結差勤帳號，已略過本人補查"])
            key=member["trainingId"]
            named=dict(fields,members=[key],checks={key:fields["checks"]["a"*32]})
            self.assertEqual(post("trainingSave",**named).status_code,200)
            member=post("read").json["result"]["people"][0]
            self.assertTrue(member["training"]["21"]["confirmed"])
            flag=dict(job="job",stamp=7,member=key,revision=0,enabled=True)
            self.assertEqual(post("unitMonth",**dict(flag,member="name:無此人")).status_code,409)
            self.assertEqual(post("unitMonth",**flag).status_code,200)
            self.assertEqual(post("unitMonth",**flag).status_code,409)
            saved=post("read").json["result"]["people"]
            self.assertTrue(saved[0]["unitMonth"])
            self.assertFalse(saved[1].get("unitMonth"))
            self.assertFalse(post("read","115-11").json["result"]["people"][0].get("unitMonth"))
            self.assertNotIn("22",saved[0]["office"]["pending"])
            self.assertFalse(saved[0]["training"]["2"]["confirmed"])
            self.assertEqual(post("unitMonth",**dict(flag,revision=1,enabled=False)).status_code,200)
            self.assertIn("22",post("read").json["result"]["people"][0]["office"]["pending"])
            self.assertEqual(member["office"]["notes"][0][1],"11/29-12/27")
            self.assertIn("29",post("read","115-11").json["result"]["people"][0]["training"])
            replace_people(personId="c"*32)
            self.assertTrue(post("read").json["result"]["people"][0]["training"]["21"]["confirmed"])
            for invalid in (dict(name="乙"),dict(historyCodes={})):
                replace_people(**invalid)
                member=post("read").json["result"]["people"][0]
                self.assertFalse(member.get("trainingId"))
                self.assertNotIn("training",member)
                self.assertNotEqual(post("trainingSave",**named).status_code,200)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM team").fetchone()[0],0)

    def test_overtime_training_audit(self):
        from ambulance_bot.overtime_web import office_leave
        def check(top, red=(), low=None, training=None):
            p=dict(top=top,lower=low or [""]*len(top),details={},training=training or {})
            return office_leave(p,"115-12",red,None,None)
        for code in ["⊙","消","連消","月補","消防節假"]:
            report=check(["請","○","請",code,"請","○","請"],[5,6])
            self.assertEqual(report["ranges"],[dict(span="12/01～12/07",days=7)])
            self.assertIn("不可夾",report["errors"][4])
            self.assertIn("連○",report["errors"][6])
            self.assertIn("連△",report["errors"][1])
            self.assertFalse(check(["請","○","請","○","請","○",code])["days"])
        self.assertEqual(check(["○","請","○","請","○","請","○"])["days"],[])
        self.assertEqual(check(["請","○","請","休2","請","○","請"])["days"],[])
        self.assertIn(2,check(["請","○","請","○","請","○","請"])["errors"])
        self.assertIn(1,check(["請"]*7,None)["pending"])
        self.assertIn(4,check(["連△"]*3+["補"]+["連△"]*3,low=["△"]*3+["補8"]+["△"]*3)["errors"])
        self.assertFalse(check(["連△"]*3+["連補"]+["連△"]*3,low=["△"]*3+["補8"]+["△"]*3)["errors"])
        tp=["連公"]*18+["連○"]*2+["連△"]*4+["連○"]*3+["○","⊙","○","⊙"]
        result=check(tp,[19,20,25,26,27])
        self.assertEqual(result["days"],list(range(1,28)))
        self.assertFalse(result["errors"])
        self.assertIn(21,result["pending"])
        self.assertIn(3,check(["公"]*7,[3])["errors"])
        self.assertIn(1,check(["公"]*7)["errors"])
        self.assertNotIn(1,check(["公4休20"]*7,training={str(d):{"public":True,"hours":None} for d in range(1,8)})["days"])
        self.assertIn(1,check(["公4休20"],training={"1":{"public":True,"hours":8}})["errors"])
        self.assertIn(1,check(["休2"],training={"1":{"rest":True}})["errors"])
        self.assertIn(1,check(["休2"],training={"1":{"during":True,"public":False}})["pending"])
        self.assertIn(2,check(["連△"]*7,red=[2],low=["△"]*7)["errors"])
        self.assertIn(4,check(["連△"]*3+["連消"]+["連△"]*3)["errors"])
        self.assertIn(1,check(["連公"]*7,training={"1":{"public":True,"restricted":True}})["pending"])
        self.assertIn(4,check(["連△"]*3+["○"]+["連補"]*3,low=["△"]*3+[""]+["補8"]*3)["errors"])
        special={"6":{"rest":True,"title":"示範班"}}
        self.assertFalse(check(["連公"]*5+["連○","連補"],training=special)["pending"].get(6))
        self.assertIn(6,check(["連公"]*5+["○","連補"],training=special)["errors"])
        self.assertFalse(check(["公"]*5+["○","○"],[6,7])["days"])

    def test_overtime_continuous_leave(self):
        from ambulance_bot.overtime_web import office_leave,correction_items
        def check(top,lower,red=(19,20),previous=None):
            p=dict(top=["休2"]*13+top,lower=[""]*13+lower,details={},name="甲",number="6")
            return office_leave(p,"115-12",red,previous,None)
        for upper,lower in [("連△","△"),("連補","補8")]:
            out=check(["公8休16"]*5+["連○","連○",upper,"○"],["公11"]*5+["","",lower,""])
            self.assertFalse(out["errors"] or out["pending"])
            self.assertEqual(out["notes"][0][1],"12/14-12/21")
            self.assertEqual(out["publicRuns"],[dict(days=[14,15,16,17,18],compDays=[21] if upper=="連補" else [])])
        converted=check(["連公"]*5+["連○","連○","連補"],["公11"]*5+["","","補8"])
        self.assertFalse(converted.get("publicRuns"))
        person=dict(top=["休2"]*13+["連公"]*5+["連○","連○","連補"],
                    lower=[""]*13+["公11"]*5+["","","補8"],details={},
                    publicReasons={"14":"防火宣導進階班"})
        self.assertEqual(office_leave(person,"115-12",[19,20],None,None)["notes"],
                         [[14,"12/14-12/21","防火宣導進階班公假後接著補休達內勤連續休假"]])
        mixed=check(["公8休16"]*4+["公5休19","連○","連○","連補"],["公11"]*5+["","","補8"])
        self.assertFalse(mixed.get("publicRuns"))
        for code in ("公3休2公3","○□3□3"):
            self.assertFalse(check(["△"]*3+[code]+["△"]*3,["△"]*3+["公10"]+["△"]*3,[])["notes"])
        for code in ("公3休1公5","○□4□4"):
            self.assertTrue(check(["連△"]*3+[code]+["連△"]*3,["△"]*3+["公10"]+["△"]*3,[])["notes"])
        span=check(["連○"]*3+["連補"]*4+["連○"]*2,[""]*3+["補8"]*4+[""]*2,[14,15,16,21,22])
        self.assertEqual(span["notes"][0][1],"12/14-12/22")
        self.assertTrue(check(["連公"]*7,["公"]*7,[])["notes"])
        self.assertFalse(check(["△"]*6,["△"]*6)["notes"])
        out=check(["△","○","△","⊙","△","○","△"],["△","","△","","△","","△"])
        self.assertIn("月輪休",out["errors"][17])
        self.assertIn(14,out["errors"])
        self.assertTrue(check(["補8休12"]+["△"]*6,["補8"]+["△"]*6)["pending"])
        self.assertIn(14,check(["連補"]*7,["補"]*7,[])["errors"])
        p=dict(name="甲",number="6",top=["連△"]*4,lower=["△"]*4,details={})
        prev=dict(p,top=["休2"]*27+["連△"]*3,lower=[""]*27+["△"]*3)
        out=office_leave(p,"115-12",[],prev,None)
        self.assertEqual(out["notes"][0][1],"11/28-12/04")
        self.assertIn("跨月",out["notes"][0][2])
        p.update(role="隊員",top=["休2"],lower=[""],moves=[],details={"1":[["休息","18–20","2",""]]})
        def items():return correction_items([p],[(6,"甲",{1:[16,17]})],"rest",115)
        self.assertTrue(items())
        p["details"]["1"][0][3]="補回"
        self.assertFalse(items())

    def test_overtime_rebuild_keeps_rows_and_original(self):
        import sqlite3
        from contextlib import closing
        from tempfile import TemporaryDirectory
        from pathlib import Path
        from ambulance_bot.overtime_web import rebuild_audit
        with TemporaryDirectory() as folder:
            path = Path(folder)/"audit.sqlite"
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("CREATE TABLE sample (id INTEGER PRIMARY KEY, v BLOB)")
                db.execute("INSERT INTO sample VALUES(3,?)",(b"test",))
            before = path.read_bytes()
            with closing(sqlite3.connect(path)) as db:
                self.assertEqual(rebuild_audit(db,path,Path(folder)),1)
            self.assertEqual((Path(folder)/"original.sqlite").read_bytes(),before)
            with closing(sqlite3.connect(path)) as db:
                self.assertEqual(db.execute("SELECT * FROM sample").fetchone(), (3,b"test"))
                self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0],"ok")

    def test_overtime_rejects_invalid_maintenance_requests(self):
        import sqlite3, json
        from tempfile import TemporaryDirectory
        from pathlib import Path
        from ambulance_bot.overtime_web import claim_readback
        with TemporaryDirectory() as folder:
            marker=Path(folder)/"readback.once"
            db=sqlite3.connect(":memory:")
            db.execute("CREATE TABLE months(job TEXT,state TEXT)")
            for expires in (0,2):
                marker.write_text(json.dumps(dict(version="v",expires=expires,source="old",action="confirm")))
                self.assertIsNone(claim_readback(db,Path(folder),1,[],"v"))
                self.assertTrue(marker.exists())
            db.close()

    def test_signed_attachment_scope(self):
        from ambulance_bot.overtime_web import attachment_target
        ref = dict(state="工時待確認",source="x",title="訓練",hours=[])
        p = dict(notices={"4":[ref]},details={"4":[["公假","09–12","3","複訓"]]})
        self.assertTrue(attachment_target(p,4))
        for day in ("4",0,5,True):
            self.assertFalse(attachment_target(p,day))
        ref["state"]="查無通報"
        self.assertFalse(attachment_target(p,4))

    def test_travel_and_approved_hours(self):
        from ambulance_bot.overtime_web import travel_status, signed_hours
        ref=dict(state="路程待確認",source="x",month="115-11",tab=27,row=11,title="複訓",
                 excerpt="自12月13日18時起至19日8時止核予公假")
        p=dict(top=[""]*12+["休14","公4"],lower=[""]*12+["公14","公"],
               public_leave={"13":["18-翌日 08"]},details={"13":[["休息","18–08","14",""]]},
               notices={"13":[ref],"14":[dict(ref,state="符合")]})
        self.assertEqual(travel_status(p,13,12),"auto")
        p["details"]["13"][0][1]="17–07"
        self.assertEqual(travel_status(p,13,12),"mismatch")
        p["top"][12]="○"
        p["details"]["13"]=[["輪休","08–20","8",""]]
        p["public_leave"]["13"]=["翌日 06-08"]
        p["lower"][12]="公2"
        ref["excerpt"]="公假期間為每日上午6時至下午7時"
        self.assertEqual(travel_status(p,13,12),"auto")
        ref["excerpt"]=""
        self.assertEqual(travel_status(p,13,12),"manual")
        p["top"][12]="○休0"
        self.assertEqual(travel_status(p,13,12),"mismatch")
        ref["state"]="工時待確認"
        item=dict(source="x",month="115-11",tab=27,row=11,title="複訓",date="115-12-13",
                  hours=["09-12","13-17"],sha256="a"*64,page=3)
        p["details"]["13"]=[["公假","09–12","3","複訓"],["公假","13–17","4","複訓"]]
        signed_hours(p,"115-12",[item])
        self.assertEqual(ref["state"],"符合")
        ref["state"]="工時待確認"
        p["details"]["13"].pop()
        signed_hours(p,"115-12",[item])
        self.assertEqual(ref["state"],"工時不符")

    def test_overtime_progress_tracks_only_current_job_and_preserves_stall_boundary(self):
        import sqlite3
        from ambulance_bot import overtime_web as web
        db=sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.row_factory=sqlite3.Row
        db.execute("CREATE TABLE query_progress(month,job,started,changed,code,count,total,number)")
        db.execute("INSERT INTO query_progress VALUES('115-12','old',0,1,'read',1,2,'3')")
        row=dict(state="queued",job="new",updated=10)
        progress=web._month_progress(db,"115-12",row,99)
        self.assertEqual((progress["code"],progress["stalled"]),("queued",False))
        row["state"]="running"
        self.assertEqual(web._month_progress(db,"115-12",row,100)["code"],"legacy")
        db.execute("INSERT INTO query_progress VALUES('115-12','new',5,20,'read',1,2,'3')")
        self.assertFalse(web._month_progress(db,"115-12",row,109)["stalled"])
        row["state"]="failed"
        self.assertTrue(web._month_progress(db,"115-12",row,110)["stalled"])
        row["state"]="done"
        self.assertIsNone(web._month_progress(db,"115-12",row,111))

    def test_overtime_history_batch(self):
        import sqlite3
        from ambulance_bot import overtime_web as web
        db=sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.row_factory=sqlite3.Row
        web.ensure_corrections(db)
        people=[dict(name="甲",personId=str(i)) for i in range(25)]
        for i in range(2):
            db.execute("INSERT INTO rest_corrections VALUES(NULL,?,?,?,?,?,?,?,?,?,?,?)",
                       ("115-12","1","甲",16,str(i),"rest",10+i,"[]",str([i]),None,None))
        events=[]
        db.set_trace_callback(events.append)
        histories=web.correction_histories(db,"115-12",people)
        self.assertEqual(len(events),1)
        self.assertEqual([r["after"] for r in histories["甲","1"]["16"]],[[1],[0]])
        self.assertFalse(histories["甲","2"])
        self.assertFalse(web.correction_histories(db,"115-11",people)["甲","1"])
        self.assertFalse(web.correction_histories(db,"115-12",[dict(name="乙",personId="1")])["乙","1"])

    def test_manual_public_notice(self):
        import base64, io, json, sqlite3
        from contextlib import closing
        from PIL import Image
        os.environ.update(REMOTE_UPDATE_ADMIN_TOKEN="admin-test",CREDENTIAL_SYNC_TOKEN="gui-test")
        headers={"X-Sinpo-Overtime":"1"}
        def post(action,**kw):
            return self.client.post("/admin/overtime/month",headers=headers,
                json=dict(action=action,month="115-12",**kw))
        def worker(action,**kw):
            return self.client.post("/api/sinposmart/overtime",headers={"X-Credential-Sync-Token":"gui-test"},
                                    json=dict(action=action,**kw))
        self.assertEqual(post("noticeUpload").status_code,403)
        self.client.post("/admin/overtime/access",headers=headers,
                         json=dict(action="setup",username="lead01",password="synthetic-test",admin="admin-test"))
        p=dict.fromkeys("plan stats approvals moves warnings workdays rest_total pending summary gaps capacity notes".split(),[])
        p.update(name="甲",role="隊員",number="2",personId="a"*32,top=["公3休1公3休17"]+["○"]*30,
                 lower=["公11"]+[""]*30,reports=[""]*3,public_leave={"1":["07-18"]},
                 details={"1":[["公假","09–12","3",""],["公假","13–16","3",""]]})
        people=[p,dict(p,name="乙",number="3",personId="b"*32,top=["連公"]+["○"]*30)]
        saved=dict(month="115-12",people=people,queried="test",rule={})
        with closing(sqlite3.connect(app_module.artifacts_dir/"overtime/audit.sqlite")) as db,db:
            db.execute("INSERT INTO months VALUES('115-12','old','done','',0,'{}',?,0,'')",(json.dumps(saved),))
        image=io.BytesIO()
        Image.new("RGB",(50,40),"white").save(image,"PNG")
        encoded=base64.b64encode(image.getvalue()).decode()
        self.assertEqual(post("noticeUpload",image="bad").status_code,400)
        token=post("noticeUpload",image=encoded,ocr=True).json["token"]
        runner=dict(pid=312,version="2026.12.15.0206")
        worker("worker",state="idle",**runner)
        claimed=worker("claim",channel="independent",noticeOcr=True,**runner).json["noticeOcr"]
        self.assertEqual(worker("ocrChunk",**claimed,offset=0).json["chunk"],encoded)
        self.assertEqual(worker("ocrResult",**claimed,fields={"day":1}).status_code,200)
        self.assertEqual(post("noticeStatus",token=token).json["fields"]["day"],1)
        self.assertNotIn("notices",post("read").json["result"]["people"][0])
        params=dict(token=token,job="old",title="共識營",day=1,leave="07-18",hours=["09-12","13-16"],
                    members=[[p["personId"],p["name"]] for p in people])
        self.assertEqual(post("noticeSave",**params).status_code,400)
        params["confirmed"]=True
        for invalid in (dict(hours=["09-13","12-16"]),dict(day=2),dict(members=[["x","甲"]]),dict(job="other")):
            self.assertGreaterEqual(post("noticeSave",**dict(params,**invalid)).status_code,400)
        self.assertEqual(post("noticeSave",**params).status_code,200)
        result=post("read").json["result"]["people"]
        self.assertEqual([p["notices"]["1"][0]["state"] for p in result],["符合","工時不符"])
        self.assertEqual(post("noticeImage",token=token).json["image"],encoded)
        self.assertEqual(post("noticeSave",**params).status_code,409)

        search=dict(keyword="共識營",months=["115-11"])
        self.assertEqual(post("noticeSearch",**dict(search,keyword=" ")).status_code,400)
        token=post("noticeSearch",**search).json["token"]
        self.assertNotIn("noticeSearch",worker("claim",channel="independent",**runner).json)
        claim=worker("claim",channel="independent",noticeSearch=True,**runner).json["noticeSearch"]
        self.assertEqual(claim["token"],token)
        hit=dict(source="x"*32,month="115-11",tab=18,row=8,title="共識營",hours=["09-12","13-16"],
                 excerpt="核予工時",day=1,leave="07-18")
        result=dict(claim,hits=[hit],missing=[],more=False)
        self.assertGreaterEqual(worker("noticeSearchResult",**dict(result,lease="bad")).status_code,400)
        self.assertEqual(worker("noticeSearchResult",**dict(result,hits=[dict(hit,source="https://bad")])).status_code,400)
        self.assertEqual(worker("noticeSearchResult",**result).status_code,200)
        self.assertEqual(post("noticeSearchStatus",token=token).json["hits"],[hit])
        params.update(token=token,index=0)
        self.assertEqual(post("noticeSheetSave",**dict(params,index=-1)).status_code,400)
        self.assertEqual(post("noticeSheetSave",**params).status_code,200)
        ref=post("read").json["result"]["people"][0]["notices"]["1"][0]
        self.assertEqual(ref["sheet"]["source"],hit["source"])
        self.assertEqual(ref["state"],"符合")
        self.assertEqual(post("noticeSheetSave",**params).status_code,409)
        edit=dict(params,count=2,revision=ref["revision"],title="修正共識營")
        self.assertEqual(post("noticeEdit",**dict(edit,members=[[p["personId"],"甲",3]])).status_code,409)
        p["top"][1]="公6"
        p["lower"][1]="公11"
        with closing(sqlite3.connect(app_module.artifacts_dir/"overtime/audit.sqlite")) as db,db:
            db.execute("UPDATE months SET result=? WHERE month='115-12'",(json.dumps(saved),))
        edit["members"]=[[p["personId"],"甲",1],[p["personId"],"甲",2]]
        self.assertEqual(post("noticeEdit",**edit).status_code,200)
        result=post("read").json["result"]["people"]
        self.assertNotIn("notices",result[1])
        self.assertEqual(result[0]["notices"]["2"][0]["title"],"修正共識營")
        self.assertEqual(post("noticeRemove",**edit).status_code,409)
        edit["revision"]=result[0]["notices"]["1"][0]["revision"]
        self.assertEqual(post("noticeRemove",**dict(edit,confirmed=False)).status_code,400)
        self.assertEqual(post("noticeRemove",**edit).status_code,200)
        self.assertNotIn("notices",post("read").json["result"]["people"][0])

    def test_overtime_named_accounts(self):
        from contextlib import closing
        import sqlite3
        from werkzeug.security import generate_password_hash
        os.environ["REMOTE_UPDATE_ADMIN_TOKEN"]="admin-test"
        base="/admin/overtime"
        headers={"X-Sinpo-Overtime":"1"}
        def post(client,action,path="access",**fields):
            return client.post(base+"/"+path,headers=headers,json=dict(action=action,**fields))
        owner=self.client
        deputy=app_module.app.test_client()
        post(owner,"status")
        folder=app_module.artifacts_dir/"overtime"
        (folder/"owner_login.txt").write_text("lead01",encoding="utf-8")
        old=generate_password_hash("prior-test-key")
        with closing(sqlite3.connect(folder/"audit.sqlite")) as db,db:
            db.execute("INSERT INTO access VALUES(1,?,?,0,0)",(old,"test-only-signing"))
        self.assertEqual(post(owner,"login",password="prior-test-key").status_code,403)
        self.assertEqual(post(owner,"login",username="another",password="prior-test-key").status_code,403)
        self.assertEqual(post(owner,"login",username="LEAD01",password="prior-test-key").json["role"],"owner")
        with closing(sqlite3.connect(folder/"audit.sqlite")) as check:
            self.assertEqual(check.execute("SELECT digest FROM access").fetchone()[0],old)
        create=dict(username="helper1",password="first-test-key",role="operator")
        self.assertEqual(post(owner,"createUser",**create).status_code,200)
        self.assertEqual(post(owner,"createUser",**create).status_code,409)
        self.assertEqual(post(owner,"createUser",**dict(create,username="helper2",role="owner")).status_code,400)
        self.assertEqual(post(owner,"disableUser",username="lead01").status_code,409)
        self.assertTrue(post(deputy,"login",**create).json["temporary"])
        self.assertEqual(post(deputy,"read","month",month="115-12").status_code,403)
        self.assertEqual(post(deputy,"changePassword",current="first-test-key",password="changed-test-key").status_code,200)
        self.assertEqual(post(deputy,"read","month",month="115-12").status_code,200)
        self.assertEqual(post(deputy,"read","team").status_code,200)
        for action in ("restartWorker","rules","schedule"):
            self.assertEqual(post(deputy,action,"month",month="115-12").status_code,403)
        self.assertEqual(post(deputy,"users").status_code,403)
        self.assertEqual(post(deputy,"resetUser",**create).status_code,403)
        self.assertEqual(post(owner,"disableUser",username="helper1").status_code,200)
        self.assertFalse(post(deputy,"status").json["unlocked"])
        self.assertEqual(post(deputy,"login",username="helper1",password="changed-test-key").status_code,403)
        self.assertEqual(post(owner,"resetUser",**dict(create,password="another-test-key")).status_code,200)
        self.assertEqual(post(deputy,"login",username="helper1",password="changed-test-key").status_code,403)
        self.assertTrue(post(deputy,"login",username="helper1",password="another-test-key").json["temporary"])
        self.assertEqual(post(owner,"resetUser",**dict(create,password="third-test-key")).status_code,200)
        self.assertEqual(post(deputy,"renew").status_code,403)
        self.assertNotIn("digest",post(owner,"users").get_data(as_text=True))
        self.assertTrue(post(owner,"status").json["unlocked"])
        self.assertEqual(post(owner,"createUser",**dict(create,username="view01",role="viewer")).status_code,200)
        self.assertTrue(post(deputy,"login",username="view01",password=create["password"]).json["temporary"])
        self.assertEqual(post(deputy,"changePassword",current=create["password"],password="viewer-test-new").status_code,200)
        self.assertEqual(post(deputy,"read","month",month="115-12").status_code,200)
        for action in ("operations","query","cancel","unitMonth","officeNote","publicNote","stopUse","leaveTimes","trainingSave","verify","schedule","rules","restartWorker"):
            self.assertEqual(post(deputy,action,"month",month="115-12").status_code,403)
        self.assertEqual(post(deputy,"preview","team").status_code,403)
        self.assertEqual(post(deputy,"confirm","team").status_code,403)
        stale=deputy.get_cookie("ot_session",path=base).value
        self.assertEqual(post(deputy,"lock").status_code,200)
        deputy.set_cookie("ot_session",stale,path=base)
        self.assertFalse(post(deputy,"status").json["unlocked"])
        for i in range(5):
            self.assertEqual(post(deputy,"login",username="view01",password="wrong").status_code,403)
        self.assertEqual(post(deputy,"login",username="view01",password="viewer-test-new").status_code,429)
        self.assertEqual(post(owner,"login",username="lead01",password="prior-test-key").status_code,200)

    def test_overtime_idle_renewal(self):
        from unittest.mock import patch
        os.environ["REMOTE_UPDATE_ADMIN_TOKEN"] = "admin-test"
        def access(action, **values):
            return self.client.post("/admin/overtime/access", headers={"X-Sinpo-Overtime":"1"},
                                    json=dict(action=action,**values))
        with patch("time.time",return_value=1800000000) as clock:
            self.assertEqual(access("renew").status_code,403)
            signed = access("setup",username="lead01",password="synthetic-test",admin="admin-test")
            self.assertIn("Max-Age=3600",signed.headers["Set-Cookie"])
            clock.return_value += 3300
            status = access("status")
            self.assertNotIn("Set-Cookie",status.headers)
            self.assertEqual(status.json["remaining"],300)
            self.assertEqual(access("renew").json["remaining"],3600)
            clock.return_value += 3599
            self.assertEqual(access("status").json["remaining"],1)
            clock.return_value += 1
            self.assertFalse(access("status").json["unlocked"])
            self.assertEqual(access("renew").status_code,403)

    def test_overtime_independent_worker(self):
        os.environ["REMOTE_UPDATE_ADMIN_TOKEN"] = "admin-test"
        os.environ["CREDENTIAL_SYNC_TOKEN"] = "gui-test"
        def web(action, **values):
            return self.client.post("/admin/overtime/month", headers={"X-Sinpo-Overtime":"1"},
                                    json=dict(action=action,month="115-12",**values))
        def agent(action="claim", **values):
            return self.client.post("/api/sinposmart/overtime", headers={"X-Credential-Sync-Token":"gui-test"},
                                    json=dict(action=action,leaders=["甲"],books=True,**values))
        self.assertEqual(web("restartWorker").status_code,403)
        self.client.post("/admin/overtime/access", headers={"X-Sinpo-Overtime":"1"},
                         json=dict(action="setup",username="lead01",password="synthetic-test",admin="admin-test"))
        agent("worker",pid=10,version="2026.12.13.1645",state="waiting")
        agent(channel="desk",team=True)
        self.assertEqual(web("query",leader="甲").status_code,200)
        self.assertIsNone(agent(channel="desk",team=True).json["task"])
        self.assertIsNone(agent().json["task"])
        task = agent(channel="query").json["task"]
        self.assertEqual(task["action"],"query")
        self.assertIsNone(agent(channel="query").json["task"])
        from unittest.mock import patch
        payload=dict(job=task["job"],lease=task["lease"],code="members",count=1,total=25,number="28")
        self.assertEqual(agent("progress",**dict(payload,lease="bad")).status_code,409)
        self.assertEqual(agent("progress",**dict(payload,number="姓名")).status_code,400)
        self.assertEqual(agent("progress",**dict(payload,count=27)).status_code,400)
        self.assertEqual(agent("progress",**payload).status_code,200)
        first=web("read").json["progress"]
        self.assertEqual(first["number"],"28")
        with patch("ambulance_bot.overtime_web.time.time",return_value=first["changed"]+95):
            self.assertEqual(agent("progress",**payload).status_code,200)
            self.assertTrue(web("read").json["progress"]["stalled"])
            self.assertEqual(agent("progress",**dict(payload,count=2)).status_code,200)
            self.assertFalse(web("read").json["progress"]["stalled"])
        self.assertEqual(agent("failed",job=task["job"],lease=task["lease"],code="base_pairs_private").status_code,400)
        agent("failed",job=task["job"],lease=task["lease"],code="base_pairs_25_1_0_31_31_0")
        self.assertIn("雙列不完整",web("read").json["info"])
        def beat(pid,seen=""):
            return agent("worker",pid=pid,version="2026.12.13.1645",state="idle",seen=seen).json
        diagnostic=dict(stage="members",number="28",reason="timeout",failures=3,event="a"*16,
                        version="2026.12.13.1645",rollback=False)
        paused=dict(pid=0,version="2026.12.13.1645",state="paused",diagnostic=diagnostic)
        self.assertEqual(agent("worker",**paused).status_code,200)
        worker=web("leaders").json["worker"]
        self.assertEqual(worker["state"],"paused")
        self.assertEqual(web("query",leader="甲",job=task["job"]).status_code,409)
        self.assertEqual(worker["diagnostic"]["number"],"28")
        self.assertEqual(agent("worker",**dict(paused,diagnostic=dict(diagnostic,number="private"))).status_code,400)
        self.assertEqual(beat(10)["restart"],"")
        self.assertEqual(web("leaders").json["worker"]["pid"],10)
        web("restartWorker")
        token=beat(10)["restart"]
        self.assertTrue(token)
        self.assertEqual(beat(10)["restart"],token)
        self.assertEqual(beat(11,token)["restart"],"")
        self.assertFalse(web("leaders").json["worker"]["pending"])
        self.assertEqual(agent(channel="unknown").status_code,400)
        self.client.post("/admin/overtime/team",headers={"X-Sinpo-Overtime":"1"},
                         json=dict(action="preview",month="115-12",leader="甲",mode="initial"))
        self.assertIsNone(agent(channel="query",team=True).json["task"])
        self.assertIsNone(agent(channel="desk",team=True).json["task"])
        runner = dict(pid=11,version="2026.12.13.2302")
        agent("worker",state="waiting",**runner)
        caps = dict(channel="independent",team=True,teamWriter=True,cleanup=True,directReview=True,**runner)
        preview = agent(**caps).json["task"]
        self.assertEqual(preview["action"],"preview")
        self.assertEqual(web("restartWorker").status_code,409)
        ticket = dict(job=preview["job"],lease=preview["lease"])
        self.assertEqual(agent("failed",**ticket,code="stuck").status_code,200)
        self.assertIsNone(agent(**caps).json["task"])
        self.assertEqual(web("leaders").json["teamStatus"]["state"],"failed")

        def sheet(action,**kw):
            return self.client.post("/admin/overtime/team",headers={"X-Sinpo-Overtime":"1"},
                                    json=dict(action=action,month="116-01",leader="甲",mode="sheet",**kw))
        self.assertEqual(sheet("preview").status_code,200)
        self.assertIsNone(agent(**caps).json["task"])
        task=agent(**caps,sheetPreview=True).json["task"]
        self.assertEqual(task["mode"],"sheet")
        self.assertEqual(agent("team_result",job=task["job"],lease=task["lease"],ready=True,text="唯讀").status_code,200)
        self.assertFalse(sheet("read").json["can_confirm"])
        self.assertNotEqual(sheet("confirm",job=task["job"]).status_code,200)
        def duty_view(action,**kw):
            return self.client.post("/admin/overtime/team",headers={"X-Sinpo-Overtime":"1"},
                                    json=dict(action=action,month="116-01",leader="甲",mode="dutyView",**kw))
        self.assertEqual(duty_view("preview").status_code,200)
        self.assertIsNone(agent(**caps,sheetPreview=True).json["task"])
        task=agent(**caps,dutyView=True).json["task"]
        self.assertEqual(task["mode"],"dutyView")
        self.assertNotIn("officeRule",task)
        self.assertEqual(agent("team_result",job=task["job"],lease=task["lease"],ready=True,text="唯讀").status_code,200)
        self.assertFalse(duty_view("read").json["can_confirm"])
        self.assertNotEqual(duty_view("confirm",job=task["job"]).status_code,200)
        def initial(action,**kw):
            return self.client.post("/admin/overtime/team",headers={"X-Sinpo-Overtime":"1"},
                                    json=dict(action=action,month="116-01",leader="甲",mode="sheetInitial",**kw))
        self.assertEqual(initial("preview").status_code,200)
        self.assertIsNone(agent(**caps,sheetPreview=True).json["task"])
        task=agent(**caps,sheetInitial=True).json["task"]
        self.assertFalse(task["nasBook"])
        self.assertEqual(task["officeRule"]["month"],"116-01")
        self.assertEqual(task["officeRule"]["minimum"],7)
        self.assertEqual(agent("team_result",job=task["job"],lease=task["lease"],ready=True,text="預排",auditCells=[[23,"甲",1,"","","1日 ○"]]).status_code,200)
        self.assertTrue(initial("read").json["can_confirm"])
        self.assertEqual(initial("confirm",job=task["job"]).status_code,200)
        confirmed=agent(**caps,sheetInitial=True).json["task"]
        self.assertEqual((confirmed["action"],confirmed["mode"]),("confirm","sheetInitial"))
        def preview_month(action="read",**kw):
            return self.client.post("/admin/overtime/month",headers={"X-Sinpo-Overtime":"1"},
                                    json=dict(action=action,month="116-01",**kw))
        first = [[23,"甲",["○"]+["休2"]*30]]
        self.assertEqual(agent("team_result",job=confirmed["job"],lease=confirmed["lease"],ready=False,
                               firstRows=first,confirmedDays=[["甲",2,[8,9]]],text="錯誤範圍").status_code,400)
        pending=preview_month("operations").json["rows"]
        self.assertTrue(any(r["name"]=="甲" and r["day"]==1 and not r["after"] and r["status"]=="處理中" for r in pending))
        self.assertEqual(agent("team_result",job=confirmed["job"],lease=confirmed["lease"],ready=False,
                               firstRows=first,reference=[[23,"甲",["○"]+[""]*30]],confirmedDays=[["甲",1,[]]],text="回查完成").status_code,200)
        history=preview_month("operations").json["rows"]
        self.assertTrue(any(r["name"]=="甲" and r["day"]==1 and "○" in r["after"] for r in history),history)
        report = preview_month().json["dutyPreview"]
        self.assertEqual(report["source"],"GSheet")
        self.assertEqual(report["people"][0]["top"][0],"○")
        self.assertFalse(report["people"][0]["differences"])
        self.assertNotIn("result",preview_month().json)
        def sources(**kw):
            return preview_month("previewSources",updated=report["updated"],**kw)
        check=sources()
        self.assertEqual(check.status_code,200)
        self.assertEqual(sources().json["request"],check.json["request"])
        job=check.json["request"]
        task=agent(**caps,sheetPreview=True).json["task"]
        self.assertEqual((task["mode"],task["action"],task["job"]),("sheet","preview",job))
        self.assertEqual(agent("team_result",job=job,lease="old",ready=False,outcome="read").status_code,409)
        self.assertEqual(agent("team_result",job=job,lease=task["lease"],ready=False,outcome="read",
                               reference=[[23,"甲",["補"]+[""]*30]]).status_code,200)
        live=sources(request=job).json
        self.assertEqual(live["preview"]["people"][0]["differences"],{"1":"補"})
        self.assertEqual(live["preview"]["source"],"GSheet")
        self.assertEqual(preview_month().json["dutyPreview"],report)
        self.assertEqual(preview_month("previewExcel",book="missing",updated=report["updated"]).status_code,409)
        self.assertEqual(report,preview_month().json["dutyPreview"])
        import openpyxl
        from tempfile import TemporaryDirectory
        from ambulance_bot import overtime_web as web_module
        with TemporaryDirectory() as folder, patch.object(web_module,"BOOK_ROOT",Path(folder)):
            path=Path(folder)/"116"/"1月"/"新坡勤務表116年1月.xlsm"
            path.parent.mkdir(parents=True)
            book=openpyxl.Workbook()
            first=book.active
            first["D2"],first["E2"],first["G2"]=116,1,31
            sheet=book.create_sheet("輪休基準表")
            sheet["C3"],sheet["E4"],sheet["E5"]="116年1月份",24,"甲"
            sheet["F5"],sheet["G5"],sheet["H5"]="番號","姓名","班表欄位"
            sheet["F6"],sheet["G6"],sheet["H6"]=24,"甲","隊員"
            for day in range(1,32):
                sheet.cell(5+day,3,day)
            def reread():
                book.save(path)
                return preview_month("previewExcel",book=path.name,updated=report["updated"])
            sheet["E6"]="=1"
            self.assertEqual(reread().status_code,422)
            self.assertEqual(preview_month().json["dutyPreview"],report)
            sheet["E6"]="請"
            self.assertEqual(reread().status_code,200)
            live=sources(request=job).json
            self.assertEqual(live["preview"]["source"],"Excel")
            self.assertEqual(live["preview"]["people"][0]["sheetDifferences"]["1"],"補")
            switched=preview_month().json["dutyPreview"]
            self.assertEqual(switched["source"],"Excel")
            self.assertEqual(switched["people"][0]["number"],24)
            self.assertEqual(switched["people"][0]["differences"],{"1":"△"})
            self.assertEqual(switched["people"][0]["top"][0],"○")

        def revision(action,**kw):
            return self.client.post("/admin/overtime/team",headers={"X-Sinpo-Overtime":"1"},
                                    json=dict(action=action,month="116-01",leader="甲",mode="revision",**kw))
        history=preview_month("preplanHistory").json["history"]
        self.assertEqual(history[0]["changed"],[["甲",1]])
        self.assertNotIn("baseline",history[0])
        with TemporaryDirectory() as folder, patch.object(web_module,"BOOK_ROOT",Path(folder)):
            self.assertEqual(revision("preview",smart=True).status_code,200)
            runner=dict(caps,sheetInitial=True,staffSupport=True,scheduleReview=True,smartSupport=True)
            self.assertIsNone(agent(**runner).json["task"])
            task=agent(**runner,revisionSupport=True).json["task"]
            self.assertEqual(task["baseline"],{"甲":{"1":["○","○",[]]}})
            token="a"*32
            self.assertEqual(agent("team_result",job=task["job"],lease=task["lease"],ready=True,
                                   smartDigest="",smartRows={token:dict(name="甲",no=24,day=1,top="○",target="△")},
                                   choices={token:"24 番 甲　01日 ○ → △"},text="異動").status_code,200)
            self.assertTrue(revision("read").json["can_confirm"])
            self.assertEqual(revision("read").json["smart"][token]["kind"],"revision")
            for ids in ([],["b"*32],[token,token]):
                self.assertEqual(revision("confirm",job=task["job"],selected=ids).status_code,400)
            self.assertEqual(revision("confirm",job=task["job"],selected=[token]).status_code,200)
            task=agent(**runner,revisionSupport=True).json["task"]
            self.assertEqual(task["selected"],[token])
            def check_source():
                return agent("revisionSource",job=task["job"],lease=task["lease"]).json["revisionBook"]
            self.assertEqual(check_source(),"")
            path=Path(folder)/"116"/"1月"/"新坡勤務表116年1月.xlsm"
            path.parent.mkdir(parents=True)
            book.save(path)
            self.assertEqual(check_source(),path.name)
            new=[[24,"甲",["△"]+["休2"]*30]]
            self.assertEqual(agent("team_result",job=task["job"],lease=task["lease"],ready=False,source="GSheet",
                                   firstRows=new,verified=[[24,1]],reference=[[24,"甲",["△"]+[""]*30]],confirmedDays=[["甲",1,[]]],text="異動完成").status_code,200)
            history=preview_month("preplanHistory").json["history"]
            self.assertEqual(history[0]["previous"],{"甲":{"1":"○"}})
            self.assertEqual([row["rows"] for row in history],[new,[[23,"甲",["○"]+["休2"]*30]]])

            # Before the deadline the GSheet is authoritative even with a selected Excel.
            from datetime import datetime,timezone,timedelta
            pointer=app_module.artifacts_dir/"overtime/adjustment_sheet.txt"
            pointer.write_text("x"*30,encoding="utf8")
            import time
            close=int(time.time())+600
            with patch.object(web_module,"datetime",wraps=datetime) as clock, patch.object(web_module,"adjustment_cutoff") as deadline:
                clock.now.return_value=datetime(2026,12,29,tzinfo=timezone(timedelta(hours=8)))
                deadline.side_effect=ValueError("bad H9")
                self.assertIn("cutoffIssue",revision("preview",smart=True,book=path.name).json)
                deadline.side_effect=None
                deadline.return_value=close
                self.assertEqual(revision("preview",smart=True,cutoffOnly=True,book=path.name).status_code,200)
                runner.update(sheetCutoff=True,revisionSupport=True)
                task=agent(**runner).json["task"]
                self.assertEqual(task["officeRule"]["cutoff"],close)
                self.assertEqual(task["revisionBook"],"")
                self.assertFalse(task["nasBook"])
                live={"甲":[24,"隊員",["△"]*31,[""]*31,["補"]*31]}
                item=dict(name="甲",no=24,day=20,top="△",target="補",openSheet=True)
                self.assertEqual(agent("team_result",job=task["job"],lease=task["lease"],ready=True,
                                       smartDigest="",source="GSheet",smartObserved=live,smartRows={token:item},
                                       choices={token:"24 番 甲 20日 △ → 補"},text="校正").status_code,200)
                self.assertTrue(revision("read").json["can_confirm"])
                self.assertEqual(revision("confirm",job=task["job"],selected=[token]).status_code,200)
                task=agent(**runner).json["task"]
                self.assertEqual(task["selected"],[token])
                self.assertEqual(check_source(),"")

    def test_overtime_terminal_clock(self):
        import json,sqlite3,time
        from contextlib import closing
        from ambulance_bot.overtime_corrections import operation
        from ambulance_bot.overtime_worker_dispatch import _recover_unacknowledged_query
        os.environ["REMOTE_UPDATE_ADMIN_TOKEN"]="admin-test"
        headers={"X-Sinpo-Overtime":"1"}
        self.assertEqual(self.client.post("/admin/overtime/access",headers=headers,
            json=dict(action="setup",username="lead01",password="synthetic-test",admin="admin-test")).status_code,200)
        month="115-12"
        end=int(time.time())+1
        start=end-1250
        def post(action,route="month",**payload):
            with mock.patch("time.time",return_value=end):
                res=self.client.post("/admin/overtime/"+route,headers=headers,json=dict(month=month,action=action,**payload))
            self.assertEqual(res.status_code,200)
            return res.json
        with closing(sqlite3.connect(app_module.artifacts_dir/"overtime/audit.sqlite")) as db:
            db.row_factory=sqlite3.Row
            person=dict.fromkeys("stats approvals moves warnings workdays rest_total pending summary gaps capacity notes".split(),[])
            person.update(name="甲",role="隊員",number="2",personId="a"*32,top=["休2"]*31,lower=[""]*31,
                          reports=[""]*3,details={},plan={})
            old=json.dumps(dict(month=month,people=[person],queried="old",rule={}))
            saved=dict(updated=start+10,firstRows=[[2,"甲",["○"]*31]])
            db.execute("INSERT INTO duty_preview VALUES(?,?)",(month,json.dumps(saved)))
            command=json.dumps(dict(action="query",leader="甲",month=month,_reclaimed=True))
            def finished(job):
                return tuple(db.execute("SELECT status,finished FROM ot_operations WHERE job=?",(job,)).fetchone())
            for job in ("timeout","cancel","unclaimed"):
                since=start if job=="timeout" else end-50
                db.execute("INSERT OR REPLACE INTO months VALUES(?,?,'running','lease',?,?,?,?,'')",
                           (month,job,since,command,old,start-10))
                operation(db,month,since,"lead01","全隊查詢","超勤管理",job=job,status="處理中")
                db.commit()
                if job=="cancel":
                    post("cancel",job=job)
                if job=="unclaimed":
                    db.execute("INSERT INTO query_progress VALUES(?,?,?,?,'claimed',0,0,'')",(month,job,since,since))
                    _recover_unacknowledged_query(db,end,dict(updated=end),["甲"])
                    db.commit()
                view=post("read")
                with self.subTest(job=job):
                    self.assertEqual(finished(job),("已取消" if job=="cancel" else "失敗",end))
                    self.assertEqual(view["stamp"],start-10)
                    self.assertEqual(view["dutyPreview"]["updated"],saved["updated"])
            db.execute("UPDATE months SET state='done',stamp=?,updated=? WHERE month=?",(end,end,month))
            db.commit()
            self.assertNotIn("dutyPreview",post("read"))
            db.execute("INSERT INTO team VALUES(1,'smart','writing',?,'甲','revision',NULL,'lease',?,'')",(month,start))
            operation(db,month,start,"lead01","智慧校正","勤務系統",job="smart",day=3,status="處理中")
            db.commit()
            self.assertEqual(post("read","team")["state"],"failed")
            self.assertEqual(finished("smart"),("未確認",end))

    def test_overtime_direct_confirmation_queues_scoped_refresh(self):
        self._check_direct_refresh(False)

    def test_overtime_cancelled_missing_keeps_correction_source(self):
        self._check_direct_refresh(True)

    def test_overtime_interrupted_smart_mixed_readback(self):
        self._check_direct_refresh(False,"browser",smart=True)

    def test_overtime_interrupted_smart_timed_out(self):
        self._check_direct_refresh(False,"timeout",smart=True)

    def test_interrupted_rest_recovery(self):
        self._check_direct_refresh(False,"operator")

    def test_interrupted_rest_browser_recovery(self):
        self._check_direct_refresh(False,"browser")

    def test_schedule_confirmation_queues_only_selected_days(self):
        self._check_direct_refresh(False,schedule=True)

    def test_overtime_smart_invalid_result(self):
        self._check_direct_refresh(False,smart="invalid")

    def test_overtime_smart_expired_preview(self):
        self._check_direct_refresh(False,smart="expired")

    def test_overtime_smart(self):
        self._check_direct_refresh(False,smart=True)

    def _check_direct_refresh(self, cancelled, recovery=None, schedule=False,smart=False):
        import sqlite3, json
        from contextlib import closing
        from pathlib import Path
        os.environ["REMOTE_UPDATE_ADMIN_TOKEN"]="admin-test"
        os.environ["CREDENTIAL_SYNC_TOKEN"]="gui-test"
        browser={"X-Sinpo-Overtime":"1"}
        import time
        with mock.patch("time.time",return_value=time.time()-2):
            self.client.post("/admin/overtime/access",headers=browser,
                             json=dict(action="setup",username="lead01",password="synthetic-test",admin="admin-test"))
        def team(action,**kw):
            return self.client.post("/admin/overtime/team",headers=browser,
                json=dict(action=action,month="115-12",mode="schedule" if schedule else "rest",leader="甲",book="sample",**kw))
        def worker(action="claim",**kw):
            return self.client.post("/api/sinposmart/overtime",headers={"X-Credential-Sync-Token":"gui-test"},
                json=dict(action=action,team=True,books=True,leaders=["甲"],**kw)).json
        with mock.patch("ambulance_bot.overtime_web.BOOK_ROOT",Path.cwd()), \
                mock.patch("ambulance_bot.overtime_web.book_list",return_value=("sample",{"sample":1},Path.cwd())), \
                mock.patch("ambulance_bot.overtime_web.book_bytes",return_value=b"abc"), \
                mock.patch("ambulance_bot.overtime_web.checked_book",return_value=(b"abc",())), \
                mock.patch("ambulance_bot.overtime_web.book_roster",return_value=[(2,"甲",{1:[12,13],2:[14,15]})]):
            worker()
            self.assertEqual(team("preview").status_code,409)
            p=dict.fromkeys("plan stats approvals moves warnings workdays rest_total pending summary gaps capacity notes".split(),[])
            for field in ("plan","notes","capacity","gaps"):
                p[field]={}
            p.update(name="甲",role="隊員",number="2",personId="a"*32,top=["休2"]*31,lower=[""]*31,reports=[""]*3,
                     details={str(i):[["休息","08–10","2",""]] for i in [1,2]})
            if smart and recovery:
                p["top"][2]="○"
                p["details"]["3"]=[["輪休","08–20","8",""]]
            saved=dict(month="115-12",people=[p],queried="test",rule={})
            with closing(sqlite3.connect(app_module.artifacts_dir/"overtime/audit.sqlite")) as db, db:
                db.execute("INSERT INTO months VALUES('115-12','old','done','',0,'{}',?,0,'')",(json.dumps(saved),))
            if schedule:
                p.update(warnings=["Excel輪休基準表與勤務系統整日假別不同：1、2 日（班表：上班、上班）"],
                         top=["○","○"]+["休2"]*29,details={str(i):[["輪休","08–20","8",""]] for i in [1,2]})
                with closing(sqlite3.connect(app_module.artifacts_dir/"overtime/audit.sqlite")) as db, db:
                    db.execute("UPDATE months SET result=? WHERE month='115-12'",(json.dumps(saved),))
            if cancelled:
                for state, action in [("cancelled","query"),("running","missing"),("cancelled","missing")]:
                    with closing(sqlite3.connect(app_module.artifacts_dir/"overtime/audit.sqlite")) as db, db:
                        db.execute("UPDATE months SET state=?,command=? WHERE month='115-12'",
                                   (state,json.dumps(dict(action=action,month="115-12"))))
                    if state!="cancelled" or action!="missing":
                        self.assertEqual(team("preview").status_code,409)
                read=self.client.post("/admin/overtime/month",headers=browser,json=dict(action="read",month="115-12"))
                self.assertEqual(read.json["state"],"cancelled")
                self.assertTrue(read.json["canPreviewSaved"])
            if smart:
                import hashlib
                def request(action,**kw):
                    return self.client.post("/admin/overtime/team",headers=browser,
                        json=dict(action=action,month="115-12",mode="revision",smart=True,leader="甲",book="sample",**kw))
                self.assertEqual(request("preview").status_code,200)
                caps=dict(channel="independent",directReview=True,teamWriter=True,cleanup=True,revisionSupport=True,
                          smartSupport=True,staffSupport=True,scheduleReview=True,version="2026.12.26.1412",pid=345)
                worker("worker",state="waiting",pid=345,version=caps["version"])
                task=worker(**caps)["task"]
                self.assertTrue(task["smart"])
                revision="e"*32
                extra={revision:dict(no=2,name="甲",day=3,top="○",target="連○")} if recovery else {}
                worker("team_result",job=task["job"],lease=task["lease"],text="核對",ready=bool(extra),
                       source="Excel",smartRows=extra,smartBlocked=[],choices={k:"2 番 甲 3 日 ○ → 連○" for k in extra},
                       smartObserved={"甲":[2,"隊員",p["top"],p["lower"],[""]*31]},smartDigest=hashlib.sha256(b"abc").hexdigest())
                preview=request("read").json
                self.assertTrue(preview["can_confirm"],preview)
                self.assertEqual(len(preview["choices"]),2+len(extra))
                key=next(k for k,v in preview["smart"].items() if v["day"]==1)
                if recovery:
                    job=task["job"]
                    self.assertEqual(request("confirm",job=job,selected=[key,revision]).status_code,200)
                    task=worker(**caps)["task"]
                    self.assertEqual(task["revisionDays"],[[2,"甲",3]])
                    if recovery=="timeout":
                        with mock.patch("time.time",return_value=time.time()+1201):
                            status=request("read").json
                    else:
                        worker("failed",job=job,lease=task["lease"],code="crash")
                        status=request("read").json
                    self.assertTrue(status["canReadback"])
                    def readback(**kw):
                        payload=dict(action="selectedRest",job="old",month="115-12",confirmed=True,count=2,ref=status["ref"])
                        return self.client.post("/admin/overtime/month",headers=browser,json=dict(payload,**kw))
                    for invalid in (dict(ref="stale"),dict(count=1),dict(job="stale"),dict(confirmed=False)):
                        self.assertEqual(readback(**invalid).status_code,409)
                    with closing(sqlite3.connect(app_module.artifacts_dir/"overtime/audit.sqlite")) as db:
                        for change in (dict(number="9"),dict(personId=""),dict(top=["休2"]*31)):
                            altered=dict(saved,people=[dict(p,**change)])
                            db.execute("UPDATE months SET result=? WHERE job='old'",(json.dumps(altered),))
                            db.commit()
                            self.assertFalse(request("read").json["canReadback"])
                            self.assertEqual(readback().status_code,409)
                        db.execute("UPDATE months SET result=? WHERE job='old'",(json.dumps(saved),))
                        db.commit()
                    self.assertEqual(readback().status_code,200)
                    self.assertEqual(readback().status_code,409)
                    self.assertFalse(request("read").json["canReadback"])
                    refresh=worker(**caps,teamRefresh=True)["task"]
                    self.assertEqual(refresh["action"],"query")
                    self.assertEqual(refresh["teamDays"],[[2,"甲",1],[2,"甲",3]])
                    self.assertTrue(refresh["scheduleRefresh"])
                    self.assertEqual(refresh["smartBoard"],[["甲",3,"revision"]])
                    self.assertNotIn("syncStats",refresh)
                    self.assertNotIn("batches",refresh)
                    self.assertNotIn("selected",refresh)
                    response=refresh["previous"]
                    person=response["people"][0]
                    person["top"][2]="連○"
                    person["details"]["1"]=[["休息","12–14","2",""]]
                    person["details"]["2"]=[["休息","16–18","2",""]]
                    worker("done",job=refresh["job"],lease=refresh["lease"],result=response)
                    after=self.client.post("/admin/overtime/month",headers=browser,json=dict(action="read",month="115-12")).json
                    self.assertEqual(after["state"],"done")
                    checked=after["result"]["people"][0]
                    self.assertEqual(checked["top"][2],"連○")
                    self.assertEqual(checked["details"]["1"][0][1],"12–14")
                    self.assertEqual(checked["details"]["2"][0][1],"08–10")
                    return
                if smart=="expired":
                    with mock.patch("time.time",return_value=time.time()+601):
                        self.assertEqual(request("confirm",job=task["job"],selected=[key]).status_code,409)
                        self.assertFalse(request("read").json["can_confirm"])
                    return
                self.assertEqual(request("confirm",job=task["job"],selected=[key]).status_code,200)
                task=worker(**caps)["task"]
                self.assertEqual(task["selected"],[])
                self.assertEqual([v["day"] for v in task["batches"]["rest"]],[1])
                invalid=smart=="invalid"
                worker("team_result",job=task["job"],lease=task["lease"],text="回查",ready=False,verified=[[2,2] if invalid else [2,1]])
                if invalid:
                    self.assertEqual(request("read").json["state"],"failed")
                    self.assertEqual(request("confirm",job=task["job"],selected=[key]).status_code,409)
                history=self.client.post("/admin/overtime/month",headers=browser,
                    json=dict(action="preplanHistory",month="115-12")).json["corrections"]
                self.assertEqual([(r["actor"],r["result"]) for r in history],[("lead01","未確認，請回查" if invalid else "已校正")])
                self.assertEqual(worker(channel="query",teamRefresh=True)["task"]["teamDays"],[[2,"甲",1]])
                return
            counts=team("counts").json["counts"]
            self.assertEqual(counts["schedule" if schedule else "rest"],2)
            self.assertEqual(team("read").json["state"],"empty")
            job=team("preview").json["job"]
            self.assertEqual(team("counts").json["counts"],counts)
            self.assertEqual(team("read").json["job"],job)
            renewed=self.client.post("/admin/overtime/access",headers=browser,json=dict(action="renew"))
            self.assertEqual(renewed.status_code,200)
            preview=team("read").json
            self.assertEqual(preview["changeIds"],[])
            choices=preview["choices"]
            self.assertEqual(len(choices),2)
            token=next(k for k,v in choices.items() if "1 日" in v)
            with closing(sqlite3.connect(app_module.artifacts_dir/"overtime/audit.sqlite")) as db, db:
                raw=db.execute("SELECT items FROM team_review WHERE job=?",(job,)).fetchone()[0]
                items=json.loads(raw)
                other=next(k for k in choices if k!=token)
                items[other]["changes"]=[[2,[14],"missed","火警出勤","12/02",""]]
                db.execute("UPDATE team_review SET items=? WHERE job=?",(json.dumps(items),job))
            self.assertEqual(team("read").json["changeIds"],[] if schedule else [other])
            self.assertEqual(team("confirm",job=job,selected=["invalid"]).status_code,400)
            self.assertEqual(team("confirm",job=job,selected=[token]).status_code,200)
            self.assertEqual(team("read").json["count"], 1)
            runner=dict(version="2026.12.13.2302",pid=345)
            worker("worker",state="waiting",**runner)
            self.assertIsNone(worker(channel="desk",directReview=True)["task"])
            caps=dict(channel="independent",directReview=True,teamWriter=True,cleanup=True,**runner)
            self.assertIsNone(worker(**dict(caps,pid=999))["task"])
            if schedule:
                self.assertIsNone(worker(**caps)["task"])
                caps.update(scheduleReview=True,staffSupport=True)
            task=worker(**caps)["task"]
            self.assertIsNone(worker(**caps)["task"])
            self.assertEqual([item["day"] for item in task["review"]],[1])
            if schedule:
                self.assertEqual(task["review"][0]["target"],"")
                worker("team_result",job=job,lease=task["lease"],text="已回查",ready=False,verified=[[2,1]])
                self.assertIsNone(worker(channel="query",teamRefresh=True)["task"])
                refresh=worker(**caps,teamRefresh=True)["task"]
                self.assertEqual(refresh["teamDays"],[[2,"甲",1]])
                self.assertTrue(refresh["scheduleRefresh"])
                return
            if recovery:
                root=app_module.artifacts_dir/"overtime"
                folder=root/"maintenance"
                folder.mkdir(exist_ok=True)
                hold=folder/"deploy.hold"
                hold.write_text("a"*32+" "+str(int(time.time())+120))
                ack=folder/("a"*32+".ready")
                self.assertIsNone(worker(**caps)["task"])
                self.assertFalse(ack.exists())
                worker("failed",job=job,lease=task["lease"],code="crash")
                status=team("read").json
                self.assertTrue(status["canReadback"])
                self.assertIsNone(worker(**caps)["task"])
                self.assertTrue(ack.is_file())
                hold.write_text("a"*32+" 1")
                payload=dict(action="selectedRest",ref=status["ref"],count=1)
                def readback(count):
                    return self.client.post("/admin/overtime/month",headers=browser,
                        json=dict(payload,job="old",month="115-12",confirmed=True,count=count))
                self.assertEqual(readback(2).status_code,409)
                if recovery=="operator":
                    marker=folder/"readback.once"
                    marker.write_text(json.dumps(dict(payload,source="old",expires=int(time.time())+120,version=runner["version"])))
                else:
                    self.assertEqual(readback(1).status_code,200)
                    self.assertEqual(readback(1).status_code,409)
                refresh=worker(**caps,teamRefresh=True,personDuty=True)["task"]
                self.assertEqual(refresh["action"],"query")
                self.assertEqual(refresh["leader"],"甲")
                self.assertNotIn("syncStats",refresh)
                self.assertEqual(refresh["teamDays"],[[2,"甲",1]])
                self.assertFalse(team("read").json["canReadback"])
                response=refresh["previous"]
                updated=response["people"][0]
                for key in ("plan","notes","capacity","gaps"):
                    updated[key]={}
                updated["details"]["1"]=[["休息","12–14","2",""]]
                updated["details"]["2"]=[["休息","16–18","2",""]]
                worker("done",job=refresh["job"],lease=refresh["lease"],result=response)
                saved=self.client.post("/admin/overtime/month",headers=browser,json=dict(action="read",month="115-12")).json
                self.assertEqual(saved["state"],"done")
                self.assertEqual(saved["result"]["people"][0]["details"]["1"][0][1],"12–14")
                self.assertEqual(saved["result"]["people"][0]["details"]["2"][0][1],"08–10")
                return
            worker("team_result",job=job,lease=task["lease"],text="已回查",ready=False,verified=[[2,1],[2,2]])
            with closing(sqlite3.connect(app_module.artifacts_dir/"overtime/audit.sqlite")) as db:
                self.assertEqual(db.execute("SELECT day,original,target FROM rest_corrections").fetchall(),
                                 [(1,"[8, 9]","[12, 13]")])
            self.assertIsNone(worker(channel="query")["task"])
            refresh=worker(channel="query",teamRefresh=True)["task"]
            self.assertEqual(refresh["teamDays"],[[2,"甲",1]])

    def test_overtime_manual_excel_confirmation(self):
        from pathlib import Path
        from ambulance_bot.overtime_web import valid_notices
        self.assertTrue(valid_notices({"3":[{"state":"查無通報"}]},31))
        self.assertFalse(valid_notices({"3":[{"state":"符合","source":"javascript:alert()"}]},31))
        os.environ["REMOTE_UPDATE_ADMIN_TOKEN"] = "admin-test"
        os.environ["CREDENTIAL_SYNC_TOKEN"] = "gui-test"
        browser = {"X-Sinpo-Overtime":"1"}
        self.client.post("/admin/overtime/access",headers=browser,
                         json=dict(action="setup",username="lead01",password="synthetic-test",admin="admin-test"))
        def team(action,**kw):
            return self.client.post("/admin/overtime/team",headers=browser,
                json=dict(action=action,month="115-12",mode="manual",leader="甲",**kw))
        def worker(action="claim",**kw):
            return self.client.post("/api/sinposmart/overtime",headers={"X-Credential-Sync-Token":"gui-test"},
                json=dict(action=action,team=True,books=True,leaders=["甲"],**kw)).json
        with mock.patch("ambulance_bot.overtime_web.BOOK_ROOT",Path.cwd()):
            worker()
            job = team("preview").json["job"]
            self.assertIsNone(worker()["task"])
            self.assertIsNone(worker(channel="query",manualExcel=True)["task"])
            task = worker(channel="desk",manualExcel=True)["task"]
            a,b = "1"*32,"2"*32
            worker("team_result",job=job,lease=task["lease"],text="預覽",ready=True,choices={a:"甲 1日",b:"甲 2日"})
            for ids in ([],[b,b],["x"]):
                self.assertEqual(team("confirm",job=job,selected=ids).status_code,400)
            self.assertEqual(team("confirm",job=job,selected=[b]).status_code,200)
            task = worker(channel="desk",manualExcel=True)["task"]
            self.assertEqual(task["selected"],[b])

    def test_overtime_formula_guard(self):
        import io, openpyxl
        from ambulance_bot.overtime_web import formula_problem

        book = openpyxl.Workbook()
        sheet = book.active
        sheet.title = "輪休基準表"
        day = book.create_sheet("1號")
        day["G5"] = "休息"
        def check():
            out = io.BytesIO()
            book.save(out)
            return formula_problem(out.getvalue())
        self.assertFalse(check())
        sheet["AH6"] = "#NAME?"
        self.assertIn("AH6",check())
        sheet["AH6"] = "2+7"
        sheet["AP5"] = "幹部\n+\n隊員"
        sheet["AP6"] = "#NAME?"
        self.assertIn("AP6 人數公式錯誤（#NAME?）",check())
        sheet["AP6"] = "2+8"
        day["AS6"] = "#REF!"
        self.assertIn("1號",check())
        day["AS6"] = "2+7"
        day["G10"] = "#VALUE!"
        self.assertIn("G10",check())
        for row in range(10,34):
            day[f"G{row}"] = f'=IF(BE{row}="","",BE{row})'
        self.assertIn("休息",check())
        day["BH5"] = "請先填入班長番號"
        self.assertFalse(check())
        day["BA9"] = 3
        self.assertIn("休息",check())
        day["BA9"] = None
        day["G10"] = "#REF!"
        self.assertIn("G10",check())
        day["G10"] = "2"
        self.assertFalse(check())
        day.title = "31號"
        day["G10"] = "#VALUE!"
        out = io.BytesIO()
        book.save(out)
        self.assertFalse(formula_problem(out.getvalue(),30))
        self.assertIn("31號",formula_problem(out.getvalue(),31))
        day.title = "29號"
        out = io.BytesIO()
        book.save(out)
        self.assertFalse(formula_problem(out.getvalue(),28))
        self.assertIn("29號",formula_problem(out.getvalue(),29))

    def test_overtime_workbook(self):
        import tempfile, openpyxl, base64, hashlib
        from pathlib import Path
        os.environ["REMOTE_UPDATE_ADMIN_TOKEN"] = "admin-test"
        os.environ["CREDENTIAL_SYNC_TOKEN"] = "gui-test"
        def web(action, month="115-12", **fields):
            return self.client.post("/admin/overtime/month", headers={"X-Sinpo-Overtime":"1"},
                                    json=dict(action=action, month=month, **fields))
        def worker(action, **fields):
            return self.client.post("/api/sinposmart/overtime", headers={"X-Credential-Sync-Token":"gui-test"},
                                    json=dict(action=action, **fields))
        self.assertEqual(web("books").status_code, 403)
        self.client.post("/admin/overtime/access", headers={"X-Sinpo-Overtime":"1"},
                         json=dict(action="setup",username="lead01", password="synthetic-test", admin="admin-test"))
        with tempfile.TemporaryDirectory() as tmp, mock.patch("ambulance_bot.overtime_web.BOOK_ROOT", Path(tmp)):
            folder = Path(tmp)/"115"/"12月"
            folder.mkdir(parents=True)
            wb = openpyxl.Workbook()
            ws = wb.active
            ws.title = "輪休"
            ws["D2"], ws["E2"], ws["G2"] = 115, 12, 31
            ws.append(["番號","姓名","班表欄位"])
            ws.append([2,"甲","A班"])
            ws.append([3,"乙","實習生"])
            main = "新坡勤務表115年12月.xlsm"
            copy = "複本 "+main
            duty = wb.create_sheet("1號")
            duty["F6"] = "休息"
            for i, slot in enumerate(["20-21","21-22","23-24","00-01","01-02","07-08"], 10):
                duty.cell(i,2,slot)
                duty.cell(i,6,"2、3")
            for name in (copy, main, "~$"+main):
                wb.save(folder/name)
            data = web("books").json
            self.assertEqual(data["selected"], main)
            self.assertEqual(len(data["files"]), 2)
            self.assertEqual(web("selectBook", name="../"+main).status_code,400)
            self.assertEqual(web("restPlan", name=copy).status_code,409)
            self.assertEqual(web("selectBook", name=copy).json["selected"], copy)
            self.assertEqual(web("restPlan", name=copy).json["plans"],
                             [[2,"甲",{"1":[20,21,23,24,25,31]}]])
            self.assertEqual(web("books").json["selected"], copy)
            self.assertFalse(web("books", "115-11").json["selected"])
            self.assertEqual(web("roster", name=copy).json["members"], [[2,"甲","A班"],[3,"乙","實習生"]])
            worker("claim", leaders=["甲"])
            def team(action,mode="initial",**fields):
                return self.client.post("/admin/overtime/team", headers={"X-Sinpo-Overtime":"1"},
                                        json=dict(action=action,mode=mode,month="115-12",leader="甲",book=copy,**fields))
            ws["AH6"] = "#NAME?"
            wb.save(folder/copy)
            bad = (folder/copy).read_bytes()
            self.assertIn("AH6",web("books").json["bookProblem"])
            for reply in [web("query",leader="甲"),web("restPlan",name=copy),
                          team("preview"),team("preview","rest"),team("preview","schedule"),team("preview","rotation")]:
                self.assertEqual(reply.status_code,422)
                self.assertIn("AH6",reply.json["bookProblem"])
            self.assertEqual(web("read").json["state"],"empty")
            self.assertEqual(team("read").json["state"],"empty")
            self.assertEqual((folder/copy).read_bytes(),bad)
            ws["AH6"] = "2+7"
            wb.save(folder/copy)
            self.assertFalse(web("books").json["bookProblem"])
            job = team("preview").json["job"]
            preview = worker("claim",leaders=["甲"],books=True,team=True).json["task"]
            worker("team_result",job=job,lease=preview["lease"],text="預覽",ready=True)
            ws["AH6"] = "#NAME?"
            wb.save(folder/copy)
            self.assertEqual(team("confirm",job=job).status_code,422)
            self.assertEqual(team("read").json["state"],"ready")
            ws["AH6"] = "2+7"
            wb.save(folder/copy)
            self.assertEqual(web("query", leader="甲").status_code,200)
            self.assertIsNone(worker("claim", leaders=["甲"]).json["task"])
            task = worker("claim", leaders=["甲"], books=True).json["task"]
            ticket = dict(job=task["job"],lease=task["lease"],offset=0)
            self.assertEqual(worker("book", **dict(ticket,lease="x")).status_code,409)
            result = worker("book", **ticket).json
            raw = (folder/copy).read_bytes()
            self.assertEqual(base64.b64decode(result["chunk"]),raw)
            self.assertEqual(result["digest"], hashlib.sha256(raw).hexdigest())
            (folder/copy).rename(folder/"changed.xlsm")
            self.assertEqual(worker("book", **ticket).status_code,409)

            # A workbook may break after dispatch. Never replace the last good report.
            import sqlite3, json
            from contextlib import closing
            p = dict.fromkeys("plan stats approvals moves warnings workdays rest_total pending summary gaps capacity notes".split(),[])
            p.update(name="甲",role="隊員",number="2",personId="a"*32,top=["○"]*31,
                     lower=[""]*31,reports=[""]*3,details={})
            saved = dict(month="115-12",people=[p],queried="before",rule={})
            with closing(sqlite3.connect(app_module.artifacts_dir/"overtime/audit.sqlite")) as db, db:
                db.execute("UPDATE months SET result=?,stamp=123 WHERE month='115-12'",(json.dumps(saved),))
            (folder/copy).write_bytes(bad)
            self.assertEqual(worker("book", **ticket).status_code,422)
            done = worker("done",job=task["job"],lease=task["lease"],result=dict(saved,queried="after"))
            self.assertEqual(done.status_code,200)
            previous = web("read").json
            self.assertEqual(previous["state"],"failed")
            self.assertIn("AH6",previous["info"])
            self.assertEqual(previous["stamp"],123)
            self.assertEqual(previous["result"]["queried"],"before")
            self.assertEqual(web("query",job=previous["job"],leader="甲").status_code,422)
            self.assertEqual(web("read").json["result"]["queried"],"before")
            (folder/copy).write_bytes(raw)
            self.assertEqual(web("query",job=previous["job"],leader="甲").status_code,200)
            (folder/copy).write_bytes(bad)
            self.assertIsNone(worker("claim",leaders=["甲"],books=True).json["task"])
            self.assertEqual(web("read").json["result"]["queried"],"before")

            (folder/copy).write_bytes(raw)
            runner=dict(pid=42,version="2026.12.21.1933")
            worker("worker",state="idle",**runner)
            def refresh():
                saved=web("read").json
                fields=dict(book=copy,job=saved["job"],stamp=saved["stamp"])
                self.assertEqual(web("excelOnly",**dict(fields,stamp=-1)).status_code,409)
                self.assertEqual(web("excelOnly",**dict(fields,book=main)).status_code,409)
                self.assertEqual(web("excelOnly",**fields).status_code,200)
                self.assertEqual(web("excelOnly",**fields).status_code,409)
                task=worker("claim",books=True,excelOnly=True,channel="independent",**runner).json["task"]
                self.assertEqual(task["action"],"excelOnly")
                self.assertNotIn("syncStats",task)
                self.assertNotIn("leader",task)
                token=dict(job=task["job"],lease=task["lease"])
                self.assertEqual(worker("book",offset=0,**token).json["digest"],hashlib.sha256(raw).hexdigest())
                return token
            token=refresh()
            self.assertEqual(team("read").json["state"],"done")
            (folder/copy).write_bytes(raw+b"changed")
            self.assertEqual(worker("book",offset=0,**token).status_code,409)
            self.assertEqual(worker("done",result=saved,**token).status_code,200)
            self.assertEqual(web("read").json["state"],"failed")
            self.assertEqual(web("read").json["stamp"],123)
            (folder/copy).write_bytes(raw)
            token=refresh()
            saved["people"][0]["plan"]={"1":6}
            self.assertEqual(worker("done",result=saved,**token).status_code,200)
            fresh=web("read").json
            self.assertEqual(fresh["state"],"done")
            self.assertEqual(fresh["result"]["queried"],"before")
            self.assertEqual(fresh["result"]["people"][0]["plan"],{"1":6})
            refresh=web("restSheet",book=copy,job=fresh["job"],stamp=fresh["stamp"])
            self.assertEqual(refresh.status_code,200)
            task=worker("claim",books=True,excelOnly=True,channel="independent",**runner).json["task"]
            self.assertEqual(task["job"],refresh.json["job"])
            self.assertEqual(task["action"],"restSheet")
            token=dict(job=task["job"],lease=task["lease"])
            saved["people"][0].update(plan={"1":3},rest_sheet=[[1,1,"救護",2]],
                rest_changes=[[1,[10],"missed","救護","2026-12-01","2026-12-02"],
                              [2,[18],"paid","救護","2026-12-01","2026-12-02"]],duty_slots={})
            self.assertEqual(worker("done",result=saved,**token).status_code,200)
            current=web("read").json
            self.assertEqual(current["state"],"done")
            self.assertEqual(current["result"]["people"][0]["plan"],{"1":3})
            self.assertEqual(current["result"]["people"][0]["rest_sheet"],[[1,1,"救護",2]])

    def test_overtime_daily_taipei(self):
        from ambulance_bot.overtime_web import due_months
        def stamp(day, hour, minute=0):
            return datetime(2027,1,day,hour,minute,tzinfo=timezone(timedelta(hours=8))).timestamp()

        self.assertEqual(due_months(stamp(1,1,59)), [])
        self.assertEqual([m for _,m in due_months(stamp(5,2))], ["116-01","115-12"])
        self.assertEqual([m for _,m in due_months(stamp(6,2))], ["116-01","115-12"])
        self.assertEqual([m for _,m in due_months(stamp(7,2))], ["116-01"])
        os.environ["REMOTE_UPDATE_ADMIN_TOKEN"] = "admin-test"
        os.environ["CREDENTIAL_SYNC_TOKEN"] = "gui-test"
        page = "/admin/overtime"
        browser = {"X-Sinpo-Overtime":"1"}

        def schedule(name):
            return self.client.post(page+"/month",headers=browser,
                                    json=dict(action="schedule",month="115-11",leader=name))

        def worker(action="claim", names=("甲",), **values):
            return self.client.post("/api/sinposmart/overtime", headers={"X-Credential-Sync-Token":"gui-test"},
                                    json=dict(action=action,leaders=list(names),daily=True,**values)).json

        with mock.patch("ambulance_bot.overtime_web.time") as clock:
            clock.time.return_value = stamp(1,1,59)
            self.assertEqual(schedule("甲").status_code,403)
            self.client.post(page+"/access",headers=browser,
                             json=dict(action="setup",username="lead01",admin="admin-test",password="synthetic-test"))
            self.assertIsNone(worker()["task"])
            self.assertEqual(schedule("乙").status_code,409)
            self.assertEqual(schedule("甲").status_code,200)
            self.assertIsNone(worker()["task"])
            clock.time.return_value = stamp(1,2)
            self.assertIsNone(worker(names=("乙",))["task"])
            for day,month in [(1,"115-12"),(2,"116-01"),(2,"115-12")]:
                clock.time.return_value = stamp(day,2)
                task=worker()["task"]
                self.assertTrue(task["syncStats"])
                self.assertEqual((task["month"],task["leader"],task["scheduled"]),(month,"甲",True))
                self.assertIsNone(worker()["task"])
                worker("failed",job=task["job"],lease=task["lease"],code="unavailable")
            self.assertIsNone(worker()["task"])
            clock.time.return_value = stamp(7,12)
            task=worker()["task"]
            self.assertEqual(task["month"],"116-01")
            worker("failed",job=task["job"],lease=task["lease"],code="closed")
            self.assertIsNone(worker()["task"])
            self.assertEqual(schedule("").status_code,403)
            self.assertEqual(self.client.post(page+"/access",headers=browser,
                             json=dict(action="login",username="lead01",password="synthetic-test")).status_code,200)
            self.assertEqual(schedule("").status_code,200)
            clock.time.return_value = stamp(8,2)
            self.assertIsNone(worker()["task"])

    def test_overtime_separate_password_and_job_lease(self):
        os.environ["REMOTE_UPDATE_ADMIN_TOKEN"] = "admin-test"
        os.environ["CREDENTIAL_SYNC_TOKEN"] = "gui-test"
        browser = {"X-Sinpo-Overtime":"1"}
        agent = {"X-Credential-Sync-Token":"gui-test"}
        page = "/admin/overtime"
        client = self.client
        def month(action, **values):
            return client.post(page+"/month", headers=browser,
                               json=dict(month="115-11", action=action, **({"leader":"甲"} | values)))
        def worker(action, **values):
            return client.post("/api/sinposmart/overtime", headers=agent, json=dict(action=action, **values))

        self.assertEqual(client.get(page).status_code,200)
        self.assertEqual(month("read").status_code,403)
        setup = dict(action="setup",username="lead01", password="synthetic-test", admin="wrong")
        self.assertEqual(client.post(page+"/access",headers=browser,json=setup).status_code,403)
        self.assertEqual(month("query").status_code,403)
        setup["admin"]="admin-test"
        self.assertEqual(client.post(page+"/access",headers=browser,json=setup).status_code,200)
        self.assertEqual(client.post(page+"/month",headers=dict(browser,Origin="https://untrusted.invalid"),
                                     json={"action":"query","month":"115-11"}).status_code,403)
        self.assertEqual(client.post("/api/sinposmart/overtime",json={"action":"claim"}).status_code,403)
        self.assertEqual(month("query").status_code,409)
        rule = dict(member=2, officer=2, monthly=2, extra=2)
        self.assertEqual(month("rules", rule=dict(rule, monthly=-1)).status_code, 400)
        self.assertEqual(month("rules", rule=rule, limits={"duty":-1,"overtime":10}).status_code,400)
        self.assertTrue(month("rules", rule=rule, limits={"duty":300,"overtime":None}).json["saved"])
        for target, expected in [("115-12", rule), ("116-01", None)]:
            reply = client.post(page+"/month", headers=browser, json=dict(action="read", month=target))
            self.assertEqual(reply.json["annual"], expected)
            self.assertEqual(reply.json["limits"], {"duty":300,"overtime":None} if expected else {})
        limits={"duty":300,"overtime":None,"leaveDays":7,"publicMin":8,"dailyCredit":8,"officeCredit":8,"compCredit":12}
        for bad in [dict(limits,leaveDays=0),dict(limits,publicMin=25),dict(limits,officeCredit=True)]:
            self.assertEqual(month("rules",rule=rule,limits=bad).status_code,400)
        self.assertTrue(month("rules",rule=rule,limits=limits).json["saved"])
        self.assertEqual(month("read").json["limits"],limits)
        self.assertEqual(worker("claim",leaders=["甲","乙"]).status_code,200)
        self.assertEqual(month("leaders").json["leaders"],["甲","乙"])
        def team(action, **fields):
            return client.post(page+"/team", headers=browser,
                               json=dict(action=action, month="115-11", leader="甲", mode="initial", **fields))
        self.assertEqual(team("confirm", job="bogus").status_code, 409)
        preview = team("preview").json
        self.assertIsNone(worker("claim", leaders=["甲"]).json["task"])
        task = worker("claim", leaders=["甲"], team=True).json["task"]
        self.assertEqual(task["action"], "preview")
        self.assertEqual(worker("team_result",job=task["job"],lease=task["lease"],text="預覽完成",ready=True).status_code,200)
        self.assertEqual(team("read").json["state"],"ready")
        self.assertEqual(client.post(page+"/team",headers=browser,json=dict(
            action="confirm",month="115-12",leader="甲",mode="initial",job=preview["job"])).status_code,409)
        stranger = self.client.application.test_client()
        self.assertEqual(stranger.post(page+"/team",headers=browser,json={"action":"read"}).status_code,403)
        stranger.post(page+"/access",headers=browser,json={"action":"login","username":"lead01","password":"synthetic-test"})
        self.assertFalse(stranger.post(page+"/team",headers=browser,json={"action":"read"}).json["can_confirm"])
        self.assertEqual(stranger.post(page+"/team",headers=browser,json=dict(
            action="confirm",month="115-11",leader="甲",mode="initial",job=preview["job"])).status_code,409)
        self.assertEqual(team("confirm", job=preview["job"]).status_code,200)
        self.assertEqual(team("confirm", job=preview["job"]).status_code,409)
        task = worker("claim", leaders=["甲"], team=True).json["task"]
        self.assertEqual(task["action"],"confirm")
        self.assertEqual(worker("team_result",job=task["job"],lease=task["lease"],text="完成",ready=False).status_code,200)
        no_receipt=team("read").json
        self.assertEqual(no_receipt["state"],"failed")
        self.assertIn("勿重送",no_receipt["info"])
        self.assertFalse(no_receipt["can_confirm"])
        self.assertEqual(team("confirm",job=preview["job"]).status_code,409)
        verified_job=team("preview").json["job"]
        self.assertNotEqual(verified_job,preview["job"])
        task=worker("claim",leaders=["甲"],team=True).json["task"]
        self.assertEqual(worker("team_result",job=verified_job,lease=task["lease"],text="預覽完成",ready=True,
                                auditCells=[[2,"甲",3,"","","3日 ○"]]).status_code,200)
        self.assertEqual(team("confirm",job=verified_job).status_code,200)
        task=worker("claim",leaders=["甲"],team=True).json["task"]
        first=[[2,"甲",["","","○"]+[""]*27]]
        self.assertEqual(worker("team_result",job=verified_job,lease=task["lease"],text="完成",ready=False,
                                firstRows=first,reference=first,confirmedDays=[["甲",3,[]]]).status_code,200)
        self.assertEqual(team("read").json["state"],"done")
        def cleanup(action, **fields):
            return client.post(page+"/team", headers=browser,
                               json=dict(action=action, month="115-11", leader="甲", mode="cleanup", **fields))
        job = cleanup("preview").json["job"]
        self.assertIsNone(worker("claim", leaders=["甲"], team=True).json["task"])
        task = worker("claim", leaders=["甲"], team=True, cleanup=True).json["task"]
        a,b = "a"*32,"b"*32
        choices = {a:"甲 1日",b:"乙 3日"}
        self.assertEqual(worker("team_result",job=job,lease=task["lease"],text="預覽",ready=True,choices=choices).status_code,200)
        self.assertEqual(team("read").json["choices"],choices)
        self.assertEqual(stranger.post(page+"/team",headers=browser,json={"action":"read"}).json["choices"],{})
        for ids in ([], [a,a], [b,"forged"], [False]):
            self.assertEqual(cleanup("confirm",job=job,selected=ids).status_code,400)
        self.assertEqual(cleanup("confirm",job=job,selected=[b]).status_code,200)
        self.assertEqual(cleanup("confirm",job=job,selected=[a]).status_code,409)
        self.assertIsNone(worker("claim", leaders=["甲"], team=True).json["task"])
        task = worker("claim", leaders=["甲"], team=True, cleanup=True).json["task"]
        self.assertEqual(task["selected"],[b])
        self.assertEqual(worker("team_result",job=job,lease=task["lease"],text="完成").status_code,200)
        self.assertIsNone(worker("claim", leaders=["甲"], team=True).json["task"])
        worker("claim", leaders=["甲","乙"])
        self.assertEqual(month("query",leader="丙").status_code,409)
        job = month("query").json["job"]
        self.assertEqual(month("query",job=job).status_code,409)
        first = worker("claim",leaders=["甲","乙"]).json["task"]
        self.assertEqual(first["leader"],"甲")
        self.assertTrue(first["syncStats"])
        self.assertIsNone(worker("claim",leaders=["甲"]).json["task"])
        self.assertEqual(worker("failed",job=job,lease="wrong",code="closed").status_code,409)
        self.assertEqual(month("cancel",job=job).status_code,200)
        self.assertEqual(worker("failed",job=job,lease=first["lease"],code="closed").status_code,409)
        job = month("query",job=job).json["job"]
        task = worker("claim").json["task"]
        self.assertEqual(worker("done",job=job,lease=task["lease"],result={"password":"test"}).status_code,400)
        self.assertEqual(worker("failed",job=job,lease=task["lease"],code="account").status_code,200)
        self.assertEqual(month("read").json["state"],"failed")
        self.assertEqual(client.post(page+"/access",headers=browser,json={"action":"lock"}).status_code,200)
        self.assertEqual(month("read").status_code,403)
        self.assertEqual(client.post(page+"/access",headers=browser,json={"action":"login","username":"lead01","password":"admin-test"}).status_code,403)
        self.assertEqual(client.post(page+"/access",headers=browser,json={"action":"login","username":"lead01","password":"synthetic-test"}).status_code,200)
        self.assertEqual(month("read").status_code,200)

        import sqlite3
        fields = "role number plan details stats approvals moves active warnings workdays rest_total pending summary gaps capacity notes"
        person = dict.fromkeys(fields.split(), [])
        person.update(name="tyfd00000", top=[""]*30, lower=[""]*30, reports=[""]*3)
        stored = dict(month="115-11", people=[person], rule={}, queried="")
        from contextlib import closing
        with closing(sqlite3.connect(app_module.artifacts_dir / "overtime/audit.sqlite")) as db, db:
            db.execute("UPDATE months SET state='done',result=? WHERE month='115-11'", (json.dumps(stored),))
        hidden = month("read").json
        self.assertIsNone(hidden["result"])
        self.assertNotIn("tyfd00000", str(hidden))
        self.assertEqual(month("verify", job=job, index=0).status_code, 409)
        worker("claim", leaders=["甲"])
        self.assertNotEqual(hidden["job"], job)
        self.assertEqual(month("leaders").json["current_job"], hidden["job"])
        job = month("query", job=hidden["job"]).json["job"]
        task = worker("claim").json["task"]
        self.assertIsNone(task["previous"])
        person.update(name="測試", reports=["tyfd00000", "", ""])
        self.assertEqual(worker("done", job=job, lease=task["lease"], result=stored).status_code, 400)
        self.assertEqual(month("read").json["state"], "failed")

        stored["rule"] = rule
        person.update(number="28",reports=["","",""])
        person["top"][4] = "連公"
        person["top"][5:8] = ["休0","休0","休0"]
        person["details"] = {"6":[["休息","08–08","0",""]],"7":[["休息","08–10","2",""]]}
        from ambulance_bot.overtime_web import valid_result
        self.assertTrue(valid_result(stored,"115-11"))
        person["hourly_leave"]={"3":["12-17","17-20"]}
        person["attendance_checked"]={"hourly_leave:3":"2026-11-12"}
        self.assertTrue(valid_result(stored,"115-11"))
        for invalid in ({"hourly_leave:31":"2026-11-10"},{"other:1":"2026-11-10"},{"approvals:1":"2026-02-30"}):
            self.assertFalse(valid_result(dict(stored,people=[dict(person,attendance_checked=invalid)]),"115-11"))
        person["duty_slots"]={"3":[8,9,10,11]}
        person["rest_sheet"]=[[1,4,"救護",3]]
        self.assertTrue(valid_result(dict(stored,people=[person]),"115-11"))
        self.assertFalse(valid_result(dict(stored,people=[dict(person,hourly_leave={"3":["不詳"]})]),"115-11"))
        person["public_leave"]={"1":["08-18"],"2":["18-翌日 08"]}
        self.assertTrue(valid_result(stored,"115-11"))
        self.assertFalse(valid_result(dict(stored,people=[dict(person,public_leave={"31":["08-18"]})]),"115-11"))
        self.assertFalse(valid_result(dict(stored,people=[dict(person,public_leave={"1":["其他文字"]})]),"115-11"))
        with closing(sqlite3.connect(app_module.artifacts_dir / "overtime/audit.sqlite")) as db, db:
            db.execute("UPDATE months SET state='done',result=? WHERE month='115-11'", (json.dumps(stored),))
            db.execute("INSERT INTO person_checks VALUES ('once','115-11',?,4102444800,'waiting')",
                       (json.dumps([["28","測試"]]),))
        self.assertIsNone(worker("claim",team=True).json["task"])
        mark = dict(job=month("read").json["job"], index=0, day=6, previous="", reason="火警出勤")
        public = dict(mark, day=5, reason="救助複訓")
        self.assertEqual(month("publicReason", **mark).status_code, 400)
        self.assertEqual(month("publicReason", **public).status_code, 200)
        self.assertEqual(month("publicReason", **public).status_code, 409)
        self.assertEqual(month("read").json["publicReasons"], {"0":{"5":"救助複訓"}})
        self.assertEqual(month("publicReason", **dict(public, previous="救助複訓", reason="")).status_code, 200)
        self.assertEqual(month("read").json["publicReasons"], {})
        for bad in [dict(day=7), dict(day=0), dict(day=1), dict(index=-1), dict(reason="字"*41)]:
            self.assertEqual(month("restReason", **dict(mark, **bad)).status_code, 400)
        self.assertEqual(month("restReason", **dict(mark, job="old")).status_code, 409)
        self.assertEqual(month("restReason", **mark).status_code, 200)
        self.assertEqual(month("restReason", **mark).status_code, 409)
        self.assertEqual(month("read").json["restReasons"], {"0":{"6":"火警出勤"}})
        independent = dict(channel="independent",pid=456,version="2026.12.13.2141",completedList=True,books=True)
        self.assertIsNone(worker("claim",**independent).json["task"])
        worker("worker",pid=456,version=independent["version"],state="waiting")
        self.assertIsNone(worker("claim",**dict(independent,pid=457)).json["task"])
        self.assertEqual(worker("claim",**independent,team=True).status_code,400)
        task = worker("claim",**independent).json["task"]
        self.assertIsNone(worker("claim",**independent).json["task"])
        self.assertEqual(month("leaders").json["worker"]["state"],"busy")
        self.assertEqual(task["targets"],[["28","測試"]])
        self.assertEqual(task["action"],"missing")
        self.assertEqual(worker("done",job="once",lease=task["lease"],result=stored).status_code,200)
        self.assertIsNone(worker("claim",completedList=True).json["task"])
        worker("claim",**independent,leaders=["甲"])
        self.assertEqual(month("duty",index=1,job="once").status_code,400)
        self.assertEqual(month("read").json["restReasons"], {"0":{"6":"火警出勤"}})
        mark.update(job="once", previous="火警出勤", reason="")
        self.assertEqual(month("restReason", **mark).status_code, 200)
        self.assertEqual(month("read").json["restReasons"], {})
        person.update(details={}, top=[""]*30)
        self.assertEqual(month("duty",index=0,job="once",syncLeader="過期").status_code,409)
        one = month("duty",index=0,job="once",syncLeader="甲").json["job"]
        self.assertIsNone(worker("claim",**independent,leaders=["甲"]).json["task"])
        self.assertIsNone(worker("claim",**independent,personDuty=True,leaders=["甲"]).json["task"])
        task=worker("claim",**independent,personDuty=True,attendanceSync=True,leaders=["甲"]).json["task"]
        self.assertEqual((task["action"],task["index"]),("duty",0))
        self.assertNotIn("leader",task)
        self.assertEqual(task["syncLeader"],"甲")
        self.assertEqual(worker("done",job=one,lease=task["lease"],result=stored).status_code,200)
        self.assertEqual(month("query",job=one).status_code,200)
        self.assertIsNone(worker("claim",**independent).json["task"])
        self.assertEqual(worker("claim",**independent,leaders=["甲"]).json["task"]["action"],"query")

    def test_nas_index_shows_entry_buttons_only(self):
        response = self.client.get("/", headers={"Host": "100.114.126.58:8080"})

        self.assertEqual(response.status_code, 200)
        body = html.unescape(response.data.decode("utf-8"))
        self.assertIn('<html lang="zh-Hant" data-ui="task-console">', body)
        self.assertIn("<title>SinpoSmart</title>", body)
        self.assertIn("<h1>SinpoSmart</h1>", body)
        self.assertIn('href="/static/sinposmart-ui.css"', body)
        self.assertIn('class="portal-grid"', body)
        self.assertEqual(7, body.count('class="choice-card portal-card'))
        self.assertGreater(body.index('href="/admin/overtime"'), body.index('href="/updates"'))
        self.assertIn("系統更新項目", body)
        self.assertIn('href="/updates"', body)
        self.assertNotIn("<style>", body)
        self.assertNotIn("救護返隊小幫手", body)
        self.assertIn("值班後台", body)
        self.assertIn('href="/admin/sinposmart"', body)
        self.assertIn("救災後台", body)
        self.assertIn('href="/admin/disaster"', body)
        self.assertIn("救護後台", body)
        self.assertIn('href="/admin/ems"', body)
        self.assertNotIn('href="/admin/public-pc"', body)
        self.assertIn("救災救護登打", body)
        self.assertIn('href="/task-entry"', body)
        self.assertIn("車輛損害管理", body)
        self.assertIn(
            'href="https://sinposmart-vehicle-damage-portal.sinpo666.workers.dev"',
            body,
        )
        self.assertIn('target="_blank"', body)
        self.assertIn('rel="noopener noreferrer"', body)
        self.assertNotIn("救護各項設定", body)
        self.assertNotIn("查詢案件", body)
        self.assertIn("portal-card--duty", body)
        self.assertIn("portal-card--disaster", body)
        self.assertIn("portal-card--ems", body)
        self.assertIn("portal-card--entry", body)
        self.assertIn("portal-card--vehicle", body)
        self.assertIn('class="choice-card portal-card portal-card--updates" href="/updates"', body)

    def test_overtime_console_and_admin_share_the_month_handler(self):
        views = app_module.app.view_functions
        self.assertIs(views["console_ot_month"], views["overtime_month"])

    @mock.patch.dict(os.environ, {"TASK_ENTRY_PORT":"8091","REMOTE_UPDATE_ADMIN_TOKEN":"test-admin"})
    def test_console_overtime_is_operation_only(self):
        desk = "http://nas.test:8091"
        admin = "http://nas.test:8080"
        path = "/task-entry/overtime"
        page = self.client.get("/task-entry", base_url=desk).get_data(as_text=True)
        self.assertLess(page.index("救護登打"), page.index('href="/task-entry/overtime"'))
        self.assertNotIn(path, self.client.get("/task-entry", base_url=admin).get_data(as_text=True))
        body = self.client.get(path, base_url=desk).get_data(as_text=True)
        self.assertIn('href="/task-entry"', body)
        for blocked in ('href="/"', 'href="/admin', '後台管理密碼', '重設承辦密碼', '重啟超勤'):
            self.assertNotIn(blocked, body)
        for url in ("/admin/ems", "/admin/sinposmart", "/admin/overtime", "/updates"):
            self.assertEqual(self.client.get(url, base_url=desk).status_code, 403)
        self.assertEqual(self.client.get("/", base_url=desk).location, "/task-entry")
        def post(action, endpoint="access", office=True, **fields):
            return self.client.post((path if office else "/admin/overtime")+"/"+endpoint,
                                    base_url=desk if office else admin, headers={"X-Sinpo-Overtime":"1"},
                                    json=dict(action=action,**fields))
        credentials = dict(username="lead01",admin="test-admin",password="synthetic-overtime")
        self.assertEqual(post("setup",**credentials).status_code,403)
        self.assertEqual(post("setup",office=False,**credentials).status_code,200)
        self.assertFalse(post("status").json["unlocked"])
        self.assertEqual(post("read","month",month="115-12").status_code,403)
        self.assertTrue(post("login",username="lead01",password=credentials["password"]).json["unlocked"])
        self.assertTrue(post("renew").json["unlocked"])
        self.assertEqual(post("read","month",month="115-12").status_code,200)
        self.assertEqual(post("read","team").status_code,200)
        self.assertEqual(post("restartWorker","month",month="115-12").status_code,403)
        self.assertEqual(post("lock").status_code,200)
        self.assertFalse(post("status").json["unlocked"])
        self.assertTrue(post("status",office=False).json["unlocked"])

    def test_nas_updates_page_shows_major_release_items(self):
        response = self.client.get("/updates", headers={"Host": "100.114.126.58:8080"})

        self.assertEqual(response.status_code, 200)
        body = html.unescape(response.data.decode("utf-8"))
        self.assertIn("系統更新項目", body)
        self.assertIn("車輛里程登打", body)
        self.assertIn("加油紀錄登打", body)
        self.assertIn("2026.10.13.1549", body)
        self.assertIn("修正加油總價即時更新", body)
        self.assertIn("修正救災車輛里程事由", body)
        self.assertLess(body.index("2026.10.13.1549"), body.index("2026.10.13.0919"))
        self.assertIn("民力登打", body)
        self.assertLess(body.index(">2026/09</p>"), body.index(">2026/08</p>"))
        self.assertLess(body.index(">2026/08</p>"), body.index(">2026/07</p>"))
        self.assertLess(body.index(">2026/07</p>"), body.index(">2026/06</p>"))
        self.assertIn("grid-template-columns: 1fr;", body)
        self.assertIn("width: 100%;", body)
        self.assertIn("max-width: none;", body)
        self.assertNotIn("grid-template-columns: repeat(2, minmax(0, 1fr));", body)

    def test_nas_updates_separates_duty_history_and_preserves_offline_notes(self):
        with mock.patch.object(app_module, "_duty_updates_cache", {"expires_at": 0, "history": None}, create=True), \
                mock.patch.object(app_module, "_read_text_url", side_effect=urllib.error.URLError("offline")):
            response = self.client.get("/updates?system=duty", headers={"Host": "100.114.126.58:8080"})
        self.assertEqual(response.status_code, 200)
        body = html.unescape(response.get_data(as_text=True))
        self.assertIn('data-history-system="duty"', body)
        self.assertIn("值班台更新歷程", body)
        self.assertIn('data-duty-release-version="2026.10.14.1038"', body)
        self.assertIn("更新日誌改為最新版本置頂", body)
        self.assertLess(body.index("2026.10.14.1038"), body.index("2026.10.13.2240"))
        self.assertLess(body.index("2026.10.13.2240"), body.index("2026.10.13.2039"))
        self.assertLess(body.index("2026.09.24.1818"), body.index("值班勤務表與登打核心"))
        self.assertIn("已保存的更新歷程", body)
        self.assertNotIn("修正加油總價即時更新", body)
        self.assertNotIn("data-release-version=", body)
        rescue_body = self.client.get("/updates?system=ambulance").get_data(as_text=True)
        self.assertIn('data-history-system="ambulance"', rescue_body)
        self.assertIn("修正加油總價即時更新", rescue_body)
        self.assertNotIn("data-duty-release-version=", rescue_body)

    def test_duty_update_history_refreshes_new_release_and_keeps_last_good_cache(self):
        path = Path(__file__).resolve().parents[1] / "WinPython_公務電腦使用包/templates/sinposmart_update_history.json"
        history = json.loads(path.read_text(encoding="utf-8-sig"))
        current = history["releases"][0]["version"]
        future_at = datetime.strptime(current, "%Y.%m.%d.%H%M") + timedelta(minutes=1)
        future = future_at.strftime("%Y.%m.%d.%H%M")
        history["releases"].append({"version": future, "period": future_at.strftime("%Y/%m/%d"), "title": "後續版本功能", "items": ["新增更新項目"]})
        with mock.patch.object(app_module, "_duty_updates_cache", {"expires_at": 0, "history": None}), \
                mock.patch.object(app_module.time, "monotonic", return_value=1) as clock, \
                mock.patch.object(app_module, "_read_text_url", side_effect=[future, json.dumps(history)]) as reader:
            body = self.client.get("/updates?system=duty").get_data(as_text=True)
            self.assertLess(body.index(future), body.index(current))
            self.assertIn("後續版本功能", body)
            self.assertNotIn("已保存的更新歷程", body)
            self.client.get("/updates?system=duty")
            self.assertEqual(reader.call_count, 2)
            clock.return_value = 302
            reader.side_effect = urllib.error.URLError("offline")
            body = self.client.get("/updates?system=duty").get_data(as_text=True)
            self.assertIn("後續版本功能", body)
            self.assertIn("已保存的更新歷程", body)

    def test_duty_update_history_rejects_invalid_or_mismatched_remote_entries(self):
        future = "2026.10.15.0900"
        entry = {"version": future, "period": "2026/10/15", "title": "不可顯示的資料", "items": ["測試項目"]}
        for payload in ("invalid-json", {"releases": [entry, entry]},
                        {"releases": [{**entry, "items": []}]},
                        {"releases": [{**entry, "version": "2026.10.15.0800"}]}):
            with self.subTest(payload=payload), mock.patch.object(
                    app_module, "_duty_updates_cache", {"expires_at": 0, "history": None}), mock.patch.object(
                    app_module, "_read_text_url", side_effect=[future, payload if isinstance(payload, str) else json.dumps(payload)]):
                response = self.client.get("/updates?system=duty")
                self.assertEqual(response.status_code, 200)
                body = response.get_data(as_text=True)
                self.assertIn("2026.10.14.1038", body)
                self.assertIn("已保存的更新歷程", body)
                self.assertNotIn("不可顯示的資料", body)

    def test_duty_update_history_escapes_remote_description_html(self):
        future = "2026.10.15.0900"
        history = {"releases": [{"version": future, "period": "2026/10/15",
                                "title": '<img src=x onerror="alert(1)">', "items": ["<script>alert(1)</script>"]}]}
        with mock.patch.object(app_module, "_duty_updates_cache", {"expires_at": 0, "history": None}), \
                mock.patch.object(app_module, "_read_text_url", side_effect=[future, json.dumps(history)]):
            body = self.client.get("/updates?system=duty").get_data(as_text=True)
        self.assertIn(future, body)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", body)
        self.assertNotIn("<script>alert(1)</script>", body)
        self.assertNotIn("<img src=x", body)

    def test_vehicle_settings_links_are_shown_on_nas_pages(self):
        response = self.client.get("/app", headers={"Host": "100.114.126.58:8080"})
        disaster_response = self.client.get("/app/disaster", headers={"Host": "100.114.126.58:8080"})

        self.assertEqual(response.status_code, 200)
        body = html.unescape(response.data.decode("utf-8"))
        disaster_body = html.unescape(disaster_response.data.decode("utf-8"))
        self.assertIn("SinpoSmart - 救護Worker", body)
        self.assertIn("救護各項設定", body)
        self.assertIn('href="/admin/vehicles"', body)
        self.assertIn("救災各項設定", disaster_body)
        self.assertIn('href="/admin/disaster-vehicles"', disaster_body)

    def test_nas_task_headers_keep_back_link_before_vehicle_settings(self):
        headers = {"Host": "100.114.126.58:8080"}
        ems_body = html.unescape(self.client.get("/app", headers=headers).data.decode("utf-8"))
        disaster_body = html.unescape(
            self.client.get("/app/disaster", headers=headers).data.decode("utf-8")
        )

        self.assertLess(ems_body.index("返回上一頁"), ems_body.index("救護各項設定"))
        self.assertLess(disaster_body.index("返回上一頁"), disaster_body.index("救災各項設定"))

    def test_local_task_forms_show_back_navigation_and_vehicle_settings(self):
        headers = {"Host": "127.0.0.1:8090"}
        entry_body = html.unescape(self.client.get("/task-entry", headers=headers).data.decode("utf-8"))
        ems_body = html.unescape(self.client.get("/app", headers=headers).data.decode("utf-8"))
        disaster_body = html.unescape(
            self.client.get("/app/disaster", headers=headers).data.decode("utf-8")
        )

        self.assertNotIn("返回首頁", entry_body)
        for body in (ems_body, disaster_body):
            self.assertIn('href="/task-entry">返回上一頁</a>', body)
        self.assertIn("救護各項設定", ems_body)
        self.assertIn('href="/admin/vehicles"', ems_body)
        self.assertIn("救災各項設定", disaster_body)
        self.assertIn('href="/admin/disaster-vehicles"', disaster_body)

    def test_local_vehicle_settings_routes_are_available_for_synced_edits(self):
        for path in ("/admin/vehicles", "/admin/disaster-vehicles"):
            with self.subTest(path=path):
                self.assertEqual(200, self.client.get(path).status_code)
                self.assertEqual(400, self.client.post(path, data={}).status_code)

    def test_worker_vehicle_settings_api_requires_token_and_returns_both_services(self):
        os.environ["WORKER_TOKEN"] = "test-token"
        forbidden = self.client.get("/worker/vehicle-settings")
        response = self.client.get(
            "/worker/vehicle-settings",
            headers={"X-Worker-Token": "test-token"},
        )

        self.assertEqual(403, forbidden.status_code)
        self.assertEqual(200, response.status_code)
        payload = response.get_json()
        self.assertTrue(payload["ok"])
        self.assertNotIn("新坡91", [item["label"] for item in payload["ems_vehicles"]])
        self.assertIn("新坡92", [item["label"] for item in payload["ems_vehicles"]])
        self.assertIn("新坡11", [item["label"] for item in payload["disaster_vehicles"]])
        self.assertIn("現場待命", payload["disaster_action_packages"])
        self.assertRegex(payload["revision"], r"^[0-9a-f]{64}$")

    def test_worker_vehicle_settings_update_requires_matching_revision(self):
        os.environ["WORKER_TOKEN"] = "test-token"
        headers = {"X-Worker-Token": "test-token"}
        current = self.client.get("/worker/vehicle-settings", headers=headers).get_json()

        updated = self.client.post(
            "/worker/vehicle-settings",
            headers=headers,
            json={
                "operation": "save_ems_vehicle",
                "label": "新坡96",
                "ppe_name": "BPE-5960",
                "revision": current["revision"],
            },
        )
        stale = self.client.post(
            "/worker/vehicle-settings",
            headers=headers,
            json={
                "operation": "save_ems_vehicle",
                "label": "新坡97",
                "ppe_name": "BPE-5970",
                "revision": current["revision"],
            },
        )

        self.assertEqual(200, updated.status_code)
        updated_payload = updated.get_json()
        self.assertIn("新坡96", [item["label"] for item in updated_payload["ems_vehicles"]])
        self.assertNotEqual(current["revision"], updated_payload["revision"])
        self.assertEqual(409, stale.status_code)
        self.assertEqual("revision_conflict", stale.get_json()["error"])

    @staticmethod
    def _disaster_title_snapshot():
        return {"schema_version": 1, "source": "official_duty_staff", "target_date": "2026-10-18",
                "complete": True, "members": [{"actor_no": "01", "name": "甲", "title": "分隊長"},
                                               {"actor_no": "02", "name": "乙", "title": "隊員"}]}

    @staticmethod
    def _disaster_title_case(case_date="2026/10/18"):
        return {"case_id": "disaster-personnel-titles", "case_date": case_date, "case_time": "1200",
                "return_time": "1300", "address": "測試地點", "personnel": ["甲", "乙", "未知"],
                "commander": "乙", "summary_type": "火災",
                "vehicle_entries": [{"vehicle": "新坡11", "driver": "甲"}]}

    def test_vehicle_settings_carries_official_titles_without_editable_revision_changes(self):
        snapshot = self._disaster_title_snapshot()
        settings = app_module.vehicle_settings_snapshot()
        os.environ["WORKER_TOKEN"] = "test-token"
        with mock.patch.object(app_module, "read_personnel_title_snapshot", return_value=snapshot, create=True) as read:
            response = self.client.get("/worker/vehicle-settings", headers={"X-Worker-Token": "test-token"})
            self.assertEqual(200, response.status_code)
            payload = response.get_json()
        self.assertEqual(snapshot, payload.get("disaster_personnel_titles"))
        read.assert_called_once_with(app_module.artifacts_dir, target_date=app_module.sinposmart_fire_day_for())
        self.assertNotIn("disaster_personnel_titles", app_module.vehicle_settings_snapshot())
        normalized = app_module.normalize_remote_vehicle_settings(payload)
        self.assertEqual(snapshot, normalized["disaster_personnel_titles"])
        self.assertEqual(app_module.vehicle_settings_revision(settings), app_module.vehicle_settings_revision(normalized))
        with mock.patch.object(app_module, "read_personnel_title_snapshot", side_effect=AssertionError("no local title read"), create=True):
            app_module.cache_nas_vehicle_settings(normalized)
        self.assertEqual(snapshot, app_module.cached_nas_vehicle_settings()["disaster_personnel_titles"])

    def test_remote_vehicle_settings_missing_or_invalid_titles_keeps_legacy_compatibility(self):
        payload = app_module.vehicle_settings_snapshot()
        for extra in ({}, {"disaster_personnel_titles": {"complete": False}}, {"disaster_personnel_titles": None}):
            with self.subTest(extra=extra):
                normalized = app_module.normalize_remote_vehicle_settings({**payload, **extra})
                self.assertIsNotNone(normalized)
                self.assertEqual({}, normalized.get("disaster_personnel_titles"))

    def test_disaster_nas_render_titles_only_personnel_packages_and_filters_rank_packages(self):
        packages = ["分隊長", "小隊長", "隊員", "現場待命", "小隊長協助現場"]
        app_module.save_disaster_action_packages(packages, Path(self.tmp.name))
        self.import_case_for_form(self._disaster_title_case())
        self.client.set_cookie(app_module.SELECTED_CASE_PENDING_COOKIE, "1", domain="100.114.126.58")
        with mock.patch.object(app_module, "read_personnel_title_snapshot", return_value=self._disaster_title_snapshot(), create=True):
            body = html.unescape(self.client.get("/app/disaster", headers={"Host": "100.114.126.58:8080"}).get_data(as_text=True))
        self.assertIn('data-action-text="分隊長 甲" data-current-personnel-package="甲">分隊長 甲</button>', body)
        self.assertIn('data-action-text="隊員 乙" data-current-personnel-package="乙">隊員 乙</button>', body)
        self.assertIn('data-action-text="未知" data-current-personnel-package="未知">未知</button>', body)
        for rank in ("分隊長", "小隊長", "隊員"):
            self.assertNotIn(f'data-action-text="{rank}"', body)
        self.assertIn('data-action-text="小隊長協助現場"', body)
        self.assertIn('name="personnel" value="甲,乙,未知"', body)
        self.assertIn('<option value="甲" selected>甲</option>', body)
        self.assertIn('<option value="乙" selected>乙</option>', body)
        self.assertNotIn('<option value="分隊長 甲"', body)
        self.assertEqual(packages, app_module.load_disaster_action_packages(Path(self.tmp.name)))

    def test_disaster_local_render_uses_synced_titles_and_only_existing_settings_fetch(self):
        with mock.patch.object(app_module, "read_personnel_title_snapshot", return_value=self._disaster_title_snapshot(), create=True):
            remote = app_module.normalize_remote_vehicle_settings(app_module.vehicle_settings_api_payload())
        self.import_case_for_form(self._disaster_title_case())
        with mock.patch.object(app_module, "fetch_nas_vehicle_settings", return_value=remote) as fetch, mock.patch.object(
            app_module, "read_personnel_title_snapshot", side_effect=AssertionError("local must use NAS payload"), create=True
        ):
            body = html.unescape(self.client.get("/app/disaster").get_data(as_text=True))
        fetch.assert_called_once()
        self.assertIn('data-action-text="分隊長 甲"', body)

    def test_disaster_titles_date_mismatch_and_unavailable_snapshot_fall_back_to_names(self):
        for snapshot in (self._disaster_title_snapshot(), {}):
            with self.subTest(snapshot=bool(snapshot)):
                self.import_case_for_form(self._disaster_title_case("2026/10/17"))
                self.client.set_cookie(app_module.SELECTED_CASE_PENDING_COOKIE, "1", domain="100.114.126.58")
                with mock.patch.object(app_module, "read_personnel_title_snapshot", return_value=snapshot, create=True):
                    body = html.unescape(self.client.get("/app/disaster", headers={"Host": "100.114.126.58:8080"}).get_data(as_text=True))
                self.assertIn('data-action-text="甲" data-current-personnel-package="甲">甲</button>', body)
                self.assertNotIn('data-action-text="分隊長 甲"', body)

    def test_disaster_validation_and_folder_error_renders_keep_personnel_titles(self):
        data = MultiDict([("case_id", "disaster-title-error"), ("case_date", "2026/10/18"), ("case_time", "1200"),
                          ("return_time", "1300"), ("case_address", "測試地點"), ("summary_type", "火災"),
                          ("case_reason", "一般(集合)住宅"), ("personnel", "甲,乙,未知"), ("commander", "乙"),
                          ("recorder_category", "轄內A3"), ("vehicle", "新坡11"), ("driver", "甲"),
                          ("vehicle_return_time", "1300"), ("mileage", "100")])
        for folder_error in (False, True):
            with self.subTest(folder_error=folder_error), mock.patch.object(
                app_module, "read_personnel_title_snapshot", return_value=self._disaster_title_snapshot(), create=True
            ), mock.patch.object(app_module, "ensure_disaster_media_folders", side_effect=OSError("synthetic folder unavailable")):
                if folder_error:
                    data["action_note"] = "現場待命"
                response = self.client.post("/tasks/disaster", data=data, headers={"Host": "100.114.126.58:8080"})
                self.assertEqual(400, response.status_code)
                self.assertIn('data-action-text="分隊長 甲"', html.unescape(response.get_data(as_text=True)))

    def test_disaster_dynamic_personnel_buttons_keep_titles_and_original_values(self):
        if not shutil.which("node"):
            self.skipTest("Node.js required for disaster personnel title behavior tests")
        template = Path(__file__).resolve().parents[1] / "WinPython_公務電腦使用包" / "templates" / "disaster_task.html"
        source = template.read_text(encoding="utf-8")
        append = re.search(r"(?ms)^  function appendActionText\(text\)\{.*?^  \}", source)
        buttons = re.search(r"(?ms)^  function updateCurrentPackageButtons\(.*?(?=^  function escapeHtml\()", source)
        self.assertIsNotNone(append)
        self.assertIsNotNone(buttons)
        script = r"""
const input = JSON.parse(require('fs').readFileSync(0, 'utf8')), noop = () => {};
function container() {return {children: [], replaceChildren() {this.children = [];}, appendChild(button) {this.children.push(button);}};}
const currentVehiclePackages = {}, currentPersonnelPackages = {};
const currentVehicleButtons = container(), currentPersonnelButtons = container();
const personnel = {value: '甲,乙,未知,constructor'}, note = {value: ''};
const form = {elements: {personnel}, querySelectorAll: () => [{value: '新坡11'}]};
const document = {getElementById: () => note, createElement: () => ({dataset: {}, handlers: {},
  addEventListener(type, fn) {this.handlers[type] = fn;}})};
const context = {form, document, currentVehiclePackages, currentPersonnelPackages, currentVehicleButtons,
  currentPersonnelButtons, personnelTitles: {甲: '分隊長', 乙: '隊員'}, updatePreview: noop, updateRequiredHints: noop};
require('vm').runInNewContext(input.source, context);
context.updateCurrentPackages();
const initial = currentPersonnelButtons.children.map(button => ({label: button.textContent, action: button.dataset.actionText,
  person: button.dataset.currentPersonnelPackage}));
currentPersonnelButtons.children[0].handlers.click();
personnel.value = '乙,未知,constructor';
context.updateCurrentPackages();
currentPersonnelButtons.children[0].handlers.click();
process.stdout.write(JSON.stringify({initial, note: note.value, personnel: personnel.value,
  dynamic: currentPersonnelButtons.children.map(button => button.textContent), vehicle: currentVehicleButtons.children[0].textContent}));
"""
        result = subprocess.run([shutil.which("node"), "-e", script], input=json.dumps({"source": append.group(0) + "\n" + buttons.group(0)}),
                                text=True, encoding="utf-8", capture_output=True, timeout=10)
        self.assertEqual(0, result.returncode, result.stderr)
        state = json.loads(result.stdout)
        self.assertEqual([{"label": "分隊長 甲", "action": "分隊長 甲", "person": "甲"},
                          {"label": "隊員 乙", "action": "隊員 乙", "person": "乙"},
                          {"label": "未知", "action": "未知", "person": "未知"},
                          {"label": "constructor", "action": "constructor", "person": "constructor"}], state["initial"])
        self.assertEqual("分隊長 甲，隊員 乙", state["note"])
        self.assertEqual(["隊員 乙", "未知", "constructor"], state["dynamic"])
        self.assertEqual("乙,未知,constructor", state["personnel"])
        self.assertEqual("新坡11", state["vehicle"])

    def test_local_vehicle_setting_edit_writes_to_nas_and_keeps_nas_snapshot(self):
        os.environ["WORKER_SERVER_URL"] = "http://nas.test:8080"
        os.environ["WORKER_TOKEN"] = "test-token"
        remote_settings = {
            "ems_vehicles": [{"label": "NAS救護91", "ppe_name": "NAS-EMS", "vehicle_type": "內建"}],
            "disaster_vehicles": [
                {"label": "NAS救災11", "ppe_name": "NAS-FIRE", "recorder_code": "NAS11", "vehicle_type": "內建"}
            ],
            "disaster_action_packages": ["NAS 現場待命"],
        }
        remote_settings["revision"] = app_module.vehicle_settings_revision(remote_settings)
        remote_payload = {"ok": True, **remote_settings}
        fake_response = mock.MagicMock()
        fake_response.__enter__.return_value.read.return_value = json.dumps(remote_payload).encode("utf-8")

        with mock.patch.object(app_module._NAS_API_OPENER, "open", return_value=fake_response) as urlopen:
            response = self.client.post(
                "/admin/vehicles",
                headers={"Host": "127.0.0.1:8090"},
                data={
                    "label": "NAS救護91",
                    "ppe_name": "NAS-EMS",
                    "settings_revision": remote_settings["revision"],
                },
            )

        self.assertEqual(200, response.status_code)
        post_request = next(call.args[0] for call in urlopen.call_args_list if call.args[0].method == "POST")
        self.assertEqual("http://nas.test:8080/worker/vehicle-settings", post_request.full_url)
        self.assertEqual("test-token", post_request.get_header("X-worker-token"))
        self.assertEqual(
            {
                "operation": "save_ems_vehicle",
                "label": "NAS救護91",
                "ppe_name": "NAS-EMS",
                "vehicle_type": "自訂",
                "revision": remote_settings["revision"],
            },
            json.loads(post_request.data.decode("utf-8")),
        )
        self.assertIn("NAS 即時設定", html.unescape(response.data.decode("utf-8")))
        self.assertFalse(app_module.pending_vehicle_settings_commands_path().exists())

    def test_local_vehicle_setting_offline_change_waits_then_syncs_without_overwrite(self):
        os.environ["WORKER_SERVER_URL"] = "http://nas.test:8080"
        os.environ["WORKER_TOKEN"] = "test-token"
        initial_settings = {
            "ems_vehicles": [{"label": "NAS救護91", "ppe_name": "NAS-EMS", "vehicle_type": "內建"}],
            "disaster_vehicles": [
                {"label": "NAS救災11", "ppe_name": "NAS-FIRE", "recorder_code": "NAS11", "vehicle_type": "內建"}
            ],
            "disaster_action_packages": ["NAS 現場待命"],
        }
        initial_settings["revision"] = app_module.vehicle_settings_revision(initial_settings)
        app_module.cache_nas_vehicle_settings(initial_settings)

        with mock.patch.object(
            app_module._NAS_API_OPENER,
            "open",
            side_effect=urllib.error.URLError("offline"),
        ):
            queued = self.client.post(
                "/admin/vehicles",
                headers={"Host": "127.0.0.1:8090"},
                data={
                    "label": "NAS救護92",
                    "ppe_name": "NAS-EMS-2",
                    "settings_revision": initial_settings["revision"],
                },
            )

        pending = app_module.read_pending_vehicle_settings_commands()
        expected_settings = app_module.apply_pending_vehicle_settings_command(initial_settings, pending[0])
        get_response = mock.MagicMock()
        get_response.__enter__.return_value.read.return_value = json.dumps({"ok": True, **initial_settings}).encode("utf-8")
        post_response = mock.MagicMock()
        post_response.__enter__.return_value.read.return_value = json.dumps({"ok": True, **expected_settings}).encode("utf-8")
        roster_response = mock.MagicMock()
        roster_response.__enter__.return_value.read.return_value = json.dumps(
            {"ok": True, "status": "civilpower_roster_failed", "members": []}
        ).encode("utf-8")
        with mock.patch.object(
            app_module._NAS_API_OPENER,
            "open",
            side_effect=[get_response, post_response, roster_response],
        ) as urlopen:
            recovered = self.client.get("/admin/vehicles", headers={"Host": "127.0.0.1:8090"})

        self.assertEqual(200, queued.status_code)
        self.assertIn("設定已暫存", html.unescape(queued.data.decode("utf-8")))
        self.assertEqual("pending", pending[0]["state"])
        self.assertEqual(200, recovered.status_code)
        self.assertIn("已同步 1 筆公務電腦暫存設定到 NAS", html.unescape(recovered.data.decode("utf-8")))
        self.assertEqual([], app_module.read_pending_vehicle_settings_commands())
        post_request = next(call.args[0] for call in urlopen.call_args_list if call.args[0].method == "POST")
        self.assertEqual(initial_settings["revision"], json.loads(post_request.data.decode("utf-8"))["revision"])

    def test_disaster_task_defaults_to_newpo_11_and_15_and_uses_nas_action_packages(self):
        self.import_case_for_form(
            {
                "case_id": "FIRE-DEFAULTS",
                "case_date": "2026/07/24",
                "case_time": "1437",
                "address": "桃園市觀音區廣大路102號",
                "personnel": ["甲", "乙"],
                "summary_type": "火災",
            }
        )
        app_module.save_disaster_action_packages(["先鋒搶救", "現場待命"], Path(self.tmp.name))

        response = self.client.get("/app/disaster")
        body = html.unescape(response.data.decode("utf-8"))

        self.assertIn('option value="新坡11" selected', body)
        self.assertIn('option value="新坡15" selected', body)
        self.assertIn('data-action-text="先鋒搶救"', body)
        self.assertIn('name="firecam_person" value="甲"', body)

    def test_disaster_task_offers_current_vehicles_and_personnel_as_separate_packages(self):
        self.import_case_for_form(
            {
                "case_id": "FIRE-CURRENT-ASSIGNMENTS",
                "case_date": "2026/07/24",
                "case_time": "1437",
                "address": "桃園市觀音區廣大路102號",
                "personnel": ["曾彥綸", "王治任"],
                "summary_type": "火災",
                "vehicle_entries": [
                    {"vehicle": "新坡11", "driver": "曾彥綸"},
                    {"vehicle": "新坡15", "driver": "王治任"},
                ],
            }
        )

        response = self.client.get("/app/disaster")
        body = html.unescape(response.data.decode("utf-8"))

        self.assertIn('id="current-vehicle-packages"', body)
        self.assertIn('data-current-vehicle-package="新坡11"', body)
        self.assertIn('data-current-vehicle-package="新坡15"', body)
        self.assertIn('id="current-personnel-packages"', body)
        self.assertIn('data-current-personnel-package="曾彥綸"', body)
        self.assertIn('data-current-personnel-package="王治任"', body)
        self.assertNotIn('data-current-assignment-package=', body)

    def test_disaster_task_renders_compact_horizontal_firecam_selector(self):
        self.import_case_for_form(
            {
                "case_id": "FIRE-FIRECAM-SELECTOR",
                "case_date": "2026/07/24",
                "case_time": "1437",
                "address": "桃園市觀音區廣大路102號",
                "personnel": ["曾彥綸", "王治任"],
                "summary_type": "火災",
            }
        )

        response = self.client.get("/app/disaster")
        body = html.unescape(response.data.decode("utf-8"))
        workspace_css_response = self.client.get("/static/sinposmart-workspace.css")
        workspace_css = workspace_css_response.data.decode("utf-8")
        workspace_css_response.close()

        self.assertIn('<div class="full firecam-selector">', body)
        self.assertNotIn('<fieldset class="full firecam-selector">', body)
        self.assertIn('.firecam-selector .check-grid { gap: 8px; margin: 0; }', body)
        self.assertIn('#disaster-form .firecam-selector .check-item input { width: 18px;', body)
        self.assertIn('.firecam-selector .check-item span { display: inline; white-space: nowrap; }', body)
        self.assertIn('<span class="field-section-label firecam-selector-title">Firecam（可複選）</span>', body)
        self.assertIn(".workspace-page .field-section-label {", workspace_css)
        self.assertNotIn('.firecam-selector-title { font-size:', body)
        self.assertIn('.firecam-selector .check-item:has(input:checked)', body)
        self.assertNotIn('.firecam-selector .check-item:has(input:checked) { border-color: var(--accent); background: var(--accent-soft); color: #8f4436; }', body)
        self.assertIn('data-folder-recorder-group', body)
        self.assertIn('data-folder-firecam-group', body)

    def test_disaster_task_shows_last_mileage_for_each_selected_vehicle(self):
        task = AmbulanceReturnRequest(
            task_id="disaster-last-mileage",
            created_at=datetime.now(),
            raw_text="",
            service_type="disaster",
            case_id="FIRE-LAST-MILEAGE",
            case_date="20260724",
            case_time="1437",
            return_time="1522",
            case_address="桃園市觀音區廣大路102號",
            vehicle_entries=[
                {"vehicle": "新坡11", "driver": "甲", "mileage": "12345", "return_time": "1522"}
            ],
        )
        self.create_saved_mileage_reference(task)
        self.import_case_for_form(
            {
                "case_id": "FIRE-NEXT-MILEAGE",
                "case_date": "2026/07/24",
                "case_time": "1600",
                "address": "桃園市觀音區",
                "personnel": ["甲", "乙"],
                "summary_type": "火災",
            }
        )

        response = self.client.get("/app/disaster")

        self.assertEqual(response.status_code, 200)
        body = html.unescape(response.data.decode("utf-8"))
        compact_body = body.replace(" ", "")
        self.assertIn("上次該車輛登打的里程", body)
        self.assertIn('data-last-mileage-for="vehicle"', body)
        self.assertIn('type="button" data-read-mileage="vehicle" disabled>讀取目前里程</button>', body)
        self.assertIn("#disaster-form .field-visual .mileage-hint { margin-top: 8px; min-height: 42px; }", body)
        self.assertNotIn("mileage-hint-panel", body)
        self.assertIn("border: 1px solid var(--line);", body)
        self.assertIn("min-height: 46px;", body)
        self.assertIn(
            json.dumps({"新坡11": "12345"}, ensure_ascii=True, separators=(",", ":")),
            compact_body,
        )

    def test_entry_forms_block_mileage_changes_outside_previous_300km_range(self):
        self.import_case_for_form(
            {
                "case_id": "EMS-MILEAGE-GUARD",
                "case_date": "2026/08/22",
                "case_time": "0900",
                "address": "桃園市觀音區",
                "personnel": ["甲"],
                "summary_type": "緊急救護",
            }
        )
        ems_body = html.unescape(self.client.get("/app").data.decode("utf-8"))
        self.import_case_for_form(
            {
                "case_id": "DISASTER-MILEAGE-GUARD",
                "case_date": "2026/08/22",
                "case_time": "0900",
                "address": "桃園市觀音區",
                "personnel": ["甲"],
                "summary_type": "火災",
            }
        )
        disaster_body = html.unescape(self.client.get("/app/disaster").data.decode("utf-8"))

        for body in (ems_body, disaster_body):
            self.assertIn("const maxVehicleMileageChangeKm = 300;", body)
            self.assertIn("function mileageChangeErrors", body)
            self.assertIn("不能小於上次登打的里程", body)
            self.assertIn("與上次登打相差不可超過", body)
            self.assertNotIn("可輸入", body)

    def test_disaster_case_import_derives_address_from_selected_case_description(self):
        self.import_case_for_form(
            {
                "case_id": "FIRE-ADDRESS",
                "case_date": "2026/07/24",
                "case_time": "1437",
                "address": "",
                "description": "119案件\n地點：桃園市觀音區廣大路102號",
                "personnel": ["甲"],
                "summary_type": "火災",
            }
        )

        response = self.client.get("/app/disaster")
        body = html.unescape(response.data.decode("utf-8"))

        self.assertIn('name="case_address" value="桃園市觀音區廣大路102號"', body)

    def test_local_task_pages_fetch_vehicle_settings_from_nas_each_time(self):
        os.environ["WORKER_SERVER_URL"] = "http://nas.test:8080"
        os.environ["WORKER_TOKEN"] = "test-token"
        remote_payload = {
            "ok": True,
            "ems_vehicles": [{"label": "NAS救護91", "ppe_name": "NAS-EMS"}],
            "disaster_vehicles": [
                {"label": "NAS救災11", "ppe_name": "NAS-FIRE", "recorder_code": "NAS11"}
            ],
            "disaster_action_packages": ["NAS 現場待命"],
        }
        fake_response = mock.MagicMock()
        fake_response.__enter__.return_value.read.return_value = json.dumps(remote_payload).encode("utf-8")

        self.import_case_for_form(
            {
                "case_id": "remote-ems-settings",
                "case_date": "2026/07/22",
                "case_time": "1207",
                "address": "桃園市觀音區",
                "personnel": ["甲"],
            }
        )
        with mock.patch.object(app_module._NAS_API_OPENER, "open", return_value=fake_response) as urlopen:
            ems_body = html.unescape(self.client.get("/app").data.decode("utf-8"))
            self.import_case_for_form(
                {
                    "case_id": "remote-disaster-settings",
                    "case_date": "2026/07/22",
                    "case_time": "1207",
                    "address": "桃園市觀音區",
                    "personnel": ["甲"],
                }
            )
            disaster_body = html.unescape(self.client.get("/app/disaster").data.decode("utf-8"))

        self.assertIn('<option value="NAS救護91">NAS救護91 | NAS-EMS</option>', ems_body)
        self.assertIn('<option value="NAS救災11">NAS救災11 | NAS-FIRE</option>', disaster_body)
        requests = [call.args[0] for call in urlopen.call_args_list]
        vehicle_settings_requests = [
            request_object
            for request_object in requests
            if request_object.full_url == "http://nas.test:8080/worker/vehicle-settings"
        ]
        roster_requests = [
            request_object
            for request_object in requests
            if request_object.full_url == "http://nas.test:8080/worker/civilpower-roster"
        ]
        self.assertEqual(2, len(vehicle_settings_requests))
        self.assertEqual(1, len(roster_requests))
        for request_object in requests:
            self.assertEqual("test-token", request_object.get_header("X-worker-token"))

    def test_app_page_includes_consumable_package_shortcuts(self):
        self.import_case_for_form(
            {
                "case_id": "case-consumable-package",
                "address": "\u6843\u5712\u5e02\u89c0\u97f3\u5340",
                "case_time_hhmm": "0905",
            }
        )
        response = self.client.get("/app")

        self.assertEqual(response.status_code, 200)
        body = html.unescape(response.data.decode("utf-8"))
        for package_key, label in [
            ("glucose", "血糖套餐"),
            ("iv", "IV套餐"),
            ("io", "IO套餐"),
            ("ecg", "心電圖套餐"),
            ("ohca", "OHCA套餐"),
            ("gauze", "4吋紗布"),
            ("disposable_bed_sheet", "拋棄床單"),
        ]:
            self.assertIn(f'data-consumable-package="{package_key}"', body)
            self.assertIn(f">{label}</button>", body)
        for consumable_name in [
            "桃-血糖試紙(片)",
            "桃-安全型採血針(支)",
            "桃-酒精棉片(片)",
            "桃-20號防回血IC針(支)",
            "桃-免針型輸液套(組)",
            "桃-透明敷料op site(片)",
            "桃-注射用-生理食鹽水500ml(包)",
            "桃-45mm拋棄式骨內血管穿刺針具(組)",
            "桃-10ml預充式導管沖洗器(支)",
            "桃-心電圖電極貼片(片)",
            "桃-拋棄式CPR回饋貼片(組)",
            "桃-成人甦醒球(組)",
            "桃-連接管-長管(條)",
            "桃-非充氣聲門上呼吸道-4號(組)",
            "桃-細菌過濾器(組)",
            "桃-4吋紗布塊(包)",
            "桃-擔架床用可丟棄式床單(件)",
        ]:
            self.assertIn(consumable_name, body)
        self.assertIn('<span class="package-group-label">套餐帶入</span>', body)
        self.assertIn('class="add-consumable-button" id="add-consumable">＋ 新增耗材</button>', body)
        self.assertIn(".consumable-row.is-package-consumable", body)
        self.assertIn('id="consumable-package-reminder"', body)
        self.assertIn('packageReminder.textContent = loadedLabels.length ? `已帶入：${loadedLabels.join("、")}` : "";', body)
        self.assertIn("const baselineConsumablesLoaded =", body)
        self.assertIn('removals: ["桃-可拋棄式耳溫槍耳套-福爾TD-1118(個)"]', body)
        self.assertIn('disinfectionItems: ["血糖機"]', body)
        self.assertIn('disinfectionItems: ["固定式氧氣組", "自動給氧機", "心臟電擊去顫器", "自動心肺復甦機"]', body)
        self.assertIn('const packageConsumableRemovals = new Map();', body)
        self.assertIn('const autoCheckedDisinfectionItems = new Map();', body)
        self.assertIn("function removeConsumableRowsByName(name)", body)
        self.assertIn("請確認針號", body)
        self.assertIn("請確認輸液", body)
        self.assertNotIn("請確認針長", body)
        self.assertIn("請確認尺寸", body)
        self.assertNotIn(">紗布套餐</button>", body)
        self.assertIn(">4吋紗布</button>", body)
        self.assertIn(">拋棄床單</button>", body)
        iv_section = body[body.index("iv: {") : body.index("io: {")]
        io_section = body[body.index("io: {") : body.index("ecg: {")]
        self.assertIn('"桃-注射用-生理食鹽水500ml(包)": "請確認輸液"', iv_section)
        self.assertNotIn('"桃-注射用-生理食鹽水500ml(包)": "請確認輸液"', io_section)

    def test_app_page_hides_two_vehicle_fields_until_eligible_case_is_imported(self):
        response = self.client.get("/app")

        self.assertEqual(response.status_code, 200)
        body = html.unescape(response.data.decode("utf-8"))
        self.assertNotIn('name="two_vehicle"', body)
        self.assertNotIn('id="second-vehicle-section"', body)

    def test_ems_field_titles_share_the_same_label_size(self):
        response = self.client.get("/app")

        self.assertEqual(response.status_code, 200)
        body = html.unescape(response.data.decode("utf-8"))
        self.assertIn(
            ".workspace-page--ems-task #task-form .field-label-title,\n    .workspace-page--ems-task #task-form .patient-count-option > span { font-size: var(--workspace-type-label); line-height: 1.4; }",
            body,
        )

    def test_imported_ambulance_case_with_four_personnel_shows_two_vehicle_fields(self):
        self.import_case_for_form(
            {
                "case_id": "case-two-vehicle",
                "category": "\u7dca\u6025\u6551\u8b77-\u6025\u75c5",
                "address": "\u6843\u5712\u5e02\u89c0\u97f3\u5340",
                "case_time_hhmm": "0911",
                "personnel": ["\u7532", "\u4e59", "\u4e19", "\u4e01"],
            }
        )

        response = self.client.get("/app")

        self.assertEqual(response.status_code, 200)
        body = html.unescape(response.data.decode("utf-8"))
        self.assertIn('name="two_vehicle"', body)
        self.assertIn('class="site-card two-vehicle-option-card" data-site-card="two-vehicle-option"', body)
        lookup_position = body.index('<section class="panel lookup">')
        option_position = body.index('data-site-card="two-vehicle-option"')
        work_record_position = body.index('data-site-card="work-record"')
        self.assertLess(lookup_position, option_position)
        self.assertLess(option_position, work_record_position)
        option_section = body[option_position:work_record_position]
        self.assertIn('name="two_vehicle"', option_section)
        self.assertIn('.site-card-heading { display: flex; align-items: baseline; gap: 10px; margin-bottom: 12px; }', body)
        self.assertIn('.vehicle-card-label { display: none; color: var(--running); }', body)
        self.assertIn('.workspace-page #task-form.two-vehicle-enabled .vehicle-card-label { display: inline-flex; }', body)
        self.assertIn('<h2>將建立的 NAS 資料夾名稱</h2>', body)
        self.assertIn("\u5169\u8eca\u540c\u6642\u767b\u6253", body)
        self.assertIn("\u6b64\u52fe\u9078\u70ba\u5169\u8eca\u540c\u6642\u767b\u6253\uff0c\u82e5\u9700\u5206\u958b\u767b\u6253\u5247\u4e0d\u7528\u52fe\u9078", body)
        self.assertNotIn("2\u8eca\u51fa\u52e4", body)
        self.assertEqual(5, body.count('<span class="vehicle-card-label vehicle-card-label--1">1\u8eca</span>'))
        self.assertEqual(4, body.count('<span class="vehicle-card-label vehicle-card-label--2">2\u8eca</span>'))
        self.assertLess(body.index('<span class="vehicle-card-label vehicle-card-label--1">1\u8eca</span>'), body.index('<h2>案件資料</h2>'))
        primary_field_order = [
            'name="case_time"',
            'name="return_time"',
            'name="vehicle"',
            'name="driver"',
            'name="case_reason"',
            'name="patient_summary"',
            'name="refusal_summary"',
            'name="mileage"',
        ]
        primary_field_positions = [body.index(field) for field in primary_field_order]
        self.assertEqual(primary_field_positions, sorted(primary_field_positions))
        self.assertIn("送醫人數", body)
        self.assertIn("拒送人數", body)
        self.assertEqual(2, body.count('data-patient-count="male"'))
        self.assertEqual(2, body.count('data-patient-count="female"'))
        self.assertEqual(2, body.count('data-refusal-count="male"'))
        self.assertEqual(2, body.count('data-refusal-count="female"'))
        self.assertEqual(8, body.count('class="patient-count-select"'))
        self.assertEqual(8, body.count('<span class="patient-count-unit" aria-hidden="true">人</span>'))
        self.assertIn(
            ".workspace-page--ems-task #task-form .patient-summary-field { min-width: 0; margin: 0 0 11px; color: var(--ink); font-size: var(--workspace-type-label); font-weight: 700; }",
            body,
        )
        self.assertIn(
            ".workspace-page--ems-task #task-form .patient-count-option { display: flex; align-items: center; gap: 6px; min-width: 0; color: var(--ink); font-size: var(--workspace-type-label); font-weight: 700; line-height: 1.4; }",
            body,
        )
        self.assertIn(
            ".workspace-page--ems-task #task-form label[data-field-name='mileage'] { font-size: var(--workspace-type-label); }",
            body,
        )
        self.assertIn("#task-form .patient-count-select select { width: 100%; margin-top: 0; padding-right: 42px; }", body)
        self.assertIn(".mileage-grid > .mileage-row { display: block; margin: 0; }", body)
        for count in range(6):
            self.assertIn(f'value="{count}"', body)
        self.assertIn('id="case-time-2-display"', body)
        self.assertNotIn('data-field-name="case_reason_2_display"', body)
        self.assertNotIn('id="case-reason-2-display"', body)
        second_field_order = [
            'id="case-time-2-display"',
            'name="return_time_2"',
            'name="vehicle_2"',
            'name="driver_2"',
            'name="patient_summary_2"',
            'name="refusal_summary_2"',
            'name="mileage_2"',
        ]
        second_field_positions = [body.index(field) for field in second_field_order]
        self.assertEqual(second_field_positions, sorted(second_field_positions))
        self.assertIn('name="vehicle_2"', body)
        self.assertIn('name="driver_2"', body)
        self.assertIn('name="return_time_2"', body)
        self.assertIn('name="mileage_2"', body)
        self.assertIn('name="patient_summary_2"', body)
        self.assertIn('name="refusal_summary_2"', body)
        self.assertIn('name="consumables_2"', body)
        self.assertIn('name="disinfection_items_2"', body)
        self.assertIn('data-consumable-target="1"', body)
        self.assertIn('data-consumable-target="2"', body)
        for package_key in ("glucose", "iv", "io", "ecg", "ohca", "gauze", "disposable_bed_sheet"):
            self.assertIn(f'data-consumable-package="{package_key}" data-consumable-target="2"', body)

    def test_imported_salvaged_body_case_is_treated_as_ambulance_drowning(self):
        self.import_case_for_form(
            {
                "case_id": "case-salvaged-body",
                "category": "其他-打撈浮屍",
                "reason": "溺水",
                "address": "桃園市觀音區",
                "case_time_hhmm": "0911",
                "personnel": ["甲", "乙", "丙", "丁"],
            }
        )

        response = self.client.get("/app")
        body = html.unescape(response.data.decode("utf-8"))

        self.assertEqual(response.status_code, 200)
        self.assertIn('<option value="溺水" selected>溺水</option>', body)
        self.assertIn('name="two_vehicle"', body)
        self.assertIn("兩車同時登打", body)

    def test_app_page_includes_last_mileage_by_vehicle(self):
        self.create_saved_mileage_reference(
            app_module.request_from_form(
                self.valid_task_data(case_id="case-previous-primary", vehicle="\u65b0\u576191", mileage="11111")
            )
        )
        self.create_saved_mileage_reference(
            app_module.request_from_form(
                self.valid_task_data(
                    case_id="case-previous-two-vehicle",
                    vehicle="\u65b0\u576193",
                    mileage="12000",
                    two_vehicle="1",
                    vehicle_2="\u65b0\u576192",
                    driver_2="\u738b\u6631\u52db",
                    mileage_2="22222",
                    return_time_2="1130",
                    patient_summary_2="\u7121",
                )
            )
        )
        self.import_case_for_form(
            {
                "case_id": "case-last-mileage",
                "category": "\u7dca\u6025\u6551\u8b77-\u6025\u75c5",
                "address": "\u6843\u5712\u5e02\u89c0\u97f3\u5340",
                "case_time_hhmm": "0911",
                "personnel": ["\u7532", "\u4e59", "\u4e19", "\u4e01"],
            }
        )

        response = self.client.get("/app")

        self.assertEqual(response.status_code, 200)
        body = html.unescape(response.data.decode("utf-8"))
        compact_body = body.replace(" ", "")
        self.assertIn("\u4e0a\u6b21\u8a72\u8eca\u8f1b\u767b\u6253\u7684\u91cc\u7a0b", body)
        self.assertIn('data-last-mileage-for="vehicle"', body)
        self.assertIn('data-last-mileage-for="vehicle_2"', body)
        self.assertIn(".mileage-hint-panel { min-width: 0; }", body)
        self.assertIn(".mileage-hint-spacer { min-height: calc(1.45em + 6px); visibility: hidden; }", body)
        self.assertIn('"\\u65b0\\u576191":"11111"', compact_body)
        self.assertIn('"\\u65b0\\u576193":"12000"', compact_body)
        self.assertIn('"\\u65b0\\u576192":"22222"', compact_body)

    def test_imported_case_requires_more_than_three_ambulance_personnel_for_two_vehicle(self):
        self.import_case_for_form(
            {
                "case_id": "case-three-personnel",
                "category": "\u7dca\u6025\u6551\u8b77-\u6025\u75c5",
                "address": "\u6843\u5712\u5e02\u89c0\u97f3\u5340",
                "case_time_hhmm": "0911",
                "personnel": ["\u7532", "\u4e59", "\u4e19"],
            }
        )

        response = self.client.get("/app")

        self.assertEqual(response.status_code, 200)
        body = html.unescape(response.data.decode("utf-8"))
        self.assertNotIn('name="two_vehicle"', body)

    def test_imported_non_ambulance_case_hides_two_vehicle_fields(self):
        self.import_case_for_form(
            {
                "case_id": "case-fire",
                "category": "\u706b\u707d",
                "address": "\u6843\u5712\u5e02\u89c0\u97f3\u5340",
                "case_time_hhmm": "0911",
                "personnel": ["\u7532", "\u4e59", "\u4e19", "\u4e01"],
            }
        )

        response = self.client.get("/app")

        self.assertEqual(response.status_code, 200)
        body = html.unescape(response.data.decode("utf-8"))
        self.assertNotIn('name="two_vehicle"', body)

    def test_status_includes_runtime_consumable_diagnostics(self):
        response = self.client.get("/status")

        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertIn("app_dir", data)
        self.assertEqual(
            data["default_consumables"],
            ["桃-口罩(片)", "桃-9吋手套-L(雙)", "桃-可拋棄式耳溫槍耳套-福爾TD-1118(個)"],
        )
        self.assertEqual(
            data["consumable_top_names"][:5],
            [
                "桃-血糖試紙(片)",
                "桃-安全型採血針(支)",
                "桃-可拋棄式耳溫槍耳套-福爾TD-1118(個)",
                "桃-心電圖電極貼片(片)",
                "桃-拋棄式CPR回饋貼片(組)",
            ],
        )

    def test_nas_app_page_shows_vehicle_settings_and_hides_other_admin_buttons(self):
        response = self.client.get("/app", headers={"Host": "100.114.126.58:8080"})

        self.assertEqual(response.status_code, 200)
        body = html.unescape(response.data.decode("utf-8"))
        self.assertIn("救護各項設定", body)
        self.assertIn('href="/admin/vehicles"', body)
        self.assertNotIn('href="/admin/public-pc"', body)
        self.assertNotIn('href="/admin/sinposmart"', body)
        self.assertNotIn("救護後台", body)
        self.assertNotIn("值班後台", body)
        self.assertIn('class="page-chrome__actions"', body)
        self.assertIn('href="/task-entry">返回上一頁</a>', body)

    def test_app_page_shows_back_navigation_on_nas_and_local_worker(self):
        nas_body = html.unescape(
            self.client.get("/app", headers={"Host": "100.114.126.58:8080"}).data.decode("utf-8")
        )
        local_body = html.unescape(
            self.client.get("/app", headers={"Host": "127.0.0.1:8090"}).data.decode("utf-8")
        )

        navigation = '<a class="button secondary header-navigation-button" href="/task-entry">返回上一頁</a>'
        self.assertIn(navigation, nas_body)
        self.assertIn(navigation, local_body)

    def test_app_page_recent_task_shows_nas_delete_button_but_local_hides_it(self):
        create_response = self.client.post("/tasks", data=self.valid_task_data(), follow_redirects=False)
        task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]

        nas_body = html.unescape(
            self.client.get("/app", headers={"Host": "100.114.126.58:8080"}).data.decode("utf-8")
        )
        local_body = html.unescape(
            self.client.get("/app", headers={"Host": "127.0.0.1:8090"}).data.decode("utf-8")
        )
        self.assertIn(f'href="/tasks/{task_id}"', nas_body)
        self.assertIn(f'action="/tasks/{task_id}/delete"', nas_body)
        self.assertIn('aria-label="刪除案件"', nas_body)
        self.assertIn('name="return_to" value="ems"', nas_body)
        self.assertNotIn(f'action="/tasks/{task_id}/delete"', local_body)
        self.assertNotIn('aria-label="刪除案件"', local_body)

    def test_app_page_recent_task_titles_show_one_or_two_vehicles(self):
        address = "桃園市觀音區崙坪三路126號1樓(OHCA-N)"
        single = self.store.create(
            app_module.request_from_form(
                self.valid_task_data(
                    case_id="case-single-vehicle-title",
                    case_reason="空跑",
                    case_address=address,
                    case_date="2026-07-26",
                    case_time="2300",
                    vehicle="新坡92",
                )
            )
        )
        double = self.store.create(
            app_module.request_from_form(
                self.valid_task_data(
                    case_id="case-two-vehicle-title",
                    case_reason="空跑",
                    case_address=address,
                    case_date="2026-07-26",
                    case_time="2300",
                    vehicle="新坡92",
                    two_vehicle="1",
                    vehicle_2="新坡93",
                    driver_2="陳小華",
                    mileage_2="200",
                    return_time_2="1130",
                    patient_summary_2="女一名",
                    consumables_2="桃-口罩(片)=2",
                )
            )
        )

        body = html.unescape(self.client.get("/app").data.decode("utf-8"))

        title = f"緊急救護-空跑 - {address}"
        self.assertIn(
            f'<a class="recent-title" href="/tasks/{single["task"]["task_id"]}">{title} - 新坡92</a>',
            body,
        )
        self.assertIn(
            f'<a class="recent-title" href="/tasks/{double["task"]["task_id"]}">{title} - 新坡92、新坡93</a>',
            body,
        )
        self.assertIn('<div class="recent-time">07/26 2300 - 06/07 1119</div>', body)

    def test_disaster_recent_task_title_uses_the_actual_case_type_and_short_timestamp(self):
        task = self.store.create(
            AmbulanceReturnRequest(
                task_id="recent-disaster-case-title",
                created_at=datetime.now(),
                raw_text="",
                service_type="disaster",
                summary_type="火災",
                case_reason="建築物火災",
                case_address="桃園市觀音區火災路1號",
                case_date="2026-07-26",
                case_time="2300",
                vehicle="新坡11",
            )
        )

        body = html.unescape(self.client.get("/app/disaster").data.decode("utf-8"))

        self.assertIn(
            f'<a class="recent-title" href="/tasks/{task["task"]["task_id"]}">火災-建築物火災 - 桃園市觀音區火災路1號 - 新坡11</a>',
            body,
        )

    def test_task_entry_pages_show_only_matching_service_recent_tasks(self):
        ems = self.store.create(
            AmbulanceReturnRequest(
                task_id="recent-ems-task",
                created_at=datetime.now(),
                raw_text="",
                service_type="ems",
                vehicle="新坡91",
                case_reason="救護最近任務",
            )
        )
        disaster = self.store.create(
            AmbulanceReturnRequest(
                task_id="recent-disaster-task",
                created_at=datetime.now(),
                raw_text="",
                service_type="disaster",
                vehicle="新坡11",
                case_reason="救災最近任務",
            )
        )

        ems_body = html.unescape(self.client.get("/app").data.decode("utf-8"))
        disaster_body = html.unescape(self.client.get("/app/disaster").data.decode("utf-8"))

        self.assertIn("最近任務", ems_body)
        self.assertIn(f'href="/tasks/{ems["task"]["task_id"]}"', ems_body)
        self.assertNotIn(f'href="/tasks/{disaster["task"]["task_id"]}"', ems_body)
        self.assertIn("最近任務", disaster_body)
        self.assertIn(f'href="/tasks/{disaster["task"]["task_id"]}"', disaster_body)
        self.assertNotIn(f'href="/tasks/{ems["task"]["task_id"]}"', disaster_body)

    def test_task_entry_pages_hide_recent_tasks_after_case_imported(self):
        self.store.create(
            AmbulanceReturnRequest(
                task_id="recent-ems-hidden-after-import",
                created_at=datetime.now(),
                raw_text="",
                service_type="ems",
                vehicle="新坡91",
                case_reason="救護最近任務",
            )
        )
        self.store.create(
            AmbulanceReturnRequest(
                task_id="recent-disaster-hidden-after-import",
                created_at=datetime.now(),
                raw_text="",
                service_type="disaster",
                vehicle="新坡11",
                case_reason="救災最近任務",
            )
        )

        for path in ("/app", "/app/disaster"):
            with self.subTest(path=path):
                self.import_case_for_form(
                    {
                        "case_id": "case-hides-recent-tasks",
                        "case_date": "2026/08/18",
                        "case_time_hhmm": "0905",
                        "address": "桃園市觀音區",
                        "personnel": ["甲"],
                    }
                )
                body = html.unescape(self.client.get(path).data.decode("utf-8"))
                self.assertNotIn('<section class="panel recent">', body)

    def test_public_pc_recent_tasks_hide_all_statuses_after_48_hours(self):
        now = datetime.now()
        for task_id, age_hours, completed in (
            ("completed-49-hours", 49, True),
            ("completed-47-hours", 47, True),
            ("waiting-49-hours", 49, False),
        ):
            task_time = now - timedelta(hours=age_hours)
            payload = self.store.create(
                AmbulanceReturnRequest(
                    task_id=task_id,
                    created_at=task_time,
                    raw_text="",
                    vehicle="新坡91",
                )
            )
            payload["created_at"] = task_time.isoformat(timespec="seconds")
            payload["updated_at"] = task_time.isoformat(timespec="seconds")
            if completed:
                for site in payload["site_statuses"].values():
                    site["status"] = "completed_by_user"
                payload["overall_status"] = "desktop_fast_completed"
            else:
                payload["site_statuses"]["duty_work_log"]["status"] = "duty_work_log_waiting_confirmation"
                payload["overall_status"] = "desktop_fast_completed_with_errors"
            self.store.path_for(task_id).write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

        response = self.client.get("/app")
        body = html.unescape(response.data.decode("utf-8"))

        self.assertNotIn('href="/tasks/completed-49-hours"', body)
        self.assertIn('href="/tasks/completed-47-hours"', body)
        self.assertNotIn('href="/tasks/waiting-49-hours"', body)

    def test_nas_recent_tasks_hide_failed_statuses_after_48_hours(self):
        task_time = datetime.now() - timedelta(hours=49)
        payload = self.store.create(
            AmbulanceReturnRequest(
                task_id="nas-failed-49-hours",
                created_at=task_time,
                raw_text="",
                vehicle="TEST-48",
            )
        )
        payload["created_at"] = task_time.isoformat(timespec="seconds")
        payload["updated_at"] = task_time.isoformat(timespec="seconds")
        payload["site_statuses"]["duty_work_log"]["status"] = "duty_work_log_waiting_confirmation"
        payload["overall_status"] = "desktop_fast_completed_with_errors"
        self.store.path_for("nas-failed-49-hours").write_text(
            json.dumps(payload, ensure_ascii=False),
            encoding="utf-8",
        )

        body = html.unescape(
            self.client.get("/app", headers={"Host": "100.114.126.58:8080"}).data.decode("utf-8")
        )

        self.assertNotIn('href="/tasks/nas-failed-49-hours"', body)

    def test_nas_recent_tasks_merge_public_pc_reports_as_read_only_by_service(self):
        fixture_store = JsonTaskStore(Path(self.tmp.name) / "public-pc-report-fixtures")
        ems_report = fixture_store.create(
            AmbulanceReturnRequest(
                task_id="public-pc-ems-recent",
                created_at=datetime.now(),
                raw_text="",
                service_type="ems",
                vehicle="新坡91",
                case_reason="公務電腦救護案件",
                case_address="桃園市觀音區救護路1號",
            )
        )
        disaster_report = fixture_store.create(
            AmbulanceReturnRequest(
                task_id="public-pc-disaster-recent",
                created_at=datetime.now(),
                raw_text="",
                service_type="disaster",
                vehicle="新坡11",
                case_reason="公務電腦救災案件",
                case_address="桃園市觀音區救災路1號",
            )
        )
        app_module.write_json_atomic(
            app_module.public_pc_report_file(),
            {"tasks": [ems_report, disaster_report]},
        )
        headers = {"Host": "100.114.126.58:8080"}

        ems_body = html.unescape(self.client.get("/app", headers=headers).data.decode("utf-8"))
        disaster_body = html.unescape(self.client.get("/app/disaster", headers=headers).data.decode("utf-8"))

        self.assertIn("公務電腦救護案件", ems_body)
        self.assertNotIn("公務電腦救災案件", ems_body)
        self.assertNotIn('href="/tasks/public-pc-ems-recent"', ems_body)
        self.assertIn("公務電腦建立", ems_body)
        self.assertIn("NAS 僅查看", ems_body)
        self.assertNotIn('action="/tasks/public-pc-ems-recent/delete"', ems_body)
        self.assertIn("公務電腦救災案件", disaster_body)
        self.assertNotIn("公務電腦救護案件", disaster_body)
        self.assertNotIn('href="/tasks/public-pc-disaster-recent"', disaster_body)
        self.assertIn("公務電腦建立", disaster_body)
        self.assertIn("NAS 僅查看", disaster_body)
        self.assertNotIn('action="/tasks/public-pc-disaster-recent/delete"', disaster_body)

    def test_nas_disaster_recent_task_delete_returns_to_disaster_page(self):
        task = self.store.create(
            AmbulanceReturnRequest(
                task_id="nas-disaster-delete",
                created_at=datetime.now(),
                raw_text="",
                service_type="disaster",
                vehicle="新坡11",
                case_reason="NAS 救災案件",
                case_address="桃園市觀音區刪除路1號",
            )
        )
        task_id = task["task"]["task_id"]
        headers = {"Host": "100.114.126.58:8080"}

        body = html.unescape(self.client.get("/app/disaster", headers=headers).data.decode("utf-8"))
        self.assertIn(f'action="/tasks/{task_id}/delete"', body)
        self.assertIn('name="return_to" value="disaster"', body)

        response = self.client.post(
            f"/tasks/{task_id}/delete",
            data={"return_to": "disaster"},
            headers=headers,
            follow_redirects=False,
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["Location"], "/app/disaster")
        with self.assertRaises(FileNotFoundError):
            self.store.get(task_id)

    def test_nas_recent_tasks_prefer_nas_task_when_public_pc_report_has_same_id(self):
        task_id = "shared-recent-task"
        nas_payload = self.store.create(
            AmbulanceReturnRequest(
                task_id=task_id,
                created_at=datetime.now(),
                raw_text="",
                service_type="ems",
                vehicle="新坡91",
                case_reason="NAS 原始案件",
                case_address="桃園市觀音區去重路1號",
            )
        )
        report_payload = json.loads(json.dumps(nas_payload, ensure_ascii=False))
        report_payload["task"]["case_reason"] = "公務電腦重複案件"
        app_module.write_json_atomic(
            app_module.public_pc_report_file(),
            {"tasks": [report_payload]},
        )

        body = html.unescape(
            self.client.get("/app", headers={"Host": "100.114.126.58:8080"}).data.decode("utf-8")
        )

        self.assertEqual(1, body.count(f'href="/tasks/{task_id}"'))
        self.assertIn("NAS 原始案件", body)
        self.assertNotIn("公務電腦重複案件", body)
        self.assertIn("NAS建立", body)

    def test_task_delete_route_rejects_windows_path_traversal(self):
        cases_dir = app_module.artifacts_dir / "cases"
        cases_dir.mkdir(parents=True, exist_ok=True)
        neighbor = cases_dir / "latest.json"
        neighbor.write_text('{"secret": true}', encoding="utf-8")

        response = self.client.post(
            "/tasks/..%5Ccases%5Clatest/delete",
            follow_redirects=False,
        )

        self.assertEqual(response.status_code, 404)
        self.assertEqual(neighbor.read_text(encoding="utf-8"), '{"secret": true}')

    def test_task_delete_route_rejects_active_worker_claim(self):
        create_response = self.client.post("/tasks", data=self.valid_task_data(), follow_redirects=False)
        task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]
        self.store.queue_for_worker(task_id)
        self.assertIsNotNone(self.store.claim_next_for_worker("PC-01"))

        response = self.client.post(f"/tasks/{task_id}/delete", follow_redirects=False)

        self.assertEqual(response.status_code, 409)
        self.assertTrue(self.store.path_for(task_id).exists())

    def test_completed_task_direct_run_is_rejected_instead_of_requeued(self):
        create_response = self.client.post("/tasks", data=self.valid_task_data(), follow_redirects=False)
        task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]
        payload = self.store.get(task_id)
        for site_key in ("duty_work_log", "vehicle_mileage", "consumables", "disinfection"):
            payload["site_statuses"][site_key]["status"] = f"{site_key}_saved"
        payload["overall_status"] = "desktop_fast_completed"
        self.store.save_payload(task_id, payload)

        response = self.client.post(
            f"/tasks/{task_id}/run",
            base_url="http://100.114.126.58:8080",
            follow_redirects=False,
        )

        self.assertEqual(response.status_code, 409)
        self.assertEqual(self.store.get(task_id)["worker_queue"]["status"], "idle")

    def test_edit_page_hides_clear_button(self):
        create_response = self.client.post("/tasks", data=self.valid_task_data(case_address="桃園市觀音區"), follow_redirects=False)
        task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]

        response = self.client.get(f"/tasks/{task_id}/edit")
        body = html.unescape(response.data.decode("utf-8"))

        self.assertEqual(response.status_code, 200)
        self.assertIn("SinpoSmart - 救護Worker - 編輯狀態", body)
        self.assertNotIn('formaction="/cases/clear"', body)
        self.assertNotIn(">清除</button>", body)

    def test_consumable_quantity_spinner_is_hidden(self):
        response = self.client.get("/app")
        body = html.unescape(response.data.decode("utf-8"))

        self.assertIn(".consumable-qty::-webkit-inner-spin-button", body)
        self.assertIn("appearance: textfield", body)

    def test_app_page_hides_task_form_until_case_imported(self):
        response = self.client.get("/app")
        body = html.unescape(response.data.decode("utf-8"))

        self.assertEqual(response.status_code, 200)
        self.assertNotIn('id="task-form"', body)
        self.assertIn("請先從上方案件按「帶入」", body)

    def test_create_task_requires_imported_case(self):
        response = self.client.post(
            "/tasks",
            data=self.valid_task_data(case_id="", case_date="", case_time="", case_address=""),
            follow_redirects=False,
        )
        body = html.unescape(response.data.decode("utf-8"))

        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.store.list_recent(), [])
        self.assertIn("請先從上方案件按「帶入」", body)
        self.assertNotIn('id="task-form"', body)

    def test_create_task_prevents_duplicate_vehicle_submission(self):
        data = self.valid_task_data(case_id="EMS-DUPLICATE-1")

        first = self.client.post("/tasks", data=data, follow_redirects=False)
        second = self.client.post("/tasks", data=data, follow_redirects=False)

        self.assertEqual(302, first.status_code)
        self.assertEqual(first.headers["Location"], second.headers["Location"])
        self.assertEqual(1, len(self.store.list_recent()))

    def test_create_task_allows_same_case_for_different_vehicles(self):
        first = self.client.post(
            "/tasks",
            data=self.valid_task_data(case_id="EMS-TWO-VEHICLE-1", vehicle="新坡93"),
            follow_redirects=False,
        )
        second = self.client.post(
            "/tasks",
            data=self.valid_task_data(case_id="EMS-TWO-VEHICLE-1", vehicle="新坡92"),
            follow_redirects=False,
        )

        self.assertEqual(302, first.status_code)
        self.assertEqual(302, second.status_code)
        self.assertNotEqual(first.headers["Location"], second.headers["Location"])
        self.assertEqual(2, len(self.store.list_recent()))

    def test_create_disaster_task_builds_folders_before_storing_and_prevents_duplicate_case(self):
        data = MultiDict([
            ("case_id", "FIRE-1"), ("case_date", "2026/07/22"), ("case_time", "1207"),
            ("return_time", "1300"), ("case_address", "桃園市觀音區金華路31號"),
            ("summary_type", "火災"), ("case_reason", "一般(集合)住宅"),
            ("personnel", "甲,乙,丙"), ("personnel_accounts", "TYFD-A,TYFD-B,TYFD-C"),
            ("commander", "丙"), ("action_note", "現場待命"),
            ("recorder_category", "轄內A3"),
            ("vehicle", "新坡11"), ("driver", "甲"), ("vehicle_return_time", "1300"), ("mileage", "100"),
            ("vehicle", "新坡15"), ("driver", "乙"), ("vehicle_return_time", "1310"), ("mileage", "200"),
        ])
        folder_results = [mock.Mock(vehicle="新坡11", path=Path("X:/one"), status="created")]

        with mock.patch.object(app_module, "ensure_disaster_media_folders", return_value=folder_results) as folders:
            first = self.client.post("/tasks/disaster", data=data, follow_redirects=False)
            second = self.client.post("/tasks/disaster", data=data, follow_redirects=False)

        self.assertEqual(302, first.status_code)
        self.assertEqual(first.headers["Location"], second.headers["Location"])
        self.assertEqual(1, folders.call_count)
        payload = self.store.list_recent()[0]
        self.assertEqual("disaster", payload["task"]["service_type"])
        self.assertEqual(2, len(payload["task"]["vehicle_entries"]))

    def test_create_disaster_task_rejects_mileage_below_or_more_than_300_from_previous_entry(self):
        self.create_saved_mileage_reference(
            AmbulanceReturnRequest(
                task_id="previous-disaster-mileage",
                created_at=datetime(2026, 7, 20, 8, 0),
                raw_text="",
                service_type="disaster",
                case_id="FIRE-PREVIOUS-MILEAGE",
                case_date="2026/07/20",
                case_time="0800",
                vehicle_entries=[
                    {"vehicle": "新坡11", "driver": "甲", "mileage": "12000", "return_time": "0830"}
                ],
            )
        )

        def data_for(case_id: str, mileage: str) -> MultiDict:
            return MultiDict([
                ("case_id", case_id), ("case_date", "2026/07/22"), ("case_time", "1207"),
                ("return_time", "1300"), ("case_address", "桃園市觀音區金華路31號"),
                ("summary_type", "火災"), ("case_reason", "一般(集合)住宅"),
                ("personnel", "甲,乙"), ("personnel_accounts", "TYFD-A,TYFD-B"),
                ("commander", "乙"), ("action_note", "現場待命"), ("recorder_category", "轄內A3"),
                ("vehicle", "新坡11"), ("driver", "甲"), ("vehicle_return_time", "1300"), ("mileage", mileage),
            ])

        for mileage, expected_error in (
            ("11999", "第1車里程不能小於上次登打的里程（12000）"),
            ("12301", "第1車里程與上次登打相差不可超過 300 公里（上次 12000）"),
        ):
            with self.subTest(mileage=mileage), mock.patch.object(app_module, "ensure_disaster_media_folders", return_value=[]):
                response = self.client.post("/tasks/disaster", data=data_for(f"fire-mileage-{mileage}", mileage))

                self.assertEqual(response.status_code, 400)
                self.assertIn(expected_error, self.rendered_form_errors(response))

        with mock.patch.object(app_module, "ensure_disaster_media_folders", return_value=[]):
            allowed = self.client.post("/tasks/disaster", data=data_for("fire-mileage-allowed", "12300"))

        self.assertEqual(allowed.status_code, 302)

    def test_create_disaster_task_snapshots_each_nas_mileage_system_name(self):
        data = MultiDict([
            ("case_id", "FIRE-MILEAGE-NAMES"), ("case_date", "2026/07/22"), ("case_time", "1207"),
            ("return_time", "1300"), ("case_address", "桃園市觀音區金華路31號"),
            ("summary_type", "火災"), ("case_reason", "一般(集合)住宅"),
            ("personnel", "甲,乙,丙"), ("personnel_accounts", "TYFD-A,TYFD-B,TYFD-C"),
            ("commander", "丙"), ("action_note", "現場待命"), ("recorder_category", "轄內A3"),
            ("vehicle", "新坡11"), ("driver", "甲"), ("vehicle_return_time", "1300"), ("mileage", "100"),
            ("vehicle", "新坡99"), ("driver", "乙"), ("vehicle_return_time", "1310"), ("mileage", "200"),
        ])
        vehicle_records = [
            {"label": "新坡11", "ppe_name": "KEC-2608", "recorder_code": "11"},
            {"label": "新坡99", "ppe_name": "NEW-9900", "recorder_code": "99"},
        ]

        with mock.patch.object(app_module, "ensure_disaster_media_folders", return_value=[]), mock.patch.object(
            app_module, "effective_disaster_vehicle_records", return_value=vehicle_records
        ):
            response = self.client.post("/tasks/disaster", data=data, follow_redirects=False)

        self.assertEqual(302, response.status_code)
        task = self.store.list_recent()[0]["task"]
        self.assertEqual(
            ["KEC-2608", "NEW-9900"],
            [entry["mileage_system_name"] for entry in task["vehicle_entries"]],
        )

    def test_legacy_disaster_task_is_hydrated_before_retry(self):
        task_id = "legacy-disaster-mileage-names"
        payload = self.store.create(
            AmbulanceReturnRequest(
                task_id=task_id,
                created_at=datetime.now(),
                raw_text="",
                service_type="disaster",
                vehicle="新坡11",
                vehicle_entries=[
                    {"vehicle": "新坡11", "driver": "甲"},
                    {"vehicle": "新坡15", "driver": "乙"},
                ],
            )
        )
        vehicle_records = [
            {"label": "新坡11", "ppe_name": "KEC-2608", "recorder_code": "11"},
            {"label": "新坡15", "ppe_name": "KES-5922", "recorder_code": "15"},
        ]

        with mock.patch.object(app_module, "effective_disaster_vehicle_records", return_value=vehicle_records):
            hydrated = app_module.hydrate_task_mileage_system_names(task_id, payload)

        self.assertEqual(
            ["KEC-2608", "KES-5922"],
            [entry["mileage_system_name"] for entry in hydrated["task"]["vehicle_entries"]],
        )
        self.assertEqual("KEC-2608", hydrated["task"]["mileage_system_name"])

    def test_ems_mileage_retry_supplies_configured_plate_for_legacy_dual_vehicle(self):
        task_id = "legacy-ems-mileage-96"
        self.store.create(AmbulanceReturnRequest(
            task_id=task_id, created_at=datetime.now(), raw_text="", vehicle="新坡92",
            two_vehicle=True, vehicle_entries=[
                {"vehicle": "新坡92", "mileage_system_name": "EXISTING-92"},
                {"vehicle": "新坡96"},
            ],
        ))
        records = [{"label": "新坡92", "ppe_name": "OTHER-92"}, {"label": "新坡96", "ppe_name": "BWC-3151"}]
        with mock.patch.object(app_module, "effective_ems_vehicle_records", return_value=records), \
                mock.patch.object(app_module, "effective_task_execution_mode", return_value="desktop_fast"):
            response = self.client.post(f"/tasks/{task_id}/sites/vehicle_mileage/run")
        self.assertEqual(302, response.status_code)
        self.assertEqual([(task_id, "vehicle_mileage")], app_module.desktop_runner.started_sites)
        task = self.store.get(task_id)["task"]
        self.assertEqual(["EXISTING-92", "BWC-3151"], [
            entry.get("mileage_system_name") for entry in task["vehicle_entries"]
        ])

    def test_disaster_mileage_retry_hydrates_legacy_task_before_starting(self):
        task_id = "legacy-disaster-mileage-retry"
        self.store.create(
            AmbulanceReturnRequest(
                task_id=task_id,
                created_at=datetime.now(),
                raw_text="",
                service_type="disaster",
                vehicle="新坡11",
                vehicle_entries=[{"vehicle": "新坡11", "driver": "甲"}],
            )
        )

        with mock.patch.object(
            app_module,
            "effective_disaster_vehicle_records",
            return_value=[{"label": "新坡11", "ppe_name": "KEC-2608", "recorder_code": "11"}],
        ), mock.patch.object(app_module, "effective_task_execution_mode", return_value="desktop_fast"):
            response = self.client.post(f"/tasks/{task_id}/sites/vehicle_mileage/run", follow_redirects=False)

        self.assertEqual(302, response.status_code)
        self.assertEqual([(task_id, "vehicle_mileage")], app_module.desktop_runner.started_sites)
        self.assertEqual("KEC-2608", self.store.get(task_id)["task"]["mileage_system_name"])

    def test_create_disaster_task_requires_commander_from_case_personnel(self):
        data = MultiDict([
            ("case_id", "FIRE-2"), ("case_date", "2026/07/22"), ("case_time", "1207"),
            ("return_time", "1300"), ("case_address", "桃園市觀音區金華路31號"),
            ("case_reason", "一般(集合)住宅"), ("personnel", "甲,乙"), ("commander", "丙"),
            ("action_note", "現場待命"), ("recorder_category", "轄內A3"),
            ("vehicle", "新坡11"), ("driver", "甲"), ("vehicle_return_time", "1300"), ("mileage", "100"),
        ])

        response = self.client.post("/tasks/disaster", data=data)

        self.assertEqual(400, response.status_code)
        self.assertIn("指揮官必須是本案服勤人員", self.rendered_form_errors(response))
        self.assertEqual([], self.store.list_recent())

    def test_create_disaster_task_requires_valid_summary_type(self):
        data = MultiDict([
            ("case_id", "FIRE-3"), ("case_date", "2026/07/22"), ("case_time", "1207"),
            ("return_time", "1300"), ("case_address", "桃園市觀音區金華路31號"),
            ("case_reason", "一般(集合)住宅"), ("personnel", "甲,乙"), ("commander", "乙"),
            ("action_note", "現場待命"), ("recorder_category", "轄內A3"),
            ("vehicle", "新坡11"), ("driver", "甲"), ("vehicle_return_time", "1300"), ("mileage", "100"),
        ])

        response = self.client.post("/tasks/disaster", data=data)

        self.assertEqual(400, response.status_code)
        self.assertIn("請選擇正確案件類型", html.unescape(response.data.decode("utf-8")))
        self.assertEqual([], self.store.list_recent())

    def test_local_created_task_gets_persistent_ten_minute_auto_start(self):
        os.environ["DESKTOP_FAST_MODE"] = "1"
        response = self.client.post("/tasks", data=self.valid_task_data())
        self.assertEqual(302, response.status_code)
        payload = self.store.list_recent()[0]
        self.assertEqual("desktop_fast", payload["auto_start"]["mode"])
        self.assertEqual("pending", payload["auto_start"]["status"])
        self.assertEqual(timedelta(minutes=10), datetime.fromisoformat(payload["auto_start"]["due_at"])
                         - datetime.fromisoformat(payload["created_at"]))
        self.assertEqual([], app_module.desktop_runner.started)
        page = self.client.get(response.headers["Location"]).get_data(as_text=True)
        self.assertNotIn("建立滿 10 分鐘", page)

    def test_remote_creation_keeps_immediate_worker_queue(self):
        with mock.patch.object(app_module, "request_is_local_host", return_value=False):
            response = self.client.post("/tasks", data=self.valid_task_data())
        self.assertEqual(302, response.status_code)
        payload = self.store.list_recent()[0]
        self.assertEqual("queued_for_worker", payload["overall_status"])
        self.assertNotIn("auto_start", payload)

    def test_auto_start_tick_dispatches_without_http_request(self):
        for mode in ("desktop_fast", "worker_queue"):
            with self.subTest(mode=mode):
                task_id = "auto-" + mode
                task = AmbulanceReturnRequest(task_id=task_id, created_at=datetime.now(), raw_text="", vehicle="新坡91")
                payload = self.store.create(task, auto_start_mode=mode)
                payload["ems_case_closed_confirmed"] = False
                payload["auto_start"]["due_at"] = (datetime.now() - timedelta(seconds=1)).isoformat()
                self.store.save_payload(task_id, payload)
                with mock.patch.object(app_module.desktop_runner, "start_existing") as start:
                    app_module.run_due_task_auto_starts()
                    if mode == "desktop_fast":
                        start.assert_called_once_with(task_id, auto_start=True)
                        self.store.cancel_auto_start(task_id)
                    else:
                        start.assert_not_called()
                        self.assertEqual("queued_for_worker", self.store.get(task_id)["overall_status"])
                        claim = self.store.claim_next_for_worker("test-worker")
                        self.assertEqual(task_id, claim["task"]["task_id"])

    def test_auto_start_runs_unconfirmed_case_once_without_pending_notice(self):
        os.environ["DESKTOP_FAST_MODE"] = "1"
        response = self.client.post("/tasks", data=self.valid_task_data())
        payload = self.store.list_recent()[0]
        task_id = payload["task"]["task_id"]
        payload["auto_start"]["due_at"] = (datetime.now() - timedelta(seconds=1)).isoformat()
        self.store.save_payload(task_id, payload)
        app_module.run_due_task_auto_starts()
        app_module.run_due_task_auto_starts()
        self.assertEqual([task_id], app_module.desktop_runner.started)
        self.assertFalse(self.store.get(task_id).get("ems_case_closed_confirmed"))
        page = self.client.get(response.headers["Location"]).get_data(as_text=True)
        self.assertNotIn("系統會自動開始登打，不等待結案確認", page)

    def test_auto_start_scheduler_keeps_polling_after_scan_error_and_stops(self):
        with mock.patch.object(app_module.threading, "Thread") as thread_factory:
            stop, thread = app_module.start_task_auto_start_scheduler()
            poll = thread_factory.call_args.kwargs["target"]
            self.assertTrue(thread_factory.call_args.kwargs["daemon"])
            thread.start.assert_called_once()
        with mock.patch.object(stop, "wait", side_effect=[False, False, True]) as wait, \
                mock.patch.object(app_module, "run_due_task_auto_starts", side_effect=[OSError("test"), None]) as tick:
            poll()
        self.assertEqual(2, tick.call_count)
        self.assertEqual([mock.call(10)] * 3, wait.call_args_list)

    def test_scheduler_cleans_diagnostics_hourly_without_requests_and_survives_errors(self):
        with mock.patch.object(app_module.threading, "Thread") as thread_factory:
            stop, thread = app_module.start_task_auto_start_scheduler()
            poll = thread_factory.call_args.kwargs["target"]
        diagnostic_store = mock.Mock()
        diagnostic_store.cleanup_diagnostics.side_effect = [OSError("test"), None]
        with mock.patch.object(stop, "wait", side_effect=[False, False, False, True]) as wait, \
                mock.patch.object(app_module.time, "monotonic", side_effect=[0, 3599, 3600]), \
                mock.patch.object(app_module, "run_due_task_auto_starts", side_effect=[OSError("test"), None, None]) as tick, \
                mock.patch.object(app_module, "sinposmart_store", return_value=diagnostic_store):
            poll()
        self.assertEqual(tick.call_count, 3)
        self.assertEqual(diagnostic_store.cleanup_diagnostics.call_count, 2)
        self.assertEqual([mock.call(10)] * 4, wait.call_args_list)

    def test_web_lifecycle_starts_and_stops_auto_start_scheduler(self):
        stop, thread = mock.Mock(), mock.Mock()
        with mock.patch.object(app_module, "start_task_auto_start_scheduler", return_value=(stop, thread)), \
                mock.patch("waitress.serve") as serve:
            app_module.run_web_app(host="127.0.0.1", port=18080)
        serve.assert_called_once()
        stop.set.assert_called_once()
        thread.join.assert_called_once_with(timeout=2)

    def test_create_task_writes_json_and_redirects(self):
        response = self.client.post(
            "/tasks",
            data=self.valid_task_data(
                case_time="1420",
                return_time="1505",
                case_address="\u6843\u5712\u5e02\u89c0\u97f3\u5340",
                case_reason="\u6025\u75c5",
                patient_summary="\u7537\u4e00\u540d",
                consumables="\u53e3\u7f69=2,\u624b\u5957=2",
            ),
            follow_redirects=False,
        )

        self.assertEqual(response.status_code, 302)
        tasks = self.store.list_recent()
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0]["task"]["vehicle"], "\u65b0\u576191")
        self.assertEqual(tasks[0]["task"]["case_time"], "1420")
        self.assertEqual(tasks[0]["task"]["case_address"], "\u6843\u5712\u5e02\u89c0\u97f3\u5340")
        self.assertEqual(tasks[0]["task"]["case_reason"], "\u6025\u75c5")

    def test_create_task_requires_vehicle_driver_mileage_return_time_and_patient(self):
        response = self.client.post(
            "/tasks",
            data=self.valid_task_data(vehicle="", driver="", mileage="", return_time="", patient_summary=""),
            follow_redirects=False,
        )
        body = html.unescape(response.data.decode("utf-8"))

        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.store.list_recent(), [])
        self.assertIn('<dialog id="client-form-errors"', body)
        self.assertIn('name="return_date" id="return-date" inputmode="numeric" autocomplete="off" placeholder="YYYY/MM/DD" value="2026/06/07"', body)
        self.assertIn('target.focus();', body)
        self.assertIn('const formErrors = ', body)
        self.assertIn('"請填寫返隊時間": { name: "return_time"', body)
        self.assertIn('"請選擇出動車輛": { name: "vehicle"', body)
        self.assertIn('"請選擇司機": { name: "driver"', body)
        self.assertIn('"請確認送醫／拒送人數": { name: "patient_summary"', body)
        self.assertIn('"請填寫里程": { name: "mileage"', body)
        self.assertIn('setFieldState(field.name, "error");', body)
        self.assertNotIn("錯誤：${errorMessage}", body)
        expected_order = ["請填寫返隊時間", "請選擇出動車輛", "請選擇司機", "請確認送醫／拒送人數", "請填寫里程"]
        positions = [body.index(message) for message in expected_order]
        self.assertEqual(positions, sorted(positions))

    def test_both_task_forms_preserve_all_server_errors_in_one_safe_dialog(self):
        errors = ["請核對里程", "請核對司機", '<script>alert("backend error")</script>', "站別設定錯誤"]
        routes = (("/tasks", "validate_task_form"), ("/tasks/disaster", "validate_disaster_task_form"))
        for endpoint, validator in routes:
            with self.subTest(endpoint=endpoint), mock.patch.object(app_module, validator, return_value=errors):
                response = self.client.post(endpoint, data=self.valid_task_data())
                body = response.get_data(as_text=True)
                self.assertEqual(400, response.status_code)
                self.assertEqual(1, body.count('<dialog id="client-form-errors"'))
                self.assertIn('id="client-form-errors-list"', body)
                self.assertIn('id="form-error-confirm" type="button"', body)
                self.assertNotIn('<div class="form-errors"', body)
                initial_errors = re.search(r"const initialErrors = (.+);", body)
                self.assertIsNotNone(initial_errors)
                self.assertEqual(errors, json.loads(initial_errors.group(1)))
                self.assertNotIn(errors[2], body)
                self.assertEqual([], self.store.list_recent())

    def test_create_task_requires_consumables(self):
        response = self.client.post(
            "/tasks",
            data=self.valid_task_data(consumables=""),
            follow_redirects=False,
        )
        body = html.unescape(response.data.decode("utf-8"))

        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.store.list_recent(), [])
        self.assertIn("請選擇耗材", self.rendered_form_errors(response))

    def test_create_task_rejects_non_numeric_mileage(self):
        response = self.client.post(
            "/tasks",
            data=self.valid_task_data(mileage="12A3"),
            follow_redirects=False,
        )
        body = html.unescape(response.data.decode("utf-8"))

        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.store.list_recent(), [])
        self.assertIn("里程只能輸入數字", body)
        self.assertIn('"里程只能輸入數字": { name: "mileage", message: "里程只能輸入數字" }', body)

    def test_create_historical_task_uses_mileage_before_case_time(self):
        for identity, clock, mileage in (("earlier", "0800", "12000"), ("later", "1500", "12060")):
            self.create_saved_mileage_reference(AmbulanceReturnRequest(
                task_id=identity, created_at=datetime(2026, 6, 7, 18), raw_text="",
                vehicle="新坡91", case_date="2026/06/07", case_time=clock, mileage=mileage,
            ))
        response = self.client.post("/tasks", data=self.valid_task_data(
            case_id="historical-mileage", case_date="2026/06/07", case_time="1000",
            return_date="2026/06/07", return_time="1100", mileage="12020",
        ))
        self.assertEqual(302, response.status_code)
        invalid = self.client.post("/tasks", data=self.valid_task_data(
            case_id="historical-invalid", case_date="2026/06/07", case_time="0900",
            return_date="2026/06/07", return_time="0930", mileage="11999",
        ))
        self.assertEqual(400, invalid.status_code)

    def test_create_task_rejects_mileage_below_or_more_than_300_from_previous_entry(self):
        self.create_saved_mileage_reference(
            AmbulanceReturnRequest(
                task_id="previous-ems-mileage",
                created_at=datetime(2026, 6, 6, 8, 0),
                raw_text="",
                vehicle="新坡91",
                mileage="12000",
                case_date="2026/06/06",
                case_time="0800",
            )
        )

        for mileage, expected_error in (
            ("11999", "里程不能小於上次登打的里程（12000）"),
            ("12301", "里程與上次登打相差不可超過 300 公里（上次 12000）"),
        ):
            with self.subTest(mileage=mileage):
                response = self.client.post(
                    "/tasks",
                    data=self.valid_task_data(case_id=f"ems-mileage-{mileage}", mileage=mileage),
                    follow_redirects=False,
                )

                self.assertEqual(response.status_code, 400)
                self.assertIn(expected_error, self.rendered_form_errors(response))

        allowed = self.client.post(
            "/tasks",
            data=self.valid_task_data(case_id="ems-mileage-allowed", mileage="12300"),
            follow_redirects=False,
        )

        self.assertEqual(allowed.status_code, 302)

    def test_create_task_validation_preserves_consumable_package_state(self):
        response = self.client.post(
            "/tasks",
            data=self.valid_task_data(
                vehicle="",
                consumables="桃-酒精棉片(片)=3,桃-20號防回血IC針(支)=1,桃-注射用-生理食鹽水500ml(包)=1",
                consumable_packages="iv,ohca,invalid,iv",
                baseline_consumables_loaded="1",
            ),
            follow_redirects=False,
        )
        body = html.unescape(response.data.decode("utf-8"))

        self.assertEqual(response.status_code, 400)
        self.assertIn('name="consumable_packages" id="consumable-packages-value" value="iv,ohca"', body)
        self.assertIn('name="baseline_consumables_loaded" value="1"', body)
        self.assertIn('const baselineConsumablesLoaded = true;', body)
        self.assertIn('const selectedConsumablePackages = ["iv", "ohca"];', body)
        self.assertIn("桃-20號防回血IC針(支)", body)
        self.assertIn("桃-注射用-生理食鹽水500ml(包)", body)

    def test_create_task_validation_keeps_imported_personnel_driver_options(self):
        first_person = "\u5433\u5b97\u8015"
        second_person = "\u694a\u5f18\u5b87"
        unrelated_person = "\u5305\u83ef\u5148"
        response = self.client.post(
            "/tasks",
            data=self.valid_task_data(
                personnel=f"{first_person},{second_person}",
                driver=second_person,
                mileage="",
            ),
            follow_redirects=False,
        )
        body = html.unescape(response.data.decode("utf-8"))

        self.assertEqual(response.status_code, 400)
        self.assertIn(f'<input type="hidden" name="personnel" value="{first_person},{second_person}">', body)
        self.assertIn(f'<option value="{first_person}">{first_person}</option>', body)
        self.assertIn(f'<option value="{second_person}" selected>{second_person}</option>', body)
        self.assertNotIn(f'<option value="{unrelated_person}">{unrelated_person}</option>', body)

    def test_admin_vehicle_create_adds_vehicle_option(self):
        nas_headers = {"Host": "100.114.126.58:8080"}
        page = self.client.get("/admin/vehicles", headers=nas_headers)
        page_body = html.unescape(page.data.decode("utf-8"))
        self.assertIn("救護各項設定", page_body)
        self.assertIn("車輛代號", page_body)
        self.assertIn('href="/app">返回救護登打</a>', page_body)
        self.assertIn('<button type="submit">儲存車輛</button>', page_body)
        self.assertIn("目前車輛", page_body)
        self.assertIn('<div class="vehicle-label">車輛代號</div>', page_body)
        self.assertIn("車牌號碼", page_body)
        self.assertIn("header-row", page_body)
        self.assertIn("新增或更新車輛", page_body)
        self.assertNotIn("返回 APP", page_body)
        self.assertNotIn('placeholder="新坡95"', page_body)
        self.assertNotIn('placeholder="CDD-2171"', page_body)

        response = self.client.post(
            "/admin/vehicles",
            data={"label": "新坡96", "ppe_name": "BPE-5960", "vehicle_type": "內建"},
            headers=nas_headers,
            follow_redirects=False,
        )

        self.assertEqual(response.status_code, 200)
        settings_path = Path(self.tmp.name) / "settings" / "vehicles.json"
        settings = json.loads(settings_path.read_text(encoding="utf-8"))
        saved_vehicle = next(item for item in settings["vehicles"] if item["label"] == "新坡96")
        self.assertEqual("自訂", saved_vehicle["vehicle_type"])
        app_response = self.client.get("/app")
        body = html.unescape(app_response.data.decode("utf-8"))
        self.assertIn("請先從上方案件按「帶入」", body)
        self.import_case_for_form(
            {
                "case_id": "case-vehicle-option",
                "address": "\u6843\u5712\u5e02\u89c0\u97f3\u5340",
                "case_time_hhmm": "0905",
            }
        )
        app_response = self.client.get("/app")
        body = html.unescape(app_response.data.decode("utf-8"))
        self.assertIn('<option value="新坡96">新坡96 | BPE-5960</option>', body)
        response_body = html.unescape(response.data.decode("utf-8"))
        self.assertIn("BPE-5960", response_body)
        self.assertIn('action="/admin/vehicles/delete"', response_body)

    def test_retired_ambulance_is_absent_from_new_task_and_admin_options(self):
        admin = self.client.get("/admin/vehicles", headers={"Host": "100.114.126.58:8080"})
        self.assertNotIn("新坡91", admin.data.decode("utf-8"))
        self.import_case_for_form({"case_id": "retired-vehicle-options", "case_time_hhmm": "0905"})
        body = html.unescape(self.client.get("/app").data.decode("utf-8"))
        self.assertNotIn('<option value="新坡91">', body)
        for label in ("新坡92", "新坡93", "新坡95"):
            self.assertIn(f'<option value="{label}">', body)

    def test_admin_pages_share_layout_tokens(self):
        vehicle_body = html.unescape(
            self.client.get("/admin/vehicles", headers={"Host": "100.114.126.58:8080"}).data.decode("utf-8")
        )
        disaster_vehicle_body = html.unescape(
            self.client.get(
                "/admin/disaster-vehicles", headers={"Host": "100.114.126.58:8080"}
            ).data.decode("utf-8")
        )
        public_pc_body = html.unescape(self.client.get("/admin/public-pc").data.decode("utf-8"))
        sinposmart_body = html.unescape(self.client.get("/admin/sinposmart").data.decode("utf-8"))

        self.assertIn('href="/static/sinposmart-ui.css"', public_pc_body)
        self.assertIn('href="/static/sinposmart-admin.css"', public_pc_body)
        self.assertIn('class="app-shell"', public_pc_body)
        self.assertNotIn("<style>", public_pc_body)
        for body in (vehicle_body, disaster_vehicle_body, sinposmart_body):
            self.assertIn('href="/static/sinposmart-ui.css"', body)
            self.assertIn('href="/static/sinposmart-workspace.css"', body)
            self.assertIn('class="workspace-page', body)
        shared_columns = (
            "grid-template-columns: minmax(64px, .55fr) minmax(78px, .7fr) minmax(78px, .7fr) "
            "minmax(72px, .62fr) minmax(154px, 1.3fr) minmax(254px, 2.1fr);"
        )
        for body in (vehicle_body, disaster_vehicle_body):
            self.assertIn(shared_columns, body)
            self.assertIn("--vehicle-row-height: 68px;", body)
            self.assertIn("--vehicle-card-height: 300px;", body)
            self.assertIn("grid-template-rows: repeat(3, minmax(68px, auto)) minmax(52px, auto);", body)
            self.assertIn("grid-template-areas:", body)
            self.assertIn("最新里程", body)
            self.assertIn("同步狀態", body)
            self.assertIn(".vehicle-sync .vehicle-value {", body)
            self.assertIn(".mileage-query-button {", body)
            self.assertNotIn('name="vehicle_type"', body)
            self.assertNotIn('data-field="類型"', body)
        self.assertIn(".delete-button { min-width: 72px; min-height: 44px;", vehicle_body)
        self.assertIn("white-space: nowrap;", vehicle_body)

        admin_css = self.client.get("/static/sinposmart-admin.css").data.decode("utf-8")
        self.assertIn('.result-filters[aria-label="執行結果分類"] {', admin_css)
        self.assertIn("grid-template-columns: repeat(2, minmax(0, 1fr));", admin_css)
        self.assertIn('.result-filters[aria-label="執行結果分類"] .result-filter:first-child {', admin_css)
        self.assertIn("grid-column: 1 / -1;", admin_css)

    def test_task_forms_use_shared_workspace_stylesheet(self):
        headers = {"Host": "100.114.126.58:8080"}
        for path in ("/app", "/app/disaster"):
            with self.subTest(path=path):
                body = html.unescape(self.client.get(path, headers=headers).data.decode("utf-8"))
                self.assertIn('href="/static/sinposmart-ui.css"', body)
                version = app_module.package_version()
                self.assertIn(f'href="/static/sinposmart-workspace.css?v={version}"', body)
                self.assertIn(f'src="/static/task-entry-mileages.js?v={version}"', body)
                self.assertIn('class="workspace-page workspace-page--task', body)

    def test_nas_admin_pages_return_to_nas_home(self):
        for path in ("/admin/public-pc", "/admin/sinposmart"):
            with self.subTest(path=path):
                body = html.unescape(
                    self.client.get(path, headers={"Host": "100.114.126.58:8080"}).data.decode("utf-8")
                )
                self.assertIn("返回首頁", body)
                self.assertIn('href="/"', body)
                self.assertNotIn('href="/app">返回首頁', body)

    def test_admin_vehicle_delete_removes_custom_vehicle_only(self):
        nas_headers = {"Host": "100.114.126.58:8080"}
        protected_response = self.client.post(
            "/admin/vehicles/delete",
            data={"label": "新坡95"},
            headers=nas_headers,
            follow_redirects=False,
        )
        protected_body = html.unescape(protected_response.data.decode("utf-8"))

        self.assertEqual(protected_response.status_code, 400)
        self.assertIn("內建救護車不能刪除", protected_body)
        self.assertIn("新坡95", protected_body)

        self.client.post(
            "/admin/vehicles",
            data={"label": "自訂救護車", "ppe_name": "CUSTOM-EMS"},
            headers=nas_headers,
            follow_redirects=False,
        )
        response = self.client.post(
            "/admin/vehicles/delete",
            data={"label": "自訂救護車"},
            headers=nas_headers,
            follow_redirects=False,
        )
        body = html.unescape(response.data.decode("utf-8"))

        self.assertEqual(response.status_code, 200)
        self.assertIn("已刪除 自訂救護車", body)
        app_response = self.client.get("/app")
        self.assertNotIn("自訂救護車", html.unescape(app_response.data.decode("utf-8")))

        builtin_response = self.client.post(
            "/admin/vehicles/delete",
            data={"label": "新坡92"},
            headers=nas_headers,
            follow_redirects=False,
        )
        builtin_body = html.unescape(builtin_response.data.decode("utf-8"))

        self.assertEqual(builtin_response.status_code, 400)
        self.assertIn("內建救護車不能刪除", builtin_body)
        self.assertIn("新坡92", builtin_body)

    def test_admin_event_times_render_taipei_seconds_without_rewriting_history(self):
        cases = (
            ("2026-10-25T11:18:06", "2026-10-25 11:18:06"),
            ("2026-10-25T11:18:06.123456+08:00", "2026-10-25 11:18:06"),
            ("2026-10-25T16:30:10Z", "2026-10-26 00:30:10"),
            ("未提供有效時間", "未提供有效時間"),
        )
        for service in ("ems", "disaster"):
            with self.subTest(service=service):
                task_id = f"event-time-display-{service}"
                for index, (raw_time, _) in enumerate(cases):
                    app_module.upsert_public_pc_report({
                        "task_id": task_id, "event_id": f"{task_id}-{index}",
                        "task": {"task_id": task_id, "service_type": service,
                                 "vehicle": "新坡91" if service == "ems" else "新坡11"},
                        "time": raw_time, "action": "原始測試事件", "status": "display_test",
                        "detail": "保留原始事件內容。",
                    })
                response = self.client.get(f"/admin/{service}")
                self.assertEqual(200, response.status_code)
                labels = re.findall(r'<time class="event-time"[^>]*>(.*?)</time>',
                                    response.get_data(as_text=True))
                for _, expected in cases:
                    self.assertIn(expected, labels)
                stored = app_module.public_pc_report_for_task(task_id)
                self.assertEqual([raw for raw, _ in cases],
                                 [event["time"] for event in stored["events"]])

    def test_admin_public_pc_receives_and_lists_local_task_events(self):
        os.environ["WORKER_TOKEN"] = "test-token"
        worker_headers = {"X-Worker-Token": "test-token"}
        response = self.client.post(
            "/worker/public-pc-task-events",
            headers=worker_headers,
            json={
                "event_id": "evt-1",
                "task_id": "local-task-1",
                "task": {
                    "task_id": "local-task-1",
                    "case_reason": "急病",
                    "case_address": "桃園市觀音區中山路",
                    "vehicle": "新坡91",
                    "driver": "曾彥綸",
                    "case_time": "0830",
                    "return_time": "0910",
                    "patient_summary": "無",
                    "mileage": "54620",
                    "consumables": {"桃-口罩(片)": 2},
                    "disinfection_items": ["擦拭消毒"],
                },
                "user": "8番 曾彥綸 - tyfd01510",
                "synced_account": "8番 曾彥綸 - tyfd01510",
                "site_login_accounts": {
                    "duty_work_log": "8番 曾彥綸 - tyfd01510（任務司機優先）",
                    "vehicle_mileage": "8番 曾彥綸 - tyfd01510（司機帳號優先，失敗一次改同步帳號）",
                    "disinfection": "8番 曾彥綸 - tyfd01510（同步帳號）",
                    "consumables": "8番 曾彥綸 - C123***789（同步帳號）",
                },
                "worker_id": "public-duty-pc",
                "action": "五站登打成功",
                "status": "desktop_fast_completed",
                "detail": "本機快速執行完成。",
                "overall_status": "desktop_fast_completed",
                "site_statuses": {
                    "duty_work_log": {
                        "status": "duty_work_log_saved",
                        "detail": "工作登入帳號：任務司機優先，已保存。",
                        "updated_at": "2026-06-12T14:30:00",
                    },
                    "vehicle_mileage": {
                        "status": "vehicle_mileage_saved",
                        "detail": "里程已保存。",
                        "updated_at": "2026-06-12T14:31:00",
                    },
                    "disinfection": {"status": "disinfection_saved"},
                    "consumables": {"status": "consumables_saved"},
                },
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["ack_id"], "evt-1")
        page = self.client.get("/admin/public-pc")
        body = html.unescape(page.data.decode("utf-8"))
        self.assertIn("SinpoSmart - 救災救護Worker 後台", body)
        self.assertIn('<details class="task-details">', body)
        self.assertIn("<summary>完整事件</summary>", body)
        self.assertIn("任務司機：曾彥綸", body)
        self.assertNotIn("同步帳號：8番 曾彥綸 - tyfd01510", body)
        self.assertIn("各站登打狀態", body)
        for identity, source in (("8番 曾彥綸 - tyfd01510", "任務司機"),
                                 ("8番 曾彥綸 - tyfd01510", "同步帳號"),
                                 ("8番 曾彥綸 - C123***789", "同步帳號")):
            self.assertRegex(body, r'<span class="login-account-value">' + re.escape(identity)
                             + r'</span>\s*<span class="site-account-source">' + source + r'</span>')
        self.assertNotIn('class="site-account-source">出勤人員</span>', body)
        self.assertNotIn("任務司機優先", body)
        self.assertNotIn("司機帳號優先，失敗一次改同步帳號", body)
        self.assertNotIn("回報來源帳號：8番 曾彥綸 - tyfd01510", body)
        self.assertNotIn("公務電腦選取帳號：", body)
        self.assertNotIn("操作人員：", body)
        self.assertNotIn("登入規則：", body)
        self.assertNotIn("工作站登入：", body)
        self.assertNotIn("工作登入帳號：任務司機優先，已保存。", body)
        self.assertNotIn("里程已保存。", body)
        self.assertNotIn("2026-06-12T14:30:00", body)
        self.assertIn("緊急救護-急病 - 桃園市觀音區中山路", body)
        self.assertIn("四站登打成功", body)
        self.assertNotIn("五站登打成功", body)
        self.assertIn("<strong>登打明細</strong>", body)
        self.assertIn(
            "新坡91 / 無 / 出勤 0830 / 返隊 0910 / 曾彥綸 / 54620 / 桃-口罩(片) x2 / 消毒1項",
            body,
        )
        reports = app_module.public_pc_reports()
        self.assertEqual(reports[0]["operator"], "8番 曾彥綸 - tyfd01510")
        self.assertEqual(reports[0]["synced_account"], "8番 曾彥綸 - tyfd01510")
        self.assertEqual(
            reports[0]["site_login_accounts"]["duty_work_log"],
            "8番 曾彥綸 - tyfd01510（任務司機優先）",
        )
        self.assertEqual(
            reports[0]["site_login_accounts"]["consumables"],
            "8番 曾彥綸 - C123***789（同步帳號）",
        )

    def test_admin_public_pc_detail_lists_refusal_fuel_and_volunteer_in_order(self):
        os.environ["WORKER_TOKEN"] = "test-token"
        response = self.client.post(
            "/worker/public-pc-task-events",
            headers={"X-Worker-Token": "test-token"},
            json={
                "event_id": "evt-detail-fields",
                "task_id": "local-task-detail-fields",
                "task": {
                    "task_id": "local-task-detail-fields",
                    "case_reason": "車禍",
                    "case_address": "桃園市觀音區大福路180號",
                    "vehicle": "新坡91",
                    "driver": "曾彥綸",
                    "case_time": "0830",
                    "return_time": "0910",
                    "patient_summary": "男一名",
                    "refusal_summary": "女1名拒送",
                    "mileage": "54620",
                    "fuel_record": {
                        "enabled": True,
                        "quantity": "20.5",
                        "unit_price": "30.1",
                    },
                    "volunteer_assist": True,
                    "volunteer_assist_member_name": "張贊鏡",
                    "consumables": {"桃-口罩(片)": 2},
                    "disinfection_items": ["擦拭消毒"],
                },
                "worker_id": "public-duty-pc",
                "action": "五站登打成功",
                "status": "desktop_fast_completed",
                "detail": "本機快速執行完成。",
                "overall_status": "desktop_fast_completed",
                "site_statuses": {
                    "duty_work_log": {"status": "duty_work_log_saved"},
                    "vehicle_mileage": {"status": "vehicle_mileage_saved"},
                    "fuel_record": {"status": "fuel_record_saved"},
                    "volunteer_assist": {"status": "volunteer_assist_saved"},
                    "consumables": {"status": "consumables_saved"},
                    "disinfection": {"status": "disinfection_saved"},
                },
            },
        )

        self.assertEqual(response.status_code, 200)
        body = html.unescape(self.client.get("/admin/public-pc").data.decode("utf-8"))
        expected = (
            "新坡91 / 男 / 拒送 女1名拒送 / 出勤 0830 / 返隊 0910 / 曾彥綸 / 54620 / "
            "油量 20.5 / 單價 30.1 / 總金額 617 / 協勤人員 張贊鏡 / 桃-口罩(片) x2 / 消毒1項"
        )
        self.assertIn(expected, body)
        self.assertLess(body.index("拒送 女1名拒送"), body.index("出勤 0830"))
        self.assertLess(body.index("54620"), body.index("油量 20.5"))
        self.assertLess(body.index("總金額 617"), body.index("協勤人員 張贊鏡"))
        self.assertLess(body.index("協勤人員 張贊鏡"), body.index("桃-口罩(片) x2"))

    def test_dual_vehicle_pages_show_independent_saved_and_skipped_status(self):
        task = app_module.request_from_form({
            "two_vehicle": "1", "vehicle": "新坡95", "vehicle_2": "新坡92",
            "case_time": "0854", "return_time": "1108", "return_time_2": "1108",
        })
        task.task_id = "dual-vehicle-results"
        app_module.store.create(task)
        payload = app_module.store.get(task.task_id)
        for site_key in ("consumables", "disinfection"):
            payload["site_statuses"][site_key].update(
                status=f"{site_key}_saved",
                vehicle_results={
                    "新坡95": {"status": f"{site_key}_saved"},
                    "新坡92": {"status": "vehicle_record_skipped"},
                },
            )
        payload["overall_status"] = "desktop_fast_completed"
        app_module.store.save_payload(task.task_id, payload)
        for url in ("/admin/public-pc", f"/tasks/{task.task_id}"):
            with self.subTest(url=url):
                page = self.client.get(url)
                self.assertEqual(page.status_code, 200)
                body = page.get_data(as_text=True)
                self.assertRegex(body, r'data-vehicle-result="新坡95"[\s\S]*?完成')
                self.assertRegex(body, r'data-vehicle-result="新坡92"[\s\S]*?無同案紀錄，已略過')
                if url.startswith("/tasks/"):
                    for key in ("consumables", "disinfection"):
                        self.assertIn(f"/tasks/{task.task_id}/sites/{key}/run", body)
                    self.assertIn("結案後補登", body)
        from ambulance_bot.task_store import task_completion_snapshot
        restored = self.store.get(task.task_id)
        for key in ("consumables", "disinfection"):
            self.assertIn(key, task_completion_snapshot(restored)["waiting_site_keys"])
        self.assertEqual(restored["overall_status"], "site_run_completed")
        os.environ["WORKER_TOKEN"] = "0123456789abcdef0123456789abcdef"
        os.environ["DESKTOP_FAST_MODE"] = "auto"
        response = self.client.post(f"/tasks/{task.task_id}/sites/disinfection/run",
                                    base_url="http://100.114.126.58:8080")
        self.assertEqual(response.status_code, 302)
        queued = self.store.get(task.task_id)
        self.assertEqual(queued["worker_queue"]["run_site_key"], "disinfection")
        self.assertEqual(queued["site_statuses"]["disinfection"]["vehicle_results"],
                         payload["site_statuses"]["disinfection"]["vehicle_results"])

    def test_admin_public_pc_shows_two_vehicle_task_entries(self):
        os.environ["WORKER_TOKEN"] = "test-token"
        worker_headers = {"X-Worker-Token": "test-token"}
        response = self.client.post(
            "/worker/public-pc-task-events",
            headers=worker_headers,
            json={
                "event_id": "evt-two-vehicle",
                "task_id": "local-task-two-vehicle",
                "task": {
                    "task_id": "local-task-two-vehicle",
                    "case_reason": "\u6025\u75c5",
                    "case_address": "\u6843\u5712\u5e02\u89c0\u97f3\u5340\u4e2d\u5c71\u8def1\u865f",
                    "case_time": "1024",
                    "vehicle": "\u65b0\u576191",
                    "driver": "\u66fe\u5f65\u7db8",
                    "mileage": "12345",
                    "return_time": "1119",
                    "consumables": {"\u6843-\u53e3\u7f69(\u7247)": 2},
                    "two_vehicle": True,
                    "vehicle_entries": [
                        {
                            "vehicle": "\u65b0\u576191",
                            "driver": "\u66fe\u5f65\u7db8",
                            "mileage": "12345",
                            "return_time": "1119",
                            "patient_summary": "\u7537\u4e00\u540d",
                            "consumables": {"\u6843-\u53e3\u7f69(\u7247)": 2},
                            "disinfection_items": ["\u64e6\u62ed\u6d88\u6bd2", "\u6d88\u6bd2\u5730\u677f"],
                        },
                        {
                            "vehicle": "\u65b0\u576192",
                            "driver": "\u738b\u6631\u52db",
                            "mileage": "23456",
                            "return_time": "1125",
                            "patient_summary": "\u7121",
                            "consumables": {"\u6843-9\u540b\u624b\u5957-L(\u96d9)": 1},
                            "disinfection_items": ["\u64e6\u62ed\u6d88\u6bd2"],
                        },
                    ],
                },
                "action": "\u5efa\u7acb\u4efb\u52d9",
                "status": "created",
            },
        )

        self.assertEqual(response.status_code, 200)
        page = self.client.get("/admin/public-pc")
        body = html.unescape(page.data.decode("utf-8"))

        self.assertIn("1\u8eca", body)
        self.assertIn("2\u8eca", body)
        self.assertIn("\u65b0\u576191 / \u7537 / \u51fa\u52e4 1024 / \u8fd4\u968a 1119 / \u66fe\u5f65\u7db8 / 12345 / \u6843-\u53e3\u7f69(\u7247) x2 / \u6d88\u6bd22\u9805", body)
        self.assertIn("\u65b0\u576192", body)
        self.assertIn("\u65b0\u576192 / \u7121 / \u51fa\u52e4 1024 / \u8fd4\u968a 1125 / \u738b\u6631\u52db / 23456 / \u6843-9\u540b\u624b\u5957-L(\u96d9) x1 / \u6d88\u6bd21\u9805", body)
        self.assertIn("\u738b\u6631\u52db", body)
        self.assertIn("23456", body)
        self.assertIn("\u6843-9\u540b\u624b\u5957-L(\u96d9) x1", body)

    def test_vehicle_reconciliation_is_preserved_and_linked_to_case_entry_status(self):
        task = {
            "task_id": "task-vehicle-reconciliation-display",
            "case_id": "case-vehicle-reconciliation-display",
            "case_reason": "車禍",
            "case_address": "桃園市觀音區大福路180號",
            "case_date": "2026-08-26",
            "case_time": "1959",
            "return_date": "2026-08-26",
            "return_time": "2058",
            "vehicle": "新坡92",
            "driver": "曾彥綸",
            "patient_summary": "男一名",
        }
        resolved_site_statuses = {
            "duty_work_log": {"status": "duty_work_log_saved"},
            "vehicle_mileage": {"status": "vehicle_mileage_saved"},
            "consumables": {
                "status": "consumables_saved",
                "vehicle_reconciliation": {
                    "targets": {
                        "新坡92": {
                            "state": "resolved",
                            "original_vehicle": "新坡92",
                            "selected_vehicle": "新坡93",
                            "candidates": [{"vehicle": "新坡93", "source": "一站通耗材"}],
                        }
                    }
                },
            },
            "disinfection": {
                "status": "disinfection_saved",
                "vehicle_reconciliation": {
                    "targets": {
                        "新坡92": {
                            "state": "resolved",
                            "original_vehicle": "新坡92",
                            "selected_vehicle": "新坡93",
                            "candidates": [{"vehicle": "新坡93", "source": "緊急救護消毒"}],
                        }
                    }
                },
            },
        }
        app_module.upsert_public_pc_report(
            {
                "event_id": "evt-vehicle-reconciliation-resolved",
                "task_id": task["task_id"],
                "task": task,
                "action": "四站登打成功",
                "status": "desktop_fast_completed",
                "overall_status": "desktop_fast_completed",
                "site_statuses": resolved_site_statuses,
            }
        )
        app_module.upsert_public_pc_report(
            {
                "event_id": "evt-vehicle-reconciliation-legacy-overwrite",
                "task_id": task["task_id"],
                "task": task,
                "action": "補正舊版後台重送狀態",
                "status": "desktop_fast_completed_with_errors",
                "overall_status": "desktop_fast_completed_with_errors",
                "site_statuses": {
                    "duty_work_log": {"status": "duty_work_log_saved"},
                    "vehicle_mileage": {"status": "vehicle_mileage_saved"},
                    "consumables": {"status": "consumables_failed"},
                    "disinfection": {"status": "disinfection_failed"},
                },
            }
        )

        report = app_module.public_pc_reports()[0]
        self.assertEqual("success", app_module.public_pc_report_result(report))
        self.assertEqual(
            report["site_statuses"]["consumables"]["status"],
            "consumables_saved",
        )
        self.assertEqual(
            report["site_statuses"]["disinfection"]["status"],
            "disinfection_saved",
        )
        self.assertEqual(
            report["site_statuses"]["consumables"]["vehicle_reconciliation"]["targets"]["新坡92"]["selected_vehicle"],
            "新坡93",
        )
        self.assertEqual(
            app_module.case_entry_status_index("ems")[task["case_id"]],
            ["新坡92", "新坡93"],
        )

        page = self.client.get("/admin/ems")
        body = html.unescape(page.get_data(as_text=True))
        self.assertIn("緊急救護-車禍 - 桃園市觀音區大福路180號", body)
        self.assertIn("替代查找車輛：新坡92 → 新坡93（耗材、消毒）", body)

    def test_legacy_report_reconcile_does_not_downgrade_newer_success(self):
        create_response = self.client.post(
            "/tasks",
            data=self.valid_task_data(
                case_id="case-legacy-reconcile-success",
                vehicle="新坡92",
                case_address="桃園市觀音區大福路180號",
            ),
            follow_redirects=False,
        )
        task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]
        payload = self.store.get(task_id)
        task = payload["task"]
        successful_site_statuses = {
            site_key: {**dict(site), "status": f"{site_key}_saved"}
            for site_key, site in payload["site_statuses"].items()
        }
        app_module.upsert_public_pc_report(
            {
                "event_id": "evt-legacy-reconcile-success",
                "task_id": task_id,
                "task": task,
                "action": "四站登打成功",
                "status": "desktop_fast_completed",
                "overall_status": "desktop_fast_completed",
                "site_statuses": successful_site_statuses,
            }
        )

        stale_payload = dict(payload)
        stale_payload["task_source"] = app_module.PUBLIC_PC_REPORT_RETRY_SOURCE
        stale_payload["overall_status"] = "desktop_fast_completed_with_errors"
        stale_payload["site_statuses"] = {
            site_key: {**dict(site), "status": (
                f"{site_key}_failed"
                if site_key in {"consumables", "disinfection"}
                else f"{site_key}_saved"
            )}
            for site_key, site in payload["site_statuses"].items()
        }
        self.store.save_payload(task_id, stale_payload)

        app_module.reconcile_public_pc_report_retries(app_module.public_pc_reports())

        report = app_module.public_pc_report_for_task(task_id)
        self.assertIsNotNone(report)
        assert report is not None
        self.assertEqual("success", app_module.public_pc_report_result(report))
        self.assertEqual(
            report["site_statuses"]["consumables"]["status"],
            "consumables_saved",
        )
        self.assertEqual(
            report["site_statuses"]["disinfection"]["status"],
            "disinfection_saved",
        )
        local_recovered = self.store.get(task_id)
        self.assertEqual(
            local_recovered["site_statuses"]["consumables"]["status"],
            "consumables_saved",
        )
        self.assertEqual(
            local_recovered["site_statuses"]["disinfection"]["status"],
            "disinfection_saved",
        )

    def test_legacy_report_reconcile_recovers_success_events_after_overwrite(self):
        # Keep this historical recovery fixture within the 14-day retention window.
        class FixtureClock(datetime):
            @classmethod
            def now(cls, tz=None):
                return cls(2026, 8, 27, 12, tzinfo=tz)

        clock_patch = mock.patch.object(app_module, "datetime", FixtureClock)
        clock_patch.start()
        self.addCleanup(clock_patch.stop)
        create_response = self.client.post(
            "/tasks",
            data=self.valid_task_data(
                case_id="case-legacy-reconcile-recovery",
                vehicle="新坡92",
                case_address="桃園市觀音區大福路180號",
            ),
            follow_redirects=False,
        )
        task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]
        payload = self.store.get(task_id)
        stale_payload = dict(payload)
        stale_payload["task_source"] = app_module.PUBLIC_PC_REPORT_RETRY_SOURCE
        stale_payload["overall_status"] = "desktop_fast_completed_with_errors"
        stale_payload["site_statuses"] = {
            site_key: {
                **dict(site),
                "status": (
                    f"{site_key}_failed"
                    if site_key in {"consumables", "disinfection"}
                    else f"{site_key}_saved"
                ),
                "updated_at": "2026-08-24T21:02:06",
            }
            for site_key, site in payload["site_statuses"].items()
        }
        self.store.save_payload(task_id, stale_payload)
        report = {
            "task_id": task_id,
            "title": "緊急救護-車禍 - 桃園市觀音區大福路180號",
            "task": payload["task"],
            "overall_status": "desktop_fast_completed_with_errors",
            "site_statuses": stale_payload["site_statuses"],
            "created_at": "2026-08-24T20:58:28",
            "updated_at": "2026-08-26T23:51:44",
            "events": [
                {
                    "event_id": "old-consumables-failed",
                    "time": "2026-08-24T21:02:06",
                    "action": "一站通耗材 結果",
                    "status": "consumables_failed",
                    "detail": "耗材內容頁找不到符合車輛的紀錄。",
                },
                {
                    "event_id": "old-disinfection-failed",
                    "time": "2026-08-24T21:00:56",
                    "action": "緊急救護消毒 結果",
                    "status": "disinfection_failed",
                    "detail": "消毒紀錄尚未產生。",
                },
                {
                    "event_id": "new-consumables-saved",
                    "time": "2026-08-26T22:50:45",
                    "action": "一站通耗材 結果",
                    "status": "consumables_saved",
                    "detail": "一站通耗材已儲存。",
                },
                {
                    "event_id": "new-disinfection-saved",
                    "time": "2026-08-26T22:51:22",
                    "action": "緊急救護消毒 結果",
                    "status": "desktop_fast_completed",
                    "detail": "緊急救護消毒完成後，所有有效站別皆已完成。",
                },
                {
                    "event_id": f"retry-reconcile:{task_id}",
                    "time": "2026-08-26T23:51:44",
                    "action": app_module.PUBLIC_PC_LEGACY_RECONCILE_ACTION,
                    "status": "failed",
                    "detail": "程式回報失敗，但未能歸類到明確原因。",
                },
            ],
        }
        app_module.write_json_atomic(app_module.public_pc_report_file(), {"tasks": [report]})

        response = self.client.get("/admin/ems")
        body = html.unescape(response.get_data(as_text=True))
        self.assertEqual(response.status_code, 200)
        self.assertIn("四站登打完成", body)
        self.assertNotIn("2 站失敗", body)

        recovered = app_module.public_pc_report_for_task(task_id)
        self.assertIsNotNone(recovered)
        assert recovered is not None
        self.assertEqual("success", app_module.public_pc_report_result(recovered))
        self.assertEqual(
            recovered["site_statuses"]["consumables"]["status"],
            "consumables_saved",
        )
        self.assertEqual(
            recovered["site_statuses"]["disinfection"]["status"],
            "disinfection_saved",
        )
        self.assertTrue(
            any(
                event.get("event_id", "").startswith("success-reconcile:")
                for event in recovered["events"]
            )
        )
        local_recovered = self.store.get(task_id)
        self.assertEqual(
            local_recovered["site_statuses"]["consumables"]["status"],
            "consumables_saved",
        )
        self.assertEqual(
            local_recovered["site_statuses"]["disinfection"]["status"],
            "disinfection_saved",
        )

    def test_legacy_vehicle_reconciliation_events_link_case_entry_status(self):
        task = {
            "task_id": "task-legacy-vehicle-reconciliation",
            "case_id": "case-legacy-vehicle-reconciliation",
            "case_reason": "車禍",
            "case_address": "桃園市觀音區大福路180號",
            "case_date": "2026-08-26",
            "case_time": "1959",
            "return_date": "2026-08-26",
            "return_time": "2058",
            "vehicle": "新坡92",
        }
        app_module.upsert_public_pc_report(
            {
                "event_id": "evt-legacy-vehicle-reconciliation",
                "task_id": task["task_id"],
                "task": task,
                "action": "四站登打部分失敗",
                "status": "desktop_fast_completed_with_errors",
                "overall_status": "desktop_fast_completed_with_errors",
                "site_statuses": {
                    "duty_work_log": {"status": "duty_work_log_saved"},
                    "vehicle_mileage": {"status": "vehicle_mileage_saved"},
                    "consumables": {"status": "consumables_failed"},
                    "disinfection": {"status": "disinfection_failed"},
                },
            }
        )
        report = app_module.public_pc_reports()[0]
        report["events"] = [
            {
                "event_id": "evt-legacy-consumables-selected",
                "status": "consumables_vehicle_candidate_selected",
                "detail": "一站通耗材：同案件不同車輛：系統車輛=新坡92；已選擇查找車輛=新坡93。",
            },
            {
                "event_id": "evt-legacy-disinfection-selected",
                "status": "disinfection_vehicle_candidate_selected",
                "detail": "緊急救護消毒：同案件不同車輛：系統車輛=新坡92；已選擇查找車輛=新坡93。",
            },
        ]
        app_module.write_json_atomic(app_module.public_pc_report_file(), {"tasks": [report]})

        self.assertEqual(
            app_module.case_entry_status_index("ems")[task["case_id"]],
            ["新坡92", "新坡93"],
        )
        body = html.unescape(self.client.get("/admin/ems").get_data(as_text=True))
        self.assertIn("替代查找車輛：新坡92 → 新坡93（耗材、消毒）", body)

    def test_sinposmart_event_api_requires_token(self):
        response = self.client.post("/api/sinposmart/events", json={"event_id": "evt-1"})

        self.assertEqual(response.status_code, 404)

        os.environ["CREDENTIAL_SYNC_TOKEN"] = "sync-token"
        forbidden = self.client.post("/api/sinposmart/events", json={"event_id": "evt-1"})

        self.assertEqual(forbidden.status_code, 403)

    def test_sinposmart_event_api_receives_and_lists_backend_events(self):
        os.environ["CREDENTIAL_SYNC_TOKEN"] = "sync-token"
        fire_day = datetime.now().date().isoformat()
        response = self.client.post(
            "/api/sinposmart/events",
            headers={"X-Credential-Sync-Token": "sync-token"},
            json={
                "event_id": "evt-sinpo-1",
                "occurred_at": f"{fire_day}T09:10:00",
                "record_type": "action_result",
                "actor_no": "8",
                "user_id": "tyfd01510",
                "display_name": "8番 曾彥綸 - tyfd01510",
                "trigger_type": "manual",
                "status": "submitted",
                "item_kind": "工作",
                "item_title": "值班交接",
                "content": "已登打值班交接。",
                "error": "",
                "target": "8番",
                "target_time": "09:10",
                "snapshot": {"actions": [{"title": "值班交接"}], "password": "secret"},
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["ack_id"], "evt-sinpo-1")
        page = self.client.get("/admin/sinposmart")
        body = html.unescape(page.data.decode("utf-8"))

        self.assertIn("SinpoSmart 值班後台", body)
        self.assertIn(fire_day, body)
        self.assertIn("手動", body)
        self.assertIn("8番 曾彥綸", body)
        self.assertNotIn("tyfd01510", body)
        self.assertIn("值班交接", body)
        self.assertNotIn("已登打值班交接。", body)
        self.assertNotIn("secret", body)

    def test_unreturned_cancel_requires_admin_and_matching_workstation_ack(self):
        os.environ["WORKER_TOKEN"] = "test-worker-token"
        os.environ["CREDENTIAL_SYNC_TOKEN"] = "sync-token"
        headers = {"X-Credential-Sync-Token": "sync-token"}
        day = datetime.now().date().isoformat()
        event = {"event_id": "cancel-test-pending", "occurred_at": f"{day}T10:00:00",
                 "record_type": "unreturned_return", "status": "pending",
                 "snapshot": {"queue_id": "queue-cancel", "workstation": "test-pc"}}
        self.assertEqual(self.client.post("/api/sinposmart/events", headers=headers, json=event).status_code, 200)
        form = {"queue_id": "queue-cancel", "fire_day": day,
                "csrf_token": app_module.remote_update_csrf_token(), "admin_token": "wrong"}
        self.assertEqual(self.client.post("/admin/sinposmart/unreturned/cancel", data=form).status_code, 403)
        form["admin_token"] = "test-admin-token"
        self.assertEqual(self.client.post("/admin/sinposmart/unreturned/cancel", data=form).status_code, 302)
        command = app_module.read_unreturned_cancellations()["queue-cancel"]
        self.assertEqual(command["status"], "pending")
        self.assertEqual(self.client.get("/api/sinposmart/remote-update?worker_id=test-pc").status_code, 403)
        other = self.client.get("/api/sinposmart/remote-update?worker_id=other-pc", headers=headers).get_json()
        self.assertEqual(other["unreturned_cancellations"], [])
        received = self.client.get("/api/sinposmart/remote-update?worker_id=test-pc", headers=headers).get_json()
        self.assertEqual(received["unreturned_cancellations"], [command])
        self.assertEqual(self.client.post("/admin/sinposmart/unreturned/cancel", data=form).status_code, 302)
        self.assertEqual(app_module.read_unreturned_cancellations()["queue-cancel"]["request_id"], command["request_id"])
        event.update(event_id="cancel-test-ack", occurred_at=f"{day}T10:01:00", status="cancelled")
        event["snapshot"]["cancellation_id"] = "wrong"
        self.client.post("/api/sinposmart/events", headers=headers, json=event)
        self.assertEqual(app_module.read_unreturned_cancellations()["queue-cancel"]["status"], "pending")
        event["snapshot"]["cancellation_id"] = command["request_id"]
        self.assertEqual(self.client.post("/api/sinposmart/events", headers=headers, json=event).status_code, 200)
        self.assertEqual(app_module.read_unreturned_cancellations()["queue-cancel"]["status"], "cancelled")
        body = self.client.get(f"/admin/sinposmart?fire_day={day}").data.decode("utf-8")
        self.assertIn("人工取消", body)
        self.assertEqual(self.client.post("/admin/sinposmart/unreturned/cancel", data=form).status_code, 409)

    def test_sinposmart_admin_distinguishes_waiting_person_retry_handler_and_planned_handoff(self):
        os.environ["CREDENTIAL_SYNC_TOKEN"] = "sync-token"
        os.environ["WORKER_TOKEN"] = "fixture-cancel-token"
        fire_day = datetime.now().date().isoformat()
        response = self.client.post("/api/sinposmart/events", headers={"X-Credential-Sync-Token": "sync-token"}, json={
            "event_id": "unreturned-distinct-handler", "occurred_at": f"{fire_day}T11:18:10",
            "record_type": "unreturned_return", "trigger_type": "recovery", "status": "retrying",
            "item_kind": "出入", "item_title": "值退", "target": "9番 待返隊", "target_time": "10:00",
            "snapshot": {"queue_id": "queue-handler-distinct", "blocked_actor_no": "9", "last_owner_actor_no": "16",
                "workstation": "TEST-DUTY-PC", "unreturned_entry_at": f"{fire_day}T09:35:00",
                "known_departures": {"9": f"{fire_day}T09:35:00"}, "handoff": {
                    "outgoing_person": "9番 待返隊", "scheduled_incoming_person": "16番 表定接班",
                    "actual_incoming_person": "16番 表定接班"}},
        })
        self.assertEqual(response.status_code, 200)
        stored_path = app_module.sinposmart_store().path_for_day(fire_day)
        stored_before = stored_path.read_bytes()
        body = html.unescape(self.client.get("/admin/sinposmart?fire_day=" + fire_day).get_data(as_text=True))
        self.assertIn("待返隊：9番", body)
        self.assertIn("處理人：16番", body)
        self.assertIn("自動重查", body)
        self.assertIn("最新回報：", body)
        self.assertNotIn("實際接班：16番 表定接班", body)
        self.assertNotIn("已確認返隊", body)
        self.assertNotIn("自動返隊確認", body)
        self.assertIn('name="queue_id" value="queue-handler-distinct"', body)
        self.assertEqual(stored_path.read_bytes(), stored_before)

    def test_sinposmart_admin_shows_active_unreturned_return_card(self):
        os.environ["CREDENTIAL_SYNC_TOKEN"] = "sync-token"
        fire_day = datetime.now().date().isoformat()
        response = self.client.post(
            "/api/sinposmart/events",
            headers={"X-Credential-Sync-Token": "sync-token"},
            json={
                "event_id": "evt-unreturned-return-active",
                "occurred_at": f"{fire_day}T09:10:00",
                "record_type": "unreturned_return",
                "actor_no": "11",
                "display_name": "11番 測試員",
                "trigger_type": "recovery",
                "status": "retrying",
                "item_kind": "出入",
                "item_title": "出 / 退勤",
                "target": "08番 外勤人員",
                "target_time": "09:10",
                "snapshot": {
                    "queue_id": "queue-test-active",
                    "first_paused_at": f"{fire_day}T08:00:00",
                    "last_attempt_at": f"{fire_day}T09:10:00",
                    "next_retry_at": f"{fire_day}T09:20:00",
                    "expires_at": f"{fire_day}T23:00:00",
                    "last_owner_actor_no": "11",
                    "retry_interval_minutes": 10,
                    "password": "secret",
                },
            },
        )

        self.assertEqual(response.status_code, 200)
        body = html.unescape(self.client.get("/admin/sinposmart").data.decode("utf-8"))

        self.assertIn('<details class="section" aria-label="未返隊處理歷程" open>', body)
        self.assertNotIn('<section class="summary-card unreturned-return-card"', body)
        self.assertIn("待處理 1 筆", body)
        self.assertIn("09:10｜出入｜出 / 退勤｜08番 外勤人員", body)
        self.assertIn("重新確認中", body)
        self.assertIn("間隔：10 分鐘", body)
        self.assertNotIn("原值退 未提供", body)
        self.assertNotIn("表定接班 未提供", body)
        self.assertNotIn("secret", body)

    def test_sinposmart_admin_keeps_resolved_unreturned_handoff_history_with_confirmation_source(self):
        os.environ["CREDENTIAL_SYNC_TOKEN"] = "sync-token"
        headers = {"X-Credential-Sync-Token": "sync-token"}
        fire_day = datetime.now().date().isoformat()
        events = [
            {
                "event_id": "evt-unreturned-history-pending",
                "occurred_at": f"{fire_day}T10:00:00",
                "record_type": "unreturned_return",
                "actor_no": "7",
                "trigger_type": "due",
                "status": "pending",
                "item_kind": "出入",
                "item_title": "值班交接",
                "target": "7番 原值退",
                "target_time": "10:00",
                "snapshot": {
                    "queue_id": "queue-handoff-history",
                    "first_paused_at": f"{fire_day}T10:00:00",
                    "last_attempt_at": f"{fire_day}T10:00:00",
                    "handoff": {
                        "original_handoff_time": "10:00",
                        "outgoing_person": "7番 原值退",
                        "scheduled_incoming_person": "8番 表定接班",
                        "actual_incoming_person": "8番 表定接班",
                    },
                },
            },
            {
                "event_id": "evt-unreturned-history-retrying",
                "occurred_at": f"{fire_day}T10:10:00",
                "record_type": "unreturned_return",
                "actor_no": "7",
                "trigger_type": "recovery",
                "status": "retrying",
                "item_kind": "出入",
                "item_title": "值班交接",
                "target": "7番 原值退",
                "target_time": "10:00",
                "snapshot": {"queue_id": "queue-handoff-history"},
            },
            {
                "event_id": "evt-unreturned-history-resolved",
                "occurred_at": f"{fire_day}T12:41:00",
                "record_type": "unreturned_return",
                "actor_no": "7",
                "trigger_type": "manual",
                "status": "resolved",
                "item_kind": "出入",
                "item_title": "值班交接",
                "target": "7番 原值退",
                "target_time": "12:41",
                "snapshot": {
                    "queue_id": "queue-handoff-history",
                    "first_paused_at": f"{fire_day}T10:00:00",
                    "last_attempt_at": f"{fire_day}T12:41:00",
                    "handoff": {
                        "original_handoff_time": "10:00",
                        "outgoing_person": "7番 原值退",
                        "scheduled_incoming_person": "8番 表定接班",
                        "actual_incoming_person": "16番 實際接班",
                        "bridge_at": f"{fire_day}T12:41:00",
                        "skipped_scheduled_people": "8番 表定接班",
                        "actual_incoming_people": "16番 實際接班",
                    },
                },
            },
        ]
        for event in events:
            response = self.client.post("/api/sinposmart/events", headers=headers, json=event)
            self.assertEqual(response.status_code, 200)

        stored_path = app_module.sinposmart_store().path_for_day(fire_day)
        stored_before = stored_path.read_bytes()
        body = html.unescape(self.client.get("/admin/sinposmart").data.decode("utf-8"))
        self.assertEqual(stored_path.read_bytes(), stored_before)

        self.assertIn("待處理 0 筆", body)
        self.assertIn("未返隊處理歷程", body)
        self.assertIn("10:00｜出入｜值班交接｜7番 原值退", body)
        self.assertIn("原排定值退：7番 原值退", body)
        self.assertIn("原排定接班：8番 表定接班", body)
        self.assertIn("實際接班：16番 實際接班", body)
        self.assertIn("略過的表定接班：8番 表定接班", body)
        self.assertIn("自動偵測未返隊", body)
        self.assertIn("自動重查", body)
        self.assertIn("手動重查", body)
        history = re.search(
            r'<details\b(?P<attributes>[^>]*)>\s*'
            r'<summary[^>]*>完整確認歷程（3 筆）</summary>'
            r'(?P<transitions>.*?)</details>', body, re.S,
        )
        self.assertIsNotNone(history)
        self.assertNotRegex(history.group("attributes"), r'\bopen\b')
        transitions = history.group("transitions")
        self.assertLess(transitions.index(f"{fire_day} 10:00:00"), transitions.index(f"{fire_day} 10:10:00"))
        self.assertLess(transitions.index(f"{fire_day} 10:10:00"), transitions.index(f"{fire_day} 12:41:00"))
        self.assertIn(f'datetime="{fire_day}T10:00:00"', transitions)
        self.assertIn(f'datetime="{fire_day}T12:41:00"', transitions)
        compact = body.replace(history.group(0), "")
        self.assertIn("跨班接續完成", compact)
        self.assertNotIn("已確認返隊", compact)
        self.assertIn(f'<time class="event-time" datetime="{fire_day}T12:41:00">最新回報：{fire_day} 12:41:00</time>', compact)
        self.assertEqual(compact.count("最新回報："), 1)
        self.assertIn(f"首次暫停：{fire_day} 10:00:00", compact)
        self.assertIn(f"最後結果：{fire_day} 12:41:00", compact)
        self.assertNotIn("自動偵測未返隊", compact)
        self.assertNotIn("自動返隊確認", compact)

    def test_sinposmart_admin_marks_legacy_unreturned_history_without_fake_handoff_people(self):
        os.environ["CREDENTIAL_SYNC_TOKEN"] = "sync-token"
        fire_day = datetime.now().date().isoformat()
        response = self.client.post(
            "/api/sinposmart/events",
            headers={"X-Credential-Sync-Token": "sync-token"},
            json={
                "event_id": "evt-unreturned-history-legacy",
                "occurred_at": f"{fire_day}T10:00:02",
                "record_type": "unreturned_return",
                "actor_no": "17",
                "trigger_type": "due",
                "status": "resolved",
                "snapshot": {
                    "queue_id": "queue-handoff-legacy",
                    "first_paused_at": f"{fire_day}T10:00:02",
                },
            },
        )

        self.assertEqual(response.status_code, 200)
        body = html.unescape(self.client.get("/admin/sinposmart").data.decode("utf-8"))

        self.assertIn("10:00｜未返隊｜舊版事件未提供勤務明細", body)
        self.assertIn("舊版公務電腦上傳的勤務明細不完整", body)
        self.assertNotIn("原值退 未提供", body)
        self.assertNotIn("表定接班 未提供", body)

    def test_sinposmart_admin_shows_worker_credential_sync_without_account_or_password(self):
        worker_token = "0123456789abcdef0123456789abcdef"
        os.environ["CREDENTIAL_SYNC_TOKEN"] = "sync-token"
        os.environ["WORKER_TOKEN"] = worker_token
        fire_day = datetime.now().date().isoformat()
        headers = {"X-Credential-Sync-Token": "sync-token"}
        login = self.client.post(
            "/api/sinposmart/events",
            headers=headers,
            json={
                "event_id": "evt-sync-card-login",
                "occurred_at": f"{fire_day}T09:10:00",
                "record_type": "login",
                "status": "ok",
                "actor_no": "8",
                "display_name": "8番 王小明",
            },
        )
        sync_payload = self.credential_sync_payload() | {
            "accounts": [
                {"actor_no": "26", "name": "楊紹文", "user_id": "user26", "password": "pass26"},
                {"actor_no": "8", "name": "王小明", "user_id": "user8", "password": "pass8"},
            ],
        }
        queued = self.client.post("/api/credential-sync", json=sync_payload, headers=headers)
        saved = self.client.post(
            "/worker/credential-sync/sync-test-1/ack",
            json={"status": "saved", "detail": "saved"},
            headers={"X-Worker-Token": worker_token},
        )

        self.assertEqual(login.status_code, 200)
        self.assertEqual(queued.status_code, 200)
        self.assertEqual(saved.status_code, 200)
        status_text = app_module.credential_sync_status_file().read_text(encoding="utf-8")
        success_page = html.unescape(self.client.get("/admin/sinposmart").data.decode("utf-8"))
        self.assertLess(success_page.index("登入狀態"), success_page.index("Worker 帳密同步"))
        self.assertLess(success_page.index("Worker 帳密同步"), success_page.index("背景資料比對快照"))
        self.assertLess(success_page.index("王小明"), success_page.index("楊紹文"))
        self.assertIn("王小明", success_page)
        self.assertIn("楊紹文", success_page)
        self.assertIn(f"最後登入：{fire_day}T09:10:00", success_page)
        self.assertIn("近 7 個消防日無登入紀錄", success_page)
        self.assertIn("成功", success_page)
        self.assertNotIn("user8", success_page)
        self.assertNotIn("pass8", success_page)
        self.assertNotIn("user26", success_page)
        self.assertNotIn("pass26", success_page)
        self.assertNotIn("user8", status_text)
        self.assertNotIn("pass8", status_text)
        self.assertNotIn("user26", status_text)
        self.assertNotIn("pass26", status_text)

        failed_payload = self.credential_sync_payload() | {
            "sync_code": "sync-test-2",
            "accounts": [{"actor_no": "8", "name": "李大文", "user_id": "user8b", "password": "pass8b"}],
        }
        queued_again = self.client.post("/api/credential-sync", json=failed_payload, headers=headers)
        failed = self.client.post(
            "/worker/credential-sync/sync-test-2/ack",
            json={"status": "failed", "detail": "disk busy"},
            headers={"X-Worker-Token": worker_token},
        )
        failed_page = html.unescape(self.client.get("/admin/sinposmart").data.decode("utf-8"))

        self.assertEqual(queued_again.status_code, 200)
        self.assertEqual(failed.status_code, 200)
        self.assertIn("王小明", failed_page)
        self.assertIn("楊紹文", failed_page)
        self.assertIn("李大文", failed_page)
        self.assertIn("最後登入：", failed_page)
        self.assertIn("失敗", failed_page)
        self.assertNotIn("user8b", failed_page)
        self.assertNotIn("pass8b", failed_page)

    def test_sinposmart_admin_reports_duty_pc_save_status_independently_of_worker_ack(self):
        worker_token = "0123456789abcdef0123456789abcdef"
        os.environ["CREDENTIAL_SYNC_TOKEN"] = "sync-token"
        os.environ["WORKER_TOKEN"] = worker_token
        self.client.post(
            "/api/sinposmart/events", headers={"X-Credential-Sync-Token": "sync-token"},
            json={"event_id": "save-state-login", "occurred_at": datetime.now().isoformat(timespec="seconds"),
                  "record_type": "login", "status": "ok", "actor_no": "1", "display_name": "1番 測試同仁0"},
        )
        states = [("saved", "已儲存"), ("not_saved", "未儲存"), ("failed", "儲存失敗"), (None, "未回報")]
        payload = self.credential_sync_payload() | {
            "accounts": [
                {"actor_no": str(index + 1), "name": f"測試同仁{index}", "user_id": f"private-user-{index}",
                 "password": f"private-password-{index}", **({"duty_pc_save_status": state} if state else {})}
                for index, (state, _label) in enumerate(states)
            ],
        }
        queued = self.client.post("/api/credential-sync", json=payload, headers={"X-Credential-Sync-Token": "sync-token"})
        self.assertEqual(queued.status_code, 200)
        before_ack = app_module.credential_sync_admin_view()["accounts"]
        self.assertEqual([row["duty_pc_save_label"] for row in before_ack], [label for _state, label in states])
        self.assertTrue(all(row["last_status"] == "pending" for row in before_ack))
        saved = self.client.post(
            "/worker/credential-sync/sync-test-1/ack", json={"status": "saved", "detail": "saved"},
            headers={"X-Worker-Token": worker_token},
        )
        self.assertEqual(saved.status_code, 200)
        after_ack = app_module.credential_sync_admin_view()["accounts"]
        self.assertEqual([row["duty_pc_save_label"] for row in after_ack], [label for _state, label in states])
        self.assertTrue(all(row["last_status"] == "saved" for row in after_ack))
        body = html.unescape(self.client.get("/admin/sinposmart").data.decode("utf-8"))
        raw_status = app_module.credential_sync_status_file().read_text(encoding="utf-8")
        for _state, label in states:
            self.assertTrue(f"值班台：{label}" in body, f"後台未顯示值班台狀態：{label}")
        self.assertTrue("Worker：成功" in body)
        for index in range(len(states)):
            for private in (f"private-user-{index}", f"private-password-{index}"):
                self.assertNotIn(private, body)
                self.assertNotIn(private, raw_status)

    def test_legacy_sync_does_not_reuse_previous_duty_pc_saved_claim(self):
        os.environ["CREDENTIAL_SYNC_TOKEN"] = "sync-token"
        os.environ["WORKER_TOKEN"] = "0123456789abcdef0123456789abcdef"
        headers = {"X-Credential-Sync-Token": "sync-token"}
        account = {"actor_no": "7", "name": "測試同仁", "user_id": "private-user", "password": "private-password"}
        for index, extra in enumerate(({"duty_pc_save_status": "saved"}, {}, {"duty_pc_save_status": "untrusted-private-value"})):
            response = self.client.post(
                "/api/credential-sync", headers=headers,
                json=self.credential_sync_payload() | {"sync_code": f"status-{index}", "accounts": [account | extra]},
            )
            self.assertEqual(response.status_code, 200)
            row = app_module.credential_sync_admin_view()["accounts"][0]
            self.assertEqual(row["duty_pc_save_status"], "saved" if index == 0 else "unknown")
        raw = app_module.credential_sync_status_file().read_text(encoding="utf-8")
        self.assertNotIn("untrusted-private-value", raw)

    def _notice_view_fixture(self, **changes):
        view = {
            "date": "2026-10-22", "sources": [{"workstation": "SP-76F413", "selected": True}],
            "calendar_days": ["2026-10-24", "2026-10-23", "2026-10-22", "2026-10-21", "2026-10-20",
                              "2026-10-19", "2026-10-18"],
            "workstation": "SP-76F413", "count_known": True, "today_count": 5,
            "shift_count": 2, "shift_label": "14-16", "state": "success",
            "status_label": "檢查正常", "status_class": "complete",
            "last_reported_at": "2026-10-22T15:48:05+08:00",
            "last_checked_at": "2026-10-22T15:48:05+08:00",
            "last_success_at": "2026-10-22T15:48:05+08:00",
            "last_received_at": "2026-10-22T15:45:00+08:00", "last_received_count": 2,
            "next_check_at": "2026-10-22T15:51:00+08:00", "error": "", "parts_complete": True,
            "spreadsheet_url": "/admin/sinposmart/notices/spreadsheet?notice_day=2026-10-22",
            "records": [{"key": "a" * 64, "subject": "通報主旨 <script>alert(1)</script>",
                         "received_at": "2026-10-22T15:45:00+08:00", "read_state": "pending",
                         "write_confirmed": True, "write_label": "簽收：佳諭", "read_label": "待確認",
                         "write_detail": "已確認入表", "read_detail": "已讀待確認"}],
            "history": [],
        }
        view.update(changes)
        return view

    def test_sinposmart_notice_section_is_visible_without_duty_records_and_escapes_subject(self):
        store = app_module.sinposmart_store()
        view = self._notice_view_fixture()
        with mock.patch.object(app_module, "sinposmart_store", return_value=store), \
                mock.patch.object(store, "notice_view", return_value=view, create=True):
            body = self.client.get("/admin/sinposmart").data.decode("utf-8")
        self.assertIn('aria-label="已收通報"', body)
        self.assertIn("當班已收 2 則", body)
        self.assertIn("今日累積 5 則", body)
        self.assertIn("曆日", body)
        self.assertIn("SP-76F413", body)
        self.assertIn('<th scope="col">入表確認</th>', body)
        self.assertIn('<td title="已確認入表">簽收：佳諭</td><td title="已讀待確認">待確認</td>', body)
        self.assertIn('record.write_detail', body)
        self.assertIn('record.read_detail', body)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", body)
        self.assertNotIn("<script>alert(1)</script>", body)
        self.assertIn('id="notice-history"', body)
        self.assertNotIn('id="notice-history" open', body)
        section = re.search(r'<details\b([^>]*)id="notice-section"([^>]*)>\s*<summary class="section-head">(.*?)</summary>', body, re.S)
        self.assertIsNotNone(section)
        self.assertNotRegex(section.group(1) + section.group(2), r'\bopen\b')
        self.assertIn('id="notice-counts"', section.group(3))
        self.assertIn('id="notice-status"', section.group(3))
        self.assertIn('<h3 class="notice-records-heading">通報紀錄', body)

    def test_sinposmart_notice_unknown_counts_do_not_render_fake_zero_or_success(self):
        store = app_module.sinposmart_store()
        view = self._notice_view_fixture(state="unknown", status_label="尚無回報", status_class="",
                                         today_count=0, shift_count=0, count_known=False,
                                         records=[], last_checked_at="", last_received_at="")
        with mock.patch.object(app_module, "sinposmart_store", return_value=store), \
                mock.patch.object(store, "notice_view", return_value=view, create=True):
            body = self.client.get("/admin/sinposmart").data.decode("utf-8")
        self.assertIn("尚無回報", body)
        self.assertIn("今日累積待確認", body)
        self.assertNotIn("今日累積 0 則", body)
        self.assertIn("尚未取得檢查回報", body)

    def test_sinposmart_notice_summary_keeps_shift_before_counts_and_date_in_details(self):
        store = app_module.sinposmart_store()
        view = self._notice_view_fixture(shift_label="18:00–20:00", shift_count=1, today_count=12)
        with mock.patch.object(app_module, "sinposmart_store", return_value=store), \
                mock.patch.object(store, "notice_view", return_value=view):
            body = self.client.get("/admin/sinposmart").get_data(as_text=True)
        section = re.search(r'<details\b([^>]*\bid="notice-section"[^>]*)>\s*'
                            r'<summary class="section-head">(.*?)</summary>', body, re.S)
        self.assertIsNotNone(section)
        self.assertNotRegex(section.group(1), r'\bopen\b')
        summary = section.group(2)
        self.assertLess(summary.index("已收通報"), summary.index('id="notice-shift"'))
        self.assertLess(summary.index('id="notice-shift"'), summary.index('id="notice-counts"'))
        self.assertIn('id="notice-shift">18:00-20:00</span>', summary)
        self.assertIn("當班已收 1 則", summary)
        self.assertIn("今日累積 12 則", summary)
        self.assertIn('id="notice-status"', summary)
        self.assertNotIn('class="section-note notice-meta"', body)
        self.assertEqual(body.count('id="notice-date"'), 1)
        status = re.search(r'<details\b[^>]*class="[^"]*notice-status-details[^>]*>(.*?)</details>', body, re.S)
        self.assertIsNotNone(status)
        self.assertIn('id="notice-date"', status.group(1))

    def test_sinposmart_notice_inner_cards_share_disclosure_structure(self):
        store = app_module.sinposmart_store()
        view = self._notice_view_fixture(history=[{
            "state": "failed", "reported_at": "2026-10-22T15:50:00+08:00",
            "status_label": "收取失敗", "error": "連線中斷",
        }])
        with mock.patch.object(app_module, "sinposmart_store", return_value=store), \
                mock.patch.object(store, "notice_view", return_value=view):
            body = self.client.get("/admin/sinposmart").get_data(as_text=True)
        for card_class, title in (("notice-password", "密碼設定"),
                                  ("notice-status-details", "收取狀態"),
                                  ("notice-problem-history", "異常紀錄")):
            with self.subTest(card=card_class):
                card = re.search(r'<details\b(?P<attrs>[^>]*class="[^"]*\b' + card_class
                                 + r'\b[^>]*?)>(?P<content>.*?)</details>', body, re.S)
                self.assertIsNotNone(card)
                self.assertIn("notice-detail-card", card.group("attrs"))
                self.assertNotRegex(card.group("attrs"), r'\b(?:open|hidden)\b')
                self.assertRegex(card.group("content"), r'<summary\b[^>]*>.*?' + title)
                self.assertRegex(card.group("content"), r'<div\b[^>]*class="[^"]*notice-detail-content')

    def test_notice_manual_collection_displays_publication_time_and_separate_login_check(self):
        store = app_module.sinposmart_store()
        view = self._notice_view_fixture(manual_count=1, authentication_label="本輪列表身分已驗證",
            scan_verified_at="2026-10-25T09:00:00+08:00", coverage_label="公布日期補查：2026-10-23 至 2026-10-25（含已讀）",
            records=[{"subject": "人工通報", "published_at": "2026-10-24T22:30:00+08:00", "received_at": "",
                      "write_label": "手動收取", "read_label": "網站已讀（無自動入表收據）"}])
        with mock.patch.object(app_module, "sinposmart_store", return_value=store), \
                mock.patch.object(store, "notice_view", return_value=view, create=True):
            body = self.client.get("/admin/sinposmart").data.decode("utf-8")
        self.assertIn("公布時間", body)
        self.assertIn("2026-10-24 22:30:00", body)
        self.assertIn("手動收取", body)
        self.assertIn("本輪列表身分已驗證", body)
        self.assertIn("是否入表請以試算表為準", body)

    def test_sinposmart_notice_problem_history_is_collapsed_with_latest_summary_and_escaped_rows(self):
        store = app_module.sinposmart_store()
        problems = [
            {"state": "failed", "reported_at": "2026-10-22T15:50:00+08:00",
             "status_label": "收取失敗 <b>notice-status-xss</b>",
             "error": "連線 <script>notice-history-xss()</script>"},
            {"state": "partial", "reported_at": "2026-10-22T15:47:00+08:00",
             "status_label": "部分完成", "error": "已讀仍待確認"},
            {"state": "uncertain", "reported_at": "2026-10-22T15:44:00+08:00",
             "status_label": "收取結果待確認", "error": "收據尚未確認"},
            {"state": "missing_credentials", "reported_at": "2026-10-22T15:41:00+08:00",
             "status_label": "尚未設定通報帳密", "error": "請先設定通報帳號"},
            {"state": "waiting", "reported_at": "2026-10-22T15:38:00+08:00",
             "status_label": "等待收取", "error": ""},
        ]
        history = [
            {"state": "success", "reported_at": "2026-10-22T15:52:00+08:00",
             "status_label": "success-not-a-problem", "error": ""},
            {"state": "running", "reported_at": "2026-10-22T15:51:00+08:00",
             "status_label": "running-not-a-problem", "error": ""},
            *problems,
        ]
        with mock.patch.object(app_module, "sinposmart_store", return_value=store), \
                mock.patch.object(store, "notice_view", return_value=self._notice_view_fixture(history=history)), \
                mock.patch.object(app_module, "sinposmart_admin_version_info", return_value={}):
            response = self.client.get("/admin/sinposmart")
        self.assertEqual(response.status_code, 200)
        body = response.get_data(as_text=True)
        details = re.search(r'<details\b(?P<attributes>[^>]*\bid="notice-problem-history"[^>]*)>'
                            r'(?P<content>.*?)</details>', body, re.S)
        self.assertIsNotNone(details)
        self.assertNotRegex(details.group("attributes"), r'\b(?:open|hidden)\b')
        summary = re.search(r'<summary\b[^>]*\bid="notice-problem-summary"[^>]*>(.*?)</summary>',
                            details.group("content"), re.S)
        self.assertIsNotNone(summary)
        summary_text = " ".join(html.unescape(re.sub(r"<[^>]*>", "", summary.group(1))).split())
        self.assertEqual(summary_text, "異常紀錄（5 筆）")
        rows = re.search(r'<div\b[^>]*\bid="notice-problems"[^>]*>(.*?)</div>',
                         details.group("content"), re.S)
        self.assertIsNotNone(rows)
        self.assertEqual(len(re.findall(r"<p\b", rows.group(1))), len(problems))
        for entry in problems:
            self.assertIn(entry["reported_at"].replace("T", " ").replace("+08:00", ""), rows.group(1))
            self.assertIn(html.escape(entry["status_label"]), rows.group(1))
            self.assertIn(html.escape(entry["error"]), rows.group(1))
        self.assertLess(rows.group(1).index("15:50:00"), rows.group(1).index("15:38:00"))
        self.assertNotIn("success-not-a-problem", details.group("content"))
        self.assertNotIn("running-not-a-problem", details.group("content"))
        self.assertNotIn("<script>notice-history-xss()</script>", details.group("content"))
        self.assertNotIn("<b>notice-status-xss</b>", details.group("content"))

    def test_sinposmart_notice_problem_history_is_hidden_without_problems(self):
        store = app_module.sinposmart_store()
        success = {"state": "success", "reported_at": "2026-10-22T15:52:00+08:00",
                   "status_label": "success-not-a-problem", "error": ""}
        running = {"state": "running", "reported_at": "2026-10-22T15:51:00+08:00",
                   "status_label": "running-not-a-problem", "error": ""}
        for history in ([], [success], [running], [success, running]):
            with self.subTest(history=history), \
                    mock.patch.object(app_module, "sinposmart_store", return_value=store), \
                    mock.patch.object(store, "notice_view", return_value=self._notice_view_fixture(history=history)), \
                    mock.patch.object(app_module, "sinposmart_admin_version_info", return_value={}):
                response = self.client.get("/admin/sinposmart")
            self.assertEqual(response.status_code, 200)
            details = re.search(r'<details\b(?P<attributes>[^>]*\bid="notice-problem-history"[^>]*)>'
                                r'(?P<content>.*?)</details>', response.get_data(as_text=True), re.S)
            self.assertIsNotNone(details)
            self.assertRegex(details.group("attributes"), r'\bhidden\b')
            self.assertNotRegex(details.group("attributes"), r'\bopen\b')
            rows = re.search(r'<div\b[^>]*\bid="notice-problems"[^>]*>(.*?)</div>',
                             details.group("content"), re.S)
            self.assertIsNotNone(rows)
            self.assertNotRegex(rows.group(1), r"<p\b")
            self.assertNotIn("success-not-a-problem", rows.group(1))
            self.assertNotIn("running-not-a-problem", rows.group(1))

    def test_sinposmart_notice_manual_verification_does_not_claim_missing_original_is_read(self):
        store = app_module.sinposmart_store()
        view = self._notice_view_fixture(state="reviewed", status_label="已核對，1則原件未找到", status_class="",
            verification_checked_at="2026-10-22T19:00:00+08:00", verified_read_count=33,
            original_not_found_count=1, verification_note="本次主旨搜尋未找到原件；疑似撤回或重發，尚未證實。")
        with mock.patch.object(app_module, "sinposmart_store", return_value=store), \
                mock.patch.object(store, "notice_view", return_value=view):
            body = self.client.get("/admin/sinposmart").data.decode("utf-8")
        self.assertIn('id="notice-verification"', body)
        self.assertIn("已讀核實 33 則，原件未找到 1 則", body)
        self.assertIn("疑似撤回或重發，尚未證實", body)
        self.assertIn('verification_checked_at', body)
        self.assertNotIn("34 則全部已讀", body)

    def test_sinposmart_notice_health_reuses_readonly_poll_and_preserves_calendar_source_filters(self):
        store = app_module.sinposmart_store()
        with mock.patch.object(app_module, "sinposmart_store", return_value=store), \
                mock.patch.object(store, "notice_view", return_value=self._notice_view_fixture(), create=True) as query:
            response = self.client.get("/api/sinposmart/health?notice_day=2026-10-21&notice_workstation=SP-76F413")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["notice_collection"]["today_count"], 5)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertEqual(query.call_args.args[0], "2026-10-21")
        self.assertEqual(query.call_args.kwargs["workstation"], "SP-76F413")

    def test_sinposmart_notice_calendar_is_independent_of_fire_day(self):
        store = app_module.sinposmart_store()
        with mock.patch.object(app_module, "sinposmart_store", return_value=store), \
                mock.patch.object(store, "notice_view", return_value=self._notice_view_fixture(), create=True) as query:
            self.client.get("/admin/sinposmart?fire_day=2026-10-20&notice_day=2026-10-22")
        self.assertEqual(query.call_args.args[0], "2026-10-22")

    def test_sinposmart_fire_day_navigation_preserves_notice_calendar_and_source(self):
        from urllib.parse import parse_qs, urlsplit
        store = app_module.sinposmart_store()
        store.upsert_event({"record_type": "login", "status": "ok", "occurred_at": datetime.now().isoformat()})
        view = self._notice_view_fixture(date="2026-10-21", workstation="PC-B")
        with mock.patch.object(app_module, "sinposmart_store", return_value=store), \
                mock.patch.object(store, "notice_view", return_value=view):
            body = self.client.get("/admin/sinposmart?notice_day=2026-10-21&notice_workstation=PC-B").data.decode("utf-8")
        nav = re.search(r'<nav\b[^>]*aria-label="消防日"[^>]*>(.*?)</nav>', body, re.S)
        self.assertIsNotNone(nav)
        self.assertLess(body.index('id="notice-section"'), nav.start())
        link = re.search(r'class="button day-link[^\"]*" href="([^\"]+)"', nav.group(1))
        self.assertIsNotNone(link)
        query = parse_qs(urlsplit(html.unescape(link.group(1))).query)
        self.assertEqual(query.get("notice_day"), ["2026-10-21"])
        self.assertEqual(query.get("notice_workstation"), ["PC-B"])

    def test_sinposmart_notice_day_links_preserve_fire_day_source_and_selected_civil_day(self):
        from urllib.parse import parse_qs, urlsplit
        store = app_module.sinposmart_store()
        view = self._notice_view_fixture(date="2026-10-21", workstation="PC-B")
        with mock.patch.object(app_module, "sinposmart_store", return_value=store), \
                mock.patch.object(store, "notice_view", return_value=view):
            body = self.client.get("/admin/sinposmart?fire_day=2026-10-20&notice_day=2026-10-21&notice_workstation=PC-B").get_data(as_text=True)
        nav = re.search(r'<nav\b(?P<attributes>[^>]*\bid="notice-day-nav"[^>]*)>(?P<links>.*?)</nav>', body, re.S)
        self.assertIsNotNone(nav)
        self.assertIn('aria-label="通報曆日"', nav.group("attributes"))
        self.assertIn('class="day-nav"', nav.group("attributes"))
        links = re.findall(r'<a\b([^>]*)>(.*?)</a>', nav.group("links"), re.S)
        self.assertEqual(len(links), len(view["calendar_days"]))
        for (attributes, text), day in zip(links, view["calendar_days"]):
            href = re.search(r'href="([^"]+)"', attributes)
            self.assertIsNotNone(href)
            url = urlsplit(html.unescape(href.group(1)))
            self.assertEqual(url.path, "/admin/sinposmart")
            self.assertEqual(parse_qs(url.query), {"fire_day": ["2026-10-20"], "notice_day": [day],
                                                 "notice_workstation": ["PC-B"]})
            self.assertEqual(url.fragment, "notice-section")
            self.assertIn(day, text)
            self.assertIn(f'aria-label="{day}"', attributes)
            self.assertIn(f'title="{day}"', attributes)
            classes = re.search(r'class="([^"]+)"', attributes).group(1).split()
            self.assertIn("button", classes)
            self.assertIn("day-link", classes)
            self.assertEqual("active" in classes, day == view["date"])
            self.assertEqual('aria-current="date"' in attributes, day == view["date"])
        notice_section = re.search(r'<details\b[^>]*id="notice-section"[^>]*>(.*?)</details>', body, re.S)
        self.assertIsNotNone(notice_section)
        notice_markup = notice_section.group(1)
        self.assertNotIn('class="notice-filter-panel"', notice_markup)
        self.assertNotIn('class="notice-filters"', notice_markup)
        self.assertNotRegex(notice_markup, r'<select\b[^>]*name="notice_workstation"')
        self.assertNotRegex(notice_markup, r'<input\b[^>]*name="notice_day"')

    def test_sinposmart_notice_sheet_link_is_beside_check_times_once(self):
        store = app_module.sinposmart_store()
        with mock.patch.object(app_module, "sinposmart_store", return_value=store), \
                mock.patch.object(store, "notice_view", return_value=self._notice_view_fixture()):
            body = self.client.get("/admin/sinposmart").get_data(as_text=True)
        row = re.search(r'<div\b[^>]*class="notice-check-row"[^>]*>(.*?)</a>\s*</div>', body, re.S)
        self.assertIsNotNone(row)
        for field in ("notice-last-checked", "notice-last-received", "notice-next-check", "notice-sheet-link"):
            self.assertIn(f'id="{field}"', row.group(1))
        self.assertEqual(len(re.findall(r'<a\b[^>]*id="notice-sheet-link"', body)), 1)

    def test_sinposmart_notice_section_refreshes_safely_and_marks_lost_connection(self):
        store = app_module.sinposmart_store()
        with mock.patch.object(app_module, "sinposmart_store", return_value=store), \
                mock.patch.object(store, "notice_view", return_value=self._notice_view_fixture(), create=True):
            body = self.client.get("/admin/sinposmart").data.decode("utf-8")
        self.assertIn("notice_collection", body)
        self.assertIn("通報狀態待確認／重新連線中", body)
        self.assertIn("document.createElement", body)
        self.assertNotIn(".innerHTML =", body)

    def test_sinposmart_notice_authenticated_round_trip_deduplicates_and_keeps_zero_poll_out_of_history(self):
        os.environ["CREDENTIAL_SYNC_TOKEN"] = "sync-token"
        now = datetime.now(timezone(timedelta(hours=8))).replace(microsecond=0)
        run_id = "11111111-1111-4111-8111-111111111111"
        key = "a" * 64
        report = {
            "schema_version": 1, "run_id": run_id, "part_index": 0, "part_count": 1,
            "state": "success", "started_at": (now - timedelta(seconds=10)).isoformat(),
            "completed_at": now.isoformat(), "reported_at": now.isoformat(),
            "next_check_at": (now + timedelta(minutes=3)).isoformat(), "calendar_day": now.date().isoformat(),
            "shift_start": (now - timedelta(hours=1)).isoformat(), "shift_end": (now + timedelta(hours=1)).isoformat(),
            "unread_count": 1, "new_count": 1, "marked_read_count": 1,
            "pending_write_count": 0, "pending_read_count": 0, "error_stage": "", "message": "",
            "records": [{"key": key, "subject": "演練通知", "received_at": now.isoformat(), "read_state": "confirmed"}],
            "new_keys": [key],
        }
        event = {"event_id": "notice-roundtrip-1", "record_type": "notice_collection",
                 "occurred_at": now.isoformat(), "status": "success", "trigger_type": "notice_poll",
                 "snapshot": {"workstation": "SP-76F413", "app_version": "2026.10.22.1148",
                              "run_id": run_id, "notice_collection": report}}
        self.assertEqual(self.client.post("/api/sinposmart/events", json=event).status_code, 403)
        headers = {"X-Credential-Sync-Token": "sync-token"}
        for _ in range(2):
            response = self.client.post("/api/sinposmart/events", headers=headers, json=event)
            self.assertEqual(response.get_json()["ack_id"], event["event_id"])
        query = "?notice_day=" + now.date().isoformat() + "&notice_workstation=SP-76F413"
        view = self.client.get("/api/sinposmart/health" + query).get_json()["notice_collection"]
        self.assertEqual(view["today_count"], 1)
        self.assertEqual(view["shift_count"], 1)
        self.assertEqual(len(view["records"]), 1)
        self.assertEqual(view["records"][0]["read_state"], "confirmed")
        self.assertEqual(len(view["history"]), 1)
        next_time = now + timedelta(seconds=1)
        zero = {**report, "run_id": "22222222-2222-4222-8222-222222222222",
                "started_at": now.isoformat(), "completed_at": next_time.isoformat(),
                "reported_at": next_time.isoformat(), "unread_count": 0, "new_count": 0,
                "marked_read_count": 0, "new_keys": []}
        event = {**event, "event_id": "notice-roundtrip-zero", "occurred_at": next_time.isoformat(),
                 "snapshot": {**event["snapshot"], "run_id": zero["run_id"], "notice_collection": zero}}
        self.assertEqual(self.client.post("/api/sinposmart/events", headers=headers, json=event).status_code, 200)
        view = self.client.get("/api/sinposmart/health" + query).get_json()["notice_collection"]
        self.assertEqual(view["today_count"], 1)
        self.assertEqual(len(view["history"]), 1)
        self.assertIn("演練通知", self.client.get("/admin/sinposmart" + query).data.decode("utf-8"))

    def test_sinposmart_admin_sections_are_collapsed_by_default(self):
        os.environ["CREDENTIAL_SYNC_TOKEN"] = "sync-token"
        fire_day = datetime.now().date().isoformat()
        response = self.client.post(
            "/api/sinposmart/events",
            headers={"X-Credential-Sync-Token": "sync-token"},
            json={
                "event_id": "evt-collapsed-sections",
                "occurred_at": f"{fire_day}T10:20:00",
                "record_type": "login",
                "status": "ok",
                "actor_no": "8",
                "display_name": "8番 王小明",
            },
        )

        self.assertEqual(response.status_code, 200)
        body = html.unescape(self.client.get("/admin/sinposmart").data.decode("utf-8"))

        for section_name in ("到點勤務", "使用工具", "登入狀態", "Worker 帳密同步", "背景資料比對快照"):
            self.assertIn(f'<details class="section" aria-label="{section_name}">', body)
        self.assertNotIn('<details class="section" aria-label="到點勤務" open>', body)
        self.assertIn('details.section > summary.section-head', body)
        self.assertIn('details.section[open] > summary.section-head::after', body)

    def test_sinposmart_admin_section_summaries_align_desktop_and_mobile_text(self):
        body = html.unescape(self.client.get("/admin/sinposmart").data.decode("utf-8"))

        self.assertIn("grid-template-columns: 160px minmax(0, 1fr) auto;", body)
        self.assertIn("grid-template-columns: minmax(0, 1fr);", body)
        self.assertIn("text-align: left;", body)
        self.assertIn("justify-self: center;", body)

    def test_sinposmart_admin_lists_tool_started_events(self):
        os.environ["CREDENTIAL_SYNC_TOKEN"] = "sync-token"
        fire_day = datetime.now().date().isoformat()
        response = self.client.post(
            "/api/sinposmart/events",
            headers={"X-Credential-Sync-Token": "sync-token"},
            json={
                "event_id": "evt-tool-start",
                "occurred_at": f"{fire_day}T12:10:00",
                "record_type": "tool_action_started",
                "trigger_type": "tool_start",
                "status": "started",
                "actor_no": "8",
                "user_id": "tyfd01510",
                "display_name": "8番 王小明 - tyfd01510",
                "snapshot": {"tool_name": "duty_sheet", "tool_label": "勤務表登打"},
            },
        )

        self.assertEqual(response.status_code, 200)
        page = self.client.get("/admin/sinposmart")
        body = html.unescape(page.data.decode("utf-8"))

        self.assertIn("使用工具", body)
        self.assertIn("勤務表登打", body)
        self.assertIn("開始執行", body)
        self.assertIn("執行中", body)
        self.assertIn("8番 王小明", body)
        self.assertNotIn("tyfd01510", body)
        self.assertIn("工具", body)
        self.assertNotIn("代碼", body)
        self.assertNotIn("duty_sheet", body)
        self.assertNotIn("tool_label", body)
        self.assertNotIn('class="pause-reason"', body)

    def test_sinposmart_admin_shows_duty_sheet_request_context(self):
        os.environ["CREDENTIAL_SYNC_TOKEN"] = "sync-token"
        fire_day = datetime.now().date().isoformat()
        for index, (context, expected) in enumerate((
            ({"workbook_name": r"C:\private\每日勤務表.xlsx", "target_date": "2026/10/04", "execution_mode": "manual"},
             "檔案：每日勤務表.xlsx｜登打日期：2026/10/04｜執行模式：手動"),
            ({"target_date": "1151005", "execution_mode": "automatic"},
             "檔案：未知｜登打日期：2026/10/05｜執行模式：自動"),
            ({}, "檔案：未知｜登打日期：未知｜執行模式：未知"),
        )):
            with self.subTest(context=context):
                response = self.client.post(
                    "/api/sinposmart/events",
                    headers={"X-Credential-Sync-Token": "sync-token"},
                    json={
                        "event_id": f"duty-context-{index}",
                        "occurred_at": f"{fire_day}T08:43:28",
                        "record_type": "tool_action_finished",
                        "status": "failed", "error": "全天多時段漏排",
                        "snapshot": {"tool_name": "duty_sheet", "run_id": f"context-{index}", **context},
                    },
                )
                self.assertEqual(response.status_code, 200)
                body = html.unescape(self.client.get("/admin/sinposmart").data.decode("utf-8"))
                self.assertIn(expected, body)
                self.assertNotIn("C:\\private", body)
                stored = app_module.sinposmart_store().read_day(fire_day)
                event = next(event for event in stored["events"] if event["event_id"] == f"duty-context-{index}")
                self.assertEqual(event["snapshot"].get("target_date"), context.get("target_date"))

    def test_sinposmart_duty_annotation_roundtrip_is_complete_escaped_and_run_scoped(self):
        os.environ["CREDENTIAL_SYNC_TOKEN"] = "sync-token"
        day = datetime.now().date().isoformat()
        text = '02帶隊官，20、22TP訓 <script>alert("annotation")</script>，' + "長附記" * 450
        report = {"text": text, "verification": "verified", "target_date": "2026/10/30", "deduction_count": 1}
        for index, (run_id, annotation) in enumerate((("annotation-run", report), ("legacy-run", None))):
            snapshot = {"tool_name": "duty_sheet", "run_id": run_id, "target_date": "2026/10/30"}
            if annotation is not None:
                snapshot["duty_annotation"] = annotation
            response = self.client.post("/api/sinposmart/events", headers={"X-Credential-Sync-Token": "sync-token"}, json={
                "event_id": f"annotation-roundtrip-{index}", "occurred_at": f"{day}T17:45:00",
                "record_type": "tool_action_finished", "status": "failed", "error": "後續任務編組失敗",
                "snapshot": snapshot})
            self.assertEqual(response.status_code, 200)
        stored = app_module.sinposmart_store().read_day(day)
        event = next(event for event in stored["events"] if event["event_id"] == "annotation-roundtrip-0")
        self.assertEqual(event["snapshot"]["duty_annotation"], report)
        cards = {card["event_id"]: card for card in stored["admin_view"]["tool_events"]}
        self.assertEqual(cards["annotation-roundtrip-0"]["duty_sheet_summary"]["annotation"]["text"], text)
        self.assertEqual(cards["annotation-roundtrip-0"]["status_class"], "failed")
        self.assertNotIn("annotation", cards["annotation-roundtrip-1"]["duty_sheet_summary"])
        body = self.client.get("/admin/sinposmart").data.decode("utf-8")
        self.assertIn(text, html.unescape(body))
        self.assertIn("&lt;script&gt;", body)
        self.assertNotIn('<script>alert("annotation")</script>', body)
        self.assertIn("附記已驗證", body)
        self.assertIn('<details class="section" aria-label="使用工具">', body)
        self.assertNotIn('<details class="section" aria-label="使用工具" open>', body)

    def test_sinposmart_duty_annotation_prepared_remains_unverified(self):
        os.environ["CREDENTIAL_SYNC_TOKEN"] = "sync-token"
        day = datetime.now().date().isoformat()
        response = self.client.post("/api/sinposmart/events", headers={"X-Credential-Sync-Token": "sync-token"}, json={
            "event_id": "annotation-prepared", "occurred_at": f"{day}T17:45:00",
            "record_type": "tool_action_finished", "status": "failed", "error": "附記讀回不一致",
            "snapshot": {"tool_name": "duty_sheet", "run_id": "prepared-run", "target_date": "2026/10/30",
                         "duty_annotation": {"text": "02帶隊官，20、22TP訓", "verification": "prepared",
                                             "target_date": "2026/10/30", "deduction_count": 1}}})
        self.assertEqual(response.status_code, 200)
        body = self.client.get("/admin/sinposmart").data.decode("utf-8")
        self.assertIn("02帶隊官，20、22TP訓", body)
        self.assertIn("附記待確認", body)
        self.assertNotIn("附記已驗證", body)

    def test_sinposmart_duty_annotation_rejects_malformed_or_mismatched_reports(self):
        os.environ["CREDENTIAL_SYNC_TOKEN"] = "sync-token"
        day = datetime.now().date().isoformat()
        valid = {"text": "不應顯示的附記", "verification": "verified", "target_date": "2026/10/30", "deduction_count": 1}
        cases = [None, "not-a-report", {**valid, "text": []}, {**valid, "text": "字" * 8001},
                 {**valid, "verification": "success"}, {**valid, "verification": []}, {**valid, "deduction_count": True},
                 {**valid, "deduction_count": -1}, {**valid, "target_date": "2026/10/31"},
                 {**valid, "target_date": "bad-date"}]
        for index, report in enumerate(cases):
            with self.subTest(report=report if index != 3 else "oversize"):
                response = self.client.post("/api/sinposmart/events", headers={"X-Credential-Sync-Token": "sync-token"}, json={
                    "event_id": f"invalid-annotation-{index}", "occurred_at": f"{day}T17:45:00",
                    "record_type": "tool_action_finished", "status": "completed",
                    "snapshot": {"tool_name": "duty_sheet", "run_id": f"invalid-run-{index}", "target_date": "2026/10/30",
                                 "duty_annotation": report}})
                self.assertEqual(response.status_code, 200)
                stored = app_module.sinposmart_store().read_day(day)
                event = next(event for event in stored["events"] if event["event_id"] == f"invalid-annotation-{index}")
                self.assertEqual(event["snapshot"]["duty_annotation"], {})
        body = self.client.get("/admin/sinposmart").data.decode("utf-8")
        self.assertNotIn("不應顯示的附記", body)
        self.assertNotIn("附記已驗證", body)

    def test_sinposmart_duty_annotation_rechecks_size_after_full_redaction(self):
        os.environ["CREDENTIAL_SYNC_TOKEN"] = "sync-token"
        day = datetime.now().date().isoformat()
        for index, (suffix_length, accepted) in enumerate(((7990, True), (7992, False))):
            with self.subTest(suffix_length=suffix_length):
                text = "token=x " + "Z" * suffix_length
                response = self.client.post("/api/sinposmart/events", headers={"X-Credential-Sync-Token": "sync-token"}, json={
                    "event_id": f"redacted-annotation-{index}", "occurred_at": f"{day}T17:45:00",
                    "record_type": "tool_action_finished", "status": "completed", "snapshot": {
                        "tool_name": "duty_sheet", "run_id": f"redacted-run-{index}", "target_date": "2026/10/30",
                        "duty_annotation": {"text": text, "verification": "verified", "target_date": "2026/10/30",
                                            "deduction_count": 1}}})
                self.assertEqual(response.status_code, 200)
                stored = app_module.sinposmart_store().read_day(day)
                event = next(event for event in stored["events"] if event["event_id"] == f"redacted-annotation-{index}")
                report = event["snapshot"]["duty_annotation"]
                if accepted:
                    self.assertEqual(report["text"], "token=*** " + "Z" * suffix_length)
                    self.assertEqual(len(report["text"]), 8000)
                    self.assertEqual(report["verification"], "verified")
                else:
                    self.assertEqual(report, {})

    def test_sinposmart_duty_annotation_requires_its_terminal_duty_run(self):
        os.environ["CREDENTIAL_SYNC_TOKEN"] = "sync-token"
        day = datetime.now().date().isoformat()
        report = {"text": "不應顯示的附記", "verification": "verified", "target_date": "2026/10/30", "deduction_count": 1}
        for index, (record_type, context) in enumerate((
            ("tool_action_started", {"tool_name": "duty_sheet", "run_id": "started-run"}),
            ("tool_action_finished", {"tool_name": "duty_sheet", "run_id": ""}),
            ("tool_action_finished", {"tool_name": "daily_vehicle", "run_id": "other-tool"}),
            ("tool_action_finished", {"tool_name": "duty_sheet", "run_id": "missing-date", "target_date": ""}),
        )):
            with self.subTest(record_type=record_type, context=context):
                response = self.client.post("/api/sinposmart/events", headers={"X-Credential-Sync-Token": "sync-token"}, json={
                    "event_id": f"unscoped-annotation-{index}", "occurred_at": f"{day}T17:45:00", "record_type": record_type,
                    "status": "completed", "snapshot": {"target_date": "2026/10/30", "duty_annotation": report, **context}})
                self.assertEqual(response.status_code, 200)
                stored = app_module.sinposmart_store().read_day(day)
                event = next(event for event in stored["events"] if event["event_id"] == f"unscoped-annotation-{index}")
                self.assertEqual(event["snapshot"]["duty_annotation"], {})
        body = self.client.get("/admin/sinposmart").data.decode("utf-8")
        self.assertNotIn("不應顯示的附記", body)

    def test_sinposmart_daily_vehicle_api_persists_and_renders_verified_rows(self):
        os.environ["CREDENTIAL_SYNC_TOKEN"] = "sync-token"
        day = datetime.now().date().isoformat()
        report = {"target_date": day, "execution_mode": "automatic", "verified": True, "reason_code": "",
                  "items": [{"vehicle": "新坡91", "operation": operation, "status": "completed", "reason_code": "saved_verified"}
                            for operation in ("maintenance", "equipment")]}
        report["items"][0]["login_account"] = "PPE-SAMPLE06"
        response = self.client.post("/api/sinposmart/events", headers={"X-Credential-Sync-Token": "sync-token"}, json={
            "event_id": "vehicle-verified", "occurred_at": f"{day}T10:25:00", "fire_day": day,
            "record_type": "tool_action_finished", "status": "ok", "snapshot": {"tool_name": "daily_vehicle",
            "tool_label": "車輛保養清點", "run_id": "vehicle-verified", "target_date": day, "daily_vehicle_report": report}})
        self.assertEqual(response.status_code, 200)
        payload = app_module.sinposmart_store().read_day(day)
        self.assertEqual(payload["events"][0]["snapshot"]["daily_vehicle_report"], report)
        before = app_module.sinposmart_store().path_for_day(day).read_bytes()
        body = self.client.get(f"/admin/sinposmart?fire_day={day}").get_data(as_text=True)
        for text in ("已驗證全部完成", "車輛保養", "器材清點", "新坡91", "儲存後已回查確認", "自動", day):
            self.assertIn(text, body)
        self.assertIn("登入帳號：PPE-SAMPLE06", body)
        self.assertIn("登入帳號：未記錄", body)
        self.assertEqual(app_module.sinposmart_store().path_for_day(day).read_bytes(), before)

    def test_sinposmart_daily_vehicle_not_required_api_round_trip_and_neutral_summary(self):
        os.environ["CREDENTIAL_SYNC_TOKEN"] = "sync-token"
        day = datetime.now().date().isoformat()
        report = {"target_date": day, "execution_mode": "manual", "verified": True, "reason_code": "",
                  "items": [{"vehicle": "BGV2310", "operation": "maintenance", "status": "not_required", "reason_code": "not_required"},
                            {"vehicle": "BGV2310", "operation": "equipment", "status": "completed", "reason_code": "saved_verified"}]}
        response = self.client.post("/api/sinposmart/events", headers={"X-Credential-Sync-Token": "sync-token"}, json={
            "event_id": "vehicle-not-required", "occurred_at": f"{day}T10:25:00", "fire_day": day,
            "record_type": "tool_action_finished", "status": "completed", "snapshot": {"tool_name": "daily_vehicle",
            "run_id": "vehicle-not-required", "target_date": day, "daily_vehicle_report": report}})
        self.assertEqual(response.status_code, 200)
        payload = app_module.sinposmart_store().read_day(day)
        self.assertEqual(payload["events"][0]["snapshot"]["daily_vehicle_report"], report)
        self.assertTrue(payload["admin_view"]["tool_events"][0]["daily_vehicle_report"]["verified"])
        before = app_module.sinposmart_store().path_for_day(day).read_bytes()
        body = self.client.get(f"/admin/sinposmart?fire_day={day}").get_data(as_text=True)
        for text in ("不用保養", "網站標示今日不用保養", "已確認全部作業結果", "BGV2310", "器材清點"):
            self.assertIn(text, body)
        self.assertNotIn("已驗證全部完成", body)
        self.assertEqual(app_module.sinposmart_store().path_for_day(day).read_bytes(), before)

    def test_sinposmart_daily_vehicle_partial_not_required_preserves_failure(self):
        os.environ["CREDENTIAL_SYNC_TOKEN"] = "sync-token"
        day = datetime.now().date().isoformat()
        report = {"target_date": day, "execution_mode": "automatic", "verified": False, "reason_code": "save_unconfirmed",
                  "items": [{"vehicle": "BGV2310", "operation": "maintenance", "status": "not_required", "reason_code": "not_required"},
                            {"vehicle": "BGV2310", "operation": "equipment", "status": "unconfirmed", "reason_code": "save_unconfirmed"}]}
        response = self.client.post("/api/sinposmart/events", headers={"X-Credential-Sync-Token": "sync-token"}, json={
            "event_id": "vehicle-partial-not-required", "occurred_at": f"{day}T10:25:00", "fire_day": day,
            "record_type": "tool_action_finished", "status": "failed", "snapshot": {"tool_name": "daily_vehicle",
            "run_id": "vehicle-partial-not-required", "target_date": day, "daily_vehicle_report": report}})
        self.assertEqual(response.status_code, 200)
        payload = app_module.sinposmart_store().read_day(day)
        self.assertEqual(payload["events"][0]["snapshot"]["daily_vehicle_report"], report)
        self.assertEqual(payload["admin_view"]["tool_events"][0]["status_label"], "失敗")
        body = self.client.get(f"/admin/sinposmart?fire_day={day}").get_data(as_text=True)
        self.assertIn("不用保養", body)
        self.assertIn("尚未確認全部完成", body)
        self.assertIn("儲存結果尚未回查確認", body)
        self.assertNotIn("已確認全部作業結果", body)
        self.assertNotIn("已驗證全部完成", body)

    def test_sinposmart_daily_vehicle_not_required_invalid_pair_and_overall_are_rejected(self):
        os.environ["CREDENTIAL_SYNC_TOKEN"] = "sync-token"
        day = datetime.now().date().isoformat()
        for index, (operation, reason) in enumerate((("equipment", ""), ("maintenance", "not_required"))):
            with self.subTest(operation=operation, overall_reason=reason):
                response = self.client.post("/api/sinposmart/events", headers={"X-Credential-Sync-Token": "sync-token"}, json={
                    "event_id": f"vehicle-na-invalid-{index}", "occurred_at": f"{day}T10:25:00", "fire_day": day,
                    "record_type": "tool_action_finished", "status": "completed", "snapshot": {"tool_name": "daily_vehicle",
                    "run_id": f"vehicle-na-invalid-{index}", "target_date": day, "daily_vehicle_report": {
                        "target_date": day, "execution_mode": "manual", "verified": True, "reason_code": reason,
                        "items": [{"vehicle": "BGV2310", "operation": operation, "status": "not_required", "reason_code": "not_required"},
                                  {"vehicle": "新坡91", "operation": "equipment", "status": "completed", "reason_code": "saved_verified"}]}}})
                self.assertEqual(response.status_code, 200)
                payload = app_module.sinposmart_store().read_day(day)
                event = next(item for item in payload["events"] if item["event_id"] == f"vehicle-na-invalid-{index}")
                self.assertEqual(event["status"], "completed")
                self.assertFalse(event["snapshot"]["daily_vehicle_report"]["verified"])
                self.assertEqual(event["snapshot"]["daily_vehicle_report"]["reason_code"], "report_invalid")
                card = next(item for item in payload["admin_view"]["tool_events"] if item["event_id"] == event["event_id"])
                self.assertEqual(card["status_label"], "結果未確認")
        body = self.client.get(f"/admin/sinposmart?fire_day={day}").get_data(as_text=True)
        self.assertNotIn("已確認全部作業結果", body)
        self.assertNotIn("已驗證全部完成", body)

    def test_sinposmart_daily_vehicle_invalid_success_is_unconfirmed_and_safe(self):
        os.environ["CREDENTIAL_SYNC_TOKEN"] = "sync-token"
        day = datetime.now().date().isoformat()
        response = self.client.post("/api/sinposmart/events", headers={"X-Credential-Sync-Token": "sync-token"}, json={
            "event_id": "vehicle-invalid", "occurred_at": f"{day}T10:25:00", "fire_day": day,
            "record_type": "tool_action_finished", "status": "completed", "snapshot": {"tool_name": "daily_vehicle",
            "tool_label": "車輛保養清點", "run_id": "vehicle-invalid", "target_date": day, "daily_vehicle_report": {
                "target_date": day, "execution_mode": "manual", "verified": "True", "reason_code": "<script>client-reason</script>",
                "items": [{"vehicle": "<img src=x onerror=alert(1)>", "operation": "maintenance", "status": "completed", "reason_code": "saved_verified"},
                          {"vehicle": "新坡91", "operation": "equipment", "status": "unconfirmed", "reason_code": "today_not_found"}],
                "raw_html": "private-client-data"}}})
        self.assertEqual(response.status_code, 200)
        payload = app_module.sinposmart_store().read_day(day)
        self.assertEqual(payload["events"][0]["status"], "completed")
        self.assertIs(payload["events"][0]["snapshot"]["daily_vehicle_report"]["verified"], False)
        self.assertEqual(payload["admin_view"]["tool_events"][0]["status_label"], "結果未確認")
        body = self.client.get(f"/admin/sinposmart?fire_day={day}").get_data(as_text=True)
        self.assertIn("尚未確認全部完成", body)
        self.assertIn("結果未確認", body)
        self.assertIn("尚未找到今日紀錄", body)
        self.assertNotIn("已驗證全部完成", body)
        saved = app_module.sinposmart_store().path_for_day(day).read_text(encoding="utf-8")
        for secret in ("<script>client-reason</script>", "<img src=x onerror=alert(1)>", "private-client-data"):
            self.assertNotIn(secret, body)
            self.assertNotIn(secret, saved)

    def test_sinposmart_daily_vehicle_api_rejects_positive_unconfirmed_reasons(self):
        os.environ["CREDENTIAL_SYNC_TOKEN"] = "sync-token"
        day = datetime.now().date().isoformat()
        for code in ("verified_today", "saved_verified"):
            with self.subTest(code=code):
                response = self.client.post("/api/sinposmart/events", headers={"X-Credential-Sync-Token": "sync-token"}, json={
                    "event_id": code, "occurred_at": f"{day}T10:25:00", "fire_day": day,
                    "record_type": "tool_action_finished", "status": "completed", "snapshot": {"tool_name": "daily_vehicle",
                    "run_id": code, "target_date": day, "daily_vehicle_report": {
                        "target_date": day, "execution_mode": "manual", "verified": False, "reason_code": code,
                        "items": [{"vehicle": "新坡91", "operation": "equipment", "status": "unconfirmed", "reason_code": code}]}}})
                self.assertEqual(response.status_code, 200)
                payload = app_module.sinposmart_store().read_day(day)
                event = next(item for item in payload["events"] if item["event_id"] == code)
                report = event["snapshot"]["daily_vehicle_report"]
                self.assertEqual(event["status"], "completed")
                self.assertIs(report["verified"], False)
                self.assertEqual(report["reason_code"], "report_invalid")
                self.assertEqual(report["items"][0]["reason_code"], "report_invalid")
                card = next(item for item in payload["admin_view"]["tool_events"] if item["event_id"] == code)
                self.assertEqual(card["status_label"], "結果未確認")
                self.assertEqual(card["daily_vehicle_report"]["items"][0]["reason_code"], "report_invalid")
        before = app_module.sinposmart_store().path_for_day(day).read_bytes()
        body = self.client.get(f"/admin/sinposmart?fire_day={day}").get_data(as_text=True)
        self.assertIn("回報明細不完整或格式不符", body)
        self.assertNotIn("已確認今日", body)
        self.assertNotIn("儲存後已回查確認", body)
        self.assertNotIn("已驗證全部完成", body)
        self.assertEqual(app_module.sinposmart_store().path_for_day(day).read_bytes(), before)

    def test_sinposmart_daily_vehicle_legacy_and_failed_partial_do_not_claim_verified(self):
        os.environ["CREDENTIAL_SYNC_TOKEN"] = "sync-token"
        day = datetime.now().date().isoformat()
        for identifier, status, report in (("legacy", "ok", None), ("failed", "failed", {
            "target_date": day, "execution_mode": "manual", "verified": True, "reason_code": "",
            "items": [{"vehicle": "新坡91", "operation": operation, "status": "already_done", "reason_code": "verified_today"}
                      for operation in ("maintenance", "equipment")]})):
            snapshot = {"tool_name": "daily_vehicle", "tool_label": "車輛保養清點", "run_id": identifier, "target_date": day}
            if report is not None:
                snapshot["daily_vehicle_report"] = report
            response = self.client.post("/api/sinposmart/events", headers={"X-Credential-Sync-Token": "sync-token"}, json={
                "event_id": identifier, "occurred_at": f"{day}T10:25:00", "fire_day": day,
                "record_type": "tool_action_finished", "status": status, "snapshot": snapshot})
            self.assertEqual(response.status_code, 200)
        payload = app_module.sinposmart_store().read_day(day)
        cards = {card["event_id"]: card for card in payload["admin_view"]["tool_events"]}
        self.assertEqual(cards["legacy"]["status_label"], "完成")
        self.assertEqual(cards["failed"]["status_label"], "失敗")
        self.assertFalse(cards["failed"]["daily_vehicle_report"]["verified"])
        before = app_module.sinposmart_store().path_for_day(day).read_bytes()
        body = self.client.get(f"/admin/sinposmart?fire_day={day}").get_data(as_text=True)
        self.assertIn("舊紀錄無逐車明細", body)
        self.assertIn("尚未確認全部完成", body)
        self.assertNotIn("已驗證全部完成", body)
        self.assertIn("今日已完成", body)
        self.assertEqual(app_module.sinposmart_store().path_for_day(day).read_bytes(), before)

    def test_sinposmart_admin_shows_tool_failure_reason_and_safe_detail(self):
        os.environ["CREDENTIAL_SYNC_TOKEN"] = "sync-token"
        fire_day = datetime.now().date().isoformat()
        response = self.client.post(
            "/api/sinposmart/events",
            headers={"X-Credential-Sync-Token": "sync-token"},
            json={
                "event_id": "evt-tool-failure-detail",
                "occurred_at": f"{fire_day}T16:31:30",
                "record_type": "tool_action_finished",
                "trigger_type": "tool_finish",
                "status": "failed",
                "error": "Chrome session 建立失敗",
                "actor_no": "27",
                "display_name": "27番 隊員 林宏為",
                "snapshot": {
                    "tool_name": "monthly_base",
                    "tool_label": "勤務基準表登打",
                    "failure_stage": "browser_start",
                    "failure_detail": "browser_startup",
                },
            },
        )

        self.assertEqual(response.status_code, 200)
        body = html.unescape(self.client.get("/admin/sinposmart").data.decode("utf-8"))

        self.assertIn("錯誤原因：Chrome session 建立失敗", body)
        self.assertIn("失敗階段：瀏覽器啟動", body)
        self.assertIn("錯誤詳情：專用瀏覽器啟動或連線未完成", body)
        self.assertNotIn("browser_startup", body)

    def test_sinposmart_admin_combines_tool_start_finish_and_result(self):
        os.environ["CREDENTIAL_SYNC_TOKEN"] = "sync-token"
        headers = {"X-Credential-Sync-Token": "sync-token"}
        fire_day = datetime.now().date().isoformat()
        for event in [
            {
                "event_id": "evt-tool-start-finish-web-1",
                "occurred_at": f"{fire_day}T16:30:52",
                "record_type": "tool_action_started",
                "trigger_type": "tool_start",
                "status": "started",
                "actor_no": "27",
                "display_name": "27番 隊員 林宏為",
                "snapshot": {"tool_name": "duty_sheet", "tool_label": "勤務表登打"},
            },
            {
                "event_id": "evt-tool-start-finish-web-2",
                "occurred_at": f"{fire_day}T16:31:30",
                "record_type": "tool_action_finished",
                "trigger_type": "tool_finish",
                "status": "completed",
                "content": "勤務表登打完成：115/06/19",
                "actor_no": "27",
                "display_name": "27番 隊員 林宏為",
                "snapshot": {"tool_name": "duty_sheet", "tool_label": "勤務表登打"},
            },
        ]:
            response = self.client.post("/api/sinposmart/events", headers=headers, json=event)
            self.assertEqual(response.status_code, 200)

        page = self.client.get("/admin/sinposmart")
        body = html.unescape(page.data.decode("utf-8"))

        self.assertIn("使用工具", body)
        self.assertIn("勤務表登打", body)
        self.assertIn("開始執行", body)
        self.assertIn("結束執行", body)
        self.assertIn("結果：勤務表登打完成：115/06/19", body)
        self.assertNotIn("duty_sheet", body)

    def test_sinposmart_admin_preflight_shows_safe_checks_and_input_state(self):
        os.environ["CREDENTIAL_SYNC_TOKEN"] = "sync-token"
        response = self.client.post("/api/sinposmart/events", headers={"X-Credential-Sync-Token": "sync-token"}, json={
            "event_id": "rescue-input", "occurred_at": datetime.now().replace(hour=16).isoformat(),
            "record_type": "tool_action_finished", "status": "waiting", "content": "請選車號。",
            "snapshot": {
                "tool_name": "rescue_video_preflight", "run_id": "rescue-input",
                "rescue_video_state": "needs_input",
                "preflight_checks": [{"key": "vehicle_date", "label": "日期／車號", "level": "error",
                                      "code": "vehicle_required", "detail": '<script>alert("unsafe")</script>'}],
            },
        })
        self.assertEqual(response.status_code, 200)
        body = self.client.get("/admin/sinposmart").data.decode("utf-8")
        self.assertIn("待補資料", body)
        self.assertIn("檢查明細（1 項）", body)
        self.assertIn("vehicle_required", body)
        self.assertIn("&lt;script&gt;", body)
        self.assertNotIn('<script>alert("unsafe")</script>', body)

    def test_sinposmart_admin_shows_each_rescue_video_summary_separately(self):
        os.environ["CREDENTIAL_SYNC_TOKEN"] = "sync-token"
        headers = {"X-Credential-Sync-Token": "sync-token"}
        fire_day = datetime.now().date().isoformat()
        for run_id, case_count, total_count, usage_seconds, mode, classification_rows in (
            (
                "rescue-web-run-1",
                2,
                5,
                65,
                "preview",
                [
                    {
                        "video_time": "08/24 10:00:00",
                        "source_file": "V0000004.TS",
                        "case": "待確認",
                        "status": "待確認",
                        "reason": "no_matching_work_or_return_time",
                    },
                ],
            ),
            ("rescue-web-run-2", 1, 2, 30, "copy", []),
        ):
            shared_snapshot = {
                "tool_name": "rescue_video",
                "tool_label": "救護行車紀錄器",
                "run_id": run_id,
                "mode": mode,
            }
            for record_type, status, snapshot in (
                ("tool_action_started", "started", shared_snapshot),
                (
                    "tool_action_finished",
                    "completed",
                    {
                        **shared_snapshot,
                        "target_date": "2026-08-24",
                        "vehicle": "92",
                        "case_count": case_count,
                        "total_count": total_count,
                        "usage_seconds": usage_seconds,
                        "classification_rows": classification_rows,
                    },
                ),
            ):
                response = self.client.post(
                    "/api/sinposmart/events",
                    headers=headers,
                    json={
                        "event_id": f"{run_id}-{record_type}",
                        "occurred_at": f"{fire_day}T16:30:52",
                        "record_type": record_type,
                        "trigger_type": "tool_start" if record_type.endswith("started") else "tool_finish",
                        "status": status,
                        "content": "救護行車紀錄器完成" if record_type.endswith("finished") else "",
                        "actor_no": "27",
                        "display_name": "27番 隊員 林宏為",
                        "snapshot": snapshot,
                    },
                )
                self.assertEqual(response.status_code, 200)

        body = html.unescape(self.client.get("/admin/sinposmart").data.decode("utf-8"))

        self.assertEqual(body.count('<h3 class="event-title">救護行車紀錄器</h3>'), 2)
        self.assertIn("日期：2026-08-24", body)
        self.assertIn("車輛：92", body)
        self.assertIn("案件數：2", body)
        self.assertIn("總數量：5", body)
        self.assertIn("使用時間：1 分 5 秒", body)
        self.assertIn("案件數：1", body)
        self.assertIn("總數量：2", body)
        self.assertIn("使用時間：30 秒", body)
        self.assertIn("模式：預覽分類", body)
        self.assertIn("模式：實際複製", body)
        self.assertIn("分類排查明細", body)
        self.assertIn("V0000004.TS", body)
        self.assertIn("原因：沒有符合工作／返隊時間的案件", body)
        self.assertNotIn(r"C:\\private", body)

    def test_sinposmart_admin_tool_start_shows_waiting_state_not_pause_reason(self):
        os.environ["CREDENTIAL_SYNC_TOKEN"] = "sync-token"
        fire_day = datetime.now().date().isoformat()
        response = self.client.post(
            "/api/sinposmart/events",
            headers={"X-Credential-Sync-Token": "sync-token"},
            json={
                "event_id": "evt-tool-waiting-web",
                "occurred_at": f"{fire_day}T16:30:52",
                "record_type": "tool_action_started",
                "trigger_type": "tool_start",
                "status": "started",
                "actor_no": "27",
                "display_name": "27番 隊員 林宏為",
                "snapshot": {"tool_name": "duty_sheet", "tool_label": "勤務表登打"},
            },
        )

        self.assertEqual(response.status_code, 200)
        body = html.unescape(self.client.get("/admin/sinposmart").data.decode("utf-8"))

        self.assertIn("勤務表登打", body)
        self.assertIn("執行中", body)
        self.assertIn("等待狀態：已收到開始執行", body)
        self.assertNotIn("暫停原因：尚未收到工具結束結果", body)

    def test_sinposmart_admin_merges_repeated_events_and_hides_raw_snapshot(self):
        os.environ["CREDENTIAL_SYNC_TOKEN"] = "sync-token"
        fire_day = datetime.now().date().isoformat()
        base_payload = {
            "occurred_at": f"{fire_day}T12:10:00",
            "record_type": "action_result",
            "trigger_type": "manual",
            "status": "submitted",
            "actor_no": "8",
            "user_id": "tyfd01510",
            "display_name": "8番 王小明 - tyfd01510",
            "item_kind": "出入",
            "item_title": "休息後退勤",
            "content": "已登打休息後退勤",
            "target": "4",
            "target_time": "06:00",
            "snapshot": {"tool_name": "duty_sheet", "password": "secret"},
        }
        first = self.client.post(
            "/api/sinposmart/events",
            headers={"X-Credential-Sync-Token": "sync-token"},
            json={**base_payload, "event_id": "evt-merge-web-1"},
        )
        second = self.client.post(
            "/api/sinposmart/events",
            headers={"X-Credential-Sync-Token": "sync-token"},
            json={**base_payload, "event_id": "evt-merge-web-2", "occurred_at": f"{fire_day}T12:11:00"},
        )

        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        page = self.client.get("/admin/sinposmart")
        body = html.unescape(page.data.decode("utf-8"))

        self.assertIn("合併 2 次", body)
        self.assertNotIn("快照資料已收到", body)
        self.assertIn("8番 王小明", body)
        self.assertNotIn("tyfd01510", body)
        self.assertNotIn("duty_sheet", body)
        self.assertNotIn("secret", body)

    def test_sinposmart_admin_collapses_queue_snapshot_and_login_noise(self):
        os.environ["CREDENTIAL_SYNC_TOKEN"] = "sync-token"
        headers = {"X-Credential-Sync-Token": "sync-token"}
        fire_day = datetime.now().date().isoformat()
        events = [
            {
                "event_id": "evt-login-27",
                "occurred_at": f"{fire_day}T16:30:40",
                "record_type": "login",
                "status": "ok",
                "actor_no": "27",
                "display_name": "27番 隊員 林宏為 - tyfd01027",
            },
            {
                "event_id": "evt-schedule-27",
                "occurred_at": f"{fire_day}T16:31:12",
                "record_type": "schedule_snapshot",
                "trigger_type": "schedule",
                "status": "success",
                "actor_no": "27",
                "display_name": "27番 隊員 林宏為",
                "snapshot": {"tool_name": "duty_sheet", "raw": {"code": "duty_sheet"}},
            },
            {
                "event_id": "evt-queue-27",
                "occurred_at": f"{fire_day}T18:00:00",
                "record_type": "action_queued",
                "trigger_type": "due",
                "status": "pending_write_automation",
                "actor_no": "27",
                "display_name": "27番 隊員 林宏為",
                "item_kind": "出入",
                "item_title": "值退 / 值退｜27 林宏為",
                "target": "27番 林宏為（隊員）",
                "target_time": "18:00",
            },
            {
                "event_id": "evt-result-27",
                "occurred_at": f"{fire_day}T18:00:22",
                "record_type": "action_result",
                "trigger_type": "due",
                "status": "submitted",
                "actor_no": "27",
                "display_name": "27番 隊員 林宏為",
                "item_kind": "出入",
                "item_title": "值退 / 值退｜27 林宏為",
                "target": "27番 林宏為（隊員）",
                "target_time": "18:00",
            },
        ]
        for event in events:
            response = self.client.post("/api/sinposmart/events", headers=headers, json=event)
            self.assertEqual(response.status_code, 200)

        page = self.client.get("/admin/sinposmart")
        body = html.unescape(page.data.decode("utf-8"))

        self.assertIn("到點勤務", body)
        self.assertIn("背景資料比對快照", body)
        self.assertIn("登入狀態", body)
        self.assertIn("18:00｜出入｜值退 / 值退｜27 林宏為", body)
        self.assertIn("開始送出", body)
        self.assertIn("完成結果", body)
        self.assertIn("已登打", body)
        self.assertIn("整日勤務", body)
        self.assertIn("27番 隊員 林宏為", body)
        self.assertIn("18:00｜出入｜值退 / 值退｜27 林宏為｜27番 林宏為", body)
        self.assertNotIn("27番 林宏為（隊員）", body)
        self.assertNotIn("暫停原因", body)
        self.assertNotIn("加入佇列", body)
        self.assertNotIn("pending_write_automation", body)
        self.assertNotIn("18:00｜出入｜27番 林宏為", body)
        self.assertNotIn("快照內容", body)
        self.assertNotIn("代碼", body)
        self.assertNotIn("duty_sheet", body)
        self.assertNotIn("tyfd01027", body)

    def test_sinposmart_admin_splits_schedule_snapshot_by_fire_day_scope(self):
        os.environ["CREDENTIAL_SYNC_TOKEN"] = "sync-token"
        fire_day_date = datetime.now().date()
        fire_day = fire_day_date.isoformat()
        fire_day_roc = f"{fire_day_date.year - 1911:03d}{fire_day_date.month:02d}{fire_day_date.day:02d}"
        next_fire_day_date = fire_day_date + timedelta(days=1)
        next_fire_day_roc = f"{next_fire_day_date.year - 1911:03d}{next_fire_day_date.month:02d}{next_fire_day_date.day:02d}"
        response = self.client.post(
            "/api/sinposmart/events",
            headers={"X-Credential-Sync-Token": "sync-token"},
            json={
                "event_id": "evt-schedule-days-web",
                "occurred_at": f"{fire_day}T22:00:33",
                "fire_day": fire_day,
                "record_type": "schedule_snapshot",
                "trigger_type": "schedule",
                "status": "success",
                "actor_no": "27",
                "display_name": "27番 隊員 林宏為",
                "snapshot": {
                    "days": [
                        {"target_date": fire_day_roc, "action_count": 3},
                        {"target_date": next_fire_day_roc, "action_count": 5},
                    ]
                },
            },
        )
        self.assertEqual(response.status_code, 200)

        page = self.client.get("/admin/sinposmart")
        body = html.unescape(page.data.decode("utf-8"))

        self.assertIn("當日整日勤務", body)
        self.assertIn("隔日整日勤務", body)
        self.assertNotIn("action_count", body)

    def test_sinposmart_admin_shows_background_error_as_failed(self):
        os.environ["CREDENTIAL_SYNC_TOKEN"] = "sync-token"
        fire_day = datetime.now().date().isoformat()
        response = self.client.post(
            "/api/sinposmart/events",
            headers={"X-Credential-Sync-Token": "sync-token"},
            json={
                "event_id": "evt-background-error-web",
                "occurred_at": f"{fire_day}T19:30:00",
                "record_type": "error",
                "trigger_type": "schedule",
                "status": "failed",
                "actor_no": "5",
                "display_name": "5番 小隊長 張鴻志",
                "error": "勤務表背景更新失敗",
            },
        )

        self.assertEqual(response.status_code, 200)
        body = html.unescape(self.client.get("/admin/sinposmart").data.decode("utf-8"))

        self.assertIn("背景資料比對快照", body)
        self.assertIn("失敗", body)
        self.assertIn("錯誤原因：勤務表背景更新失敗", body)

    def test_sinposmart_admin_waiting_event_shows_waiting_state_not_pause_reason(self):
        os.environ["CREDENTIAL_SYNC_TOKEN"] = "sync-token"
        fire_day = datetime.now().date().isoformat()
        response = self.client.post(
            "/api/sinposmart/events",
            headers={"X-Credential-Sync-Token": "sync-token"},
            json={
                "event_id": "evt-queue-only-web",
                "occurred_at": f"{fire_day}T19:00:00",
                "record_type": "action_queued",
                "trigger_type": "due",
                "status": "pending_write_automation",
                "actor_no": "5",
                "display_name": "5番 小隊長 張鴻志",
                "item_kind": "出入",
                "item_title": "值班 / 值班｜05 張鴻志",
                "target": "5番 張鴻志（小隊長）",
                "target_time": "19:00",
            },
        )

        self.assertEqual(response.status_code, 200)
        page = self.client.get("/admin/sinposmart")
        body = html.unescape(page.data.decode("utf-8"))

        self.assertIn("到點勤務", body)
        self.assertIn("開始送出", body)
        self.assertIn("等待完成回傳", body)
        self.assertIn("等待狀態：已收到開始送出", body)
        self.assertNotIn("暫停原因：尚未收到完成結果", body)
        self.assertNotIn("pending_write_automation", body)
        self.assertNotIn("加入佇列", body)

    def test_sinposmart_admin_resolves_late_login_arrivals_across_fire_day(self):
        os.environ["CREDENTIAL_SYNC_TOKEN"] = "sync-token"
        next_day = datetime.now().date()
        previous_day = (next_day - timedelta(days=1)).isoformat()
        next_day = next_day.isoformat()
        for actor, stale_second, completed_second in (("16", "02", "27"), ("26", "04", "34")):
            completion_key = f"entry:{next_day}:755:in:{actor}:到勤"
            for suffix, fire_day, time, record_type, status in (
                ("queued", previous_day, "07:59:09", "action_queued", "pending_write_automation"),
                ("stale", next_day, f"08:00:{stale_second}", "action_result", "skipped_stale_schedule"),
                ("retry", next_day, "08:01:24", "action_queued", "pending_write_automation"),
                ("submitted", next_day, f"08:01:{completed_second}", "action_result", "submitted"),
            ):
                response = self.client.post("/api/sinposmart/events", headers={"X-Credential-Sync-Token": "sync-token"}, json={
                    "event_id": f"arrival-{actor}-{suffix}", "fire_day": fire_day,
                    "occurred_at": f"{next_day}T{time}", "record_type": record_type,
                    "trigger_type": "due", "status": status, "actor_no": "17",
                    "item_kind": "出入", "item_title": "入 / 到勤", "target": f"{actor}番 測試員",
                    "target_time": "07:55", "result_ref": f"result-{actor}" if suffix == "submitted" else "",
                    "snapshot": {"completion_key": completion_key},
                })
                self.assertEqual(response.status_code, 200)

        store = app_module.sinposmart_store()
        original_files = {path.name: path.read_bytes() for path in store.root_dir.glob("*.json")}
        previous_view = store.read_day(previous_day)["admin_view"]
        self.assertEqual(previous_view["summary"]["actions"], 2)
        self.assertEqual(previous_view["summary"]["submitted"], 2)
        self.assertEqual(previous_view["summary"]["waiting"], 0)
        self.assertEqual(previous_view["summary"]["attention"], 0)
        cards = {card["event_id"]: card for card in previous_view["action_events"]}
        for actor, completed_second in (("16", "27"), ("26", "34")):
            card = cards[f"arrival-{actor}-submitted"]
            self.assertEqual(card["started_at"], f"{next_day}T07:59:09")
            self.assertEqual(card["completed_at"], f"{next_day}T08:01:{completed_second}")
            self.assertEqual(card["completion_source_fire_day"], next_day)
            stored_result = next(event for event in store.read_day(next_day)["events"] if event["event_id"] == card["event_id"])
            self.assertEqual(stored_result["result_ref"], f"result-{actor}")
        page = self.client.get(f"/admin/sinposmart?fire_day={previous_day}")
        self.assertEqual(page.status_code, 200)
        body = page.get_data(as_text=True)
        self.assertEqual(body.count(f"完成結果來源：消防日 {next_day}"), 2)
        self.assertNotIn("等待逾時待確認", body)

        next_view = store.read_day(next_day)["admin_view"]
        self.assertEqual(len(next_view["action_events"]), 2)
        self.assertEqual(next_view["summary"]["submitted"], 2)
        for card in next_view["action_events"]:
            self.assertEqual(card["started_at"], f"{next_day}T08:01:24")
            self.assertEqual(card["completion_source_fire_day"], "")
        self.assertNotIn("完成結果來源：", self.client.get(f"/admin/sinposmart?fire_day={next_day}").get_data(as_text=True))
        listed = {day["fire_day"]: day["admin_view"] for day in store.list_days()}
        self.assertEqual(listed[previous_day], previous_view)
        self.assertEqual(listed[next_day], next_view)
        self.assertEqual({path.name: path.read_bytes() for path in store.root_dir.glob("*.json")}, original_files)

    def test_sinposmart_admin_does_not_complete_another_arrival_across_fire_day(self):
        os.environ["CREDENTIAL_SYNC_TOKEN"] = "sync-token"
        next_day = datetime.now().date()
        previous_day = (next_day - timedelta(days=1)).isoformat()
        next_day = next_day.isoformat()
        for actor, fire_day, time, record_type, status in (
            ("16", previous_day, "07:59:09", "action_queued", "pending_write_automation"),
            ("26", next_day, "08:01:34", "action_result", "submitted"),
        ):
            response = self.client.post("/api/sinposmart/events", headers={"X-Credential-Sync-Token": "sync-token"}, json={
                "event_id": f"unrelated-arrival-{actor}", "fire_day": fire_day, "occurred_at": f"{next_day}T{time}",
                "record_type": record_type, "trigger_type": "due", "status": status,
                "item_kind": "出入", "item_title": "入 / 到勤", "target": f"{actor}番 測試員", "target_time": "07:55",
                "snapshot": {"completion_key": f"entry:{next_day}:755:in:{actor}:到勤"},
            })
            self.assertEqual(response.status_code, 200)
        view = app_module.sinposmart_store().read_day(previous_day)["admin_view"]
        self.assertEqual(view["summary"]["actions"], 1)
        self.assertEqual(view["summary"]["submitted"], 0)
        self.assertEqual(view["summary"]["waiting"] + view["summary"]["attention"], 1)
        self.assertEqual(view["action_events"][0]["event_id"], "unrelated-arrival-16")
        self.assertEqual(view["action_events"][0]["completion_source_fire_day"], "")
        body = self.client.get(f"/admin/sinposmart?fire_day={previous_day}").get_data(as_text=True)
        self.assertNotIn("完成結果來源：", body)
        self.assertNotIn("26番", body)

    def test_sinposmart_session_expiry_keeps_distinct_status_and_safe_login_response(self):
        os.environ["CREDENTIAL_SYNC_TOKEN"] = "sync-token"
        fire_day = datetime.now().date().isoformat()
        response = self.client.post("/api/sinposmart/events", headers={"X-Credential-Sync-Token": "sync-token"}, json={
            "event_id": "missing-token-session", "fire_day": fire_day, "occurred_at": f"{fire_day}T16:21:58",
            "record_type": "login_failed", "trigger_type": "login", "status": "failed",
            "error": "勤務網站登入狀態已失效，請重新登入網站。",
            "snapshot": {"login_diagnostic": {
                "reason_code": "session_expired", "stage": "post_login", "reason": "需要重新登入網站",
                "page_title": "不好意思,您已經被登出系統,請關掉視窗重新登入(沒有token)",
                "login_response": {
                    "page_url": "https://example.test/login?token=fixture-token#private-fragment",
                    "page_title": "登入回應", "page_text": "尚待驗證 token=fixture-token",
                    "captured_at": f"{fire_day}T08:21:40+00:00",
                    "form_values": {"password": "fixture-password"}, "cookie": "fixture-cookie",
                },
            }},
        })
        self.assertEqual(response.status_code, 200)
        day = app_module.sinposmart_store().read_day(fire_day)
        diagnostic = next(e for e in day["events"] if e["event_id"] == "missing-token-session")["snapshot"]["login_diagnostic"]
        self.assertEqual(diagnostic["reason_code"], "session_expired")
        self.assertEqual(diagnostic["login_response"]["page_url"], "https://example.test/login")
        self.assertEqual(diagnostic["login_response"]["page_title"], "登入回應")
        for value in ("fixture-token", "fixture-password", "fixture-cookie", "private-fragment", "form_values"):
            self.assertNotIn(value, json.dumps(diagnostic, ensure_ascii=False))
        page = self.client.get(f"/admin/sinposmart?fire_day={fire_day}").get_data(as_text=True)
        self.assertIn("登入失效", page)
        self.assertIn("需要重新登入網站", page)

    def test_sinposmart_login_failure_api_stores_safe_page_and_renders_password_update_evidence(self):
        os.environ["CREDENTIAL_SYNC_TOKEN"] = "sync-token"
        fire_day = datetime.now().date().isoformat()
        def chunk(kind, content):
            return struct.pack(">I", len(content)) + kind + content + struct.pack(">I", zlib.crc32(kind + content))
        png = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 512, 1, 8, 2, 0, 0, 0))
               + chunk(b"IDAT", zlib.compress(b"\x00" + b"\x80\x80\x80" * 512, 0)) + chunk(b"IEND", b""))
        image = base64.b64encode(png).decode("ascii")
        response = self.client.post("/api/sinposmart/events", headers={"X-Credential-Sync-Token": "sync-token"}, json={
            "event_id": "password-update-page", "fire_day": fire_day, "occurred_at": f"{fire_day}T12:00:00",
            "record_type": "login_failed", "trigger_type": "login", "status": "failed", "actor_no": "10",
            "error": "必須更新密碼 帳號=private-account", "snapshot": {"login_method": "automatic", "login_diagnostic": {
                "reason_code": "password_change_required", "stage": "post_login", "reason": "密碼已到期，請更換密碼",
                "page_url": "https://private-user:private-password@example.test/change?token=private-token#private-fragment",
                "page_title": "<img src=x onerror=alert(1)> 密碼須更新", "page_text": "<script>alert('xss')</script>\n密碼：private-password",
                "captured_at": f"{fire_day}T12:00:00+08:00", "capture_status": "captured", "image_redacted": True, "image_png": image,
            }},
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["ack_id"], "password-update-page")
        day = app_module.sinposmart_store().read_day(fire_day)
        diagnostic = day["events"][0]["snapshot"]["login_diagnostic"]
        self.assertEqual(diagnostic["image_png"], image)
        self.assertEqual(diagnostic["page_url"], "https://example.test/change")
        stored = app_module.sinposmart_store().path_for_day(fire_day).read_text(encoding="utf-8")
        body = self.client.get(f"/admin/sinposmart?fire_day={fire_day}").get_data(as_text=True)
        self.assertIn('>密碼須更新</span>', body)
        self.assertIn('登入失敗頁面與原因', body)
        self.assertIn('https://example.test/change', body)
        self.assertIn(f'src="data:image/png;base64,{image}"', body)
        self.assertIn('&lt;script&gt;', body)
        self.assertIn('&lt;img src=x onerror=alert(1)&gt;', body)
        self.assertNotIn("<script>alert('xss')</script>", body)
        self.assertNotIn('<img src=x onerror=alert(1)>', body)
        for secret in ("private-account", "private-user", "private-password", "private-token", "private-fragment"):
            self.assertNotIn(secret, stored)
            self.assertNotIn(secret, body)

    def test_sinposmart_login_failure_api_keeps_reason_and_explains_missing_image(self):
        os.environ["CREDENTIAL_SYNC_TOKEN"] = "sync-token"
        fire_day = datetime.now().date().isoformat()
        for index, diagnostic in enumerate((
            {"reason_code": "browser_start_failed", "stage": "login", "reason": "瀏覽器無法啟動", "capture_status": "unavailable"},
            {"reason_code": "password_change_required", "reason": "密碼須更新", "capture_status": "captured", "image_redacted": False, "image_png": "not-png"},
            {},
        )):
            response = self.client.post("/api/sinposmart/events", headers={"X-Credential-Sync-Token": "sync-token"}, json={
                "event_id": f"login-no-image-{index}", "fire_day": fire_day, "occurred_at": f"{fire_day}T12:00:0{index}",
                "record_type": "login_failed", "status": "failed", "error": "登入失敗", "snapshot": {"login_diagnostic": diagnostic},
            })
            self.assertEqual(response.status_code, 200)
        body = self.client.get(f"/admin/sinposmart?fire_day={fire_day}").get_data(as_text=True)
        self.assertIn("瀏覽器無法啟動", body)
        self.assertIn("未取得可顯示的遮蔽截圖", body)
        self.assertIn(">密碼須更新</span>", body)
        self.assertNotIn("data:image/png", body)
        day = app_module.sinposmart_store().read_day(fire_day)
        self.assertEqual(len(day["events"]), 3)
        self.assertNotIn("image_png", json.dumps(day["events"]))

    def test_sinposmart_login_capture_failure_reason_is_stored_and_rendered(self):
        os.environ["CREDENTIAL_SYNC_TOKEN"] = "sync-token"
        fire_day = datetime.now().date().isoformat()
        cases = (
            ("redaction_failed", "JavascriptException", "遮蔽頁面時發生錯誤，未執行截圖。"),
            ("screenshot_failed", "NoSuchWindowException", "瀏覽器擷取截圖時發生錯誤。"),
            ("redaction_rejected", "", "欄位或文字遮蔽檢查未通過，未執行截圖。"),
        )
        for index, (code, error_type, expected_reason) in enumerate(cases):
            response = self.client.post("/api/sinposmart/events", headers={"X-Credential-Sync-Token": "sync-token"}, json={
                "event_id": f"capture-error-{index}", "fire_day": fire_day, "occurred_at": f"{fire_day}T22:10:0{index}",
                "record_type": "login_failed", "status": "failed", "error": "帳號密碼有誤或尚未申請帳號權限",
                "snapshot": {"login_method": "automatic", "login_diagnostic": {
                    "reason_code": "invalid_credentials", "stage": "login", "reason": "帳號密碼有誤或尚未申請帳號權限",
                    "capture_status": "unavailable", "image_redacted": False,
                    "capture_error_code": code, "capture_error_type": error_type,
                    "capture_error": "<script>alert('xss')</script> private-capture-message token=private-token",
                }},
            })
            self.assertEqual(response.status_code, 200)
        day = app_module.sinposmart_store().read_day(fire_day)
        diagnostic_by_id = {event["event_id"]: event["snapshot"]["login_diagnostic"] for event in day["events"]}
        for index, (code, error_type, expected_reason) in enumerate(cases):
            diagnostic = diagnostic_by_id[f"capture-error-{index}"]
            self.assertEqual(diagnostic["capture_error_code"], code)
            self.assertEqual(diagnostic["capture_error"], expected_reason)
            self.assertEqual(diagnostic["capture_error_type"], error_type)
            self.assertEqual(diagnostic["reason_code"], "invalid_credentials")
        body = self.client.get(f"/admin/sinposmart?fire_day={fire_day}").get_data(as_text=True)
        for code, error_type, expected_reason in cases:
            self.assertIn(f"截圖失敗原因：{expected_reason}", body)
            if error_type:
                self.assertIn(f"例外類別：{error_type}", body)
        stored = app_module.sinposmart_store().path_for_day(fire_day).read_text(encoding="utf-8")
        for unsafe in ("<script>alert('xss')</script>", "private-capture-message", "private-token"):
            self.assertNotIn(unsafe, body)
            self.assertNotIn(unsafe, stored)
        self.assertNotIn('class="login-page-image"', body)

    def test_sinposmart_login_capture_legacy_failure_remains_unknown_without_rewriting_events(self):
        os.environ["CREDENTIAL_SYNC_TOKEN"] = "sync-token"
        fire_day = datetime.now().date().isoformat()
        for index, status in enumerate(("unavailable", "oversize")):
            response = self.client.post("/api/sinposmart/events", headers={"X-Credential-Sync-Token": "sync-token"}, json={
                "event_id": f"legacy-capture-{index}", "fire_day": fire_day, "occurred_at": f"{fire_day}T22:10:0{index}",
                "record_type": "login_failed", "status": "failed", "error": "登入失敗",
                "snapshot": {"login_diagnostic": {"reason_code": "invalid_credentials", "reason": "帳號密碼有誤",
                    "capture_status": status, "image_redacted": False}},
            })
            self.assertEqual(response.status_code, 200)
        path = app_module.sinposmart_store().path_for_day(fire_day)
        original = path.read_bytes()
        page = self.client.get(f"/admin/sinposmart?fire_day={fire_day}")
        self.assertEqual(page.status_code, 200)
        body = page.get_data(as_text=True)
        self.assertEqual(body.count("舊版未記錄截圖失敗細節，無法確認原因。"), 1)
        self.assertIn("圖片超過保存限制", body)
        self.assertEqual(path.read_bytes(), original)
        diagnostic = next(event for event in app_module.sinposmart_store().read_day(fire_day)["events"] if event["event_id"] == "legacy-capture-0")["snapshot"]["login_diagnostic"]
        self.assertFalse(diagnostic.get("capture_error_code"))
        self.assertFalse(diagnostic.get("capture_error"))

    def test_sinposmart_login_capture_server_rejection_is_visible_without_exposing_client_message(self):
        os.environ["CREDENTIAL_SYNC_TOKEN"] = "sync-token"
        fire_day = datetime.now().date().isoformat()
        response = self.client.post("/api/sinposmart/events", headers={"X-Credential-Sync-Token": "sync-token"}, json={
            "event_id": "server-image-rejected", "fire_day": fire_day, "occurred_at": f"{fire_day}T22:10:07",
            "record_type": "login_failed", "status": "failed", "error": "帳號密碼有誤",
            "snapshot": {"login_diagnostic": {"reason_code": "invalid_credentials", "reason": "帳號密碼有誤",
                "capture_status": "captured", "image_redacted": True, "image_png": "not-png",
                "capture_error_code": "driver_unavailable", "capture_error": "private-rejection-message",
                "capture_error_type": "RuntimeError"}},
        })
        self.assertEqual(response.status_code, 200)
        diagnostic = app_module.sinposmart_store().read_day(fire_day)["events"][0]["snapshot"]["login_diagnostic"]
        self.assertEqual(diagnostic["capture_error_code"], "server_image_rejected")
        self.assertEqual(diagnostic["capture_error_type"], "")
        body = self.client.get(f"/admin/sinposmart?fire_day={fire_day}").get_data(as_text=True)
        self.assertIn("截圖失敗原因：後台圖片安全或格式驗證未通過，未保存截圖。", body)
        self.assertNotIn("private-rejection-message", body)
        self.assertNotIn('class="login-page-image"', body)

    def test_sinposmart_admin_compacts_login_and_logout_badges(self):
        os.environ["CREDENTIAL_SYNC_TOKEN"] = "sync-token"
        fire_day = datetime.now().date().isoformat()
        cases = [
            ("login", "login", {"login_method": "automatic"}, "ok", ""),
            ("login_failed", "login", {"login_method": "manual"}, "failed", "驗證服務暫時無回應"),
            ("login", "login", {}, "ok", ""),
            ("logout", "logout", {"logout_method": "automatic"}, "ok", ""),
            ("logout", "logout", {"logout_method": "manual"}, "ok", ""),
            ("logout", "update", {}, "ok", ""),
            ("logout", "logout", {}, "ok", ""),
            ("logout", "logout", {"logout_method": "system"}, "ok", ""),
        ]
        for index, (record_type, trigger, snapshot, status, error) in enumerate(cases):
            response = self.client.post("/api/sinposmart/events", headers={"X-Credential-Sync-Token": "sync-token"}, json={
                "event_id": f"login-method-{index}", "fire_day": fire_day,
                "occurred_at": f"{fire_day}T12:00:{index:02d}", "record_type": record_type,
                "trigger_type": trigger, "status": status, "error": error,
                "content": "更新前登出" if trigger == "update" else "",
                "actor_no": "10", "snapshot": snapshot,
            })
            self.assertEqual(response.status_code, 200)
        body = self.client.get(f"/admin/sinposmart?fire_day={fire_day}").get_data(as_text=True)
        section = body.split('aria-label="登入狀態"', 1)[1].split('</details>', 1)[0]
        for label in ("自動登入", "手動登入", "方式未記錄", "登入成功", "登入失敗", "自動登出", "手動登出", "更新前登出", "系統登出", "登出"):
            self.assertIn(f'>{label}</span>', section)
        for repeated in ('class="event-meta"', 'class="event-steps"', "登入時間", "登出時間", "登入 · 登入", "登出 · 更新"):
            self.assertNotIn(repeated, section)
        self.assertEqual(section.count('class="event-time"'), len(cases))
        self.assertEqual(section.count("更新前登出"), 1)
        self.assertIn("驗證服務暫時無回應", section)
        self.assertIn('class="status complete">登入成功</span>', section)
        self.assertIn('class="status failed">登入失敗</span>', section)
        self.assertIn('class="status session-update">更新前登出</span>', section)
        for label in ("自動登出", "手動登出", "系統登出", "登出"):
            self.assertIn(f'class="status session-out">{label}</span>', section)

    def test_sinposmart_admin_login_section_can_show_logout(self):
        os.environ["CREDENTIAL_SYNC_TOKEN"] = "sync-token"
        headers = {"X-Credential-Sync-Token": "sync-token"}
        fire_day = datetime.now().date().isoformat()
        for event in [
            {
                "event_id": "evt-login-web",
                "occurred_at": f"{fire_day}T16:30:40",
                "record_type": "login",
                "status": "ok",
                "actor_no": "27",
                "display_name": "27番 隊員 林宏為 - tyfd01027",
            },
            {
                "event_id": "evt-logout-web",
                "occurred_at": f"{fire_day}T18:05:12",
                "record_type": "logout",
                "status": "ok",
                "actor_no": "27",
                "display_name": "27番 隊員 林宏為",
            },
        ]:
            response = self.client.post("/api/sinposmart/events", headers=headers, json=event)
            self.assertEqual(response.status_code, 200)

        page = self.client.get("/admin/sinposmart")
        body = html.unescape(page.data.decode("utf-8"))

        self.assertIn("登入狀態", body)
        self.assertIn("27番 隊員 林宏為", body)
        self.assertIn("登出", body)
        self.assertIn("18:05:12", body)
        self.assertNotIn("tyfd01027", body)

    def test_sinposmart_admin_login_section_shows_update_logout_context(self):
        os.environ["CREDENTIAL_SYNC_TOKEN"] = "sync-token"
        headers = {"X-Credential-Sync-Token": "sync-token"}
        fire_day = datetime.now().date().isoformat()
        for event in [
            {
                "event_id": "evt-update-logout-first",
                "occurred_at": f"{fire_day}T07:04:00",
                "record_type": "logout",
                "trigger_type": "manual",
                "status": "ok",
                "actor_no": "8",
                "display_name": "\u0038\u756a \u968a\u54e1 \u66fe\u5f65\u7db8",
            },
            {
                "event_id": "evt-update-logout-second",
                "occurred_at": f"{fire_day}T07:19:54",
                "record_type": "logout",
                "trigger_type": "update",
                "status": "ok",
                "actor_no": "8",
                "display_name": "\u0038\u756a \u968a\u54e1 \u66fe\u5f65\u7db8",
                "content": "\u66f4\u65b0\u524d\u767b\u51fa",
            },
            {
                "event_id": "evt-update-logout-second",
                "occurred_at": f"{fire_day}T07:20:10",
                "record_type": "logout",
                "trigger_type": "update",
                "status": "ok",
                "actor_no": "8",
                "display_name": "\u0038\u756a \u968a\u54e1 \u66fe\u5f65\u7db8",
                "content": "\u66f4\u65b0\u524d\u767b\u51fa",
            },
        ]:
            response = self.client.post("/api/sinposmart/events", headers=headers, json=event)
            self.assertEqual(response.status_code, 200)

        page = self.client.get("/admin/sinposmart")
        body = html.unescape(page.data.decode("utf-8"))

        self.assertIn("\u0038\u756a \u968a\u54e1 \u66fe\u5f65\u7db8", body)
        self.assertIn("\u66f4\u65b0\u524d\u767b\u51fa", body)
        self.assertNotIn("\u767b\u51fa \u00b7 \u66f4\u65b0", body)
        self.assertNotIn("\u91cd\u8907 2 \u6b21", body)

    def test_sinposmart_admin_shows_login_logout_times_and_sinposmart_version(self):
        os.environ["CREDENTIAL_SYNC_TOKEN"] = "sync-token"
        fire_day = datetime.now().date().isoformat()
        original_version_info = getattr(app_module, "sinposmart_admin_version_info", None)
        app_module.sinposmart_admin_version_info = lambda _selected_day=None: {
            "label": "SinpoSmart 公務電腦",
            "version": "2026.06.19.0730",
            "detail": "GitHub latest",
        }
        try:
            headers = {"X-Credential-Sync-Token": "sync-token"}
            for event in [
                {
                    "event_id": "evt-login-logout-version-web-1",
                    "occurred_at": f"{fire_day}T16:30:40",
                    "record_type": "login",
                    "status": "ok",
                    "actor_no": "27",
                    "display_name": "27番 隊員 林宏為 - tyfd01027",
                },
                {
                    "event_id": "evt-login-logout-version-web-2",
                    "occurred_at": f"{fire_day}T18:05:12",
                    "record_type": "logout",
                    "status": "ok",
                    "actor_no": "27",
                    "display_name": "27番 隊員 林宏為",
                },
            ]:
                response = self.client.post("/api/sinposmart/events", headers=headers, json=event)
                self.assertEqual(response.status_code, 200)

            page = self.client.get("/admin/sinposmart")
            body = html.unescape(page.data.decode("utf-8"))

            self.assertIn("系統版本", body)
            self.assertIn("SinpoSmart 公務電腦", body)
            self.assertIn("2026.06.19.0730", body)
            self.assertNotIn("救護 worker", body)
            self.assertNotIn("登入時間", body)
            self.assertNotIn("登出時間", body)
            self.assertIn("16:30:40", body)
            self.assertIn("18:05:12", body)
        finally:
            if original_version_info is None:
                delattr(app_module, "sinposmart_admin_version_info")
            else:
                app_module.sinposmart_admin_version_info = original_version_info

    def test_sinposmart_admin_prefers_reported_installed_version(self):
        os.environ["CREDENTIAL_SYNC_TOKEN"] = "sync-token"
        fire_day = datetime.now().date().isoformat()
        response = self.client.post(
            "/api/sinposmart/events",
            headers={"X-Credential-Sync-Token": "sync-token"},
            json={
                "event_id": "evt-sinposmart-installed-version",
                "occurred_at": f"{fire_day}T20:00:00",
                "record_type": "login",
                "status": "ok",
                "actor_no": "5",
                "display_name": "5番 小隊長 張鴻志",
                "snapshot": {"app_version": "2026.06.18.2201-installed"},
            },
        )

        self.assertEqual(response.status_code, 200)
        page = self.client.get("/admin/sinposmart")
        body = html.unescape(page.data.decode("utf-8"))

        self.assertIn("SinpoSmart 公務電腦", body)
        self.assertIn("2026.06.18.2201-installed", body)
        self.assertIn("公務電腦已安裝", body)

    def test_sinposmart_admin_login_section_prefers_person_name_over_account(self):
        os.environ["CREDENTIAL_SYNC_TOKEN"] = "sync-token"
        headers = {"X-Credential-Sync-Token": "sync-token"}
        fire_day = datetime.now().date().isoformat()
        for event in [
            {
                "event_id": "evt-login-account-web",
                "occurred_at": f"{fire_day}T11:08:39",
                "record_type": "login",
                "status": "ok",
                "actor_no": "8",
                "display_name": "8番 tyfd01510",
            },
            {
                "event_id": "evt-login-name-web",
                "occurred_at": f"{fire_day}T10:47:28",
                "record_type": "login",
                "status": "ok",
                "actor_no": "8",
                "display_name": "8番 隊員 曾彥綸",
            },
        ]:
            response = self.client.post("/api/sinposmart/events", headers=headers, json=event)
            self.assertEqual(response.status_code, 200)

        page = self.client.get("/admin/sinposmart")
        body = html.unescape(page.data.decode("utf-8"))

        self.assertIn("登入狀態", body)
        self.assertIn("8番 隊員 曾彥綸", body)
        self.assertIn("11:08:39", body)
        self.assertIn("10:47:28", body)
        self.assertNotIn("8番 tyfd01510", body)

    def test_sinposmart_backend_hides_old_fire_days(self):
        os.environ["CREDENTIAL_SYNC_TOKEN"] = "sync-token"
        headers = {"X-Credential-Sync-Token": "sync-token"}
        old_fire_day = (datetime.now().date() - timedelta(days=30)).isoformat()
        current_fire_day = datetime.now().date().isoformat()
        old_response = self.client.post(
            "/api/sinposmart/events",
            headers=headers,
            json={
                "event_id": "evt-old-hidden",
                "occurred_at": f"{old_fire_day}T09:00:00",
                "record_type": "login",
                "status": "ok",
            },
        )
        current_response = self.client.post(
            "/api/sinposmart/events",
            headers=headers,
            json={
                "event_id": "evt-current-visible",
                "occurred_at": f"{current_fire_day}T09:00:00",
                "record_type": "login",
                "status": "ok",
            },
        )

        self.assertEqual(old_response.status_code, 200)
        self.assertEqual(current_response.status_code, 200)
        page = self.client.get("/admin/sinposmart")
        body = html.unescape(page.data.decode("utf-8"))

        self.assertNotIn(old_fire_day, body)
        self.assertIn(current_fire_day, body)

    def test_admin_public_pc_deduplicates_same_event_id(self):
        os.environ["WORKER_TOKEN"] = "test-token"
        worker_headers = {"X-Worker-Token": "test-token"}
        payload = {
            "event_id": "evt-dedupe-1",
            "task_id": "local-task-2",
            "task": {
                "task_id": "local-task-2",
                "case_reason": "?亦?",
                "case_address": "獢?撣??喳?",
            },
            "action": "???餅???",
            "status": "desktop_fast_completed",
        }

        first = self.client.post("/worker/public-pc-task-events", headers=worker_headers, json=payload)
        second = self.client.post("/worker/public-pc-task-events", headers=worker_headers, json=payload)

        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        reports = app_module.public_pc_reports()
        self.assertEqual(len(reports), 1)
        self.assertEqual(len(reports[0]["events"]), 1)
        self.assertEqual(reports[0]["events"][0]["event_id"], "evt-dedupe-1")

    def test_admin_public_pc_reconciliation_reclassifies_task_and_preserves_failure_event(self):
        os.environ["WORKER_TOKEN"] = "test-token"
        headers = {"X-Worker-Token": "test-token"}
        task = {
            "task_id": "legacy-reclassified-task",
            "case_reason": "急病",
            "case_address": "校正案件地址",
            "vehicle": "新坡92",
        }
        failed = self.client.post(
            "/worker/public-pc-task-events",
            headers=headers,
            json={
                "event_id": "evt-legacy-failed",
                "task_id": task["task_id"],
                "task": task,
                "action": "四站登打部分失敗",
                "status": "consumables_failed",
                "detail": "耗材儲存未取得明確成功回應：未出現確認訊息",
                "overall_status": "desktop_fast_completed_with_errors",
                "site_statuses": {
                    "duty_work_log": {"status": "duty_work_log_saved"},
                    "vehicle_mileage": {"status": "vehicle_mileage_saved"},
                    "consumables": {"status": "consumables_failed"},
                    "disinfection": {"status": "disinfection_saved"},
                },
            },
        )
        corrected = self.client.post(
            "/worker/public-pc-task-events",
            headers=headers,
            json={
                "event_id": "evt-legacy-corrected",
                "task_id": task["task_id"],
                "task": task,
                "action": "舊版無提示儲存狀態自動校正",
                "status": "legacy_silent_save_reconciled",
                "detail": "舊版無提示儲存誤判已修正：耗材。",
                "overall_status": "desktop_fast_completed",
                "site_statuses": {
                    "duty_work_log": {"status": "duty_work_log_saved"},
                    "vehicle_mileage": {"status": "vehicle_mileage_saved"},
                    "consumables": {"status": "consumables_saved"},
                    "disinfection": {"status": "disinfection_saved"},
                },
            },
        )

        reports = app_module.public_pc_reports()
        failed_page = html.unescape(self.client.get("/admin/public-pc?result=failed").get_data(as_text=True))
        success_page = html.unescape(self.client.get("/admin/public-pc?result=success").get_data(as_text=True))

        self.assertEqual(failed.status_code, 200)
        self.assertEqual(corrected.status_code, 200)
        self.assertEqual(len(reports), 1)
        self.assertEqual(reports[0]["overall_status"], "desktop_fast_completed")
        self.assertEqual(reports[0]["site_statuses"]["consumables"]["status"], "consumables_saved")
        self.assertEqual([event["event_id"] for event in reports[0]["events"]], [
            "evt-legacy-failed",
            "evt-legacy-corrected",
        ])
        self.assertNotIn("校正案件地址", failed_page)
        self.assertIn("校正案件地址", success_page)
        self.assertIn("成功案件 1", success_page)
        self.assertIn("失敗案件 0", success_page)

    def test_admin_main_status_uses_full_completion_not_last_single_site_action(self):
        task = app_module.request_from_form(self.valid_task_data()).to_dict()
        site_statuses = {
            site_key: {
                "status": f"{site_key}_saved",
                "detail": "saved",
            }
            for site_key in (
                "duty_work_log",
                "vehicle_mileage",
                "consumables",
                "disinfection",
            )
        }
        site_statuses["fuel_record"] = {"status": "not_started", "detail": ""}
        app_module.upsert_public_pc_report(
            {
                "event_id": "single-final-event",
                "task_id": task["task_id"],
                "task": task,
                "title": "最後單站補打",
                "action": "單站補打成功：消毒",
                "status": "disinfection_saved",
                "overall_status": "desktop_fast_completed",
                "site_statuses": site_statuses,
            }
        )

        body = html.unescape(
            self.client.get("/admin/public-pc").get_data(as_text=True)
        )

        self.assertIn("四站登打完成", body)
        self.assertIn("單站補打成功：消毒", body)
        self.assertIn("消毒｜儲存確認｜已完成", body)
        report = app_module.public_pc_reports()[0]
        self.assertTrue(report["completion"]["all_complete"])
        self.assertEqual(report["completion"]["site_count_label"], "四站")

    def test_admin_success_filter_excludes_premature_overall_success(self):
        task = app_module.request_from_form(self.valid_task_data()).to_dict()
        app_module.upsert_public_pc_report(
            {
                "event_id": "premature-success",
                "task_id": task["task_id"],
                "task": task,
                "title": "只有消毒完成",
                "action": "單站補打成功：消毒",
                "status": "desktop_fast_completed",
                "overall_status": "desktop_fast_completed",
                "completion": {"all_complete": True},
                "site_statuses": {
                    "duty_work_log": {"status": "not_started"},
                    "vehicle_mileage": {"status": "not_started"},
                    "fuel_record": {"status": "not_started"},
                    "consumables": {"status": "not_started"},
                    "disinfection": {"status": "disinfection_saved"},
                },
            }
        )

        success_body = html.unescape(
            self.client.get("/admin/public-pc?result=success").get_data(
                as_text=True
            )
        )

        self.assertNotIn("只有消毒完成", success_body)
        report = app_module.public_pc_reports()[0]
        self.assertFalse(report["completion"]["all_complete"])

    def test_remote_update_command_is_idempotent_and_worker_authenticated(self):
        os.environ["WORKER_TOKEN"] = "test-token"

        first = self.post_remote_update()
        second = self.post_remote_update()

        self.assertEqual(first.status_code, 302)
        self.assertEqual(second.status_code, 302)
        command = app_module.read_remote_update_command()
        request_id = command["request_id"]
        self.assertEqual(command["status"], "pending")
        self.assertEqual(self.client.get("/worker/remote-update").status_code, 403)

        response = self.client.get(
            "/worker/remote-update?worker_id=PC-01&package_version=2026.07.10.1950",
            headers={"X-Worker-Token": "test-token"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["command"]["request_id"], request_id)
        self.assertEqual(app_module.read_remote_update_command()["worker_id"], "PC-01")
        self.assertEqual(app_module.read_remote_update_command()["before_version"], "2026.07.10.1950")

    def test_remote_update_command_is_owned_by_first_worker_that_claims_it(self):
        os.environ["WORKER_TOKEN"] = "test-token"
        self.post_remote_update()
        headers = {"X-Worker-Token": "test-token"}

        first = self.client.get("/worker/remote-update?worker_id=PC-01", headers=headers)
        second = self.client.get("/worker/remote-update?worker_id=PC-02", headers=headers)
        request_id = first.get_json()["command"]["request_id"]
        foreign_status = self.client.post(
            f"/worker/remote-update/{request_id}/status",
            headers=headers,
            json={"status": "updating", "worker_id": "PC-02", "detail": "foreign"},
        )

        self.assertIsNone(second.get_json()["command"])
        self.assertEqual(foreign_status.status_code, 409)
        command = app_module.read_remote_update_command()
        self.assertEqual(command["worker_id"], "PC-01")
        self.assertEqual(command["status"], "pending")

    def test_remote_update_status_requires_token_and_valid_transition(self):
        os.environ["WORKER_TOKEN"] = "test-token"
        self.post_remote_update()
        request_id = app_module.read_remote_update_command()["request_id"]
        status_url = f"/worker/remote-update/{request_id}/status"

        self.assertEqual(self.client.post(status_url, json={"status": "waiting_busy"}).status_code, 403)
        self.assertEqual(
            self.client.post(
                status_url,
                headers={"X-Worker-Token": "test-token"},
                json={"status": "unknown"},
            ).status_code,
            400,
        )

        waiting = self.client.post(
            status_url,
            headers={"X-Worker-Token": "test-token"},
            json={"status": "waiting_busy", "detail": "勤務登打仍在執行。", "worker_id": "PC-01"},
        )
        updating = self.client.post(
            status_url,
            headers={"X-Worker-Token": "test-token"},
            json={"status": "updating", "detail": "開始背景更新。", "worker_id": "PC-01"},
        )
        completed = self.client.post(
            status_url,
            headers={"X-Worker-Token": "test-token"},
            json={
                "status": "completed",
                "detail": "遠端更新完成。",
                "worker_id": "PC-01",
                "installed_version": "2026.07.11.1548",
            },
        )

        self.assertEqual(waiting.status_code, 200)
        self.assertEqual(updating.status_code, 200)
        self.assertEqual(completed.status_code, 200)
        command = app_module.read_remote_update_command()
        self.assertEqual(command["status"], "completed")
        self.assertEqual(command["installed_version"], "2026.07.11.1548")
        reopened = self.client.post(
            status_url,
            headers={"X-Worker-Token": "test-token"},
            json={"status": "waiting_idle", "detail": "late message"},
        )
        repeated = self.client.post(
            status_url,
            headers={"X-Worker-Token": "test-token"},
            json={"status": "completed", "detail": "duplicate result"},
        )
        self.assertEqual(reopened.status_code, 409)
        self.assertEqual(repeated.status_code, 200)
        self.assertEqual(app_module.read_remote_update_command()["detail"], "遠端更新完成。")
        self.assertIsNone(
            self.client.get(
                "/worker/remote-update?worker_id=PC-01",
                headers={"X-Worker-Token": "test-token"},
            ).get_json()["command"]
        )
        self.assertEqual(
            self.client.post(
                "/worker/remote-update/not-current/status",
                headers={"X-Worker-Token": "test-token"},
                json={"status": "failed"},
            ).status_code,
            404,
        )

    def test_sinposmart_admin_renders_pending_update_with_timezone_timestamp(self):
        os.environ["WORKER_TOKEN"] = "test-token"
        now = datetime(2026, 10, 24, 18, 0, 0)
        taipei = timezone(timedelta(hours=8))

        class FixtureClock(datetime):
            @classmethod
            def now(cls, tz=None):
                return now if tz is None else now.replace(tzinfo=taipei).astimezone(tz)

        command = {
            "request_id": "pending-aware-timestamp", "target": "duty_gui", "status": "pending",
            "requested_at": "2026-10-24T17:59:30+08:00", "updated_at": "2026-10-24T17:59:30+08:00",
        }
        path = app_module.remote_update_command_file("duty_gui")
        app_module.write_json_atomic(path, command)
        with mock.patch.object(app_module, "datetime", FixtureClock), \
                mock.patch.object(app_module, "sinposmart_admin_version_info", return_value={}), \
                mock.patch.dict(os.environ, {"REMOTE_UPDATE_STALE_SECONDS": "60"}):
            response = self.client.get("/admin/sinposmart")
        self.assertEqual(response.status_code, 200)
        self.assertIn("更新命令進行中", response.get_data(as_text=True))
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")), command)

    def test_remote_update_staleness_compares_timezone_timestamps_at_same_instant(self):
        taipei = timezone(timedelta(hours=8))
        local_now = datetime(2026, 10, 24, 18, 0, 0)
        aware_now = local_now.replace(tzinfo=taipei)
        with mock.patch.dict(os.environ, {"REMOTE_UPDATE_STALE_SECONDS": "60"}):
            for age, stale in ((59, False), (60, False), (61, True)):
                updated = aware_now - timedelta(seconds=age)
                timestamps = (
                    updated.replace(tzinfo=None).isoformat(), updated.isoformat(),
                    updated.astimezone(timezone.utc).isoformat(),
                    updated.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
                )
                for target in ("duty_gui", "ambulance_worker"):
                    for now in (local_now, aware_now, aware_now.astimezone(timezone.utc)):
                        for timestamp in timestamps:
                            with self.subTest(target=target, now=now, timestamp=timestamp, age=age):
                                self.assertEqual(app_module.remote_update_command_is_stale({
                                    "target": target, "status": "pending", "updated_at": timestamp,
                                }, now=now), stale)

    def test_remote_update_staleness_uses_taipei_now_on_utc_host(self):
        utc_now = datetime(2026, 10, 24, 10, 0, 0, tzinfo=timezone.utc)

        class FixtureClock(datetime):
            @classmethod
            def now(cls, tz=None):
                return utc_now.replace(tzinfo=None) if tz is None else utc_now.astimezone(tz)

        with mock.patch.object(app_module, "datetime", FixtureClock), \
                mock.patch.dict(os.environ, {"REMOTE_UPDATE_STALE_SECONDS": "60"}):
            for timestamp, stale in (("2026-10-24T17:59:01", False), ("2026-10-24T17:58:59+08:00", True)):
                with self.subTest(timestamp=timestamp):
                    self.assertEqual(app_module.remote_update_command_is_stale({
                        "target": "duty_gui", "status": "pending", "updated_at": timestamp,
                    }), stale)

    def test_duty_gui_waiting_staleness_uses_newest_mixed_timezone_heartbeat(self):
        now = datetime(2026, 10, 24, 18, 0, 0)
        cases = (
            ("2026-10-24T17:58:59+08:00", "2026-10-24T17:59:01", False),
            ("2026-10-24T17:58:59", "2026-10-24T09:59:01+00:00", False),
            ("2026-10-24T17:58:59+08:00", "2026-10-24T09:59:01Z", False),
            ("2026-10-24T09:58:59+00:00", "2026-10-24T17:59:01+08:00", False),
            ("2026-10-24T17:59:01", "2026-10-24T09:58:59Z", False),
            ("2026-10-24T17:59:01+08:00", "2026-10-24T09:58:59+00:00", False),
            ("2026-10-24T17:58:58", "2026-10-24T09:58:59Z", True),
            ("2026-10-24T17:58:59+08:00", "2026-10-24T09:59:00Z", False),
        )
        with mock.patch.dict(os.environ, {"REMOTE_UPDATE_STALE_SECONDS": "60"}):
            for status in ("waiting_idle", "waiting_busy"):
                for updated, last_seen, stale in cases:
                    with self.subTest(status=status, updated=updated, last_seen=last_seen):
                        self.assertEqual(app_module.remote_update_command_is_stale({
                            "target": "duty_gui", "status": status, "worker_id": "PC-01",
                            "updated_at": updated, "last_seen_at": last_seen,
                        }, now=now), stale)

    def test_owned_duty_gui_stage_keeps_handoff_when_timezone_timestamp_is_old(self):
        now = datetime(2026, 10, 24, 18, 0, 0)
        for status in ("staged", "waiting_handoff"):
            with self.subTest(status=status):
                self.assertFalse(app_module.remote_update_command_is_stale({
                    "target": "duty_gui", "status": status, "worker_id": "PC-01",
                    "updated_at": "2026-10-23T01:00:00+08:00", "last_seen_at": "2026-10-22T17:00:00Z",
                }, now=now))

    def test_remote_update_active_command_expires_after_stale_limit(self):
        os.environ["WORKER_TOKEN"] = "test-token"
        with mock.patch.dict(os.environ, {"REMOTE_UPDATE_STALE_SECONDS": "60"}):
            self.post_remote_update()
            command = app_module.read_remote_update_command()
            command["updated_at"] = (datetime.now() - timedelta(seconds=61)).isoformat(timespec="seconds")
            app_module.write_json_atomic(app_module.remote_update_command_file(), command)

            response = self.client.get(
                "/worker/remote-update?worker_id=PC-01",
                headers={"X-Worker-Token": "test-token"},
            )

        self.assertIsNone(response.get_json()["command"])
        self.assertEqual(app_module.read_remote_update_command()["status"], "timed_out")

    def test_owned_duty_gui_staged_command_survives_offline_until_safe_handoff(self):
        os.environ["CREDENTIAL_SYNC_TOKEN"] = "sinposmart-token"
        headers = {"X-Credential-Sync-Token": "sinposmart-token"}
        old = (datetime.now() - timedelta(hours=9)).isoformat(timespec="seconds")
        for status in ("staged", "waiting_handoff"):
            with self.subTest(status=status):
                command = {"request_id": "same-offline-stage", "target": "duty_gui", "worker_id": "PC-01",
                           "status": status, "requested_at": old, "updated_at": old, "last_seen_at": old}
                app_module.write_json_atomic(app_module.remote_update_command_file("duty_gui"), command)
                other = self.client.get("/api/sinposmart/remote-update?worker_id=PC-02", headers=headers)
                self.assertIsNone(other.get_json()["command"])
                self.assertEqual(app_module.read_remote_update_command("duty_gui")["status"], status)
                response = self.client.get("/api/sinposmart/remote-update?worker_id=PC-01", headers=headers)
                restored = response.get_json()["command"]
                self.assertEqual(restored["request_id"], command["request_id"])
                self.assertEqual(restored["worker_id"], "PC-01")
                self.assertEqual(restored["status"], status)
                self.assertEqual(restored["requested_at"], old)
                self.assertGreater(restored["last_seen_at"], old)

    def test_unclaimed_duty_gui_stage_and_other_states_keep_stale_deadline(self):
        old = (datetime.now() - timedelta(hours=9)).isoformat(timespec="seconds")
        for status in ("staged", "waiting_handoff"):
            for owner in ("", "   "):
                with self.subTest(status=status, owner=owner):
                    self.assertTrue(app_module.remote_update_command_is_stale({
                        "target": "duty_gui", "status": status, "worker_id": owner,
                        "requested_at": old, "updated_at": old, "last_seen_at": old,
                    }))
        for target in ("duty_gui", "ambulance_worker"):
            for status in ("pending", "preparing", "applying", "updating", "waiting_busy", "waiting_idle"):
                with self.subTest(target=target, status=status):
                    self.assertTrue(app_module.remote_update_command_is_stale({
                        "target": target, "status": status, "worker_id": "PC-01",
                        "requested_at": old, "updated_at": old, "last_seen_at": old,
                    }))
        for status in ("staged", "waiting_handoff"):
            with self.subTest(target="ambulance_worker", status=status):
                self.assertTrue(app_module.remote_update_command_is_stale({
                    "target": "ambulance_worker", "status": status, "worker_id": "PC-01", "updated_at": old,
                }))

    def test_duty_gui_waiting_command_uses_heartbeat_but_install_deadline_does_not(self):
        os.environ["CREDENTIAL_SYNC_TOKEN"] = "sinposmart-token"
        old = (datetime.now() - timedelta(hours=9)).isoformat(timespec="seconds")
        fresh = datetime.now().isoformat(timespec="seconds")
        for status in ("staged", "waiting_handoff", "waiting_busy", "waiting_idle", "preparing", "applying", "updating"):
            for heartbeat in (old, fresh):
                with self.subTest(status=status, heartbeat=heartbeat):
                    command = {"request_id": "heartbeat-test", "target": "duty_gui", "worker_id": "PC-01",
                               "status": status, "requested_at": old, "updated_at": old, "last_seen_at": heartbeat}
                    app_module.write_json_atomic(app_module.remote_update_command_file("duty_gui"), command)
                    self.client.get("/api/sinposmart/remote-update?worker_id=PC-01",
                                    headers={"X-Credential-Sync-Token": "sinposmart-token"})
                    saved = app_module.read_remote_update_command("duty_gui")
                    waiting = status in {"staged", "waiting_handoff", "waiting_busy", "waiting_idle"}
                    staged = status in {"staged", "waiting_handoff"}
                    self.assertEqual(saved["status"], status if staged or waiting and heartbeat == fresh else "timed_out")

    def test_duty_gui_expired_command_accepts_only_owned_install_proof(self):
        os.environ["CREDENTIAL_SYNC_TOKEN"] = "sinposmart-token"
        headers = {"X-Credential-Sync-Token": "sinposmart-token"}
        old = (datetime.now() - timedelta(hours=9)).isoformat(timespec="seconds")
        command = {"request_id": "late-install", "target": "duty_gui", "worker_id": "PC-01",
                   "status": "applying", "updated_at": old, "last_seen_at": old}
        app_module.write_json_atomic(app_module.remote_update_command_file("duty_gui"), command)
        expired = self.client.get("/api/sinposmart/remote-update?worker_id=PC-01", headers=headers).get_json()["command"]
        self.assertIsNotNone(expired)
        self.assertEqual(expired["status"], "timed_out")
        self.assertIsNone(self.client.get("/api/sinposmart/remote-update?worker_id=PC-02", headers=headers).get_json()["command"])
        endpoint = "/api/sinposmart/remote-update/late-install/status"
        proof = {"worker_id": "PC-01", "status": "completed", "installed_version": "2026.09.14.0900", "exit_code": 0}
        for change in ({"worker_id": "PC-02"}, {"installed_version": ""}, {"exit_code": 1}, {"status": "preparing"}):
            with self.subTest(change=change):
                self.assertEqual(self.client.post(endpoint, headers=headers, json={**proof, **change}).status_code, 409)
        accepted = self.client.post(endpoint, headers=headers, json=proof)
        self.assertEqual(accepted.status_code, 200)
        saved = accepted.get_json()["command"]
        self.assertEqual(saved["status"], "completed")
        self.assertEqual(saved["timed_out_at"], expired["completed_at"])
        self.assertEqual(saved["installed_version"], proof["installed_version"])
        self.assertEqual(self.client.post(endpoint, headers=headers, json=proof).status_code, 200)
        app_module.create_remote_update_command("duty_gui")
        self.assertEqual(self.client.post(endpoint, headers=headers, json=proof).status_code, 404)

    def test_duty_gui_remote_update_uses_separate_command_and_credential_token(self):
        os.environ["WORKER_TOKEN"] = "worker-token"
        os.environ["CREDENTIAL_SYNC_TOKEN"] = "sinposmart-token"
        admin = self.client.post(
            "/admin/sinposmart/remote-update",
            data={
                "csrf_token": app_module.remote_update_csrf_token(),
                "admin_token": "test-admin-token",
                "fire_day": "2026-09-11",
            },
        )
        self.assertEqual(admin.status_code, 302)
        self.assertEqual(admin.headers["Location"], "/admin/sinposmart?fire_day=2026-09-11")
        command = app_module.read_remote_update_command("duty_gui")
        self.assertEqual(command["target"], "duty_gui")
        self.assertEqual(app_module.read_remote_update_command(), {})

        denied = self.client.get(
            "/api/sinposmart/remote-update?worker_id=DUTY-GUI-01",
            headers={"X-Credential-Sync-Token": "wrong-token"},
        )
        claimed = self.client.get(
            "/api/sinposmart/remote-update?worker_id=DUTY-GUI-01&package_version=2026.09.11.0900",
            headers={"X-Credential-Sync-Token": "sinposmart-token"},
        )
        self.assertEqual(denied.status_code, 403)
        self.assertEqual(claimed.status_code, 200)
        self.assertEqual(claimed.get_json()["command"]["worker_id"], "DUTY-GUI-01")
        request_id = claimed.get_json()["command"]["request_id"]

        status = self.client.post(
            f"/api/sinposmart/remote-update/{request_id}/status",
            headers={"X-Credential-Sync-Token": "sinposmart-token"},
            json={
                "status": "preparing",
                "worker_id": "DUTY-GUI-01",
                "detail": "背景準備更新中。",
            },
        )
        self.assertEqual(status.status_code, 200)
        self.assertEqual(app_module.read_remote_update_command("duty_gui")["status"], "preparing")
        for next_status in ("staged", "waiting_handoff", "applying", "completed"):
            response = self.client.post(
                f"/api/sinposmart/remote-update/{request_id}/status",
                headers={"X-Credential-Sync-Token": "sinposmart-token"},
                json={
                    "status": next_status,
                    "worker_id": "DUTY-GUI-01",
                    "detail": f"{next_status}。",
                    "installed_version": "2026.09.11.1100" if next_status == "completed" else "",
                },
            )
            self.assertEqual(response.status_code, 200)
        self.assertEqual(app_module.read_remote_update_command("duty_gui")["status"], "completed")

    def test_worker_identity_requires_token_and_is_stable(self):
        self.assertEqual(self.client.get("/worker/identity").status_code, 403)
        os.environ["WORKER_TOKEN"] = "test-token"

        first = self.client.get("/worker/identity", headers={"X-Worker-Token": "test-token"}).get_json()
        second = self.client.get("/worker/identity", headers={"X-Worker-Token": "test-token"}).get_json()

        self.assertEqual(first["server"]["instance_id"], second["server"]["instance_id"])
        self.assertNotEqual(first["server"]["instance_id"], "")

    def _lifecycle_pair(self):
        os.environ["WORKER_TOKEN"] = "test-token"
        enabled = mock.patch.dict(os.environ, {"NAS_RECORD_FOLDERS_ENABLED": "true"})
        enabled.start()
        self.addCleanup(enabled.stop)
        root = app_module.artifacts_dir / "settings"
        root.mkdir(exist_ok=True)
        (root / "worker_task_dispatch.json").write_text('{"primary_worker_id":"sinposmart-duty-desk"}')
        server = self.client.get("/worker/identity", headers={"X-Worker-Token": "test-token"}).get_json()["server"]
        base = self._valid_control_payload(route={
            "name": "lan", "identity_status": "verified", "instance_id": server["instance_id"]})
        old = dict(base, worker_id="public-duty-pc", host_id="a" * 32, host_name="OLD-PC",
                   lifecycle_state="enabled", lifecycle_request_id="")
        main = dict(old, worker_id="sinposmart-duty-desk", host_id="b" * 32, host_name="DUTY-DESK")
        for payload in (main, old):
            self.assertEqual(self.post_worker_control(payload).status_code, 200)
        return old, main

    def _lifecycle_post(self, **changes):
        fields = dict(csrf_token=app_module.remote_update_csrf_token(), admin_token="test-admin-token",
                      action="disable", worker_id="public-duty-pc", host_id="a" * 32,
                      confirm_host="OLD-PC", previous_request_id="", primary_host_id="b" * 32)
        return self.client.post("/admin/public-pc/lifecycle", data={**fields, **changes})

    def test_oa_release_preserves_installed_background_reports_only_with_matching_pin(self):
        import time
        from unittest.mock import patch
        from ambulance_bot import auto_repair
        from werkzeug.exceptions import Conflict

        manifest = json.loads(Path(auto_repair.__file__).with_name("shadow-sites.json").read_bytes())
        identity = app_module.worker_server_identity_file()
        identity.parent.mkdir(parents=True, exist_ok=True)
        identity.write_text(json.dumps({"instance_id": "fixture"}), encoding="utf-8")
        for source in ("desktop", "worker"):
            current = manifest[source]
            prior = current["previous" if source == "desktop" else "oldest"]
            with self.subTest(source=source), patch.object(app_module, "_background_idle", return_value=True) as idle:
                item = dict(source=source, point=next(iter(app_module._BACKGROUND_POINTS[source])),
                            version=prior["version"], revision=prior["revision"], observed=int(time.time()),
                            server="fixture", pair=["a"*64, "b"*64], realm="background",
                            id=("c" if source == "desktop" else "d")*32)
                with app_module.app.test_request_context("/", method="POST", json=item):
                    self.assertEqual(app_module._receive_background(source).status_code, 200)
                idle.assert_called_once_with(source, prior["version"], "fixture")
                for bad in ({"revision": "0"*64}, {"version": "2000.01.01.0000"}):
                    with app_module.app.test_request_context("/", method="POST", json={**item, **bad}):
                        with self.assertRaises(Conflict):
                            app_module._receive_background(source)
                idle.return_value = False
                with app_module.app.test_request_context("/", method="POST", json=item):
                    with self.assertRaises(Conflict):
                        app_module._receive_background(source)
                if source == "worker":
                    self.assertEqual(auto_repair.return_monitor(
                        app_module.artifacts_dir, "fixture", prior["version"])["state"], "no_task")

    def test_oa_pause_shows_old_gui_warning_until_upgrade_and_matching_receipt(self):
        _, main = self._lifecycle_pair()
        os.environ["CREDENTIAL_SYNC_TOKEN"] = "sync-token"
        headers = {"X-Credential-Sync-Token": "sync-token"}
        pulse = self._gui_heartbeat_payload(app_version="2026.12.27.2248")

        def send():
            reply = self.client.post("/api/sinposmart/heartbeat", headers=headers, json=pulse).get_json()
            self.assertTrue(reply["accepted"])
            return reply

        def view():
            return self.client.get("/api/sinposmart/health").get_json()["oa_access"]

        send()
        self.assertEqual(view()["receipt_label"], "尚未下達指令")
        fields = dict(action="pause", workstation=pulse["workstation"], previous_revision="",
                      csrf_token=app_module.remote_update_csrf_token(), admin_token="test-admin-token")
        self.assertEqual(self.client.post("/admin/sinposmart/oa-access", data=fields).status_code, 302)
        pulse["sequence"] += 1
        command = send()["oa_access"]
        self.post_worker_control({**main, "oa_access_ack": command})
        pending = view()
        self.assertEqual(pending["label"], "已下達暫停")
        self.assertFalse(pending["gui_applied"])
        for note in ("2026.12.27.2248", "自動收通報仍可能執行", "更新至 2026.12.28.0157 以上",
                     "無須重按", "救護端已套用"):
            self.assertIn(note, pending["receipt_label"])
        html = self.client.get("/admin/sinposmart").get_data(as_text=True)
        self.assertIn(pending["receipt_label"], html)
        self.assertIn("text.textContent = view.receipt_label", html)

        health = app_module.duty_gui_health_view()
        for changes in ({"app_version": "未知"}, {"workstation": "OTHER-PC"}, {"app_version": "2026.12.29.1200"}):
            with self.subTest(changes=changes), mock.patch.object(app_module, "duty_gui_health_view",
                    return_value={**health, "gui": {**health["gui"], **changes}}):
                self.assertIn("值班台等待回報", view()["receipt_label"])
                self.assertNotIn("更新至", view()["receipt_label"])

        pulse.update(app_version="2026.12.28.0157", instance_id="bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
                     process_started_at="2026-10-18T01:01:00+00:00", sequence=1)
        self.assertEqual(send()["oa_access"], command)
        self.assertIn("值班台等待回報，尚未確認自動收通報已暫停", view()["receipt_label"])
        pulse.update(sequence=2, oa_access_ack=command)
        self.assertEqual(send()["oa_access"], command)
        self.assertIn("值班台已套用，自動收通報已暫停", view()["receipt_label"])
        health = app_module.duty_gui_health_view()
        for changes in ({"fresh": False}, {"workstation": "OTHER-PC"}, {"alive": False}):
            with self.subTest(changes=changes), mock.patch.object(app_module, "duty_gui_health_view",
                    return_value={**health, "gui": {**health["gui"], **changes}}):
                self.assertIn("目前狀態待確認", view()["receipt_label"])
                self.assertNotIn("自動收通報已暫停", view()["receipt_label"])

    def test_oa_resume_notice_keeps_roster_paused_and_receipts_separate(self):
        _, main = self._lifecycle_pair()
        os.environ["CREDENTIAL_SYNC_TOKEN"] = "sync-token"
        os.environ["WORKER_TOKEN"] = "test-token"
        pulse = self._gui_heartbeat_payload()

        def send(**updates):
            pulse["sequence"] += 1
            return self.client.post("/api/sinposmart/heartbeat",
                                    headers={"X-Credential-Sync-Token": "sync-token"},
                                    json={**pulse, **updates}).get_json()

        send()
        path = "/admin/sinposmart/oa-access"
        fields = dict(action="pause", workstation=pulse["workstation"], previous_revision="",
                      csrf_token=app_module.remote_update_csrf_token(), admin_token="test-admin-token")
        self.assertEqual(self.client.post(path, data=fields).status_code, 302)
        original = send()["oa_access"]
        fields.update(previous_revision=original["revision"], action="resume_notice")
        self.assertEqual(self.client.post(path, data={**fields, "admin_token": "bad"}).status_code, 403)
        self.assertEqual(self.client.post(path, data=fields).status_code, 302)
        self.assertEqual(self.client.post(path, data=fields).status_code, 409)
        gui = send(oa_access_ack=original)["oa_access"]
        worker = self.post_worker_control({**main, "oa_access_ack": original}).get_json()["oa_access"]
        self.assertNotEqual(original["revision"], gui["revision"])
        self.assertIs(gui["paused"], False)
        self.assertEqual(worker, {**gui, "paused": True})
        self.post_worker_control({**main, "oa_access_ack": gui})
        send(oa_access_ack=worker)
        health = self.client.get("/api/sinposmart/health").get_json()["oa_access"]
        self.assertFalse(health["worker_applied"] or health["gui_applied"])
        self.post_worker_control({**main, "oa_access_ack": worker})
        send(oa_access_ack=gui)
        health = self.client.get("/api/sinposmart/health").get_json()["oa_access"]
        self.assertTrue(health["worker_applied"] and health["gui_applied"])
        self.assertTrue(health["roster_paused"] and health["notice_only"])
        self.assertFalse(health["paused"])
        response = self.client.post("/worker/manual-refreshes", headers={"X-Worker-Token": "test-token"},
                                    json={"kind": "civilpower_roster"})
        self.assertEqual(response.status_code, 400)
        self.assertIn("名冊", response.get_json()["detail"])
        self.assertEqual(self.client.post("/admin/civilpower-roster/query",
                                         headers={"Host": "100.114.126.58:8080"}).status_code, 200)
        self.assertFalse(app_module.read_manual_refresh_commands())
        fields.update(previous_revision=gui["revision"], action="pause")
        self.assertEqual(self.client.post(path, data=fields).status_code, 302)
        self.assertTrue(send()["oa_access"]["paused"])

    def test_oa_access_lives_inside_notices_and_reopens_both_panels(self):
        body = self.client.get("/admin/sinposmart").get_data(as_text=True)
        self.assertEqual(body.count('id="oa-access"'), 1)
        section = body[body.index('id="notice-section"'):body.index('id="notice-remote-credentials"')]
        self.assertIn('id="oa-access"', section)
        self.assertIn("入口網自動登入", section)
        self.assertRegex(body, r'(?s)window\.location\.hash === "#oa-access"\)\s*\{\s*notice\.open = true;\s*oaAccess\.open = true;')

    def test_oa_access_toggle_requires_admin_and_tracks_only_matching_receipts(self):
        old, main = self._lifecycle_pair()
        os.environ["CREDENTIAL_SYNC_TOKEN"] = "sync-token"
        headers = {"X-Credential-Sync-Token": "sync-token"}
        pulse = self._gui_heartbeat_payload()
        def send(**updates):
            pulse["sequence"] += 1
            return self.client.post("/api/sinposmart/heartbeat", headers=headers, json={**pulse, **updates})
        self.assertNotIn("oa_access", send().get_json())
        path = "/admin/sinposmart/oa-access"
        fields = dict(action="pause", workstation=pulse["workstation"], previous_revision="",
                      csrf_token=app_module.remote_update_csrf_token(), admin_token="test-admin-token")
        for bad in (dict(csrf_token="bad"), dict(admin_token="bad")):
            self.assertEqual(self.client.post(path, data={**fields, **bad}).status_code, 403)
        self.assertEqual(self.client.post(path, data=fields, headers={"Sec-Fetch-Site": "cross-site"}).status_code, 403)
        self.assertEqual(self.client.post(path, data={**fields, "action": "other"}).status_code, 400)
        self.assertEqual(self.client.post(path, data=fields).status_code, 302)
        self.assertEqual(self.client.post(path, data=fields).status_code, 409)
        view = lambda: self.client.get("/api/sinposmart/health").get_json()["oa_access"]
        self.assertFalse(view()["gui_applied"])
        self.assertFalse(view()["worker_applied"])
        command = send().get_json()["oa_access"]
        self.assertEqual(set(command), {"paused", "revision"})
        self.assertIs(command["paused"], True)
        self.assertNotIn("oa_access", self.post_worker_control(old).get_json())
        self.assertEqual(self.post_worker_control(main).get_json()["oa_access"], command)
        self.assertNotIn("oa_access", self.post_worker_control({**main, "route": {
            **main["route"], "identity_status": "unverified"}}).get_json())
        self.assertEqual(send(oa_access_ack={**command, "paused": 1}).status_code, 400)
        self.assertTrue(send(oa_access_ack=command).get_json()["accepted"])
        self.assertTrue(view()["gui_applied"])
        self.assertFalse(view()["worker_applied"])
        self.post_worker_control({**main, "oa_access_ack": command})
        self.assertTrue(view()["worker_applied"])
        html = self.client.get("/admin/sinposmart").get_data(as_text=True)
        self.assertIn("恢復入口網", html)
        self.assertNotIn("test-admin-token", html)
        fields.update(previous_revision=command["revision"], action="resume")
        self.assertEqual(self.client.post(path, data=fields).status_code, 302)
        resumed = send(oa_access_ack=command).get_json()["oa_access"]
        self.assertIs(resumed["paused"], False)
        self.assertNotEqual(command["revision"], resumed["revision"])
        self.assertFalse(view()["gui_applied"])
        self.assertFalse(view()["worker_applied"])

    def test_lifecycle_waits_for_confirmed_heartbeat_and_resumes_only_same_host(self):
        old, main = self._lifecycle_pair()
        self.assertIn("OLD-PC", self.client.get("/admin/public-pc").get_data(as_text=True))
        self.assertEqual(self._lifecycle_post().status_code, 302)
        self.assertNotIn("lifecycle", self.post_worker_control(main).get_json())
        cmd = self.post_worker_control(old).get_json()["lifecycle"]
        self.assertEqual((cmd["host_id"], cmd["worker_id"], cmd["server_id"], cmd["process_started_at"]),
                         (old["host_id"], old["worker_id"], old["route"]["instance_id"], old["process_started_at"]))
        self.assertEqual(cmd["action"], "disable")
        self.assertEqual(self.post_worker_control(old).get_json()["lifecycle"], cmd)
        self.assertIn("等待閒置", self.client.get("/admin/public-pc").get_data(as_text=True))
        old.update(lifecycle_state="disabled", lifecycle_request_id=cmd["request_id"])
        self.assertNotIn("lifecycle", self.post_worker_control(old).get_json())
        self.assertEqual(app_module.worker_heartbeat_admin_view([])["worker_id"], main["worker_id"])
        self.assertIn("已停用", self.client.get("/admin/public-pc").get_data(as_text=True))
        self.assertEqual(self._lifecycle_post(action="resume", previous_request_id=cmd["request_id"]).status_code, 302)
        resume = self.post_worker_control(old).get_json()["lifecycle"]
        self.assertEqual(resume["action"], "resume")
        self.assertNotEqual(cmd["request_id"], resume["request_id"])
        old.update(lifecycle_state="enabled", lifecycle_request_id=resume["request_id"])
        self.assertNotIn("lifecycle", self.post_worker_control(old).get_json())
        self.assertIn("已恢復", self.client.get("/admin/public-pc").get_data(as_text=True))

    def test_lifecycle_guards_auth_target_collision_and_legacy(self):
        old, main = self._lifecycle_pair()
        for change in (dict(admin_token="invalid"), dict(csrf_token="invalid")):
            self.assertEqual(self._lifecycle_post(**change).status_code, 403)
        for change in (dict(worker_id=main["worker_id"]), dict(worker_id="overtime"), dict(action="shutdown"),
                       dict(host_id="c" * 32), dict(primary_host_id="d" * 32), dict(confirm_host="unknown"),
                       dict(previous_request_id="f" * 32)):
            self.assertEqual(self._lifecycle_post(**change).status_code, 409)
        for invalid in [dict(host_name="<img>"), dict(host_id="bad"), dict(lifecycle_state="other"),
                        dict(lifecycle_request_id=["a"])]:
            self.assertEqual(self.post_worker_control({**old, **invalid}).status_code, 400)
        with mock.patch.object(app_module, "nas_task_dispatch_primary_worker", return_value="public-duty-pc"):
            self.assertEqual(self._lifecycle_post().status_code, 409)
        self.post_worker_control(dict(old, host_name="DUTY-DESK"))
        self.assertEqual(self._lifecycle_post(confirm_host="DUTY-DESK").status_code, 409)
        self.post_worker_control(dict(old, host_id=main["host_id"]))
        self.assertEqual(self._lifecycle_post(host_id=main["host_id"]).status_code, 409)
        self.post_worker_control(old)
        self.assertEqual(self._lifecycle_post().status_code, 409)
        legacy = dict(self._valid_control_payload(route=old["route"]), worker_id=old["worker_id"])
        self.assertEqual(self.post_worker_control(legacy).status_code, 200)
        self.assertEqual(self._lifecycle_post().status_code, 409)
        self.assertFalse(app_module._lifecycle_path().exists())

    def test_lifecycle_busy_offline_unverified_primary_and_update_are_fenced(self):
        old, main = self._lifecycle_pair()
        self.post_worker_control(dict(old, state="busy"))
        self.assertEqual(self._lifecycle_post().status_code, 302)
        self.assertEqual(self._lifecycle_post().status_code, 409)
        for change in [dict(state="busy"), dict(busy_reason="manual"), dict(request_id="update"),
                       dict(route={**old["route"], "identity_status": "unverified"}),
                       dict(route={**old["route"], "instance_id": "other"})]:
            self.assertNotIn("lifecycle", self.post_worker_control({**old, **change}).get_json())
        app_module._upsert_worker_heartbeat_unlocked(main, datetime.now() - timedelta(hours=2))
        self.assertNotIn("lifecycle", self.post_worker_control(old).get_json())
        self.post_worker_control(main)
        self.post_remote_update()
        self.assertIsNone(self.post_worker_control(old).get_json()["command"])
        self.assertIsNone(self.client.get("/worker/remote-update?worker_id=public-duty-pc",
                          headers={"X-Worker-Token": "test-token"}).get_json()["command"])
        self.assertEqual(self.post_worker_control(main).get_json()["command"]["worker_id"], main["worker_id"])
        self.assertNotIn("lifecycle", self.post_worker_control(dict(old, host_id="d" * 32)).get_json())

    def test_lifecycle_cancels_pending_and_protects_invalid_local_state(self):
        old, main = self._lifecycle_pair()
        self.assertEqual(self._lifecycle_post().status_code, 302)
        cmd = self.post_worker_control(old).get_json()["lifecycle"]
        self.assertEqual(self._lifecycle_post(action="resume", previous_request_id=cmd["request_id"]).status_code, 302)
        self.assertEqual(self.post_worker_control(old).get_json()["lifecycle"]["action"], "resume")
        invalid = dict(old, lifecycle_state="disabled", lifecycle_request_id="")
        self.assertNotIn("lifecycle", self.post_worker_control(invalid).get_json())
        self.assertNotIn("name=\"confirm_host\"", self.client.get("/admin/public-pc").get_data(as_text=True))

    def test_lifecycle_active_update_or_corrupt_command_cannot_disable(self):
        old, main = self._lifecycle_pair()
        self.post_remote_update()
        self.assertEqual(self._lifecycle_post().status_code, 409)
        app_module._lifecycle_path().write_text("{", encoding="utf-8")
        self.assertNotIn("lifecycle", self.post_worker_control(old).get_json())
        self.assertEqual(self._lifecycle_post().status_code, 409)

    def test_lifecycle_control_round_trip_survives_restart_without_live_network(self):
        from ambulance_bot import worker_control, worker_routes

        old, main = self._lifecycle_pair()
        root = app_module.artifacts_dir
        choice = worker_routes.RouteChoice("http://test.invalid", "", "lan", "verified",
                                           main["route"]["instance_id"], "")
        client = worker_routes.WorkerControlClient(
            choice, request_json=mock.Mock(side_effect=AssertionError("unexpected request")),
            post_json=lambda url, data: self.post_worker_control(data).get_json())

        def start():
            with mock.patch.object(worker_control, "_host_identity", return_value=(old["host_id"], old["host_name"])):
                return worker_control.WorkerControlLoop(
                    client=client, worker_id=old["worker_id"], package_version=lambda: old["package_version"],
                    package_path=lambda: old["package_path"], execution_mode=lambda: "gui",
                    mailbox_path=root / "mailbox.json", lifecycle_dir=root / "worker_lifecycle",
                    snapshot=lambda: worker_control.RuntimeSnapshot("idle", "", "", ""))

        with mock.patch.dict(os.environ, {"LOCALAPPDATA": str(root)}):
            loop = start()
            self.assertTrue(loop.run_once()["ok"])
            self.assertEqual(self._lifecycle_post().status_code, 302)
            cmd = loop.run_once()["lifecycle"]
            self.assertFalse(loop.apply_lifecycle_if_idle(False))
            self.assertTrue(loop.apply_lifecycle_if_idle(True))
            reboot = start()
            self.assertTrue(reboot.lifecycle_disabled())
            self.assertNotIn("lifecycle", reboot.run_once())
            self.assertEqual(self._lifecycle_post(action="resume", previous_request_id=cmd["request_id"]).status_code, 302)
            self.assertEqual(reboot.run_once()["lifecycle"]["action"], "resume")
            self.assertFalse(reboot.apply_lifecycle_if_idle(False))
            self.assertFalse(start().lifecycle_disabled())
            self.assertNotIn("lifecycle", reboot.run_once())
            self.assertNotIn("lifecycle", self.post_worker_control(main).get_json())

    def test_lifecycle_rejects_cross_site_post_and_blocks_disabled_local_work(self):
        from ambulance_bot import worker_control
        from ambulance_bot.desktop_fast_runner import DesktopFastRunner
        from ambulance_bot.manual_task_lock import manual_task_lock_active

        self._lifecycle_pair()
        with mock.patch.object(app_module, "_require_remote_update_admin_auth") as auth:
            response = self.client.post("/admin/public-pc/lifecycle", headers={"Origin": "https://other.invalid"})
            self.assertEqual(response.status_code, 403)
            auth.assert_not_called()
        root = app_module.artifacts_dir
        local = {"PUBLIC_PC_REPORT_ENABLED": "true", "WORKER_ID": "public-duty-pc"}
        with mock.patch.dict(os.environ, local), mock.patch.object(
                worker_control, "lifecycle_disabled_on_startup", return_value=True), mock.patch.object(
                app_module.store, "list_due_auto_starts", return_value=[]) as due:
            for path in ("/cases/query", "/tasks/unused/run"):
                self.assertEqual(self.client.post(path).status_code, 423)
            app_module.run_due_task_auto_starts()
            due.assert_not_called()
            runner = DesktopFastRunner(root, store=self.store)
            self.assertEqual(runner._prepare_execution("test", "test", "busy"), "")
            self.assertFalse(manual_task_lock_active(root))
            os.environ["PUBLIC_PC_REPORT_ENABLED"] = "false"
            app_module.run_due_task_auto_starts()
            due.assert_called_once()

    def test_worker_control_requires_token_and_valid_schema(self):
        self.assertEqual(self.post_worker_control({}).status_code, 403)
        os.environ["WORKER_TOKEN"] = "test-token"
        self.assertEqual(self.post_worker_control({"state": "online"}).status_code, 400)
        self.assertEqual(self.post_worker_control([]).status_code, 400)
        empty_worker = self._valid_control_payload()
        empty_worker["worker_id"] = ""
        self.assertEqual(self.post_worker_control(empty_worker).status_code, 400)
        invalid_route = self._valid_control_payload()
        invalid_route["route"] = []
        self.assertEqual(self.post_worker_control(invalid_route).status_code, 400)

        response = self.post_worker_control(
            self._valid_control_payload(
                route={"name": "lan", "identity_status": "verified", "instance_id": "will-be-replaced"}
            )
        )

        self.assertEqual(response.status_code, 200)
        self.assertNotEqual(response.get_json()["server"]["instance_id"], "will-be-replaced")

    def test_worker_control_claims_only_verified_current_instance(self):
        os.environ["WORKER_TOKEN"] = "test-token"
        self.post_remote_update()
        server = self.client.get("/worker/identity", headers={"X-Worker-Token": "test-token"}).get_json()["server"]
        payload = self._valid_control_payload(
            route={
                "name": "tailscale",
                "identity_status": "verified",
                "instance_id": server["instance_id"],
            }
        )

        response = self.post_worker_control(payload)

        self.assertEqual(response.get_json()["command_delivery"], "claimed")
        self.assertEqual(response.get_json()["command"]["worker_id"], "PC-01")

    def test_worker_control_keeps_heartbeat_but_refuses_unverified_command_claim(self):
        os.environ["WORKER_TOKEN"] = "test-token"
        self.post_remote_update()

        response = self.post_worker_control(
            self._valid_control_payload(
                route={"name": "lan", "identity_status": "unverified", "instance_id": ""}
            )
        )

        self.assertIsNone(response.get_json()["command"])
        self.assertEqual(response.get_json()["command_delivery"], "unverified_route")
        self.assertEqual(app_module.worker_heartbeat_admin_view([])["worker_id"], "PC-01")

    def test_worker_control_applies_safe_embedded_remote_update_status(self):
        os.environ["WORKER_TOKEN"] = "test-token"
        self.post_remote_update()
        request_id = app_module.read_remote_update_command()["request_id"]
        server = self.client.get("/worker/identity", headers={"X-Worker-Token": "test-token"}).get_json()["server"]
        payload = self._valid_control_payload(
            route={
                "name": "tailscale",
                "identity_status": "verified",
                "instance_id": server["instance_id"],
            }
        )
        payload["remote_update"] = {
            "request_id": request_id,
            "status": "waiting_busy",
            "detail": "勤務登打仍在執行。",
        }

        response = self.post_worker_control(payload)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["remote_update_delivery"], "updated")
        self.assertEqual(response.get_json()["command"]["status"], "waiting_busy")
        self.assertEqual(app_module.worker_heartbeat_admin_view([])["worker_id"], "PC-01")

    def test_worker_control_unverified_embedded_status_does_not_claim_command(self):
        os.environ["WORKER_TOKEN"] = "test-token"
        self.post_remote_update()
        request_id = app_module.read_remote_update_command()["request_id"]
        payload = self._valid_control_payload()
        payload["remote_update"] = {
            "request_id": request_id,
            "status": "waiting_busy",
            "detail": "不應領取命令。",
        }

        response = self.post_worker_control(payload)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["command_delivery"], "unverified_route")
        self.assertEqual(response.get_json()["remote_update_delivery"], "unverified_route")
        self.assertIsNone(response.get_json()["command"])
        command = app_module.read_remote_update_command()
        self.assertEqual(command["worker_id"], "")
        self.assertEqual(command["status"], "pending")
        self.assertEqual(app_module.worker_heartbeat_admin_view([])["worker_id"], "PC-01")

    def test_worker_control_keeps_heartbeat_when_embedded_status_is_stale(self):
        os.environ["WORKER_TOKEN"] = "test-token"
        server = self.client.get("/worker/identity", headers={"X-Worker-Token": "test-token"}).get_json()["server"]
        payload = self._valid_control_payload(
            route={
                "name": "tailscale",
                "identity_status": "verified",
                "instance_id": server["instance_id"],
            }
        )
        payload["remote_update"] = {
            "request_id": "not-current",
            "status": "waiting_idle",
            "detail": "過期通知。",
        }

        response = self.post_worker_control(payload)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["remote_update_delivery"], "not_found")
        self.assertEqual(app_module.worker_heartbeat_admin_view([])["worker_id"], "PC-01")

    def test_worker_heartbeat_admin_view_uses_server_received_45_second_threshold(self):
        now = datetime(2026, 7, 15, 16, 0, 0)
        app_module._upsert_worker_heartbeat_unlocked(self._valid_control_payload(), now - timedelta(seconds=44))

        self.assertTrue(app_module.worker_heartbeat_admin_view([], now=now)["online"])
        self.assertFalse(app_module.worker_heartbeat_admin_view([], now=now + timedelta(seconds=2))["online"])

    def test_admin_public_pc_separates_nas_heartbeat_and_task_report_versions(self):
        os.environ["WORKER_TOKEN"] = "test-token"
        with mock.patch.object(app_module, "package_version", return_value="NAS-2026.07.15"):
            self.post_remote_update()
            self.post_worker_control(self._valid_control_payload())
            response = self.client.post(
                "/worker/public-pc-task-events",
                headers={"X-Worker-Token": "test-token"},
                json={
                    "event_id": "evt-task-report-version",
                    "task_id": "task-report-version",
                    "task": {"task_id": "task-report-version", "case_reason": "急病"},
                    "worker_id": "PC-01",
                    "package_version": "TASK-2026.07.14",
                    "action": "建立任務",
                    "status": "created",
                },
            )
            body = html.unescape(self.client.get("/admin/public-pc").data.decode("utf-8"))

        self.assertEqual(response.status_code, 200)
        self.assertIn("NAS-2026.07.15", body)
        self.assertIn("公務電腦版本：2026.07.15.1326", body)
        self.assertIn("最後任務回報版本：TASK-2026.07.14", body)
        self.assertNotIn("目前版本：", body)

    def test_public_pc_reports_keep_all_statuses_for_fourteen_days(self):
        now = datetime(2026, 7, 10, 18, 0, 0)
        path = app_module.public_pc_report_file()
        app_module.write_json_atomic(
            path,
            {
                "tasks": [
                    {
                        "task_id": "recent-success",
                        "updated_at": (now - timedelta(days=13, hours=23)).isoformat(timespec="seconds"),
                        "overall_status": "desktop_fast_completed",
                    },
                    {
                        "task_id": "recent-failed",
                        "updated_at": (now - timedelta(days=13, hours=22)).isoformat(timespec="seconds"),
                        "overall_status": "desktop_fast_completed_with_errors",
                    },
                    {
                        "task_id": "expired-success",
                        "updated_at": (now - timedelta(days=14, minutes=1)).isoformat(timespec="seconds"),
                        "overall_status": "desktop_fast_running",
                    },
                    {
                        "task_id": "expired-failed",
                        "updated_at": (now - timedelta(days=15)).isoformat(timespec="seconds"),
                        "overall_status": "desktop_fast_completed_with_errors",
                    },
                ]
            },
        )

        reports = app_module.public_pc_reports(now=now)

        self.assertEqual([report["task_id"] for report in reports], ["recent-failed", "recent-success"])
        for report_path in (path, app_module.public_pc_report_backup_file()):
            stored = json.loads(report_path.read_text(encoding="utf-8"))
            self.assertEqual(
                [report["task_id"] for report in stored["tasks"]],
                ["recent-success", "recent-failed"],
            )

    def test_public_pc_reports_do_not_truncate_recent_history(self):
        for index in range(101):
            app_module.upsert_public_pc_report(
                {
                    "event_id": f"evt-recent-{index}",
                    "task_id": f"recent-{index}",
                    "task": {"task_id": f"recent-{index}", "case_reason": "急病"},
                    "status": "desktop_fast_completed",
                    "overall_status": "desktop_fast_completed",
                }
            )

        self.assertEqual(len(app_module.public_pc_reports()), 101)

    def test_public_pc_reports_recover_from_backup(self):
        now = datetime(2026, 7, 10, 18, 0, 0)
        main_path = app_module.public_pc_report_file()
        backup_path = app_module.public_pc_report_backup_file()
        main_path.parent.mkdir(parents=True, exist_ok=True)
        main_path.write_text("{broken", encoding="utf-8")
        app_module.write_json_atomic(
            backup_path,
            {
                "tasks": [
                    {
                        "task_id": "from-backup",
                        "updated_at": now.isoformat(timespec="seconds"),
                        "overall_status": "desktop_fast_completed",
                    }
                ]
            },
        )

        reports = app_module.public_pc_reports(now=now)

        self.assertEqual([report["task_id"] for report in reports], ["from-backup"])

    def test_public_pc_report_concurrent_upserts_keep_all_tasks(self):
        def insert(index: int) -> None:
            app_module.upsert_public_pc_report(
                {
                    "event_id": f"evt-concurrent-{index}",
                    "task_id": f"concurrent-{index}",
                    "task": {"task_id": f"concurrent-{index}", "case_reason": "急病"},
                    "status": "desktop_fast_completed",
                    "overall_status": "desktop_fast_completed",
                }
            )

        with ThreadPoolExecutor(max_workers=8) as executor:
            list(executor.map(insert, range(24)))

        reports = app_module.public_pc_reports()
        self.assertEqual(len(reports), 24)
        self.assertEqual(len({report["task_id"] for report in reports}), 24)

    def test_admin_public_pc_filters_success_and_failed_reports(self):
        samples = [
            ("success-task", "成功案件樣本", "desktop_fast_completed"),
            ("failed-task", "失敗案件樣本", "desktop_fast_completed_with_errors"),
            ("running-task", "執行中案件樣本", "desktop_fast_running"),
        ]
        for task_id, reason, status in samples:
            site_statuses = {
                site_key: {"status": "not_started"}
                for site_key in (
                    "duty_work_log",
                    "vehicle_mileage",
                    "fuel_record",
                    "consumables",
                    "disinfection",
                )
            }
            if status == "desktop_fast_completed":
                for site_key in (
                    "duty_work_log",
                    "vehicle_mileage",
                    "consumables",
                    "disinfection",
                ):
                    site_statuses[site_key] = {
                        "status": f"{site_key}_saved"
                    }
            elif status == "desktop_fast_completed_with_errors":
                site_statuses["consumables"] = {
                    "status": "consumables_failed"
                }
            else:
                site_statuses["duty_work_log"] = {
                    "status": "duty_work_log_running"
                }
            app_module.upsert_public_pc_report(
                {
                    "event_id": f"evt-{task_id}",
                    "task_id": task_id,
                    "title": reason,
                    "task": {"task_id": task_id, "case_reason": reason},
                    "status": status,
                    "overall_status": status,
                    "site_statuses": site_statuses,
                }
            )

        all_body = html.unescape(self.client.get("/admin/public-pc").data.decode("utf-8"))
        success_body = html.unescape(self.client.get("/admin/public-pc?result=success").data.decode("utf-8"))
        failed_body = html.unescape(self.client.get("/admin/public-pc?result=failed").data.decode("utf-8"))

        self.assertIn("成功案件樣本", all_body)
        self.assertIn("失敗案件樣本", all_body)
        self.assertIn("執行中案件樣本", all_body)
        self.assertIn('href="/admin/public-pc?result=success"', all_body)
        self.assertIn('href="/admin/public-pc?result=failed"', all_body)
        self.assertIn("成功案件 1", all_body)
        self.assertIn("失敗案件 1", all_body)
        self.assertIn("成功案件樣本", success_body)
        self.assertNotIn("失敗案件樣本", success_body)
        self.assertNotIn("執行中案件樣本", success_body)
        self.assertIn("失敗案件樣本", failed_body)
        self.assertNotIn("成功案件樣本", failed_body)
        self.assertNotIn("執行中案件樣本", failed_body)

    def test_admin_public_pc_service_filter_cross_composes_with_result_filter(self):
        samples = [
            ("ems-filter", "救護篩選樣本", "ems", "desktop_fast_completed", "duty_work_log_saved"),
            ("disaster-filter", "救災篩選樣本", "disaster", "desktop_fast_completed_with_errors", "duty_work_log_failed"),
        ]
        for task_id, title, service_type, overall_status, work_status in samples:
            task = {
                "task_id": task_id,
                "service_type": service_type,
                "case_reason": title,
                "case_address": "桃園市觀音區",
                "commander": "指揮官甲" if service_type == "disaster" else "",
            }
            site_statuses = {
                "duty_work_log": {"status": work_status},
                "vehicle_mileage": {"status": "vehicle_mileage_saved"},
                "fuel_record": {"status": "not_applicable"},
                "consumables": {"status": "consumables_saved" if service_type == "ems" else "not_applicable"},
                "disinfection": {"status": "disinfection_saved" if service_type == "ems" else "not_applicable"},
            }
            app_module.upsert_public_pc_report(
                {
                    "event_id": f"evt-{task_id}",
                    "task_id": task_id,
                    "title": title,
                    "task": task,
                    "overall_status": overall_status,
                    "site_statuses": site_statuses,
                }
            )

        body = html.unescape(
            self.client.get("/admin/public-pc?service=disaster&result=failed").data.decode("utf-8")
        )

        self.assertIn("SinpoSmart - 救災救護Worker 後台", body)
        self.assertIn("救災篩選樣本", body)
        self.assertNotIn("救護篩選樣本", body)
        self.assertIn("指揮官：指揮官甲", body)
        self.assertIn('href="/admin/public-pc?service=disaster&result=success"', body)
        self.assertLess(body.index("救災案件"), body.index("顯示全部"))

    def test_split_admin_pages_lock_service_and_keep_result_filter_paths(self):
        for task_id, title, service_type in (
            ("ems-split", "救護分頁樣本", "ems"),
            ("disaster-split", "救災分頁樣本", "disaster"),
        ):
            app_module.upsert_public_pc_report(
                {
                    "event_id": f"evt-{task_id}",
                    "task_id": task_id,
                    "title": title,
                    "task": {
                        "task_id": task_id,
                        "service_type": service_type,
                        "case_reason": title,
                        "case_address": "桃園市觀音區",
                    },
                    "overall_status": "desktop_fast_completed",
                    "site_statuses": {
                        "duty_work_log": {"status": "duty_work_log_saved"},
                        "vehicle_mileage": {"status": "vehicle_mileage_saved"},
                    },
                }
            )

        disaster_body = html.unescape(self.client.get("/admin/disaster").data.decode("utf-8"))
        ems_body = html.unescape(self.client.get("/admin/ems").data.decode("utf-8"))

        self.assertIn("SinpoSmart - 救災後台", disaster_body)
        self.assertIn('href="/static/sinposmart-ui.css"', disaster_body)
        self.assertIn('href="/static/sinposmart-admin.css"', disaster_body)
        self.assertNotIn("<style>", disaster_body)
        self.assertIn("救災分頁樣本", disaster_body)
        self.assertNotIn("救護分頁樣本", disaster_body)
        self.assertIn('href="/admin/disaster?result=success"', disaster_body)
        self.assertNotIn('aria-label="救災救護分類"', disaster_body)
        self.assertIn("SinpoSmart - 救護後台", ems_body)
        self.assertIn("救護分頁樣本", ems_body)
        self.assertNotIn("救災分頁樣本", ems_body)
        self.assertIn('href="/admin/ems?result=failed"', ems_body)
        self.assertNotIn('aria-label="救災救護分類"', ems_body)

    def test_split_admin_remote_update_returns_to_origin_page(self):
        os.environ["WORKER_TOKEN"] = "test-token"
        page = html.unescape(self.client.get("/admin/disaster").data.decode("utf-8"))
        self.assertIn('name="return_service" value="disaster"', page)

        response = self.client.post(
            "/admin/public-pc/remote-update",
            data={
                "csrf_token": app_module.remote_update_csrf_token(),
                "admin_token": "test-admin-token",
                "return_service": "disaster",
            },
            follow_redirects=False,
        )

        self.assertEqual(302, response.status_code)
        self.assertEqual("/admin/disaster", response.headers["Location"])

    def _update_diagnostic_fixture(self):
        return {"start": "2026-10-19T19:09:30+08:00", "end": "2026-10-19T19:20:02+08:00",
                "seconds": 632, "stages": [["啟動 Chrome", "2026-10-19T19:09:35+08:00"],
                                            ["登入一站通", "2026-10-19T19:19:42+08:00"]]}

    def test_update_card_shows_versions_and_status_and_archives_legacy_diagnostics(self):
        os.environ["WORKER_TOKEN"] = "test-token"
        diagnostic = self._update_diagnostic_fixture()
        command = {"request_id": "legacy-update", "target": "ambulance_worker", "status": "completed",
                   "before_version": "2026.10.19.1548", "installed_version": "2026.10.19.2043",
                   "detail": "Remote update completed；耗材慢速階段=" + json.dumps(diagnostic),
                   "requested_at": "2026-10-19T20:51:05", "updated_at": "2026-10-19T20:59:17"}
        path = app_module.remote_update_command_file()
        app_module.write_json_atomic(path, command)
        original = path.read_bytes()
        for route in ("/admin/public-pc", "/admin/ems", "/admin/disaster"):
            body = html.unescape(self.client.get(route).get_data(as_text=True))
            card = re.search(r'<section class="remote-update-card".*?</section>', body, re.S).group()
            for value in ("2026.10.19.1548", "2026.10.19.2043", "更新完成"):
                self.assertIn(value, card)
            for value in ("耗材慢速階段", "stages", "632", "Remote update completed", "legacy-update", "20:51:05"):
                self.assertNotIn(value, card)
        records = list((path.parent / "remote_update_diagnostics").glob("*.json"))
        self.assertEqual(len(records), 1)
        archived = json.loads(records[0].read_text(encoding="utf-8"))
        self.assertEqual(archived["diagnostic"], diagnostic)
        self.assertEqual(archived["request_id"], command["request_id"])
        self.assertEqual(path.read_bytes(), original)
        duty_path = app_module.remote_update_command_file("duty_gui")
        app_module.write_json_atomic(duty_path, dict(command, target="duty_gui"))
        duty_original = duty_path.read_bytes()
        body = html.unescape(self.client.get("/admin/sinposmart").get_data(as_text=True))
        card = re.search(r'<section class="remote-update-card".*?</section>', body, re.S).group()
        self.assertIn("2026.10.19.2043", card)
        self.assertIn("更新完成", card)
        self.assertNotIn("耗材慢速階段", card)
        self.assertNotIn("stages", card)
        self.assertEqual(duty_path.read_bytes(), duty_original)
        self.assertEqual(len(list((path.parent / "remote_update_diagnostics").glob("*.json"))), 2)

    def test_update_result_separates_diagnostic_record_after_authorized_transition(self):
        os.environ["WORKER_TOKEN"] = "test-token"
        self.post_remote_update()
        command = app_module.read_remote_update_command()
        endpoint = f'/worker/remote-update/{command["request_id"]}/status'
        headers = {"X-Worker-Token": "test-token"}
        self.assertEqual(self.client.post(endpoint, headers=headers,
            json={"status": "updating", "worker_id": "PC-01"}).status_code, 200)
        diagnostic = self._update_diagnostic_fixture()
        data = {"status": "completed", "worker_id": "PC-01", "exit_code": 0,
                "before_version": "2026.10.19.1548", "installed_version": "2026.10.19.2043",
                "detail": "更新完成；耗材慢速階段=" + json.dumps(diagnostic)}
        rejected = dict(data, worker_id="other-worker")
        self.assertEqual(self.client.post(endpoint, headers=headers, json=rejected).status_code, 409)
        folder = app_module.remote_update_command_file().parent / "remote_update_diagnostics"
        self.assertFalse(folder.exists())
        response = self.client.post(endpoint, headers=headers, json=data)
        self.assertEqual(response.status_code, 200)
        saved = json.loads(app_module.remote_update_command_file().read_text(encoding="utf-8"))
        self.assertEqual(saved["detail"], "更新完成")
        self.assertEqual(saved["request_id"], command["request_id"])
        self.assertEqual(saved["worker_id"], "PC-01")
        self.assertEqual(saved["status"], "completed")
        records = list(folder.glob("*.json"))
        self.assertEqual(len(records), 1)
        self.assertEqual(json.loads(records[0].read_text(encoding="utf-8"))["diagnostic"], diagnostic)
        before = records[0].read_bytes()
        self.assertEqual(self.client.post(endpoint, headers=headers, json=data).status_code, 200)
        self.assertEqual(records[0].read_bytes(), before)

    def test_update_card_never_displays_invalid_diagnostics_or_loses_unarchived_data(self):
        os.environ["WORKER_TOKEN"] = "test-token"
        diagnostic = self._update_diagnostic_fixture()
        invalid = dict(diagnostic, stages=[["PRIVATE patient text", diagnostic["start"]]])
        path = app_module.remote_update_command_file()
        for item in (invalid, diagnostic):
            command = {"request_id": "archive-failure", "status": "completed", "installed_version": "2026.10.19.2043",
                       "detail": "更新完成；耗材慢速階段=" + json.dumps(item)}
            app_module.write_json_atomic(path, command)
            original = path.read_bytes()
            with mock.patch.object(app_module, "write_json_atomic", side_effect=OSError("read only")):
                body = self.client.get("/admin/ems").get_data(as_text=True)
            card = re.search(r'<section class="remote-update-card".*?</section>', body, re.S).group()
            self.assertNotIn("PRIVATE", card)
            self.assertNotIn("stages", card)
            self.assertIn("2026.10.19.2043", card)
            self.assertEqual(path.read_bytes(), original)
        self.assertFalse((path.parent / "remote_update_diagnostics").exists())

    def test_admin_public_pc_shows_remote_update_card_only_on_nas(self):
        os.environ["PUBLIC_PC_REPORT_ENABLED"] = "false"
        os.environ["WORKER_TOKEN"] = "test-token"
        self.post_remote_update()

        nas_body = html.unescape(self.client.get("/admin/public-pc").data.decode("utf-8"))

        self.assertIn("遠端更新公務電腦", nas_body)
        self.assertIn('action="/admin/public-pc/remote-update"', nas_body)
        self.assertNotIn("值班台遠端更新", nas_body)
        self.assertIn("等待公務電腦接收", nas_body)
        self.assertIn("勤務完成並閒置 120 秒後", nas_body)
        self.assertIn("公務電腦狀態", nas_body)
        self.assertIn('<section class="system-overview-card" aria-label="系統狀態">', nas_body)
        self.assertIn('<div class="system-overview-grid">', nas_body)

        duty_update = self.client.post(
            "/admin/sinposmart/remote-update",
            data={
                "csrf_token": app_module.remote_update_csrf_token(),
                "admin_token": "test-admin-token",
            },
            follow_redirects=False,
        )
        self.assertEqual(duty_update.status_code, 302)
        self.assertEqual(duty_update.headers["Location"], "/admin/sinposmart")
        duty_body = html.unescape(self.client.get("/admin/sinposmart").data.decode("utf-8"))
        self.assertIn("遠端更新公務電腦", duty_body)
        self.assertIn('action="/admin/sinposmart/remote-update"', duty_body)
        self.assertIn("等待公務電腦接收", duty_body)

        admin_css = self.client.get("/static/admin-system-status.css").data.decode("utf-8")
        self.assertIn(".system-overview-card {", admin_css)
        self.assertIn(".system-overview-grid {", admin_css)
        self.assertIn(".system-overview-card .remote-update-card {", admin_css)

        os.environ["PUBLIC_PC_REPORT_ENABLED"] = "true"
        local_body = html.unescape(self.client.get("/admin/public-pc").data.decode("utf-8"))

        self.assertNotIn("遠端更新公務電腦", local_body)
        self.assertNotIn('action="/admin/public-pc/remote-update"', local_body)
        self.assertNotIn("公務電腦狀態", local_body)
        duty_body_when_reporting = html.unescape(self.client.get("/admin/sinposmart").data.decode("utf-8"))
        self.assertIn("遠端更新公務電腦", duty_body_when_reporting)

    def test_admin_system_overview_deduplicates_matching_versions(self):
        version = "2026.07.23.0300"
        worker_health = {
            "online": True,
            "worker_id": "PUBLIC-PC",
            "last_seen_at": "2026-07-23 03:01:00",
            "package_version": version,
            "last_task_report_version": version,
            "route_label": "區網",
            "status_class": "complete",
            "status_label": "線上",
        }
        version_info = {"label": "SinpoSmart", "version": version, "detail": "NAS 後台"}

        with mock.patch.object(app_module, "worker_heartbeat_admin_view", return_value=worker_health), mock.patch.object(
            app_module, "worker_admin_version_info", return_value=version_info
        ):
            body = html.unescape(self.client.get("/admin/ems").data.decode("utf-8"))

        self.assertIn("公務電腦狀態", body)
        self.assertNotIn('class="version-card"', body)
        self.assertEqual(1, body.count(version))
        self.assertNotIn("心跳版本：", body)
        self.assertNotIn("目前版本：", body)
        self.assertNotIn("最後任務回報：", body)

    def test_admin_system_overview_only_expands_version_differences(self):
        worker_health = {
            "online": True,
            "worker_id": "PUBLIC-PC",
            "last_seen_at": "2026-07-23 03:01:00",
            "package_version": "2026.07.23.0300",
            "last_task_report_version": "2026.07.23.0250",
            "route_label": "區網",
            "status_class": "complete",
            "status_label": "線上",
        }
        version_info = {"label": "SinpoSmart", "version": "2026.07.23.0310", "detail": "NAS 後台"}

        with mock.patch.object(app_module, "worker_heartbeat_admin_view", return_value=worker_health), mock.patch.object(
            app_module, "worker_admin_version_info", return_value=version_info
        ):
            body = html.unescape(self.client.get("/admin/disaster").data.decode("utf-8"))

        self.assertIn("公務電腦版本：2026.07.23.0300", body)
        self.assertIn("NAS 後台版本：2026.07.23.0310", body)
        self.assertIn("最後任務回報版本：2026.07.23.0250", body)
        self.assertEqual(1, body.count("PUBLIC-PC"))

    def test_admin_public_pc_remote_update_post_requires_csrf_token(self):
        os.environ["WORKER_TOKEN"] = "test-token"

        rejected = self.client.post("/admin/public-pc/remote-update")
        wrong_admin = self.client.post(
            "/admin/public-pc/remote-update",
            data={"csrf_token": app_module.remote_update_csrf_token(), "admin_token": "wrong-token"},
        )
        accepted = self.post_remote_update()

        self.assertEqual(rejected.status_code, 403)
        self.assertEqual(wrong_admin.status_code, 403)
        self.assertEqual(accepted.status_code, 302)
        self.assertEqual(app_module.read_remote_update_command()["status"], "pending")

        duty_rejected = self.client.post("/admin/sinposmart/remote-update")
        duty_wrong_admin = self.client.post(
            "/admin/sinposmart/remote-update",
            data={"csrf_token": app_module.remote_update_csrf_token(), "admin_token": "wrong-token"},
        )
        duty_accepted = self.client.post(
            "/admin/sinposmart/remote-update",
            data={
                "csrf_token": app_module.remote_update_csrf_token(),
                "admin_token": "test-admin-token",
            },
        )

        self.assertEqual(duty_rejected.status_code, 403)
        self.assertEqual(duty_wrong_admin.status_code, 403)
        self.assertEqual(duty_accepted.status_code, 302)
        self.assertEqual(app_module.read_remote_update_command("duty_gui")["status"], "pending")

    def test_admin_public_pc_hides_remote_update_when_worker_token_is_unconfigured(self):
        os.environ["WORKER_TOKEN"] = ""

        body = html.unescape(self.client.get("/admin/public-pc").data.decode("utf-8"))
        duty_body = html.unescape(self.client.get("/admin/sinposmart").data.decode("utf-8"))

        self.assertNotIn('<section class="remote-update-card"', body)
        self.assertNotIn('<section class="remote-update-card"', duty_body)

    def test_admin_public_pc_hides_remote_update_when_admin_token_is_unconfigured(self):
        os.environ["WORKER_TOKEN"] = "test-token"
        os.environ["REMOTE_UPDATE_ADMIN_TOKEN"] = ""

        body = html.unescape(self.client.get("/admin/public-pc").data.decode("utf-8"))
        duty_body = html.unescape(self.client.get("/admin/sinposmart").data.decode("utf-8"))

        self.assertNotIn('<section class="remote-update-card"', body)
        self.assertNotIn('<section class="remote-update-card"', duty_body)

    def test_admin_public_pc_remote_update_meta_wraps_on_mobile(self):
        response = self.client.get("/static/admin-system-status.css")
        try:
            css = response.data.decode("utf-8")
            self.assertEqual(200, response.status_code)
            self.assertIn(".remote-update-meta span {", css)
            self.assertIn("overflow-wrap: anywhere", css)
        finally:
            response.close()

    def test_admin_public_pc_shows_site_diagnostics(self):
        os.environ["WORKER_TOKEN"] = "test-token"
        worker_headers = {"X-Worker-Token": "test-token"}
        response = self.client.post(
            "/worker/public-pc-task-events",
            headers=worker_headers,
            json={
                "event_id": "evt-diag",
                "task_id": "local-task-diag",
                "task": {
                    "task_id": "local-task-diag",
                    "case_reason": "急病",
                    "case_address": "桃園市觀音區中山路",
                },
                "action": "五站登打部分失敗",
                "status": "desktop_fast_completed_with_errors",
                "overall_status": "desktop_fast_completed_with_errors",
                "site_statuses": {
                    "consumables": {
                        "key": "consumables",
                        "status": "consumables_failed",
                        "detail": "SSO login failed",
                    }
                },
            },
        )

        self.assertEqual(response.status_code, 200)
        page = self.client.get("/admin/public-pc")
        body = html.unescape(page.data.decode("utf-8"))

        self.assertIn("錯誤指引", body)
        self.assertIn("未完成點", body)
        self.assertIn("登入一站通", body)
        self.assertIn("登入、帳密、SSO 或驗證碼尚未完成", body)
        self.assertIn("下一步", body)

    def test_site_failure_history_separates_retries_and_ignores_duplicate_summaries(self):
        def event(clock, action, status="vehicle_mileage_failed"):
            return {"time": f"2026-09-08T{clock}", "action": action, "status": status,
                    "failure_reason": "相同失敗原因", "detail": "查詢失敗"}

        report = {
            "site_statuses": {"vehicle_mileage": {"key": "vehicle_mileage", "status": "vehicle_mileage_saved"}},
            "events": [
                event("12:00:00", "車輛里程 結果"),
                event("12:00:00", "單站登打失敗：車輛里程"),
                event("12:00:01", "四站登打部分失敗", "desktop_fast_completed_with_errors"),
                event("12:00:00", "按下單站登打：車輛里程"),
                event("12:01:00", "車輛里程 開始", "vehicle_mileage_running"),
                event("12:02:00", "車輛里程 結果"),
                event("12:02:01", "單站登打失敗：車輛里程"),
                event("12:03:00", "車輛里程 結果", "vehicle_mileage_saved"),
            ],
        }
        original = json.dumps(report)
        history = app_module.public_pc_site_failure_history(report, "vehicle_mileage")
        self.assertEqual(["2026-09-08T12:00:00", "2026-09-08T12:02:00"], [row["time"] for row in history])
        self.assertEqual([1, 2], [row["number"] for row in history])
        self.assertFalse(any(row["current"] for row in history))
        self.assertEqual(original, json.dumps(report))

    def test_failure_snapshots_keep_each_attempt_reason_after_success(self):
        task_id = "attempt-history"
        for index in (1, 2):
            site = {"key": "vehicle_mileage", "status": "vehicle_mileage_failed",
                    "detail": f"失敗原因{index}", "failure_reason": f"失敗原因{index}",
                    "updated_at": f"2026-09-08T12:0{index}:00"}
            data = {"event_id": f"failure-{index}", "task_id": task_id,
                    "task": {"task_id": task_id, "vehicle": "新坡93"},
                    "action": "車輛里程 結果", "status": "vehicle_mileage_failed",
                    "time": site["updated_at"], "site_statuses": {"vehicle_mileage": site},
                    "failure_evidence": {"vehicle_mileage": {
                        "screenshot_error": f"截圖錯誤{index}",
                        "screenshots": [{"content_base64": base64.b64encode(b"\x89PNG\r\n\x1a\n" + bytes([attempt])).decode("ascii")}
                                        for attempt in range(1, index + 1)],
                    }}}
            app_module.upsert_public_pc_report(data)
            app_module.upsert_public_pc_report(data)
        report = app_module.upsert_public_pc_report({
            "event_id": "success", "task_id": task_id, "action": "車輛里程 結果",
            "status": "vehicle_mileage_saved", "time": "2026-09-08T12:03:00",
            "site_statuses": {"vehicle_mileage": {"key": "vehicle_mileage", "status": "vehicle_mileage_saved"}},
        })
        history = app_module.public_pc_site_failure_history(report, "vehicle_mileage")
        self.assertEqual(["失敗原因1", "失敗原因2"], [row["diagnostic"]["failure_reason"] for row in history])
        self.assertEqual(["截圖錯誤1", "截圖錯誤2"], [row["failure_screenshot_error"] for row in history])
        self.assertEqual([1, 1], [len(row["failure_screenshots"]) for row in history])
        self.assertNotEqual(history[0]["failure_screenshots"], history[1]["failure_screenshots"])
        self.assertFalse(any(row["current"] for row in history))

    def test_legacy_screenshots_join_their_failure_attempt_by_capture_time(self):
        report = {"events": [
            {"time": "2026-09-07T19:57:00", "action": "車輛里程 開始",
             "status": "vehicle_mileage_running"},
            {"time": "2026-09-07T19:58:26", "action": "車輛里程 結果",
             "status": "vehicle_mileage_failed", "failure_reason": "第一次錯誤"},
            {"time": "2026-09-07T19:59:45", "action": "車輛里程 結果",
             "status": "vehicle_mileage_failed", "failure_reason": "第二次錯誤"},
        ], "site_statuses": {"vehicle_mileage": {
            "status": "vehicle_mileage_saved", "updated_at": "2026-09-07T21:14:47",
            "failure_screenshots": [
                {"url": "/second.png", "captured_at": "2026-09-07T11:59:40Z"},
                {"url": "/first.png", "captured_at": "2026-09-07T19:57:20+08:00"},
                {"url": "/unknown.png", "captured_at": "invalid"},
                {"url": "/old.png", "captured_at": "2026-09-06T19:58:20+08:00"},
            ],
        }}}
        original = json.dumps(report)
        rows = app_module.public_pc_site_failure_history(report, "vehicle_mileage")
        self.assertEqual(["/first.png"], [image["url"] for image in rows[0]["failure_screenshots"]])
        self.assertEqual("第一次錯誤", rows[0]["diagnostic"]["failure_reason"])
        self.assertEqual(["/second.png"], [image["url"] for image in rows[1]["failure_screenshots"]])
        self.assertEqual("第二次錯誤", rows[1]["diagnostic"]["failure_reason"])
        self.assertEqual(["/unknown.png", "/old.png"], [image["url"] for image in rows[2]["failure_screenshots"]])
        self.assertFalse(any(row["current"] for row in rows))
        self.assertEqual(original, json.dumps(report))

        report["events"][2]["time"] = "2026-09-07T19:58:29"
        rows = app_module.public_pc_site_failure_history(report, "vehicle_mileage")
        self.assertEqual(["/first.png"], [image["url"] for image in rows[0]["failure_screenshots"]])
        self.assertFalse(rows[1]["failure_screenshots"])
        self.assertEqual(3, len(rows[2]["failure_screenshots"]))

    def test_site_failure_history_keeps_current_confirmation_guidance(self):
        report = {"events": None, "site_statuses": {"consumables": {
            "status": "manual_captcha_required", "failure_reason": "請完成驗證碼",
            "next_action": "驗證後繼續", "failure_screenshots": None,
        }}}
        rows = app_module.public_pc_site_failure_history(report, "consumables")
        self.assertEqual(1, len(rows))
        self.assertEqual("目前待確認", rows[0]["label"])
        self.assertTrue(rows[0]["current"])
        self.assertIsNone(rows[0]["number"])

    def test_failure_history_only_callback_after_new_run_counts_as_another_attempt(self):
        report = {"events": [
            {"status": "vehicle_mileage_failed", "action": "車輛里程 結果", "time": "2026-09-08T12:00:00"},
            {"status": "vehicle_mileage_running", "action": "車輛里程 開始", "time": "2026-09-08T12:01:00"},
            {"status": "vehicle_mileage_failed", "action": "單站登打失敗：車輛里程", "time": "2026-09-08T12:02:00"},
        ], "site_statuses": {"vehicle_mileage": {"status": "vehicle_mileage_failed"}}}
        rows = app_module.public_pc_site_failure_history(report, "vehicle_mileage")
        self.assertEqual([1, 2], [row["number"] for row in rows])
        self.assertEqual([False, True], [row["current"] for row in rows])

    def test_completed_backend_sites_collapse_stale_errors_as_history_for_both_services(self):
        from html.parser import HTMLParser

        class HistoryParser(HTMLParser):
            def __init__(self):
                super().__init__()
                self.depth = 0
                self.histories = []
                self.outside_errors = []
                self.current_errors = []

            def handle_starttag(self, tag, attributes):
                attrs = dict(attributes)
                classes = attrs.get("class", "").split()
                if tag == "details" and (self.depth or "site-error-history" in classes):
                    self.depth += 1
                    if "site-error-history" in classes:
                        self.histories.append(attrs)
                if "site-diagnostic" in classes or "failure-evidence" in classes:
                    if not self.depth:
                        self.outside_errors.append(attrs)
                    if attrs.get("data-current-error") == "true":
                        self.current_errors.append(attrs)

            def handle_endtag(self, tag):
                if tag == "details" and self.depth:
                    self.depth -= 1

        for service in ("ems", "disaster"):
            task_id = f"completed-history-{service}"
            task = {"task_id": task_id, "service_type": service, "vehicle": "新坡93"}
            statuses = {key: {"key": key, "status": f"{key}_saved"}
                        for key in ("duty_work_log", "vehicle_mileage", "consumables", "disinfection")}
            statuses["vehicle_mileage"].update(failure_reason="過期失敗原因", next_action="過期重試指示",
                                               failure_screenshot_error="過期截圖錯誤")
            app_module.upsert_public_pc_report({"task_id": task_id, "task": task,
                                               "site_statuses": statuses, "status": "desktop_fast_completed"})
            body = self.client.get(f"/admin/{service}?result=success").data.decode("utf-8")
            parsed = HistoryParser()
            parsed.feed(body)
            self.assertTrue(parsed.histories)
            self.assertTrue(all("open" not in attrs for attrs in parsed.histories))
            self.assertIn("歷史錯誤紀錄", body)
            self.assertIn("過期截圖錯誤", body)
            self.assertNotIn("過期重試指示", body)
            self.assertFalse(parsed.current_errors)
            self.assertFalse(parsed.outside_errors)

    def test_admin_public_pc_uses_stage_summary_for_unfinished_point(self):
        os.environ["WORKER_TOKEN"] = "test-token"
        worker_headers = {"X-Worker-Token": "test-token"}
        response = self.client.post(
            "/worker/public-pc-task-events",
            headers=worker_headers,
            json={
                "event_id": "evt-stage-summary-diagnostic",
                "task_id": "local-task-stage-summary-diagnostic",
                "task": {
                    "task_id": "local-task-stage-summary-diagnostic",
                    "case_reason": "急病",
                    "case_address": "桃園市中壢區福祥路852巷7號",
                },
                "action": "五站登打部分失敗",
                "status": "desktop_fast_completed_with_errors",
                "overall_status": "desktop_fast_completed_with_errors",
                "site_statuses": {
                    "vehicle_mileage": {
                        "key": "vehicle_mileage",
                        "status": "vehicle_mileage_failed",
                        "detail": "公務電腦 worker 車輛里程：選取車輛",
                        "failure_stage": "登入 PPE",
                        "failure_reason": "測試保留原因",
                        "next_action": "測試保留下一步",
                    }
                },
            },
        )

        self.assertEqual(response.status_code, 200)
        expected_stage = next(
            row["detail"]
            for row in app_module.site_stage_summary_rows(
                {
                    "vehicle_mileage": {
                        "key": "vehicle_mileage",
                        "status": "vehicle_mileage_failed",
                        "detail": "公務電腦 worker 車輛里程：選取車輛",
                        "failure_stage": "登入 PPE",
                        "failure_reason": "測試保留原因",
                        "next_action": "測試保留下一步",
                    }
                },
                "vehicle_mileage",
            )
            if row["class"] == "failed"
        )
        body = html.unescape(self.client.get("/admin/public-pc").data.decode("utf-8"))

        self.assertEqual("選取車輛", expected_stage)
        guidance = app_module.site_error_guidance(
            {
                "vehicle_mileage": {
                    "key": "vehicle_mileage",
                    "status": "vehicle_mileage_failed",
                    "detail": "公務電腦 worker 車輛里程：選取車輛",
                    "failure_stage": "登入 PPE",
                    "failure_reason": "測試保留原因",
                    "next_action": "測試保留下一步",
                }
            }
        )
        self.assertEqual(expected_stage, guidance[0]["stage"])
        self.assertIn(f"<strong>未完成點</strong> {expected_stage}", body)
        self.assertNotIn("<strong>未完成點</strong> 登入 PPE", body)

    def test_public_pc_report_collects_only_failed_site_png_evidence(self):
        selenium_dir = Path(self.tmp.name) / "selenium"
        selenium_dir.mkdir(parents=True)
        screenshot = selenium_dir / "evidence.png"
        screenshot.write_bytes(b"\x89PNG\r\n\x1a\nrender-timeout")
        (selenium_dir / "evidence.json").write_text(
            json.dumps(
                {
                    "task_id": "local-task-evidence",
                    "site_key": "vehicle_mileage",
                    "vehicle": "新坡92",
                    "captured_at": "2026-07-20T15:21:19+08:00",
                    "screenshot_path": str(screenshot),
                    "screenshot_error": "",
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        evidence = app_module._collect_public_pc_failure_evidence(
            "local-task-evidence",
            {
                "vehicle_mileage": {"status": "vehicle_mileage_failed"},
                "fuel_record": {"status": "fuel_record_saved"},
            },
        )

        self.assertEqual(list(evidence), ["vehicle_mileage"])
        item = evidence["vehicle_mileage"]["screenshots"][0]
        self.assertEqual(item["vehicle"], "新坡92")
        self.assertEqual(base64.b64decode(item["content_base64"]), screenshot.read_bytes())
        self.assertNotIn("fuel_record", evidence)

    def test_admin_public_pc_stores_and_renders_failure_screenshot(self):
        os.environ["WORKER_TOKEN"] = "test-token"
        png = b"\x89PNG\r\n\x1a\nbackend-failure"
        response = self.client.post(
            "/worker/public-pc-task-events",
            headers={"X-Worker-Token": "test-token"},
            json={
                "event_id": "evt-evidence",
                "task_id": "local-task-evidence",
                "task": {
                    "task_id": "local-task-evidence",
                    "case_reason": "急病",
                    "vehicle": "新坡92",
                },
                "status": "desktop_fast_completed_with_errors",
                "overall_status": "desktop_fast_completed_with_errors",
                "site_statuses": {
                    "vehicle_mileage": {
                        "key": "vehicle_mileage",
                        "status": "vehicle_mileage_failed",
                        "detail": (
                            "Timed out receiving message from renderer "
                            "[browser_failure:web_renderer_timeout]"
                        ),
                    }
                },
                "failure_evidence": {
                    "vehicle_mileage": {
                        "screenshots": [
                            {
                                "filename": "mileage.png",
                                "content_base64": base64.b64encode(png).decode("ascii"),
                                "vehicle": "新坡92",
                                "captured_at": "2026-07-20T15:21:19+08:00",
                            }
                        ],
                        "screenshot_error": "",
                    }
                },
            },
        )

        self.assertEqual(response.status_code, 200)
        report = app_module.public_pc_reports()[0]
        site = report["site_statuses"]["vehicle_mileage"]
        image = site["failure_screenshots"][0]
        self.assertEqual(image["vehicle"], "新坡92")
        self.assertNotIn("content_base64", json.dumps(report))
        stored = list(app_module.public_pc_failure_screenshot_dir().glob("*.png"))
        self.assertEqual(len(stored), 1)
        self.assertEqual(stored[0].read_bytes(), png)

        body = html.unescape(self.client.get("/admin/public-pc").data.decode("utf-8"))
        self.assertIn("網頁轉譯程序逾時", body)
        self.assertIn("失敗畫面", body)
        self.assertIn("新坡92", body)
        self.assertIn(image["url"], body)
        served = self.client.get(image["url"])
        self.assertEqual(served.status_code, 200)
        self.assertEqual(served.data, png)
        served.close()

        report_text = app_module.public_pc_report_file().read_text(encoding="utf-8")
        self.assertNotIn(base64.b64encode(png).decode("ascii"), report_text)

    def test_admin_failure_screenshot_keeps_the_full_image_visible(self):
        response = self.client.get("/static/sinposmart-admin.css")
        try:
            css = response.data.decode("utf-8")
            template = Path("WinPython_公務電腦使用包/templates/admin_public_pc.html").read_text(encoding="utf-8")

            self.assertIn("max-height: none;", css)
            self.assertIn("object-fit: contain;", css)
            self.assertIn("max-height: none;", template)
            self.assertIn("object-fit: contain;", template)
        finally:
            response.close()

    def test_admin_public_pc_rejects_invalid_screenshot_and_shows_capture_reason(self):
        os.environ["WORKER_TOKEN"] = "test-token"
        response = self.client.post(
            "/worker/public-pc-task-events",
            headers={"X-Worker-Token": "test-token"},
            json={
                "event_id": "evt-bad-evidence",
                "task_id": "local-task-bad-evidence",
                "task": {"task_id": "local-task-bad-evidence", "case_reason": "急病"},
                "site_statuses": {
                    "consumables": {
                        "key": "consumables",
                        "status": "consumables_failed",
                        "detail": "Chrome not reachable [browser_failure:chrome_unresponsive]",
                    }
                },
                "failure_evidence": {
                    "consumables": {
                        "screenshots": [
                            {
                                "filename": "not-png.png",
                                "content_base64": base64.b64encode(b"not a png").decode("ascii"),
                            }
                        ],
                        "screenshot_error": "WebDriverException: Chrome not reachable",
                    }
                },
            },
        )

        self.assertEqual(response.status_code, 200)
        site = app_module.public_pc_reports()[0]["site_statuses"]["consumables"]
        self.assertEqual(site["failure_screenshots"], [])
        self.assertIn("Chrome not reachable", site["failure_screenshot_error"])
        self.assertEqual(list(app_module.public_pc_failure_screenshot_dir().glob("*.png")), [])
        body = html.unescape(self.client.get("/admin/public-pc").data.decode("utf-8"))
        self.assertIn("截圖擷取失敗", body)
        self.assertIn("Chrome not reachable", body)

    def test_public_pc_failure_screenshot_cleanup_removes_only_expired_runtime_images(self):
        root = app_module.public_pc_failure_screenshot_dir()
        root.mkdir(parents=True)
        old = root / "old.png"
        recent = root / "recent.png"
        old.write_bytes(b"\x89PNG\r\n\x1a\nold")
        recent.write_bytes(b"\x89PNG\r\n\x1a\nrecent")
        old_time = datetime(2026, 7, 5, 12, 0).timestamp()
        recent_time = datetime(2026, 7, 6, 16, 0).timestamp()
        os.utime(old, (old_time, old_time))
        os.utime(recent, (recent_time, recent_time))

        app_module._cleanup_public_pc_failure_screenshots(datetime(2026, 7, 20, 15, 0))

        self.assertFalse(old.exists())
        self.assertTrue(recent.exists())

    def test_task_action_reports_do_not_reuse_previous_folder_or_confirmation_event(self):
        created_at = "2026-09-12T14:47:35"
        previous_events = [
            {"status": "disaster_record_folder_ready", "detail": r"新坡15：created：W:\records\case-15"},
            {"status": "ems_case_closed_confirmed", "detail": "已確認救護案件結案"},
            {"status": "consumables_failed", "detail": "舊的失敗", "failure_reason": "舊診斷"},
        ]
        now = datetime(2026, 9, 13, 0, 12)
        for previous in previous_events:
            payload = {"created_at": created_at, "events": [
                {"time": created_at, "status": "created", "detail": "任務已建立。"},
                {"time": "2026-09-12T14:47:36", **previous},
            ]}
            before = json.dumps(payload)
            for action in ("建立任務", "建立救災任務", "按下二站登打", "按下四站登打"):
                with self.subTest(previous=previous["status"], action=action), \
                        mock.patch.object(app_module, "datetime") as clock:
                    clock.now.return_value = now
                    event = app_module.public_pc_event_for_action(payload, action)
                    self.assertEqual("created" if action.startswith("建立") else "task_run_requested", event["status"])
                    self.assertEqual(created_at if action.startswith("建立") else now.isoformat(timespec="seconds"), event["time"])
                    self.assertNotEqual(previous["detail"], event["detail"])
                    self.assertNotIn("failure_reason", event)
            self.assertEqual(before, json.dumps(payload))

    def test_complete_events_render_legacy_actions_and_folder_summary_once(self):
        for service in ("ems", "disaster"):
            with self.subTest(service=service):
                raw_path = (r"W:\救護硬碟\救護密錄器及行車紀錄器\2026\9月\09122226-95"
                            if service == "ems" else r"W:\搶救災害硬碟\救災行車紀錄器\115年\支援他轄\case-15")
                folder_detail = "record folders ready: " + raw_path if service == "ems" else "新坡15：created：" + raw_path
                inherited = {"status": "ems_case_closed_confirmed", "detail": "已確認救護案件結案"} if service == "ems" else {
                    "status": "disaster_record_folder_ready", "detail": folder_detail,
                }
                events = [
                    {"time": "2026-09-13T00:11:34", "action": "建立任務" if service == "ems" else "建立救災任務",
                     **({"status": "created", "detail": "任務已建立。"} if service == "ems" else inherited)},
                    *([{"time": "2026-09-13T00:11:37", "action": "確認救護案件已結案", **inherited}] if service == "ems" else []),
                    {"time": "2026-09-13T00:11:37", "action": "按下四站登打" if service == "ems" else "按下二站登打", **inherited},
                    {"time": "2026-09-13T00:11:47", "action": "登打開始", "status": "desktop_fast_running", "detail": "本機快速執行已啟動。"},
                    *([{"time": "2026-09-13T00:11:49", "action": "已建立的資料夾",
                        "status": "desktop_fast_running", "detail": folder_detail}] if service == "ems" else []),
                ]
                task = {"task_id": f"legacy-folders-{service}", "service_type": service}
                folders = app_module.confirmed_record_folders({"task": task, "events": events})
                if service == "disaster":
                    folders += [folders[0].removesuffix("15") + "11", "/volume1/nas/搶救災害硬碟/fire cam/115年/case-甲"]
                report = {"task_id": task["task_id"], "task": task, "events": events, "record_folders": folders, "site_statuses": {}}
                before = json.dumps(report)
                rows = app_module.public_pc_event_rows(report)
                folder_rows = [row for row in rows if row["action"] == "任務｜資料夾｜已建立"]
                self.assertEqual(1, len(folder_rows))
                self.assertEqual(folders, folder_rows[0]["folder_paths"])
                self.assertEqual(1, sum(row.get("status") == "task_run_requested" for row in rows))
                self.assertEqual(before, json.dumps(report))
                if service == "ems":
                    self.assertEqual("2026-09-13T00:11:49", folder_rows[0]["time"])
                    self.assertEqual(1, sum(row["detail"].endswith("已確認救護案件結案") for row in rows))
                with mock.patch.object(app_module, "public_pc_reports", return_value=[report]):
                    page = self.client.get(f"/admin/{service}").get_data(as_text=True)
                self.assertEqual(1, page.count('class="event-action">任務｜資料夾｜已建立</div>'))
                self.assertIn("任務｜建立任務｜已建立", page)
                self.assertIn("任務｜啟動執行｜已送出", page)
                for folder in folders:
                    self.assertEqual(1, page.count(folder))
                self.assertNotIn(raw_path, page)
                self.assertNotIn("record folders ready:", page)
                self.assertNotIn("新坡15：created：", page)

    def test_folder_summary_keeps_failure_events_and_legacy_success_evidence(self):
        success = {"time": "2026-09-13T00:11:49", "action": "已建立的資料夾", "status": "desktop_fast_running",
                   "detail": r"record folders ready: W:\救護硬碟\救護密錄器及行車紀錄器\2026\9月\09122226-95"}
        failed = {"time": "2026-09-13T00:12:00", "action": "資料夾建立失敗", "status": "record_folder_failed", "detail": "無法連線 NAS"}
        report = {"task": {"service_type": "ems"}, "events": [success, dict(success), failed]}
        rows = app_module.public_pc_event_rows(report)
        self.assertEqual(2, len(rows))
        self.assertEqual("任務｜資料夾｜已建立", rows[0]["action"])
        self.assertEqual(["/volume1/nas/救護硬碟/救護密錄器及行車紀錄器/2026/9月/09122226-95"], rows[0]["folder_paths"])
        self.assertEqual("record_folder_failed", rows[1]["status"])
        self.assertTrue(rows[1]["detail"])

    def test_created_folder_paths_survive_reporting_and_later_updates(self):
        for service in ("ems", "disaster"):
            with self.subTest(service=service):
                suffix = "115年/轄內A3/" + "長地址" * 60
                raw_paths = ([r"W:\救護硬碟\救護密錄器及行車紀錄器\2026\9月\09110830-91"]
                             if service == "ems" else [
                                 f"/data/disaster-records/{suffix}-11",
                                 f"/data/disaster-records/{suffix}-15",
                                 f"/data/firecam/{suffix}-甲",
                                 f"/data/firecam/{suffix}-乙",
                             ])
                events = ([{"detail": "record folders ready: " + raw_paths[0]}]
                          if service == "ems" else [
                              {"status": "disaster_record_folder_ready", "detail": f"人車：created：{path}"}
                              for path in raw_paths
                          ])
                payload = {"task": {"task_id": f"folders-{service}", "service_type": service},
                           "events": events, "site_statuses": {}, "overall_status": "desktop_fast_running"}
                sent = []
                def post(url, body):
                    sent.append(body)
                    return {"ack_id": body["event_id"]}
                with mock.patch.object(app_module, "public_pc_reporting_enabled", return_value=True), \
                        mock.patch.object(app_module, "public_pc_report_server_url", return_value="http://nas.test"), \
                        mock.patch.object(app_module, "current_public_pc_user_label", return_value="測試人員"), \
                        mock.patch.object(app_module, "public_pc_site_login_accounts", return_value={}), \
                        mock.patch.object(app_module, "_post_public_pc_report", side_effect=post):
                    self.assertTrue(app_module.report_public_pc_task_event(payload, "已建立的資料夾"))
                expected = app_module.confirmed_record_folders(payload)
                self.assertEqual(sent[0]["record_folders"], expected)
                os.environ["WORKER_TOKEN"] = "test-token"
                response = self.client.post("/worker/public-pc-task-events", json=sent[0],
                                            headers={"X-Worker-Token": "test-token"})
                self.assertEqual(response.status_code, 200)
                app_module.upsert_public_pc_report({"task_id": f"folders-{service}", "action": "後續更新"})
                page = self.client.get(f"/admin/{service}").get_data(as_text=True)
                self.assertIn("任務｜資料夾｜已建立", page)
                for path in expected:
                    self.assertIn(path, page)
                self.assertNotIn("/data/disaster-records/", page)

    def test_admin_public_pc_lists_all_task_events(self):
        os.environ["WORKER_TOKEN"] = "test-token"
        worker_headers = {"X-Worker-Token": "test-token"}
        for index in range(12):
            response = self.client.post(
                "/worker/public-pc-task-events",
                headers=worker_headers,
                json={
                    "event_id": f"evt-all-{index}",
                    "task_id": "local-task-all-events",
                    "task": {
                        "task_id": "local-task-all-events",
                        "case_reason": "急病",
                        "case_address": "桃園市觀音區中山路",
                    },
                    "action": f"事件 {index}",
                    "status": "desktop_fast_running",
                },
            )
            self.assertEqual(response.status_code, 200)

        reports = app_module.public_pc_reports()
        self.assertEqual(len(reports[0]["events"]), 12)
        page = self.client.get("/admin/public-pc")
        body = html.unescape(page.data.decode("utf-8"))
        self.assertIn("事件 0", body)
        self.assertIn("事件 11", body)

    def test_admin_public_pc_shows_worker_version(self):
        original_version_info = getattr(app_module, "worker_admin_version_info", None)
        app_module.worker_admin_version_info = lambda _reports=None: {
            "label": "SinpoSmart - 救災救護Worker",
            "version": "2026.06.19.0715",
            "detail": "目前後台",
        }
        try:
            page = self.client.get("/admin/public-pc")
            body = html.unescape(page.data.decode("utf-8"))

            self.assertIn("系統狀態", body)
            self.assertIn("公務電腦狀態", body)
            self.assertIn("NAS 後台版本：2026.06.19.0715", body)
            self.assertNotIn('class="version-card"', body)
        finally:
            if original_version_info is None:
                delattr(app_module, "worker_admin_version_info")
            else:
                app_module.worker_admin_version_info = original_version_info

    def test_admin_public_pc_shows_task_report_version_separately_from_nas(self):
        os.environ["WORKER_TOKEN"] = "test-token"
        response = self.client.post(
            "/worker/public-pc-task-events",
            headers={"X-Worker-Token": "test-token"},
            json={
                "event_id": "evt-worker-installed-version",
                "task_id": "local-task-version",
                "task": {"task_id": "local-task-version", "case_reason": "急病"},
                "worker_id": "public-duty-pc",
                "package_version": "2026.06.19.0801-installed",
                "action": "建立任務",
                "status": "created",
            },
        )

        self.assertEqual(response.status_code, 200)
        page = self.client.get("/admin/public-pc")
        body = html.unescape(page.data.decode("utf-8"))

        self.assertIn("SinpoSmart - 救災救護Worker", body)
        self.assertIn("2026.06.19.0801-installed", body)
        self.assertIn("NAS 後台", body)
        self.assertIn("公務電腦版本：未標示", body)
        self.assertIn("最後任務回報版本：2026.06.19.0801-installed", body)

    def test_site_result_event_uses_its_site_snapshot_not_last_overall_event(self):
        payload = {
            "overall_status": "desktop_fast_completed",
            "site_statuses": {"consumables": {"status": "consumables_saved", "detail": "回查耗材紀錄成功。"}},
            "events": [{"status": "desktop_fast_completed", "detail": "一站通耗材完成後，所有有效站別皆已完成。"}],
        }
        event = app_module.public_pc_event_for_action(payload, "一站通耗材 結果")
        self.assertEqual("consumables_saved", event["status"])
        self.assertEqual("回查耗材紀錄成功。", event["detail"])
        summary = app_module.public_pc_event_for_action(payload, "四站登打成功")
        self.assertEqual("desktop_fast_completed", summary["status"])
        self.assertNotEqual(event["detail"], summary["detail"])

    def test_task_lifecycle_event_rows_have_simple_stages_without_mutating_history(self):
        path = "/volume1/nas/救護硬碟/救護密錄器及行車紀錄器/2026/10月/test-95"
        source = [
            ("created", "其他", "任務已建立。", "建立任務", "已建立"),
            ("ems_case_closed_confirmed", "其他", "已確認救護案件結案", "建立任務", "已確認結案"),
            ("queued_for_worker", "執行中", "任務已排隊，等待公務電腦 worker 執行。", "排隊領取", "等候執行"),
            ("claimed_by_worker", "執行中", "公務電腦 worker 已領取：public-duty-pc", "排隊領取", "已領取"),
            ("desktop_fast_running", "本機快速執行", "公務電腦 worker 四站登打已啟動。", "啟動執行", "執行中"),
            ("worker_running", "執行中", "登入帳號：工作=任務司機 > 出勤人員 > 同步帳號；任務司機。公務電腦 worker 執行中：public-duty-pc", "啟動執行", "執行中"),
            ("task_run_requested", "按下四站登打", "已送出登打啟動要求。", "啟動執行", "已送出"),
        ]
        events = [{"event_id": str(index), "time": f"2026-10-22T20:01:{index:02d}",
                   "status": status, "action": action, "detail": detail}
                  for index, (status, action, detail, _, _) in enumerate(source)]
        events.append({"time": "2026-10-22T20:01:32", "status": "desktop_fast_running",
                       "action": "已建立的資料夾", "detail": "record folders ready: " + path})
        report = {"task": {"service_type": "ems"}, "events": events,
                  "site_statuses": {"consumables": {"status": "consumables_saved"}}}
        before = json.dumps(report, ensure_ascii=False)
        rows = app_module.public_pc_event_rows(report)
        self.assertEqual([f"任務｜{group}｜{state}" for _, _, _, group, state in source]
                         + ["任務｜資料夾｜已建立"], [row["action"] for row in rows])
        self.assertEqual([group for _, _, _, group, _ in source] + ["資料夾"],
                         [row["stage_group"] for row in rows])
        self.assertEqual([event["time"] for event in events], [row["time"] for row in rows])
        self.assertEqual([path], rows[-1]["folder_paths"])
        self.assertIn("已確認救護案件結案", rows[1]["detail"])
        self.assertIn("登入帳號：", rows[5]["detail"])
        self.assertEqual(before, json.dumps(report, ensure_ascii=False))

    def test_task_lifecycle_does_not_classify_unknown_or_failed_events_as_progress(self):
        events = [
            {"action": "其他", "status": "created_external", "detail": "任務已建立。"},
            {"action": "資料夾建立失敗", "status": "record_folders_failed", "detail": "無法連線 NAS"},
            {"action": "耗材 階段", "status": "consumables_running", "detail": "本機快速 一站通耗材：儲存"},
            {"action": "自訂進度", "status": "worker_running", "detail": "公務電腦 worker 執行中：public-duty-pc"},
        ]
        rows = app_module.public_pc_event_rows({"events": events})
        self.assertEqual(events[0], rows[0])
        self.assertEqual("record_folders_failed", rows[1]["status"])
        self.assertNotIn("任務｜", rows[1]["action"])
        self.assertTrue(rows[2]["action"].startswith("耗材｜"))
        self.assertEqual("任務｜啟動執行｜執行中", rows[3]["action"])
        self.assertEqual("自訂進度。" + events[3]["detail"], rows[3]["detail"])

    def test_full_event_rows_align_with_all_site_stage_groups_without_mutating_history(self):
        for site_key, groups in app_module.SITE_STAGE_GROUPS.items():
            with self.subTest(site_key=site_key):
                site_name = app_module.site_display_name(site_key)
                events = [{"time": "2026-09-06T18:58:05", "action": f"{site_name} 階段",
                           "status": f"{site_key}_running", "detail": f"本機快速 {site_name}：{stage_names[-1]}"}
                          for _, stage_names in groups]
                report = {"events": events, "site_statuses": {site_key: {"status": f"{site_key}_saved"}}}
                before = json.dumps(report, ensure_ascii=False)
                rows = app_module.public_pc_event_rows(report)
                self.assertEqual([group for group, _ in groups], [row["stage_group"] for row in rows])
                self.assertTrue(all("執行中" in row["action"] for row in rows))
                self.assertEqual(before, json.dumps(report, ensure_ascii=False))

    def test_fuel_worker_bootstrap_is_preparation_but_each_progress_keeps_its_stage(self):
        for prefix in ("", "登入帳號：測試員。", "登打加油紀錄: 登入帳號：測試員。"):
            with self.subTest(prefix=prefix):
                events = [{"time": "2026-10-20T08:00:00", "status": "fuel_record_running",
                           "detail": prefix + "公務電腦 worker 登打加油紀錄：test-pc"}]
                expected_groups = ["準備登打"]
                for group, stages in app_module.SITE_STAGE_GROUPS["fuel_record"]:
                    for stage in stages:
                        events.append({"time": f"2026-10-20T08:00:{len(events):02d}",
                                       "status": "fuel_record_running",
                                       "detail": prefix + "公務電腦 worker 登打加油紀錄：" + stage})
                        expected_groups.append(group)
                report = {"events": events}
                before = json.dumps(report, ensure_ascii=False)
                rows = app_module.public_pc_event_rows(report)
                self.assertEqual(expected_groups, [row["stage_group"] for row in rows])
                self.assertEqual("加油｜準備登打｜執行中", rows[0]["action"])
                self.assertEqual([event["time"] for event in events], [row["time"] for row in rows])
                self.assertEqual([event["detail"] for event in events], [row["detail"] for row in rows])
                self.assertEqual(before, json.dumps(report, ensure_ascii=False))

    def test_fuel_completion_uses_bootstrap_without_resetting_on_progress_or_queue_wait(self):
        for vehicle_key in (None, "測試車"):
            with self.subTest(vehicle_key=vehicle_key):
                events = [{"time": "2026-10-20T07:00:00", "status": "queued_for_worker",
                           "detail": "任務已排隊，等待公務電腦 worker 執行。"},
                          {"time": "2026-10-20T08:00:17", "status": "fuel_record_running",
                           "detail": "登入帳號：測試員。公務電腦 worker 登打加油紀錄：test-pc"}]
                for second, stage in ((18, "啟動 Chrome"), (21, "登入 PPE"), (24, "開啟登打油耗"),
                                      (25, "選取車輛"), (27, "填寫加油紀錄"), (28, "儲存"),
                                      (38, "確認加油紀錄")):
                    events.append({"time": f"2026-10-20T08:00:{second}", "status": "fuel_record_running",
                                   "vehicle_key": vehicle_key,
                                   "detail": "登打加油紀錄: 登入帳號：測試員。公務電腦 worker 登打加油紀錄：" + stage})
                events.append({"time": "2026-10-20T08:00:40", "status": "fuel_record_saved",
                               "detail": "加油已重新查詢並核對儲存內容。"})
                report = {"events": events, "site_statuses": {"fuel_record": {"status": "fuel_record_saved"}}}
                before = json.dumps(report, ensure_ascii=False)
                self.assertEqual(23, app_module.task_site_completion_seconds(report)["fuel_record"])
                self.assertEqual(before, json.dumps(report, ensure_ascii=False))
                events.append({"time": "2026-10-20T08:00:42", "status": "fuel_record_running",
                               "detail": "公務電腦 worker 登打加油紀錄：確認加油紀錄"})
                self.assertEqual(23, app_module.task_site_completion_seconds(report)["fuel_record"])

    def test_fuel_progress_without_bootstrap_does_not_invent_a_start_time(self):
        for _, stages in app_module.SITE_STAGE_GROUPS["fuel_record"]:
            for stage in stages:
                with self.subTest(stage=stage):
                    report = {"site_statuses": {"fuel_record": {"status": "fuel_record_saved"}}, "events": [
                        {"time": "2026-10-20T08:00:38", "status": "fuel_record_running",
                         "detail": "公務電腦 worker 登打加油紀錄：" + stage},
                        {"time": "2026-10-20T08:00:40", "status": "fuel_record_saved", "detail": "加油已儲存。"}]}
                    self.assertIsNone(app_module.task_site_completion_seconds(report)["fuel_record"])

    def test_legacy_last_site_and_overall_complete_events_display_distinct_meanings(self):
        detail = "一站通耗材完成後，所有有效站別皆已完成。"
        report = {"events": [
            {"time": "2026-09-06T18:58:05", "action": "一站通耗材 結果", "status": "desktop_fast_completed", "detail": detail},
            {"time": "2026-09-06T18:58:06", "action": "四站登打成功", "status": "desktop_fast_completed", "detail": detail},
        ]}
        rows = app_module.public_pc_event_rows(report)
        self.assertEqual(2, len(rows))
        self.assertEqual("耗材｜儲存回查｜已完成", rows[0]["action"])
        self.assertEqual("四站登打成功", rows[1]["action"])
        self.assertNotEqual(rows[0]["detail"], rows[1]["detail"])
        self.assertEqual("2026-09-06T18:58:05", rows[0]["time"])
        self.assertEqual(detail, report["events"][0]["detail"])

    def test_historical_failure_does_not_borrow_latest_success_or_failure_stage(self):
        report = {"site_statuses": {"consumables": {"status": "consumables_saved", "failure_stage": "儲存"}},
                  "events": [{"time": "2026-09-06T18:55:00", "action": "一站通耗材 失敗",
                              "status": "consumables_failed", "detail": "登入一站通失敗：無法登入。"}]}
        row = app_module.public_pc_event_rows(report)[0]
        self.assertEqual("登入與案件", row["stage_group"])
        self.assertIn("失敗", row["action"])

    def test_failed_event_row_uses_its_failure_site_snapshot_for_diagnosis(self):
        raw_detail = (
            "登入帳號：test。車輛里程操作失敗：Message: element click intercepted: "
            "Element <button class=\"k-grid-edit\">...</button> is not clickable at point (855, 294)."
        )
        report = {
            "site_statuses": {"vehicle_mileage": {"status": "vehicle_mileage_saved"}},
            "events": [{
                "time": "2026-09-17T12:47:32+08:00",
                "action": "車輛里程 結果",
                "status": "vehicle_mileage_failed",
                "detail": "程式回報失敗，但未能歸類到明確原因。",
                "failure_stage": "開啟車輛里程",
                "failure_reason": "程式回報失敗，但未能歸類到明確原因。",
                "next_action": "請查看錯誤紀錄。",
                "exception_type": "unknown",
                "failure_sites": {"vehicle_mileage": {
                    "key": "vehicle_mileage",
                    "status": "vehicle_mileage_failed",
                    "detail": raw_detail,
                    "failure_stage": "開啟車輛里程",
                    "failure_reason": "程式回報失敗，但未能歸類到明確原因。",
                    "next_action": "請查看錯誤紀錄。",
                    "exception_type": "unknown",
                }},
            }],
        }
        before = json.dumps(report, ensure_ascii=False)

        row = app_module.public_pc_event_rows(report)[0]

        self.assertIn("頁面載入遮罩", row["detail"])
        self.assertEqual(before, json.dumps(report, ensure_ascii=False))

    def test_site_result_report_delivers_correct_event_through_real_report_pipeline(self):
        payload = {
            "task": {"task_id": "last-site-report", "vehicle": "新坡91"},
            "overall_status": "desktop_fast_completed",
            "site_statuses": {"consumables": {"status": "consumables_saved", "detail": "回查耗材紀錄成功。"}},
            "events": [{"status": "desktop_fast_completed", "detail": "一站通耗材完成後，所有有效站別皆已完成。"}],
        }
        sent = []
        def post(url, body):
            sent.append(body)
            return {"ack_id": body["event_id"]}
        with mock.patch.object(app_module, "public_pc_reporting_enabled", return_value=True), \
                mock.patch.object(app_module, "public_pc_report_server_url", return_value="http://nas.test"), \
                mock.patch.object(app_module, "current_public_pc_user_label", return_value="測試人員"), \
                mock.patch.object(app_module, "public_pc_site_login_accounts", return_value={}), \
                mock.patch.object(app_module, "_post_public_pc_report", side_effect=post):
            self.assertTrue(app_module.report_public_pc_task_event(payload, "一站通耗材 結果"))
        self.assertEqual(1, len(sent))
        self.assertEqual("consumables_saved", sent[0]["status"])
        self.assertEqual("回查耗材紀錄成功。", sent[0]["detail"])
        os.environ["WORKER_TOKEN"] = "test-token"
        response = self.client.post("/worker/public-pc-task-events", json=sent[0], headers={"X-Worker-Token": "test-token"})
        self.assertEqual(200, response.status_code)
        page = self.client.get("/admin/ems").get_data(as_text=True)
        self.assertIn("耗材｜儲存回查｜已完成", page)

    def test_unknown_event_is_retained_and_success_is_not_inferred_from_latest_state(self):
        report = {"events": [{"time": "old", "action": "自訂維護", "status": "custom", "detail": "原始訊息"}],
                  "site_statuses": {"consumables": {"status": "consumables_saved"}}}
        rows = app_module.public_pc_event_rows(report)
        self.assertEqual(report["events"], rows)

    def test_late_progress_event_preserves_newer_site_results_but_remains_in_history(self):
        os.environ["WORKER_TOKEN"] = "test-token"
        headers = {"X-Worker-Token": "test-token"}
        base = {"task_id": "late-stage", "task": {"task_id": "late-stage", "vehicle": "新坡91"}}
        for event_id, action, status, time_text in (
            ("done", "一站通耗材 結果", "consumables_saved", "2026-09-06T18:58:05"),
            ("late", "一站通耗材 階段：儲存回查", "consumables_running", "2026-09-06T18:58:04"),
        ):
            response = self.client.post("/worker/public-pc-task-events", headers=headers, json={
                **base, "event_id": event_id, "action": action, "status": status,
                "site_statuses": {"consumables": {"status": status, "detail": "本機快速 一站通耗材：儲存", "updated_at": time_text}},
            })
            self.assertEqual(200, response.status_code)
        report = app_module.public_pc_report_for_task("late-stage")
        self.assertEqual("consumables_saved", report["site_statuses"]["consumables"]["status"])
        self.assertEqual(2, len(report["events"]))

    def test_public_pc_report_is_queued_on_failure_and_flushed_on_next_success(self):
        os.environ["PUBLIC_PC_REPORT_ENABLED"] = "true"
        os.environ["PUBLIC_PC_REPORT_SERVER_URL"] = "http://nas.test"
        original_post = app_module._post_public_pc_report
        original_current_user_label = app_module.current_public_pc_user_label
        original_site_login_accounts = app_module.public_pc_site_login_accounts
        original_package_version = app_module.package_version
        sent_payloads: list[dict] = []
        try:
            calls = {"count": 0}

            def fake_post(server_url: str, payload: dict) -> dict:
                calls["count"] += 1
                if calls["count"] == 1:
                    raise urllib.error.URLError("offline")
                sent_payloads.append(payload)
                return {"ack_id": payload["event_id"]}

            app_module._post_public_pc_report = fake_post
            app_module.current_public_pc_user_label = lambda: "8番 曾彥綸 - tyfd01510"
            app_module.package_version = lambda: "2026.06.19.0801-local"
            app_module.public_pc_site_login_accounts = lambda task: {
                "duty_work_log": "8番 曾彥綸 - tyfd01510（任務司機優先）",
                "vehicle_mileage": "8番 曾彥綸 - tyfd01510（同步帳號）",
                "disinfection": "8番 曾彥綸 - tyfd01510（同步帳號）",
                "consumables": "8番 曾彥綸 - C123***789（同步帳號）",
            }

            task_payload = {
                "task": {"task_id": "task-1", "case_reason": "急病", "case_address": "桃園市"},
                "overall_status": "created",
                "site_statuses": {},
                "events": [{"status": "created", "detail": "任務已建立。"}],
                "created_at": "2026-06-09T00:00:00",
            }
            app_module.report_public_pc_task_event(task_payload, "建立任務")
            self.assertTrue(app_module.public_pc_pending_report_file().exists())

            task_payload["events"].append({"status": "desktop_fast_running", "detail": "本機快速執行已啟動。"})
            app_module.report_public_pc_task_event(task_payload, "按下五站登打")
        finally:
            app_module._post_public_pc_report = original_post
            app_module.current_public_pc_user_label = original_current_user_label
            app_module.public_pc_site_login_accounts = original_site_login_accounts
            app_module.package_version = original_package_version
            os.environ.pop("PUBLIC_PC_REPORT_SERVER_URL", None)

        self.assertEqual(len(sent_payloads), 2)
        self.assertFalse(app_module.public_pc_pending_report_file().exists())
        self.assertEqual(sent_payloads[0]["action"], "建立任務")
        self.assertEqual(sent_payloads[1]["action"], "按下四站登打")
        self.assertEqual(sent_payloads[0]["synced_account"], "8番 曾彥綸 - tyfd01510")
        self.assertEqual(sent_payloads[0]["package_version"], "2026.06.19.0801-local")
        self.assertEqual(
            sent_payloads[0]["site_login_accounts"]["consumables"],
            "8番 曾彥綸 - C123***789（同步帳號）",
        )

        self.assertNotEqual(sent_payloads[0]["event_id"], sent_payloads[1]["event_id"])

    def test_public_pc_report_keeps_only_unacked_entries_pending(self):
        os.environ["PUBLIC_PC_REPORT_ENABLED"] = "true"
        os.environ["PUBLIC_PC_REPORT_SERVER_URL"] = "http://nas.test"
        original_post = app_module._post_public_pc_report
        sent_payloads: list[dict] = []
        try:
            app_module._write_pending_public_pc_reports(
                [
                    {"event_id": "evt-old-1", "task_id": "task-old-1", "action": "old-1"},
                    {"event_id": "evt-old-2", "task_id": "task-old-2", "action": "old-2"},
                ]
            )

            def fake_post(server_url: str, payload: dict) -> dict:
                sent_payloads.append(payload)
                if payload["event_id"] == "evt-old-1":
                    return {"ack_id": "evt-old-1"}
                if payload["event_id"] == "evt-old-2":
                    return {"ack_id": "wrong-ack"}
                return {"ack_id": payload["event_id"]}

            app_module._post_public_pc_report = fake_post

            task_payload = {
                "task": {"task_id": "task-new", "case_reason": "急病", "case_address": "桃園市觀音區"},
                "overall_status": "created",
                "site_statuses": {},
                "events": [{"status": "created", "detail": "建立"}],
                "created_at": "2026-06-09T00:00:00",
            }
            app_module.report_public_pc_task_event(task_payload, "建立任務")
        finally:
            app_module._post_public_pc_report = original_post
            os.environ.pop("PUBLIC_PC_REPORT_SERVER_URL", None)

        self.assertEqual([item["event_id"] for item in sent_payloads], ["evt-old-1", "evt-old-2"])
        remaining = app_module._load_pending_public_pc_reports()
        self.assertEqual(len(remaining), 2)
        self.assertEqual(remaining[0]["event_id"], "evt-old-2")
        self.assertEqual(remaining[0]["action"], "old-2")
        self.assertEqual(remaining[1]["task_id"], "task-new")
        self.assertEqual(remaining[1]["action"], "建立任務")

    def test_concurrent_offline_public_pc_reports_are_all_retained(self):
        payloads = [
            {
                "task": {"task_id": f"task-{index}", "case_reason": "急病"},
                "overall_status": "created",
                "created_at": "2026-07-13T10:00:00",
                "events": [{"status": "created", "detail": "created"}],
            }
            for index in range(20)
        ]

        def offline(*_args, **_kwargs):
            __import__("time").sleep(0.02)
            raise urllib.error.URLError("offline")

        with mock.patch.object(app_module, "public_pc_reporting_enabled", return_value=True), mock.patch.object(
            app_module, "public_pc_report_server_url", return_value="http://nas.invalid"
        ), mock.patch.object(app_module, "_post_public_pc_report", side_effect=offline):
            with ThreadPoolExecutor(max_workers=20) as pool:
                list(pool.map(lambda payload: app_module.report_public_pc_task_event(payload, "建立任務"), payloads))

        pending = app_module._load_pending_public_pc_reports()
        self.assertEqual(len(pending), len(payloads))
        self.assertEqual({entry["task_id"] for entry in pending}, {f"task-{index}" for index in range(20)})

    def test_public_pc_report_removes_acked_entries_when_later_send_fails(self):
        os.environ["PUBLIC_PC_REPORT_ENABLED"] = "true"
        os.environ["PUBLIC_PC_REPORT_SERVER_URL"] = "http://nas.test"
        original_post = app_module._post_public_pc_report
        sent_payloads: list[dict] = []
        try:
            app_module._write_pending_public_pc_reports(
                [
                    {"event_id": "evt-acked", "task_id": "task-old-1", "action": "acked"},
                    {"event_id": "evt-fails", "task_id": "task-old-2", "action": "fails"},
                ]
            )

            def fake_post(server_url: str, payload: dict) -> dict:
                sent_payloads.append(payload)
                if payload["event_id"] == "evt-acked":
                    return {"ack_id": "evt-acked"}
                raise urllib.error.URLError("offline after first ack")

            app_module._post_public_pc_report = fake_post

            task_payload = {
                "task": {"task_id": "task-new", "case_reason": "急病", "case_address": "桃園市觀音區"},
                "overall_status": "created",
                "site_statuses": {},
                "events": [{"status": "created", "detail": "建立"}],
                "created_at": "2026-06-09T00:00:00",
            }
            app_module.report_public_pc_task_event(task_payload, "建立任務")
        finally:
            app_module._post_public_pc_report = original_post
            os.environ.pop("PUBLIC_PC_REPORT_SERVER_URL", None)

        self.assertEqual([item["event_id"] for item in sent_payloads], ["evt-acked", "evt-fails"])
        remaining = app_module._load_pending_public_pc_reports()
        self.assertEqual(len(remaining), 2)
        self.assertEqual(remaining[0]["event_id"], "evt-fails")
        self.assertEqual(remaining[0]["action"], "fails")
        self.assertEqual(remaining[1]["task_id"], "task-new")
        self.assertEqual(remaining[1]["action"], "建立任務")

    def test_create_task_rejects_return_datetime_before_case_datetime(self):
        response = self.client.post(
            "/tasks",
            data=self.valid_task_data(
                case_date="2026-06-08",
                case_time="1024",
                return_date="2026-06-08",
                return_time="0950",
            ),
            follow_redirects=False,
        )
        body = html.unescape(response.data.decode("utf-8"))

        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.store.list_recent(), [])
        self.assertIn("返隊日期時間不能早於案件日期時間", body)

    def test_create_task_allows_next_day_return_datetime(self):
        response = self.client.post(
            "/tasks",
            data=self.valid_task_data(
                case_date="2026-06-08",
                case_time="2350",
                return_date="2026-06-09",
                return_time="0010",
            ),
            follow_redirects=False,
        )

        self.assertEqual(response.status_code, 302)

    def test_query_cases_redirects_to_app(self):
        response = self.client.post("/cases/query", follow_redirects=False)

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["Location"], "/app")
        request_payload = app_module.read_case_lookup_request()
        self.assertEqual(request_payload["status"], "case_lookup_requested")
        self.assertEqual(request_payload["lookup_range"], "24h")

    def test_query_cases_forces_24h_range(self):
        response = self.client.post("/cases/query", data={"lookup_range": "legacy-range"}, follow_redirects=False)

        self.assertEqual(response.status_code, 302)
        request_payload = app_module.read_case_lookup_request()
        self.assertEqual(request_payload["lookup_range"], "24h")

    def test_query_cases_ignores_explicit_lookup_date(self):
        response = self.client.post(
            "/cases/query",
            data={"lookup_date": "2026-08-13"},
            follow_redirects=False,
        )

        self.assertEqual(response.status_code, 302)
        request_payload = app_module.read_case_lookup_request()
        self.assertEqual(request_payload["lookup_range"], "24h")
        self.assertEqual(app_module.case_lookup_range_label(request_payload["lookup_range"]), "最近 24 小時")

    def test_query_cases_handles_request_write_failure(self):
        def fail_write(lookup_range: str, source: str = "", mode: str = "worker_queue") -> dict:
            raise OSError("request path denied")

        app_module.write_case_lookup_request = fail_write

        response = self.client.post("/cases/query", follow_redirects=False)
        body = html.unescape(self.client.get("/app").data.decode("utf-8"))

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["Location"], "/app")
        self.assertIn("案件查詢啟動失敗", body)
        self.assertIn("request path denied", body)

    def test_app_page_auto_refreshes_while_case_lookup_is_running(self):
        cases_dir = app_module.artifacts_dir / "cases"
        cases_dir.mkdir(parents=True)
        app_module.write_json_atomic(
            cases_dir / "latest.json",
            {
                "status": "cases_loaded",
                "detail": "已查到 2 筆 24 小時內案件，並讀取出勤人員。",
                "lookup_range": "24h",
                "cases": [{"case_id": "old-case"}],
            },
        )
        app_module.write_case_lookup_request("24h")

        response = self.client.get("/app")
        body = html.unescape(response.data.decode("utf-8"))

        self.assertIn("window.location.reload()", body)
        self.assertIn("lookup-status is-visible", body)
        self.assertIn('disabled aria-disabled="true">查詢中…</button>', body)
        self.assertIn("正在查詢最近 24 小時案件，請稍候。", body)
        self.assertNotIn("已查到 2 筆", body)

    def test_case_import_buttons_are_disabled_while_lookup_is_running(self):
        cases_dir = app_module.artifacts_dir / "cases"
        cases_dir.mkdir(parents=True)
        app_module.write_json_atomic(
            cases_dir / "latest.json",
            {"status": "cases_loaded", "cases": [{"case_id": "lookup-lock-case"}]},
        )
        app_module.write_case_lookup_request("24h")

        for endpoint in ("/app", "/app/disaster"):
            body = html.unescape(self.client.get(endpoint).data.decode("utf-8"))
            self.assertIn('type="submit" disabled aria-disabled="true">查詢中…</button>', body)

        workspace_css = self.client.get("/static/sinposmart-workspace.css").data.decode("utf-8")
        self.assertIn(".workspace-page--task .case-card button:disabled", workspace_css)
        self.assertIn("cursor: wait;", workspace_css)

    def test_app_page_auto_refreshes_while_recent_task_is_running(self):
        create_response = self.client.post("/tasks", data=self.valid_task_data())
        task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]
        self.store.set_overall_status(task_id, "desktop_fast_running", "五站登打中")
        self.store.update_site_result(
            task_id,
            app_module.SiteAutomationResult("duty_work_log", "消防勤務工作紀錄", "duty_work_log_saved", "saved"),
        )
        self.store.update_site_result(
            task_id,
            app_module.SiteAutomationResult("vehicle_mileage", "車輛里程", "vehicle_mileage_running", "running"),
        )

        running_response = self.client.get("/app")
        running_body = html.unescape(running_response.data.decode("utf-8"))

        self.assertIn("window.location.reload()", running_body)
        self.assertIn("taskFormDirty", running_body)
        self.assertIn("已完成 1/4；目前：里程執行中", running_body)

        self.store.set_overall_status(task_id, "desktop_fast_completed", "五站登打完成")
        self.store.update_site_result(
            task_id,
            app_module.SiteAutomationResult("vehicle_mileage", "車輛里程", "vehicle_mileage_saved", "saved"),
        )
        self.store.update_site_result(
            task_id,
            app_module.SiteAutomationResult("fuel_record", "登打加油紀錄", "fuel_record_saved", "saved"),
        )
        self.store.update_site_result(
            task_id,
            app_module.SiteAutomationResult("disinfection", "緊急救護消毒", "disinfection_saved", "saved"),
        )
        self.store.update_site_result(
            task_id,
            app_module.SiteAutomationResult("consumables", "一站通耗材", "consumables_saved", "saved"),
        )
        completed_response = self.client.get("/app")
        completed_body = html.unescape(completed_response.data.decode("utf-8"))

        self.assertNotIn("window.location.reload()", completed_body)
        self.assertIn("四站登打完成", completed_body)

    def test_app_page_shows_empty_case_lookup_result(self):
        cases_dir = app_module.artifacts_dir / "cases"
        cases_dir.mkdir(parents=True)
        app_module.write_json_atomic(
            cases_dir / "latest.json",
            {
                "status": "cases_loaded",
                "detail": "loaded",
                "lookup_range": "24h",
                "cases": [],
            },
        )
        app_module.write_json_atomic(
            cases_dir / "request.json",
            {
                "status": "case_lookup_completed",
                "lookup_range": "24h",
                "case_count": 0,
            },
        )

        response = self.client.get("/app")
        body = html.unescape(response.data.decode("utf-8"))

        self.assertIn('class="lookup-message is-empty"', body)
        self.assertIn("查詢完成，最近 24 小時沒有找到案件。", body)
        self.assertNotIn("可以稍後再查，或直接手動輸入案件資料。", body)
        self.assertNotIn("window.location.reload()", body)

    def test_app_page_shows_loaded_case_lookup_result_message(self):
        cases_dir = app_module.artifacts_dir / "cases"
        cases_dir.mkdir(parents=True)
        app_module.write_json_atomic(
            cases_dir / "latest.json",
            {
                "status": "cases_loaded",
                "detail": "已查到 2 筆前 24 小時的緊急救護案件，並預先讀取服勤人員。",
                "lookup_range": "24h",
                "cases": [
                    {"case_id": "case-1", "address": "桃園市觀音區", "personnel": ["王小明"]},
                    {"case_id": "case-2", "address": "桃園市新屋區"},
                ],
            },
        )

        response = self.client.get("/app")
        body = html.unescape(response.data.decode("utf-8"))

        self.assertIn("已查到 2 筆 24 小時內案件，並讀取出勤人員。", body)
        self.assertNotIn("緊急救護案件", body)
        self.assertIn("出勤人員：王小明", body)
        self.assertNotIn("服勤人員：王小明", body)
        self.assertLess(body.index("已查到 2 筆"), body.index('<div class="case-list">'))

    def test_case_lookup_orders_latest_case_first(self):
        cases_dir = app_module.artifacts_dir / "cases"
        cases_dir.mkdir(parents=True)
        app_module.write_json_atomic(
            cases_dir / "latest.json",
            {
                "status": "cases_loaded",
                "lookup_range": "24h",
                "cases": [
                    {
                        "case_id": "older-case",
                        "case_date": "1150829",
                        "case_time_h": "23",
                        "case_time_m": "59",
                        "category": "緊急救護-急病",
                        "address": "較舊案件地址",
                    },
                    {
                        "case_id": "middle-case",
                        "case_date": "1150830",
                        "case_time_h": "00",
                        "case_time_m": "00",
                        "category": "緊急救護-急病",
                        "address": "中間案件地址",
                    },
                    {
                        "case_id": "latest-case",
                        "case_date": "1150830",
                        "case_time_h": "00",
                        "case_time_m": "01",
                        "category": "緊急救護-急病",
                        "address": "最新案件地址",
                    },
                ],
            },
        )

        body = html.unescape(self.client.get("/app").data.decode("utf-8"))

        self.assertLess(body.index("最新案件地址"), body.index("中間案件地址"))
        self.assertLess(body.index("中間案件地址"), body.index("較舊案件地址"))

    def test_case_lookup_shows_established_vehicle_per_service_before_import_button(self):
        self.store.create(
            AmbulanceReturnRequest(
                task_id="ems-case-status",
                created_at=datetime.now(),
                raw_text="",
                service_type="ems",
                case_id="case-ems-status",
                case_address="桃園市觀音區救護狀態路1號",
                vehicle="新坡93",
            )
        )
        self.store.create(
            AmbulanceReturnRequest(
                task_id="disaster-case-status",
                created_at=datetime.now(),
                raw_text="",
                service_type="disaster",
                case_id="case-disaster-status",
                case_address="桃園市觀音區救災狀態路2號",
                vehicle="新坡11",
            )
        )
        cases_dir = app_module.artifacts_dir / "cases"
        cases_dir.mkdir(parents=True, exist_ok=True)
        app_module.write_json_atomic(
            cases_dir / "latest.json",
            {
                "status": "cases_loaded",
                "lookup_range": "24h",
                "cases": [
                    {
                        "case_id": "case-ems-status",
                        "address": "桃園市觀音區救護狀態路1號",
                    },
                    {
                        "case_id": "case-disaster-status",
                        "address": "桃園市觀音區救災狀態路2號",
                    },
                    {
                        "case_id": "case-new-status",
                        "address": "桃園市觀音區新案件路3號",
                    },
                ],
            },
        )

        ems_body = html.unescape(self.client.get("/app").data.decode("utf-8"))
        disaster_body = html.unescape(self.client.get("/app/disaster").data.decode("utf-8"))

        self.assertIn("93車已建立", ems_body)
        self.assertEqual(2, ems_body.count("尚未建立"))
        self.assertNotIn("11車已建立", ems_body)
        self.assertIn("11車已建立", disaster_body)
        self.assertEqual(2, disaster_body.count("尚未建立"))
        self.assertNotIn("93車已建立", disaster_body)
        self.assertLess(
            ems_body.index("case-entry-status"),
            ems_body.index('action="/cases/import"'),
        )

    def test_mobile_layout_keeps_header_action_compact_and_stacks_time_fields(self):
        response = self.client.get("/app")
        body = html.unescape(response.data.decode("utf-8"))

        css_response = self.client.get("/static/sinposmart-ui.css")
        css = stylesheet_text(css_response)
        css_response.close()
        workspace_css_response = self.client.get("/static/sinposmart-workspace.css")
        workspace_css = stylesheet_text(workspace_css_response)
        workspace_css_response.close()
        self.assertIn(".page-chrome {\n    align-items: stretch;\n    flex-direction: column;", css)
        self.assertIn(".page-chrome__actions .button {\n    width: 100%;", css)
        self.assertIn(".lookup-form { display: grid; grid-template-columns: 1fr; gap: 8px; width: 100%; }", body)
        self.assertIn(".time-field { grid-template-columns: 1fr; }", body)
        self.assertIn('.return-time-field input[name="return_date"] { grid-column: 1 / -1; }', body)
        self.assertIn(
            "@media (max-width: 560px) {\n"
            "  .workspace-page--ems-task .case-card {\n"
            "    grid-template-columns: minmax(0, 1fr);\n"
            "    align-items: stretch;\n"
            "  }",
            workspace_css,
        )

    def test_disaster_mobile_case_cards_stack_below_desktop_breakpoint(self):
        response = self.client.get("/app/disaster")
        body = html.unescape(response.data.decode("utf-8"))
        response.close()
        workspace_css_response = self.client.get("/static/sinposmart-workspace.css")
        workspace_css = stylesheet_text(workspace_css_response)
        workspace_css_response.close()

        self.assertIn('workspace-page--disaster-task', body)
        self.assertIn(
            "@media (max-width: 700px) {\n"
            "  .workspace-page--disaster-task .case-card {\n"
            "    grid-template-columns: minmax(0, 1fr);\n"
            "    align-items: stretch;\n"
            "  }",
            workspace_css,
        )

    def test_localhost_query_cases_starts_local_lookup_when_fast_mode_auto(self):
        calls = []
        os.environ["DESKTOP_FAST_MODE"] = "auto"
        app_module.start_local_case_lookup = lambda lookup_range: calls.append(lookup_range)

        response = self.client.post("/cases/query", data={"lookup_range": "legacy-range"}, follow_redirects=False)

        self.assertEqual(response.status_code, 302)
        self.assertEqual(calls, ["24h"])

    def test_localhost_query_cases_handles_thread_start_failure(self):
        os.environ["DESKTOP_FAST_MODE"] = "auto"

        def fail_start(lookup_range: str) -> None:
            raise RuntimeError("cannot start local lookup")

        app_module.start_local_case_lookup = fail_start

        response = self.client.post("/cases/query", follow_redirects=False)
        body = html.unescape(self.client.get("/app").data.decode("utf-8"))

        self.assertEqual(response.status_code, 302)
        self.assertIn("案件查詢啟動失敗", body)
        self.assertIn("cannot start local lookup", body)

    def test_query_cases_handles_local_mode_detection_failure_without_500(self):
        os.environ["DESKTOP_FAST_MODE"] = "auto"

        with mock.patch.object(app_module, "effective_task_execution_mode", side_effect=OSError(22, "Invalid argument")):
            response = self.client.post("/cases/query", follow_redirects=False)

        body = html.unescape(self.client.get("/app").data.decode("utf-8"))

        self.assertEqual(response.status_code, 302)
        self.assertIn("案件查詢啟動失敗", body)
        self.assertIn("Invalid argument", body)

    def test_local_ip_query_cases_starts_local_lookup_when_fast_mode_auto(self):
        calls = []
        os.environ["DESKTOP_FAST_MODE"] = "auto"
        app_module.local_host_candidates = lambda: {"192.168.50.23"}
        app_module.start_local_case_lookup = lambda lookup_range: calls.append(lookup_range)

        response = self.client.post(
            "/cases/query",
            base_url="http://192.168.50.23:8091",
            data={"lookup_range": "24h"},
            follow_redirects=False,
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(calls, ["24h"])

    def test_query_cases_does_not_start_local_lookup_when_fast_mode_disabled(self):
        calls = []
        os.environ["DESKTOP_FAST_MODE"] = "0"
        app_module.start_local_case_lookup = lambda lookup_range: calls.append(lookup_range)

        response = self.client.post("/cases/query", data={"lookup_range": "legacy-range"}, follow_redirects=False)

        self.assertEqual(response.status_code, 302)
        self.assertEqual(calls, [])

    def test_run_local_case_lookup_writes_cases_and_completes_request(self):
        def fake_query(lookup_range: str = "24h") -> DutyCaseLookupResult:
            cases = [{"case_id": "case-1", "address": "addr"}]
            payload = {
                "status": "cases_loaded",
                "detail": "loaded",
                "updated_at": "2026-06-07T20:00:00",
                "cases": cases,
            }
            path = app_module.artifacts_dir / "cases" / "latest.json"
            app_module.write_json_atomic(path, payload)
            return DutyCaseLookupResult(True, "cases_loaded", "loaded", cases, path)

        app_module.run_case_lookup_query = fake_query
        selenium_local_module.query_duty_emergency_cases = lambda *args, **kwargs: self.fail("run_local_case_lookup should use run_case_lookup_query")
        app_module.write_case_lookup_request("24h")

        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            app_module.run_local_case_lookup("24h")

        latest = app_module.read_case_lookup()
        self.assertEqual(latest["source"], "local_public_duty_pc")
        self.assertEqual(latest["case_count"], 1)
        self.assertEqual(latest["cases"][0]["case_id"], "case-1")
        completed = app_module.read_case_lookup_request()
        self.assertEqual(completed["status"], "case_lookup_completed")
        self.assertIn("[worker] case lookup result status=cases_loaded count=1", output.getvalue())

    def test_run_local_case_lookup_failure_clears_running_request(self):
        def fake_query(lookup_range: str = "24h") -> DutyCaseLookupResult:
            raise RuntimeError("login window stuck")

        app_module.run_case_lookup_query = fake_query
        selenium_local_module.query_duty_emergency_cases = lambda *args, **kwargs: self.fail("run_local_case_lookup should use run_case_lookup_query")
        app_module.write_case_lookup_request("24h")

        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            app_module.run_local_case_lookup("24h")

        latest = app_module.read_case_lookup()
        self.assertEqual(latest["status"], "case_lookup_failed")
        self.assertEqual(latest["case_count"], 0)
        self.assertIn("login window stuck", latest["detail"])
        completed = app_module.read_case_lookup_request()
        self.assertEqual(completed["status"], "case_lookup_failed")
        self.assertIn("[worker] case lookup result status=case_lookup_failed count=0", output.getvalue())

    def test_run_local_case_lookup_non_loaded_result_clears_running_request(self):
        def fake_query(lookup_range: str = "24h") -> DutyCaseLookupResult:
            payload = {
                "status": "case_lookup_timeout",
                "detail": "timeout",
                "updated_at": "2026-06-18T10:40:00",
                "cases": [],
            }
            path = app_module.artifacts_dir / "cases" / "latest.json"
            app_module.write_json_atomic(path, payload)
            return DutyCaseLookupResult(False, "case_lookup_timeout", "timeout", [], path)

        app_module.run_case_lookup_query = fake_query
        selenium_local_module.query_duty_emergency_cases = lambda *args, **kwargs: self.fail("run_local_case_lookup should use run_case_lookup_query")
        app_module.write_case_lookup_request("24h")

        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            app_module.run_local_case_lookup("24h")

        latest = app_module.read_case_lookup()
        self.assertEqual(latest["status"], "case_lookup_timeout")
        self.assertEqual(latest["case_count"], 0)
        completed = app_module.read_case_lookup_request()
        self.assertEqual(completed["status"], "case_lookup_failed")
        self.assertEqual(completed["detail"], "timeout")
        self.assertIn("[worker] case lookup result status=case_lookup_timeout count=0", output.getvalue())

    def test_run_local_case_lookup_timeout_clears_running_request_and_cleans_chrome(self):
        self.assertTrue(hasattr(app_module, "CaseLookupProcessTimeout"))
        cleanups = []

        def fake_query(lookup_range: str = "24h") -> DutyCaseLookupResult:
            raise app_module.CaseLookupProcessTimeout("Chrome startup timed out")

        def fake_cleanup(options, label="Chrome", include_generated_profiles=False, profile_root=None):
            cleanups.append((options, label, include_generated_profiles, profile_root))
            return 2

        app_module.run_case_lookup_query = fake_query
        app_module.cleanup_worker_chrome_residue = fake_cleanup
        selenium_local_module.query_duty_emergency_cases = lambda *args, **kwargs: self.fail("run_local_case_lookup should use run_case_lookup_query")
        app_module.write_case_lookup_request("24h")

        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            app_module.run_local_case_lookup("24h")

        latest = app_module.read_case_lookup()
        self.assertEqual(latest["status"], "case_lookup_timeout")
        self.assertEqual(latest["case_count"], 0)
        self.assertIn("Chrome startup timed out", latest["detail"])
        completed = app_module.read_case_lookup_request()
        self.assertEqual(completed["status"], "case_lookup_failed")
        self.assertEqual(completed["detail"], latest["detail"])
        self.assertEqual(len(cleanups), 1)
        self.assertEqual(cleanups[0][1], "case lookup timeout")
        self.assertTrue(cleanups[0][2])
        self.assertIn("[worker] case lookup result status=case_lookup_timeout count=0", output.getvalue())

    def test_run_case_lookup_query_uses_child_process_and_reads_latest(self):
        self.assertTrue(hasattr(app_module, "run_case_lookup_query"))
        calls = []

        def fake_run(cmd, **kwargs):
            cases = [{"case_id": "case-child", "address": "addr"}]
            app_module.write_json_atomic(
                app_module.artifacts_dir / "cases" / "latest.json",
                {
                    "status": "cases_loaded",
                    "detail": "loaded by child",
                    "updated_at": "2026-07-07T11:45:00",
                    "cases": cases,
                },
            )
            calls.append((cmd, kwargs))
            return subprocess.CompletedProcess(cmd, 0, stdout="[child] done\n", stderr="")

        app_module.subprocess.run = fake_run

        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            result = app_module.run_case_lookup_query("24h")

        self.assertEqual(result.status, "cases_loaded")
        self.assertEqual(result.detail, "loaded by child")
        self.assertEqual(result.cases[0]["case_id"], "case-child")
        cmd, kwargs = calls[0]
        self.assertEqual(cmd[1:4], ["-m", "ambulance_bot.case_lookup_runner", "--artifacts-dir"])
        self.assertEqual(kwargs["cwd"], str(Path(app_module.__file__).resolve().parent))
        self.assertEqual(kwargs["env"]["SELENIUM_REMOTE_URL"], "")
        self.assertEqual(kwargs["env"]["SELENIUM_DETACH"], "false")
        self.assertEqual(kwargs["env"]["SELENIUM_HEADLESS"], "true")
        self.assertEqual(kwargs["env"]["SELENIUM_HEADLESS_ARG"], "--headless=new")
        self.assertEqual(kwargs["env"]["OPEN_LOCAL_BROWSER_ON_RUN"], "false")
        self.assertGreaterEqual(kwargs["timeout"], 30)
        self.assertIn("[child] done", output.getvalue())

    def test_app_page_stale_case_lookup_request_allows_retry(self):
        cases_dir = app_module.artifacts_dir / "cases"
        cases_dir.mkdir(parents=True)
        app_module.write_json_atomic(
            cases_dir / "request.json",
            {
                "status": "case_lookup_requested",
                "lookup_range": "24h",
                "requested_at": "2000-01-01T00:00:00",
            },
        )

        response = self.client.get("/app")

        body = response.get_data(as_text=True)
        self.assertIn("案件查詢逾時", body)
        self.assertNotIn("window.location.reload()", body)
        self.assertNotIn("disabled>查詢案件</button>", body)

    def test_app_page_abandoned_local_case_lookup_request_allows_retry(self):
        os.environ["DESKTOP_FAST_MODE"] = "auto"
        cases_dir = app_module.artifacts_dir / "cases"
        cases_dir.mkdir(parents=True)
        app_module.write_json_atomic(
            cases_dir / "request.json",
            {
                "status": "case_lookup_requested",
                "lookup_range": "24h",
                "requested_at": "2026-06-18T10:35:34",
            },
        )

        response = self.client.get("/app")

        body = response.get_data(as_text=True)
        request_payload = app_module.read_case_lookup_request()
        self.assertEqual(request_payload["status"], "case_lookup_failed")
        self.assertIn("上一輪本機案件查詢已中斷", request_payload["detail"])
        self.assertNotIn("window.location.reload()", body)
        self.assertNotIn("disabled>?亥岷獢辣</button>", body)

    def test_app_page_does_not_query_cases(self):
        response = self.client.get("/app")

        self.assertEqual(response.status_code, 200)

    def test_case_display_extracts_address_from_description_and_hides_empty_return_time(self):
        case = {
            "category": "\u7dca\u6025\u6551\u8b77-\u5275\u50b7",
            "description": "119\u6848\u4ef6\n\u7dca\u6025\u6551\u8b77\n\u8fd4\u968a\u6642\u9593:\n\u5730\u9ede:\u6843\u5712\u5e02\u89c0\u97f3\u5340\u798f\u5c71\u8def\u4e8c\u6bb5790\u5df7100\u5f049\u865f",
            "case_date": "1150607",
            "case_time_hhmm": "1024",
            "return_time_hhmm": "",
        }

        self.assertEqual(
            app_module.display_case_title(case),
            "\u7dca\u6025\u6551\u8b77-\u5275\u50b7 - \u6843\u5712\u5e02\u89c0\u97f3\u5340\u798f\u5c71\u8def\u4e8c\u6bb5790\u5df7100\u5f049\u865f",
        )
        self.assertEqual(app_module.case_time_range(case), "06/07 1024")
        self.assertEqual(app_module.selected_return_date_input(case), "")
        self.assertEqual(app_module.selected_return_time_input(case), "")

    def test_case_display_hides_placeholder_return_datetime(self):
        case = {
            "category": "\u7dca\u6025\u6551\u8b77-\u6025\u75c5",
            "address": "\u6843\u5712\u5e02\u5927\u5712\u5340\u79d1\u4e94\u885722\u5df79\u865f4\u6a13",
            "case_date": "1150611",
            "case_time_hhmm": "0112",
            "return_time": "1900/01/01 00:00:00",
            "return_time_hhmm": "0000",
        }

        self.assertEqual(app_module.case_time_range(case), "06/11 0112")
        self.assertEqual(app_module.selected_return_date_input(case), "")
        self.assertEqual(app_module.selected_return_time_input(case), "")

    def test_return_date_input_preserves_submitted_date_without_return_time(self):
        case = {
            "case_date": "2026-06-07",
            "return_date": "2026-06-08",
            "return_time_hhmm": "",
        }

        self.assertEqual(app_module.selected_return_date_input(case), "2026/06/08")

    def test_event_detail_text_keeps_event_log_short(self):
        event = {"status": "vehicle_mileage_saved", "detail": "\u8eca\u8f1b\u91cc\u7a0b: \u5df2\u5efa\u7acb\u5f88\u9577\u7684\u8aaa\u660e"}

        self.assertEqual(app_module.event_detail_text(event), "\u5df2\u5b8c\u6210")

    def test_visible_events_keeps_latest_event_per_site(self):
        events = [
            {"status": "disinfection_failed", "detail": "\u7dca\u6025\u6551\u8b77\u6d88\u6bd2: old", "time": "1"},
            {"status": "desktop_fast_completed_with_errors", "detail": "overall", "time": "2"},
            {"status": "disinfection_saved", "detail": "\u7dca\u6025\u6551\u8b77\u6d88\u6bd2: new", "time": "3"},
        ]

        visible = app_module.visible_events(events)

        self.assertEqual(len(visible), 1)
        self.assertEqual(visible[0]["status"], "disinfection_saved")

    def test_effective_task_status_prefers_waiting_site(self):
        payload = {
            "overall_status": "duty_work_log_saved",
            "site_statuses": {
                "vehicle_mileage": {"status": "vehicle_mileage_saved"},
                "consumables": {"status": "manual_captcha_required"},
            },
        }

        self.assertEqual(app_module.effective_task_status(payload), "manual_captcha_required")

    def test_worker_case_lookup_request_and_cases_post(self):
        os.environ["WORKER_TOKEN"] = "test-token"
        self.client.post("/cases/query", data={"lookup_range": "24h"}, follow_redirects=False)

        denied = self.client.get("/worker/case-lookup-request")
        self.assertEqual(denied.status_code, 403)

        request_response = self.client.get("/worker/case-lookup-request", headers={"X-Worker-Token": "test-token"})
        self.assertEqual(request_response.status_code, 200)
        request_payload = request_response.get_json()
        self.assertEqual(request_payload["request"]["lookup_range"], "24h")
        request_id = request_payload["request"]["request_id"]

        cases_response = self.client.post(
            "/worker/cases",
            headers={"X-Worker-Token": "test-token"},
            json={
                "status": "cases_loaded",
                "detail": "loaded",
                "lookup_range": "24h",
                "case_hash": "abc123",
                "request_id": request_id,
                "cases": [{"case_id": "1", "address": "addr"}],
            },
        )
        self.assertEqual(cases_response.status_code, 200)
        latest = app_module.read_case_lookup()
        self.assertEqual(latest["case_hash"], "abc123")
        self.assertEqual(latest["cases"][0]["case_id"], "1")
        completed = app_module.read_case_lookup_request()
        self.assertEqual(completed["status"], "case_lookup_completed")

    def test_worker_case_lookup_rejects_result_for_different_request(self):
        os.environ["WORKER_TOKEN"] = "test-token"
        app_module.write_case_lookup_request("24h", source="NAS端", mode="worker_queue")
        current = app_module.read_case_lookup_request()

        response = self.client.post(
            "/worker/cases",
            headers={"X-Worker-Token": "test-token"},
            json={
                "request_id": "stale-request",
                "status": "cases_loaded",
                "detail": "stale",
                "cases": [{"case_id": "stale"}],
            },
        )

        self.assertEqual(response.status_code, 409)
        self.assertEqual(app_module.read_case_lookup_request()["request_id"], current["request_id"])
        self.assertEqual(app_module.read_case_lookup_request()["status"], "case_lookup_requested")
        self.assertFalse((app_module.artifacts_dir / "cases" / "latest.json").exists())

    def test_worker_cases_accepts_scheduled_push_without_active_request_or_request_id(self):
        os.environ["WORKER_TOKEN"] = "test-token"

        response = self.client.post(
            "/worker/cases",
            headers={"X-Worker-Token": "test-token"},
            json={
                "status": "cases_loaded",
                "detail": "scheduled refresh",
                "lookup_range": "24h",
                "case_hash": "scheduled-abc",
                "cases": [{"case_id": "scheduled-1", "address": "addr"}],
            },
        )

        self.assertEqual(response.status_code, 200)
        latest = app_module.read_case_lookup()
        self.assertEqual(latest["request_id"], "")
        self.assertEqual(latest["case_hash"], "scheduled-abc")
        self.assertEqual(latest["cases"][0]["case_id"], "scheduled-1")

    def test_volunteer_pause_blocks_new_selection_and_old_page_submit_without_blocking_ems(self):
        with mock.patch.object(app_module, "selected_case_for_task_entry", return_value=(self.valid_task_data(), False)):
            body = self.client.get("/app").get_data(as_text=True)
        self.assertRegex(body, r'id="volunteer-assist-toggle"[^>]* disabled')
        self.assertIn("義消協勤登打暫停", body)
        response = self.client.post("/tasks", data=self.valid_task_data(volunteer_assist="1"))
        self.assertEqual(response.status_code, 400)
        self.assertIn("義消協勤登打暫停", response.get_data(as_text=True))
        created = self.client.post("/tasks", data=self.valid_task_data())
        self.assertEqual(created.status_code, 302)
        task_id = created.headers["Location"].rstrip("/").split("/")[-1]
        self.assertFalse(self.store.get(task_id)["task"]["volunteer_assist"])
        self.assertEqual(self.client.post(f"/tasks/{task_id}/sites/volunteer_assist/run").status_code, 409)

    @mock.patch("ambulance_bot.worker_control.VOLUNTEER_ASSIST_PAUSED", False)
    def test_worker_roster_post_filters_consultants_and_populates_volunteer_assist_form(self):
        os.environ["WORKER_TOKEN"] = "test-token"
        member_id = roster_member_id("大園救護分隊", "隊員", "測試義消")

        response = self.client.post(
            "/worker/civilpower-roster",
            headers={"X-Worker-Token": "test-token"},
            json={
                "status": "civilpower_roster_loaded",
                "detail": "loaded",
                "attempted_at": "2026-08-19T09:00:00",
                "last_success_at": "2026-08-19T09:00:00",
                "members": [
                    {"unit": "大園救護分隊", "title": "隊員", "name": "測試義消"},
                    {"unit": "大園救護分隊", "title": "顧問", "name": "排除顧問"},
                    {"unit": "大園救護分隊", "title": "技術顧問", "name": "排除技術顧問"},
                ],
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(1, response.get_json()["member_count"])
        roster = app_module.read_civilpower_roster()
        self.assertEqual(["測試義消"], [member["name"] for member in roster["members"]])

        app_module.write_json_atomic(
            app_module.artifacts_dir / "cases" / "selected.json",
            {
                "status": "case_imported",
                "selected_case": self.valid_task_data(),
            },
        )
        self.client.set_cookie(app_module.SELECTED_CASE_PENDING_COOKIE, "1")
        body = html.unescape(self.client.get("/app").data.decode("utf-8"))
        self.assertIn('id="volunteer-assist-toggle"', body)
        self.assertNotIn("義消協勤登打暫停", body)
        self.assertIn("<h2>民力系統</h2>", body)
        self.assertNotIn("民力系統(測試中)", body)
        self.assertIn(">救護義消協勤<", body)
        self.assertIn('id="volunteer-assist-unit" aria-label="所屬單位" disabled', body)
        self.assertIn('<option value="大園救護分隊" selected>大園救護分隊</option>', body)
        self.assertIn('name="volunteer_assist_member_id"', body)
        self.assertIn('<option value="">請選擇</option>', body)
        self.assertIn('id="volunteer-assist-required-mark"', body)
        self.assertIn('volunteerAssistMember.required = enabled;', body)
        self.assertNotIn('id="volunteer-assist-roster-status"', body)
        self.assertNotIn('data-civilpower-roster-divider', body)
        self.assertIn(f'value="{member_id}"', body)
        self.assertNotIn("排除顧問", body)
        self.assertNotIn("排除技術顧問", body)

        create = self.client.post(
            "/tasks",
            data=self.valid_task_data(
                volunteer_assist="1",
                volunteer_assist_member_id=member_id,
            ),
            follow_redirects=False,
        )

        self.assertEqual(create.status_code, 302)
        task_id = create.headers["Location"].rstrip("/").split("/")[-1]
        task = self.store.get(task_id)["task"]
        self.assertTrue(task["volunteer_assist"])
        self.assertEqual("測試義消", task["volunteer_assist_member_name"])
        self.assertEqual("民力", app_module.SITE_DISPLAY_NAMES["volunteer_assist"])
        self.assertEqual("民力系統", app_module.event_site_name({"status": "volunteer_assist_saved"}))
        detail_body = html.unescape(self.client.get(f"/tasks/{task_id}").data.decode("utf-8"))
        self.assertIn("<h3>民力系統</h3>", detail_body)

    def test_task_detail_compacts_civilpower_renderer_timeout(self):
        request = AmbulanceReturnRequest(
            task_id="civilpower-renderer-timeout",
            created_at=datetime.now(),
            raw_text="",
            volunteer_assist=True,
            volunteer_assist_member_name="測試義消",
            volunteer_assist_member_title="隊員",
            volunteer_assist_member_unit="大園救護分隊",
        )
        self.store.create(request)
        raw_detail = "Message: timeout: Timed out receiving message from renderer\nStacktrace:\n" + (
            "chromedriver!GetHandleVerifier\n" * 80
        ) + "[browser_failure:web_renderer_timeout]"
        self.store.update_site_result(
            request.task_id,
            app_module.SiteAutomationResult(
                "volunteer_assist",
                "民力系統",
                "volunteer_assist_failed",
                raw_detail,
            ),
        )

        body = html.unescape(self.client.get(f"/tasks/{request.task_id}").data.decode("utf-8"))

        self.assertIn("網頁轉譯程序逾時", body)
        self.assertIn("重新整理", body)
        self.assertNotIn("Stacktrace", body)
        self.assertNotIn("chromedriver!GetHandleVerifier", body)

    def test_task_detail_separates_civilpower_units_and_times_and_hides_report(self):
        request = AmbulanceReturnRequest(
            task_id="civilpower-card-fields",
            created_at=datetime.now(),
            raw_text="",
            case_date="2026-08-26",
            case_time="1036",
            return_date="2026-08-26",
            return_time="1147",
            volunteer_assist=True,
            volunteer_assist_member_name="張贊鏡",
            volunteer_assist_member_title="小隊長",
            volunteer_assist_member_unit="大園救護分隊",
        )
        self.store.create(request)
        self.store.update_site_result(
            request.task_id,
            app_module.SiteAutomationResult(
                "volunteer_assist",
                "民力系統",
                "volunteer_assist_saved",
                "登入帳號：民力系統=值班人員 > 任務司機 > 出勤人員 > 同步帳號。",
            ),
        )

        body = html.unescape(self.client.get(f"/tasks/{request.task_id}").data.decode("utf-8"))
        task_section = body[body.index('aria-label="任務內容"') : body.index('class="stage-panel"')]
        volunteer_start = task_section.index("<h3>民力系統</h3>")
        volunteer_end = task_section.index("<h3>里程", volunteer_start)
        volunteer_card = task_section[volunteer_start:volunteer_end]

        self.assertIn('<span class="label">協勤人員</span><span class="value">張贊鏡 / 小隊長</span>', volunteer_card)
        self.assertIn('<span class="label">所屬單位</span><span class="value">大園救護分隊</span>', volunteer_card)
        self.assertIn('<span class="label">服勤單位</span><span class="value">新坡分隊</span>', volunteer_card)
        self.assertIn('<span class="label">出勤時間</span><span class="value">08/26 1036</span>', volunteer_card)
        self.assertIn('<span class="label">返隊時間</span><span class="value">08/26 1147</span>', volunteer_card)
        self.assertNotIn('<span class="label">回報</span>', volunteer_card)
        self.assertIn("登入帳號：尚未回報", volunteer_card)
        self.assertNotIn("=值班人員 > 任務司機", volunteer_card)

    def test_public_pc_event_detail_compacts_renderer_stacktrace(self):
        raw_detail = "Message: timeout: Timed out receiving message from renderer\nStacktrace:\n" + (
            "chromedriver!GetHandleVerifier\n" * 80
        ) + "[browser_failure:web_renderer_timeout]"

        detail = app_module.public_pc_event_display_detail(
            "volunteer_assist_failed",
            raw_detail,
            {
                "volunteer_assist": {
                    "status": "volunteer_assist_failed",
                    "detail": raw_detail,
                }
            },
        )

        self.assertIn("網頁轉譯程序逾時", detail)
        self.assertNotIn("Stacktrace", detail)
        self.assertNotIn("chromedriver!GetHandleVerifier", detail)

    def test_public_pc_failed_callback_uses_action_to_identify_site(self):
        detail = "案件代入後欄位不符：#txt_AddBackMin 預期=47 實際=46"
        event = {
            "status": "failed",
            "action": "公務電腦回報民力系統",
            "detail": detail,
        }

        self.assertEqual(app_module.event_site_key(event), "volunteer_assist")
        self.assertEqual(app_module.event_site_name(event), "民力系統")
        self.assertEqual(
            app_module.public_pc_event_display_detail(
                "failed",
                detail,
                action="公務電腦回報民力系統",
            ),
            "案件代入後未帶入有效案件派遣時間或返隊時間。",
        )
        self.assertEqual(
            app_module.event_detail_text(event),
            "案件代入後未帶入有效案件派遣時間或返隊時間。",
        )

    def test_worker_civilpower_roster_get_requires_token_and_returns_snapshot(self):
        os.environ["WORKER_TOKEN"] = "test-token"
        headers = {"X-Worker-Token": "test-token"}
        self.client.post(
            "/worker/civilpower-roster",
            headers=headers,
            json={
                "status": "civilpower_roster_loaded",
                "attempted_at": "2026-08-20T09:00:00",
                "last_success_at": "2026-08-20T09:00:00",
                "members": [{"unit": "大園救護分隊", "title": "隊員", "name": "江尚諭"}],
            },
        )

        forbidden = self.client.get("/worker/civilpower-roster")
        response = self.client.get("/worker/civilpower-roster", headers=headers)

        self.assertEqual(403, forbidden.status_code)
        self.assertEqual(200, response.status_code)
        payload = response.get_json()
        self.assertTrue(payload["ok"])
        self.assertEqual(["江尚諭"], [member["member_id"] for member in payload["members"]])

    def test_local_civilpower_roster_fetches_nas_snapshot_and_keeps_cache_when_offline(self):
        os.environ["WORKER_SERVER_URL"] = "http://nas.test:8080"
        os.environ["WORKER_TOKEN"] = "test-token"
        remote_payload = {
            "ok": True,
            "status": "civilpower_roster_loaded",
            "detail": "loaded",
            "source": "public_duty_pc_worker",
            "last_attempted_at": "2026-08-20T09:00:00",
            "last_success_at": "2026-08-20T09:00:00",
            "members": [{"unit": "大園救護分隊", "title": "隊員", "name": "江尚諭"}],
        }
        online_response = mock.MagicMock()
        online_response.__enter__.return_value.read.return_value = json.dumps(remote_payload).encode("utf-8")

        with mock.patch.object(app_module._NAS_API_OPENER, "open", return_value=online_response) as urlopen, mock.patch.object(
            app_module, "request_is_local_host", return_value=True
        ):
            roster = app_module.effective_civilpower_roster()

        self.assertEqual(["江尚諭"], [member["member_id"] for member in roster["members"]])
        self.assertEqual(
            "http://nas.test:8080/worker/civilpower-roster",
            urlopen.call_args.args[0].full_url,
        )
        self.assertEqual("test-token", urlopen.call_args.args[0].get_header("X-worker-token"))

        with mock.patch.object(
            app_module._NAS_API_OPENER,
            "open",
            side_effect=urllib.error.URLError("offline"),
        ), mock.patch.object(app_module, "request_is_local_host", return_value=True):
            fallback = app_module.effective_civilpower_roster()

        self.assertEqual(["江尚諭"], [member["member_id"] for member in fallback["members"]])

    def test_legacy_civilpower_member_id_rehydrates_by_name_after_title_change(self):
        os.environ["WORKER_TOKEN"] = "test-token"
        os.environ["WORKER_SERVER_URL"] = ""
        self.client.post(
            "/worker/civilpower-roster",
            headers={"X-Worker-Token": "test-token"},
            json={
                "status": "civilpower_roster_loaded",
                "attempted_at": "2026-08-20T09:00:00",
                "last_success_at": "2026-08-20T09:00:00",
                "members": [{"unit": "大園救護分隊", "title": "小隊長", "name": "江尚諭"}],
            },
        )
        task_request = app_module.request_from_form(
            self.valid_task_data(
                volunteer_assist="1",
                volunteer_assist_member_id="civilpower-legacy-member",
                volunteer_assist_member_name="江尚諭",
                volunteer_assist_member_title="隊員",
                volunteer_assist_member_unit="大園救護分隊",
            )
        )

        with app_module.app.test_request_context("/"):
            app_module.hydrate_volunteer_assist_member(task_request)

        self.assertEqual("江尚諭", task_request.volunteer_assist_member_id)
        self.assertEqual("江尚諭", task_request.volunteer_assist_member_name)
        self.assertEqual("小隊長", task_request.volunteer_assist_member_title)

    def test_local_civilpower_roster_keeps_cache_when_nas_snapshot_is_empty(self):
        os.environ["WORKER_TOKEN"] = "test-token"
        os.environ["WORKER_SERVER_URL"] = "http://nas.test:8080"
        headers = {"X-Worker-Token": "test-token"}
        self.client.post(
            "/worker/civilpower-roster",
            headers=headers,
            json={
                "status": "civilpower_roster_loaded",
                "attempted_at": "2026-08-20T09:00:00",
                "last_success_at": "2026-08-20T09:00:00",
                "members": [{"unit": "大園救護分隊", "title": "隊員", "name": "江尚諭"}],
            },
        )
        empty_response = mock.MagicMock()
        empty_response.__enter__.return_value.read.return_value = json.dumps(
            {
                "ok": True,
                "status": "civilpower_roster_failed",
                "detail": "refresh failed",
                "members": [],
            }
        ).encode("utf-8")

        with mock.patch.object(app_module._NAS_API_OPENER, "open", return_value=empty_response), mock.patch.object(
            app_module, "request_is_local_host", return_value=True
        ):
            roster = app_module.effective_civilpower_roster()

        self.assertEqual(["江尚諭"], [member["member_id"] for member in roster["members"]])

    def test_edit_legacy_civilpower_member_keeps_identity_data_for_name_rehydration(self):
        os.environ["WORKER_TOKEN"] = "test-token"
        self.client.post(
            "/worker/civilpower-roster",
            headers={"X-Worker-Token": "test-token"},
            json={
                "status": "civilpower_roster_loaded",
                "attempted_at": "2026-08-20T09:00:00",
                "last_success_at": "2026-08-20T09:00:00",
                "members": [{"unit": "大園救護分隊", "title": "小隊長", "name": "江尚諭"}],
            },
        )
        task_request = app_module.request_from_form(self.valid_task_data())
        task_request.task_id = "legacy-civilpower-edit"
        payload = self.store.create(task_request)
        task = payload["task"]
        task.update(
            {
                "volunteer_assist": True,
                "volunteer_assist_member_id": "civilpower-legacy-member",
                "volunteer_assist_member_name": "江尚諭",
                "volunteer_assist_member_title": "隊員",
                "volunteer_assist_member_unit": "大園救護分隊",
            }
        )
        self.store.save_payload(task_request.task_id, payload)

        response = self.client.get(f"/tasks/{task_request.task_id}/edit", headers={"Host": "nas.test:8080"})
        body = html.unescape(response.data.decode("utf-8"))

        self.assertEqual(200, response.status_code)
        self.assertIn(
            'value="civilpower-legacy-member" data-name="江尚諭" data-title="隊員" data-unit="大園救護分隊" selected',
            body,
        )
        self.assertIn("義消協勤登打暫停", body)
        edited = self.client.post(f"/tasks/{task_request.task_id}/edit", data=self.valid_task_data())
        self.assertEqual(edited.status_code, 302)
        saved = self.store.get(task_request.task_id)["task"]
        for key in task:
            if key.startswith("volunteer_assist"):
                self.assertEqual(saved[key], task[key])

    def test_civilpower_preferences_sync_and_prioritize_names_in_ems_form(self):
        os.environ["WORKER_TOKEN"] = "test-token"
        worker_headers = {"X-Worker-Token": "test-token"}
        nas_headers = {"Host": "100.114.126.58:8080"}
        self.client.post(
            "/worker/civilpower-roster",
            headers=worker_headers,
            json={
                "status": "civilpower_roster_loaded",
                "attempted_at": "2026-08-20T09:00:00",
                "last_success_at": "2026-08-20T09:00:00",
                "members": [
                    {"unit": "大園救護分隊", "title": "隊員", "name": "一般義消"},
                    {"unit": "大園救護分隊", "title": "小隊長", "name": "常用義消"},
                ],
            },
        )
        settings = self.client.get("/worker/vehicle-settings", headers=worker_headers).get_json()

        saved = self.client.post(
            "/admin/civilpower-preferences",
            headers=nas_headers,
            data={
                "settings_revision": settings["revision"],
                "frequent_civilpower_member_ids": "常用義消",
            },
        )

        self.assertEqual(200, saved.status_code)
        settings = self.client.get("/worker/vehicle-settings", headers=worker_headers).get_json()
        self.assertEqual(["常用義消"], settings["frequent_civilpower_member_ids"])
        settings_body = html.unescape(self.client.get("/admin/vehicles", headers=nas_headers).data.decode("utf-8"))
        self.assertIn("救護義消名冊", settings_body)
        self.assertIn('value="常用義消" checked', settings_body)
        self.assertNotIn("小隊長", settings_body)
        self.assertIn(
            ".civilpower-member-list { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 6px; margin-bottom: 12px; }",
            settings_body,
        )
        self.assertIn("min-height: 38px;", settings_body)
        self.assertIn("padding: 7px 9px;", settings_body)

        os.environ["WORKER_SERVER_URL"] = ""
        self.import_case_for_form(self.valid_task_data())
        form_body = html.unescape(self.client.get("/app").data.decode("utf-8"))
        frequent_index = form_body.index('value="常用義消"')
        divider_index = form_body.index('data-civilpower-roster-divider')
        other_index = form_body.index('value="一般義消"')
        self.assertIn('<optgroup label="常出勤人員">', form_body)
        self.assertIn('<hr data-civilpower-roster-divider>', form_body)
        self.assertIn('<optgroup label="其他人員">', form_body)
        self.assertLess(frequent_index, divider_index)
        self.assertLess(divider_index, other_index)
        self.assertNotIn("常用義消（", form_body)

    def test_volunteer_assist_can_run_independently_after_duty_work_log(self):
        site_statuses = {
            "duty_work_log": {"status": "duty_work_log_saved"},
            "vehicle_mileage": {"status": "vehicle_mileage_running"},
            "fuel_record": {"status": "fuel_record_running"},
            "consumables": {"status": "consumables_running"},
            "disinfection": {"status": "disinfection_running"},
            "volunteer_assist": {"status": "created"},
        }

        self.assertEqual("duty_work_log", app_module.SITE_RUN_ORDER[0])
        self.assertEqual("volunteer_assist", app_module.SITE_RUN_ORDER[1])
        self.assertTrue(app_module.site_can_run_individually(site_statuses, "volunteer_assist"))

        site_statuses["duty_work_log"] = {"status": "duty_work_log_running"}
        self.assertFalse(app_module.site_can_run_individually(site_statuses, "volunteer_assist"))

    def test_civilpower_stage_rows_follow_live_worker_progress(self):
        rows = app_module.site_stage_rows(
            {
                "volunteer_assist": {
                    "status": "volunteer_assist_running",
                    "detail": "公務電腦 worker 民力系統：選取義消人員",
                }
            },
            "volunteer_assist",
        )
        states = {row["name"]: row["state"] for row in rows}

        self.assertEqual("已通過", states["查詢既有出／入登記"])
        self.assertEqual("執行中", states["選取義消人員"])
        self.assertEqual("待執行", states["儲存並回查出／入登記"])

    def test_civilpower_stage_rows_mark_the_reported_failure_stage(self):
        rows = app_module.site_stage_rows(
            {
                "volunteer_assist": {
                    "status": "volunteer_assist_failed",
                    "detail": "民力系統按修改入登記失敗：出入登記簿儲存後回查不到入／救護返隊紀錄。",
                }
            },
            "volunteer_assist",
        )
        states = {row["name"]: row["state"] for row in rows}

        self.assertEqual("已通過", states["查詢錯誤入時間"])
        self.assertEqual("失敗點", states["按修改入登記"])
        self.assertEqual("未完成", states["儲存修改入時間"])

    def test_civilpower_stage_summary_keeps_the_current_step_in_its_group(self):
        rows = app_module.civilpower_stage_summary_rows(
            {
                "volunteer_assist": {
                    "status": "volunteer_assist_running",
                    "detail": "公務電腦 worker 民力系統：選取義消人員",
                }
            }
        )

        self.assertEqual(
            [
                {"name": "登入與出／入登記", "detail": "選取義消人員", "state": "執行中", "class": "running"},
                {"name": "返隊時間檢核", "detail": "", "state": "待執行", "class": "idle"},
                {"name": "工作紀錄", "detail": "", "state": "待執行", "class": "idle"},
            ],
            rows,
        )

    def test_non_civilpower_stage_summary_keeps_the_current_step_in_its_group(self):
        rows = app_module.site_stage_summary_rows(
            {
                "vehicle_mileage": {
                    "status": "vehicle_mileage_running",
                    "detail": "公務電腦 worker 車輛里程：填寫返隊時間與里程",
                }
            },
            "vehicle_mileage",
        )

        self.assertEqual(
            [
                {"name": "登入與車輛", "detail": "", "state": "已通過", "class": "complete"},
                {"name": "填寫里程", "detail": "填寫返隊時間與里程", "state": "執行中", "class": "running"},
                {"name": "儲存確認", "detail": "", "state": "待執行", "class": "idle"},
            ],
            rows,
        )

    def test_task_detail_collapses_non_civilpower_stages_but_keeps_live_step_visible(self):
        request = AmbulanceReturnRequest(
            task_id="vehicle-mileage-compact-stage-card",
            created_at=datetime.now(),
            raw_text="",
            vehicle="新坡92",
        )
        self.store.create(request)
        self.store.update_site_result(
            request.task_id,
            app_module.SiteAutomationResult(
                "vehicle_mileage",
                "車輛里程",
                "vehicle_mileage_running",
                "公務電腦 worker 車輛里程：填寫返隊時間與里程",
            ),
        )

        body = html.unescape(self.client.get(f"/tasks/{request.task_id}").get_data(as_text=True))
        self.assertIn("登入與車輛", body)
        self.assertIn("填寫里程", body)
        self.assertIn("儲存確認", body)
        self.assertIn('<span class="stage-summary-detail">填寫返隊時間與里程</span>', body)
        self.assertIn("<summary>查看完整 7 段</summary>", body)
        self.assertNotIn('<details class="stage-details" open>', body)

    def test_other_site_stage_rows_follow_structured_worker_progress(self):
        cases = {
            "duty_work_log": ("選取案件", "公務電腦 worker 消防勤務工作紀錄：選取案件"),
            "vehicle_mileage": ("選取車輛", "公務電腦 worker 車輛里程：選取車輛"),
            "fuel_record": ("選取月份", "公務電腦 worker 登打加油紀錄：選取月份"),
            "consumables": ("選取患者頁", "公務電腦 worker 一站通耗材：選取患者頁"),
            "disinfection": ("開啟消毒紀錄", "公務電腦 worker 緊急救護消毒：開啟消毒紀錄"),
        }

        for site_key, (stage_name, detail) in cases.items():
            with self.subTest(site_key=site_key):
                rows = app_module.site_stage_rows(
                    {site_key: {"status": f"{site_key}_running", "detail": detail}},
                    site_key,
                )
                states = {row["name"]: row["state"] for row in rows}
                self.assertEqual("執行中", states[stage_name])
                stage_index = next(index for index, row in enumerate(rows) if row["name"] == stage_name)
                if stage_index:
                    self.assertEqual("已通過", rows[stage_index - 1]["state"])

    def test_other_site_stage_summaries_have_three_compact_groups(self):
        expected = {
            "duty_work_log": ["登入與案件", "填寫勤務", "儲存確認"],
            "vehicle_mileage": ["登入與車輛", "填寫里程", "儲存確認"],
            "fuel_record": ["登入與車輛", "填寫加油", "儲存確認"],
            "consumables": ["登入與案件", "填寫耗材", "儲存回查"],
            "disinfection": ["登入與案件", "填寫消毒", "儲存確認"],
        }

        for site_key, group_names in expected.items():
            with self.subTest(site_key=site_key):
                rows = app_module.site_stage_summary_rows(
                    {site_key: {"status": "not_started"}},
                    site_key,
                )
                self.assertEqual(group_names, [row["name"] for row in rows])

    def test_task_detail_collapses_civilpower_stages_but_keeps_failure_visible(self):
        request = AmbulanceReturnRequest(
            task_id="civilpower-compact-stage-card",
            created_at=datetime.now(),
            raw_text="",
            volunteer_assist=True,
            volunteer_assist_member_name="測試義消",
            volunteer_assist_member_title="隊員",
            volunteer_assist_member_unit="大園救護分隊",
        )
        self.store.create(request)
        self.store.update_site_result(
            request.task_id,
            app_module.SiteAutomationResult(
                "volunteer_assist",
                "民力系統",
                "volunteer_assist_failed",
                "民力系統按修改入登記失敗：出入登記簿儲存後回查不到入／救護返隊紀錄。",
            ),
        )

        body = html.unescape(self.client.get(f"/tasks/{request.task_id}").get_data(as_text=True))
        card_start = body.index('<article class="stage-card civilpower-stage-card">')
        card_end = body.index("</article>", card_start)
        civilpower_card = body[card_start:card_end]

        self.assertIn("登入與出／入登記", civilpower_card)
        self.assertIn("返隊時間檢核", civilpower_card)
        self.assertIn('<span class="stage-summary-detail">按修改入登記</span>', civilpower_card)
        self.assertIn('<summary>查看完整 24 段</summary>', civilpower_card)
        self.assertIn('1. 啟動 Chrome', civilpower_card)
        self.assertNotIn('<details class="civilpower-stage-details" open>', civilpower_card)

    def test_other_site_running_stage_rows_keep_the_first_stage_current(self):
        rows = app_module.site_stage_rows(
            {"vehicle_mileage": {"status": "vehicle_mileage_running", "detail": "填寫返隊時間與里程"}},
            "vehicle_mileage",
        )

        self.assertEqual("啟動 Chrome", rows[0]["name"])
        self.assertEqual("執行中", rows[0]["state"])
        self.assertEqual("待執行", rows[1]["state"])

    def test_worker_roster_failure_preserves_last_successful_snapshot(self):
        os.environ["WORKER_TOKEN"] = "test-token"
        headers = {"X-Worker-Token": "test-token"}
        self.client.post(
            "/worker/civilpower-roster",
            headers=headers,
            json={
                "status": "civilpower_roster_loaded",
                "attempted_at": "2026-08-12T09:00:00",
                "last_success_at": "2026-08-12T09:00:00",
                "members": [{"unit": "大園救護分隊", "title": "隊員", "name": "測試義消"}],
            },
        )

        failed = self.client.post(
            "/worker/civilpower-roster",
            headers=headers,
            json={
                "status": "civilpower_roster_failed",
                "detail": "登入失敗",
                "attempted_at": "2026-08-19T09:00:00",
                "members": [],
            },
        )

        self.assertEqual(failed.status_code, 200)
        roster = app_module.read_civilpower_roster()
        self.assertEqual("civilpower_roster_failed", roster["status"])
        self.assertEqual("2026-08-12T09:00:00", roster["last_success_at"])
        self.assertEqual(["測試義消"], [member["name"] for member in roster["members"]])

    def test_worker_cases_rejects_unsolicited_nonempty_request_id(self):
        os.environ["WORKER_TOKEN"] = "test-token"

        response = self.client.post(
            "/worker/cases",
            headers={"X-Worker-Token": "test-token"},
            json={
                "request_id": "unknown-request",
                "status": "cases_loaded",
                "detail": "must be rejected",
                "cases": [{"case_id": "unsolicited"}],
            },
        )

        self.assertEqual(response.status_code, 409)
        self.assertFalse((app_module.artifacts_dir / "cases" / "latest.json").exists())

    def test_worker_cases_requires_request_id_while_manual_request_is_active(self):
        os.environ["WORKER_TOKEN"] = "test-token"
        app_module.write_case_lookup_request("24h", source="NAS", mode="worker_queue")

        response = self.client.post(
            "/worker/cases",
            headers={"X-Worker-Token": "test-token"},
            json={
                "status": "cases_loaded",
                "detail": "missing request identity",
                "cases": [{"case_id": "missing-id"}],
            },
        )

        self.assertEqual(response.status_code, 409)
        self.assertFalse((app_module.artifacts_dir / "cases" / "latest.json").exists())

    def test_worker_case_lookup_failure_does_not_become_empty_success(self):
        os.environ["WORKER_TOKEN"] = "test-token"
        lookup_request = app_module.write_case_lookup_request("24h", source="NAS端", mode="worker_queue")
        self.assertIn("request_id", lookup_request)

        response = self.client.post(
            "/worker/cases",
            headers={"X-Worker-Token": "test-token"},
            json={
                "request_id": lookup_request["request_id"],
                "status": "case_lookup_failed",
                "detail": "登入失敗",
                "cases": [],
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(app_module.read_case_lookup_request()["status"], "case_lookup_failed")
        prepared = app_module.prepared_case_lookup()
        self.assertEqual(prepared["detail"], "登入失敗")
        self.assertNotIn("empty_message", prepared)

    def test_case_lookup_pages_hide_technical_errors_and_preserve_diagnostics(self):
        samples = (
            ("case_lookup_timeout", "案件查詢逾時：Message: timeout: Timed out receiving message from renderer\nStacktrace: chromedriver!GetHandleVerifier [0x123]",
             "公務電腦目前無法連線消防勤務系統，案件查詢暫時無法完成，請稍後重試。"),
            ("case_lookup_failed", "Message: unknown error\nStacktrace: chromedriver!GetHandleVerifier [0x123]",
             "案件查詢失敗，請稍後重試。"),
        )
        for status, detail, message in samples:
            for request_status in ("case_lookup_failed", ""):
                with self.subTest(status=status, request_status=request_status):
                    payload = {"status": status, "detail": detail, "cases": []}
                    request = {"status": request_status, "detail": detail}
                    with mock.patch.object(app_module, "read_case_lookup", return_value=payload.copy()), \
                         mock.patch.object(app_module, "read_case_lookup_request", return_value=request):
                        for route in ("/app", "/app/disaster"):
                            response = self.client.get(route)
                            self.assertEqual(response.status_code, 200)
                            page = response.get_data(as_text=True)
                            self.assertIn(message, page)
                            self.assertNotIn("GetHandleVerifier", page)
                            self.assertNotIn("Stacktrace", page)
                            self.assertNotIn("沒有找到案件", page)
                    self.assertEqual(payload["detail"], detail)
                    self.assertEqual(request["detail"], detail)

    def test_worker_api_requires_configured_token(self):
        os.environ["WORKER_TOKEN"] = ""

        response = self.client.get("/worker/tasks")

        self.assertEqual(response.status_code, 403)

    def test_worker_tasks_api_requires_token_and_returns_recent_tasks(self):
        os.environ["WORKER_TOKEN"] = "test-token"
        create_response = self.client.post("/tasks", data=self.valid_task_data())
        task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]

        denied = self.client.get("/worker/tasks")
        self.assertEqual(denied.status_code, 403)

        list_response = self.client.get("/worker/tasks", headers={"X-Worker-Token": "test-token"})
        self.assertEqual(list_response.status_code, 200)
        list_payload = list_response.get_json()
        self.assertEqual(list_payload["tasks"][0]["task"]["task_id"], task_id)

        task_response = self.client.get(f"/worker/tasks/{task_id}", headers={"X-Worker-Token": "test-token"})
        self.assertEqual(task_response.status_code, 200)
        self.assertEqual(task_response.get_json()["task"]["driver"], "\u66fe\u5f65\u7db8")

    def test_import_case_redirects_to_app(self):
        cases_dir = app_module.artifacts_dir / "cases"
        cases_dir.mkdir(parents=True)
        (cases_dir / "latest.json").write_text(
            """
            {
              "status": "cases_loaded",
              "updated_at": "2026-06-03T08:00:00",
              "cases": [
                {
                  "case_id": "20260602090556012",
                  "address": "桃園市觀音區",
                  "case_time_hhmm": "0905",
                  "personnel": ["吳宗耕", "楊弘宇"]
                }
              ]
            }
            """,
            encoding="utf-8",
        )

        response = self.client.post("/cases/import", data={"case_id": "20260602090556012"}, follow_redirects=False)

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["Location"], "/app#task-form")
        imported_response = self.client.get("/app")
        imported_body = html.unescape(imported_response.data.decode("utf-8"))
        self.assertIn("0905", imported_body)
        self.assertIn(" checked>", imported_body)
        self.assertIn('formaction="/cases/clear"', imported_body)
        self.assertIn("const baselineConsumablesLoaded = true;", imported_body)
        self.assertEqual(app_module.read_selected_case(), {})

        refreshed_response = self.client.get("/app")
        refreshed_body = html.unescape(refreshed_response.data.decode("utf-8"))
        self.assertNotIn('value="0905"', refreshed_body)
        self.assertNotIn('value="桃園市觀音區"', refreshed_body)
        self.assertNotIn("const baselineConsumablesLoaded = true;", refreshed_body)
        self.assertIn("請先從上方案件按「帶入」", refreshed_body)

        clear_response = self.client.post("/cases/clear", follow_redirects=False)
        self.assertEqual(clear_response.status_code, 302)
        self.assertIn("/app?notice=", clear_response.headers["Location"])
        self.assertEqual(app_module.read_selected_case(), {})
        cleared_response = self.client.get(clear_response.headers["Location"])
        cleared_body = html.unescape(cleared_response.data.decode("utf-8"))
        self.assertIn("已清除資料", cleared_body)
        self.assertNotIn('value="0905"', cleared_body)
        self.assertNotIn('value="桃園市觀音區"', cleared_body)
        self.assertNotIn(" checked>", cleared_body)
        self.assertIn("const defaultConsumables = {};", cleared_body)
        self.assertIn("const baselineConsumablesLoaded = false;", cleared_body)

        self.client.post("/cases/import", data={"case_id": "20260602090556012"}, follow_redirects=False)
        self.client.post("/tasks", data=self.valid_task_data(), follow_redirects=False)
        self.assertEqual(app_module.read_selected_case(), {})

    def test_opening_task_pages_clears_stale_imported_case_without_pending_import(self):
        cases_dir = app_module.artifacts_dir / "cases"
        cases_dir.mkdir(parents=True, exist_ok=True)

        for path, form_id in (("/app", "task-form"), ("/app/disaster", "disaster-form")):
            with self.subTest(path=path):
                app_module.write_json_atomic(
                    cases_dir / "selected.json",
                    {
                        "status": "case_imported",
                        "selected_case": {
                            "case_id": "stale-case",
                            "address": "舊案件地址",
                            "personnel": ["舊人員"],
                        },
                    },
                )

                response = self.client.get(path)
                body = html.unescape(response.data.decode("utf-8"))

                self.assertEqual(200, response.status_code)
                self.assertNotIn('value="stale-case"', body)
                self.assertNotIn('value="舊案件地址"', body)
                self.assertNotIn(f'id="{form_id}"', body)
                self.assertEqual({}, app_module.read_selected_case())

    def test_replacing_imported_case_shows_clear_and_import_notice(self):
        cases_dir = app_module.artifacts_dir / "cases"
        cases_dir.mkdir(parents=True)
        app_module.write_json_atomic(
            cases_dir / "latest.json",
            {
                "status": "cases_loaded",
                "cases": [
                    {"case_id": "case-one", "address": "第一案件地址"},
                    {"case_id": "case-two", "address": "第二案件地址"},
                ],
            },
        )

        first = self.client.post("/cases/import", data={"case_id": "case-one"}, follow_redirects=False)
        self.assertEqual("/app#task-form", first.headers["Location"])
        self.client.get("/app")

        replacement = self.client.post(
            "/cases/import",
            data={"case_id": "case-two", "replace_existing": "1"},
            follow_redirects=False,
        )
        self.assertIn("/app?notice=", replacement.headers["Location"])

        body = html.unescape(self.client.get(replacement.headers["Location"]).data.decode("utf-8"))
        self.assertIn("已清除資料並帶入", body)
        self.assertIn("第二案件地址", body)
        self.assertEqual({}, app_module.read_selected_case())

    def test_task_detail_run_does_not_allow_blind_manual_complete(self):
        os.environ["WORKER_TOKEN"] = "0123456789abcdef0123456789abcdef"
        create_response = self.client.post(
            "/tasks",
            data=self.valid_task_data(
                case_address="\u6843\u5712\u5e02\u89c0\u97f3\u5340",
                case_reason="\u8eca\u798d",
                case_time="1420",
                return_time="1505",
            ),
        )
        task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]

        self.client.post(f"/tasks/{task_id}/confirm-case-closed")
        detail_response = self.client.get(f"/tasks/{task_id}")
        self.assertEqual(detail_response.status_code, 200)
        detail_body = html.unescape(detail_response.data.decode("utf-8"))
        self.assertEqual(detail_body.count("\u55ae\u7368\u767b\u6253"), 0)
        self.assertIn("四站登打啟動", detail_body)
        self.assertNotIn("送到公務電腦", detail_body)
        self.assertIn("main { max-width: 1080px;", detail_body)
        self.assertIn("repeating-linear-gradient", detail_body)

        run_response = self.client.post(f"/tasks/{task_id}/run", follow_redirects=False)
        self.assertEqual(run_response.status_code, 302)
        app_module.runner.wait_for_idle()

        complete_response = self.client.post(
            f"/tasks/{task_id}/sites/vehicle_mileage/complete",
            data={
                "confirmation_token": app_module.site_manual_complete_token(
                    task_id,
                    "vehicle_mileage",
                )
            },
            follow_redirects=False,
        )
        self.assertEqual(complete_response.status_code, 409)
        payload = self.store.get(task_id)
        self.assertNotEqual(payload["site_statuses"]["vehicle_mileage"]["status"], "completed_by_user")

    def test_task_detail_run_button_shows_only_remaining_sites_after_partial_completion(self):
        create_response = self.client.post("/tasks", data=self.valid_task_data())
        task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]
        for result in (
            app_module.SiteAutomationResult(
                "duty_work_log",
                "工作紀錄簿",
                "duty_work_log_saved",
                "已完成。",
            ),
            app_module.SiteAutomationResult(
                "vehicle_mileage",
                "車輛里程",
                "vehicle_mileage_saved",
                "已完成。",
            ),
            app_module.SiteAutomationResult(
                "consumables",
                "一站通耗材",
                "consumables_failed",
                "登入逾時，請重試。",
            ),
            app_module.SiteAutomationResult(
                "disinfection",
                "消毒系統",
                "disinfection_failed",
                "官方頁未儲存，請重試。",
            ),
        ):
            self.store.update_site_result(task_id, result)

        self.client.post(f"/tasks/{task_id}/confirm-case-closed")
        body = html.unescape(self.client.get(f"/tasks/{task_id}").get_data(as_text=True))

        self.assertIn("剩餘兩站登打啟動", body)
        self.assertNotIn(">四站登打啟動<", body)
        self.assertIn('aria-label="四站階段檢查"', body)

    def test_waiting_confirmation_shows_manual_confirmation_and_retry(self):
        os.environ["WORKER_TOKEN"] = "0123456789abcdef0123456789abcdef"
        create_response = self.client.post("/tasks", data=self.valid_task_data())
        task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]
        self.store.update_site_result(
            task_id,
            app_module.SiteAutomationResult(
                "vehicle_mileage",
                "車輛里程",
                "vehicle_mileage_waiting_confirmation",
                "已按儲存，但未偵測到成功回應。",
            ),
        )

        response = self.client.get(
            f"/tasks/{task_id}",
            base_url="http://100.114.126.58:8080",
        )
        body = html.unescape(response.get_data(as_text=True))
        mileage_card = body[body.index("<h3>里程</h3>") : body.index("<h3>耗材</h3>")]

        self.assertIn("待人工確認", mileage_card)
        self.assertIn(f"/tasks/{task_id}/sites/vehicle_mileage/complete", mileage_card)
        self.assertIn("已在官方頁確認完成", mileage_card)
        confirmation_token = app_module.site_manual_complete_token(task_id, "vehicle_mileage")
        self.assertIn(f'value="{confirmation_token}"', mileage_card)
        self.assertIn(f"/tasks/{task_id}/sites/vehicle_mileage/run", mileage_card)
        self.assertNotIn("四站登打啟動", body)
        self.assertNotIn(f'href="/tasks/{task_id}/edit"', body)

        edit_response = self.client.get(f"/tasks/{task_id}/edit")
        self.assertEqual(edit_response.status_code, 409)
        self.assertIn("待人工確認", edit_response.get_data(as_text=True))

        missing_token_response = self.client.post(
            f"/tasks/{task_id}/sites/vehicle_mileage/complete",
            base_url="http://100.114.126.58:8080",
            follow_redirects=False,
        )
        self.assertEqual(missing_token_response.status_code, 403)

        complete_response = self.client.post(
            f"/tasks/{task_id}/sites/vehicle_mileage/complete",
            data={"confirmation_token": confirmation_token},
            base_url="http://100.114.126.58:8080",
            follow_redirects=False,
        )
        self.assertEqual(complete_response.status_code, 302)
        self.assertEqual(
            self.store.get(task_id)["site_statuses"]["vehicle_mileage"]["status"],
            "completed_by_user",
        )

    def test_waiting_confirmation_allows_direct_full_and_single_site_restart(self):
        os.environ["DESKTOP_FAST_MODE"] = "auto"
        create_response = self.client.post("/tasks", data=self.valid_task_data())
        full_task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]
        self.store.update_site_result(
            full_task_id,
            app_module.SiteAutomationResult(
                "vehicle_mileage",
                "車輛里程",
                "vehicle_mileage_waiting_confirmation",
                "已按儲存，但未偵測到成功回應。",
            ),
        )

        full_response = self.client.post(f"/tasks/{full_task_id}/run", follow_redirects=False)

        create_response = self.client.post("/tasks", data=self.valid_task_data(case_id="waiting-site-retry"))
        single_task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]
        self.store.update_site_result(
            single_task_id,
            app_module.SiteAutomationResult(
                "vehicle_mileage",
                "車輛里程",
                "vehicle_mileage_waiting_confirmation",
                "已按儲存，但未偵測到成功回應。",
            ),
        )
        site_response = self.client.post(
            f"/tasks/{single_task_id}/sites/vehicle_mileage/run",
            follow_redirects=False,
        )

        self.assertEqual(full_response.status_code, 302)
        self.assertEqual(site_response.status_code, 302)
        self.assertEqual(app_module.desktop_runner.started, [full_task_id])
        self.assertEqual(app_module.desktop_runner.started_sites, [(single_task_id, "vehicle_mileage")])

    def test_candidate_vehicle_confirmation_preserves_task_vehicle_and_only_allows_its_single_site_run(self):
        worker_token = "0123456789abcdef0123456789abcdef"
        os.environ["WORKER_TOKEN"] = worker_token
        os.environ["DESKTOP_FAST_MODE"] = "auto"
        create_response = self.client.post(
            "/tasks",
            data=self.valid_task_data(
                case_id="2026082410100319592101",
                case_time="1959",
                return_time="2010",
                vehicle="新坡92",
            ),
            follow_redirects=False,
        )
        task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]
        self.store.update_site_result(
            task_id,
            app_module.SiteAutomationResult(
                "consumables",
                "一站通耗材",
                "consumables_vehicle_candidate_available",
                "同案件不同車輛：原車輛=新坡92；候選車輛=新坡91。",
                vehicle_candidates=(
                    {
                        "vehicle": "新坡91",
                        "source": "一站通耗材",
                        "record_id": "20260824195921012",
                        "case_id": "2026082410100319592101",
                    },
                ),
                reconciliation_vehicle_key="新坡92",
            ),
        )

        first_page = self.client.get(
            f"/tasks/{task_id}",
            base_url="http://100.114.126.58:8080",
        )
        first_body = html.unescape(first_page.get_data(as_text=True))
        consumables_card = first_body[first_body.index("<h3>耗材</h3>") : first_body.index("<h3>消毒</h3>")]

        self.assertIn("同案件不同車", consumables_card)
        self.assertIn("系統車輛：新坡92", consumables_card)
        self.assertIn("確認使用新坡91", consumables_card)
        self.assertNotIn("確認使用新坡93", consumables_card)
        self.assertNotIn(f"/tasks/{task_id}/sites/consumables/run", consumables_card)
        self.assertNotIn("四站登打啟動", first_body)

        candidate_token = app_module.site_vehicle_candidate_token(
            task_id,
            "consumables",
            "新坡92",
            "新坡91",
        )
        forbidden = self.client.post(
            f"/tasks/{task_id}/sites/consumables/vehicle-candidate",
            data={
                "vehicle_key": "新坡92",
                "candidate_vehicle": "新坡91",
                "candidate_token": "wrong",
            },
            follow_redirects=False,
        )
        self.assertEqual(forbidden.status_code, 403)

        selected = self.client.post(
            f"/tasks/{task_id}/sites/consumables/vehicle-candidate",
            data={
                "vehicle_key": "新坡92",
                "candidate_vehicle": "新坡91",
                "candidate_token": candidate_token,
            },
            follow_redirects=False,
        )
        self.assertEqual(selected.status_code, 302)

        selected_payload = self.store.get(task_id)
        self.assertEqual(selected_payload["task"]["vehicle"], "新坡92")
        selected_reconciliation = selected_payload["site_statuses"]["consumables"]["vehicle_reconciliation"]
        self.assertEqual(selected_reconciliation["targets"]["新坡92"]["state"], "selected")
        self.assertEqual(selected_reconciliation["targets"]["新坡92"]["selected_vehicle"], "新坡91")

        selected_page = self.client.get(
            f"/tasks/{task_id}",
            base_url="http://100.114.126.58:8080",
        )
        selected_body = html.unescape(selected_page.get_data(as_text=True))
        selected_card = selected_body[selected_body.index("<h3>耗材</h3>") : selected_body.index("<h3>消毒</h3>")]
        self.assertIn("已選擇查找車輛：新坡91", selected_card)
        self.assertIn("保留新坡92重新查找", selected_card)
        self.assertIn(f"/tasks/{task_id}/sites/consumables/run", selected_card)
        self.assertIn("單獨登打", selected_card)
        self.assertNotIn("四站登打啟動", selected_body)

        self.store.update_site_result(
            task_id,
            app_module.SiteAutomationResult(
                "consumables",
                "一站通耗材",
                "consumables_failed",
                "登入逾時，請重試。",
                reconciliation_vehicle_key="新坡92",
            ),
        )
        retry_page = self.client.get(
            f"/tasks/{task_id}",
            base_url="http://100.114.126.58:8080",
        )
        retry_body = html.unescape(retry_page.get_data(as_text=True))
        retry_card = retry_body[retry_body.index("<h3>耗材</h3>") : retry_body.index("<h3>消毒</h3>")]
        self.assertIn("已選擇查找車輛：新坡91", retry_card)
        self.assertIn(f"/tasks/{task_id}/sites/consumables/run", retry_card)
        self.assertIn("單獨登打", retry_card)

        full_retry = self.client.post(f"/tasks/{task_id}/run", follow_redirects=False)
        other_site_retry = self.client.post(
            f"/tasks/{task_id}/sites/disinfection/run",
            follow_redirects=False,
        )
        selected_site_retry = self.client.post(
            f"/tasks/{task_id}/sites/consumables/run",
            base_url="http://100.114.126.58:8080",
            follow_redirects=False,
        )

        self.assertEqual(full_retry.status_code, 409)
        self.assertEqual(other_site_retry.status_code, 409)
        self.assertEqual(selected_site_retry.status_code, 302)
        queued = self.store.get(task_id)
        self.assertEqual(queued["worker_queue"]["run_site_key"], "consumables")

    def test_disinfection_dispatch_choice_only_queues_disinfection(self):
        from ambulance_bot import selenium_local
        from ambulance_bot.models import AmbulanceReturnRequest
        from ambulance_bot.vehicle_reconciliation import request_with_selected_lookup_vehicle

        os.environ["WORKER_TOKEN"] = "0123456789abcdef0123456789abcdef"
        os.environ["DESKTOP_FAST_MODE"] = "auto"
        response = self.client.post("/tasks", data=self.valid_task_data(
            vehicle="新坡92", case_id="20260824024723001", case_date="2026/08/24",
            case_time="0248", return_date="2026/08/24", return_time="0314",
        ))
        task_id = response.headers["Location"].rstrip("/").split("/")[-1]
        original = AmbulanceReturnRequest.from_dict(self.store.get(task_id)["task"])
        rows = [{"index": 3, "text": "2026/08/24 02:48:07 新坡分隊 新坡95 明細"}]
        candidates = selenium_local._disinfection_vehicle_candidates(rows, original)
        self.assertEqual([c["vehicle"] for c in candidates], ["新坡95"])
        self.assertEqual(candidates[0]["case_time"], "0248")
        self.store.update_site_result(task_id, app_module.SiteAutomationResult(
            "disinfection", "緊急救護消毒", "disinfection_vehicle_candidate_available", "候選車輛",
            vehicle_candidates=tuple(candidates), reconciliation_vehicle_key="新坡92",
        ))
        url = f"/tasks/{task_id}"
        site = url + "/sites/disinfection"
        host = "http://100.114.126.58:8080"
        body = self.client.get(url, base_url=host).get_data(as_text=True)
        self.assertIn("消毒紀錄候選車輛", body)
        self.assertIn("紀錄時間 02:48", body)
        self.assertIn("保留新坡92重新查找", body)
        self.assertIn("確認使用新坡95", body)
        self.assertNotIn(site + "/run", body)
        token = app_module.site_vehicle_candidate_token(task_id, "disinfection", "新坡92", "新坡95")
        result = self.client.post(site + "/vehicle-candidate", data={
            "vehicle_key": "新坡92", "candidate_vehicle": "新坡95", "candidate_token": token,
        })
        self.assertEqual(result.status_code, 302)
        chosen = self.store.get(task_id)
        self.assertNotEqual(chosen["worker_queue"]["status"], "queued")
        lookup = request_with_selected_lookup_vehicle(original, chosen["site_statuses"]["disinfection"])
        self.assertEqual(lookup.vehicle, "新坡95")
        self.assertEqual(chosen["task"]["vehicle"], "新坡92")
        self.assertEqual(self.client.post(url + "/sites/consumables/run").status_code, 409)
        self.assertEqual(self.client.post(site + "/run", base_url=host).status_code, 302)
        self.assertEqual(self.store.get(task_id)["worker_queue"]["run_site_key"], "disinfection")

    def test_original_vehicle_retry_is_offered_and_only_queues_the_affected_site(self):
        os.environ["WORKER_TOKEN"] = "0123456789abcdef0123456789abcdef"
        os.environ["DESKTOP_FAST_MODE"] = "auto"
        response = self.client.post("/tasks", data=self.valid_task_data(vehicle="新坡93"))
        task_id = response.headers["Location"].rstrip("/").split("/")[-1]
        self.store.update_site_result(
            task_id,
            app_module.SiteAutomationResult(
                "consumables", "一站通耗材", "consumables_vehicle_candidate_available", "同案件不同車輛",
                vehicle_candidates=({"vehicle": "新坡95"},), reconciliation_vehicle_key="新坡93",
            ),
        )
        page = self.client.get(f"/tasks/{task_id}", base_url="http://100.114.126.58:8080")
        body = html.unescape(page.get_data(as_text=True))
        self.assertIn("保留新坡93重新查找", body)
        self.assertIn("確認使用新坡95", body)
        self.assertIn("另一台出勤車", body)
        self.assertNotIn(f"/tasks/{task_id}/sites/consumables/run", body)

        action = f"/tasks/{task_id}/sites/consumables/vehicle-candidate"
        data = {"vehicle_key": "新坡93", "candidate_vehicle": "新坡93", "candidate_token": "wrong"}
        self.assertEqual(self.client.post(action, data=data).status_code, 403)
        data["candidate_token"] = app_module.site_vehicle_candidate_token(task_id, "consumables", "新坡93", "新坡93")
        self.assertEqual(self.client.post(action, data=data).status_code, 302)
        page = self.client.get(f"/tasks/{task_id}", base_url="http://100.114.126.58:8080")
        body = html.unescape(page.get_data(as_text=True))
        self.assertIn("已選擇查找車輛：新坡93", body)
        self.assertIn(f"/tasks/{task_id}/sites/consumables/run", body)
        self.assertEqual(self.client.post(f"/tasks/{task_id}/run").status_code, 409)
        self.assertEqual(self.client.post(f"/tasks/{task_id}/sites/disinfection/run").status_code, 409)
        response = self.client.post(f"/tasks/{task_id}/sites/consumables/run", base_url="http://100.114.126.58:8080")
        self.assertEqual(response.status_code, 302)
        queued = self.store.get(task_id)
        self.assertEqual(queued["task"]["vehicle"], "新坡93")
        self.assertEqual(queued["worker_queue"]["run_site_key"], "consumables")
        self.store.claim_task_for_worker(task_id, "test-worker")
        claimed = self.store.get(task_id)
        self.assertEqual(self.client.post(action, data=data).status_code, 409)
        self.assertEqual(self.store.get(task_id), claimed)

    def test_manual_complete_rejects_site_that_is_not_waiting_for_confirmation(self):
        os.environ["WORKER_TOKEN"] = "0123456789abcdef0123456789abcdef"
        create_response = self.client.post("/tasks", data=self.valid_task_data())
        task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]
        self.store.update_site_result(
            task_id,
            app_module.SiteAutomationResult(
                "vehicle_mileage",
                "車輛里程",
                "vehicle_mileage_failed",
                "官方頁未儲存",
            ),
        )

        response = self.client.post(
            f"/tasks/{task_id}/sites/vehicle_mileage/complete",
            data={
                "confirmation_token": app_module.site_manual_complete_token(
                    task_id,
                    "vehicle_mileage",
                )
            },
            base_url="http://100.114.126.58:8080",
            follow_redirects=False,
        )

        self.assertEqual(response.status_code, 409)
        self.assertEqual(
            self.store.get(task_id)["site_statuses"]["vehicle_mileage"]["status"],
            "vehicle_mileage_failed",
        )

    def test_manual_complete_reports_updated_public_pc_payload(self):
        os.environ["WORKER_TOKEN"] = "0123456789abcdef0123456789abcdef"
        create_response = self.client.post("/tasks", data=self.valid_task_data())
        task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]
        self.store.update_site_result(
            task_id,
            app_module.SiteAutomationResult(
                "vehicle_mileage",
                "車輛里程",
                "vehicle_mileage_waiting_confirmation",
                "已按儲存，但未偵測到成功回應。",
            ),
        )

        with mock.patch.object(app_module, "report_public_pc_task_event") as report:
            response = self.client.post(
                f"/tasks/{task_id}/sites/vehicle_mileage/complete",
                data={
                    "confirmation_token": app_module.site_manual_complete_token(
                        task_id,
                        "vehicle_mileage",
                    )
                },
                follow_redirects=False,
            )

        self.assertEqual(response.status_code, 302)
        report.assert_called_once()
        reported_payload, action = report.call_args.args
        self.assertEqual(reported_payload, self.store.get(task_id))
        self.assertEqual(
            reported_payload["site_statuses"]["vehicle_mileage"]["status"],
            "completed_by_user",
        )
        self.assertEqual(action, "人工確認站別完成：車輛里程")

    def test_manual_complete_does_not_report_rejected_requests(self):
        os.environ["WORKER_TOKEN"] = "0123456789abcdef0123456789abcdef"
        create_response = self.client.post("/tasks", data=self.valid_task_data())
        task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]
        self.store.update_site_result(
            task_id,
            app_module.SiteAutomationResult(
                "vehicle_mileage",
                "車輛里程",
                "vehicle_mileage_waiting_confirmation",
                "已按儲存，但未偵測到成功回應。",
            ),
        )

        with mock.patch.object(app_module, "report_public_pc_task_event") as report:
            forbidden = self.client.post(
                f"/tasks/{task_id}/sites/vehicle_mileage/complete",
                data={"confirmation_token": "wrong"},
                follow_redirects=False,
            )
            missing_task_id = "missing-task"
            missing = self.client.post(
                f"/tasks/{missing_task_id}/sites/vehicle_mileage/complete",
                data={
                    "confirmation_token": app_module.site_manual_complete_token(
                        missing_task_id,
                        "vehicle_mileage",
                    )
                },
                follow_redirects=False,
            )
            payload = self.store.get(task_id)
            payload["site_statuses"]["vehicle_mileage"].update(
                status="vehicle_mileage_failed",
                detail="官方頁未儲存。",
            )
            self.store.save_payload(task_id, payload)
            conflict = self.client.post(
                f"/tasks/{task_id}/sites/vehicle_mileage/complete",
                data={
                    "confirmation_token": app_module.site_manual_complete_token(
                        task_id,
                        "vehicle_mileage",
                    )
                },
                follow_redirects=False,
            )

        self.assertEqual(forbidden.status_code, 403)
        self.assertEqual(missing.status_code, 404)
        self.assertEqual(conflict.status_code, 409)
        report.assert_not_called()

    def test_multi_vehicle_manual_confirmation_only_confirms_waiting_vehicle(self):
        os.environ["WORKER_TOKEN"] = "0123456789abcdef0123456789abcdef"
        create_response = self.client.post(
            "/tasks",
            data=self.valid_task_data(
                two_vehicle="1",
                two_vehicle_available="1",
                vehicle="新坡92",
                vehicle_2="新坡93",
                driver_2="乙",
                mileage_2="200",
                return_date_2="2026-06-07",
                return_time_2="1130",
                patient_summary_2="女一名",
                consumables_2="桃-口罩(片)=2",
            ),
        )
        task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]
        self.store.update_site_result(
            task_id,
            app_module.SiteAutomationResult(
                "vehicle_mileage",
                "車輛里程",
                "vehicle_mileage_waiting_confirmation",
                "92 儲存回應不明",
            ),
            vehicle_key="新坡92",
            vehicle_label="第一車 新坡92",
        )
        self.store.update_site_result(
            task_id,
            app_module.SiteAutomationResult(
                "vehicle_mileage",
                "車輛里程",
                "vehicle_mileage_failed",
                "93 未儲存",
            ),
            vehicle_key="新坡93",
            vehicle_label="第二車 新坡93",
        )

        detail = self.client.get(
            f"/tasks/{task_id}",
            base_url="http://100.114.126.58:8080",
        ).get_data(as_text=True)
        mileage_card = html.unescape(detail[detail.index("<h3>里程</h3>") : detail.index("<h3>耗材</h3>")])

        self.assertIn('name="vehicle_key" value="新坡92"', mileage_card)
        self.assertNotIn('name="vehicle_key" value="新坡93"', mileage_card)
        token = app_module.site_manual_complete_token(task_id, "vehicle_mileage", "新坡92")
        response = self.client.post(
            f"/tasks/{task_id}/sites/vehicle_mileage/complete",
            data={"vehicle_key": "新坡92", "confirmation_token": token},
            base_url="http://100.114.126.58:8080",
            follow_redirects=False,
        )
        site = self.store.get(task_id)["site_statuses"]["vehicle_mileage"]

        self.assertEqual(response.status_code, 302)
        self.assertEqual(site["status"], "vehicle_mileage_failed")
        self.assertEqual(site["vehicle_results"]["新坡92"]["status"], "completed_by_user")
        self.assertEqual(site["vehicle_results"]["新坡93"]["status"], "vehicle_mileage_failed")

    def test_single_site_buttons_show_for_failed_and_unfinished_sites(self):
        create_response = self.client.post("/tasks", data=self.valid_task_data())
        task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]
        self.store.update_site_result(
            task_id,
            app_module.SiteAutomationResult(
                "consumables",
                "\u4e00\u7ad9\u901a\u8017\u6750",
                "consumables_failed",
                "missing consumables save button",
            ),
        )

        response = self.client.get(f"/tasks/{task_id}")
        body = html.unescape(response.data.decode("utf-8"))

        self.assertEqual(body.count("<button class=\"secondary\" type=\"submit\">\u55ae\u7368\u767b\u6253</button>"), 2)
        self.assertIn(f"/tasks/{task_id}/sites/consumables/run", body)
        self.assertIn(f"/tasks/{task_id}/sites/disinfection/run", body)
        consumables_card = body[body.index("<h3>\u8017\u6750</h3>") : body.index("<h3>\u6d88\u6bd2</h3>")]
        self.assertLess(consumables_card.index("\u55ae\u7368\u767b\u6253"), consumables_card.index("\u5931\u6557"))
        self.assertNotIn("\u932f\u8aa4\u6307\u5f15", body)
        task_section = body[body.index('aria-label="\u4efb\u52d9\u5167\u5bb9"') : body.index('aria-label="\u56db\u7ad9\u968e\u6bb5\u6aa2\u67e5"')]
        self.assertNotIn("\u672a\u5b8c\u6210\u9ede", task_section)
        self.assertNotIn("\u586b\u5beb\u8017\u6750\u54c1\u9805", task_section)
        self.assertNotIn("\u9801\u9762\u6309\u9215\u6216\u6b04\u4f4d\u8207\u7a0b\u5f0f\u9810\u671f\u4e0d\u540c", task_section)
        self.assertIn("\u8017\u6750\uff1a\u5931\u6557", body)
        self.assertNotIn("\u6d88\u6bd2\uff1a\u672a\u63a5\u7e8c", body)
        self.assertNotIn("\u4e94\u7ad9\u6d41\u7a0b\u5df2\u505c\u6b62", body)

    def test_ppe_readings_are_visible_on_the_failed_vehicle_only(self):
        response = self.client.post("/tasks", data=self.valid_task_data())
        task_id = response.headers["Location"].rstrip("/").split("/")[-1]
        warning = ("PPE 里程倒退 890 公里（紀錄 42）。"
                   "2026/10/24 09:05 結束 8744 公里，2026/10/24 09:55 結束 7854 公里。")
        detail = "登入帳號：里程=測試。車輛里程操作失敗：Message: " + warning + "測試備註不可出現在提示"
        def change(status):
            self.store.update_site_result(task_id, app_module.SiteAutomationResult(
                "vehicle_mileage", "車輛里程", status, detail))
            page = self.client.get(f"/tasks/{task_id}").get_data(as_text=True)
            return page.split('aria-label="任務內容"')[1].split('aria-label="四站階段檢查"')[0]

        section = change("vehicle_mileage_failed")
        self.assertIn('aria-label="PPE 里程核對"', section)
        for part in warning.replace("，", "。").split("。")[:-1]:
            self.assertIn(part, section)
        self.assertIn("已停止寫入", section)
        self.assertIn("儀表里程", section)
        self.assertNotIn("測試備註不可出現在提示", section)
        self.assertNotIn('aria-label="PPE 里程核對"', change("vehicle_mileage_saved"))

    def test_only_the_affected_car_has_a_mileage_notice_when_fuel_also_failed(self):
        data = self.valid_task_data(two_vehicle="1", vehicle_2="新坡92", driver_2=self.valid_task_data()["driver"],
                                    return_date_2="2026-06-07", return_time_2="1125", mileage_2="23456",
                                    patient_summary_2="無", consumables_2=self.valid_task_data()["consumables"],
                                    fuel_record="1", fuel_time="1154", fuel_quantity="20", fuel_unit_price="30")
        response = self.client.post("/tasks", data=data)
        task_id = response.headers["Location"].rstrip("/").split("/")[-1]
        detail = ("PPE 里程未銜接 16 公里（紀錄 45）。"
                  "2026/06/07 09:05 結束 23424 公里，2026/06/07 09:55 開始 23440 公里。")
        for vehicle, status in (("新坡91", "vehicle_mileage_saved"), ("新坡92", "vehicle_mileage_failed")):
            self.store.update_vehicle_site_result(task_id, "vehicle_mileage", vehicle, status, detail)
        for key in ("vehicle_mileage", "fuel_record"):
            self.store.update_site_result(task_id, app_module.SiteAutomationResult(key, key, key + "_failed", detail))
        page = self.client.get(f"/tasks/{task_id}").get_data(as_text=True)
        self.assertIn("新坡92 · 請核對 PPE 里程", page)
        self.assertNotIn("新坡91 · 請核對 PPE 里程", page)
        self.assertEqual(1, page.count('aria-label="PPE 里程核對"'))

    def test_task_detail_shows_failure_stage_reason_and_next_action(self):
        create_response = self.client.post("/tasks", data=self.valid_task_data())
        task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]
        self.store.update_site_result(
            task_id,
            app_module.SiteAutomationResult(
                "vehicle_mileage",
                "車輛里程",
                "vehicle_mileage_failed",
                "vehicle not found: 新坡91",
            ),
        )

        self.client.post(f"/tasks/{task_id}/confirm-case-closed")
        response = self.client.get(f"/tasks/{task_id}")
        body = html.unescape(response.data.decode("utf-8"))

        self.assertLess(body.index("四站登打啟動"), body.index("<h2>任務內容</h2>"))
        task_section = body[body.index('aria-label="任務內容"') : body.index('aria-label="四站階段檢查"')]
        self.assertNotIn("未完成點", task_section)
        self.assertNotIn("原因", task_section)
        self.assertNotIn("下一步", task_section)
        stage_section = body[body.index('aria-label="四站階段檢查"') :]
        self.assertIn("失敗點", stage_section)
        self.assertIn("未完成", stage_section)

    def test_task_detail_refreshes_when_later_site_runs_after_failure(self):
        create_response = self.client.post("/tasks", data=self.valid_task_data())
        task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]
        self.store.update_site_result(
            task_id,
            app_module.SiteAutomationResult("duty_work_log", "消防勤務工作紀錄", "duty_work_log_failed", "login failed"),
        )
        self.store.update_site_result(
            task_id,
            app_module.SiteAutomationResult("vehicle_mileage", "車輛里程", "vehicle_mileage_running", "running"),
        )

        detail_response = self.client.get(f"/tasks/{task_id}")
        detail_body = html.unescape(detail_response.data.decode("utf-8"))
        app_response = self.client.get("/app")
        app_body = html.unescape(app_response.data.decode("utf-8"))

        self.assertIn("window.location.reload()", detail_body)
        self.assertIn("已完成 0/4；目前：里程執行中", app_body)

    def test_task_detail_auto_refreshes_while_running(self):
        create_response = self.client.post("/tasks", data=self.valid_task_data())
        task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]
        self.store.set_overall_status(task_id, "desktop_fast_running", "running")

        response = self.client.get(f"/tasks/{task_id}")
        body = html.unescape(response.data.decode("utf-8"))

        self.assertIn("window.location.reload()", body)
        self.assertIn("1500", body)

    def test_task_detail_auto_refreshes_when_site_status_is_running(self):
        create_response = self.client.post("/tasks", data=self.valid_task_data())
        task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]
        self.store.update_site_result(
            task_id,
            app_module.SiteAutomationResult("vehicle_mileage", "車輛里程", "vehicle_mileage_running", "running"),
        )

        response = self.client.get(f"/tasks/{task_id}")
        body = html.unescape(response.data.decode("utf-8"))

        self.assertIn("window.location.reload()", body)
        self.assertIn(f'action="/tasks/{task_id}/abort"', body)

    def test_abort_running_task_stops_active_status_and_worker_browsers(self):
        create_response = self.client.post("/tasks", data=self.valid_task_data())
        task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]
        self.store.set_overall_status(task_id, "desktop_fast_running", "running")
        self.store.update_site_result(
            task_id,
            app_module.SiteAutomationResult("vehicle_mileage", "車輛里程", "vehicle_mileage_running", "running"),
        )
        set_manual_task_lock(app_module.artifacts_dir, f"desktop_fast:{task_id}")
        lock_path = app_module.artifacts_dir / "manual_task_active.lock"

        with mock.patch.object(app_module, "cleanup_active_worker_browsers", return_value=2, create=True) as cleanup:
            response = self.client.post(f"/tasks/{task_id}/abort", follow_redirects=False)

        payload = self.store.get(task_id)
        self.assertEqual(response.status_code, 302)
        self.assertFalse(app_module.task_payload_is_active(payload))
        self.assertEqual(payload["overall_status"], "desktop_fast_completed_with_errors")
        self.assertEqual(payload["site_statuses"]["vehicle_mileage"]["status"], "vehicle_mileage_failed")
        self.assertFalse(lock_path.exists())
        cleanup.assert_called_once_with()

    def test_abort_desktop_task_does_not_bind_marker_to_an_old_worker_claim(self):
        create_response = self.client.post("/tasks", data=self.valid_task_data())
        task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]
        self.store.queue_for_worker(task_id)
        claimed = self.store.claim_task_for_worker(task_id, "old-worker")
        claim_id = claimed["worker_queue"]["claim_id"]
        payload = self.store.get(task_id)
        payload["worker_queue"]["status"] = "completed"
        payload["overall_status"] = "desktop_fast_running"
        self.store.save_payload(task_id, payload)
        owner = f"desktop_fast:{task_id}:current-run"
        set_manual_task_lock(app_module.artifacts_dir, owner)

        with mock.patch.object(app_module, "cleanup_active_worker_browsers", return_value=1):
            response = self.client.post(f"/tasks/{task_id}/abort", follow_redirects=False)

        self.assertEqual(response.status_code, 302)
        self.assertTrue(
            task_cancellation_requested(
                app_module.artifacts_dir,
                task_id,
                execution_owner=owner,
            )
        )
        marker = json.loads(
            task_cancellation_marker_path(app_module.artifacts_dir, task_id).read_text(encoding="utf-8")
        )
        self.assertEqual(marker["claim_id"], "")
        self.assertNotEqual(claim_id, "")

    def test_abort_keeps_running_task_and_browser_when_cancellation_marker_cannot_be_written(self):
        create_response = self.client.post("/tasks", data=self.valid_task_data())
        task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]
        self.store.set_overall_status(task_id, "desktop_fast_running", "running")
        self.store.update_site_result(
            task_id,
            app_module.SiteAutomationResult("vehicle_mileage", "車輛里程", "vehicle_mileage_running", "running"),
        )
        owner = f"desktop_fast:{task_id}:current-run"
        set_manual_task_lock(app_module.artifacts_dir, owner)

        with mock.patch.object(
            app_module,
            "request_task_cancellation",
            side_effect=OSError("disk unavailable"),
        ), mock.patch.object(app_module, "cleanup_active_worker_browsers", return_value=1) as cleanup:
            response = self.client.post(f"/tasks/{task_id}/abort", follow_redirects=False)

        payload = self.store.get(task_id)
        self.assertEqual(response.status_code, 503)
        self.assertIn("無法建立中止訊號", response.data.decode("utf-8"))
        self.assertEqual(payload["overall_status"], "desktop_fast_running")
        self.assertEqual(payload["site_statuses"]["vehicle_mileage"]["status"], "vehicle_mileage_running")
        self.assertEqual(manual_task_lock_owner(app_module.artifacts_dir), owner)
        cleanup.assert_not_called()

    def test_abort_commit_keeps_marker_when_desktop_lock_clear_fails(self):
        create_response = self.client.post("/tasks", data=self.valid_task_data())
        task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]
        self.store.set_overall_status(task_id, "desktop_fast_running", "running")
        self.store.update_site_result(
            task_id,
            app_module.SiteAutomationResult("vehicle_mileage", "車輛里程", "vehicle_mileage_running", "running"),
        )
        owner = f"desktop_fast:{task_id}:clear-failure"
        self.assertTrue(set_manual_task_lock(app_module.artifacts_dir, owner))
        lock_path = manual_task_lock_path(app_module.artifacts_dir)
        original_unlink = Path.unlink

        def fail_only_manual_lock(path, *args, **kwargs):
            if Path(path) == lock_path:
                raise PermissionError("manual lock is busy")
            return original_unlink(path, *args, **kwargs)

        try:
            with mock.patch.object(
                Path,
                "unlink",
                autospec=True,
                side_effect=fail_only_manual_lock,
            ), mock.patch.object(app_module, "cleanup_active_worker_browsers", return_value=1) as cleanup:
                response = self.client.post(f"/tasks/{task_id}/abort", follow_redirects=False)

            payload = self.store.get(task_id)
            self.assertEqual(response.status_code, 503)
            self.assertEqual(payload["overall_status"], "desktop_fast_completed_with_errors")
            self.assertEqual(payload["site_statuses"]["vehicle_mileage"]["status"], "vehicle_mileage_failed")
            self.assertTrue(
                task_cancellation_requested(
                    app_module.artifacts_dir,
                    task_id,
                    execution_owner=owner,
                )
            )
            self.assertEqual(manual_task_lock_owner(app_module.artifacts_dir), owner)
            cleanup.assert_called_once()
        finally:
            app_module.clear_task_cancellation(
                app_module.artifacts_dir,
                task_id,
                execution_owner=owner,
            )
            clear_manual_task_lock(app_module.artifacts_dir, owner)

    def test_abort_owner_a_cannot_abort_claim_b_after_same_task_lease_is_replaced(self):
        create_response = self.client.post("/tasks", data=self.valid_task_data())
        task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]
        self.store.queue_for_worker(task_id)
        claimed = self.store.claim_task_for_worker(task_id, "worker-a")
        claim_a = claimed["worker_queue"]["claim_id"]
        payload = self.store.get(task_id)
        payload["overall_status"] = "desktop_fast_running"
        payload["site_statuses"]["vehicle_mileage"]["status"] = "vehicle_mileage_running"
        self.store.save_payload(task_id, payload)
        owner_a = f"worker-manual:{task_id}:1:1"
        set_manual_task_lock(app_module.artifacts_dir, owner_a)
        original_request_cancellation = app_module.request_task_cancellation

        def replace_claim_after_owner_a_marker(*args, **kwargs):
            marker_path = original_request_cancellation(*args, **kwargs)
            current = self.store.get(task_id)
            current["worker_queue"].update(
                {
                    "status": "claimed",
                    "claim_id": "claim-b",
                    "worker_id": "worker-b",
                }
            )
            current["worker"]["claim_id"] = "claim-b"
            current["worker"]["id"] = "worker-b"
            current["overall_status"] = "desktop_fast_running"
            current["site_statuses"]["vehicle_mileage"]["status"] = "vehicle_mileage_running"
            self.store.save_payload(task_id, current)
            return marker_path

        with mock.patch.object(
            app_module,
            "request_task_cancellation",
            side_effect=replace_claim_after_owner_a_marker,
        ), mock.patch.object(app_module, "cleanup_active_worker_browsers", return_value=1) as cleanup:
            response = self.client.post(f"/tasks/{task_id}/abort", follow_redirects=False)

        current = self.store.get(task_id)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(current["worker_queue"]["status"], "claimed")
        self.assertEqual(current["worker_queue"]["claim_id"], "claim-b")
        self.assertEqual(current["overall_status"], "desktop_fast_running")
        self.assertEqual(current["site_statuses"]["vehicle_mileage"]["status"], "vehicle_mileage_running")
        self.assertEqual(manual_task_lock_owner(app_module.artifacts_dir), owner_a)
        self.assertFalse(
            task_cancellation_requested(
                app_module.artifacts_dir,
                task_id,
                execution_owner=owner_a,
                claim_id=claim_a,
            )
        )
        cleanup.assert_not_called()

    def test_abort_queued_generation_a_cannot_abort_requeued_generation_b(self):
        create_response = self.client.post("/tasks", data=self.valid_task_data())
        task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]
        queued_a = self.store.queue_for_worker(task_id)
        queue_a = queued_a["worker_queue"]["queue_id"]
        original_absent_guard = app_module.run_with_manual_task_lock_absent
        queue_b = ""

        def requeue_before_guarded_abort(artifacts_dir, action):
            nonlocal queue_b
            queued_b = self.store.queue_for_worker(task_id)
            queue_b = queued_b["worker_queue"]["queue_id"]
            return original_absent_guard(artifacts_dir, action)

        with mock.patch.object(
            app_module,
            "run_with_manual_task_lock_absent",
            side_effect=requeue_before_guarded_abort,
        ):
            response = self.client.post(f"/tasks/{task_id}/abort", follow_redirects=False)

        current = self.store.get(task_id)
        self.assertEqual(response.status_code, 409)
        self.assertTrue(queue_a)
        self.assertTrue(queue_b)
        self.assertNotEqual(queue_a, queue_b)
        self.assertEqual(current["worker_queue"]["status"], "queued")
        self.assertEqual(current["worker_queue"]["queue_id"], queue_b)

    def test_abort_returns_conflict_when_manual_owner_changes_between_snapshots(self):
        create_response = self.client.post("/tasks", data=self.valid_task_data())
        task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]
        owner_a = f"desktop_fast:{task_id}:owner-a"
        owner_b = f"desktop_fast:{task_id}:owner-b"
        self.assertTrue(set_manual_task_lock(app_module.artifacts_dir, owner_a))
        payload = self.store.get(task_id)
        payload["overall_status"] = "desktop_fast_running"
        self.store.save_payload(task_id, payload)
        real_snapshot = app_module.manual_task_lock_snapshot
        snapshot_calls = 0

        def replace_owner_on_second_snapshot(artifacts_dir):
            nonlocal snapshot_calls
            snapshot_calls += 1
            if snapshot_calls == 2:
                self.assertTrue(clear_manual_task_lock(artifacts_dir, owner_a))
                self.assertTrue(set_manual_task_lock(artifacts_dir, owner_b))
                current = self.store.get(task_id)
                current["overall_status"] = "desktop_fast_running"
                self.store.save_payload(task_id, current)
            return real_snapshot(artifacts_dir)

        try:
            with mock.patch.object(
                app_module,
                "manual_task_lock_snapshot",
                side_effect=replace_owner_on_second_snapshot,
            ), mock.patch.object(app_module, "cleanup_active_worker_browsers") as cleanup:
                response = self.client.post(f"/tasks/{task_id}/abort", follow_redirects=False)

            self.assertEqual(response.status_code, 409)
            self.assertEqual(self.store.get(task_id)["overall_status"], "desktop_fast_running")
            self.assertEqual(manual_task_lock_owner(app_module.artifacts_dir), owner_b)
            cleanup.assert_not_called()
        finally:
            clear_manual_task_lock(app_module.artifacts_dir, owner_b)

    def test_abort_returns_conflict_when_legacy_owner_is_recreated_with_same_text(self):
        create_response = self.client.post("/tasks", data=self.valid_task_data())
        task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]
        legacy_owner = f"desktop_fast:{task_id}:legacy-fixed-owner"
        self.assertTrue(set_manual_task_lock(app_module.artifacts_dir, legacy_owner))
        payload = self.store.get(task_id)
        payload["overall_status"] = "desktop_fast_running"
        self.store.save_payload(task_id, payload)
        real_snapshot = app_module.manual_task_lock_snapshot
        snapshot_calls = 0

        def recreate_same_owner_on_second_snapshot(artifacts_dir):
            nonlocal snapshot_calls
            snapshot_calls += 1
            if snapshot_calls == 2:
                self.assertTrue(clear_manual_task_lock(artifacts_dir, legacy_owner))
                time.sleep(0.01)
                self.assertTrue(set_manual_task_lock(artifacts_dir, legacy_owner))
                current = self.store.get(task_id)
                current["overall_status"] = "desktop_fast_running"
                self.store.save_payload(task_id, current)
            return real_snapshot(artifacts_dir)

        try:
            with mock.patch.object(
                app_module,
                "manual_task_lock_snapshot",
                side_effect=recreate_same_owner_on_second_snapshot,
            ):
                response = self.client.post(f"/tasks/{task_id}/abort", follow_redirects=False)

            self.assertEqual(response.status_code, 409)
            self.assertEqual(self.store.get(task_id)["overall_status"], "desktop_fast_running")
            self.assertEqual(manual_task_lock_owner(app_module.artifacts_dir), legacy_owner)
        finally:
            clear_manual_task_lock(app_module.artifacts_dir, legacy_owner)

    def test_abort_owner_guard_rejects_same_legacy_owner_recreated_after_snapshots(self):
        create_response = self.client.post("/tasks", data=self.valid_task_data())
        task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]
        legacy_owner = f"desktop_fast:{task_id}:legacy-fixed-owner"
        self.assertTrue(set_manual_task_lock(app_module.artifacts_dir, legacy_owner))
        payload = self.store.get(task_id)
        payload["overall_status"] = "desktop_fast_running"
        self.store.save_payload(task_id, payload)
        original_owner_guard = app_module.run_with_manual_task_lock_owner

        def recreate_before_owner_guard(*args, **kwargs):
            self.assertTrue(clear_manual_task_lock(app_module.artifacts_dir, legacy_owner))
            time.sleep(0.01)
            self.assertTrue(set_manual_task_lock(app_module.artifacts_dir, legacy_owner))
            current = self.store.get(task_id)
            current["overall_status"] = "desktop_fast_running"
            self.store.save_payload(task_id, current)
            return original_owner_guard(*args, **kwargs)

        try:
            with mock.patch.object(
                app_module,
                "run_with_manual_task_lock_owner",
                side_effect=recreate_before_owner_guard,
            ):
                response = self.client.post(f"/tasks/{task_id}/abort", follow_redirects=False)

            self.assertEqual(response.status_code, 409)
            self.assertEqual(self.store.get(task_id)["overall_status"], "desktop_fast_running")
            self.assertEqual(manual_task_lock_owner(app_module.artifacts_dir), legacy_owner)
        finally:
            clear_manual_task_lock(app_module.artifacts_dir, legacy_owner)

    def test_abort_without_owner_cannot_abort_desktop_owner_started_before_mutation(self):
        create_response = self.client.post("/tasks", data=self.valid_task_data())
        task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]
        self.store.queue_for_worker(task_id)
        owner_b = f"desktop_fast:{task_id}:owner-b"
        original_absent_guard = app_module.run_with_manual_task_lock_absent

        def start_owner_b_before_absent_guard(artifacts_dir, action):
            self.assertTrue(set_manual_task_lock(artifacts_dir, owner_b))
            current = self.store.get(task_id)
            current["overall_status"] = "desktop_fast_running"
            self.store.save_payload(task_id, current)
            return original_absent_guard(artifacts_dir, action)

        try:
            with mock.patch.object(
                app_module,
                "run_with_manual_task_lock_absent",
                side_effect=start_owner_b_before_absent_guard,
            ), mock.patch.object(app_module, "cleanup_active_worker_browsers") as cleanup:
                response = self.client.post(f"/tasks/{task_id}/abort", follow_redirects=False)

            current = self.store.get(task_id)
            self.assertEqual(response.status_code, 409)
            self.assertEqual(current["overall_status"], "desktop_fast_running")
            self.assertEqual(current["worker_queue"]["status"], "queued")
            self.assertEqual(manual_task_lock_owner(app_module.artifacts_dir), owner_b)
            cleanup.assert_not_called()
        finally:
            clear_manual_task_lock(app_module.artifacts_dir, owner_b)

    def test_desktop_run_is_abortable_before_background_thread_executes(self):
        create_response = self.client.post("/tasks", data=self.valid_task_data())
        task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]
        real_runner = app_module.DesktopFastRunner(app_module.artifacts_dir, store=self.store)
        app_module.desktop_runner = real_runner
        try:
            with mock.patch.object(
                app_module,
                "effective_task_execution_mode",
                return_value="desktop_fast",
            ), mock.patch(
                "ambulance_bot.desktop_fast_runner.threading.Thread"
            ) as thread_mock, mock.patch.object(
                app_module,
                "cleanup_active_worker_browsers",
                return_value=0,
            ):
                run_response = self.client.post(f"/tasks/{task_id}/run", follow_redirects=False)
                abort_response = self.client.post(f"/tasks/{task_id}/abort", follow_redirects=False)

            payload = self.store.get(task_id)
            self.assertEqual(run_response.status_code, 302)
            self.assertEqual(abort_response.status_code, 302)
            self.assertEqual(thread_mock.call_count, 1)
            self.assertEqual(payload["overall_status"], "desktop_fast_completed_with_errors")
            self.assertFalse(manual_task_lock_active(app_module.artifacts_dir))
        finally:
            with real_runner._lock:
                real_runner._running.clear()
                real_runner._execution_owners.clear()

    def test_abort_inactive_task_does_not_clear_or_kill_another_task_owner(self):
        first_response = self.client.post("/tasks", data=self.valid_task_data())
        inactive_task_id = first_response.headers["Location"].rstrip("/").split("/")[-1]
        other_task_id = "running-task-b"
        owner = f"desktop_fast:{other_task_id}"
        set_manual_task_lock(app_module.artifacts_dir, owner)

        with mock.patch.object(app_module, "cleanup_active_worker_browsers", return_value=3) as cleanup:
            response = self.client.post(f"/tasks/{inactive_task_id}/abort", follow_redirects=False)

        self.assertEqual(response.status_code, 409)
        self.assertEqual(manual_task_lock_owner(app_module.artifacts_dir), owner)
        cleanup.assert_not_called()

    def test_abort_missing_task_does_not_clear_or_kill_current_task_owner(self):
        owner = "desktop_fast:running-task-b"
        set_manual_task_lock(app_module.artifacts_dir, owner)

        with mock.patch.object(app_module, "cleanup_active_worker_browsers", return_value=3) as cleanup:
            response = self.client.post("/tasks/missing-task-a/abort", follow_redirects=False)

        self.assertEqual(response.status_code, 404)
        self.assertEqual(manual_task_lock_owner(app_module.artifacts_dir), owner)
        cleanup.assert_not_called()

    def test_abort_worker_manual_task_signals_exact_owner_and_closes_its_browser(self):
        create_response = self.client.post("/tasks", data=self.valid_task_data())
        task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]
        payload = self.store.get(task_id)
        payload["site_statuses"]["consumables"]["status"] = "manual_captcha_required"
        self.store.save_payload(task_id, payload)
        owner = f"worker-manual:{task_id}:123:456"
        set_manual_task_lock(app_module.artifacts_dir, owner)

        with mock.patch.object(app_module, "cleanup_active_worker_browsers", return_value=1) as cleanup:
            response = self.client.post(f"/tasks/{task_id}/abort", follow_redirects=False)

        self.assertEqual(response.status_code, 302)
        cleanup.assert_called_once_with()
        self.assertEqual(manual_task_lock_owner(app_module.artifacts_dir), owner)
        self.assertTrue(
            task_cancellation_requested(
                app_module.artifacts_dir,
                task_id,
                execution_owner=owner,
            )
        )

    def test_abort_does_not_infer_auto_claim_owner_for_a_different_bound_task(self):
        create_response = self.client.post("/tasks", data=self.valid_task_data())
        task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]
        self.store.queue_for_worker(task_id)
        self.store.claim_task_for_worker(task_id, "worker-a")
        owner = "worker-manual:__auto_claim__:123:456"
        set_manual_task_lock(app_module.artifacts_dir, owner, task_id="different-task-b")

        with mock.patch.object(app_module, "cleanup_active_worker_browsers", return_value=2) as cleanup:
            response = self.client.post(f"/tasks/{task_id}/abort", follow_redirects=False)

        self.assertEqual(response.status_code, 409)
        self.assertEqual(manual_task_lock_owner(app_module.artifacts_dir), owner)
        self.assertEqual(self.store.get(task_id)["worker_queue"]["status"], "claimed")
        cleanup.assert_not_called()

    def test_waiting_site_with_live_worker_claim_is_still_active(self):
        create_response = self.client.post("/tasks", data=self.valid_task_data())
        task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]
        self.store.queue_for_worker(task_id)
        self.store.claim_task_for_worker(task_id, "worker-a")
        payload = self.store.get(task_id)
        payload["site_statuses"]["consumables"]["status"] = "manual_captcha_required"
        self.store.save_payload(task_id, payload)

        refreshed = self.store.get(task_id)
        self.assertEqual(app_module.status_class(app_module.effective_task_status(refreshed)), "waiting")
        self.assertTrue(app_module.task_payload_is_active(refreshed))

    def test_waiting_site_with_matching_manual_lease_is_still_active(self):
        create_response = self.client.post("/tasks", data=self.valid_task_data())
        task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]
        payload = self.store.get(task_id)
        payload["site_statuses"]["consumables"]["status"] = "manual_captcha_required"
        self.store.save_payload(task_id, payload)
        set_manual_task_lock(app_module.artifacts_dir, f"desktop_fast:{task_id}")

        self.assertTrue(app_module.task_payload_is_active(self.store.get(task_id)))

    def test_task_detail_hides_entry_buttons_while_task_is_active(self):
        create_response = self.client.post("/tasks", data=self.valid_task_data())
        task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]
        self.store.update_site_result(
            task_id,
            app_module.SiteAutomationResult("consumables", "一站通耗材", "consumables_running", "running"),
        )

        response = self.client.get(f"/tasks/{task_id}", base_url="http://127.0.0.1:8080")
        body = html.unescape(response.data.decode("utf-8"))

        self.assertIn(f'action="/tasks/{task_id}/abort"', body)
        self.assertNotIn("四站登打啟動", body)
        self.assertNotIn("五站登打啟動", body)
        self.assertNotIn("單獨登打", body)

    def test_localhost_run_does_not_start_new_runner_when_task_is_active(self):
        os.environ["DESKTOP_FAST_MODE"] = "auto"
        create_response = self.client.post("/tasks", data=self.valid_task_data())
        task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]
        self.store.update_site_result(
            task_id,
            app_module.SiteAutomationResult("consumables", "一站通耗材", "consumables_running", "running"),
        )

        response = self.client.post(f"/tasks/{task_id}/run", base_url="http://127.0.0.1:8080", follow_redirects=False)

        self.assertEqual(response.status_code, 302)
        self.assertEqual(app_module.desktop_runner.started, [])

    def test_active_run_does_not_cancel_queued_worker_site_after_another_site_failed(self):
        for run_path in ("/run", "/sites/disinfection/run"):
            with self.subTest(run_path=run_path):
                create_response = self.client.post("/tasks", data=self.valid_task_data())
                task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]
                self.store.update_site_result(
                    task_id,
                    app_module.SiteAutomationResult(
                        "disinfection",
                        "緊急救護消毒",
                        "disinfection_failed",
                        "前次執行失敗",
                    ),
                )
                self.store.queue_for_worker(task_id, run_site_key="consumables")

                response = self.client.post(
                    f"/tasks/{task_id}{run_path}",
                    base_url="http://100.114.126.58:8080",
                    follow_redirects=False,
                )

                self.assertEqual(response.status_code, 302)
                current = self.store.get(task_id)
                self.assertEqual(current["worker_queue"]["status"], "queued")
                self.assertEqual(current["worker_queue"]["run_site_key"], "consumables")
                self.assertEqual(current["overall_status"], "queued_for_worker")

    def test_active_run_does_not_cancel_claimed_worker_site_after_another_site_failed(self):
        for index, run_path in enumerate(("/run", "/sites/disinfection/run")):
            with self.subTest(run_path=run_path):
                create_response = self.client.post(
                    "/tasks",
                    data=self.valid_task_data(case_id=f"case-active-claimed-{index}"),
                )
                task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]
                self.store.update_site_result(
                    task_id,
                    app_module.SiteAutomationResult(
                        "disinfection",
                        "緊急救護消毒",
                        "disinfection_failed",
                        "前次執行失敗",
                    ),
                )
                self.store.queue_for_worker(task_id, run_site_key="consumables")
                self.store.claim_task_for_worker(task_id, "worker-a")

                response = self.client.post(
                    f"/tasks/{task_id}{run_path}",
                    base_url="http://100.114.126.58:8080",
                    follow_redirects=False,
                )

                self.assertEqual(response.status_code, 302)
                current = self.store.get(task_id)
                self.assertEqual(current["worker_queue"]["status"], "claimed")
                self.assertEqual(current["worker_queue"]["run_site_key"], "consumables")
                self.assertEqual(current["overall_status"], "claimed_by_worker")

    def test_localhost_run_expires_stale_running_task_before_starting_new_runner(self):
        os.environ["DESKTOP_FAST_MODE"] = "auto"
        create_response = self.client.post("/tasks", data=self.valid_task_data())
        task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]
        self.store.update_site_result(
            task_id,
            app_module.SiteAutomationResult("consumables", "一站通耗材", "consumables_running", "running"),
        )
        path = self.store.path_for(task_id)
        payload = json.loads(path.read_text(encoding="utf-8"))
        payload["site_statuses"]["consumables"]["updated_at"] = (
            datetime.now() - timedelta(minutes=11)
        ).isoformat(timespec="seconds")
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

        with mock.patch.object(app_module, "cleanup_active_worker_browsers", return_value=1, create=True) as cleanup:
            response = self.client.post(f"/tasks/{task_id}/run", base_url="http://127.0.0.1:8080", follow_redirects=False)

        self.assertEqual(response.status_code, 302)
        self.assertEqual(app_module.desktop_runner.started, [task_id])
        self.assertEqual(self.store.get(task_id)["overall_status"], "desktop_fast_running")
        cleanup.assert_not_called()

    def test_task_detail_does_not_expire_stale_site_while_worker_claim_lease_is_live(self):
        create_response = self.client.post("/tasks", data=self.valid_task_data())
        task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]
        self.store.queue_for_worker(task_id)
        claimed = self.store.claim_task_for_worker(task_id, "worker-a")
        self.store.update_site_result(
            task_id,
            app_module.SiteAutomationResult("consumables", "一站通耗材", "consumables_running", "running"),
        )
        payload = self.store.get(task_id)
        payload["site_statuses"]["consumables"]["updated_at"] = (
            datetime.now() - timedelta(minutes=11)
        ).isoformat(timespec="seconds")
        payload["worker_queue"]["lease_expires_at"] = claimed["worker_queue"]["lease_expires_at"]
        self.store.save_payload(task_id, payload)

        response = self.client.get(
            f"/tasks/{task_id}",
            base_url="http://100.114.126.58:8080",
        )
        refreshed = self.store.get(task_id)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(refreshed["site_statuses"]["consumables"]["status"], "consumables_running")
        self.assertEqual(refreshed["worker_queue"]["status"], "claimed")

    def test_task_detail_does_not_expire_stale_site_while_manual_lock_heartbeat_is_live(self):
        create_response = self.client.post("/tasks", data=self.valid_task_data())
        task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]
        self.store.update_site_result(
            task_id,
            app_module.SiteAutomationResult("consumables", "一站通耗材", "consumables_running", "running"),
        )
        payload = self.store.get(task_id)
        payload["site_statuses"]["consumables"]["updated_at"] = (
            datetime.now() - timedelta(minutes=11)
        ).isoformat(timespec="seconds")
        self.store.save_payload(task_id, payload)
        set_manual_task_lock(app_module.artifacts_dir, f"desktop-fast:{task_id}")

        response = self.client.get(f"/tasks/{task_id}", base_url="http://127.0.0.1:8080")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            self.store.get(task_id)["site_statuses"]["consumables"]["status"],
            "consumables_running",
        )

    def test_localhost_single_site_run_does_not_start_new_runner_when_task_is_active(self):
        os.environ["DESKTOP_FAST_MODE"] = "auto"
        create_response = self.client.post("/tasks", data=self.valid_task_data())
        task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]
        self.store.update_site_result(
            task_id,
            app_module.SiteAutomationResult("consumables", "一站通耗材", "consumables_running", "running"),
        )

        response = self.client.post(
            f"/tasks/{task_id}/sites/disinfection/run",
            base_url="http://127.0.0.1:8080",
            follow_redirects=False,
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(app_module.desktop_runner.started_sites, [])

    def test_localhost_single_site_run_uses_desktop_fast_runner(self):
        os.environ["DESKTOP_FAST_MODE"] = "auto"
        create_response = self.client.post("/tasks", data=self.valid_task_data())
        task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]

        response = self.client.post(
            f"/tasks/{task_id}/sites/disinfection/run",
            base_url="http://127.0.0.1:8080",
            follow_redirects=False,
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(app_module.desktop_runner.started_sites, [(task_id, "disinfection")])
        self.assertEqual(self.store.get(task_id)["overall_status"], "desktop_fast_running")

    def test_remote_single_site_run_queues_the_selected_site_for_public_pc_worker(self):
        os.environ["DESKTOP_FAST_MODE"] = "auto"
        create_response = self.client.post("/tasks", data=self.valid_task_data())
        task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]

        response = self.client.post(
            f"/tasks/{task_id}/sites/disinfection/run",
            base_url="http://100.114.126.58:8080",
            follow_redirects=False,
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(app_module.desktop_runner.started_sites, [])
        queued = self.store.get(task_id)
        self.assertEqual(queued["overall_status"], "queued_for_worker")
        self.assertEqual(queued["worker_queue"]["run_site_key"], "disinfection")

    def test_nas_failed_task_shows_public_pc_retry_controls(self):
        create_response = self.client.post("/tasks", data=self.valid_task_data())
        task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]
        self.store.update_site_result(
            task_id,
            app_module.SiteAutomationResult(
                "disinfection",
                "消毒",
                "disinfection_failed",
                "save button missing",
            ),
        )

        self.client.post(f"/tasks/{task_id}/confirm-case-closed")
        response = self.client.get(
            f"/tasks/{task_id}",
            base_url="http://100.114.126.58:8080",
        )
        body = html.unescape(response.get_data(as_text=True))

        self.assertIn("四站登打啟動", body)
        self.assertIn(f"/tasks/{task_id}/sites/disinfection/run", body)
        self.assertIn("單獨登打", body)

    def test_nas_ems_admin_exposes_failed_site_retry_and_returns_to_admin(self):
        os.environ["DESKTOP_FAST_MODE"] = "auto"
        create_response = self.client.post("/tasks", data=self.valid_task_data())
        task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]
        self.store.update_site_result(
            task_id,
            app_module.SiteAutomationResult(
                "consumables",
                "一站通耗材",
                "consumables_failed",
                "耗材儲存失敗",
            ),
        )
        payload = self.store.get(task_id)
        app_module.upsert_public_pc_report(
            {
                "event_id": "evt-admin-retry",
                "task_id": task_id,
                "title": "NAS 重送測試",
                "task": payload["task"],
                "status": "desktop_fast_completed_with_errors",
                "overall_status": "desktop_fast_completed_with_errors",
                "site_statuses": payload["site_statuses"],
            }
        )

        page = self.client.get("/admin/ems", base_url="http://100.114.126.58:8080")
        body = html.unescape(page.get_data(as_text=True))

        self.assertNotIn(f'href="/tasks/{task_id}"', body)
        self.assertIn(f'action="/tasks/{task_id}/sites/consumables/run"', body)
        self.assertIn('name="return_service" value="ems"', body)
        self.assertIn("重新送出", body)

        response = self.client.post(
            f"/tasks/{task_id}/sites/consumables/run",
            base_url="http://100.114.126.58:8080",
            data={"return_service": "ems"},
            follow_redirects=False,
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["Location"], "/admin/ems")
        self.assertEqual(self.store.get(task_id)["worker_queue"]["run_site_key"], "consumables")

    def test_nas_ems_and_disaster_admin_expose_waiting_confirmation_retry(self):
        os.environ["DESKTOP_FAST_MODE"] = "auto"
        cases = (
            ("ems", "/admin/ems", "ems"),
            ("disaster", "/admin/disaster", "disaster"),
        )
        for service_type, admin_path, return_service in cases:
            with self.subTest(service_type=service_type):
                if service_type == "ems":
                    task_request = app_module.request_from_form(
                        self.valid_task_data(case_id=f"{service_type}-waiting-admin")
                    )
                    site_key = "consumables"
                else:
                    task_request = AmbulanceReturnRequest(
                        task_id=f"{service_type}-waiting-admin",
                        created_at=datetime.now(),
                        raw_text="",
                        service_type="disaster",
                        vehicle="新坡11",
                        driver="司機甲",
                        mileage="100",
                        case_id="disaster-waiting-admin",
                        case_date="2026-08-01",
                        case_time="1200",
                        return_date="2026-08-01",
                        return_time="1300",
                        case_address="桃園市觀音區",
                        case_reason="一般(集合)住宅",
                        summary_type="火災",
                        commander="指揮官甲",
                        action_note="現場處置",
                        recorder_category="轄內A3",
                    )
                    site_key = "vehicle_mileage"
                payload = self.store.create(task_request)
                self.store.update_site_result(
                    task_request.task_id,
                    app_module.SiteAutomationResult(
                        site_key,
                        "待確認站別",
                        f"{site_key}_waiting_confirmation",
                        "已儲存但回應未確認",
                    ),
                )
                payload = self.store.get(task_request.task_id)
                app_module.upsert_public_pc_report(
                    {
                        "event_id": f"evt-{service_type}-waiting-admin-retry",
                        "task_id": task_request.task_id,
                        "title": f"{service_type} 待確認重送測試",
                        "task": payload["task"],
                        "status": "manual_confirmation_required",
                        "overall_status": "manual_confirmation_required",
                        "site_statuses": payload["site_statuses"],
                    }
                )

                page = self.client.get(admin_path, base_url="http://100.114.126.58:8080")
                body = html.unescape(page.get_data(as_text=True))

                self.assertIn(
                    f'action="/tasks/{task_request.task_id}/sites/{site_key}/run"',
                    body,
                )
                self.assertIn(f'name="return_service" value="{return_service}"', body)

                response = self.client.post(
                    f"/tasks/{task_request.task_id}/sites/{site_key}/run",
                    base_url="http://100.114.126.58:8080",
                    data={"return_service": return_service},
                    follow_redirects=False,
                )

                self.assertEqual(response.status_code, 302)
                self.assertEqual(response.headers["Location"], admin_path)
                self.assertEqual(self.store.get(task_request.task_id)["worker_queue"]["run_site_key"], site_key)

    def test_nas_ems_admin_materializes_report_only_task_for_retry(self):
        os.environ["DESKTOP_FAST_MODE"] = "auto"
        create_response = self.client.post("/tasks", data=self.valid_task_data())
        task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]
        self.store.update_site_result(
            task_id,
            app_module.SiteAutomationResult(
                "consumables",
                "一站通耗材",
                "consumables_failed",
                "耗材儲存失敗",
            ),
        )
        payload = self.store.get(task_id)
        app_module.upsert_public_pc_report(
            {
                "event_id": "evt-admin-report-only-retry",
                "task_id": task_id,
                "title": "公務電腦回報重送測試",
                "task": payload["task"],
                "status": "desktop_fast_completed_with_errors",
                "overall_status": "desktop_fast_completed_with_errors",
                "site_statuses": payload["site_statuses"],
            }
        )

        report_only_store = JsonTaskStore(Path(self.tmp.name) / "report-only-tasks")
        app_module.store = report_only_store
        app_module.runner = TaskRunner(Path(self.tmp.name), store=report_only_store)
        app_module.desktop_runner = FakeDesktopRunner(report_only_store)

        page = self.client.get("/admin/ems", base_url="http://100.114.126.58:8080")
        body = html.unescape(page.get_data(as_text=True))

        self.assertNotIn(f'href="/tasks/{task_id}"', body)
        self.assertIn(f'action="/tasks/{task_id}/sites/consumables/run"', body)

        response = self.client.post(
            f"/tasks/{task_id}/sites/consumables/run",
            base_url="http://100.114.126.58:8080",
            data={"return_service": "ems"},
            follow_redirects=False,
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["Location"], "/admin/ems")
        self.assertEqual(report_only_store.get(task_id)["worker_queue"]["run_site_key"], "consumables")

    def prepare_admin_vehicle_candidate_report(self, *, report_only=True):
        os.environ["DESKTOP_FAST_MODE"] = "auto"
        os.environ["WORKER_TOKEN"] = "0123456789abcdef0123456789abcdef"
        response = self.client.post("/tasks", data=self.valid_task_data(vehicle="新坡93"))
        task_id = response.headers["Location"].rstrip("/").split("/")[-1]
        payload = self.store.get(task_id)
        for site_key, site in payload["site_statuses"].items():
            site.update(status=f"{site_key}_saved", detail="前次完成")
        payload["overall_status"] = "desktop_fast_completed_with_errors"
        self.store.save_payload(task_id, payload)
        self.store.update_site_result(
            task_id,
            app_module.SiteAutomationResult(
                "consumables", "一站通耗材", "consumables_vehicle_candidate_available", "同案件只找到另一台出勤車",
                vehicle_candidates=({"vehicle": "新坡95"},), reconciliation_vehicle_key="新坡93",
            ),
        )
        payload = self.store.get(task_id)
        app_module.upsert_public_pc_report({
            "event_id": "evt-admin-vehicle-candidate", "task_id": task_id,
            "title": "待選車輛遠端重試測試", "operator": "原操作人員", "worker_id": "original-worker",
            "task": payload["task"], "site_statuses": payload["site_statuses"],
            "status": payload["overall_status"], "overall_status": payload["overall_status"],
        })
        if report_only:
            app_module.store = JsonTaskStore(Path(self.tmp.name) / "report-only-candidate-tasks")
            app_module.runner = TaskRunner(Path(self.tmp.name), store=app_module.store)
            app_module.desktop_runner = FakeDesktopRunner(app_module.store)
        return task_id, payload

    def test_nas_ems_admin_original_vehicle_choice_materializes_report_and_retries_only_consumables(self):
        task_id, original = self.prepare_admin_vehicle_candidate_report()
        base_url = "http://100.114.126.58:8080"
        action = f"/tasks/{task_id}/sites/consumables/vehicle-candidate"
        run_action = f"/tasks/{task_id}/sites/consumables/run"
        body = html.unescape(self.client.get("/admin/ems", base_url=base_url).get_data(as_text=True))
        self.assertIn(f'action="{action}"', body)
        self.assertIn("保留新坡93重新查找", body)
        self.assertIn("確認使用新坡95", body)
        self.assertNotIn(f'action="{run_action}"', body)
        data = {
            "vehicle_key": "新坡93", "candidate_vehicle": "新坡93",
            "candidate_token": "wrong", "return_service": "ems",
        }
        self.assertEqual(403, self.client.post(action, data=data, base_url=base_url).status_code)
        with self.assertRaises(FileNotFoundError):
            app_module.store.get(task_id)
        data["candidate_token"] = app_module.site_vehicle_candidate_token(task_id, "consumables", "新坡93", "新坡93")
        response = self.client.post(action, data=data, base_url=base_url)
        self.assertEqual(302, response.status_code)
        self.assertEqual("/admin/ems", response.headers["Location"])
        report = app_module.public_pc_report_for_task(task_id)
        self.assertEqual("原操作人員", report["operator"])
        self.assertEqual("original-worker", report["worker_id"])
        target = report["site_statuses"]["consumables"]["vehicle_reconciliation"]["targets"]["新坡93"]
        self.assertEqual("selected", target["state"])
        self.assertEqual("新坡93", target["selected_vehicle"])
        body = html.unescape(self.client.get("/admin/ems", base_url=base_url).get_data(as_text=True))
        self.assertIn("已選擇查找車輛：新坡93", body)
        self.assertIn(f'action="{run_action}"', body)
        self.assertEqual(409, self.client.post(f"/tasks/{task_id}/run", base_url=base_url).status_code)
        self.assertEqual(409, self.client.post(f"/tasks/{task_id}/sites/disinfection/run", base_url=base_url).status_code)
        response = self.client.post(run_action, data={"return_service": "ems"}, base_url=base_url)
        self.assertEqual("/admin/ems", response.headers["Location"])
        queued = app_module.store.get(task_id)
        self.assertEqual("consumables", queued["worker_queue"]["run_site_key"])
        self.assertEqual("新坡93", queued["task"]["vehicle"])
        self.assertEqual(app_module.PUBLIC_PC_REPORT_RETRY_SOURCE, queued["task_source"])
        self.assertEqual(409, self.client.post(action, data=data, base_url=base_url).status_code)
        with self.assertRaises(app_module.TaskActiveError):
            app_module.store.select_site_vehicle_candidate(task_id, "consumables", "新坡93", "新坡95")
        self.assertEqual(queued, app_module.store.get(task_id))
        body = html.unescape(self.client.get("/admin/ems", base_url=base_url).get_data(as_text=True))
        self.assertNotIn(f'action="{run_action}"', body)
        headers = {"X-Worker-Token": os.environ["WORKER_TOKEN"]}
        claimed = self.client.get("/worker/next-task?worker_id=test-worker", headers=headers).get_json()["payload"]
        self.assertEqual("新坡93", claimed["site_statuses"]["consumables"]["vehicle_reconciliation"]["targets"]["新坡93"]["selected_vehicle"])
        response = self.client.post(f"/worker/tasks/{task_id}/status", headers=headers, json={
            "status": "consumables_saved", "detail": "原車案件恢復後儲存成功",
            "site_key": "consumables", "site_name": "一站通耗材", "vehicle_key": "新坡93",
            "worker_id": "test-worker", "claim_id": claimed["worker_queue"]["claim_id"],
        })
        self.assertEqual(200, response.status_code)
        report = app_module.public_pc_report_for_task(task_id)
        self.assertEqual("success", app_module.public_pc_report_result(report))
        for site_key, site in original["site_statuses"].items():
            if site_key != "consumables":
                self.assertEqual(site, report["site_statuses"][site_key])

    def test_nas_ems_admin_candidate_choice_syncs_existing_task_and_waits_for_all_vehicles(self):
        task_id, _ = self.prepare_admin_vehicle_candidate_report(report_only=False)
        self.store.update_site_result(task_id, app_module.SiteAutomationResult(
            "consumables", "一站通耗材", "consumables_vehicle_candidate_available", "第二台車待確認",
            vehicle_candidates=({"vehicle": "新坡96"},), reconciliation_vehicle_key="新坡92",
        ))
        base_url = "http://100.114.126.58:8080"
        action = f"/tasks/{task_id}/sites/consumables/vehicle-candidate"
        run_action = f"/tasks/{task_id}/sites/consumables/run"
        for vehicle_key, candidate_vehicle in (("新坡93", "新坡95"), ("新坡92", "新坡92")):
            response = self.client.post(action, base_url=base_url, data={
                "vehicle_key": vehicle_key, "candidate_vehicle": candidate_vehicle, "return_service": "ems",
                "candidate_token": app_module.site_vehicle_candidate_token(task_id, "consumables", vehicle_key, candidate_vehicle),
            })
            self.assertEqual(302, response.status_code)
            self.assertEqual("/admin/ems", response.headers["Location"])
            body = html.unescape(self.client.get("/admin/ems", base_url=base_url).get_data(as_text=True))
            self.assertIn(f"已選擇查找車輛：{candidate_vehicle}", body)
            if vehicle_key == "新坡93":
                self.assertNotIn(f'action="{run_action}"', body)
                self.assertEqual(409, self.client.post(run_action, base_url=base_url).status_code)
        self.assertIn(f'action="{run_action}"', body)
        self.assertEqual("新坡93", self.store.get(task_id)["task"]["vehicle"])
        self.assertEqual(302, self.client.post(run_action, data={"return_service": "ems"}, base_url=base_url).status_code)
        self.assertEqual("consumables", self.store.get(task_id)["worker_queue"]["run_site_key"])

    def test_retry_site_event_keeps_its_result_when_another_site_failed(self):
        os.environ["DESKTOP_FAST_MODE"] = "auto"
        os.environ["WORKER_TOKEN"] = "test-token"
        worker_headers = {"X-Worker-Token": "test-token"}
        response = self.client.post("/tasks", data=self.valid_task_data(case_id="case-retry-site-status"))
        task_id = response.headers["Location"].rstrip("/").split("/")[-1]
        payload = self.store.get(task_id)
        for site_key, site in payload["site_statuses"].items():
            site.update(status=f"{site_key}_saved", detail="前次完成")
        for site_key in ("consumables", "disinfection"):
            payload["site_statuses"][site_key].update(status=f"{site_key}_failed", detail="前次失敗")
        payload["overall_status"] = "desktop_fast_completed_with_errors"
        payload["task_source"] = app_module.PUBLIC_PC_REPORT_RETRY_SOURCE
        self.store.save_payload(task_id, payload)
        app_module.upsert_public_pc_report({
            "task_id": task_id, "task": payload["task"], "site_statuses": payload["site_statuses"],
            "status": "failed", "overall_status": "desktop_fast_completed_with_errors",
        })
        response = self.client.post(f"/tasks/{task_id}/sites/consumables/run", base_url="http://100.114.126.58:8080")
        self.assertEqual(302, response.status_code)
        claimed = self.client.get("/worker/next-task?worker_id=test-worker", headers=worker_headers).get_json()["payload"]
        for status, detail in (("consumables_running", "填寫耗材品項"),
                               ("consumables_failed", "耗材儲存失敗"),
                               ("consumables_saved", "已填入耗材 6 筆、按下儲存並確認。")):
            with self.subTest(status=status):
                response = self.client.post(f"/worker/tasks/{task_id}/status", headers=worker_headers, json={
                    "status": status, "detail": detail, "site_key": "consumables", "site_name": "一站通耗材",
                    "worker_id": "test-worker", "claim_id": claimed["worker_queue"]["claim_id"],
                    "status_event_id": status,
                })
                self.assertEqual(200, response.status_code)
                report = app_module.public_pc_report_for_task(task_id)
                event = next(e for e in report["events"] if e["event_id"] == "retry-status:" + status)
                self.assertEqual(status, event["status"])
                self.assertEqual("disinfection_failed", report["site_statuses"]["disinfection"]["status"])
                if status == "consumables_saved":
                    self.assertEqual(detail, event["detail"])
                    self.assertEqual("failed", app_module.public_pc_report_result(report))

    def test_legacy_retry_event_display_uses_unique_original_site_evidence(self):
        source = {"time": "2026-09-13T06:34:10", "status": "consumables_saved", "detail": "已儲存耗材並回查確認。"}
        event = {"event_id": "retry-status:legacy-success", "time": "2026-09-13T06:34:11",
                 "action": "公務電腦回報一站通耗材", "status": "failed", "failure_sites": {},
                 "detail": "填寫後的儲存動作未完成或未確認成功。"}
        report = {"task_id": "legacy-retry", "events": [event], "site_statuses": {}}
        original = json.dumps(report)
        progress = dict(source, time="2026-09-13T06:34:09", status="consumables_running", detail="回查耗材紀錄")
        payload = {"task_source": app_module.PUBLIC_PC_REPORT_RETRY_SOURCE, "events": [progress, source]}
        with mock.patch.object(self.store, "get", return_value=payload):
            rows = app_module.public_pc_event_rows(report)
            failures = app_module.public_pc_site_failure_history(report, "consumables")
        self.assertEqual("consumables_saved", rows[0]["status"])
        self.assertEqual(source["detail"], rows[0]["detail"])
        self.assertEqual([], failures)
        self.assertEqual(original, json.dumps(report))

        for sources, failures in (([], {}), ([source, dict(source, status="consumables_running")], {}),
                                  ([dict(source, time="2026-09-12T06:34:10")], {}),
                                  ([source], {"consumables": {"status": "consumables_failed", "detail": "當次確實失敗"}})):
            with self.subTest(sources=sources, failures=failures), mock.patch.object(self.store, "get", return_value={
                "task_source": app_module.PUBLIC_PC_REPORT_RETRY_SOURCE, "events": sources,
            }):
                candidate = dict(report, events=[dict(event, failure_sites=failures)])
                self.assertEqual("failed", app_module.public_pc_event_rows(candidate)[0]["status"])

        for error in (FileNotFoundError("missing"), OSError("unreadable"), ValueError("invalid JSON")):
            with self.subTest(error=error), mock.patch.object(self.store, "get", side_effect=error):
                self.assertEqual("failed", app_module.public_pc_event_rows(report)[0]["status"])

    def test_nas_ems_admin_retry_preserves_public_pc_origin_and_syncs_completion(self):
        os.environ["DESKTOP_FAST_MODE"] = "auto"
        os.environ["WORKER_TOKEN"] = "test-token"
        worker_headers = {"X-Worker-Token": "test-token"}
        create_response = self.client.post(
            "/tasks",
            data=self.valid_task_data(case_id="case-admin-retry-completion"),
        )
        task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]
        payload = self.store.get(task_id)
        for site in payload["site_statuses"].values():
            site.update(status="completed_by_user", detail="前次已完成")
        payload["site_statuses"]["consumables"].update(
            status="consumables_failed",
            detail="耗材儲存失敗",
        )
        payload["overall_status"] = "desktop_fast_completed_with_errors"
        self.store.save_payload(task_id, payload)
        app_module.upsert_public_pc_report(
            {
                "event_id": "evt-admin-retry-completion",
                "task_id": task_id,
                "title": "公務電腦重送完成測試",
                "task": payload["task"],
                "status": "desktop_fast_completed_with_errors",
                "overall_status": "desktop_fast_completed_with_errors",
                "site_statuses": payload["site_statuses"],
            }
        )

        report_only_store = JsonTaskStore(Path(self.tmp.name) / "report-only-completion-tasks")
        app_module.store = report_only_store
        app_module.runner = TaskRunner(Path(self.tmp.name), store=report_only_store)
        app_module.desktop_runner = FakeDesktopRunner(report_only_store)

        retry_response = self.client.post(
            f"/tasks/{task_id}/sites/consumables/run",
            base_url="http://100.114.126.58:8080",
            data={"return_service": "ems"},
            follow_redirects=False,
        )
        self.assertEqual(retry_response.status_code, 302)
        self.assertEqual(retry_response.headers["Location"], "/admin/ems")

        next_response = self.client.get(
            "/worker/next-task?worker_id=test-worker",
            headers=worker_headers,
        )
        self.assertEqual(next_response.status_code, 200)
        claimed = next_response.get_json()["payload"]
        status_response = self.client.post(
            f"/worker/tasks/{task_id}/status",
            headers=worker_headers,
            json={
                "status": "consumables_saved",
                "detail": "重新送出後儲存成功",
                "site_key": "consumables",
                "site_name": "一站通耗材",
                "worker_id": "test-worker",
                "claim_id": claimed["worker_queue"]["claim_id"],
            },
        )
        self.assertEqual(status_response.status_code, 200)

        report = app_module.public_pc_report_for_task(task_id)
        recent_body = html.unescape(
            self.client.get("/app", base_url="http://100.114.126.58:8080").get_data(as_text=True)
        )
        success_body = html.unescape(
            self.client.get("/admin/ems?result=success", base_url="http://100.114.126.58:8080").get_data(as_text=True)
        )
        failed_body = html.unescape(
            self.client.get("/admin/ems?result=failed", base_url="http://100.114.126.58:8080").get_data(as_text=True)
        )

        with self.subTest("recent task retains public PC origin"):
            self.assertIn("公務電腦建立", recent_body)
            self.assertNotIn("NAS建立", recent_body)
        with self.subTest("admin result follows the completed retry"):
            self.assertIsNotNone(report)
            self.assertEqual("success", app_module.public_pc_report_result(report))
            self.assertIn("公務電腦重送完成測試", success_body)
            self.assertNotIn("公務電腦重送完成測試", failed_body)

    def test_local_public_pc_task_detail_syncs_newer_nas_completion(self):
        os.environ["PUBLIC_PC_REPORT_ENABLED"] = "true"
        os.environ["WORKER_SERVER_URL"] = "http://nas.example:8080"
        os.environ["WORKER_TOKEN"] = "test-token"
        create_response = self.client.post(
            "/tasks",
            data=self.valid_task_data(case_id="case-local-task-sync"),
        )
        task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]
        local_payload = self.store.get(task_id)
        for site_key in ("vehicle_mileage", "consumables", "disinfection"):
            local_payload["site_statuses"][site_key].update(
                status=f"{site_key}_saved",
                detail="前次已完成",
            )
        local_payload["site_statuses"]["duty_work_log"].update(
            status="duty_work_log_failed",
            detail="前次工作紀錄登打失敗",
        )
        local_payload["site_statuses"]["vehicle_mileage"]["vehicle_results"] = {
            "vehicle-1": {"status": "vehicle_mileage_saved", "detail": "本機車輛明細"}
        }
        local_payload["site_attempts"]["duty_work_log"] = [{"attempt_id": "local-attempt"}]
        local_payload["overall_status"] = "desktop_fast_completed_with_errors"
        self.store.save_payload(task_id, local_payload)

        nas_payload = json.loads(json.dumps(local_payload, ensure_ascii=False))
        nas_payload["site_statuses"]["vehicle_mileage"].pop("vehicle_results", None)
        nas_payload["site_attempts"]["duty_work_log"] = [{"attempt_id": "nas-attempt"}]
        nas_payload["site_statuses"]["duty_work_log"].update(
            status="duty_work_log_saved",
            detail="NAS 重送後已完成",
        )
        nas_payload["overall_status"] = "desktop_fast_completed"
        nas_payload["updated_at"] = "2099-01-01T00:00:00"

        class FakeResponse:
            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc_value, traceback):
                return False

            def read(self):
                return json.dumps({"ok": True, "payload": nas_payload}).encode("utf-8")

        with mock.patch.object(app_module._NAS_API_OPENER, "open", return_value=FakeResponse()):
            response = self.client.get(
                f"/tasks/{task_id}",
                base_url="http://127.0.0.1:8090",
            )

        body = html.unescape(response.get_data(as_text=True))
        self.assertEqual(response.status_code, 200)
        self.assertIn("✓ 四站登打完成", body)
        self.assertNotIn("已完成 3/4", body)
        self.assertEqual(
            self.store.get(task_id)["site_statuses"]["duty_work_log"]["status"],
            "duty_work_log_saved",
        )
        synced_payload = self.store.get(task_id)
        self.assertIn(
            "vehicle-1",
            synced_payload["site_statuses"]["vehicle_mileage"]["vehicle_results"],
        )
        self.assertEqual(
            [item["attempt_id"] for item in synced_payload["site_attempts"]["duty_work_log"]],
            ["local-attempt", "nas-attempt"],
        )

    def test_nas_ems_admin_reconciles_completed_legacy_materialized_retry(self):
        os.environ["DESKTOP_FAST_MODE"] = "auto"
        create_response = self.client.post(
            "/tasks",
            data=self.valid_task_data(case_id="case-admin-legacy-retry"),
        )
        task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]
        payload = self.store.get(task_id)
        for site in payload["site_statuses"].values():
            site.update(status="completed_by_user", detail="前次已完成")
        payload["site_statuses"]["consumables"].update(
            status="consumables_failed",
            detail="耗材儲存失敗",
        )
        payload["overall_status"] = "desktop_fast_completed_with_errors"
        self.store.save_payload(task_id, payload)
        app_module.upsert_public_pc_report(
            {
                "event_id": "evt-admin-legacy-retry",
                "task_id": task_id,
                "title": "舊版公務電腦重送完成測試",
                "task": payload["task"],
                "status": "desktop_fast_completed_with_errors",
                "overall_status": "desktop_fast_completed_with_errors",
                "site_statuses": payload["site_statuses"],
            }
        )

        report_only_store = JsonTaskStore(Path(self.tmp.name) / "legacy-report-only-tasks")
        app_module.store = report_only_store
        app_module.runner = TaskRunner(Path(self.tmp.name), store=report_only_store)
        app_module.desktop_runner = FakeDesktopRunner(report_only_store)
        retry_response = self.client.post(
            f"/tasks/{task_id}/sites/consumables/run",
            base_url="http://100.114.126.58:8080",
            data={"return_service": "ems"},
            follow_redirects=False,
        )
        self.assertEqual(retry_response.status_code, 302)

        legacy_payload = report_only_store.get(task_id)
        legacy_payload.pop("task_source", None)
        legacy_payload["site_statuses"]["consumables"].update(
            status="consumables_saved",
            detail="舊版重送後儲存成功",
        )
        legacy_payload["overall_status"] = "desktop_fast_completed"
        report_only_store.save_payload(task_id, legacy_payload)

        response = self.client.get(
            "/admin/ems?result=success",
            base_url="http://100.114.126.58:8080",
        )
        body = html.unescape(response.get_data(as_text=True))
        report = app_module.public_pc_report_for_task(task_id)

        self.assertTrue(app_module.public_pc_report_retry_task(report_only_store.get(task_id)))
        self.assertIsNotNone(report)
        self.assertEqual("success", app_module.public_pc_report_result(report))
        self.assertIn("舊版公務電腦重送完成測試", body)

    def test_task_detail_shows_chinese_statuses_without_raw_statuses(self):
        create_response = self.client.post("/tasks", data=self.valid_task_data())
        task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]
        self.store.update_site_result(
            task_id,
            app_module.SiteAutomationResult(
                "vehicle_mileage",
                "車輛里程",
                "local_pc_ready",
                "已建立本機電腦操作任務",
            ),
        )

        self.client.post(f"/tasks/{task_id}/confirm-case-closed")
        response = self.client.get(f"/tasks/{task_id}")
        body = html.unescape(response.data.decode("utf-8"))

        self.assertIn("待確認", body)
        self.assertNotIn("local_pc_ready", body)
        self.assertNotIn("https://ppe.tyfd.gov.tw", body)
        task_section = body.split('aria-label="任務內容"', 1)[1]
        task_section_head = task_section.split('<div class="task-grid">', 1)[0]
        self.assertLess(task_section_head.index("四站登打啟動"), task_section_head.index("<h2>任務內容</h2>"))
        self.assertIn("任務內容", task_section_head)
        self.assertNotIn("待確認", task_section_head)

    def test_task_detail_header_hides_meta_and_keeps_run_button_in_content(self):
        create_response = self.client.post(
            "/tasks",
            data=self.valid_task_data(
                vehicle="\u65b0\u576192",
                driver="\u5305\u83ef\u5148",
                mileage="200",
                case_time="1633",
                case_date="2026-06-06",
                return_time="1700",
                return_date="2026-06-06",
            ),
        )
        task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]

        self.client.post(f"/tasks/{task_id}/confirm-case-closed")
        response = self.client.get(f"/tasks/{task_id}")
        body = html.unescape(response.data.decode("utf-8"))
        header = body.split('aria-label="任務內容"', 1)[0]

        self.assertIn('class="page-chrome page-head" data-page-accent="ems"', header)
        self.assertIn('<p class="page-chrome__eyebrow">任務明細</p>', header)
        self.assertIn("返回首頁", header)
        self.assertNotIn("回到上一頁", header)
        self.assertIn(".page-head { align-items: stretch; flex-direction: column; }", body)
        self.assertIn(".head-actions .button { width: 100%; }", body)
        self.assertNotIn("06/06 1633", header)
        self.assertNotIn("\u65b0\u576192 / \u5305\u83ef\u5148", header)
        self.assertNotIn("\u9001\u5230\u516c\u52d9\u96fb\u8166", header)
        self.assertLess(body.index("\u56db\u7ad9\u767b\u6253\u555f\u52d5"), body.index("\u8fd4\u56de\u7de8\u8f2f"))

    def test_ems_task_detail_requires_case_closed_confirmation_before_showing_run_button(self):
        create_response = self.client.post("/tasks", data=self.valid_task_data())
        task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]

        before_confirmation = html.unescape(self.client.get(f"/tasks/{task_id}").data.decode("utf-8"))

        self.assertIn("是否已結案?", before_confirmation)
        self.assertIn(f'action="/tasks/{task_id}/confirm-case-closed"', before_confirmation)
        self.assertNotIn("四站登打啟動", before_confirmation)

        response = self.client.post(f"/tasks/{task_id}/confirm-case-closed", follow_redirects=True)
        after_confirmation = html.unescape(response.data.decode("utf-8"))

        self.assertEqual(200, response.status_code)
        self.assertNotIn("是否已結案?", after_confirmation)
        self.assertIn("四站登打啟動", after_confirmation)
        self.assertTrue(self.store.get(task_id)["ems_case_closed_confirmed"])

    def test_ems_task_detail_labels_missing_consumables_and_disinfection_cases(self):
        create_response = self.client.post("/tasks", data=self.valid_task_data())
        task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]
        self.store.update_site_result(
            task_id,
            app_module.SiteAutomationResult(
                "consumables",
                "耗材",
                "consumables_failed",
                "耗材列表找不到符合案件的內容列",
            ),
        )
        self.store.update_site_result(
            task_id,
            app_module.SiteAutomationResult(
                "disinfection",
                "消毒",
                "disinfection_failed",
                "missing disinfection detail: query returned no data",
            ),
        )

        body = html.unescape(self.client.get(f"/tasks/{task_id}").data.decode("utf-8"))

        self.assertEqual(2, body.count("找不到案件"))
        self.assertNotIn('<span class="status failed">失敗</span>', body)

    def test_completed_task_hides_all_run_buttons_and_shows_four_site_completion(self):
        create_response = self.client.post("/tasks", data=self.valid_task_data())
        task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]
        for site_key, name in (
            ("duty_work_log", "工作"),
            ("vehicle_mileage", "里程"),
            ("consumables", "耗材"),
            ("disinfection", "消毒"),
        ):
            self.store.update_site_result(
                task_id,
                app_module.SiteAutomationResult(
                    site_key,
                    name,
                    f"{site_key}_saved",
                    "saved",
                ),
            )

        body = html.unescape(
            self.client.get(f"/tasks/{task_id}").get_data(as_text=True)
        )

        self.assertIn("✓ 四站登打完成", body)
        self.assertNotIn("四站登打啟動", body)
        self.assertNotIn("單獨登打", body)
        self.assertIn("返回編輯", body)

    def test_completed_task_edit_shows_changed_field_site_and_vehicle(self):
        original = self.valid_task_data(
            two_vehicle="1",
            vehicle_2="新坡93",
            driver_2="陳小華",
            mileage_2="200",
            return_time_2="1120",
            patient_summary_2="女一名",
            consumables_2="手套=2",
        )
        create_response = self.client.post("/tasks", data=original)
        task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]
        payload = self.store.get(task_id)
        for site_key in (
            "duty_work_log",
            "vehicle_mileage",
            "consumables",
            "disinfection",
        ):
            payload["site_statuses"][site_key]["status"] = f"{site_key}_saved"
        payload["site_statuses"]["vehicle_mileage"]["vehicle_results"] = {
            "新坡91": {
                "status": "vehicle_mileage_saved",
                "detail": "first",
            },
            "新坡93": {
                "status": "vehicle_mileage_saved",
                "detail": "second",
            },
        }
        payload["overall_status"] = "desktop_fast_completed"
        self.store.save_payload(task_id, payload)

        update_data = {
            **original,
            "mileage_2": "220",
        }
        self.client.post(f"/tasks/{task_id}/edit", data=update_data)
        self.client.post(f"/tasks/{task_id}/confirm-case-closed")
        body = html.unescape(
            self.client.get(f"/tasks/{task_id}").get_data(as_text=True)
        )

        self.assertIn("任務資料已修改", body)
        self.assertIn("已修改：第 2 車里程", body)
        self.assertIn("需重新登打：里程（只重登第 2 車）", body)
        self.assertIn("更新里程", body)
        self.assertIn("剩餘一站登打啟動", body)
        self.assertEqual(
            list(
                self.store.get(task_id)["site_statuses"]["vehicle_mileage"][
                    "vehicle_results"
                ]
            ),
            ["新坡91"],
        )

    def test_recent_task_uses_four_site_completion_label(self):
        create_response = self.client.post("/tasks", data=self.valid_task_data())
        task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]
        payload = self.store.get(task_id)
        for site_key in (
            "duty_work_log",
            "vehicle_mileage",
            "consumables",
            "disinfection",
        ):
            payload["site_statuses"][site_key]["status"] = f"{site_key}_saved"
        payload["overall_status"] = "site_run_completed"
        self.store.save_payload(task_id, payload)

        body = html.unescape(self.client.get("/app").get_data(as_text=True))

        self.assertIn("四站登打完成", body)
        self.assertIn('class="status complete">完成</span>', body)

    def test_task_edit_updates_existing_task_and_marks_changed_saved_sites_for_update(self):
        create_response = self.client.post(
            "/tasks",
            data=self.valid_task_data(mileage="100", consumables="\u53e3\u7f69=2"),
        )
        task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]
        self.store.update_site_result(
            task_id,
            app_module.SiteAutomationResult("vehicle_mileage", "車輛里程", "vehicle_mileage_saved", "done"),
        )

        edit_response = self.client.get(f"/tasks/{task_id}/edit")
        edit_body = html.unescape(edit_response.data.decode("utf-8"))
        self.assertEqual(edit_response.status_code, 200)
        self.assertIn("SinpoSmart - 救護Worker - 編輯狀態", edit_body)
        self.assertNotIn("勤務案件", edit_body)
        self.assertNotIn("救護各項設定", edit_body)
        self.assertNotIn("SinpoSmart - 救災救護Worker 後台", edit_body)
        self.assertIn("儲存修改", edit_body)
        self.assertIn('class="form-actions"', edit_body)
        self.assertIn('value="100"', edit_body)

        update_response = self.client.post(
            f"/tasks/{task_id}/edit",
            data={
                "case_id": "case-test-001",
                "vehicle": "\u65b0\u576191",
                "driver": "\u5305\u83ef\u5148",
                "mileage": "200",
                "case_date": "2026-06-07",
                "case_time": "1024",
                "return_date": "2026-06-07",
                "return_time": "1119",
                "case_address": "\u6843\u5712\u5e02\u89c0\u97f3\u5340\u4e2d\u5c71\u8def1\u865f",
                "case_reason": "\u8eca\u798d",
                "patient_summary": "\u5973\u4e00\u540d",
                "consumables": "\u624b\u5957=1",
            },
            follow_redirects=False,
        )
        payload = self.store.get(task_id)

        self.assertEqual(update_response.status_code, 302)
        self.assertEqual(update_response.headers["Location"], f"/tasks/{task_id}")
        self.assertEqual(payload["task"]["vehicle"], "\u65b0\u576191")
        self.assertEqual(payload["task"]["mileage"], "200")
        self.assertEqual(payload["task"]["consumables"], {"\u624b\u5957": 1})
        self.assertEqual(payload["overall_status"], "task_updated_needs_site_update")
        self.assertEqual(payload["site_statuses"]["vehicle_mileage"]["status"], "vehicle_mileage_needs_update")
        self.assertEqual(payload["site_statuses"]["vehicle_mileage"]["update_context"]["previous_task"]["mileage"], "100")
        self.assertEqual(payload["site_statuses"]["vehicle_mileage"]["update_context"]["current_task"]["mileage"], "200")
        self.assertEqual(payload["site_statuses"]["duty_work_log"]["status"], "not_started")
        self.assertEqual(payload["site_statuses"]["consumables"]["status"], "not_started")

    def test_edit_task_does_not_compare_mileage_with_later_entry(self):
        older_data = self.valid_task_data(
            case_id="mileage-edit-older",
            case_date="2026-08-20",
            case_time="0900",
            return_date="2026-08-20",
            return_time="0930",
            mileage="12000",
        )
        older_response = self.client.post("/tasks", data=older_data, follow_redirects=False)
        older_task_id = older_response.headers["Location"].rstrip("/").split("/")[-1]
        newer_response = self.client.post(
            "/tasks",
            data=self.valid_task_data(
                case_id="mileage-edit-newer",
                case_date="2026-08-21",
                case_time="0900",
                return_date="2026-08-21",
                return_time="0930",
                mileage="12100",
            ),
            follow_redirects=False,
        )

        self.assertEqual(302, older_response.status_code)
        self.assertEqual(302, newer_response.status_code)
        edit_body = html.unescape(self.client.get(f"/tasks/{older_task_id}/edit").data.decode("utf-8"))
        update_response = self.client.post(
            f"/tasks/{older_task_id}/edit",
            data=older_data,
            follow_redirects=False,
        )

        self.assertIn("const enforceMileageChangeLimit = false;", edit_body)
        self.assertEqual(302, update_response.status_code)
        self.assertEqual(f"/tasks/{older_task_id}", update_response.headers["Location"])

    def test_queued_task_can_be_opened_and_submitted_for_edit(self):
        create_response = self.client.post("/tasks", data=self.valid_task_data(mileage="100"))
        task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]
        self.store.queue_for_worker(task_id)
        remote_base = "http://100.114.126.58:8080"

        detail = html.unescape(self.client.get(f"/tasks/{task_id}", base_url=remote_base).data.decode("utf-8"))
        edit_get = self.client.get(f"/tasks/{task_id}/edit", base_url=remote_base)
        edit_post = self.client.post(
            f"/tasks/{task_id}/edit",
            base_url=remote_base,
            data=self.valid_task_data(mileage="999"),
            follow_redirects=False,
        )

        payload = self.store.get(task_id)
        self.assertIn(f'href="/tasks/{task_id}/edit"', detail)
        self.assertEqual(edit_get.status_code, 200)
        self.assertEqual(edit_post.status_code, 302)
        self.assertEqual(payload["task"]["mileage"], "999")
        self.assertEqual(payload["worker_queue"]["status"], "queued")

    def test_claimed_task_cannot_be_opened_or_submitted_for_edit(self):
        create_response = self.client.post("/tasks", data=self.valid_task_data(mileage="100"))
        task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]
        self.store.queue_for_worker(task_id)
        self.assertIsNotNone(self.store.claim_next_for_worker("test-worker"))

        detail = html.unescape(self.client.get(f"/tasks/{task_id}").data.decode("utf-8"))
        edit_get = self.client.get(f"/tasks/{task_id}/edit")
        edit_post = self.client.post(
            f"/tasks/{task_id}/edit",
            data=self.valid_task_data(mileage="999"),
            follow_redirects=False,
        )

        self.assertNotIn(f'href="/tasks/{task_id}/edit"', detail)
        self.assertEqual(edit_get.status_code, 409)
        self.assertEqual(edit_post.status_code, 409)
        self.assertIn("正在執行", edit_get.data.decode("utf-8"))
        self.assertEqual(self.store.get(task_id)["task"]["mileage"], "100")

    def test_task_edit_consumables_only_preserves_other_completed_sites(self):
        create_response = self.client.post(
            "/tasks",
            data=self.valid_task_data(mileage="100", consumables="\u53e3\u7f69=2"),
        )
        task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]
        self.store.update_site_result(
            task_id,
            app_module.SiteAutomationResult("vehicle_mileage", "\u8eca\u8f1b\u91cc\u7a0b", "vehicle_mileage_saved", "done"),
        )
        self.store.update_site_result(
            task_id,
            app_module.SiteAutomationResult("consumables", "\u4e00\u7ad9\u901a\u8017\u6750", "consumables_saved", "done"),
        )

        update_response = self.client.post(
            f"/tasks/{task_id}/edit",
            data=self.valid_task_data(mileage="100", consumables="\u624b\u5957=1"),
            follow_redirects=False,
        )
        payload = self.store.get(task_id)
        detail_response = self.client.get(f"/tasks/{task_id}")
        body = html.unescape(detail_response.data.decode("utf-8"))

        self.assertEqual(update_response.status_code, 302)
        self.assertEqual(payload["task"]["consumables"], {"\u624b\u5957": 1})
        self.assertEqual(payload["overall_status"], "task_updated_needs_site_update")
        self.assertEqual(payload["site_statuses"]["vehicle_mileage"]["status"], "vehicle_mileage_saved")
        self.assertEqual(payload["site_statuses"]["consumables"]["status"], "consumables_needs_update")
        self.assertEqual(payload["pending_edit_impact"]["changed_labels"], ["耗材"])
        self.assertEqual(
            list(payload["pending_edit_impact"]["affected_sites"]),
            ["consumables"],
        )
        self.assertIn("\u66f4\u65b0\u8017\u6750", body)
        self.assertIn("\u9700\u66f4\u65b0", body)

    def test_task_edit_driver_marks_work_and_mileage_for_update(self):
        create_response = self.client.post("/tasks", data=self.valid_task_data())
        task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]
        self.store.update_site_result(
            task_id,
            app_module.SiteAutomationResult("duty_work_log", "\u5de5\u4f5c", "duty_work_log_saved", "done"),
        )
        self.store.update_site_result(
            task_id,
            app_module.SiteAutomationResult("vehicle_mileage", "\u8eca\u8f1b\u91cc\u7a0b", "vehicle_mileage_saved", "done"),
        )

        update_response = self.client.post(
            f"/tasks/{task_id}/edit",
            data=self.valid_task_data(driver="\u5305\u83ef\u5148"),
            follow_redirects=False,
        )
        payload = self.store.get(task_id)
        detail_response = self.client.get(f"/tasks/{task_id}")
        body = html.unescape(detail_response.data.decode("utf-8"))

        self.assertEqual(update_response.status_code, 302)
        self.assertEqual(payload["site_statuses"]["duty_work_log"]["status"], "duty_work_log_needs_update")
        self.assertEqual(payload["site_statuses"]["vehicle_mileage"]["status"], "vehicle_mileage_needs_update")
        self.assertIn("\u66f4\u65b0\u5de5\u4f5c", body)
        self.assertIn("\u66f4\u65b0\u91cc\u7a0b", body)

    def test_task_edit_shared_case_time_and_address_marks_every_dependent_site(self):
        original = self.valid_task_data(
            two_vehicle="1",
            vehicle_2="新坡92",
            driver_2="陳小明",
            return_time_2="1210",
            mileage_2="200",
            patient_summary_2="女一名",
            consumables_2="手套=2",
            case_date="2026-06-07",
            case_time="1024",
            case_address="桃園市觀音區舊址",
        )
        create_response = self.client.post("/tasks", data=original)
        task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]
        for site_key, site_name in (
            ("duty_work_log", "工作"),
            ("vehicle_mileage", "車輛里程"),
            ("consumables", "耗材"),
            ("disinfection", "消毒"),
        ):
            self.store.update_site_result(
                task_id,
                app_module.SiteAutomationResult(site_key, site_name, f"{site_key}_saved", "done"),
            )

        update_response = self.client.post(
            f"/tasks/{task_id}/edit",
            data={
                **original,
                "case_date": "2026-06-08",
                "case_time": "1030",
                "case_address": "桃園市觀音區新址",
                "return_date": "2026-06-08",
                "return_date_2": "2026-06-08",
            },
            follow_redirects=False,
        )
        payload = self.store.get(task_id)

        self.assertEqual(update_response.status_code, 302)
        for site_key in ("duty_work_log", "vehicle_mileage", "consumables", "disinfection"):
            site = payload["site_statuses"][site_key]
            self.assertEqual(site["status"], f"{site_key}_needs_update")
            self.assertEqual(site["update_context"]["previous_task"]["case_time"], "1024")
            self.assertEqual(site["update_context"]["current_task"]["case_time"], "1030")

    def test_two_vehicle_validation_requires_second_vehicle_fields(self):
        task_request = app_module.request_from_form(
            self.valid_task_data(
                two_vehicle="1",
                vehicle_2="",
                driver_2="",
                return_time_2="",
                mileage_2="",
                patient_summary_2="",
                consumables_2="",
            )
        )

        errors = app_module.validate_task_form(task_request)

        self.assertTrue(any("2\u8eca" in error for error in errors))

    def test_fuel_record_validation_requires_time_and_decimal_numbers(self):
        task_request = app_module.request_from_form(
            self.valid_task_data(
                fuel_record="1",
                fuel_date="20260607",
                fuel_time="2460",
                fuel_quantity="abc",
                fuel_unit_price="30.3",
            )
        )

        errors = app_module.validate_task_form(task_request)

        self.assertIn("1\u8eca\u52a0\u6cb9\u6642\u9593\u683c\u5f0f\u9700\u70ba HHmm", errors)
        self.assertIn("1\u8eca\u6cb9\u91cf\u9700\u70ba\u6578\u5b57", errors)

    def test_two_vehicle_validation_rejects_duplicate_vehicle(self):
        task_request = app_module.request_from_form(
            self.valid_task_data(
                two_vehicle="1",
                vehicle="\u65b0\u576191",
                vehicle_2="\u65b0\u576191",
                driver_2="\u738b\u6631\u52db",
                patient_summary_2="\u5973\u4e00\u540d",
                mileage_2="200",
                consumables_2="\u53e3\u7f69=2",
            )
        )

        errors = app_module.validate_task_form(task_request)

        self.assertIn("1\u8eca\u82072\u8eca\u4e0d\u53ef\u9078\u64c7\u540c\u4e00\u53f0\u6551\u8b77\u8eca", errors)

    def test_new_task_page_shows_fuel_record_controls_under_each_mileage(self):
        selected_case = AmbulanceReturnRequest(
            task_id="case-two-fuel",
            created_at=__import__("datetime").datetime.now(),
            raw_text="",
            case_id="case-two-fuel",
            case_date="2026/06/07",
            case_time="1024",
            return_date="2026/06/07",
            return_time="1119",
            case_address="\u6843\u5712\u5e02\u89c0\u97f3\u5340\u4e2d\u5c71\u8def1\u865f",
            vehicle="\u65b0\u576191",
            driver="\u66fe\u5f65\u7db8",
            mileage="12345",
            personnel=["\u66fe\u5f65\u7db8", "\u738b\u6631\u52db", "\u9673\u5c0f\u660e", "\u6797\u5fd7\u5049"],
            personnel_accounts=["tyfd01510", "tyfd01111", "tyfd02222", "tyfd03333"],
        )
        with app_module.app.test_request_context("/app"):
            body = html.unescape(
                app_module.render_task_form_from_request(
                    selected_case,
                    form_action="/tasks",
                    submit_label="建立任務",
                    cancel_url="",
                    recent_tasks=[],
                    case_lookup={"cases": [], "case_count": 0, "debug_artifacts": []},
                    form_errors=[],
                    baseline_consumables_loaded=True,
                    two_vehicle_available=True,
                )
            )

        self.assertIn('name="fuel_record"', body)
        self.assertIn('name="fuel_record_2"', body)
        self.assertLess(body.index('name="mileage"'), body.index('name="fuel_record"'))
        self.assertLess(body.index('name="mileage_2"'), body.index('name="fuel_record_2"'))
        for name in ("vehicle", "vehicle_2"):
            self.assertIn(f'type="button" data-read-mileage="{name}" disabled>讀取目前里程</button>', body)
        self.assertIn('class="mileage-row"', body)
        self.assertIn(".mileage-row { display: grid; grid-template-columns: minmax(0, 1fr) minmax(0, 1fr);", body)
        self.assertIn(".mileage-hint-panel { min-width: 0; }", body)
        self.assertIn(".mileage-hint-spacer { min-height: calc(1.45em + 6px); visibility: hidden; }", body)
        self.assertIn(".mileage-hint { min-height: 46px; margin: 0;", body)
        self.assertIn(".mileage-hint { margin-top: 0; }", body)
        self.assertIn(".fuel-required.is-pending .field-error-mark", body)
        self.assertIn("#task-form input,", body)
        self.assertIn("#task-form select { min-height: 46px;", body)
        self.assertIn('data-numeric="integer"', body)
        self.assertIn('data-numeric="decimal"', body)
        self.assertIn("data-time-hhmm", body)
        self.assertIn('id="client-form-errors"', body)
        self.assertIn("function updateVehicleOptionAvailability()", body)
        self.assertIn("option.disabled = duplicated;", body)
        self.assertIn("option.hidden = duplicated;", body)
        self.assertIn("function normalizeTimeInput(input)", body)
        self.assertIn("function updateFuelRequiredHints()", body)
        self.assertIn("function fuelRecordErrors(prefix, label)", body)
        self.assertIn("function loadedConsumableLabels2()", body)
        self.assertIn('if (baselineConsumablesLoaded) labels.push("基礎三項");', body)
        self.assertIn("const labels = loadedConsumableLabels2();", body)
        self.assertNotIn("alert(`${label}", body)
        self.assertIn('name="fuel_date" inputmode="numeric" autocomplete="off" placeholder="YYYY/MM/DD" maxlength="10" value="2026/06/07"', body)
        self.assertIn('name="fuel_date_2" inputmode="numeric" autocomplete="off" placeholder="YYYY/MM/DD" maxlength="10" value="2026/06/07"', body)
        self.assertIn('value="\u8d85\u7d1a\u67f4\u6cb9"', body)

    def test_mileage_hint_history_preserves_prior_case_despite_later_creation(self):
        for task_id, day, mileage in [("later", "2026/09/07", "10050"), ("earlier", "2026/09/06", "10000")]:
            self.create_saved_mileage_reference(AmbulanceReturnRequest(
                task_id=task_id, created_at=datetime.now(), raw_text="", vehicle="新坡91",
                case_date=day, case_time="0800", mileage=mileage,
            ))
        with app_module.app.test_request_context():
            app_module.g.vehicle_mileage_display_records = {"新坡91": ("10050", datetime(2026, 9, 7, 8))}
            history = app_module.vehicle_mileage_hint_history()["新坡91"]
        self.assertEqual("10050", history[0]["mileage"])
        self.assertEqual({"time": "202609060800", "mileage": "10000"}, history[-1])
        self.assertTrue(all(set(row) == {"time", "mileage"} for row in history))

    def test_last_vehicle_mileages_scans_beyond_recent_ten_tasks(self):
        for index in range(65):
            request = AmbulanceReturnRequest(
                task_id=f"mileage-history-{index:02d}",
                created_at=datetime.now(),
                raw_text="",
                vehicle="91A1" if index == 0 else f"91B{index:02d}",
                mileage=str(10000 + index),
            )
            self.create_saved_mileage_reference(request)

        mileages = app_module.last_vehicle_mileages()

        self.assertEqual(mileages["91A1"], "10000")

    def test_last_vehicle_mileage_ignores_single_site_retry_recency(self):
        older = AmbulanceReturnRequest(
            task_id="mileage-history-old",
            created_at=datetime(2026, 8, 13, 8, 0),
            raw_text="",
            vehicle="新坡91",
            mileage="10000",
            case_date="2026-08-13",
            case_time="0800",
        )
        newer = AmbulanceReturnRequest(
            task_id="mileage-history-new",
            created_at=datetime(2026, 8, 14, 8, 0),
            raw_text="",
            vehicle="新坡91",
            mileage="11000",
            case_date="2026-08-14",
            case_time="0800",
        )
        self.create_saved_mileage_reference(older)
        self.create_saved_mileage_reference(newer)
        app_module.store.update_site_result(
            older.task_id,
            app_module.SiteAutomationResult("vehicle_mileage", "車輛里程", "vehicle_mileage_saved", "單站重登"),
        )

        self.assertEqual(app_module.last_vehicle_mileages()["新坡91"], "11000")

    def test_last_vehicle_mileage_uses_ppe_record_datetime_not_snapshot_fetch_datetime(self):
        request = AmbulanceReturnRequest(
            task_id="mileage-history-after-ppe-record",
            created_at=datetime(2026, 8, 22, 10, 0),
            raw_text="",
            vehicle="新坡91",
            mileage="20000",
            case_date="2026-08-22",
            case_time="1000",
        )
        self.create_saved_mileage_reference(request)
        nas_settings = {
            "ems_vehicles": [{"label": "新坡91", "ppe_name": "KEC-2608"}],
            "disaster_vehicles": [],
            "daily_vehicle_mileage_snapshot": {
                "vehicles": [
                    {
                        "vehicle_key": "KEC-2608",
                        "ppe_name": "KEC-2608",
                        "labels": ["新坡91"],
                        "status": "daily_vehicle_mileage_synced",
                        "mileage": "12345",
                        "record_end_date": "20260821",
                        "record_end_time": "1800",
                        "last_success_at": "2026-08-23T06:03:00",
                        "last_success_business_date": "2026-08-23",
                    }
                ]
            },
        }

        mileages = app_module.last_vehicle_mileages(nas_settings=nas_settings)

        self.assertEqual("20000", mileages["新坡91"])

    def test_worker_daily_vehicle_mileage_snapshot_requires_token_and_preserves_last_success(self):
        os.environ["WORKER_TOKEN"] = "test-token"
        headers = {"X-Worker-Token": "test-token"}
        success = {
            "business_date": "2026-08-22",
            "attempted_at": "2026-08-22T06:03:00",
            "vehicles": [
                {
                    "vehicle_key": "KEC-2608",
                    "ppe_name": "KEC-2608",
                    "labels": ["新坡91"],
                    "status": "daily_vehicle_mileage_synced",
                    "mileage": "12345",
                    "record_end_date": "20260821",
                    "record_end_time": "1800",
                }
            ],
        }
        failure = {
            "business_date": "2026-08-22",
            "attempted_at": "2026-08-22T06:30:00",
            "vehicles": [
                {
                    "vehicle_key": "KEC-2608",
                    "ppe_name": "KEC-2608",
                    "status": "daily_vehicle_mileage_failed",
                    "detail": "PPE 登入失敗",
                }
            ],
        }

        forbidden = self.client.post("/worker/daily-vehicle-mileage", json=success)
        saved = self.client.post("/worker/daily-vehicle-mileage", headers=headers, json=success)
        failed = self.client.post("/worker/daily-vehicle-mileage", headers=headers, json=failure)
        snapshot = self.client.get("/worker/daily-vehicle-mileage", headers=headers)

        self.assertEqual(403, forbidden.status_code)
        self.assertEqual(200, saved.status_code)
        self.assertEqual(200, failed.status_code)
        self.assertEqual(200, snapshot.status_code)
        record = snapshot.get_json()["snapshot"]["vehicles"][0]
        self.assertEqual("daily_vehicle_mileage_failed", record["status"])
        self.assertEqual("12345", record["mileage"])
        self.assertEqual("2026-08-22T06:03:00", record["last_success_at"])

    def test_entry_mileage_query_tracks_only_the_selected_vehicle_and_worker_result(self):
        headers = {"Host": "100.114.126.58:8080"}
        self.client.post("/admin/vehicles", headers=headers, data={"label": "救護測試", "ppe_name": "EMS-123"})
        self.client.post("/admin/disaster-vehicles", headers=headers,
                         data={"label": "救災測試", "ppe_name": "FIRE-456", "recorder_code": "CAM-456"})
        path = "/api/vehicle-mileages/query"
        data = {"service_type": "ems", "vehicle": "救護測試"}
        self.assertEqual(403, self.client.post(path, data=data, headers={**headers, "Sec-Fetch-Site": "cross-site"}).status_code)
        with mock.patch.object(app_module, "task_entry_duty_desk_online", return_value=False):
            self.assertEqual(503, self.client.post(path, data=data, headers=headers).status_code)
        self.assertEqual(400, self.client.post(path, data={**data, "vehicle": "救災測試"}, headers=headers).status_code)
        self.assertFalse(app_module.read_manual_refresh_commands())
        for service, label, key in (("ems", "救護測試", "EMS-123"), ("disaster", "救災測試", "FIRE-456")):
            payload = {"service_type": service, "vehicle": label}
            request_id = self.client.post(path, headers=headers, data=payload).get_json()["request_id"]
            self.assertEqual(request_id, self.client.post(path, headers=headers, data=payload).get_json()["request_id"])
            self.assertEqual(request_id, app_module.manual_refresh_command_for("vehicle_mileage", key)["request_id"])
            query = "/api/vehicle-mileages?request_id=" + request_id
            self.assertEqual({"status": "pending"}, self.client.get(query, headers=headers).get_json())
            app_module.complete_manual_refresh_command(request_id, status="failed", detail="private worker error")
            failure = self.client.get(query, headers=headers).get_json()
            self.assertEqual("failed", failure["status"])
            self.assertNotIn("private worker error", str(failure))
        self.assertEqual(404, self.client.get("/api/vehicle-mileages?request_id=unknown", headers=headers).status_code)

    def test_local_entry_mileage_query_uses_nas_mapping_and_rejects_retained_mileage(self):
        command = {"request_id": "test-query", "kind": "vehicle_mileage", "vehicle_key": "PPE-123",
                   "status": "completed", "completed_at": "2026-12-29T20:00:00"}
        settings = {
            "ems_vehicles": [{"label": "測試車", "ppe_name": "PPE-123"}],
            "manual_refresh_commands": [command],
            "daily_vehicle_mileage_snapshot": {
                "vehicles": [{"vehicle_key": "PPE-123", "ppe_name": "PPE-123", "mileage": "12345",
                              "status": "daily_vehicle_mileage_no_record"}]},
        }
        with mock.patch.object(app_module, "request_is_local_host", return_value=True), \
                mock.patch.object(app_module, "fetch_nas_vehicle_settings", return_value=settings) as fetch, \
                mock.patch.object(app_module, "request_nas_manual_refresh_command",
                                  return_value={"state": "ok", "command": command}) as enqueue:
            submitted = self.client.post("/api/vehicle-mileages/query", data={"service_type": "ems", "vehicle": "測試車"})
            self.assertEqual({"request_id": "test-query"}, submitted.get_json())
            enqueue.assert_called_once_with("vehicle_mileage", vehicle_key="PPE-123")
            url = "/api/vehicle-mileages?request_id=test-query"
            result = self.client.get(url).get_json()
            self.assertEqual("failed", result["status"])
            self.assertNotIn("12345", str(result))
            fetch.return_value = None
            self.assertEqual(503, self.client.get(url).status_code)
        self.assertFalse(app_module.read_manual_refresh_commands())

    def test_manual_vehicle_mileage_query_uses_worker_command_and_refreshes_card_status(self):
        os.environ["WORKER_TOKEN"] = "test-token"
        worker_headers = {"X-Worker-Token": "test-token"}
        nas_headers = {"Host": "100.114.126.58:8080"}
        self.client.post(
            "/admin/vehicles",
            data={"label": "手動查詢救護車", "ppe_name": "MANUAL-001"},
            headers=nas_headers,
        )

        queued = self.client.post(
            "/admin/vehicles/mileage-query",
            data={"ppe_name": "MANUAL-001"},
            headers=nas_headers,
            follow_redirects=False,
        )
        self.assertEqual(303, queued.status_code)
        self.assertEqual("/admin/vehicles", queued.headers["Location"])
        queued_page = self.client.get(queued.headers["Location"], headers=nas_headers)
        forbidden = self.client.get("/worker/manual-refreshes")
        commands_response = self.client.get("/worker/manual-refreshes", headers=worker_headers)
        command = commands_response.get_json()["commands"][0]
        self.client.post(
            "/worker/daily-vehicle-mileage",
            headers=worker_headers,
            json={
                "business_date": "2026-08-22",
                "attempted_at": "2026-08-22T10:03:00",
                "vehicles": [
                    {
                        "vehicle_key": "MANUAL-001",
                        "ppe_name": "MANUAL-001",
                        "labels": ["手動查詢救護車"],
                        "status": "daily_vehicle_mileage_synced",
                        "mileage": "56789",
                        "record_end_date": "20260821",
                        "record_end_time": "1800",
                    }
                ],
            },
        )
        acknowledged = self.client.post(
            f"/worker/manual-refreshes/{command['request_id']}/status",
            headers=worker_headers,
            json={"status": "completed", "detail": "已讀取 PPE 最新里程。"},
        )
        page = self.client.get("/admin/vehicles", headers=nas_headers)
        queued_body = html.unescape(queued_page.data.decode("utf-8"))
        page_body = html.unescape(page.data.decode("utf-8"))

        self.assertEqual(403, forbidden.status_code)
        self.assertEqual(200, commands_response.status_code)
        self.assertEqual("vehicle_mileage", command["kind"])
        self.assertEqual("MANUAL-001", command["vehicle_key"])
        self.assertEqual(200, acknowledged.status_code)
        result = self.client.get("/api/vehicle-mileages?request_id=" + command["request_id"], headers=nas_headers).get_json()
        self.assertEqual("completed", result["status"])
        self.assertEqual("56789", result["mileage"])
        self.assertEqual("56789", result["mileages"]["手動查詢救護車"])
        self.assertIn('action="/admin/vehicles/mileage-query"', queued_body)
        self.assertIn("查詢中…", queued_body)
        self.assertIn('http-equiv="refresh" content="4;url=/admin/vehicles"', queued_body)
        self.assertIn("56789 km", page_body)
        self.assertIn("PPE 同步", page_body)
        self.assertIn("查詢最新里程", page_body)

    def test_manual_disaster_vehicle_mileage_query_queues_rescue_target(self):
        os.environ["WORKER_TOKEN"] = "test-token"
        worker_headers = {"X-Worker-Token": "test-token"}
        nas_headers = {"Host": "100.114.126.58:8080"}
        self.client.post(
            "/admin/disaster-vehicles",
            data={
                "label": "手動查詢救災車",
                "ppe_name": "RESCUE-MANUAL-001",
                "recorder_code": "RESCUE-CAM-001",
            },
            headers=nas_headers,
        )

        queued = self.client.post(
            "/admin/disaster-vehicles/mileage-query",
            data={"ppe_name": "RESCUE-MANUAL-001"},
            headers=nas_headers,
            follow_redirects=False,
        )
        self.assertEqual(303, queued.status_code)
        self.assertEqual("/admin/disaster-vehicles", queued.headers["Location"])
        queued_page = self.client.get(queued.headers["Location"], headers=nas_headers)
        commands_response = self.client.get("/worker/manual-refreshes", headers=worker_headers)
        command = commands_response.get_json()["commands"][0]
        queued_body = html.unescape(queued_page.data.decode("utf-8"))

        self.assertEqual("vehicle_mileage", command["kind"])
        self.assertEqual("RESCUE-MANUAL-001", command["vehicle_key"])
        self.assertIn('action="/admin/disaster-vehicles/mileage-query"', queued_body)
        self.assertIn("查詢中…", queued_body)
        self.assertIn('http-equiv="refresh" content="4;url=/admin/disaster-vehicles"', queued_body)

    def test_manual_civilpower_roster_query_shows_worker_error_next_to_button(self):
        os.environ["WORKER_TOKEN"] = "test-token"
        worker_headers = {"X-Worker-Token": "test-token"}
        nas_headers = {"Host": "100.114.126.58:8080"}

        queued = self.client.post(
            "/admin/civilpower-roster/query",
            headers=nas_headers,
            follow_redirects=False,
        )
        self.assertEqual(303, queued.status_code)
        self.assertEqual("/admin/vehicles", queued.headers["Location"])
        queued_page = self.client.get(queued.headers["Location"], headers=nas_headers)
        commands_response = self.client.get("/worker/manual-refreshes", headers=worker_headers)
        command = commands_response.get_json()["commands"][0]
        acknowledged = self.client.post(
            f"/worker/manual-refreshes/{command['request_id']}/status",
            headers=worker_headers,
            json={"status": "failed", "detail": "民力系統登入失敗"},
        )
        page = self.client.get("/admin/vehicles", headers=nas_headers)
        queued_body = html.unescape(queued_page.data.decode("utf-8"))
        page_body = html.unescape(page.data.decode("utf-8"))

        self.assertEqual("civilpower_roster", command["kind"])
        self.assertEqual(200, acknowledged.status_code)
        self.assertIn('formaction="/admin/civilpower-roster/query"', queued_body)
        self.assertIn("event.submitter", queued_body)
        self.assertIn("button.textContent='查詢中…';", queued_body)
        self.assertIn("查詢中…", queued_body)
        self.assertIn('http-equiv="refresh" content="4;url=/admin/vehicles"', queued_body)
        self.assertIn("查詢義消名冊", page_body)
        self.assertIn("民力系統登入失敗", page_body)

    def test_ems_and_disaster_vehicle_settings_show_shared_daily_mileage_and_forms_use_it(self):
        os.environ["WORKER_TOKEN"] = "test-token"
        worker_headers = {"X-Worker-Token": "test-token"}
        nas_headers = {"Host": "100.114.126.58:8080"}
        self.client.post(
            "/admin/vehicles",
            data={"label": "同步救護車", "ppe_name": "SYNC-001"},
            headers=nas_headers,
        )
        self.client.post(
            "/admin/disaster-vehicles",
            data={"label": "同步救災車", "ppe_name": "SYNC-001", "recorder_code": "CAM-001"},
            headers=nas_headers,
        )
        self.client.post(
            "/worker/daily-vehicle-mileage",
            headers=worker_headers,
            json={
                "business_date": "2026-08-22",
                "attempted_at": "2026-08-22T06:03:00",
                "vehicles": [
                    {
                        "vehicle_key": "SYNC-001",
                        "ppe_name": "SYNC-001",
                        "labels": ["同步救護車", "同步救災車"],
                        "status": "daily_vehicle_mileage_synced",
                        "mileage": "12345",
                        "record_end_date": "20260821",
                        "record_end_time": "1800",
                    }
                ],
            },
        )

        ems_body = html.unescape(self.client.get("/admin/vehicles", headers=nas_headers).data.decode("utf-8"))
        disaster_body = html.unescape(
            self.client.get("/admin/disaster-vehicles", headers=nas_headers).data.decode("utf-8")
        )
        mileages = app_module.last_vehicle_mileages()

        for body in (ems_body, disaster_body):
            self.assertIn("最新里程", body)
            self.assertIn("12345", body)
            self.assertIn("PPE 同步", body)
        self.assertEqual("12345", mileages["同步救護車"])
        self.assertEqual("12345", mileages["同步救災車"])

    def test_task_edit_second_vehicle_fields_mark_saved_sites_for_update(self):
        previous_request = app_module.request_from_form(
            self.valid_task_data(
                two_vehicle="1",
                vehicle_2="\u65b0\u576192",
                driver_2="\u9673\u5c0f\u660e",
                return_time_2="1210",
                mileage_2="200",
                patient_summary_2="\u7121",
                consumables_2="\u624b\u5957=2",
            )
        )
        current_request = app_module.request_from_form(
            self.valid_task_data(
                two_vehicle="1",
                vehicle_2="\u65b0\u576193",
                driver_2="\u9673\u5c0f\u660e",
                return_time_2="1220",
                mileage_2="220",
                patient_summary_2="\u5973\u4e00\u540d",
                consumables_2="\u53e3\u7f69=2",
            )
        )

        changed = app_module.changed_sites_for_task_edit(previous_request.to_dict(), current_request.to_dict())

        self.assertEqual(
            changed,
            {"duty_work_log", "vehicle_mileage", "consumables", "disinfection"},
        )

    def test_task_edit_refusal_summary_marks_work_site_for_update(self):
        previous_request = app_module.request_from_form(
            self.valid_task_data(refusal_summary="無")
        )
        current_request = app_module.request_from_form(
            self.valid_task_data(refusal_summary="女1名拒送")
        )

        changed = app_module.changed_sites_for_task_edit(previous_request.to_dict(), current_request.to_dict())

        self.assertEqual(changed, {"duty_work_log"})

    def test_task_edit_second_vehicle_identity_marks_consumables_for_update(self):
        previous_request = app_module.request_from_form(
            self.valid_task_data(
                two_vehicle="1",
                vehicle_2="\u65b0\u576193",
                driver_2="\u9673\u5c0f\u660e",
                consumables_2="\u624b\u5957=2",
            )
        )
        current_request = app_module.request_from_form(
            self.valid_task_data(
                two_vehicle="1",
                vehicle_2="\u65b0\u576194",
                driver_2="\u9673\u5c0f\u660e",
                consumables_2="\u624b\u5957=2",
            )
        )

        changed = app_module.changed_sites_for_task_edit(previous_request.to_dict(), current_request.to_dict())

        self.assertIn("consumables", changed)

    def test_task_edit_enabling_second_vehicle_fuel_activates_fuel_update(self):
        original = self.valid_task_data(
            two_vehicle="1",
            vehicle_2="新坡93",
            driver_2="陳小明",
            mileage_2="220",
            return_date_2="2026-06-07",
            return_time_2="1120",
            patient_summary_2="女一名",
            consumables_2="手套=2",
        )
        create_response = self.client.post("/tasks", data=original)
        task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]

        update_response = self.client.post(
            f"/tasks/{task_id}/edit",
            data={
                **original,
                "fuel_record_2": "1",
                "fuel_date_2": "2026-06-07",
                "fuel_time_2": "1125",
                "fuel_quantity_2": "40",
                "fuel_unit_price_2": "30",
            },
            follow_redirects=False,
        )
        payload = self.store.get(task_id)

        self.assertEqual(update_response.status_code, 302)
        self.assertEqual(payload["site_statuses"]["fuel_record"]["status"], "fuel_record_needs_update")
        self.assertTrue(payload["site_statuses"]["fuel_record"]["update_context"]["current_task"]["vehicle_entries"][1]["fuel_record"]["enabled"])

    def test_task_edit_disabling_saved_fuel_keeps_manual_cleanup_visible(self):
        os.environ["WORKER_TOKEN"] = "0123456789abcdef0123456789abcdef"
        original = self.valid_task_data(
            fuel_record="1",
            fuel_date="2026-06-07",
            fuel_time="1125",
            fuel_quantity="40",
            fuel_unit_price="30",
        )
        create_response = self.client.post("/tasks", data=original)
        task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]
        self.store.update_site_result(
            task_id,
            app_module.SiteAutomationResult("fuel_record", "加油", "fuel_record_saved", "done"),
        )

        update_response = self.client.post(
            f"/tasks/{task_id}/edit",
            data=self.valid_task_data(),
            follow_redirects=False,
        )
        payload = self.store.get(task_id)
        body = html.unescape(self.client.get(f"/tasks/{task_id}").data.decode("utf-8"))

        self.assertEqual(update_response.status_code, 302)
        self.assertEqual(payload["site_statuses"]["fuel_record"]["status"], "fuel_record_waiting_confirmation")
        self.assertIn("人工刪除", payload["site_statuses"]["fuel_record"]["detail"])
        self.assertIn("里程+加油", body)
        self.assertIn(f"/tasks/{task_id}/sites/fuel_record/complete", body)

        complete_response = self.client.post(
            f"/tasks/{task_id}/sites/fuel_record/complete",
            data={
                "confirmation_token": app_module.site_manual_complete_token(
                    task_id,
                    "fuel_record",
                )
            },
            follow_redirects=False,
        )

        self.assertEqual(complete_response.status_code, 302)
        self.assertEqual(
            self.store.get(task_id)["site_statuses"]["fuel_record"]["status"],
            "completed_by_user",
        )

    def test_task_detail_combines_mileage_and_fuel_record_when_enabled(self):
        create_response = self.client.post(
            "/tasks",
            data=self.valid_task_data(
                fuel_record="1",
                fuel_time="1720",
                fuel_quantity="42.122",
                fuel_unit_price="30.3",
            ),
        )
        task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]

        response = self.client.get(f"/tasks/{task_id}")
        body = html.unescape(response.data.decode("utf-8"))
        task_section = body[body.index('aria-label="\u4efb\u52d9\u5167\u5bb9"') : body.index('class="stage-panel"')]

        self.assertLess(task_section.index("<h3>\u5de5\u4f5c</h3>"), task_section.index("<h3>\u91cc\u7a0b+\u52a0\u6cb9</h3>"))
        self.assertIn("<h3>\u91cc\u7a0b+\u52a0\u6cb9</h3>", task_section)
        self.assertNotIn("<h3>\u52a0\u6cb9</h3>", task_section)
        self.assertLess(task_section.index("<h3>\u91cc\u7a0b+\u52a0\u6cb9</h3>"), task_section.index("<h3>\u8017\u6750</h3>"))
        self.assertLess(task_section.index("<h3>\u8017\u6750</h3>"), task_section.index("<h3>\u6d88\u6bd2</h3>"))
        work = task_section[task_section.index("<h3>\u5de5\u4f5c</h3>") : task_section.index("<h3>\u91cc\u7a0b+\u52a0\u6cb9</h3>")]
        self.assertLess(work.index("\u5730\u5740"), work.index("\u4e8b\u7531"))
        self.assertLess(work.index("\u4e8b\u7531"), work.index("\u8eca\u8f1b"))
        self.assertLess(work.index("\u8eca\u8f1b"), work.index("\u53f8\u6a5f"))
        self.assertLess(work.index("\u53f8\u6a5f"), work.index("\u9001\u91ab\u4eba\u6578"))
        self.assertLess(work.index("\u9001\u91ab\u4eba\u6578"), work.index("\u62d2\u9001\u4eba\u6578"))
        mileage = task_section[task_section.index("<h3>\u91cc\u7a0b+\u52a0\u6cb9</h3>") : task_section.index("<h3>\u8017\u6750</h3>")]
        self.assertLess(mileage.index(">\u8eca\u8f1b</span>"), mileage.index(">\u51fa\u52d5</span>"))
        self.assertLess(mileage.index(">\u51fa\u52d5</span>"), mileage.index(">\u8fd4\u968a</span>"))
        self.assertLess(mileage.index(">\u8fd4\u968a</span>"), mileage.index(">\u91cc\u7a0b</span>"))
        self.assertLess(mileage.index(">\u91cc\u7a0b</span>"), mileage.index(">\u53f8\u6a5f</span>"))
        self.assertIn(">\u52a0\u6cb9\u6642\u9593</span>", mileage)
        self.assertIn(">\u6cb9\u54c1</span>", mileage)
        self.assertIn(">\u6cb9\u91cf</span>", mileage)
        self.assertIn(">\u55ae\u50f9</span>", mileage)
        self.assertIn("1720", mileage)
        self.assertIn("\u8d85\u7d1a\u67f4\u6cb9", mileage)
        self.assertIn("42.122", mileage)
        self.assertIn("30.3", mileage)

    def test_task_detail_combined_mileage_card_shows_fuel_failure(self):
        create_response = self.client.post(
            "/tasks",
            data=self.valid_task_data(
                fuel_record="1",
                fuel_time="1154",
                fuel_quantity="35.304",
                fuel_unit_price="30.3",
            ),
        )
        task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]
        self.store.update_site_result(
            task_id,
            app_module.SiteAutomationResult("vehicle_mileage", "\u8eca\u8f1b\u91cc\u7a0b", "vehicle_mileage_saved", "saved"),
        )
        self.store.update_site_result(
            task_id,
            app_module.SiteAutomationResult(
                "fuel_record",
                "\u767b\u6253\u52a0\u6cb9\u7d00\u9304",
                "fuel_record_failed",
                "\u52a0\u6cb9\u7d00\u9304\u64cd\u4f5c\u5931\u6557\uff1aMessage: fuel card not found: BGV-2310",
            ),
        )

        response = self.client.get(f"/tasks/{task_id}")
        body = html.unescape(response.data.decode("utf-8"))
        task_section = body[body.index('aria-label="\u4efb\u52d9\u5167\u5bb9"') : body.index('class="stage-panel"')]
        mileage = task_section[task_section.index("<h3>\u91cc\u7a0b+\u52a0\u6cb9</h3>") : task_section.index("<h3>\u8017\u6750</h3>")]

        self.assertIn('<article class="task-card failed">', task_section)
        self.assertIn(f'action="/tasks/{task_id}/sites/fuel_record/run"', mileage)

    def test_task_detail_lists_single_vehicle_consumables_one_per_row(self):
        create_response = self.client.post(
            "/tasks",
            data=self.valid_task_data(
                consumables="\u6843-\u53e3\u7f69(\u7247)=2,\u6843-9\u540b\u624b\u5957-L(\u96d9)=1",
            ),
        )
        task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]

        response = self.client.get(f"/tasks/{task_id}")
        body = html.unescape(response.data.decode("utf-8"))
        task_section = body[body.index('aria-label="\u4efb\u52d9\u5167\u5bb9"') : body.index('class="stage-panel"')]
        consumables = task_section[task_section.index("<h3>\u8017\u6750</h3>") : task_section.index("<h3>\u6d88\u6bd2</h3>")]

        self.assertIn('<span class="value">\u6843-\u53e3\u7f69(\u7247) x2</span>', consumables)
        self.assertIn('<span class="value">\u6843-9\u540b\u624b\u5957-L(\u96d9) x1</span>', consumables)
        self.assertNotIn("\u3001", consumables)

    def test_task_detail_uses_mileage_title_when_fuel_record_not_enabled(self):
        create_response = self.client.post("/tasks", data=self.valid_task_data())
        task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]

        response = self.client.get(f"/tasks/{task_id}")
        body = html.unescape(response.data.decode("utf-8"))
        task_section = body[body.index('aria-label="\u4efb\u52d9\u5167\u5bb9"') : body.index('class="stage-panel"')]

        self.assertIn("<h3>\u91cc\u7a0b</h3>", task_section)
        self.assertNotIn("<h3>\u91cc\u7a0b+\u52a0\u6cb9</h3>", task_section)
        self.assertNotIn("<h3>\u52a0\u6cb9</h3>", task_section)
        self.assertNotIn("\u672a\u52fe\u9078", task_section)

    def test_task_detail_hides_fuel_timeline_when_fuel_record_not_enabled(self):
        create_response = self.client.post("/tasks", data=self.valid_task_data())
        task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]
        self.store.update_site_result(
            task_id,
            app_module.SiteAutomationResult(
                "fuel_record",
                "\u767b\u6253\u52a0\u6cb9\u7d00\u9304",
                "fuel_record_failed",
                "\u52a0\u6cb9\u7d00\u9304\u64cd\u4f5c\u5931\u6557",
            ),
        )

        response = self.client.get(f"/tasks/{task_id}")
        body = html.unescape(response.data.decode("utf-8"))
        timeline = body[body.index('aria-label="\u57f7\u884c\u7d00\u9304"') :]

        self.assertNotIn("\u52a0\u6cb9\uff1a", timeline)

    def test_task_detail_shows_second_vehicle_values(self):
        create_response = self.client.post(
            "/tasks",
            data=self.valid_task_data(
                two_vehicle="1",
                vehicle_2="\u65b0\u576192",
                driver_2="\u738b\u6631\u52db",
                return_date_2="2026-06-07",
                return_time_2="1125",
                mileage_2="23456",
                patient_summary_2="\u7121",
                consumables_2="\u6843-9\u540b\u624b\u5957-L(\u96d9)=1",
            ),
        )
        task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]

        response = self.client.get(f"/tasks/{task_id}")
        body = html.unescape(response.data.decode("utf-8"))

        self.assertIn("\u65b0\u576192", body)
        self.assertIn("\u738b\u6631\u52db", body)
        self.assertIn("23456", body)
        self.assertIn("\u6843-9\u540b\u624b\u5957-L(\u96d9) x1", body)

    def test_task_detail_lists_four_site_stage_checks(self):
        create_response = self.client.post("/tasks", data=self.valid_task_data())
        task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]

        response = self.client.get(f"/tasks/{task_id}")
        body = html.unescape(response.data.decode("utf-8"))

        self.assertIn("四站階段檢查", body)
        self.assertIn("登入勤務系統", body)
        self.assertIn("登入 PPE", body)
        self.assertIn("登入消毒系統", body)
        self.assertIn("登入一站通", body)
        stage_section = body[body.index('aria-label="四站階段檢查"') :]
        self.assertLess(stage_section.index("<h3>工作</h3>"), stage_section.index("<h3>里程</h3>"))
        self.assertLess(stage_section.index("<h3>里程</h3>"), stage_section.index("<h3>耗材</h3>"))
        self.assertNotIn("<h3>加油</h3>", stage_section)
        self.assertLess(stage_section.index("<h3>耗材</h3>"), stage_section.index("<h3>消毒</h3>"))
        self.assertIn("未執行", body)
        self.assertNotIn("未開始", body)
        self.assertNotIn("工作：未執行", body)
        self.assertNotIn("里程：未執行", body)
        self.assertNotIn("消毒：未執行", body)
        self.assertNotIn("耗材：未執行", body)

    def test_task_detail_orders_five_and_six_station_cards_with_explicit_station_labels(self):
        five_station = AmbulanceReturnRequest(
            task_id="five-station-task",
            created_at=datetime(2026, 8, 24, 20, 0),
            raw_text="",
            vehicle="新坡92",
            case_id="2026082410100319592101",
            case_date="2026-08-24",
            case_time="1959",
            return_date="2026-08-24",
            return_time="2010",
            volunteer_assist=True,
            volunteer_assist_member_name="測試義消",
            volunteer_assist_member_title="隊員",
            volunteer_assist_member_unit="新坡分隊",
        )
        six_station = AmbulanceReturnRequest(
            task_id="six-station-task",
            created_at=datetime(2026, 8, 24, 20, 0),
            raw_text="",
            vehicle="新坡92",
            case_id="2026082410100319592101",
            case_date="2026-08-24",
            case_time="1959",
            return_date="2026-08-24",
            return_time="2010",
            volunteer_assist=True,
            volunteer_assist_member_name="測試義消",
            volunteer_assist_member_title="隊員",
            volunteer_assist_member_unit="新坡分隊",
            fuel_record=FuelRecord(
                enabled=True,
                date="2026-08-24",
                time="2012",
                driver="曾彥綸",
                product="超級柴油",
                quantity="20",
                unit_price="30",
            ),
        )
        self.store.create(five_station)
        self.store.create(six_station)

        five_body = html.unescape(self.client.get("/tasks/five-station-task").get_data(as_text=True))
        six_body = html.unescape(self.client.get("/tasks/six-station-task").get_data(as_text=True))

        self.assertIn("五站階段檢查", five_body)
        self.assertLess(five_body.index("<h3>工作</h3>"), five_body.index("<h3>民力系統</h3>"))
        self.assertLess(five_body.index("<h3>民力系統</h3>"), five_body.index("<h3>里程</h3>"))
        self.assertIn("第2站", five_body)
        self.assertIn("第5站", five_body)

        self.assertIn("六站階段檢查", six_body)
        self.assertLess(six_body.index("<h3>工作</h3>"), six_body.index("<h3>民力系統</h3>"))
        self.assertLess(six_body.index("<h3>民力系統</h3>"), six_body.index("<h3>里程+加油</h3>"))
        self.assertIn("第3、4站", six_body)
        self.assertIn("第6站", six_body)

    def test_run_queues_task_for_worker_and_worker_updates_status(self):
        os.environ["WORKER_TOKEN"] = "test-token"
        worker_headers = {"X-Worker-Token": "test-token"}
        create_response = self.client.post("/tasks", data=self.valid_task_data())
        task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]

        run_response = self.client.post(f"/tasks/{task_id}/run", follow_redirects=False)
        self.assertEqual(run_response.status_code, 302)
        queued = self.store.get(task_id)
        self.assertEqual(queued["overall_status"], "queued_for_worker")

        next_response = self.client.get("/worker/next-task?worker_id=test-worker", headers=worker_headers)
        self.assertEqual(next_response.status_code, 200)
        next_payload = next_response.get_json()
        self.assertEqual(next_payload["task"]["task_id"], task_id)

        status_response = self.client.post(
            f"/worker/tasks/{task_id}/status",
            headers=worker_headers,
            json={
                "status": "duty_work_log_saved",
                "detail": "saved",
                "site_key": "duty_work_log",
                "site_name": "\u6d88\u9632\u52e4\u52d9\u5de5\u4f5c\u7d00\u9304",
            },
        )
        self.assertEqual(status_response.status_code, 200)
        updated = self.store.get(task_id)
        self.assertEqual(updated["overall_status"], "claimed_by_worker")
        self.assertEqual(updated["site_statuses"]["duty_work_log"]["status"], "duty_work_log_saved")

    def test_worker_queue_retry_preserves_saved_sites_and_previous_failure_until_worker_runs(self):
        create_response = self.client.post("/tasks", data=self.valid_task_data())
        task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]
        payload = self.store.get(task_id)
        payload["site_statuses"]["vehicle_mileage"].update(
            status="vehicle_mileage_saved",
            detail="已完成的里程紀錄",
        )
        payload["site_statuses"]["duty_work_log"].update(
            status="duty_work_log_failed",
            detail="前次失敗",
        )
        payload["site_statuses"]["consumables"].update(
            status="consumables_waiting_confirmation",
            detail="請人工確認的現有狀態",
        )
        self.store.save_payload(task_id, payload)
        confirmed = self.store.mark_site_completed(task_id, "consumables")
        self.assertEqual(
            confirmed["site_statuses"]["consumables"]["status"],
            "completed_by_user",
        )

        app_module.queue_task_for_worker(task_id)

        queued = self.store.get(task_id)
        self.assertEqual(queued["worker_queue"]["status"], "queued")
        self.assertEqual(queued["site_statuses"]["vehicle_mileage"]["status"], "vehicle_mileage_saved")
        self.assertEqual(queued["site_statuses"]["vehicle_mileage"]["detail"], "已完成的里程紀錄")
        self.assertEqual(queued["site_statuses"]["duty_work_log"]["status"], "duty_work_log_failed")
        self.assertEqual(queued["site_statuses"]["duty_work_log"]["detail"], "前次失敗")
        self.assertEqual(
            queued["site_statuses"]["consumables"]["status"],
            "completed_by_user",
        )

    def test_worker_site_status_can_update_overall_when_explicitly_requested(self):
        os.environ["WORKER_TOKEN"] = "test-token"
        worker_headers = {"X-Worker-Token": "test-token"}
        create_response = self.client.post("/tasks", data=self.valid_task_data())
        task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]
        self.client.post(f"/tasks/{task_id}/run", follow_redirects=False)
        self.client.get("/worker/next-task?worker_id=test-worker", headers=worker_headers)

        status_response = self.client.post(
            f"/worker/tasks/{task_id}/status",
            headers=worker_headers,
            json={
                "status": "duty_work_log_saved",
                "detail": "saved",
                "site_key": "duty_work_log",
                "site_name": "\u6d88\u9632\u52e4\u52d9\u5de5\u4f5c\u7d00\u9304",
                "overall_status": "desktop_fast_completed",
                "overall_detail": "五站登打完成。",
            },
        )
        self.assertEqual(status_response.status_code, 200)
        updated = self.store.get(task_id)
        self.assertEqual(updated["overall_status"], "site_run_completed")
        self.assertEqual(updated["site_statuses"]["duty_work_log"]["status"], "duty_work_log_saved")
        self.assertFalse(app_module.task_completion_snapshot(updated)["all_complete"])

    def test_worker_status_rejects_explicit_wrong_claim_owner(self):
        os.environ["WORKER_TOKEN"] = "test-token"
        headers = {"X-Worker-Token": "test-token"}
        create_response = self.client.post("/tasks", data=self.valid_task_data())
        task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]
        self.store.queue_for_worker(task_id)
        claimed = self.store.claim_next_for_worker("worker-a")
        assert claimed is not None

        wrong_claim = self.client.post(
            f"/worker/tasks/{task_id}/status",
            headers=headers,
            json={
                "status": "worker_running",
                "detail": "stale worker",
                "worker_id": "worker-a",
                "claim_id": "wrong-claim",
            },
        )
        wrong_worker = self.client.post(
            f"/worker/tasks/{task_id}/status",
            headers=headers,
            json={
                "status": "worker_running",
                "detail": "stale worker",
                "worker_id": "worker-b",
                "claim_id": claimed["worker_queue"]["claim_id"],
            },
        )

        self.assertEqual(wrong_claim.status_code, 409)
        self.assertEqual(wrong_claim.get_json()["error"], "worker_claim_conflict")
        self.assertIn("不符", wrong_claim.get_json()["detail"])
        self.assertEqual(wrong_worker.status_code, 409)
        self.assertEqual(wrong_worker.get_json()["error"], "worker_claim_conflict")
        self.assertEqual(self.store.get(task_id)["overall_status"], "claimed_by_worker")

    def test_worker_can_claim_specific_task_idempotently_but_other_worker_is_fenced(self):
        os.environ["WORKER_TOKEN"] = "test-token"
        headers = {"X-Worker-Token": "test-token"}
        create_response = self.client.post("/tasks", data=self.valid_task_data())
        task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]
        self.store.queue_for_worker(task_id)
        url = f"/worker/tasks/{task_id}/claim"

        first = self.client.post(url, headers=headers, json={"worker_id": "worker-a"})
        second = self.client.post(url, headers=headers, json={"worker_id": "worker-a"})
        conflict = self.client.post(url, headers=headers, json={"worker_id": "worker-b"})

        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(conflict.status_code, 409)
        first_queue = first.get_json()["worker_queue"]
        self.assertEqual(first_queue["status"], "claimed")
        self.assertEqual(first_queue["claim_id"], second.get_json()["worker_queue"]["claim_id"])
        self.assertEqual(first.get_json()["task"]["task_id"], task_id)
        self.assertEqual(conflict.get_json()["error"], "worker_claim_conflict")

    def test_worker_status_requires_claim_id_after_task_is_reclaimed(self):
        os.environ["WORKER_TOKEN"] = "test-token"
        headers = {"X-Worker-Token": "test-token"}
        create_response = self.client.post("/tasks", data=self.valid_task_data())
        task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]
        self.store.queue_for_worker(task_id)
        first = self.store.claim_next_for_worker("worker-a")
        assert first is not None
        first["worker_queue"]["lease_expires_at"] = (
            datetime.now() - timedelta(seconds=1)
        ).isoformat(timespec="seconds")
        self.store.save_payload(task_id, first)
        reclaimed = self.store.claim_next_for_worker("worker-b")
        assert reclaimed is not None

        missing_claim = self.client.post(
            f"/worker/tasks/{task_id}/status",
            headers=headers,
            json={"status": "worker_running", "detail": "legacy stale reply"},
        )
        accepted = self.client.post(
            f"/worker/tasks/{task_id}/status",
            headers=headers,
            json={
                "status": "worker_running",
                "detail": "current worker",
                "claim_id": reclaimed["worker_queue"]["claim_id"],
            },
        )

        self.assertEqual(missing_claim.status_code, 409)
        self.assertEqual(missing_claim.get_json()["error"], "worker_claim_identity_required")
        self.assertIn("claim_id", missing_claim.get_json()["detail"])
        self.assertEqual(accepted.status_code, 200)
        self.assertEqual(self.store.get(task_id)["overall_status"], "worker_running")

    def test_worker_status_rejects_identityless_stale_reply_after_legacy_claim_is_reclaimed(self):
        os.environ["WORKER_TOKEN"] = "test-token"
        headers = {"X-Worker-Token": "test-token"}
        create_response = self.client.post("/tasks", data=self.valid_task_data())
        task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]
        self.store.queue_for_worker(task_id)
        first = self.store.claim_next_for_worker("worker-a")
        assert first is not None
        first["worker_queue"].pop("claim_attempt", None)
        first["worker_queue"]["lease_expires_at"] = (
            datetime.now() - timedelta(seconds=1)
        ).isoformat(timespec="seconds")
        self.store.save_payload(task_id, first)
        reclaimed = self.store.claim_next_for_worker("worker-b")
        assert reclaimed is not None

        stale = self.client.post(
            f"/worker/tasks/{task_id}/status",
            headers=headers,
            json={"status": "worker_running", "detail": "legacy stale reply"},
        )

        self.assertEqual(reclaimed["worker_queue"]["claim_attempt"], "2")
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(stale.get_json()["error"], "worker_claim_identity_required")
        current = self.store.get(task_id)
        self.assertEqual(current["worker_queue"]["worker_id"], "worker-b")
        self.assertEqual(current["overall_status"], "claimed_by_worker")

    def test_worker_status_rejects_expired_claim_without_renewing_it(self):
        os.environ["WORKER_TOKEN"] = "test-token"
        headers = {"X-Worker-Token": "test-token"}
        create_response = self.client.post("/tasks", data=self.valid_task_data())
        task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]
        self.store.queue_for_worker(task_id)
        claimed = self.store.claim_next_for_worker("worker-a")
        assert claimed is not None
        expired_at = (datetime.now() - timedelta(seconds=1)).isoformat(timespec="seconds")
        claimed["worker_queue"]["lease_expires_at"] = expired_at
        self.store.save_payload(task_id, claimed)
        events_before = len(claimed["events"])

        stale = self.client.post(
            f"/worker/tasks/{task_id}/status",
            headers=headers,
            json={
                "status_event_id": "expired-claim-event",
                "status": "worker_running",
                "detail": "late outbox delivery",
                "worker_id": "worker-a",
                "claim_id": claimed["worker_queue"]["claim_id"],
            },
        )

        self.assertEqual(stale.status_code, 409)
        self.assertEqual(stale.get_json()["error"], "worker_claim_inactive")
        current = self.store.get(task_id)
        self.assertEqual(current["worker_queue"]["lease_expires_at"], expired_at)
        self.assertEqual(current["overall_status"], "claimed_by_worker")
        self.assertEqual(len(current["events"]), events_before)

    def test_identityless_stale_status_is_rejected_after_abort_and_requeue(self):
        os.environ["WORKER_TOKEN"] = "test-token"
        headers = {"X-Worker-Token": "test-token"}
        create_response = self.client.post("/tasks", data=self.valid_task_data())
        task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]
        queued_a = self.store.queue_for_worker(task_id)
        claimed_a = self.store.claim_task_for_worker(task_id, "worker-a")
        self.store.abort_running_task(
            task_id,
            expected_claim_id=claimed_a["worker_queue"]["claim_id"],
            expected_queue_id=queued_a["worker_queue"]["queue_id"],
        )
        self.store.queue_for_worker(task_id)
        claimed_b = self.store.claim_task_for_worker(task_id, "worker-b")

        stale = self.client.post(
            f"/worker/tasks/{task_id}/status",
            headers=headers,
            json={"status": "worker_running", "detail": "legacy stale reply"},
        )

        self.assertEqual(claimed_b["worker_queue"]["claim_attempt"], "2")
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(stale.get_json()["error"], "worker_claim_identity_required")
        current = self.store.get(task_id)
        self.assertEqual(current["worker_queue"]["worker_id"], "worker-b")
        self.assertEqual(current["worker_queue"]["claim_id"], claimed_b["worker_queue"]["claim_id"])
        self.assertEqual(current["overall_status"], "claimed_by_worker")

    def test_worker_status_event_id_is_idempotent(self):
        os.environ["WORKER_TOKEN"] = "test-token"
        headers = {"X-Worker-Token": "test-token"}
        create_response = self.client.post("/tasks", data=self.valid_task_data())
        task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]
        self.store.queue_for_worker(task_id)
        claimed = self.store.claim_next_for_worker("worker-a")
        assert claimed is not None
        claim_id = claimed["worker_queue"]["claim_id"]
        status_url = f"/worker/tasks/{task_id}/status"

        first = self.client.post(
            status_url,
            headers=headers,
            json={
                "status_event_id": "event-idempotent-1",
                "status": "duty_work_log_saved",
                "detail": "saved once",
                "site_key": "duty_work_log",
                "site_name": "\u6d88\u9632\u52e4\u52d9\u5de5\u4f5c\u7d00\u9304",
                "overall_status": "worker_running",
                "overall_detail": "first delivery",
                "worker_id": "worker-a",
                "claim_id": claim_id,
            },
        )
        self.assertEqual(first.status_code, 200)
        first_payload = self.store.get(task_id)
        first_file = self.store.path_for(task_id).read_bytes()
        first_event_count = len(first_payload["events"])
        first_attempt_count = len(first_payload["site_attempts"]["duty_work_log"])

        duplicate = self.client.post(
            status_url,
            headers=headers,
            json={
                "status_event_id": "event-idempotent-1",
                "status": "duty_work_log_failed",
                "detail": "must be ignored",
                "site_key": "duty_work_log",
                "site_name": "\u6d88\u9632\u52e4\u52d9\u5de5\u4f5c\u7d00\u9304",
                "overall_status": "worker_failed",
                "overall_detail": "must be ignored",
                "worker_id": "worker-a",
                "claim_id": claim_id,
            },
        )

        self.assertEqual(duplicate.status_code, 200)
        after = self.store.get(task_id)
        self.assertEqual(self.store.path_for(task_id).read_bytes(), first_file)
        self.assertEqual(after["overall_status"], "worker_running")
        self.assertEqual(after["site_statuses"]["duty_work_log"]["status"], "duty_work_log_saved")
        self.assertEqual(len(after["events"]), first_event_count)
        self.assertEqual(len(after["site_attempts"]["duty_work_log"]), first_attempt_count)
        self.assertEqual(after["recent_status_event_ids"], ["event-idempotent-1"])
        self.assertTrue(duplicate.get_json()["duplicate"])

    def test_worker_status_duplicate_event_still_rejects_different_owner(self):
        os.environ["WORKER_TOKEN"] = "test-token"
        headers = {"X-Worker-Token": "test-token"}
        create_response = self.client.post("/tasks", data=self.valid_task_data())
        task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]
        self.store.queue_for_worker(task_id)
        claimed = self.store.claim_next_for_worker("worker-a")
        assert claimed is not None
        claim_id = claimed["worker_queue"]["claim_id"]
        status_url = f"/worker/tasks/{task_id}/status"
        accepted = self.client.post(
            status_url,
            headers=headers,
            json={
                "status_event_id": "event-owner-1",
                "status": "worker_running",
                "detail": "accepted",
                "worker_id": "worker-a",
                "claim_id": claim_id,
            },
        )
        self.assertEqual(accepted.status_code, 200)
        self.assertEqual(self.store.get(task_id)["recent_status_event_ids"], ["event-owner-1"])
        accepted_file = self.store.path_for(task_id).read_bytes()

        wrong_owner = self.client.post(
            status_url,
            headers=headers,
            json={
                "status_event_id": "event-owner-1",
                "status": "worker_failed",
                "detail": "must not bypass owner validation",
                "worker_id": "worker-b",
                "claim_id": claim_id,
            },
        )

        self.assertEqual(wrong_owner.status_code, 409)
        self.assertEqual(wrong_owner.get_json()["error"], "worker_claim_conflict")
        self.assertEqual(self.store.path_for(task_id).read_bytes(), accepted_file)

    def test_worker_status_event_id_history_is_bounded(self):
        os.environ["WORKER_TOKEN"] = "test-token"
        headers = {"X-Worker-Token": "test-token"}
        create_response = self.client.post("/tasks", data=self.valid_task_data())
        task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]
        self.store.queue_for_worker(task_id)
        claimed = self.store.claim_next_for_worker("worker-a")
        assert claimed is not None
        claim_id = claimed["worker_queue"]["claim_id"]
        status_url = f"/worker/tasks/{task_id}/status"

        with mock.patch("ambulance_bot.task_store.RECENT_STATUS_EVENT_ID_LIMIT", 3):
            for index in range(5):
                response = self.client.post(
                    status_url,
                    headers=headers,
                    json={
                        "status_event_id": f"bounded-event-{index}",
                        "status": "worker_running",
                        "detail": f"heartbeat {index}",
                        "worker_id": "worker-a",
                        "claim_id": claim_id,
                    },
                )
                self.assertEqual(response.status_code, 200)

        event_ids = self.store.get(task_id)["recent_status_event_ids"]
        self.assertEqual(len(event_ids), 3)
        self.assertEqual(event_ids[0], "bounded-event-2")
        self.assertEqual(event_ids[-1], "bounded-event-4")

    def test_worker_status_rejects_new_event_after_claim_is_aborted(self):
        os.environ["WORKER_TOKEN"] = "test-token"
        headers = {"X-Worker-Token": "test-token"}
        create_response = self.client.post("/tasks", data=self.valid_task_data())
        task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]
        self.store.queue_for_worker(task_id)
        claimed = self.store.claim_next_for_worker("worker-a")
        assert claimed is not None
        claim_id = claimed["worker_queue"]["claim_id"]
        status_url = f"/worker/tasks/{task_id}/status"
        identity = {"worker_id": "worker-a", "claim_id": claim_id}
        accepted = self.client.post(
            status_url,
            headers=headers,
            json={
                **identity,
                "status_event_id": "event-before-abort",
                "status": "worker_running",
                "detail": "running",
            },
        )
        self.assertEqual(accepted.status_code, 200)
        self.store.abort_running_task(task_id, "operator aborted")
        aborted_file = self.store.path_for(task_id).read_bytes()

        stale_new_event = self.client.post(
            status_url,
            headers=headers,
            json={
                **identity,
                "status_event_id": "event-after-abort",
                "status": "worker_running",
                "detail": "must not revive task",
            },
        )
        safe_duplicate = self.client.post(
            status_url,
            headers=headers,
            json={
                **identity,
                "status_event_id": "event-before-abort",
                "status": "worker_running",
                "detail": "duplicate must not mutate",
            },
        )

        self.assertEqual(stale_new_event.status_code, 409)
        self.assertEqual(stale_new_event.get_json()["error"], "worker_claim_inactive")
        self.assertEqual(safe_duplicate.status_code, 200)
        self.assertTrue(safe_duplicate.get_json()["duplicate"])
        self.assertEqual(self.store.path_for(task_id).read_bytes(), aborted_file)

    def test_worker_vehicle_statuses_checkpoint_and_aggregate_all_expected_vehicles(self):
        os.environ["WORKER_TOKEN"] = "test-token"
        headers = {"X-Worker-Token": "test-token"}
        create_response = self.client.post(
            "/tasks",
            data=self.valid_task_data(
                two_vehicle="1",
                two_vehicle_available="1",
                vehicle="新坡91",
                vehicle_2="新坡92",
                driver_2="包華先",
                mileage_2="54321",
                return_date_2="2026-06-07",
                return_time_2="1129",
                patient_summary_2="男一名",
                consumables_2="桃-口罩(片)=2",
            ),
        )
        task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]
        self.store.queue_for_worker(task_id)
        self.assertIsNotNone(self.store.claim_next_for_worker("test-worker"))
        status_url = f"/worker/tasks/{task_id}/status"

        first = self.client.post(
            status_url,
            headers=headers,
            json={
                "site_key": "consumables",
                "site_name": "一站通耗材",
                "vehicle_key": "新坡91",
                "vehicle_label": "第一車 新坡91",
                "status": "consumables_saved",
                "detail": "first saved",
            },
        )
        first_payload = first.get_json()["payload"]
        self.assertEqual(first_payload["site_statuses"]["consumables"]["status"], "consumables_running")
        self.assertEqual(
            first_payload["site_statuses"]["consumables"]["vehicle_results"]["新坡91"]["status"],
            "consumables_saved",
        )
        self.assertEqual(
            first_payload["site_statuses"]["consumables"]["vehicle_results"]["新坡91"]["vehicle_label"],
            "第一車 新坡91",
        )

        second = self.client.post(
            status_url,
            headers=headers,
            json={
                "site_key": "consumables",
                "site_name": "一站通耗材",
                "vehicle_key": "新坡92",
                "status": "consumables_failed",
                "detail": "second failed",
            },
        )
        second_payload = second.get_json()["payload"]
        self.assertEqual(second_payload["site_statuses"]["consumables"]["status"], "consumables_failed")
        self.assertEqual(
            second_payload["site_statuses"]["consumables"]["vehicle_results"]["新坡91"]["status"],
            "consumables_saved",
        )

        retried = self.client.post(
            status_url,
            headers=headers,
            json={
                "site_key": "consumables",
                "site_name": "一站通耗材",
                "vehicle_key": "新坡92",
                "status": "consumables_saved",
                "detail": "second saved on retry",
            },
        ).get_json()["payload"]
        self.assertEqual(retried["site_statuses"]["consumables"]["status"], "consumables_saved")
        self.assertEqual(set(retried["site_statuses"]["consumables"]["vehicle_results"]), {"新坡91", "新坡92"})

    def test_worker_vehicle_parent_does_not_hide_waiting_vehicle_behind_saved_vehicle(self):
        os.environ["WORKER_TOKEN"] = "test-token"
        headers = {"X-Worker-Token": "test-token"}
        create_response = self.client.post(
            "/tasks",
            data=self.valid_task_data(
                two_vehicle="1",
                two_vehicle_available="1",
                vehicle="新坡91",
                vehicle_2="新坡92",
                driver_2="包華先",
                mileage_2="54321",
                return_date_2="2026-06-07",
                return_time_2="1129",
                patient_summary_2="男一名",
                consumables_2="桃-口罩(片)=2",
            ),
        )
        task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]
        self.store.queue_for_worker(task_id)
        self.assertIsNotNone(self.store.claim_next_for_worker("test-worker"))
        status_url = f"/worker/tasks/{task_id}/status"
        self.client.post(
            status_url,
            headers=headers,
            json={
                "site_key": "consumables",
                "site_name": "一站通耗材",
                "vehicle_key": "新坡91",
                "status": "manual_captcha_required",
                "detail": "waiting",
            },
        )
        payload = self.client.post(
            status_url,
            headers=headers,
            json={
                "site_key": "consumables",
                "site_name": "一站通耗材",
                "vehicle_key": "新坡92",
                "status": "consumables_saved",
                "detail": "saved",
            },
        ).get_json()["payload"]

        self.assertEqual(payload["site_statuses"]["consumables"]["status"], "manual_captcha_required")

    def test_worker_site_status_accepts_failure_diagnostics(self):
        os.environ["WORKER_TOKEN"] = "test-token"
        worker_headers = {"X-Worker-Token": "test-token"}
        create_response = self.client.post("/tasks", data=self.valid_task_data())
        task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]
        self.store.queue_for_worker(task_id)
        self.assertIsNotNone(self.store.claim_next_for_worker("test-worker"))

        status_response = self.client.post(
            f"/worker/tasks/{task_id}/status",
            headers=worker_headers,
            json={
                "status": "consumables_failed",
                "detail": "SSO login failed",
                "site_key": "consumables",
                "site_name": "一站通耗材",
                "failure_stage": "登入一站通",
                "failure_reason": "測試指定原因",
                "next_action": "測試下一步",
                "exception_type": "RuntimeError",
            },
        )

        self.assertEqual(status_response.status_code, 200)
        site = self.store.get(task_id)["site_statuses"]["consumables"]
        self.assertEqual(site["failure_stage"], "登入一站通")
        self.assertEqual(site["failure_reason"], "測試指定原因")
        self.assertEqual(site["next_action"], "測試下一步")
        self.assertEqual(site["exception_type"], "RuntimeError")

    def test_localhost_run_uses_desktop_fast_mode_when_auto(self):
        os.environ["DESKTOP_FAST_MODE"] = "auto"
        create_response = self.client.post("/tasks", data=self.valid_task_data())
        task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]

        response = self.client.post(f"/tasks/{task_id}/run", base_url="http://127.0.0.1:8080", follow_redirects=False)

        self.assertEqual(response.status_code, 302)
        self.assertEqual(app_module.desktop_runner.started, [task_id])
        self.assertEqual(self.store.get(task_id)["overall_status"], "desktop_fast_running")

    def test_remote_host_run_queues_for_worker_when_auto(self):
        os.environ["DESKTOP_FAST_MODE"] = "auto"
        create_response = self.client.post("/tasks", data=self.valid_task_data())
        task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]

        response = self.client.post(f"/tasks/{task_id}/run", base_url="http://100.114.126.58:8080", follow_redirects=False)

        self.assertEqual(response.status_code, 302)
        self.assertEqual(app_module.desktop_runner.started, [])
        self.assertEqual(self.store.get(task_id)["overall_status"], "queued_for_worker")

    def test_remote_create_queues_for_worker_and_hides_entry_controls(self):
        os.environ["DESKTOP_FAST_MODE"] = "auto"
        create_response = self.client.post(
            "/tasks",
            data=self.valid_task_data(),
            base_url="http://100.114.126.58:8080",
            follow_redirects=False,
        )
        task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]

        self.assertEqual(create_response.status_code, 302)
        self.assertEqual(app_module.desktop_runner.started, [])
        self.assertEqual(self.store.get(task_id)["overall_status"], "queued_for_worker")

        detail_response = self.client.get(f"/tasks/{task_id}", base_url="http://100.114.126.58:8080")
        body = html.unescape(detail_response.data.decode("utf-8"))
        self.assertNotIn("四站登打啟動", body)
        self.assertNotIn("五站登打啟動", body)
        self.assertNotIn("單獨登打", body)
        self.assertIn("返回編輯", body)

    def test_retry_source_markers_preserve_concurrent_worker_claims(self):
        for helper in ("mark", "recover"):
            with self.subTest(helper=helper):
                task_id = f"audit-source-race-{helper}"
                original = self.store.create(AmbulanceReturnRequest(
                    task_id=task_id, created_at=datetime.now(), raw_text="",
                ))
                original["worker_queue"]["run_site_key"] = "consumables"
                self.store.save_payload(task_id, original)
                report = {"task_id": task_id, "events": original["events"]}
                current = {}

                def lookup_then_claim(*args):
                    current.update(self.store.claim_task_for_worker(task_id, "audit-worker"))
                    return report if helper == "mark" else True

                target = ("public_pc_report_for_task" if helper == "mark"
                          else "legacy_materialized_public_pc_report_retry_task")
                with mock.patch.object(app_module, target, side_effect=lookup_then_claim):
                    result = (app_module.mark_public_pc_report_retry_task(task_id, original)
                              if helper == "mark" else
                              app_module.recover_public_pc_report_retry_task(task_id, original, report))

                self.assertEqual(self.store.get(task_id), current)
                self.assertEqual(result, current)

    def test_site_retry_stops_when_source_lookup_observes_a_new_worker_claim(self):
        task_id = "audit-retry-source-route"
        self.store.create(AmbulanceReturnRequest(task_id=task_id, created_at=datetime.now(), raw_text=""))
        current = {}

        def lookup_then_claim(*args):
            current.update(self.store.claim_task_for_worker(task_id, "audit-worker"))
            return {"task_id": task_id}

        with mock.patch.object(app_module, "public_pc_report_for_task", side_effect=lookup_then_claim), \
                mock.patch.object(app_module, "hydrate_task_mileage_system_names") as hydrate, \
                mock.patch.object(app_module, "report_public_pc_task_event") as report:
            response = self.client.post(
                f"/tasks/{task_id}/sites/consumables/run", data={"return_service": "ems"},
            )

        self.assertEqual(response.status_code, 409)
        self.assertEqual(self.store.get(task_id), current)
        hydrate.assert_not_called()
        report.assert_not_called()

    def test_manual_completion_source_lookup_does_not_erase_a_new_claim(self):
        os.environ["WORKER_TOKEN"] = "0123456789abcdef0123456789abcdef"
        task_id = "audit-complete-source-route"
        self.store.create(AmbulanceReturnRequest(task_id=task_id, created_at=datetime.now(), raw_text=""))
        self.store.update_site_result(task_id, app_module.SiteAutomationResult(
            "consumables", "耗材", "consumables_waiting_confirmation", "請人工確認",
        ))
        current = {}

        def lookup_then_claim(*args):
            current.update(self.store.claim_task_for_worker(task_id, "audit-worker"))
            return {"task_id": task_id}

        with mock.patch.object(app_module, "public_pc_report_for_task", side_effect=lookup_then_claim), \
                mock.patch.object(app_module, "report_public_pc_task_event") as report:
            response = self.client.post(
                f"/tasks/{task_id}/sites/consumables/complete",
                data={"confirmation_token": app_module.site_manual_complete_token(task_id, "consumables")},
            )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.store.get(task_id), current)
        self.assertEqual(report.call_args.args[0], current)

    def test_mileage_name_hydration_preserves_a_new_worker_claim(self):
        task_id = "audit-hydration-race"
        original = self.store.create(AmbulanceReturnRequest(
            task_id=task_id, created_at=datetime.now(), raw_text="", service_type="disaster",
        ))
        current = {}

        def records_then_claim():
            current.update(self.store.claim_task_for_worker(task_id, "audit-worker"))
            return []

        def changed_names(task, records):
            task.vehicle = "新的系統車名"
            return True

        with mock.patch.object(app_module, "effective_disaster_vehicle_records", side_effect=records_then_claim), \
                mock.patch.object(app_module, "apply_disaster_vehicle_mileage_system_names", side_effect=changed_names):
            result = app_module.hydrate_task_mileage_system_names(task_id, original)

        self.assertEqual(self.store.get(task_id), current)
        self.assertEqual(result, current)

    def test_recovered_report_statuses_do_not_erase_a_new_worker_claim(self):
        task_id = "audit-recovered-status-race"
        payload = self.store.create(AmbulanceReturnRequest(
            task_id=task_id, created_at=datetime.now(), raw_text="",
        ))
        payload["task_source"] = app_module.PUBLIC_PC_REPORT_RETRY_SOURCE
        self.store.save_payload(task_id, payload)
        original_time = app_module._public_pc_event_time
        current = {}

        def parse_after_claim(value):
            if not current:
                current.update(self.store.claim_task_for_worker(task_id, "audit-worker"))
            return original_time(value)

        with mock.patch.object(app_module, "_public_pc_event_time", side_effect=parse_after_claim):
            app_module._sync_public_pc_recovered_statuses_to_task_store(task_id, {
                "consumables": {"status": "consumables_saved", "updated_at": "2099-01-01T00:00:00"},
            })

        self.assertEqual(self.store.get(task_id), current)

    def test_report_materialization_keeps_a_task_created_and_claimed_during_lookup(self):
        task_id = "audit-materialize-race"
        task = AmbulanceReturnRequest(task_id=task_id, created_at=datetime.now(), raw_text="")
        current = {}

        def lookup_then_create_and_claim(*args):
            self.store.create(task)
            current.update(self.store.claim_task_for_worker(task_id, "audit-worker"))
            return {"task_id": task_id, "task": task.to_dict()}

        with mock.patch.object(app_module, "public_pc_report_for_task", side_effect=lookup_then_create_and_claim):
            result = app_module.materialize_public_pc_report_task(task_id)

        self.assertEqual(self.store.get(task_id), current)
        self.assertEqual(result, current)

    def test_nas_token_requests_never_follow_redirects(self):
        seen = []
        redirect_code = [302]

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                seen.append((self.path, self.headers.get("X-Worker-Token")))
                if self.path == "/sink":
                    self.send_response(200)
                    self.send_header("Content-Length", "2")
                    self.end_headers()
                    self.wfile.write(b"{}")
                else:
                    self.send_response(redirect_code[0])
                    self.send_header("Location", "/sink")
                    self.send_header("Content-Length", "0")
                    self.end_headers()

            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length", "0")))
                self.do_GET()

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base_url = f"http://127.0.0.1:{server.server_port}"
        try:
            with mock.patch.dict(os.environ, {"WORKER_TOKEN": "synthetic-redirect-token"}), \
                    mock.patch.object(app_module, "nas_vehicle_settings_server_url", return_value=base_url), \
                    mock.patch.object(app_module, "public_pc_report_server_url", return_value=base_url):
                for code in (301, 302, 303, 307, 308):
                    redirect_code[0] = code
                    operations = [
                        lambda: app_module._post_public_pc_report(base_url, {"task_id": "audit-redirect"}),
                        lambda: app_module.request_nas_vehicle_settings(),
                        lambda: app_module.request_nas_manual_refresh_command("vehicle_mileage", vehicle_key="audit"),
                        lambda: app_module.request_nas_civilpower_roster(),
                        lambda: app_module._fetch_public_pc_worker_json("/worker/tasks"),
                    ]
                    for operation in operations:
                        with self.subTest(code=code, operation=operations.index(operation)):
                            seen.clear()
                            try:
                                operation()
                            except urllib.error.HTTPError as exc:
                                self.assertEqual(exc.code, code)
                                exc.close()
                            self.assertEqual(len(seen), 1, "NAS requests must not reach the redirect destination")
                            self.assertNotEqual(seen[0][0], "/sink")
                            self.assertEqual(seen[0][1], "synthetic-redirect-token")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_confirm_case_closed_preserves_a_concurrent_worker_claim_or_result(self):
        for change in ("claim", "result"):
            with self.subTest(change=change):
                task_id = f"audit-confirm-race-{change}"
                self.store.create(AmbulanceReturnRequest(
                    task_id=task_id, created_at=datetime.now(), raw_text="",
                ))
                current = {}

                def refresh_then_change(payload):
                    if change == "claim":
                        current.update(self.store.claim_task_for_worker(task_id, "audit-worker"))
                    else:
                        current.update(self.store.update_site_result(task_id, app_module.SiteAutomationResult(
                            "consumables", "耗材", "consumables_failed", "較新的執行結果",
                        )))
                    return payload

                with mock.patch.object(app_module, "refresh_stale_running_task", side_effect=refresh_then_change), \
                        mock.patch.object(app_module, "report_public_pc_task_event") as report:
                    response = self.client.post(f"/tasks/{task_id}/confirm-case-closed")

                self.assertEqual(response.status_code, 409)
                self.assertEqual(self.store.get(task_id), current)
                self.assertFalse(self.store.get(task_id).get("ems_case_closed_confirmed"))
                report.assert_not_called()

    def test_nas_readback_preserves_a_concurrent_worker_claim_or_result(self):
        for change in ("claim", "result"):
            with self.subTest(change=change):
                task_id = f"audit-sync-race-{change}"
                local = self.store.create(AmbulanceReturnRequest(
                    task_id=task_id, created_at=datetime.now(), raw_text="",
                ))
                remote = json.loads(json.dumps(local))
                remote["updated_at"] = (datetime.now() + timedelta(seconds=5)).isoformat(timespec="seconds")
                current = {}

                def fetch_then_change(path):
                    self.assertEqual(path, f"/worker/tasks/{task_id}")
                    if change == "claim":
                        current.update(self.store.claim_task_for_worker(task_id, "audit-worker"))
                    else:
                        current.update(self.store.update_site_result(task_id, app_module.SiteAutomationResult(
                            "consumables", "耗材", "consumables_failed", "較新的執行結果",
                        )))
                    return {"ok": True, "payload": remote}

                with mock.patch.object(app_module, "request_is_local_host", return_value=True), \
                        mock.patch.object(app_module, "public_pc_reporting_enabled", return_value=True), \
                        mock.patch.object(app_module, "_fetch_public_pc_worker_json", side_effect=fetch_then_change):
                    result = app_module.sync_local_public_pc_task_from_nas(task_id, local)

                self.assertEqual(self.store.get(task_id), current)
                self.assertEqual(result, current)

    def test_public_pc_replayed_event_cannot_replace_a_newer_result(self):
        os.environ["WORKER_TOKEN"] = "audit-worker-token"
        headers = {"X-Worker-Token": "audit-worker-token"}
        outcomes = [
            ("consumables_failed", "consumables_saved"),
            ("consumables_saved", "consumables_failed"),
        ]
        for index, (old_status, new_status) in enumerate(outcomes):
            with self.subTest(old_status=old_status, new_status=new_status):
                task = AmbulanceReturnRequest(
                    task_id=f"audit-replay-{index}", created_at=datetime.now(), raw_text="",
                ).to_dict()
                old = {
                    "event_id": f"audit-old-{index}", "task_id": task["task_id"], "task": task,
                    "action": "四站登打結果", "status": old_status,
                    "overall_status": old_status, "time": "2026-10-24T10:00:00",
                    "site_statuses": {"consumables": {
                        "status": old_status, "updated_at": "2026-10-24T10:00:00",
                    }},
                }
                new = {
                    **old, "event_id": f"audit-new-{index}", "status": new_status,
                    "overall_status": new_status, "time": "2026-10-24T10:01:00",
                    "site_statuses": {"consumables": {
                        "status": new_status, "updated_at": "2026-10-24T10:01:00",
                    }},
                }
                self.assertEqual(self.client.post(
                    "/worker/public-pc-task-events", headers=headers, json=old,
                ).status_code, 200)
                newer = self.client.post("/worker/public-pc-task-events", headers=headers, json=new)
                self.assertEqual(newer.status_code, 200)
                expected = newer.get_json()["payload"]
                before = app_module.public_pc_report_file().read_bytes()

                replay = self.client.post("/worker/public-pc-task-events", headers=headers, json=old)

                self.assertEqual(replay.status_code, 200)
                self.assertEqual(replay.get_json()["ack_id"], old["event_id"])
                self.assertEqual(replay.get_json()["payload"], expected)
                self.assertEqual(app_module.public_pc_report_file().read_bytes(), before)

    def test_browser_mutations_reject_explicit_cross_site_requests(self):
        paths = [
            "/cases/query", "/api/record-folder-preview", "/cases/import", "/cases/clear",
            "/tasks", "/tasks/disaster", "/tasks/audit-task/edit",
            "/tasks/audit-task/confirm-case-closed", "/tasks/audit-task/delete",
            "/tasks/audit-task/run", "/tasks/audit-task/sites/consumables/run",
            "/tasks/audit-task/sites/consumables/vehicle-candidate",
            "/tasks/audit-task/sites/consumables/complete", "/tasks/audit-task/abort",
            "/admin/disaster-vehicles", "/admin/disaster-vehicles/delete",
            "/admin/disaster-vehicles/mileage-query", "/admin/disaster-vehicles/action-packages",
            "/admin/public-pc/remote-update", "/admin/sinposmart/unreturned/cancel",
            "/admin/sinposmart/remote-update", "/admin/vehicles", "/admin/vehicles/delete",
            "/admin/vehicles/mileage-query", "/admin/civilpower-preferences",
            "/admin/civilpower-roster/query", "/admin/vehicle-settings/pending/delete",
        ]
        headers = [
            {"Origin": "https://outside.example", "Sec-Fetch-Site": "cross-site"},
            {"Origin": "http://nas.audit.invalid:8080", "Sec-Fetch-Site": "cross-site"},
            {"Origin": "https://outside.example"},
            {"Sec-Fetch-Site": "cross-site"},
            {"Origin": "null"},
            {"Origin": "http://nas.audit.invalid:8081"},
            {"Origin": "https://outside.example", "X-Forwarded-Host": "outside.example"},
        ]
        views = {endpoint: mock.Mock(return_value=("", 204))
                 for endpoint in app_module.app.view_functions}
        with mock.patch.dict(app_module.app.view_functions, views):
            for path in paths:
                for supplied in headers:
                    with self.subTest(path=path, headers=supplied):
                        response = self.client.post(
                            path, base_url="http://nas.audit.invalid:8080", headers=supplied,
                        )
                        self.assertEqual(response.status_code, 403)

    def test_browser_origin_gate_does_not_treat_port_zero_as_the_default(self):
        with mock.patch.dict(app_module.app.view_functions, {"clear_imported_case": lambda: ("", 204)}):
            response = self.client.post(
                "/cases/clear", base_url="http://nas.audit.invalid",
                headers={"Origin": "http://nas.audit.invalid:0"},
            )
        self.assertEqual(response.status_code, 403)

    def test_browser_origin_gate_preserves_same_authority_and_legacy_task_creation(self):
        requests = [
            ({}, "http://nas.audit.invalid:8080"),
            ({"Sec-Fetch-Site": "none"}, "http://nas.audit.invalid:8080"),
            ({"Sec-Fetch-Site": "same-origin"}, "http://nas.audit.invalid:8080"),
            ({"Origin": "http://nas.audit.invalid:8080", "Sec-Fetch-Site": "same-origin"},
             "http://nas.audit.invalid:8080"),
            ({"Origin": "https://entry.audit.invalid", "Sec-Fetch-Site": "same-origin"},
             "http://entry.audit.invalid"),
        ]
        for index, (headers, base_url) in enumerate(requests):
            with self.subTest(headers=headers, base_url=base_url):
                response = self.client.post(
                    "/tasks", base_url=base_url, headers=headers,
                    data=self.valid_task_data(case_id=f"origin-compatible-{index}"),
                )
                self.assertEqual(response.status_code, 302)
        self.assertEqual(len(self.store.list_recent()), len(requests))
        self.assertTrue(all(payload["worker_queue"]["status"] == "queued"
                            for payload in self.store.list_recent()))

    def test_browser_origin_gate_does_not_replace_worker_token_authentication(self):
        os.environ["WORKER_TOKEN"] = "audit-worker-token"
        headers = {"Origin": "https://outside.example", "Sec-Fetch-Site": "cross-site"}
        unauthorized = self.client.post("/worker/vehicle-settings", json={}, headers=headers)
        authorized = self.client.post(
            "/worker/vehicle-settings", json={},
            headers={**headers, "X-Worker-Token": "audit-worker-token"},
        )
        self.assertEqual(unauthorized.status_code, 403)
        self.assertEqual(authorized.status_code, 400)

    def test_desktop_fast_mode_environment_overrides_host(self):
        os.environ["DESKTOP_FAST_MODE"] = "1"
        create_response = self.client.post("/tasks", data=self.valid_task_data())
        fast_task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]

        self.client.post(f"/tasks/{fast_task_id}/run", base_url="http://100.114.126.58:8080", follow_redirects=False)

        os.environ["DESKTOP_FAST_MODE"] = "0"
        create_response = self.client.post("/tasks", data=self.valid_task_data(case_id="case-test-002"))
        queued_task_id = create_response.headers["Location"].rstrip("/").split("/")[-1]
        self.client.post(f"/tasks/{queued_task_id}/run", base_url="http://127.0.0.1:8080", follow_redirects=False)

        self.assertEqual(app_module.desktop_runner.started, [fast_task_id])
        self.assertEqual(self.store.get(fast_task_id)["overall_status"], "desktop_fast_running")
        self.assertEqual(self.store.get(queued_task_id)["overall_status"], "queued_for_worker")


if __name__ == "__main__":
    unittest.main()
