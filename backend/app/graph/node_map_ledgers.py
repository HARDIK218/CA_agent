from __future__ import annotations

from datetime import date
from decimal import Decimal
import re
from typing import Any, Optional
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.db.models import ClientLedger
from backend.app.db.schemas import DocType, coerce_decimal
from backend.app.graph.node_validate_math import compute_txn_hash
from backend.app.graph.state import DocumentState


SUSPENSE_LEDGER_NAME = "Suspense / New Vendor"


def _norm_name(value: Optional[str]) -> str:
    if not value:
        return ""
    return re.sub(r"[^a-z0-9]", "", value.lower())


def _to_uuid(value: str | uuid.UUID | None) -> Optional[uuid.UUID]:
    if value is None:
        return None
    if isinstance(value, uuid.UUID):
        return value
    return uuid.UUID(str(value))


def _match_ledger(
    *,
    gstin: Optional[str],
    name: Optional[str],
    by_gstin: dict[str, dict[str, Any]],
    by_exact_name: dict[str, dict[str, Any]],
    by_norm_name: dict[str, dict[str, Any]],
) -> Optional[dict[str, Any]]:
    if gstin:
        clean_g = gstin.strip().upper()
        if clean_g in by_gstin:
            return by_gstin[clean_g]
    if name:
        clean_n = name.strip().lower()
        if clean_n in by_exact_name:
            return by_exact_name[clean_n]
        norm_n = _norm_name(name)
        if norm_n and norm_n in by_norm_name:
            return by_norm_name[norm_n]
    return None


def _match_tax_head(
    prefixes: list[str],
    by_exact_name: dict[str, dict[str, Any]],
    by_norm_name: dict[str, dict[str, Any]],
) -> Optional[dict[str, Any]]:
    for cand in prefixes:
        if cand.lower() in by_exact_name:
            return by_exact_name[cand.lower()]
        norm = _norm_name(cand)
        if norm in by_norm_name:
            return by_norm_name[norm]
    return None


async def map_ledgers_node(
    state: DocumentState,
    *,
    db_session: Optional[AsyncSession] = None,
) -> DocumentState:
    """Node 7: Match vendor GSTIN/name and GST tax heads against `client_ledgers`."""
    new_state: DocumentState = dict(state)
    canonical_data = dict(new_state.get("canonical_data") or {})
    doc_type = new_state.get("doc_type", DocType.UNKNOWN.value)
    client_id_str = str(new_state.get("client_id") or "")
    client_uuid = _to_uuid(client_id_str) if client_id_str else None

    ledgers: list[dict[str, Any]] = []
    if db_session is not None and client_uuid is not None:
        stmt = select(ClientLedger).where(ClientLedger.client_id == client_uuid)
        rows = (await db_session.execute(stmt)).scalars().all()
        for row in rows:
            ledgers.append(
                {
                    "id": str(row.id),
                    "ledger_name": row.ledger_name,
                    "ledger_group": row.ledger_group,
                    "gstin": row.gstin,
                }
            )

    by_gstin: dict[str, dict[str, Any]] = {}
    by_exact_name: dict[str, dict[str, Any]] = {}
    by_norm_name: dict[str, dict[str, Any]] = {}
    for ldg in ledgers:
        if ldg.get("gstin"):
            by_gstin[str(ldg["gstin"]).strip().upper()] = ldg
        lname = str(ldg.get("ledger_name") or "").strip()
        if lname:
            by_exact_name[lname.lower()] = ldg
            norm = _norm_name(lname)
            if norm:
                by_norm_name[norm] = ldg

    extracted_txns: list[dict[str, Any]] = []
    has_unresolved_new_vendor = False

    if doc_type == DocType.BANK_STATEMENT.value:
        bank_name = canonical_data.get("bank_name")
        bank_ledger = _match_ledger(
            gstin=None,
            name=bank_name,
            by_gstin=by_gstin,
            by_exact_name=by_exact_name,
            by_norm_name=by_norm_name,
        )
        if bank_ledger:
            canonical_data["bank_ledger_id"] = bank_ledger["id"]
            canonical_data["bank_ledger_name"] = bank_ledger["ledger_name"]

        for row in canonical_data.get("transactions") or []:
            if not isinstance(row, dict):
                continue
            desc = str(row.get("description") or "")
            desc_lower = desc.lower()
            matched_party = None
            for lname_lower, ldg in by_exact_name.items():
                if lname_lower and len(lname_lower) >= 3 and lname_lower in desc_lower:
                    matched_party = ldg
                    break

            debit = coerce_decimal(row.get("debit") or "0.00")
            credit = coerce_decimal(row.get("credit") or "0.00")
            net_amt = credit - debit
            txn_date = str(row.get("txn_date") or "")
            ref_no = str(row.get("ref_no") or desc[:64])
            t_hash = (
                compute_txn_hash(client_id_str, txn_date, net_amt, ref_no)
                if txn_date
                else ""
            )

            txn_json = dict(row)
            txn_json["mapped_ledger_name"] = (
                matched_party["ledger_name"] if matched_party else SUSPENSE_LEDGER_NAME
            )
            extracted_txns.append(
                {
                    "txn_hash": t_hash,
                    "canonical_json": txn_json,
                    "mapped_ledger_id": matched_party["id"] if matched_party else None,
                    "is_new_vendor": False,
                }
            )

    elif doc_type in {DocType.GST_PURCHASE_INVOICE.value, DocType.GST_SALES_INVOICE.value}:
        is_sales = doc_type == DocType.GST_SALES_INVOICE.value
        party_gstin = (
            canonical_data.get("buyer_gstin")
            if is_sales and canonical_data.get("buyer_gstin")
            else canonical_data.get("vendor_gstin")
        )
        party_name = (
            canonical_data.get("buyer_name")
            if is_sales and canonical_data.get("buyer_name")
            else canonical_data.get("vendor_name")
        )

        matched_party = _match_ledger(
            gstin=party_gstin,
            name=party_name,
            by_gstin=by_gstin,
            by_exact_name=by_exact_name,
            by_norm_name=by_norm_name,
        )

        head_prefix = "Output" if is_sales else "Input"
        cgst_amt = coerce_decimal(canonical_data.get("cgst_amount") or "0.00")
        sgst_amt = coerce_decimal(canonical_data.get("sgst_amount") or "0.00")
        igst_amt = coerce_decimal(canonical_data.get("igst_amount") or "0.00")

        tax_ledgers: dict[str, Optional[dict[str, Any]]] = {}
        if cgst_amt > Decimal("0.00"):
            tax_ledgers["cgst"] = _match_tax_head(
                [f"{head_prefix} CGST", f"CGST {head_prefix}", "CGST"],
                by_exact_name,
                by_norm_name,
            )
        if sgst_amt > Decimal("0.00"):
            tax_ledgers["sgst"] = _match_tax_head(
                [f"{head_prefix} SGST", f"SGST {head_prefix}", "SGST"],
                by_exact_name,
                by_norm_name,
            )
        if igst_amt > Decimal("0.00"):
            tax_ledgers["igst"] = _match_tax_head(
                [f"{head_prefix} IGST", f"IGST {head_prefix}", "IGST"],
                by_exact_name,
                by_norm_name,
            )

        is_new_vendor = matched_party is None
        if is_new_vendor:
            has_unresolved_new_vendor = True

        inv_date = str(canonical_data.get("invoice_date") or "")
        grand_total = coerce_decimal(canonical_data.get("grand_total") or "0.00")
        inv_no = str(canonical_data.get("invoice_no") or "")
        t_hash = (
            compute_txn_hash(client_id_str, inv_date, grand_total, inv_no)
            if inv_date and inv_no
            else ""
        )

        txn_json = dict(canonical_data)
        txn_json["mapped_ledger_name"] = (
            matched_party["ledger_name"] if matched_party else SUSPENSE_LEDGER_NAME
        )
        txn_json["tax_ledgers"] = {
            k: (v["ledger_name"] if v else f"{head_prefix} {k.upper()}")
            for k, v in tax_ledgers.items()
        }
        canonical_data["mapped_ledger_name"] = txn_json["mapped_ledger_name"]
        canonical_data["tax_ledgers"] = txn_json["tax_ledgers"]

        extracted_txns.append(
            {
                "txn_hash": t_hash,
                "canonical_json": txn_json,
                "mapped_ledger_id": matched_party["id"] if matched_party else None,
                "is_new_vendor": is_new_vendor,
            }
        )

    elif doc_type == DocType.SIMPLE_RECEIPT.value:
        merchant_name = canonical_data.get("merchant_name")
        matched_party = _match_ledger(
            gstin=None,
            name=merchant_name,
            by_gstin=by_gstin,
            by_exact_name=by_exact_name,
            by_norm_name=by_norm_name,
        )
        is_new_vendor = matched_party is None
        if is_new_vendor:
            has_unresolved_new_vendor = True

        rec_date = str(canonical_data.get("receipt_date") or "")
        total_amt = coerce_decimal(canonical_data.get("total_amount") or "0.00")
        ref = str(canonical_data.get("receipt_no") or merchant_name or "")
        t_hash = (
            compute_txn_hash(client_id_str, rec_date, total_amt, ref)
            if rec_date and ref
            else ""
        )

        txn_json = dict(canonical_data)
        txn_json["mapped_ledger_name"] = (
            matched_party["ledger_name"] if matched_party else SUSPENSE_LEDGER_NAME
        )
        canonical_data["mapped_ledger_name"] = txn_json["mapped_ledger_name"]

        extracted_txns.append(
            {
                "txn_hash": t_hash,
                "canonical_json": txn_json,
                "mapped_ledger_id": matched_party["id"] if matched_party else None,
                "is_new_vendor": is_new_vendor,
            }
        )

    audit_events = list(new_state.get("audit_events", []))
    audit_events.append(
        {
            "action": "MAPPED_LEDGERS",
            "actor": "node_map_ledgers",
            "details": {
                "transaction_count": len(extracted_txns),
                "has_unresolved_new_vendor": has_unresolved_new_vendor,
            },
        }
    )

    new_state["canonical_data"] = canonical_data
    new_state["extracted_transactions"] = extracted_txns
    new_state["has_unresolved_new_vendor"] = has_unresolved_new_vendor
    new_state["audit_events"] = audit_events
    return new_state
