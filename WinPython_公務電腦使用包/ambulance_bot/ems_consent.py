"""Read the desktop's per-user approval for EMS volunteer entries only."""
import hashlib
import hmac
import os
from pathlib import Path
import re
import struct
import time

from . import duty_credentials as dc
from .models import parse_account_list, parse_list


def _folder():
    return Path(os.environ["LOCALAPPDATA"]) / "SinpoSmart" / "EmsCivilpower"


def _factor(account):
    account = account.strip().lower()
    if not re.fullmatch("tyfd[0-9]{5,8}", account):
        return None
    binding = hashlib.sha256(b"SinpoSmart/PersonalOA/v1\0" + account.encode("ascii")).digest()
    grant = _folder() / (binding.hex() + ".dpapi")
    try:
        if not grant.is_file() or grant.stat().st_size > 8192:
            return None
        raw = grant.read_bytes()
        payload = dc._crypt_dpapi_ctypes(raw, False, flags=1, entropy=b"EMS-Civilpower-v1:" + binding)
        path = Path(payload[32:].decode("utf8"))
        if (not path.is_absolute() or not re.fullmatch("[A-Za-z]:", path.drive)
                or path.name != "personal_oa_" + binding.hex() + ".dpapi"
                or path.resolve() != path or path.stat().st_nlink != 1 or path.stat().st_size > 4096):
            return None
        data = path.read_bytes()
        if (hashlib.sha256(data).digest() != payload[:32]
                or hashlib.sha256(binding + data[32:]).digest() != data[:32]):
            return None
        key = dc._crypt_dpapi_ctypes(data[32:], False, flags=1, entropy=binding)
        if 10 <= len(key) <= 64 and grant.read_bytes() == raw and path.read_bytes() == data:
            return key
    except (OSError, ValueError, RuntimeError):
        pass
    return None


def _active_console():
    import ctypes

    kernel = ctypes.windll.kernel32
    current = ctypes.c_ulong()
    return (kernel.ProcessIdToSessionId(kernel.GetCurrentProcessId(), ctypes.byref(current))
            and current.value == kernel.WTSGetActiveConsoleSessionId())


def eligible():
    try:
        if not _folder().is_dir() or not _active_console():
            return []
        duty = dc.load_recent_synced_duty_credential(duty_password=False, allow_fallback=False)
        rows = dc.list_saved_duty_automation_credentials(duty_password=False)
        return [r for r in rows if r.name.strip() and r.password and not dc.is_locked_sync_credential(r)
                and (not duty or duty.user_id.lower() != r.user_id.lower())
                and sum(other.name.strip() == r.name.strip() for other in rows) == 1
                and _factor(r.user_id)]
    except Exception:
        return []


def _token(name, identifier):
    return hashlib.sha256((name.strip() + ":" + identifier.strip().lower()).encode()).hexdigest()


def _tokens(row):
    return {_token(row.name, value) for value in ("", row.user_id, row.id_number, row.actor_no) if value is not None}


def status_tokens():
    return sorted({token for row in eligible() for token in _tokens(row)})


def crew(request):
    def field(key):
        return request.get(key) if isinstance(request, dict) else getattr(request, key, None)

    if (field("service_type") or "ems") != "ems":
        return []
    names = parse_list(field("personnel"))
    if isinstance(field("personnel"), list) and len(names) != len(field("personnel")):
        return []
    accounts = parse_account_list(field("personnel_accounts") or field("personnel_hidden_raw"))
    if accounts and len(accounts) != len(names):
        return []
    pairs = list(zip(names, accounts or [""] * len(names)))
    return [_token(n, a) for n, a in sorted(pairs, key=lambda item: item[0] != field("driver"))
            if n.strip() and names.count(n) == 1]


def choose(request):
    rows = eligible()
    return next((row for token in crew(request) for row in rows if token in _tokens(row)), None)


def authorized(request, account):
    row = choose(request)
    return row is not None and row.user_id == account


def code(request, account):
    key = _factor(account) if authorized(request, account) else None
    if not key:
        raise PermissionError("救護民力授權已失效。")
    digest = hmac.digest(key, struct.pack(">Q", int(time.time()) // 30), "sha1")
    value = struct.unpack_from(">I", digest, digest[-1] & 15)[0] & 0x7fffffff
    return f"{value % 1_000_000:06d}"
