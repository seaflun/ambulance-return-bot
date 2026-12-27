import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

from ambulance_bot import worker_control, worker_health, worker_routes


def _verified_request_route() -> worker_routes.RequestRouteSnapshot:
    return worker_routes.RequestRouteSnapshot(
        "http://lan",
        "lan",
        "verified",
        "nas-a",
        "manual",
    )


def _verified_control_response(command: dict[str, object] | None = None) -> worker_routes.ControlResponse:
    payload: dict[str, object] = {"ok": True, "server": {"instance_id": "nas-a"}}
    if command is not None:
        payload["command"] = command
    return worker_routes.ControlResponse(payload, _verified_request_route())


class WorkerControlTests(unittest.TestCase):
    def test_oa_access_applies_only_to_primary_worker_and_acknowledges_durable_state(self):
        access = {"revision": "ea84ad87-e784-421a-84c1-502a3f7048ee", "paused": True}
        response = _verified_control_response()
        response["oa_access"] = access
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"ARTIFACTS_DIR": tmp}):
            client = mock.Mock()
            client.control.return_value = response
            directory = Path(tmp) / "worker_lifecycle"
            self.assertFalse(worker_control.oa_access_paused())
            for other in ("public-duty-pc", "overtime-worker", "sinposmart-duty-desk-copy"):
                self._loop(tmp, client=client, worker_id=other, lifecycle_dir=directory).run_once()
                self.assertFalse(worker_control.oa_access_paused())
                self.assertNotIn("oa_access_ack", client.control.call_args.args[0])

            target = dict(client=client, worker_id="sinposmart-duty-desk", lifecycle_dir=directory)
            loop = self._loop(tmp, **target)
            loop.run_once()
            self.assertNotIn("oa_access_ack", client.control.call_args.args[0])
            self.assertTrue(worker_control.oa_access_paused())
            self.assertFalse(loop.lifecycle_disabled())
            restarted = self._loop(str(Path(tmp) / "another-user"), **target)
            client.control.side_effect = OSError("offline")
            restarted.run_once()
            self.assertEqual(client.control.call_args.args[0]["oa_access_ack"], access)
            self.assertTrue(worker_control.oa_access_paused())
            client.control.side_effect = None
            response["oa_access"] = {"revision": "ecdf00ef-d0bd-4cbb-b94d-2b86a45de0ff", "paused": False}
            restarted.run_once()
            self.assertFalse(worker_control.oa_access_paused())
            loop.run_once()
            self.assertEqual(client.control.call_args.args[0]["oa_access_ack"], response["oa_access"])

    def test_oa_access_ignores_invalid_controls_and_unverified_or_mismatched_routes(self):
        access = {"revision": "ea84ad87-e784-421a-84c1-502a3f7048ee", "paused": True}
        client = mock.Mock()
        with tempfile.TemporaryDirectory() as tmp:
            loop = self._loop(tmp, client=client, worker_id="sinposmart-duty-desk",
                              lifecycle_dir=Path(tmp) / "worker_lifecycle")
            for invalid in (None, {**access, "paused": 1}, {**access, "paused": "false"},
                            {**access, "revision": access["revision"].upper()},
                            {**access, "revision": access["revision"].replace("421a", "121a")},
                            {**access, "extra": "unknown"}):
                with self.subTest(invalid=invalid):
                    response = _verified_control_response()
                    response["oa_access"] = invalid
                    client.control.return_value = response
                    loop.run_once()
                    self.assertFalse(worker_control.oa_access_paused(Path(tmp)))
            response = {**_verified_control_response(), "oa_access": access}
            for invalid in (response,
                            worker_routes.ControlResponse({**response, "ok": 1}, _verified_request_route()),
                            worker_routes.ControlResponse({**response, "server": {"instance_id": "other"}},
                                                          _verified_request_route()),
                            worker_routes.ControlResponse(response, worker_routes.RequestRouteSnapshot(
                                "http://lan", "lan", "unverified", "nas-a", "manual"))):
                client.control.return_value = invalid
                loop.run_once()
                self.assertFalse(worker_control.oa_access_paused(Path(tmp)))
                self.assertNotIn("oa_access_ack", client.control.call_args.args[0])

    def test_oa_access_unreadable_or_unwritable_state_never_releases_stop(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp) / "worker_lifecycle"
            client = mock.Mock()
            loop = self._loop(tmp, client=client, worker_id="sinposmart-duty-desk", lifecycle_dir=directory)
            response = _verified_control_response()
            access = {"revision": "ea84ad87-e784-421a-84c1-502a3f7048ee", "paused": True}
            response["oa_access"] = access
            client.control.return_value = response
            loop.run_once()
            response["oa_access"] = {**access, "paused": False}
            loop.run_once()
            self.assertTrue(worker_control.oa_access_paused(Path(tmp)))
            response["oa_access"] = {"revision": "ecdf00ef-d0bd-4cbb-b94d-2b86a45de0ff", "paused": False}
            original = worker_health.write_json_atomic
            def write(path, payload):
                if path.parent == directory:
                    raise PermissionError()
                return original(path, payload)
            with mock.patch.object(worker_health, "write_json_atomic", side_effect=write):
                loop.run_once()
            self.assertTrue(worker_control.oa_access_paused(Path(tmp)))
            marker = next(directory.glob("oa-access-*.json"))
            marker.write_text("broken", encoding="utf-8")
            loop.run_once()
            self.assertNotIn("oa_access_ack", client.control.call_args.args[0])
            self.assertTrue(worker_control.oa_access_paused(Path(tmp)))

    def setUp(self):
        self.enterContext(mock.patch.dict(sys.modules, {"winreg": mock.MagicMock(REG_SZ=1)}))
        self.enterContext(mock.patch("winreg.OpenKey"))
        self.enterContext(mock.patch(
            "winreg.QueryValueEx", return_value=("7bf01f34-54ed-4cfa-a01d-bea576f89900", 1)
        ))
        self.enterContext(mock.patch("socket.gethostname", return_value="Old-PC"))

    def _loop(
        self,
        tmp: str,
        *,
        client: mock.Mock,
        snapshot: worker_control.RuntimeSnapshot | None = None,
        worker_id: str = "PC-01",
        lifecycle_dir: Path | None = None,
        interval_seconds: float = 10.0,
        status_refresh_seconds: float = 60.0,
    ) -> worker_control.WorkerControlLoop:
        self.env_patch = mock.patch.dict(os.environ, {"LOCALAPPDATA": tmp}, clear=False)
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)
        client.choice = worker_routes.RouteChoice(
            "http://lan",
            "http://tail",
            "lan",
            "verified",
            "nas-a",
            "both_paths_match",
        )
        current_snapshot = snapshot or worker_control.RuntimeSnapshot("idle", "", "", "")
        return worker_control.WorkerControlLoop(
            client=client,
            worker_id=worker_id,
            package_version=lambda: "2026.07.15.1326",
            package_path=lambda: "C:/Ambulance/WinPython_公務電腦使用包",
            execution_mode=lambda: "gui",
            snapshot=lambda: current_snapshot,
            mailbox_path=worker_health.worker_control_mailbox_path(),
            lifecycle_dir=lifecycle_dir,
            interval_seconds=interval_seconds,
            status_refresh_seconds=status_refresh_seconds,
        )

    def test_runtime_state_is_locked_and_rejects_unknown_heartbeat_state(self):
        state = worker_control.WorkerRuntimeState()
        state.set("busy", activity="case_lookup", busy_reason="querying", request_id="lookup-1")

        self.assertEqual(
            state.snapshot(),
            worker_control.RuntimeSnapshot("busy", "case_lookup", "querying", "lookup-1"),
        )
        with self.assertRaisesRegex(ValueError, "Unsupported"):
            state.set("unexpected")

    def test_control_reports_only_app_scoped_host_identity(self):
        machine = "7bf01f34-54ed-4cfa-a01d-bea576f89900"
        with tempfile.TemporaryDirectory() as tmp:
            client = mock.Mock()
            client.control.return_value = _verified_control_response()
            self._loop(tmp, client=client).run_once()
            first = client.control.call_args.args[0]
            self.assertRegex(first["host_id"], r"^[0-9a-f]{32}$")
            self.assertNotEqual(first["host_id"], machine.replace("-", ""))
            self.assertNotIn(machine, json.dumps(first))
            self.assertEqual(first["host_name"], "Old-PC")
            self.assertEqual(first["lifecycle_state"], "enabled")
            self.assertEqual(first["lifecycle_request_id"], "")
            with mock.patch("socket.gethostname", return_value="Renamed"):
                self._loop(tmp, client=client, worker_id="public-duty-pc").run_once()
            self.assertEqual(first["host_id"], client.control.call_args.args[0]["host_id"])
            with mock.patch("winreg.QueryValueEx", side_effect=OSError()):
                self._loop(tmp, client=client).run_once()
            self.assertFalse(
                {"host_id", "host_name", "lifecycle_state", "lifecycle_request_id"}
                & client.control.call_args.args[0].keys()
            )

    def _lifecycle(self, payload, action="disable", **override):
        response = _verified_control_response()
        response["lifecycle"] = {
            "worker_id": payload["worker_id"], "host_id": payload["host_id"],
            "server_id": "nas-a", "request_id": ("d" if action == "disable" else "e") * 32,
            "action": action, "process_started_at": payload["process_started_at"], **override,
        }
        return response

    def test_disable_at_idle_survives_account_change_offline_and_verified_resume(self):
        with tempfile.TemporaryDirectory() as tmp:
            shared = Path(tmp) / "shared"
            client = mock.Mock()
            client.control.side_effect = self._lifecycle
            target = dict(client=client, worker_id="public-duty-pc", lifecycle_dir=shared)
            loop = self._loop(tmp, **target)
            parallel = self._loop(str(Path(tmp) / "parallel"), **target)
            loop.run_once()
            self.assertTrue(loop.lifecycle_pending())
            self.assertFalse(loop.apply_lifecycle_if_idle(False))
            self.assertFalse(loop.lifecycle_disabled())
            self.assertTrue(loop.apply_lifecycle_if_idle(True))
            parallel.run_once()
            self.assertTrue(parallel.lifecycle_disabled())
            self.assertTrue(worker_control.lifecycle_disabled_on_startup("public-duty-pc", shared))
            self.assertFalse(worker_control.lifecycle_disabled_on_startup("sinposmart-duty-desk", shared))
            loop = self._loop(str(Path(tmp) / "account2"), **target)
            client.control.side_effect = OSError("offline")
            loop.run_once()
            self.assertTrue(loop.lifecycle_disabled())
            self.assertEqual(client.control.call_args.args[0]["lifecycle_state"], "disabled")
            self.assertEqual(client.control.call_args.args[0]["lifecycle_request_id"], "d" * 32)
            client.control.side_effect = lambda p: self._lifecycle(p, action="resume")
            loop.run_once()
            self.assertTrue(loop.lifecycle_disabled())
            self.assertFalse(loop.apply_lifecycle_if_idle(False))
            parallel.run_once()
            self.assertFalse(parallel.lifecycle_disabled())
            loop.run_once()
            self.assertEqual(client.control.call_args.args[0]["lifecycle_state"], "enabled")
            self.assertEqual(client.control.call_args.args[0]["lifecycle_request_id"], "e" * 32)
            self.assertFalse(worker_control.lifecycle_disabled_on_startup("public-duty-pc", shared))

    def test_lifecycle_requires_verified_current_request_and_exact_worker_host_process(self):
        with tempfile.TemporaryDirectory() as tmp:
            client = mock.Mock()
            client.control.side_effect = self._lifecycle
            for protected in ("sinposmart-duty-desk", "overtime-worker", "public-duty-pc-copy"):
                loop = self._loop(tmp, client=client, worker_id=protected)
                loop.run_once()
                self.assertFalse(loop.lifecycle_pending())
            loop = self._loop(tmp, client=client, worker_id="public-duty-pc")
            for override in (
                {"worker_id": "sinposmart-duty-desk"}, {"host_id": "b" * 32},
                {"process_started_at": "another-start"}, {"server_id": "nas-b"},
                {"action": "restart"}, {"request_id": "A" * 32}, {"request_id": 123},
            ):
                with self.subTest(override=override):
                    client.control.side_effect = lambda p: self._lifecycle(p, **override)
                    loop.run_once()
                    self.assertFalse(loop.lifecycle_pending())
            client.control.side_effect = lambda p: dict(self._lifecycle(p))
            loop.run_once()
            self.assertFalse(loop.lifecycle_pending())
            for bad_response in ({"ok": 1}, {"server": {"instance_id": "other"}}):
                client.control.side_effect = lambda p: worker_routes.ControlResponse(
                    {**self._lifecycle(p), **bad_response}, _verified_request_route()
                )
                loop.run_once()
                self.assertFalse(loop.lifecycle_pending())
            client.control.side_effect = self._lifecycle
            loop.run_once()
            client.choice = worker_routes.RouteChoice(
                "http://lan", "", "lan", "verified", "nas-b", "changed"
            )
            self.assertFalse(loop.apply_lifecycle_if_idle(True))

    def test_replayed_command_cannot_undo_a_more_recent_decision(self):
        with tempfile.TemporaryDirectory() as tmp:
            client = mock.Mock()
            loop = self._loop(tmp, client=client, worker_id="public-duty-pc")
            client.control.side_effect = self._lifecycle
            loop.run_once()
            self.assertTrue(loop.apply_lifecycle_if_idle(True))
            client.control.side_effect = lambda p: self._lifecycle(p, action="resume")
            loop.run_once()
            self.assertFalse(loop.apply_lifecycle_if_idle(True))
            client.control.side_effect = self._lifecycle
            loop.run_once()
            self.assertFalse(loop.apply_lifecycle_if_idle(True))

    def test_lifecycle_drops_cancelled_disconnected_and_expired_commands(self):
        with tempfile.TemporaryDirectory() as tmp:
            client = mock.Mock()
            loop = self._loop(tmp, client=client, worker_id="public-duty-pc")
            for cancelled in (OSError("offline"), lambda p: _verified_control_response()):
                client.control.side_effect = self._lifecycle
                loop.run_once()
                self.assertTrue(loop.lifecycle_pending())
                client.control.side_effect = cancelled
                loop.run_once()
                self.assertFalse(loop.apply_lifecycle_if_idle(True))
            client.control.side_effect = self._lifecycle
            with mock.patch("time.monotonic", return_value=10) as clock:
                loop.run_once()
                clock.return_value = 41
                self.assertFalse(loop.lifecycle_pending())
                self.assertFalse(loop.apply_lifecycle_if_idle(True))

    def test_lifecycle_failed_write_never_acknowledged_and_disabled_refuses_update(self):
        with tempfile.TemporaryDirectory() as tmp:
            client = mock.Mock()
            client.control.side_effect = self._lifecycle
            loop = self._loop(tmp, client=client, worker_id="public-duty-pc")
            loop.run_once()
            with mock.patch.object(worker_health, "write_json_atomic", side_effect=OSError("full")):
                self.assertFalse(loop.apply_lifecycle_if_idle(True))
            loop.run_once()
            self.assertEqual(client.control.call_args.args[0]["lifecycle_request_id"], "")
            self.assertTrue(loop.apply_lifecycle_if_idle(True))
            client.control.side_effect = lambda p: _verified_control_response(
                {"request_id": "update", "status": "pending"}
            )
            loop.run_once()
            self.assertFalse(worker_health.worker_control_mailbox_path().exists())
            self.assertIsNone(loop.pending_command())
            client.control.side_effect = lambda p: self._lifecycle(p, action="resume")
            loop.run_once()
            with mock.patch.object(worker_health, "write_json_atomic", side_effect=OSError("full")):
                self.assertTrue(loop.apply_lifecycle_if_idle(True))
            loop.run_once()
            self.assertEqual(client.control.call_args.args[0]["lifecycle_request_id"], "d" * 32)

    def test_lifecycle_marker_is_host_bound_and_invalid_marker_stays_stopped(self):
        with tempfile.TemporaryDirectory() as tmp:
            shared = Path(tmp) / "shared"
            client = mock.Mock()
            client.control.side_effect = self._lifecycle
            target = dict(client=client, worker_id="public-duty-pc", lifecycle_dir=shared)
            loop = self._loop(tmp, **target)
            loop.run_once()
            self.assertTrue(loop.apply_lifecycle_if_idle(True))
            with mock.patch("winreg.QueryValueEx", side_effect=OSError()):
                self.assertTrue(self._loop(tmp, **target).lifecycle_disabled())
            with mock.patch("winreg.QueryValueEx", return_value=("b" * 32, 1)):
                self.assertFalse(self._loop(tmp, **target).lifecycle_disabled())
            marker, = shared.glob("*.json")
            marker.write_text("{", encoding="utf-8")
            client.control.side_effect = lambda p: self._lifecycle(p, action="resume")
            loop = self._loop(tmp, **target)
            loop.run_once()
            self.assertTrue(loop.apply_lifecycle_if_idle(True))
            self.assertEqual(client.control.call_args.args[0]["lifecycle_request_id"], "")

    def test_control_loop_writes_heartbeat_before_control_and_persists_sanitized_command(self):
        with tempfile.TemporaryDirectory() as tmp:
            client = mock.Mock()
            payloads: list[dict[str, object]] = []

            def control(payload: dict[str, object]) -> dict[str, object]:
                self.assertTrue(worker_health.worker_heartbeat_path().exists())
                local_heartbeat = json.loads(
                    worker_health.worker_heartbeat_path().read_text(encoding="utf-8")
                )
                self.assertEqual(
                    local_heartbeat["process_started_at"],
                    payload["process_started_at"],
                )
                payloads.append(payload)
                return _verified_control_response(
                    {"request_id": "update-1", "status": "pending", "token": "must-not-persist"}
                )

            client.control.side_effect = control
            loop = self._loop(tmp, client=client)

            result = loop.run_once()
            loop.run_once()

            self.assertEqual(result["command"]["request_id"], "update-1")
            self.assertEqual(loop.pending_command()["request_id"], "update-1")
            persisted = json.loads(worker_health.worker_control_mailbox_path().read_text(encoding="utf-8"))
            self.assertNotIn("token", json.dumps(persisted))
            self.assertEqual(payloads[0]["process_started_at"], payloads[1]["process_started_at"])
            self.assertEqual(payloads[0]["state"], "idle")

    def test_control_loop_discards_command_without_request_route_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            client = mock.Mock()
            client.control.return_value = {
                "ok": True,
                "server": {"instance_id": "nas-a"},
                "command": {"request_id": "update-1", "status": "pending"},
            }
            loop = self._loop(tmp, client=client)

            result = loop.run_once()

            self.assertEqual(result["command"]["request_id"], "update-1")
            self.assertFalse(worker_health.worker_control_mailbox_path().exists())
            self.assertIsNone(loop.pending_command())

    def test_control_loop_discards_first_command_from_unverified_bootstrap_snapshot(self):
        instance_id = "6a04200e-e1d6-4a31-9ba5-eaf4f8d2d0dc"
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(
            os.environ,
            {"LOCALAPPDATA": tmp},
            clear=False,
        ):
            choice = worker_routes.RouteChoice(
                "http://lan",
                "",
                "lan",
                "unverified",
                instance_id,
                "single_route_unverified",
                "builtin",
            )
            client = worker_routes.WorkerControlClient(
                choice,
                request_json=mock.Mock(),
                post_json=lambda _url, _payload: {
                    "ok": True,
                    "server": {"instance_id": instance_id},
                    "command": {"request_id": "update-1", "status": "pending"},
                },
                bootstrap_url="http://lan",
                bootstrap_route_name="lan",
            )
            loop = worker_control.WorkerControlLoop(
                client=client,
                worker_id="PC-01",
                package_version=lambda: "2026.07.15.1326",
                package_path=lambda: "C:/Ambulance/WinPython",
                execution_mode=lambda: "gui",
                snapshot=lambda: worker_control.RuntimeSnapshot("idle", "", "", ""),
                mailbox_path=worker_health.worker_control_mailbox_path(),
            )

            result = loop.run_once()

            self.assertEqual(result["command"]["request_id"], "update-1")
            self.assertEqual(client.choice.identity_status, "verified")
            self.assertFalse(worker_health.worker_control_mailbox_path().exists())
            self.assertIsNone(loop.pending_command())

    def test_control_loop_sends_waiting_status_once_until_refresh_and_clears_matching_mailbox(self):
        with tempfile.TemporaryDirectory() as tmp:
            client = mock.Mock()
            client.control.return_value = _verified_control_response()
            loop = self._loop(tmp, client=client, status_refresh_seconds=3600.0)

            loop.set_remote_update_waiting("update-1", "waiting_idle", "waiting for user idle")
            loop.run_once()
            loop.run_once()

            first_payload = client.control.call_args_list[0].args[0]
            second_payload = client.control.call_args_list[1].args[0]
            self.assertEqual(first_payload["remote_update"]["request_id"], "update-1")
            self.assertNotIn("remote_update", second_payload)
            self.assertFalse(loop.clear_command("other-request"))

            loop._write_mailbox({"request_id": "update-1", "status": "pending"}, _verified_request_route())
            self.assertTrue(loop.clear_command("update-1"))
            self.assertIsNone(loop.pending_command())

    def test_control_loop_rejects_mailbox_command_from_unverified_route(self):
        with tempfile.TemporaryDirectory() as tmp:
            client = mock.Mock()
            loop = self._loop(tmp, client=client)
            worker_health.write_json_atomic(
                worker_health.worker_control_mailbox_path(),
                {
                    "command": {"request_id": "update-1", "status": "pending"},
                    "received_at": "2026-07-15T12:00:00+00:00",
                    "route": {"name": "manual", "identity_status": "unverified", "instance_id": ""},
                },
            )

            self.assertIsNone(loop.pending_command())

    def test_control_loop_rejects_mailbox_command_from_different_nas_instance(self):
        with tempfile.TemporaryDirectory() as tmp:
            client = mock.Mock()
            loop = self._loop(tmp, client=client)
            worker_health.write_json_atomic(
                worker_health.worker_control_mailbox_path(),
                {
                    "command": {"request_id": "update-1", "status": "pending"},
                    "received_at": "2026-07-15T12:00:00+00:00",
                    "route": {"name": "lan", "identity_status": "verified", "instance_id": "old-nas"},
                },
            )

            self.assertIsNone(loop.pending_command())

    def test_control_loop_clears_terminal_mailbox_even_when_route_is_unverified(self):
        with tempfile.TemporaryDirectory() as tmp:
            client = mock.Mock()
            loop = self._loop(tmp, client=client)
            mailbox_path = worker_health.worker_control_mailbox_path()
            worker_health.write_json_atomic(
                mailbox_path,
                {
                    "command": {"request_id": "update-1", "status": "failed"},
                    "received_at": "2026-07-15T12:00:00+00:00",
                    "route": {"name": "manual", "identity_status": "unverified", "instance_id": ""},
                },
            )

            self.assertIsNone(loop.pending_command())
            self.assertFalse(mailbox_path.exists())

    def test_control_loop_survives_network_failure_and_stop_interrupts_wait(self):
        with tempfile.TemporaryDirectory() as tmp:
            attempted = threading.Event()
            client = mock.Mock()

            def offline(_payload: dict[str, object]) -> None:
                attempted.set()
                raise urllib.error.URLError("offline")

            client.control.side_effect = offline
            loop = self._loop(tmp, client=client, interval_seconds=60.0)

            loop.start()
            self.assertTrue(attempted.wait(0.5))
            loop.stop(timeout_seconds=0.5)

            self.assertFalse(loop._thread.is_alive())

    def test_control_loop_stop_writes_the_current_stopping_heartbeat_locally(self):
        with tempfile.TemporaryDirectory() as tmp:
            client = mock.Mock()
            loop = self._loop(
                tmp,
                client=client,
                snapshot=worker_control.RuntimeSnapshot("stopping", "", "", ""),
            )

            loop.stop()

            heartbeat = json.loads(worker_health.worker_heartbeat_path().read_text(encoding="utf-8"))
            self.assertEqual(heartbeat["state"], "stopping")
            client.control.assert_not_called()

    def test_control_loop_serializes_mailbox_writes_with_main_thread_reads_and_clears(self):
        with tempfile.TemporaryDirectory() as tmp:
            client = mock.Mock()
            loop = self._loop(tmp, client=client)
            wrote_mailbox = threading.Event()
            original_write = worker_health.write_json_atomic

            def observe_write(path: Path, payload: dict[str, object]) -> None:
                if Path(path) == worker_health.worker_control_mailbox_path():
                    wrote_mailbox.set()
                original_write(path, payload)

            with mock.patch.object(worker_health, "write_json_atomic", side_effect=observe_write):
                with loop._mailbox_lock:
                    writer = threading.Thread(
                        target=loop._write_mailbox,
                        args=({"request_id": "update-1", "status": "pending"}, _verified_request_route()),
                    )
                    writer.start()
                    write_was_blocked = not wrote_mailbox.wait(0.1)

                writer.join(timeout=0.5)

            self.assertFalse(writer.is_alive())
            self.assertTrue(write_was_blocked)
            self.assertTrue(wrote_mailbox.is_set())

    def test_control_loop_retries_after_transient_local_heartbeat_write_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            client = mock.Mock()
            control_attempted = threading.Event()

            def control(_payload: dict[str, object]) -> dict[str, object]:
                control_attempted.set()
                return {"ok": True, "server": {"instance_id": "nas-a"}}

            client.control.side_effect = control
            loop = self._loop(tmp, client=client, interval_seconds=0.1)
            original_write = worker_health.write_json_atomic
            attempts = 0

            def flaky_write(path: Path, payload: dict[str, object]) -> None:
                nonlocal attempts
                attempts += 1
                if attempts == 1:
                    raise OSError("temporary state storage failure")
                original_write(path, payload)

            with mock.patch.object(worker_health, "write_json_atomic", side_effect=flaky_write):
                loop.start()
                self.assertTrue(control_attempted.wait(0.5))
                loop.stop(timeout_seconds=0.5)

            self.assertFalse(loop._thread.is_alive())
            self.assertGreaterEqual(attempts, 2)
            client.control.assert_called()


if __name__ == "__main__":
    unittest.main()
