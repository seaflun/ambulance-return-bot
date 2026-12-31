import json
import os
import tempfile
import threading
import unittest
from unittest.mock import patch
from pathlib import Path

import ambulance_bot.duty_credentials as duty_credentials_module
from ambulance_bot.duty_credentials import (
    credential_sync_accounts_from_payload,
    decrypt_dpapi,
    encrypt_dpapi,
    list_saved_duty_automation_credentials,
    load_duty_credential,
    load_saved_duty_automation_credential,
    load_synced_worker_credential,
    saved_login_path,
    save_credential_sync_payload,
    save_duty_automation_credentials,
    save_duty_automation_credential,
    select_credential_sync_account,
    set_last_selected_duty_automation_credential,
    task_login_credential_attempts,
)


class DutyCredentialTests(unittest.TestCase):
    def test_reassigned_number_never_selects_the_other_account(self):
        from ambulance_bot import duty_credentials as dc
        rows=[dict(user_id="new",actor_no="9"),dict(user_id="old",actor_no="10")]
        self.assertIs(dc.select_credential_sync_account(rows,dict(user_id="OLD",actor_no="9")),rows[1])
        self.assertIsNone(dc.select_credential_sync_account(rows,dict(user_id="missing",actor_no="9")))
        self.assertIsNone(dc.select_credential_sync_account(rows+[dict(user_id="other",actor_no="9")],dict(actor_no="9")))
        self.assertIsNone(dc.select_credential_sync_account(rows+[rows[1]],dict(user_id="old")))
        dc._upsert_account(rows,dict(user_id="OLD",actor_no="11"))
        self.assertEqual([r["actor_no"] for r in rows],["9","11"])

    def test_name_beats_stale_number_in_legacy_sync(self):
        rows = [dict(user_id="new", actor_no="9", name="乙員"),
                dict(user_id="old", actor_no="10", name="甲員")]
        legacy = dict(name="甲員", actor_no="9")
        self.assertIs(select_credential_sync_account(rows, legacy), rows[1])
        self.assertIsNone(select_credential_sync_account(rows + [rows[1]], legacy))
        self.assertIsNone(select_credential_sync_account(rows, dict(legacy, name="丙員")))

    def test_number_and_ambiguous_names_cannot_resolve_login(self):
        from unittest.mock import patch
        from ambulance_bot import duty_credentials as dc
        rows=[dc.DutyCredential(user_id=uid,password="mock",actor_no=no,name="甲員")
              for uid,no in (("old","10"),("new","9"))]
        with patch.object(dc,"list_saved_duty_automation_credentials",return_value=rows):
            self.assertIsNone(dc._find_saved_credential(["9"]))
            self.assertIsNone(dc._find_saved_credential(["甲員"]))
            self.assertIs(dc._find_saved_credential(["OLD"]),rows[0])

    def test_reassigned_primary_and_backup_numbers_do_not_grant_priority(self):
        from ambulance_bot import duty_credentials as dc
        for no in ("8","19"):
            self.assertFalse(dc._is_locked_sync_account(dict(user_id="unrelated",actor_no=no)))

    def test_sync_and_task_login_can_use_current_account_without_default_sync_accounts(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
            "DUTY_SAVED_LOGIN_PATH": str(Path(tmp) / "saved_login.json"),
            "DUTY_SAVED_LOGIN_PATH_OVERRIDE": "1",
        }):
            result = save_credential_sync_payload(
                {"actor_no": "18", "user_id": "fixture18", "password": "fixture-password"}
            )
            self.assertIsNotNone(result)
            for policy in ("standard", "consumables", "civilpower"):
                with self.subTest(policy=policy):
                    attempts = task_login_credential_attempts(None, login_policy=policy)
                    self.assertEqual([credential.actor_no for credential, _ in attempts], ["18"])

    def test_recent_duty_account_remains_available_after_a_windows_account_change(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
            "DUTY_SAVED_LOGIN_PATH": str(Path(tmp) / "saved_login.json"),
            "DUTY_SAVED_LOGIN_PATH_OVERRIDE": "1",
        }):
            save_credential_sync_payload({"accounts": [
                {"actor_no": "8", "user_id": duty_credentials_module.PRIMARY_SYNC_USER_ID, "password": "fixture-primary"},
                {"actor_no": "19", "user_id": duty_credentials_module.BACKUP_SYNC_USER_ID, "password": "fixture-backup"},
            ]})
            save_credential_sync_payload(
                {"actor_no": "18", "user_id": "fixture18", "password": "fixture-current"}
            )
            attempts = task_login_credential_attempts(None, login_policy="consumables", duty_password=False)
            self.assertEqual([credential.actor_no for credential, _ in attempts], ["8", "19"])

            decrypt = duty_credentials_module.decrypt_dpapi

            def decrypt_as_new_user(encrypted):
                password = decrypt(encrypted)
                return "" if password in {"fixture-primary", "fixture-backup"} else password

            with patch.object(duty_credentials_module, "decrypt_dpapi", side_effect=decrypt_as_new_user):
                attempts = task_login_credential_attempts(None, login_policy="standard")
                self.assertEqual([(credential.actor_no, source) for credential, source in attempts],
                                 [("18", "值班人員")])

    def test_saved_worker_credential_uses_machine_scope_for_both_passwords(self):
        from types import SimpleNamespace
        from unittest.mock import Mock

        protect = Mock(return_value=b"fixture")
        with tempfile.TemporaryDirectory() as tmp, patch.dict(
            "sys.modules", {"win32crypt": SimpleNamespace(CryptProtectData=protect)}
        ):
            path = Path(tmp) / "saved_login.json"
            save_duty_automation_credentials([
                {"user_id": "fixture18", "password": "fixture-password", "duty_password": "fixture-duty-password"},
            ], path=path)
        self.assertEqual([call.args[-1] for call in protect.call_args_list], [0x4, 0x4])

    def test_single_personnel_sync_preserves_both_sync_passwords(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ):
            path = Path(tmp) / "saved_login.json"
            save_duty_automation_credentials([
                {"actor_no": "8", "user_id": duty_credentials_module.PRIMARY_SYNC_USER_ID, "password": "primary-new"},
                {"actor_no": "19", "user_id": "tyfd00788", "password": "backup-new"},
            ], last_selected=duty_credentials_module.PRIMARY_SYNC_USER_ID, path=path)
            save_credential_sync_payload({"actor_no": "12", "user_id": "driver12", "password": "driver-new"}, path=path)
            self.assertEqual({c.user_id: c.password for c in list_saved_duty_automation_credentials(path)}, {
                duty_credentials_module.PRIMARY_SYNC_USER_ID: "primary-new", "tyfd00788": "backup-new", "driver12": "driver-new",
            })
            self.assertEqual(load_synced_worker_credential(path).user_id, duty_credentials_module.PRIMARY_SYNC_USER_ID)

    def test_backup_sync_follows_primary_before_consumables_task_people(self):
        from types import SimpleNamespace

        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
            "DUTY_SAVED_LOGIN_PATH": str(Path(tmp) / "saved_login.json"),
            "DUTY_SAVED_LOGIN_PATH_OVERRIDE": "1",
        }):
            save_duty_automation_credentials([
                {"actor_no": "19", "user_id": "tyfd00788", "password": "backup-test"},
                {"actor_no": "8", "user_id": "user8", "password": "primary-test"},
                {"actor_no": "12", "user_id": "driver12", "password": "driver-test"},
            ], last_selected="user8")
            request = SimpleNamespace(driver_duty_login_account_candidates=["driver12"],
                                      personnel_duty_login_account_candidates=[])
            for policy, expected in (
                ("consumables", [("user8", "同步帳號"), ("tyfd00788", "備援同步帳號"), ("driver12", "任務司機")]),
                ("standard", [("driver12", "任務司機"), ("user8", "同步帳號"), ("tyfd00788", "備援同步帳號")]),
            ):
                with self.subTest(policy=policy):
                    self.assertEqual([(c.user_id, source) for c, source in
                                      task_login_credential_attempts(request, login_policy=policy)], expected)

    def test_syncing_only_backup_preserves_primary_password_and_selection(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ):
            path = Path(tmp) / "saved_login.json"
            save_duty_automation_credentials([
                {"actor_no": "8", "user_id": duty_credentials_module.PRIMARY_SYNC_USER_ID, "password": "primary-new"},
                {"actor_no": "19", "user_id": "tyfd00788", "password": "backup-old"},
            ], last_selected=duty_credentials_module.PRIMARY_SYNC_USER_ID, path=path)
            result = save_credential_sync_payload({"actor_no": "19", "user_id": "tyfd00788",
                                                   "password": "backup-new"}, path=path)
            self.assertEqual(result[0:2], (duty_credentials_module.PRIMARY_SYNC_USER_ID, "primary-new"))
            self.assertEqual({c.user_id: c.password for c in list_saved_duty_automation_credentials(path)},
                             {duty_credentials_module.PRIMARY_SYNC_USER_ID: "primary-new", "tyfd00788": "backup-new"})

    def test_backup_can_initialize_sync_and_primary_takes_priority_when_added(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ):
            path = Path(tmp) / "saved_login.json"
            result = save_credential_sync_payload({"actor_no": "19", "user_id": "tyfd00788",
                                                   "password": "backup-test"}, path=path)
            self.assertIsNotNone(result)
            self.assertEqual(load_synced_worker_credential(path).user_id, "tyfd00788")
            save_credential_sync_payload({"actor_no": "8", "user_id": duty_credentials_module.PRIMARY_SYNC_USER_ID,
                                           "password": "primary-test"}, path=path)
            self.assertEqual(load_synced_worker_credential(path).user_id, duty_credentials_module.PRIMARY_SYNC_USER_ID)

    def test_concurrent_credential_updates_are_serialized_without_losing_accounts(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "saved_login.json"
            save_duty_automation_credential("base-user", "base-pass", path=path)
            original_write = duty_credentials_module._write_json_atomic
            first_at_write = threading.Event()
            release_first = threading.Event()
            second_at_write = threading.Event()
            errors: list[BaseException] = []

            def gated_write(target, payload):
                if threading.current_thread().name == "credential-first":
                    first_at_write.set()
                    if not release_first.wait(2):
                        raise TimeoutError("test did not release first credential writer")
                elif threading.current_thread().name == "credential-second":
                    second_at_write.set()
                return original_write(target, payload)

            def save(user_id: str, password: str) -> None:
                try:
                    save_duty_automation_credential(user_id, password, path=path)
                except BaseException as exc:  # pragma: no cover - asserted below
                    errors.append(exc)

            with patch.object(duty_credentials_module, "_write_json_atomic", side_effect=gated_write):
                first = threading.Thread(
                    target=save,
                    args=("first-user", "first-pass"),
                    name="credential-first",
                )
                second = threading.Thread(
                    target=save,
                    args=("second-user", "second-pass"),
                    name="credential-second",
                )
                first.start()
                self.assertTrue(first_at_write.wait(1))
                second.start()
                serialized = not second_at_write.wait(0.1)
                try:
                    release_first.set()
                    first.join(2)
                    second.join(2)
                finally:
                    release_first.set()

            self.assertTrue(serialized)
            self.assertFalse(first.is_alive())
            self.assertFalse(second.is_alive())
            self.assertEqual(errors, [])
            saved = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(
                {str(item.get("user_id") or "") for item in saved.get("accounts", [])},
                {"base-user", "first-user", "second-user"},
            )

    def test_failed_atomic_replace_preserves_existing_saved_credentials(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "saved_login.json"
            save_duty_automation_credential("existing-user", "existing-pass", path=path)
            original = path.read_bytes()

            with patch.object(Path, "replace", side_effect=OSError("replace failed")):
                with self.assertRaises(OSError):
                    save_duty_automation_credential("new-user", "new-pass", path=path)

            self.assertEqual(path.read_bytes(), original)
            self.assertEqual(list(path.parent.glob(f".{path.name}.*.tmp")), [])

    def test_loads_legacy_saved_login(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "saved_login.json"
            path.write_text(
                json.dumps({"actor_no": "8", "user_id": "user", "password": "pass"}),
                encoding="utf-8",
            )

            credential = load_saved_duty_automation_credential(path)

        self.assertIsNotNone(credential)
        assert credential is not None
        self.assertEqual(credential.user_id, "user")
        self.assertEqual(credential.password, "pass")
        self.assertEqual(credential.actor_no, "8")

    def test_loads_last_selected_account(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "saved_login.json"
            path.write_text(
                json.dumps(
                    {
                        "last_selected": "user2",
                        "accounts": [
                            {"actor_no": "8", "user_id": "user1", "password": "pass1"},
                            {"actor_no": "12", "user_id": "user2", "password": "pass2"},
                        ],
                    }
                ),
                encoding="utf-8",
            )

            credential = load_saved_duty_automation_credential(path)

        self.assertIsNotNone(credential)
        assert credential is not None
        self.assertEqual(credential.user_id, "user2")
        self.assertEqual(credential.password, "pass2")

    def test_lists_synced_accounts_with_last_selected_first(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "saved_login.json"
            path.write_text(
                json.dumps(
                    {
                        "last_selected": "user2",
                        "accounts": [
                            {"actor_no": "8", "user_id": "user1", "password": "pass1"},
                            {"actor_no": "12", "user_id": "user2", "password": "pass2"},
                        ],
                    }
                ),
                encoding="utf-8",
            )

            credentials = list_saved_duty_automation_credentials(path)

        self.assertEqual([item.user_id for item in credentials], ["user2", "user1"])
        self.assertEqual(credentials[0].password, "pass2")

    def test_saves_synced_credential_for_local_machine(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "saved_login.json"

            saved_path = save_duty_automation_credential(
                "synced-user",
                "synced-pass",
                actor_no="15",
                display_name="15番 synced-user",
                name="測試員",
                id_number="B123017532",
                path=path,
            )
            credential = load_saved_duty_automation_credential(saved_path)

        self.assertIsNotNone(credential)
        assert credential is not None
        self.assertEqual(credential.user_id, "synced-user")
        self.assertEqual(credential.password, "synced-pass")
        self.assertEqual(credential.actor_no, "15")
        self.assertEqual(credential.name, "測試員")
        self.assertEqual(credential.id_number, "B123017532")

    def test_saves_multiple_synced_credentials(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "saved_login.json"

            saved_path = save_duty_automation_credentials(
                [
                    {
                        "actor_no": "8",
                        "user_id": "user8",
                        "password": "pass8",
                        "display_name": "8番 曾彥綸",
                        "name": "曾彥綸",
                        "id_number": "B123017532",
                    },
                    {
                        "actor_no": "9",
                        "user_id": "user9",
                        "password": "pass9",
                        "display_name": "9番 某某",
                        "name": "某某",
                        "id_number": "",
                    },
                ],
                last_selected="user8",
                path=path,
            )
            credentials = list_saved_duty_automation_credentials(saved_path)

        self.assertEqual([item.user_id for item in credentials], ["user8", "user9"])
        self.assertEqual(credentials[0].display_name, "8番 曾彥綸")
        self.assertEqual(credentials[0].name, "曾彥綸")
        self.assertEqual(credentials[0].id_number, "B123017532")

    def test_sync_update_preserves_existing_identity_fields_when_incoming_values_are_blank(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "saved_login.json"

            save_duty_automation_credentials(
                [
                    {
                        "actor_no": "8",
                        "user_id": "tyfd01510",
                        "password": "old-pass",
                        "display_name": "8番 曾彥綸",
                        "name": "曾彥綸",
                        "id_number": "B123017532",
                    }
                ],
                last_selected="tyfd01510",
                path=path,
            )
            save_duty_automation_credentials(
                [
                    {
                        "actor_no": "8",
                        "user_id": "tyfd01510",
                        "password": "new-pass",
                        "display_name": "",
                        "name": "",
                        "id_number": "",
                    }
                ],
                last_selected="tyfd01510",
                path=path,
            )

            credential = load_synced_worker_credential(path)

        self.assertIsNotNone(credential)
        assert credential is not None
        self.assertEqual(credential.password, "new-pass")
        self.assertEqual(credential.display_name, "8番 曾彥綸")
        self.assertEqual(credential.name, "曾彥綸")
        self.assertEqual(credential.id_number, "B123017532")

    def test_credential_sync_accounts_from_payload_selects_requested_account(self):
        payload = {
            "user_id": "user9",
            "accounts": [
                {"actor_no": "8", "user_id": "user8", "password": "pass8"},
                {"actor_no": "9", "user_id": "user9", "password": "pass9"},
                {"actor_no": "10", "user_id": "missing-pass"},
            ],
        }

        accounts = credential_sync_accounts_from_payload(payload)
        selected = select_credential_sync_account(accounts, payload)

        self.assertEqual([item["user_id"] for item in accounts], ["user8", "user9"])
        self.assertIsNotNone(selected)
        assert selected is not None
        self.assertEqual(selected["user_id"], "user9")

    def test_save_credential_sync_payload_keeps_stable_synced_account_in_environment(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "saved_login.json"
            previous_account = os.environ.get("DUTY_ACCOUNT")
            previous_password = os.environ.get("DUTY_PASSWORD")
            try:
                payload = {
                    "actor_no": "9",
                    "accounts": [
                        {"actor_no": "8", "user_id": duty_credentials_module.PRIMARY_SYNC_USER_ID, "password": "pass8"},
                        {"actor_no": "9", "user_id": "user9", "password": "pass9"},
                    ],
                }

                result = save_credential_sync_payload(payload, path=path)
                credential = load_synced_worker_credential(path)
                synced_env_account = os.environ.get("DUTY_ACCOUNT")
                synced_env_password = os.environ.get("DUTY_PASSWORD")
            finally:
                if previous_account is None:
                    os.environ.pop("DUTY_ACCOUNT", None)
                else:
                    os.environ["DUTY_ACCOUNT"] = previous_account
                if previous_password is None:
                    os.environ.pop("DUTY_PASSWORD", None)
                else:
                    os.environ["DUTY_PASSWORD"] = previous_password

        self.assertIsNotNone(result)
        assert result is not None
        user_id, password, saved_path, count = result
        self.assertEqual(user_id, duty_credentials_module.PRIMARY_SYNC_USER_ID)
        self.assertEqual(password, "pass8")
        self.assertEqual(saved_path, path)
        self.assertEqual(count, 2)
        self.assertEqual(synced_env_account, duty_credentials_module.PRIMARY_SYNC_USER_ID)
        self.assertEqual(synced_env_password, "pass8")
        self.assertIsNotNone(credential)
        assert credential is not None
        self.assertEqual(credential.user_id, duty_credentials_module.PRIMARY_SYNC_USER_ID)
        self.assertEqual(credential.password, "pass8")

    def test_single_incoming_account_does_not_replace_existing_synced_account(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "saved_login.json"
            previous_account = os.environ.get("DUTY_ACCOUNT")
            previous_password = os.environ.get("DUTY_PASSWORD")
            try:
                save_duty_automation_credentials(
                    [{"actor_no": "8", "user_id": duty_credentials_module.PRIMARY_SYNC_USER_ID, "password": "pass8"}],
                    last_selected=duty_credentials_module.PRIMARY_SYNC_USER_ID,
                    path=path,
                )
                result = save_credential_sync_payload(
                    {"actor_no": "9", "user_id": "user9", "password": "pass9"},
                    path=path,
                )
                credential = load_synced_worker_credential(path)
                saved_accounts = list_saved_duty_automation_credentials(path=path)
                synced_env_account = os.environ.get("DUTY_ACCOUNT")
            finally:
                if previous_account is None:
                    os.environ.pop("DUTY_ACCOUNT", None)
                else:
                    os.environ["DUTY_ACCOUNT"] = previous_account
                if previous_password is None:
                    os.environ.pop("DUTY_PASSWORD", None)
                else:
                    os.environ["DUTY_PASSWORD"] = previous_password

        self.assertIsNotNone(result)
        assert result is not None
        self.assertEqual(result[0], duty_credentials_module.PRIMARY_SYNC_USER_ID)
        self.assertEqual(synced_env_account, duty_credentials_module.PRIMARY_SYNC_USER_ID)
        self.assertIsNotNone(credential)
        assert credential is not None
        self.assertEqual(credential.user_id, duty_credentials_module.PRIMARY_SYNC_USER_ID)
        self.assertEqual({item.user_id for item in saved_accounts}, {duty_credentials_module.PRIMARY_SYNC_USER_ID, "user9"})

    def test_single_incoming_account_without_password_is_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "saved_login.json"
            previous_account = os.environ.get("DUTY_ACCOUNT")
            previous_password = os.environ.get("DUTY_PASSWORD")
            try:
                result = save_credential_sync_payload(
                    {"actor_no": "9", "user_id": "user9", "password": ""},
                    path=path,
                )
                credential = load_synced_worker_credential(path)
                synced_env_account = os.environ.get("DUTY_ACCOUNT")
            finally:
                if previous_account is None:
                    os.environ.pop("DUTY_ACCOUNT", None)
                else:
                    os.environ["DUTY_ACCOUNT"] = previous_account
                if previous_password is None:
                    os.environ.pop("DUTY_PASSWORD", None)
                else:
                    os.environ["DUTY_PASSWORD"] = previous_password

        self.assertIsNone(result)
        self.assertIsNone(credential)
        self.assertNotEqual(synced_env_account, "user9")

    def test_saves_synced_credential_derives_name_without_repeating_account(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "saved_login.json"

            save_duty_automation_credentials(
                [
                    {"actor_no": "8", "user_id": "tyfd01510", "password": "pass", "display_name": "8番 tyfd01510"},
                    {"actor_no": "9", "user_id": "user9", "password": "pass", "display_name": "9番 測試員"},
                ],
                path=path,
            )
            credentials = list_saved_duty_automation_credentials(path)

        self.assertEqual(credentials[0].name, "")
        self.assertEqual(credentials[1].name, "測試員")

    def test_saves_synced_credential_without_duplicate_account(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "saved_login.json"

            save_duty_automation_credential("synced-user", "old-pass", actor_no="15", path=path)
            save_duty_automation_credential("synced-user", "new-pass", actor_no="15", path=path)
            payload = json.loads(path.read_text(encoding="utf-8"))
            credential = load_saved_duty_automation_credential(path)

        self.assertEqual(len(payload["accounts"]), 1)
        self.assertIsNotNone(credential)
        assert credential is not None
        self.assertEqual(credential.password, "new-pass")

    @unittest.skipIf(os.name != "nt", "Windows DPAPI fallback only runs on Windows")
    def test_dpapi_falls_back_when_win32crypt_is_missing(self):
        real_import = __import__

        def fake_import(name, *args, **kwargs):
            if name == "win32crypt":
                raise ImportError("missing win32crypt")
            return real_import(name, *args, **kwargs)

        with patch("builtins.__import__", fake_import):
            encrypted = encrypt_dpapi("secret-pass")
            decrypted = decrypt_dpapi(encrypted)

        self.assertTrue(encrypted)
        self.assertEqual(decrypted, "secret-pass")

    def test_saved_login_path_ignores_env_without_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            previous_path = os.environ.get("DUTY_SAVED_LOGIN_PATH")
            previous_override = os.environ.get("DUTY_SAVED_LOGIN_PATH_OVERRIDE")
            previous_local = os.environ.get("LOCALAPPDATA")
            try:
                os.environ["DUTY_SAVED_LOGIN_PATH"] = str(Path(tmp) / "stale" / "saved_login.json")
                os.environ.pop("DUTY_SAVED_LOGIN_PATH_OVERRIDE", None)
                os.environ["LOCALAPPDATA"] = str(Path(tmp) / "local")

                expected = (
                    Path(duty_credentials_module.__file__).resolve().parents[1]
                    / "local_data"
                    / "DutyAutomation"
                    / "saved_login.json"
                )
                self.assertEqual(saved_login_path(), expected)
            finally:
                if previous_path is None:
                    os.environ.pop("DUTY_SAVED_LOGIN_PATH", None)
                else:
                    os.environ["DUTY_SAVED_LOGIN_PATH"] = previous_path
                if previous_override is None:
                    os.environ.pop("DUTY_SAVED_LOGIN_PATH_OVERRIDE", None)
                else:
                    os.environ["DUTY_SAVED_LOGIN_PATH_OVERRIDE"] = previous_override
                if previous_local is None:
                    os.environ.pop("LOCALAPPDATA", None)
                else:
                    os.environ["LOCALAPPDATA"] = previous_local

    def test_default_saved_login_migrates_legacy_localappdata_account_on_save(self):
        with tempfile.TemporaryDirectory() as tmp:
            package_path = Path(tmp) / "package" / "local_data" / "DutyAutomation" / "saved_login.json"
            legacy_path = Path(tmp) / "local" / "DutyAutomation" / "saved_login.json"
            legacy_path.parent.mkdir(parents=True)
            legacy_path.write_text(
                json.dumps(
                    {
                        "last_selected": duty_credentials_module.PRIMARY_SYNC_USER_ID,
                        "accounts": [
                            {"actor_no": "8", "user_id": duty_credentials_module.PRIMARY_SYNC_USER_ID, "password": "pass8"},
                        ],
                    }
                ),
                encoding="utf-8",
            )
            previous_path = os.environ.get("DUTY_SAVED_LOGIN_PATH")
            previous_override = os.environ.get("DUTY_SAVED_LOGIN_PATH_OVERRIDE")
            previous_local = os.environ.get("LOCALAPPDATA")
            previous_account = os.environ.get("DUTY_ACCOUNT")
            previous_password = os.environ.get("DUTY_PASSWORD")
            try:
                os.environ.pop("DUTY_SAVED_LOGIN_PATH", None)
                os.environ.pop("DUTY_SAVED_LOGIN_PATH_OVERRIDE", None)
                os.environ["LOCALAPPDATA"] = str(Path(tmp) / "local")
                with patch.object(duty_credentials_module, "default_saved_login_path", return_value=package_path):
                    loaded = duty_credentials_module.load_synced_worker_credential()
                    result = duty_credentials_module.save_credential_sync_payload(
                        {"actor_no": "9", "user_id": "user9", "password": "pass9"}
                    )
                    migrated = duty_credentials_module.load_synced_worker_credential()
                    saved_accounts = duty_credentials_module.list_saved_duty_automation_credentials()
                    package_path_exists = package_path.exists()
            finally:
                if previous_path is None:
                    os.environ.pop("DUTY_SAVED_LOGIN_PATH", None)
                else:
                    os.environ["DUTY_SAVED_LOGIN_PATH"] = previous_path
                if previous_override is None:
                    os.environ.pop("DUTY_SAVED_LOGIN_PATH_OVERRIDE", None)
                else:
                    os.environ["DUTY_SAVED_LOGIN_PATH_OVERRIDE"] = previous_override
                if previous_local is None:
                    os.environ.pop("LOCALAPPDATA", None)
                else:
                    os.environ["LOCALAPPDATA"] = previous_local
                if previous_account is None:
                    os.environ.pop("DUTY_ACCOUNT", None)
                else:
                    os.environ["DUTY_ACCOUNT"] = previous_account
                if previous_password is None:
                    os.environ.pop("DUTY_PASSWORD", None)
                else:
                    os.environ["DUTY_PASSWORD"] = previous_password

        self.assertIsNotNone(loaded)
        assert loaded is not None
        self.assertEqual(loaded.user_id, duty_credentials_module.PRIMARY_SYNC_USER_ID)
        self.assertIsNotNone(result)
        assert result is not None
        self.assertEqual(result[0], duty_credentials_module.PRIMARY_SYNC_USER_ID)
        self.assertEqual(result[2], package_path)
        self.assertTrue(package_path_exists)
        self.assertIsNotNone(migrated)
        assert migrated is not None
        self.assertEqual(migrated.user_id, duty_credentials_module.PRIMARY_SYNC_USER_ID)
        self.assertEqual({item.user_id for item in saved_accounts}, {duty_credentials_module.PRIMARY_SYNC_USER_ID, "user9"})

    def test_saved_login_path_override_expands_environment_variables(self):
        with tempfile.TemporaryDirectory() as tmp:
            previous_path = os.environ.get("DUTY_SAVED_LOGIN_PATH")
            previous_override = os.environ.get("DUTY_SAVED_LOGIN_PATH_OVERRIDE")
            previous_root = os.environ.get("AMBULANCE_TEST_LOGIN_ROOT")
            try:
                os.environ["AMBULANCE_TEST_LOGIN_ROOT"] = tmp
                os.environ["DUTY_SAVED_LOGIN_PATH"] = r"%AMBULANCE_TEST_LOGIN_ROOT%\DutyAutomation\saved_login.json"
                os.environ["DUTY_SAVED_LOGIN_PATH_OVERRIDE"] = "1"

                self.assertEqual(saved_login_path(), Path(tmp) / "DutyAutomation" / "saved_login.json")
            finally:
                if previous_path is None:
                    os.environ.pop("DUTY_SAVED_LOGIN_PATH", None)
                else:
                    os.environ["DUTY_SAVED_LOGIN_PATH"] = previous_path
                if previous_override is None:
                    os.environ.pop("DUTY_SAVED_LOGIN_PATH_OVERRIDE", None)
                else:
                    os.environ["DUTY_SAVED_LOGIN_PATH_OVERRIDE"] = previous_override
                if previous_root is None:
                    os.environ.pop("AMBULANCE_TEST_LOGIN_ROOT", None)
                else:
                    os.environ["AMBULANCE_TEST_LOGIN_ROOT"] = previous_root

    def test_load_duty_credential_prefers_synced_account_over_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "saved_login.json"
            previous_path = os.environ.get("DUTY_SAVED_LOGIN_PATH")
            previous_override = os.environ.get("DUTY_SAVED_LOGIN_PATH_OVERRIDE")
            previous_account = os.environ.get("DUTY_ACCOUNT")
            previous_password = os.environ.get("DUTY_PASSWORD")
            try:
                os.environ["DUTY_SAVED_LOGIN_PATH"] = str(path)
                os.environ["DUTY_SAVED_LOGIN_PATH_OVERRIDE"] = "1"
                os.environ["DUTY_ACCOUNT"] = "env-user"
                os.environ["DUTY_PASSWORD"] = "env-pass"
                save_duty_automation_credentials(
                    [
                        {"actor_no": "8", "user_id": "synced-user", "password": "synced-pass"},
                    ],
                    last_selected="synced-user",
                    path=path,
                )

                credential = load_duty_credential()
                selected = load_synced_worker_credential()
            finally:
                if previous_path is None:
                    os.environ.pop("DUTY_SAVED_LOGIN_PATH", None)
                else:
                    os.environ["DUTY_SAVED_LOGIN_PATH"] = previous_path
                if previous_override is None:
                    os.environ.pop("DUTY_SAVED_LOGIN_PATH_OVERRIDE", None)
                else:
                    os.environ["DUTY_SAVED_LOGIN_PATH_OVERRIDE"] = previous_override
                if previous_account is None:
                    os.environ.pop("DUTY_ACCOUNT", None)
                else:
                    os.environ["DUTY_ACCOUNT"] = previous_account
                if previous_password is None:
                    os.environ.pop("DUTY_PASSWORD", None)
                else:
                    os.environ["DUTY_PASSWORD"] = previous_password

        self.assertIsNotNone(credential)
        self.assertIsNotNone(selected)
        assert credential is not None
        assert selected is not None
        self.assertEqual(credential.user_id, "synced-user")
        self.assertEqual(selected.user_id, "synced-user")

    def test_load_duty_credential_prefers_saved_personnel_match(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "saved_login.json"
            previous_path = os.environ.get("DUTY_SAVED_LOGIN_PATH")
            previous_override = os.environ.get("DUTY_SAVED_LOGIN_PATH_OVERRIDE")
            try:
                os.environ["DUTY_SAVED_LOGIN_PATH"] = str(path)
                os.environ["DUTY_SAVED_LOGIN_PATH_OVERRIDE"] = "1"
                save_duty_automation_credentials(
                    [
                        {"actor_no": "8", "user_id": "tyfd00008", "password": "personnel-pass"},
                        {"actor_no": "15", "user_id": "tyfd01510", "password": "selected-pass"},
                    ],
                    last_selected="tyfd01510",
                    path=path,
                )

                credential = load_duty_credential(["tyfd00008"])
            finally:
                if previous_path is None:
                    os.environ.pop("DUTY_SAVED_LOGIN_PATH", None)
                else:
                    os.environ["DUTY_SAVED_LOGIN_PATH"] = previous_path
                if previous_override is None:
                    os.environ.pop("DUTY_SAVED_LOGIN_PATH_OVERRIDE", None)
                else:
                    os.environ["DUTY_SAVED_LOGIN_PATH_OVERRIDE"] = previous_override

        self.assertIsNotNone(credential)
        assert credential is not None
        self.assertEqual(credential.user_id, "tyfd00008")
        self.assertEqual(credential.password, "personnel-pass")

    def test_load_duty_credential_respects_preferred_order_over_last_selected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "saved_login.json"
            previous_path = os.environ.get("DUTY_SAVED_LOGIN_PATH")
            previous_override = os.environ.get("DUTY_SAVED_LOGIN_PATH_OVERRIDE")
            try:
                os.environ["DUTY_SAVED_LOGIN_PATH"] = str(path)
                os.environ["DUTY_SAVED_LOGIN_PATH_OVERRIDE"] = "1"
                save_duty_automation_credentials(
                    [
                        {"actor_no": "21", "name": "張家和", "user_id": "tyfd01317", "password": "selected-pass"},
                        {"actor_no": "12", "name": "王昱勛", "user_id": "tyfd01987", "password": "driver-pass"},
                    ],
                    last_selected="tyfd01317",
                    path=path,
                )

                credential = load_duty_credential(["tyfd01987", "tyfd01317"])
            finally:
                if previous_path is None:
                    os.environ.pop("DUTY_SAVED_LOGIN_PATH", None)
                else:
                    os.environ["DUTY_SAVED_LOGIN_PATH"] = previous_path
                if previous_override is None:
                    os.environ.pop("DUTY_SAVED_LOGIN_PATH_OVERRIDE", None)
                else:
                    os.environ["DUTY_SAVED_LOGIN_PATH_OVERRIDE"] = previous_override

        self.assertIsNotNone(credential)
        assert credential is not None
        self.assertEqual(credential.user_id, "tyfd01987")
        self.assertEqual(credential.name, "王昱勛")

    def test_task_login_credentials_follow_site_specific_priorities(self):
        from ambulance_bot.models import AmbulanceReturnRequest

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "saved_login.json"
            previous_path = os.environ.get("DUTY_SAVED_LOGIN_PATH")
            previous_override = os.environ.get("DUTY_SAVED_LOGIN_PATH_OVERRIDE")
            try:
                os.environ["DUTY_SAVED_LOGIN_PATH"] = str(path)
                os.environ["DUTY_SAVED_LOGIN_PATH_OVERRIDE"] = "1"
                save_duty_automation_credentials(
                    [
                        {"actor_no": "8", "name": "同步帳號", "user_id": "tyfd00008", "password": "sync-pass"},
                        {"actor_no": "7", "name": "值班人員", "user_id": "tyfd00007", "password": "on-duty-pass"},
                        {"actor_no": "12", "name": "任務司機", "user_id": "tyfd00012", "password": "driver-pass"},
                        {"actor_no": "21", "name": "出勤人員", "user_id": "tyfd00021", "password": "personnel-pass"},
                    ],
                    last_selected="tyfd00008",
                    last_synced="tyfd00007",
                    path=path,
                )
                request = AmbulanceReturnRequest(
                    task_id="priority-test",
                    created_at=__import__("datetime").datetime.now(),
                    raw_text="",
                    driver="任務司機",
                    personnel=["任務司機", "出勤人員"],
                    personnel_accounts=["tyfd00012", "tyfd00021"],
                )

                expected_attempts = {
                    "standard": [
                        ("tyfd00012", "任務司機"),
                        ("tyfd00021", "出勤人員"),
                        ("tyfd00008", "同步帳號"),
                    ],
                    "civilpower": [
                        ("tyfd00007", "值班人員"),
                        ("tyfd00012", "任務司機"),
                        ("tyfd00021", "出勤人員"),
                        ("tyfd00008", "同步帳號"),
                    ],
                    "consumables": [
                        ("tyfd00008", "同步帳號"),
                        ("tyfd00012", "任務司機"),
                        ("tyfd00021", "出勤人員"),
                    ],
                }
                actual_attempts = {
                    login_policy: [
                        (credential.user_id, source)
                        for credential, source in task_login_credential_attempts(
                            request,
                            duty_password=False,
                            login_policy=login_policy,
                        )
                    ]
                    for login_policy in expected_attempts
                }
            finally:
                if previous_path is None:
                    os.environ.pop("DUTY_SAVED_LOGIN_PATH", None)
                else:
                    os.environ["DUTY_SAVED_LOGIN_PATH"] = previous_path
                if previous_override is None:
                    os.environ.pop("DUTY_SAVED_LOGIN_PATH_OVERRIDE", None)
                else:
                    os.environ["DUTY_SAVED_LOGIN_PATH_OVERRIDE"] = previous_override

        self.assertEqual(actual_attempts, expected_attempts)

    def test_task_login_credentials_never_labels_locked_sync_account_as_on_duty(self):
        from ambulance_bot.models import AmbulanceReturnRequest

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "saved_login.json"
            previous_path = os.environ.get("DUTY_SAVED_LOGIN_PATH")
            previous_override = os.environ.get("DUTY_SAVED_LOGIN_PATH_OVERRIDE")
            try:
                os.environ["DUTY_SAVED_LOGIN_PATH"] = str(path)
                os.environ["DUTY_SAVED_LOGIN_PATH_OVERRIDE"] = "1"
                save_duty_automation_credentials(
                    [
                        {"actor_no": "8", "name": "同步帳號", "user_id": "tyfd01510", "password": "sync-pass"},
                        {"actor_no": "12", "name": "任務司機", "user_id": "tyfd00012", "password": "driver-pass"},
                    ],
                    last_selected="tyfd01510",
                    last_synced="tyfd01510",
                    path=path,
                )
                request = AmbulanceReturnRequest(
                    task_id="locked-sync-priority-test",
                    created_at=__import__("datetime").datetime.now(),
                    raw_text="",
                    driver="任務司機",
                    personnel=["任務司機"],
                    personnel_accounts=["tyfd00012"],
                )

                attempts = task_login_credential_attempts(
                    request,
                    duty_password=False,
                    login_policy="civilpower",
                )
            finally:
                if previous_path is None:
                    os.environ.pop("DUTY_SAVED_LOGIN_PATH", None)
                else:
                    os.environ["DUTY_SAVED_LOGIN_PATH"] = previous_path
                if previous_override is None:
                    os.environ.pop("DUTY_SAVED_LOGIN_PATH_OVERRIDE", None)
                else:
                    os.environ["DUTY_SAVED_LOGIN_PATH_OVERRIDE"] = previous_override

        self.assertEqual(
            [(credential.user_id, source) for credential, source in attempts],
            [("tyfd00012", "任務司機"), ("tyfd01510", "同步帳號")],
        )

    def test_load_duty_credential_can_match_driver_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "saved_login.json"
            previous_path = os.environ.get("DUTY_SAVED_LOGIN_PATH")
            previous_override = os.environ.get("DUTY_SAVED_LOGIN_PATH_OVERRIDE")
            try:
                os.environ["DUTY_SAVED_LOGIN_PATH"] = str(path)
                os.environ["DUTY_SAVED_LOGIN_PATH_OVERRIDE"] = "1"
                save_duty_automation_credentials(
                    [
                        {"actor_no": "8", "name": "曾彥綸", "user_id": "tyfd01510", "password": "selected-pass"},
                        {"actor_no": "12", "name": "王昱勛", "user_id": "tyfd01987", "password": "driver-pass"},
                    ],
                    last_selected="tyfd01510",
                    path=path,
                )

                credential = load_duty_credential(["王昱勛"])
            finally:
                if previous_path is None:
                    os.environ.pop("DUTY_SAVED_LOGIN_PATH", None)
                else:
                    os.environ["DUTY_SAVED_LOGIN_PATH"] = previous_path
                if previous_override is None:
                    os.environ.pop("DUTY_SAVED_LOGIN_PATH_OVERRIDE", None)
                else:
                    os.environ["DUTY_SAVED_LOGIN_PATH_OVERRIDE"] = previous_override

        self.assertIsNotNone(credential)
        assert credential is not None
        self.assertEqual(credential.user_id, "tyfd01987")
        self.assertEqual(credential.name, "王昱勛")

    def test_load_duty_credential_prefers_personnel_id_before_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "saved_login.json"
            previous_path = os.environ.get("DUTY_SAVED_LOGIN_PATH")
            previous_override = os.environ.get("DUTY_SAVED_LOGIN_PATH_OVERRIDE")
            try:
                os.environ["DUTY_SAVED_LOGIN_PATH"] = str(path)
                os.environ["DUTY_SAVED_LOGIN_PATH_OVERRIDE"] = "1"
                save_duty_automation_credentials(
                    [
                        {
                            "actor_no": "8",
                            "user_id": "tyfd00008",
                            "password": "personnel-pass",
                            "id_number": "B123017532",
                        },
                        {"actor_no": "15", "user_id": "tyfd01510", "password": "fallback-pass"},
                    ],
                    last_selected="tyfd01510",
                    path=path,
                )

                credential = load_duty_credential(["B123017532"], fallback_user_id="tyfd01510")
            finally:
                if previous_path is None:
                    os.environ.pop("DUTY_SAVED_LOGIN_PATH", None)
                else:
                    os.environ["DUTY_SAVED_LOGIN_PATH"] = previous_path
                if previous_override is None:
                    os.environ.pop("DUTY_SAVED_LOGIN_PATH_OVERRIDE", None)
                else:
                    os.environ["DUTY_SAVED_LOGIN_PATH_OVERRIDE"] = previous_override

        self.assertIsNotNone(credential)
        assert credential is not None
        self.assertEqual(credential.user_id, "tyfd00008")
        self.assertEqual(credential.password, "personnel-pass")

    def test_duty_credential_uses_separate_work_password_when_available(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "saved_login.json"
            previous_path = os.environ.get("DUTY_SAVED_LOGIN_PATH")
            previous_override = os.environ.get("DUTY_SAVED_LOGIN_PATH_OVERRIDE")
            try:
                os.environ["DUTY_SAVED_LOGIN_PATH"] = str(path)
                os.environ["DUTY_SAVED_LOGIN_PATH_OVERRIDE"] = "1"
                save_duty_automation_credentials(
                    [
                        {
                            "actor_no": "8",
                            "user_id": "tyfd01510",
                            "password": "portal-pass",
                            "duty_password": "work-pass",
                        }
                    ],
                    last_selected="tyfd01510",
                    path=path,
                )

                portal_credential = load_synced_worker_credential()
                duty_credential = load_duty_credential()
            finally:
                if previous_path is None:
                    os.environ.pop("DUTY_SAVED_LOGIN_PATH", None)
                else:
                    os.environ["DUTY_SAVED_LOGIN_PATH"] = previous_path
                if previous_override is None:
                    os.environ.pop("DUTY_SAVED_LOGIN_PATH_OVERRIDE", None)
                else:
                    os.environ["DUTY_SAVED_LOGIN_PATH_OVERRIDE"] = previous_override

        self.assertIsNotNone(portal_credential)
        self.assertIsNotNone(duty_credential)
        assert portal_credential is not None
        assert duty_credential is not None
        self.assertEqual(portal_credential.password, "portal-pass")
        self.assertEqual(duty_credential.password, "work-pass")

    def test_set_last_selected_changes_synced_worker_credential(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "saved_login.json"
            save_duty_automation_credentials(
                [
                    {"actor_no": "8", "user_id": "user8", "password": "pass8"},
                    {"actor_no": "9", "user_id": "user9", "password": "pass9"},
                ],
                last_selected="user8",
                path=path,
            )

            set_last_selected_duty_automation_credential("user9", path=path)
            credential = load_synced_worker_credential(path)

        self.assertIsNotNone(credential)
        assert credential is not None
        self.assertEqual(credential.user_id, "user9")


if __name__ == "__main__":
    unittest.main()
