from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any, Optional
import uuid

from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.db.models import AuditLog, DocumentRequest, ExtractedTransaction
from backend.app.db.schemas import RequestStatus
from backend.app.graph.state import DocumentState


def to_json_safe(obj: Any) -> Any:
    """Recursively convert Decimal/date/UUID objects to JSON-serializable primitives."""
    if isinstance(obj, Decimal):
        return str(obj)
    if isinstance(obj, (date, datetime)):
        return obj.isoformat()
    if isinstance(obj, uuid.UUID):
        return str(obj)
    if isinstance(obj, dict):
        return {str(k): to_json_safe(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [to_json_safe(item) for item in obj]
    return obj


def _to_uuid(value: str | uuid.UUID | None) -> Optional[uuid.UUID]:
    if value is None:
        return None
    if isinstance(value, uuid.UUID):
        return value
    return uuid.UUID(str(value))


async def route_node(
    state: DocumentState,
    *,
    db_session: Optional[AsyncSession] = None,
) -> DocumentState:
    """Node 8: Route to VERIFIED or NEEDS_REVIEW and persist transactions & audit logs."""
    new_state: DocumentState = dict(state)
    errors = list(new_state.get("errors", []))
    has_new_vendor = bool(new_state.get("has_unresolved_new_vendor", False))
    extracted_txns = list(new_state.get("extracted_transactions", []))
    canonical_data = dict(new_state.get("canonical_data") or {})

    if len(errors) == 0 and not has_new_vendor:
        final_status = RequestStatus.VERIFIED.value
    else:
        final_status = RequestStatus.NEEDS_REVIEW.value

    request_uuid = _to_uuid(new_state.get("request_id"))
    safe_errors = to_json_safe(errors)
    safe_canonical = to_json_safe(canonical_data)

    if db_session is not None and request_uuid is not None:
        doc_req = await db_session.get(DocumentRequest, request_uuid)
        if doc_req is not None:
            doc_req.status = final_status
            doc_req.error_codes = safe_errors
            doc_req.canonical_payload = safe_canonical

        await db_session.execute(
            delete(ExtractedTransaction).where(
                ExtractedTransaction.request_id == request_uuid
            )
        )
        for txn in extracted_txns:
            mapped_id = _to_uuid(txn.get("mapped_ledger_id"))
            db_session.add(
                ExtractedTransaction(
                    request_id=request_uuid,
                    txn_hash=str(txn.get("txn_hash") or ""),
                    canonical_json=to_json_safe(txn.get("canonical_json") or {}),
                    mapped_ledger_id=mapped_id,
                    is_new_vendor=bool(txn.get("is_new_vendor", False)),
                )
            )

        db_session.add(
            AuditLog(
                request_id=request_uuid,
                action=f"ROUTED_{final_status}",
                actor="node_route",
                details={
                    "status": final_status,
                    "error_count": len(errors),
                    "has_unresolved_new_vendor": has_new_vendor,
                    "transaction_count": len(extracted_txns),
                },
            )
        )
        await db_session.flush()

    audit_events = list(new_state.get("audit_events", []))
    audit_events.append(
        {
            "action": f"ROUTED_{final_status}",
            "actor": "node_route",
            "details": {
                "status": final_status,
                "error_count": len(errors),
                "has_unresolved_new_vendor": has_new_vendor,
            },
        }
    )

    new_state["status"] = final_status
    new_state["halt"] = False
    new_state["audit_events"] = audit_events
    return new_state
