from __future__ import annotations

import os
import re

from .duty_credentials import (
    LOGIN_POLICY_CIVILPOWER,
    LOGIN_POLICY_CONSUMABLES,
    LOGIN_POLICY_STANDARD,
    DutyCredential,
    task_login_credential_attempts,
)
from .models import AmbulanceReturnRequest


TASK_LOGIN_PRIORITY_LABEL = "任務司機 > 出勤人員 > 同步帳號 > 備援同步帳號"
CIVILPOWER_LOGIN_PRIORITY_LABEL = "值班人員 > 任務司機 > 出勤人員 > 同步帳號 > 備援同步帳號"
CONSUMABLES_LOGIN_PRIORITY_LABEL = "同步帳號 > 備援同步帳號 > 任務司機 > 出勤人員"
PPE_LOGIN_PRIORITY_LABEL = TASK_LOGIN_PRIORITY_LABEL


def login_audit_for_site(site_key: str, request: AmbulanceReturnRequest) -> str:
    if site_key == "duty_work_log":
        return duty_work_log_login_audit(request)
    if site_key == "vehicle_mileage":
        return vehicle_mileage_login_audit(request)
    if site_key == "fuel_record":
        return fuel_record_login_audit(request)
    if site_key == "disinfection":
        return disinfection_login_audit(request)
    if site_key == "consumables":
        return consumables_login_audit(request)
    if site_key == "volunteer_assist":
        return civilpower_login_audit(request)
    return ""


def site_login_account_summaries(request: AmbulanceReturnRequest) -> dict[str, str]:
    return {
        "duty_work_log": duty_work_log_login_summary(request),
        "vehicle_mileage": vehicle_mileage_login_summary(request),
        "fuel_record": fuel_record_login_summary(request),
        "disinfection": disinfection_login_summary(request),
        "consumables": consumables_login_summary(request),
        "volunteer_assist": civilpower_login_summary(request),
    }


def compact_login_account_summary(summary: str) -> str:
    return (
        str(summary or "")
        .replace("（任務司機優先）", "（任務司機）")
        .replace("（司機帳號優先，失敗一次改同步帳號）", "（任務司機）")
    )


def duty_work_log_login_summary(request: AmbulanceReturnRequest) -> str:
    credential, source = _ppe_login_credential_choice(request)
    if credential is None:
        return f"未取得（{TASK_LOGIN_PRIORITY_LABEL}）"
    return f"{credential_public_label(credential)}（{source}）"


def vehicle_mileage_login_summary(request: AmbulanceReturnRequest) -> str:
    credential, source = _ppe_login_credential_choice(request)
    if credential is not None:
        return f"{credential_public_label(credential)}（{source}）"
    account = os.getenv("PPE_ACCOUNT", "").strip() or os.getenv("DUTY_ACCOUNT", "").strip()
    password = os.getenv("PPE_PASSWORD", "").strip() or os.getenv("DUTY_PASSWORD", "").strip()
    if account and password:
        return f"{mask_login_account(account)}（環境設定）"
    return "未取得"


def fuel_record_login_summary(request: AmbulanceReturnRequest) -> str:
    return vehicle_mileage_login_summary(request)


def disinfection_login_summary(request: AmbulanceReturnRequest) -> str:
    credential, source = _ppe_login_credential_choice(request)
    if credential is None:
        return f"未取得（{TASK_LOGIN_PRIORITY_LABEL}）"
    return f"{credential_public_label(credential)}（{source}）"


def consumables_login_summary(request: AmbulanceReturnRequest | None = None) -> str:
    credential, source, acs_account = _acs_login_credential_choice(request)
    if credential is None:
        return f"未取得（{CONSUMABLES_LOGIN_PRIORITY_LABEL}）"
    if acs_account and credential.password:
        return f"{credential_public_label(credential, login_account=acs_account)}（{source}）"
    return f"{credential_public_label(credential)}（{source}，缺 ACS 帳號）"


def civilpower_login_summary(request: AmbulanceReturnRequest | None = None) -> str:
    if request and request.volunteer_assist:
        from .ems_consent import choose

        row = choose(request)
        return (f"{credential_public_label(row)}（已授權出勤人員）" if row else "無已授權出勤人員")
    credential, source = _portal_login_credential_choice(request)
    if credential is None:
        return f"未取得（{CIVILPOWER_LOGIN_PRIORITY_LABEL}）"
    return f"{credential_public_label(credential)}（{source}）"


def duty_work_log_login_audit(request: AmbulanceReturnRequest) -> str:
    credential, source = _ppe_login_credential_choice(request)
    if credential is None:
        return f"登入帳號：工作={TASK_LOGIN_PRIORITY_LABEL}，未取得可用帳號"
    return f"登入帳號：工作={TASK_LOGIN_PRIORITY_LABEL}，{source}，{credential_public_label(credential)}"


def vehicle_mileage_login_audit(request: AmbulanceReturnRequest) -> str:
    credential, source = _ppe_login_credential_choice(request)
    if credential is not None:
        return f"登入帳號：里程={TASK_LOGIN_PRIORITY_LABEL}，{source}，{credential_public_label(credential)}"
    account = os.getenv("PPE_ACCOUNT", "").strip() or os.getenv("DUTY_ACCOUNT", "").strip()
    password = os.getenv("PPE_PASSWORD", "").strip() or os.getenv("DUTY_PASSWORD", "").strip()
    if account and password:
        return f"登入帳號：里程={TASK_LOGIN_PRIORITY_LABEL}，環境設定，{mask_login_account(account)}"
    return f"登入帳號：里程={TASK_LOGIN_PRIORITY_LABEL}，未取得可用帳號"


def fuel_record_login_audit(request: AmbulanceReturnRequest) -> str:
    return vehicle_mileage_login_audit(request).replace("里程", "加油", 1)


def disinfection_login_audit(request: AmbulanceReturnRequest) -> str:
    credential, source = _ppe_login_credential_choice(request)
    if credential is None:
        return f"登入帳號：消毒={TASK_LOGIN_PRIORITY_LABEL}，未取得可用帳號"
    return f"登入帳號：消毒={TASK_LOGIN_PRIORITY_LABEL}，{source}，{credential_public_label(credential)}"


def consumables_login_audit(request: AmbulanceReturnRequest | None = None) -> str:
    credential, source, acs_account = _acs_login_credential_choice(request)
    if credential is None:
        return f"登入帳號：耗材={CONSUMABLES_LOGIN_PRIORITY_LABEL}，未取得可用帳號"
    if acs_account and credential.password:
        return f"登入帳號：耗材={CONSUMABLES_LOGIN_PRIORITY_LABEL}，{source}，{credential_public_label(credential, login_account=acs_account)}"
    return f"登入帳號：耗材={CONSUMABLES_LOGIN_PRIORITY_LABEL}，{source}，{credential_public_label(credential)}（缺 ACS 可用帳號）"


def civilpower_login_audit(request: AmbulanceReturnRequest | None = None) -> str:
    if request and request.volunteer_assist:
        from .ems_consent import choose

        row = choose(request)
        return "登入帳號：民力系統=" + (f"{credential_public_label(row)}（已授權出勤人員）" if row else "無已授權出勤人員")
    credential, source = _portal_login_credential_choice(request)
    if credential is None:
        return f"登入帳號：民力系統={CIVILPOWER_LOGIN_PRIORITY_LABEL}，未取得可用帳號"
    return f"登入帳號：民力系統={CIVILPOWER_LOGIN_PRIORITY_LABEL}，{source}，{credential_public_label(credential)}"


def with_login_audit(detail: str, audit: str) -> str:
    clean_detail = str(detail or "").strip()
    clean_audit = str(audit or "").strip()
    if not clean_audit or clean_audit in clean_detail:
        return clean_detail
    if clean_audit.startswith("登入帳號：耗材=") and "登入帳號：耗材=" in clean_detail:
        return clean_detail
    return f"{clean_audit}。{clean_detail}" if clean_detail else clean_audit


def _ppe_login_credential_choice(request: AmbulanceReturnRequest) -> tuple[DutyCredential | None, str]:
    attempts = task_login_credential_attempts(
        request,
        duty_password=True,
        login_policy=LOGIN_POLICY_STANDARD,
    )
    if attempts:
        return attempts[0]
    return None, ""


def _portal_login_credential_choice(
    request: AmbulanceReturnRequest | None,
) -> tuple[DutyCredential | None, str]:
    attempts = task_login_credential_attempts(
        request,
        duty_password=False,
        login_policy=LOGIN_POLICY_CIVILPOWER,
    )
    if attempts:
        return attempts[0]
    return None, ""


def _acs_login_credential_choice(
    request: AmbulanceReturnRequest | None,
) -> tuple[DutyCredential | None, str, str]:
    attempts = task_login_credential_attempts(
        request,
        duty_password=False,
        login_policy=LOGIN_POLICY_CONSUMABLES,
    )
    fallback: tuple[DutyCredential | None, str, str] = (None, "", "")
    for credential, source in attempts:
        if fallback[0] is None:
            fallback = (credential, source, "")
        acs_account = credential.id_number.strip() or (
            credential.user_id if re.fullmatch(r"[A-Za-z][0-9]{9}", credential.user_id) else ""
        )
        if acs_account and credential.password:
            return credential, source, acs_account
    return fallback


def credential_public_label(credential: DutyCredential, login_account: str = "") -> str:
    account = mask_login_account(login_account or credential.user_id)
    actor = f"{credential.actor_no}番" if credential.actor_no else ""
    name = credential.name or _name_from_display_name(
        credential.display_name,
        account=credential.user_id,
        actor_no=credential.actor_no,
    )
    identity = " ".join(item for item in (actor, name) if item).strip()
    if identity and account:
        return f"{identity} - {account}"
    return identity or account or "未填帳號"


def mask_login_account(account: str) -> str:
    text = str(account or "").strip()
    if re.fullmatch(r"[A-Za-z][0-9]{9}", text):
        return f"{text[:4]}***{text[-3:]}"
    return text


def _name_from_display_name(display_name: str, account: str = "", actor_no: str = "") -> str:
    text = str(display_name or "").strip()
    if not text:
        return ""
    for token in (account, actor_no):
        if token:
            text = text.replace(token, " ")
    text = text.replace("番", " ")
    parts = [part for part in re.split(r"[\s｜|-]+", text) if part]
    for part in reversed(parts):
        if not re.fullmatch(r"tyfd\d+|[A-Za-z][0-9]{9}|\d+", part):
            return part
    return parts[-1] if parts else ""
