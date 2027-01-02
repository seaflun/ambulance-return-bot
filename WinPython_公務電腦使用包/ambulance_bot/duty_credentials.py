from __future__ import annotations

import base64
import json
import os
import re
import threading
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Iterator


ID_NUMBER_RE = re.compile(r"^[A-Z][1289]\d{8}$", re.IGNORECASE)
LOGIN_POLICY_STANDARD = "standard"
LOGIN_POLICY_CIVILPOWER = "civilpower"
LOGIN_POLICY_CONSUMABLES = "consumables"
_LOGIN_POLICIES = frozenset(
    {
        LOGIN_POLICY_STANDARD,
        LOGIN_POLICY_CIVILPOWER,
        LOGIN_POLICY_CONSUMABLES,
    }
)
_CREDENTIAL_LOCKS_GUARD = threading.Lock()
_CREDENTIAL_LOCKS: dict[str, threading.RLock] = {}


def _credential_lock_for(path: Path) -> threading.RLock:
    key = os.path.normcase(str(path.resolve()))
    with _CREDENTIAL_LOCKS_GUARD:
        return _CREDENTIAL_LOCKS.setdefault(key, threading.RLock())


@contextmanager
def _credential_write_lock(path: Path) -> Iterator[None]:
    """Serialize saved-login read/modify/write cycles across GUI and worker processes."""

    path = Path(path)
    process_lock = _credential_lock_for(path)
    lock_path = path.with_name(f".{path.name}.lock")
    with process_lock:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with lock_path.open("a+b") as handle:
            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write(b"\0")
                handle.flush()
            handle.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
                try:
                    yield
                finally:
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:  # pragma: no cover - production writes run on Windows
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _write_json_atomic(path: Path, payload: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with temp_path.open("w", encoding="utf-8", newline="\n") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        temp_path.replace(path)
    finally:
        try:
            temp_path.unlink()
        except FileNotFoundError:
            pass


@dataclass(frozen=True, slots=True)
class DutyCredential:
    user_id: str
    password: str
    actor_no: str = ""
    display_name: str = ""
    name: str = ""
    id_number: str = ""


def load_duty_credential(
    preferred_user_ids: Iterable[str] | None = None,
    fallback_user_id: str = "",
    allow_default: bool = True,
    *,
    duty_password: bool = True,
) -> DutyCredential | None:
    preferred = _normalized_user_ids(preferred_user_ids)
    fallback = str(fallback_user_id or "").strip()

    if preferred:
        selected = _find_saved_credential(preferred, duty_password=duty_password)
        if selected is not None:
            return selected
        env_credential = _env_credential()
        if env_credential is not None and _credential_matches_any(env_credential, preferred):
            return env_credential

    if fallback:
        selected = _find_saved_credential([fallback], duty_password=duty_password)
        if selected is not None:
            return selected
        env_credential = _env_credential()
        if env_credential is not None and _credential_matches_any(env_credential, [fallback]):
            return env_credential

    if not allow_default:
        return None

    saved = load_saved_duty_work_credential() if duty_password else load_saved_duty_automation_credential()
    if saved is not None:
        return saved

    env_credential = _env_credential()
    if env_credential is not None:
        return env_credential

    return None


def load_synced_worker_credential(path: Path | None = None) -> DutyCredential | None:
    return load_saved_duty_automation_credential(path) or load_backup_synced_worker_credential(path)


def load_saved_duty_work_credential(path: Path | None = None) -> DutyCredential | None:
    return load_saved_duty_automation_credential(path, duty_password=True) or load_backup_synced_worker_credential(
        path, duty_password=True
    )


def load_backup_synced_worker_credential(
    path: Path | None = None, *, duty_password: bool = False,
) -> DutyCredential | None:
    return next((credential for credential in list_saved_duty_automation_credentials(path, duty_password=duty_password)
                 if credential.user_id.casefold() == BACKUP_SYNC_USER_ID), None)


def load_recent_synced_duty_credential(
    path: Path | None = None,
    *,
    duty_password: bool = True,
    allow_fallback: bool = True,
) -> DutyCredential | None:
    source = path or saved_login_path()
    payload = _read_saved_login_with_default_fallback(source, allow_fallback=_allow_default_saved_login_fallback(path))
    accounts = payload.get("accounts") if isinstance(payload, dict) else None
    if not isinstance(accounts, list):
        return None

    recent = str(payload.get("last_synced_user_id") or "").strip()
    selected = _select_account(accounts, recent, allow_default=False) if recent else None
    if selected is None and allow_fallback:
        selected = next((account for account in accounts if isinstance(account, dict) and not _is_locked_sync_account(account)), None)
    if selected is None:
        return None
    return _credential_from_account(selected, duty_password=duty_password)


def task_login_credential_attempts(
    request: object | None,
    *,
    duty_password: bool = True,
    login_policy: str = LOGIN_POLICY_STANDARD,
) -> list[tuple[DutyCredential, str]]:
    """Return task login candidates in the approved policy order for each target site."""

    if login_policy not in _LOGIN_POLICIES:
        raise ValueError(f"unsupported task login policy: {login_policy}")
    attempts: list[tuple[DutyCredential, str]] = []
    if login_policy == LOGIN_POLICY_CIVILPOWER:
        on_duty = load_recent_synced_duty_credential(
            duty_password=duty_password,
            allow_fallback=False,
        )
        if on_duty is not None and not is_locked_sync_credential(on_duty):
            attempts.append((on_duty, "值班人員"))

    if login_policy == LOGIN_POLICY_CONSUMABLES:
        _append_synced_task_login_credential(attempts, duty_password=duty_password)

    if request is not None:
        _append_task_login_credentials(
            attempts,
            getattr(request, "driver_duty_login_account_candidates", []) or [],
            "任務司機",
            duty_password=duty_password,
        )
        _append_task_login_credentials(
            attempts,
            getattr(request, "personnel_duty_login_account_candidates", []) or [],
            "出勤人員",
            duty_password=duty_password,
        )

    if login_policy != LOGIN_POLICY_CONSUMABLES:
        _append_synced_task_login_credential(attempts, duty_password=duty_password)
    if not attempts and login_policy != LOGIN_POLICY_CIVILPOWER:
        on_duty = load_recent_synced_duty_credential(duty_password=duty_password, allow_fallback=False)
        if on_duty is not None and not is_locked_sync_credential(on_duty):
            attempts.append((on_duty, "值班人員"))
    return _dedupe_task_login_credentials(attempts)


def _append_synced_task_login_credential(
    attempts: list[tuple[DutyCredential, str]],
    *,
    duty_password: bool,
) -> None:
    synced = load_saved_duty_work_credential() if duty_password else load_synced_worker_credential()
    if synced is not None:
        source = "備援同步帳號" if _is_backup_sync_account({"actor_no": synced.actor_no, "user_id": synced.user_id}) else "同步帳號"
        attempts.append((synced, source))
    backup = load_backup_synced_worker_credential(duty_password=duty_password)
    if backup is not None and (synced is None or backup.user_id.lower() != synced.user_id.lower()):
        attempts.append((backup, "備援同步帳號"))


def _append_task_login_credentials(
    attempts: list[tuple[DutyCredential, str]],
    candidates: Iterable[str],
    source: str,
    *,
    duty_password: bool,
) -> None:
    for candidate in candidates:
        credential = load_duty_credential(
            [candidate],
            fallback_user_id="",
            allow_default=False,
            duty_password=duty_password,
        )
        if credential is not None:
            attempts.append((credential, source))


def _dedupe_task_login_credentials(
    attempts: Iterable[tuple[DutyCredential, str]],
) -> list[tuple[DutyCredential, str]]:
    deduped: list[tuple[DutyCredential, str]] = []
    seen: set[str] = set()
    for credential, source in attempts:
        key = credential.user_id.lower()
        if not credential.user_id or key in seen:
            continue
        seen.add(key)
        deduped.append((credential, source))
    return deduped


def _env_credential() -> DutyCredential | None:
    user_id = os.getenv("DUTY_ACCOUNT", "").strip()
    password = os.getenv("DUTY_PASSWORD", "")
    if user_id and password:
        return DutyCredential(user_id=user_id, password=password)
    return None


def _find_saved_credential(user_ids: list[str], duty_password: bool = False) -> DutyCredential | None:
    credentials = list_saved_duty_automation_credentials(duty_password=duty_password)
    for user_id in user_ids:
        exact = [c for c in credentials if c.user_id.casefold() == user_id.casefold()]
        matches = exact or [c for c in credentials if _credential_matches_any(c, [user_id])]
        if len(matches) == 1:
            return matches[0]
    return None


def _credential_matches_any(credential: DutyCredential, user_ids: list[str]) -> bool:
    identities = {
        credential.user_id.lower(),
        credential.id_number.lower(),
        credential.name.lower(),
        credential.display_name.lower(),
    }
    return any(user_id.lower() in identities for user_id in user_ids)


def _normalized_user_ids(values: Iterable[str] | None) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for value in values or []:
        user_id = str(value or "").strip()
        if not user_id:
            continue
        key = user_id.lower()
        if key not in seen:
            result.append(user_id)
            seen.add(key)
    return result


def load_saved_duty_automation_credential(path: Path | None = None, duty_password: bool = False) -> DutyCredential | None:
    source = path or saved_login_path()
    payload = _read_saved_login_with_default_fallback(source, allow_fallback=_allow_default_saved_login_fallback(path))
    if not isinstance(payload, dict):
        return None

    accounts = payload.get("accounts")
    if not isinstance(accounts, list):
        return _legacy_credential(payload)

    last_selected = str(payload.get("last_selected", "") or "").strip()
    selected = _select_account(accounts, last_selected)
    if selected is None:
        return None
    password = _account_duty_password(selected) if duty_password else _account_password(selected)
    user_id = str(selected.get("user_id", "") or "").strip()
    if not user_id or not password:
        return None
    return DutyCredential(
        user_id=user_id,
        password=password,
        actor_no=str(selected.get("actor_no", "") or "").strip(),
        display_name=str(selected.get("display_name", "") or "").strip(),
        name=str(selected.get("name", "") or "").strip(),
        id_number=str(selected.get("id_number", "") or "").strip(),
    )


def list_saved_duty_automation_credentials(path: Path | None = None, duty_password: bool = False) -> list[DutyCredential]:
    source = path or saved_login_path()
    payload = _read_saved_login_with_default_fallback(source, allow_fallback=_allow_default_saved_login_fallback(path))
    if not isinstance(payload, dict):
        return []

    accounts = payload.get("accounts")
    if not isinstance(accounts, list):
        credential = _legacy_credential(payload)
        return [credential] if credential is not None else []

    credentials: list[DutyCredential] = []
    for account in accounts:
        if not isinstance(account, dict):
            continue
        credential = _credential_from_account(account, duty_password=duty_password)
        if credential is not None:
            credentials.append(credential)

    last_selected = str(payload.get("last_selected", "") or "").strip()
    if last_selected:
        credentials.sort(key=lambda item: 0 if item.user_id.casefold() == last_selected.casefold() else 1)
    return credentials


def saved_login_path() -> Path:
    configured = os.getenv("DUTY_SAVED_LOGIN_PATH", "").strip()
    if configured and saved_login_path_override_enabled():
        return Path(os.path.expandvars(configured)).expanduser()
    return default_saved_login_path()


def saved_login_path_override_enabled() -> bool:
    return os.getenv("DUTY_SAVED_LOGIN_PATH_OVERRIDE", "").strip().lower() in {"1", "true", "yes", "on"}


def _allow_default_saved_login_fallback(path: Path | None) -> bool:
    return path is None and not saved_login_path_override_enabled()


def default_saved_login_path() -> Path:
    return public_duty_package_dir() / "local_data" / "DutyAutomation" / "saved_login.json"


def public_duty_package_dir() -> Path:
    return Path(__file__).resolve().parents[1]


def legacy_localappdata_saved_login_path() -> Path:
    return Path(os.getenv("LOCALAPPDATA", str(Path.home()))) / "DutyAutomation" / "saved_login.json"


def legacy_configured_saved_login_path() -> Path | None:
    configured = os.getenv("DUTY_SAVED_LOGIN_PATH", "").strip()
    if configured:
        return Path(os.path.expandvars(configured)).expanduser()
    return None


def set_last_selected_duty_automation_credential(identifier: str, path: Path | None = None) -> Path:
    selected = str(identifier or "").strip()
    if not selected:
        raise ValueError("selected credential id is required")

    source = path or saved_login_path()
    with _credential_write_lock(source):
        payload = _read_saved_login_with_default_fallback(source, allow_fallback=_allow_default_saved_login_fallback(path), for_write=True)
        accounts = payload.get("accounts")
        if not isinstance(accounts, list):
            raise ValueError("saved credential file does not contain synced accounts")
        if _select_account(accounts, selected, allow_default=False) is None:
            raise ValueError(f"saved credential not found: {selected}")

        payload["last_selected"] = selected
        _write_json_atomic(source, payload)
    return source


def update_saved_credential_id_number(
    identifier: str,
    id_number: str,
    name: str = "",
    path: Path | None = None,
) -> Path:
    selected = str(identifier or "").strip()
    normalized_id_number = _normalize_id_number(id_number)
    if not selected:
        raise ValueError("credential identifier is required")
    if not normalized_id_number:
        raise ValueError("valid id_number is required")

    source = path or saved_login_path()
    with _credential_write_lock(source):
        payload = _read_saved_login_with_default_fallback(source, allow_fallback=_allow_default_saved_login_fallback(path), for_write=True)
        accounts = payload.get("accounts")
        if isinstance(accounts, list):
            matches = [item for item in accounts if isinstance(item, dict) and _account_matches_identifier(item, selected)]
            account = matches[0] if len(matches) == 1 else None
            if account is None:
                raise ValueError(f"saved credential not found: {selected}")
            account["id_number"] = normalized_id_number
            if name and not str(account.get("name", "") or "").strip():
                account["name"] = str(name or "").strip()
        elif _account_matches_identifier(payload, selected):
            payload["id_number"] = normalized_id_number
            if name and not str(payload.get("name", "") or "").strip():
                payload["name"] = str(name or "").strip()
        else:
            raise ValueError("saved credential file does not contain synced accounts")

        _write_json_atomic(source, payload)
    return source


def fill_missing_saved_credential_id_numbers(proposed: dict[str, str]) -> dict[str, str]:
    """Fill only empty account fields, rejecting IDs assigned to more than one account."""
    if not proposed:
        return {}
    source = saved_login_path()
    with _credential_write_lock(source):
        payload = _read_saved_login_with_default_fallback(
            source, allow_fallback=_allow_default_saved_login_fallback(None), for_write=True,
        )
        accounts = payload.get("accounts")
        if not isinstance(accounts, list):
            accounts = [payload]
        rows = [row for row in accounts if isinstance(row, dict)]
        user_ids = [str(row.get("user_id") or "").strip() for row in rows]
        occupied = {_normalize_id_number(row.get("id_number", "") or row.get("national_id", "")) for row in rows}
        numbers = [_normalize_id_number(value) for value in proposed.values()]
        saved: dict[str, str] = {}
        for row, user_id in zip(rows, user_ids):
            number = _normalize_id_number(proposed.get(user_id, ""))
            if (
                not number
                or number in occupied
                or numbers.count(number) != 1
                or str(row.get("id_number") or row.get("national_id") or "").strip()
                or user_ids.count(user_id) != 1
            ):
                continue
            row["id_number"] = number
            saved[user_id] = number
        if saved:
            _write_json_atomic(source, payload)
        return saved


def _normalize_id_number(id_number: str) -> str:
    value = str(id_number or "").strip().upper()
    return value if ID_NUMBER_RE.fullmatch(value) else ""


def _account_matches_identifier(account: dict, identifier: str) -> bool:
    selected = str(identifier or "").strip()
    if not selected:
        return False
    identities = {
        str(account.get("user_id", "") or "").strip(),
        str(account.get("id_number", "") or "").strip(),
        str(account.get("name", "") or "").strip(),
        str(account.get("display_name", "") or "").strip(),
    }
    return selected in identities


def _select_account(accounts: list[object], last_selected: str, *, allow_default: bool = True) -> dict | None:
    candidates = [account for account in accounts if isinstance(account, dict)]
    if not candidates:
        return None
    if last_selected:
        for key in ("user_id", "id_number"):
            matches = [a for a in candidates if str(a.get(key) or "").strip().casefold() == last_selected.casefold()]
            if matches:
                return matches[0] if len(matches) == 1 else None
        return None
    return candidates[0] if allow_default else None


def _legacy_credential(payload: dict) -> DutyCredential | None:
    user_id = str(payload.get("user_id", "") or "").strip()
    password = str(payload.get("password", "") or "")
    if not user_id or not password:
        return None
    return DutyCredential(
        user_id=user_id,
        password=password,
        actor_no=str(payload.get("actor_no", "") or "").strip(),
        display_name=str(payload.get("display_name", "") or "").strip(),
        name=str(payload.get("name", "") or "").strip(),
        id_number=str(payload.get("id_number", "") or "").strip(),
    )


def _credential_from_account(account: dict, duty_password: bool = False) -> DutyCredential | None:
    user_id = str(account.get("user_id", "") or "").strip()
    password = _account_duty_password(account) if duty_password else _account_password(account)
    if not user_id or not password:
        return None
    return DutyCredential(
        user_id=user_id,
        password=password,
        actor_no=str(account.get("actor_no", "") or "").strip(),
        display_name=str(account.get("display_name", "") or "").strip(),
        name=str(account.get("name", "") or "").strip(),
        id_number=str(account.get("id_number", "") or "").strip(),
    )


def save_duty_automation_credential(
    user_id: str,
    password: str,
    actor_no: str = "",
    display_name: str = "",
    name: str = "",
    id_number: str = "",
    path: Path | None = None,
) -> Path:
    return save_duty_automation_credentials(
        [
            {
                "actor_no": actor_no,
                "user_id": user_id,
                "password": password,
                "display_name": display_name,
                "name": name,
                "id_number": id_number,
            }
        ],
        last_selected=str(user_id or "").strip(),
        path=path,
    )


def save_duty_automation_credentials(
    accounts: Iterable[dict[str, object]],
    last_selected: str = "",
    last_synced: str = "",
    path: Path | None = None,
) -> Path:
    normalized_accounts: list[dict[str, str]] = []
    for account in accounts:
        normalized = _normalized_account_for_save(account)
        if normalized is not None:
            normalized_accounts.append(normalized)
    if not normalized_accounts:
        raise ValueError("at least one account with user_id and password is required")

    source = path or saved_login_path()
    with _credential_write_lock(source):
        existing = _read_saved_login_with_default_fallback(source, allow_fallback=_allow_default_saved_login_fallback(path), for_write=True)
        accounts = existing.get("accounts")
        account_list = [account for account in accounts if isinstance(account, dict)] if isinstance(accounts, list) else []

        for normalized in normalized_accounts:
            password = normalized.pop("password")
            duty_password = normalized.pop("duty_password", "")
            encrypted_password = encrypt_dpapi(password, machine_scope=True)
            if not encrypted_password:
                raise RuntimeError("Windows DPAPI is not available")
            updated = {
                **normalized,
                "password_dpapi": encrypted_password,
            }
            if duty_password:
                encrypted_duty_password = encrypt_dpapi(duty_password, machine_scope=True)
                if not encrypted_duty_password:
                    raise RuntimeError("Windows DPAPI is not available")
                updated["duty_password_dpapi"] = encrypted_duty_password
            _upsert_account(account_list, updated)

        selected = str(last_selected or "").strip()
        if not selected:
            selected = normalized_accounts[0]["user_id"]
        elif (len(normalized_accounts) == 1 and selected == normalized_accounts[0]["actor_no"]
              and not any(str(a.get("user_id") or "").strip().casefold() == selected.casefold() for a in account_list)):
            # A legacy single-account save may still supply its own number. Persist only the ID.
            selected = normalized_accounts[0]["user_id"]

        payload = {
            "last_selected": selected,
            "accounts": account_list,
        }
        recent = str(last_synced or existing.get("last_synced_user_id") or "").strip()
        if recent:
            payload["last_synced_user_id"] = recent
        _write_json_atomic(source, payload)
    return source


def credential_sync_accounts_from_payload(payload: dict[str, object]) -> list[dict[str, object]]:
    accounts_payload = payload.get("accounts")
    if isinstance(accounts_payload, list):
        accounts = [account for account in accounts_payload if isinstance(account, dict)]
    else:
        accounts = [payload]
    return [
        account
        for account in accounts
        if str(account.get("user_id") or "").strip() and str(account.get("password") or "")
    ]


def select_credential_sync_account(accounts: list[dict[str, object]], payload: dict[str, object]) -> dict[str, object] | None:
    if not accounts:
        return None
    user_id = str(payload.get("user_id") or "").strip().casefold()
    name = str(payload.get("name") or "").strip()
    actor_no = str(payload.get("actor_no") or "").strip()
    if user_id:
        matches = [a for a in accounts if str(a.get("user_id") or "").strip().casefold() == user_id]
    elif name:
        matches = [a for a in accounts if str(a.get("name") or "").strip() == name]
    elif actor_no:
        # Only older senders without a stable ID or name use the number within this batch.
        matches = [a for a in accounts if str(a.get("actor_no") or "").strip() == actor_no]
    else:
        return accounts[0]
    return matches[0] if len(matches) == 1 else None


def save_credential_sync_payload(payload: dict[str, object], path: Path | None = None) -> tuple[str, str, Path, int] | None:
    accounts = credential_sync_accounts_from_payload(payload)
    selected = select_credential_sync_account(accounts, payload)
    if selected is None:
        return None
    last_synced = str(selected.get("user_id") or selected.get("actor_no") or "").strip()
    last_selected = stable_synced_account_selection(accounts, path=path) or last_synced
    saved_path = save_duty_automation_credentials(accounts, last_selected=last_selected, last_synced=last_synced, path=path)
    synced = load_synced_worker_credential(saved_path)
    if synced is not None:
        user_id = synced.user_id
        password = synced.password
    else:
        stable_selected = select_credential_sync_account(accounts, {"user_id": last_selected}) or selected
        user_id = str(stable_selected.get("user_id") or "").strip()
        password = str(stable_selected.get("password") or "")
    if not user_id or not password:
        return None
    os.environ["DUTY_ACCOUNT"] = user_id
    os.environ["DUTY_PASSWORD"] = password
    return user_id, password, saved_path, len(accounts)


def stable_synced_account_selection(accounts: list[dict[str, object]], path: Path | None = None) -> str:
    source = path or saved_login_path()
    existing_payload = _read_saved_login_with_default_fallback(source, allow_fallback=_allow_default_saved_login_fallback(path))
    existing_accounts = existing_payload.get("accounts")
    existing_account_list = list(existing_accounts) if isinstance(existing_accounts, list) else []
    candidates = [account for account in [*accounts, *existing_account_list] if isinstance(account, dict)]
    for backup in (False, True):
        for account in candidates:
            if _is_locked_sync_account(account) and _is_backup_sync_account(account) == backup:
                return str(account.get("user_id") or account.get("actor_no") or "").strip()
    return ""


PRIMARY_SYNC_USER_ID = "tyfd01510"
BACKUP_SYNC_USER_ID = "tyfd00788"


def _is_locked_sync_account(account: dict[str, object]) -> bool:
    return str(account.get("user_id") or "").strip().casefold() in (PRIMARY_SYNC_USER_ID, BACKUP_SYNC_USER_ID)


def _is_backup_sync_account(account: dict[str, object]) -> bool:
    return str(account.get("user_id") or "").strip().casefold() == BACKUP_SYNC_USER_ID


def is_locked_sync_credential(credential: DutyCredential) -> bool:
    return credential.user_id.strip().casefold() in (PRIMARY_SYNC_USER_ID, BACKUP_SYNC_USER_ID)


def _normalized_account_for_save(account: dict[str, object]) -> dict[str, str] | None:
    user_id = str(account.get("user_id", "") or "").strip()
    password = str(account.get("password", "") or "")
    if not user_id or not password:
        return None
    duty_password = _first_account_value(account, "duty_password", "work_password", "work_log_password")
    actor_no = str(account.get("actor_no", "") or "").strip()
    display_name = str(account.get("display_name", "") or "").strip()
    name = str(account.get("name", "") or "").strip()
    if not name:
        name = _name_from_display_name(display_name, account=user_id, actor_no=actor_no)
    return {
        "actor_no": actor_no,
        "user_id": user_id,
        "password": password,
        "duty_password": duty_password,
        "display_name": display_name,
        "name": name,
        "id_number": str(account.get("id_number", "") or "").strip(),
    }


def _name_from_display_name(display_name: str, account: str = "", actor_no: str = "") -> str:
    text = str(display_name or "").strip()
    if not text:
        return ""
    text = re.sub(r"^\s*\d+\s*番\s*", "", text).strip()
    account_text = str(account or "").strip()
    actor_text = str(actor_no or "").strip()
    if account_text and text.lower() == account_text.lower():
        return ""
    if actor_text and text == actor_text:
        return ""
    return text


def _upsert_account(account_list: list[dict], updated: dict[str, str]) -> None:
    user_id = updated["user_id"].casefold()
    for index, account in enumerate(account_list):
        if str(account.get("user_id") or "").strip().casefold() == user_id:
            account_list[index] = _merge_existing_account_fields(account, updated)
            return
    account_list.append(updated)


def _merge_existing_account_fields(existing: dict, updated: dict[str, str]) -> dict[str, str]:
    merged = dict(updated)
    for key in ("actor_no", "display_name", "name", "id_number", "duty_password_dpapi"):
        current = str(merged.get(key, "") or "").strip()
        previous = str(existing.get(key, "") or "").strip()
        if not current and previous:
            merged[key] = previous
    return merged


def _read_saved_login(path: Path, *, for_write: bool = False) -> dict:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        if for_write:
            raise ValueError("saved credential file is unreadable; original file was preserved") from exc
        return {}
    if not isinstance(payload, dict) and for_write:
        raise ValueError("saved credential file is invalid; original file was preserved")
    if isinstance(payload, dict) and for_write and "accounts" in payload:
        accounts = payload["accounts"]
        if not isinstance(accounts, list) or any(not isinstance(account, dict) for account in accounts):
            raise ValueError("saved credential accounts are invalid; original file was preserved")
    return payload if isinstance(payload, dict) else {}


def _read_saved_login_with_default_fallback(path: Path, allow_fallback: bool, *, for_write: bool = False) -> dict:
    payload = _read_saved_login(path, for_write=for_write)
    if payload or not allow_fallback:
        return payload

    legacy_path = legacy_localappdata_saved_login_path()
    if legacy_path.resolve() == path.resolve():
        return payload
    return _read_saved_login(legacy_path, for_write=for_write)


def _account_password(account: dict) -> str:
    encrypted = str(account.get("password_dpapi", "") or "")
    if encrypted:
        return decrypt_dpapi(encrypted)
    return str(account.get("password", "") or "")


def _account_duty_password(account: dict) -> str:
    encrypted = _first_account_value(account, "duty_password_dpapi", "work_password_dpapi", "work_log_password_dpapi")
    if encrypted:
        return decrypt_dpapi(encrypted)
    password = _first_account_value(account, "duty_password", "work_password", "work_log_password")
    return password or _account_password(account)


def _first_account_value(account: dict, *keys: str) -> str:
    for key in keys:
        value = str(account.get(key, "") or "")
        if value:
            return value
    return ""


def encrypt_dpapi(password: str, *, machine_scope: bool = False) -> str:
    flags = 0x4 if machine_scope else 0  # CRYPTPROTECT_LOCAL_MACHINE
    try:
        import win32crypt

        encrypted = win32crypt.CryptProtectData(password.encode("utf-8"), "SinpoSmart credential sync", None, None, None, flags)
    except Exception:
        encrypted = _encrypt_dpapi_ctypes(password.encode("utf-8"), flags=flags)
        if not encrypted:
            return ""
    return base64.b64encode(encrypted).decode("ascii")


def decrypt_dpapi(encrypted_password: str) -> str:
    try:
        encrypted = base64.b64decode(encrypted_password, validate=True)
    except (ValueError, TypeError):
        return ""
    try:
        import win32crypt

        _, decrypted = win32crypt.CryptUnprotectData(encrypted, None, None, None, 0)
    except Exception:
        decrypted = _decrypt_dpapi_ctypes(encrypted)
        if not decrypted:
            return ""
    try:
        return decrypted.decode("utf-8")
    except UnicodeDecodeError:
        return ""


def _encrypt_dpapi_ctypes(data: bytes, *, flags: int = 0) -> bytes:
    return _crypt_dpapi_ctypes(data, protect=True, flags=flags)


def _decrypt_dpapi_ctypes(data: bytes) -> bytes:
    return _crypt_dpapi_ctypes(data, protect=False)


def _crypt_dpapi_ctypes(data: bytes, protect: bool, *, flags: int = 0, entropy: bytes = b"") -> bytes:
    if os.name != "nt":
        return b""
    try:
        import ctypes
        from ctypes import wintypes

        class DATA_BLOB(ctypes.Structure):
            _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_byte))]

        crypt32 = ctypes.windll.crypt32
        kernel32 = ctypes.windll.kernel32
        source = ctypes.create_string_buffer(data)
        blob_in = DATA_BLOB(len(data), ctypes.cast(source, ctypes.POINTER(ctypes.c_byte)))
        blob_out = DATA_BLOB()
        if protect:
            ok = crypt32.CryptProtectData(
                ctypes.byref(blob_in),
                "SinpoSmart ambulance credential sync",
                None,
                None,
                None,
                flags,
                ctypes.byref(blob_out),
            )
        else:
            extra = ctypes.create_string_buffer(entropy)
            binding = DATA_BLOB(len(entropy), ctypes.cast(extra, ctypes.POINTER(ctypes.c_byte)))
            ok = crypt32.CryptUnprotectData(
                ctypes.byref(blob_in),
                None,
                ctypes.byref(binding) if entropy else None,
                None,
                None,
                flags,
                ctypes.byref(blob_out),
            )
        if not ok:
            return b""
        try:
            return ctypes.string_at(blob_out.pbData, blob_out.cbData)
        finally:
            kernel32.LocalFree(blob_out.pbData)
    except Exception:
        return b""
