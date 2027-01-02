"""救護 Worker 逐車回報、接續登打與案件狀態彙整。"""

from __future__ import annotations

from .models import AmbulanceReturnRequest
from .vehicle_reconciliation import VEHICLE_RECORD_SKIPPED


def site_update_context_from_payload(payload: dict[str, object], site_key: str) -> dict[str, object] | None:
    site_statuses = payload.get("site_statuses")
    if not isinstance(site_statuses, dict):
        return None
    site = site_statuses.get(site_key)
    if not isinstance(site, dict):
        return None
    context = site.get("update_context")
    return context if isinstance(context, dict) else None


def site_update_context_from_embedded_task(
    task: dict[str, object],
    site_key: str,
) -> dict[str, object] | None:
    payload = task.get("_worker_payload")
    return site_update_context_from_payload(payload, site_key) if isinstance(payload, dict) else None


def site_vehicle_results_from_payload(payload: dict[str, object], site_key: str) -> dict[str, dict[str, str]]:
    site_statuses = payload.get("site_statuses")
    if not isinstance(site_statuses, dict):
        return {}
    site = site_statuses.get(site_key)
    if not isinstance(site, dict) or not isinstance(site.get("vehicle_results"), dict):
        return {}
    return {
        str(key): {str(field): str(value or "") for field, value in dict(result).items()}
        for key, result in site["vehicle_results"].items()
        if isinstance(result, dict)
    }


def site_vehicle_results_from_embedded_task(
    task: dict[str, object],
    site_key: str,
) -> dict[str, dict[str, str]]:
    payload = task.get("_worker_payload")
    return site_vehicle_results_from_payload(payload, site_key) if isinstance(payload, dict) else {}


def site_vehicle_reconciliation_from_payload(
    payload: dict[str, object],
    site_key: str,
) -> dict[str, object]:
    site_statuses = payload.get("site_statuses")
    if not isinstance(site_statuses, dict):
        return {}
    site = site_statuses.get(site_key)
    if not isinstance(site, dict):
        return {}
    reconciliation = site.get("vehicle_reconciliation")
    return dict(reconciliation) if isinstance(reconciliation, dict) else {}


def site_vehicle_reconciliation_from_embedded_task(
    task: dict[str, object],
    site_key: str,
) -> dict[str, object]:
    payload = task.get("_worker_payload")
    return site_vehicle_reconciliation_from_payload(payload, site_key) if isinstance(payload, dict) else {}


def _vehicle_specific_update_context(
    update_context: dict[str, object] | None,
    vehicle_request: AmbulanceReturnRequest,
    vehicle_index: int,
) -> dict[str, object] | None:
    if not isinstance(update_context, dict):
        return None
    context = dict(update_context)
    context["vehicle_index"] = int(vehicle_index)
    context["vehicle_key"] = str(vehicle_request.vehicle or "").strip() or f"{vehicle_index}車"
    return context


def _vehicle_result_key(request: AmbulanceReturnRequest, index: int) -> str:
    vehicle = str(request.vehicle or "").strip()
    return vehicle or f"{index}車"


def _vehicle_result_is_complete(result: object) -> bool:
    return isinstance(result, dict) and _site_is_complete(str(result.get("status") or ""))


def _aggregate_worker_vehicle_status(
    site_key: str,
    vehicle_requests: list[AmbulanceReturnRequest],
    results: dict[str, dict[str, str]],
) -> str:
    statuses = []
    for index, vehicle_request in enumerate(vehicle_requests, start=1):
        result = results.get(_vehicle_result_key(vehicle_request, index)) or {}
        if not isinstance(result, dict):
            result = dict(result)
        statuses.append(str(result.get("status") or ""))
    if not statuses or any(not status for status in statuses):
        return f"{site_key}_failed"
    if any("vehicle_candidate" in status for status in statuses):
        return f"{site_key}_vehicle_candidate_available"
    if any("waiting_confirmation" in status for status in statuses):
        return f"{site_key}_waiting_confirmation"
    if any("failed" in status or "error" in status for status in statuses):
        return f"{site_key}_failed"
    if VEHICLE_RECORD_SKIPPED in statuses and all(
        status == VEHICLE_RECORD_SKIPPED or _site_is_complete(status) for status in statuses
    ):
        return f"{site_key}_vehicle_pending"
    if all(_site_is_complete(status) for status in statuses):
        return f"{site_key}_saved"
    return statuses[-1]


def _site_is_complete(status: str) -> bool:
    value = str(status or "")
    return value == "completed_by_user" or value.endswith("_saved")
