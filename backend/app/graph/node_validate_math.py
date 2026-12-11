from __future__ import annotations

import calendar
from datetime import date, timedelta
from decimal import Decimal
import hashlib
import re
from typing import Any, Optional
import uuid

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.db.models import ExtractedTransaction
from backend.app.db.schemas import (
    BankStatementCanonical,
    ClientProfile,
    ClientTier,
    DocType,
    ErrorCode,
    GSTInvoiceCanonical,
    SimpleReceiptCanonical,
    ValidationErrorItem,
    ValidationResult,
    coerce_decimal,
)
from backend.app.graph.node_normalize import ensure_chronological_bank_transactions
from backend.app.graph.state import DocumentState


INDIAN_GSTIN_REGEX = re.compile(
    r"^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z]{1}[1-9A-Z]{1}Z[0-9A-Z]{1}$"
)

RCM_EXEMPT_KEYWORDS_RE = re.compile(
    r"(?i)\b(?:reverse\s*charge|rcm|exempt(?:ed)?|zero[\s-]*rated|nil[\s-]*rated)\b"
)

TAX_ROUNDING_TOLERANCE = Decimal("0.01")
BANK_GAP_THRESHOLD_DAYS = 15


def is_valid_gstin(gstin: Optional[str]) -> bool:
    """Return True if string matches the 15-character Indian GSTIN format."""
    if not gstin or not isinstance(gstin, str):
        return False
    return bool(INDIAN_GSTIN_REGEX.match(gstin.strip().upper()))


def compute_txn_hash(
    client_id: str | uuid.UUID,
    txn_date: date | str,
    amount: Decimal,
    ref_or_invoice_no: str,
) -> str:
    """Compute SHA-256 of `client_id|date|amount|ref_or_invoice_no`."""
    date_str = txn_date.isoformat() if isinstance(txn_date, date) else str(txn_date).strip()
    amt_str = f"{amount:.2f}"
    ref_str = (ref_or_invoice_no or "").strip().upper()
    raw = f"{str(client_id).strip()}|{date_str}|{amt_str}|{ref_str}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _parse_date_safe(value: Any) -> Optional[date]:
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value.strip())
        except ValueError:
            return None
    return None


def _parse_decimal_safe(value: Any) -> Optional[Decimal]:
    if value is None:
        return None
    try:
        return coerce_decimal(value)
    except (ValueError, TypeError):
        return None


def _month_bounds(filing_period: str) -> tuple[date, date]:
    year_str, month_str = filing_period.split("-")
    year, month = int(year_str), int(month_str)
    last_day = calendar.monthrange(year, month)[1]
    return date(year, month, 1), date(year, month, last_day)


def _has_rcm_or_exempt_indicator(
    data: dict[str, Any],
    raw_text: str = "",
) -> bool:
    if data.get("is_rcm") or data.get("is_exempt") or data.get("is_zero_rated"):
        return True
    combined_text = " ".join(
        part
        for part in [
            raw_text or "",
            str(data.get("tax_remarks") or ""),
            " ".join(
                str(item.get("description") or "")
                for item in (data.get("line_items") or [])
                if isinstance(item, dict)
            ),
        ]
        if part
    )
    return bool(RCM_EXEMPT_KEYWORDS_RE.search(combined_text))


def validate_document_math(
    canonical_data: dict[str, Any],
    *,
    doc_type: str,
    filing_period: str,
    client_profile: Optional[dict[str, Any] | ClientProfile] = None,
    raw_text: str = "",
    existing_txn_hashes: Optional[set[str]] = None,
) -> ValidationResult:
    """Execute all 5 deterministic Decimal validation layers without short-circuiting.

    Zero float arithmetic is ever used. Collects all structured errors across all layers.
    """
    errors: list[ValidationErrorItem] = []
    warnings: list[ValidationErrorItem] = []
    checked_layers: list[str] = []
    txn_hashes: list[str] = []

    existing_hashes = existing_txn_hashes or set()
    client_dict = (
        client_profile.model_dump()
        if isinstance(client_profile, ClientProfile)
        else dict(client_profile or {})
    )
    client_id = str(client_dict.get("id") or "unknown-client")
    client_gstin = client_dict.get("gstin")
    client_tier = str(client_dict.get("tier") or ClientTier.SMB.value).upper()

    if doc_type == DocType.BANK_STATEMENT.value:
        _validate_bank_statement(
            canonical_data,
            filing_period=filing_period,
            client_id=client_id,
            existing_hashes=existing_hashes,
            errors=errors,
            checked_layers=checked_layers,
            txn_hashes=txn_hashes,
        )
    elif doc_type in {DocType.GST_PURCHASE_INVOICE.value, DocType.GST_SALES_INVOICE.value}:
        _validate_gst_invoice(
            canonical_data,
            doc_type=doc_type,
            filing_period=filing_period,
            client_id=client_id,
            client_gstin=client_gstin,
            client_tier=client_tier,
            raw_text=raw_text,
            existing_hashes=existing_hashes,
            errors=errors,
            checked_layers=checked_layers,
            txn_hashes=txn_hashes,
        )
    elif doc_type == DocType.SIMPLE_RECEIPT.value:
        _validate_simple_receipt(
            canonical_data,
            filing_period=filing_period,
            client_id=client_id,
            existing_hashes=existing_hashes,
            errors=errors,
            checked_layers=checked_layers,
            txn_hashes=txn_hashes,
        )
    else:
        errors.append(
            ValidationErrorItem(
                code=ErrorCode.ERR_WRONG_DOC_TYPE.value,
                message=f"Unsupported or unknown document type for validation: {doc_type}",
            )
        )

    return ValidationResult(
        is_valid=len(errors) == 0,
        errors=errors,
        warnings=warnings,
        checked_layers=checked_layers,
        txn_hashes=txn_hashes,
    )


def _validate_bank_statement(
    data: dict[str, Any],
    *,
    filing_period: str,
    client_id: str,
    existing_hashes: set[str],
    errors: list[ValidationErrorItem],
    checked_layers: list[str],
    txn_hashes: list[str],
) -> None:
    raw_rows = [r for r in (data.get("transactions") or []) if isinstance(r, dict)]
    raw_rows, _ = ensure_chronological_bank_transactions(raw_rows)

    parsed_rows: list[tuple[int, Optional[date], Decimal, Decimal, Optional[Decimal], str, Optional[str]]] = []
    for idx, row in enumerate(raw_rows):
        if not isinstance(row, dict):
            continue
        r_idx = int(row.get("row_index", idx))
        txn_d = _parse_date_safe(row.get("txn_date"))
        debit = _parse_decimal_safe(row.get("debit"))
        if debit is None:
            debit = Decimal("0.00")
        credit = _parse_decimal_safe(row.get("credit"))
        if credit is None:
            credit = Decimal("0.00")
        bal = _parse_decimal_safe(row.get("balance"))
        desc = str(row.get("description") or "").strip()
        ref_no = row.get("ref_no")
        parsed_rows.append((r_idx, txn_d, debit, credit, bal, desc, str(ref_no) if ref_no else None))

    # Layer 1 — Bank Row-by-Row Running Balance (i >= 1)
    checked_layers.append("LAYER_1_BANK_ROW_BALANCE")
    for i in range(1, len(parsed_rows)):
        prev_bal = parsed_rows[i - 1][4]
        curr_idx, _, curr_debit, curr_credit, curr_bal, _, _ = parsed_rows[i]
        if prev_bal is not None and curr_bal is not None:
            expected_bal = prev_bal + curr_credit - curr_debit
            if expected_bal != curr_bal:
                errors.append(
                    ValidationErrorItem(
                        code=ErrorCode.ERR_ROW_BALANCE_MISMATCH.value,
                        row_index=curr_idx,
                        field="balance",
                        expected=str(expected_bal),
                        actual=str(curr_bal),
                        message=(
                            f"Row {curr_idx} balance mismatch: expected {expected_bal}, "
                            f"extracted {curr_bal}"
                        ),
                    )
                )

    # Layer 2 — Bank Summary Cross-Check
    checked_layers.append("LAYER_2_BANK_SUMMARY")
    opening_bal = _parse_decimal_safe(data.get("opening_balance"))
    closing_bal = _parse_decimal_safe(data.get("closing_balance"))
    total_debits = sum((r[2] for r in parsed_rows), Decimal("0.00"))
    total_credits = sum((r[3] for r in parsed_rows), Decimal("0.00"))

    if opening_bal is not None and closing_bal is not None:
        expected_closing = opening_bal + total_credits - total_debits
        if expected_closing != closing_bal:
            errors.append(
                ValidationErrorItem(
                    code=ErrorCode.ERR_SUMMARY_MISMATCH.value,
                    field="closing_balance",
                    expected=str(expected_closing),
                    actual=str(closing_bal),
                    message=(
                        f"Summary closing balance mismatch: opening ({opening_bal}) + "
                        f"credits ({total_credits}) - debits ({total_debits}) = "
                        f"{expected_closing}, got {closing_bal}"
                    ),
                )
            )

    printed_debits = _parse_decimal_safe(data.get("printed_total_debits"))
    if printed_debits is not None and total_debits != printed_debits:
        errors.append(
            ValidationErrorItem(
                code=ErrorCode.ERR_SUMMARY_MISMATCH.value,
                field="printed_total_debits",
                expected=str(printed_debits),
                actual=str(total_debits),
                message=(
                    f"Total debits mismatch: computed {total_debits} vs printed {printed_debits}"
                ),
            )
        )

    printed_credits = _parse_decimal_safe(data.get("printed_total_credits"))
    if printed_credits is not None and total_credits != printed_credits:
        errors.append(
            ValidationErrorItem(
                code=ErrorCode.ERR_SUMMARY_MISMATCH.value,
                field="printed_total_credits",
                expected=str(printed_credits),
                actual=str(total_credits),
                message=(
                    f"Total credits mismatch: computed {total_credits} vs printed {printed_credits}"
                ),
            )
        )

    # Layer 4 — Period, Continuity & Duplicate Guardrails
    checked_layers.append("LAYER_4_PERIOD_AND_DUPLICATES")
    month_start, month_end = _month_bounds(filing_period)
    valid_dates: list[date] = []
    seen_ref_hashes: set[str] = set()

    for r_idx, txn_d, debit, credit, _bal, desc, ref_no in parsed_rows:
        if txn_d is not None:
            valid_dates.append(txn_d)
            if txn_d.strftime("%Y-%m") != filing_period:
                errors.append(
                    ValidationErrorItem(
                        code=ErrorCode.ERR_OUT_OF_PERIOD.value,
                        row_index=r_idx,
                        field="txn_date",
                        expected=filing_period,
                        actual=txn_d.isoformat(),
                        message=(
                            f"Row {r_idx} date {txn_d.isoformat()} is outside filing period "
                            f"{filing_period}"
                        ),
                    )
                )

            net_amt = credit - debit
            t_hash = compute_txn_hash(client_id, txn_d, net_amt, ref_no or desc[:64])
            txn_hashes.append(t_hash)
            if t_hash in existing_hashes or (ref_no and t_hash in seen_ref_hashes):
                errors.append(
                    ValidationErrorItem(
                        code=ErrorCode.ERR_DUPLICATE_TRANSACTION.value,
                        row_index=r_idx,
                        field="txn_hash",
                        actual=t_hash,
                        message=f"Duplicate transaction detected at row {r_idx} ({t_hash[:12]}...)",
                    )
                )
            if ref_no:
                seen_ref_hashes.add(t_hash)

    stmt_start = _parse_date_safe(data.get("statement_start_date"))
    stmt_end = _parse_date_safe(data.get("statement_end_date"))
    if stmt_start is not None and stmt_start > month_start + timedelta(days=2):
        errors.append(
            ValidationErrorItem(
                code=ErrorCode.ERR_INCOMPLETE_PERIOD.value,
                field="statement_start_date",
                expected=month_start.isoformat(),
                actual=stmt_start.isoformat(),
                message=(
                    f"Statement starts late ({stmt_start.isoformat()}) for filing period "
                    f"{filing_period}"
                ),
            )
        )
    if stmt_end is not None and stmt_end < month_end - timedelta(days=2):
        errors.append(
            ValidationErrorItem(
                code=ErrorCode.ERR_INCOMPLETE_PERIOD.value,
                field="statement_end_date",
                expected=month_end.isoformat(),
                actual=stmt_end.isoformat(),
                message=(
                    f"Statement ends early ({stmt_end.isoformat()}) for filing period "
                    f"{filing_period}"
                ),
            )
        )

    in_period_dates = sorted(d for d in valid_dates if d.strftime("%Y-%m") == filing_period)
    if len(in_period_dates) >= 2:
        for i in range(1, len(in_period_dates)):
            gap_days = (in_period_dates[i] - in_period_dates[i - 1]).days
            if gap_days > BANK_GAP_THRESHOLD_DAYS:
                errors.append(
                    ValidationErrorItem(
                        code=ErrorCode.ERR_INCOMPLETE_PERIOD.value,
                        field="transactions",
                        message=(
                            f"Large {gap_days}-day gap between {in_period_dates[i - 1].isoformat()} "
                            f"and {in_period_dates[i].isoformat()} in bank statement"
                        ),
                    )
                )
                break

    # Layer 5 — Strict Schema Gate
    checked_layers.append("LAYER_5_SCHEMA_GATE")
    try:
        BankStatementCanonical.model_validate(data)
    except ValidationError as exc:
        for err in exc.errors():
            field_path = ".".join(str(p) for p in err.get("loc", ()))
            errors.append(
                ValidationErrorItem(
                    code=ErrorCode.ERR_SCHEMA_MISSING_FIELD.value,
                    field=field_path or None,
                    message=f"Schema validation error on '{field_path}': {err.get('msg')}",
                )
            )


def _validate_gst_invoice(
    data: dict[str, Any],
    *,
    doc_type: str,
    filing_period: str,
    client_id: str,
    client_gstin: Optional[str],
    client_tier: str,
    raw_text: str,
    existing_hashes: set[str],
    errors: list[ValidationErrorItem],
    checked_layers: list[str],
    txn_hashes: list[str],
) -> None:
    # Layer 3 — Invoice & Indian GST Validation
    checked_layers.append("LAYER_3_INVOICE_AND_GST")

    # 3a. Line math: (qty * unit_price) - discount == line_total
    line_items = list(data.get("line_items") or [])
    for idx, item in enumerate(line_items):
        if not isinstance(item, dict):
            continue
        r_idx = int(item.get("row_index", idx))
        qty = _parse_decimal_safe(item.get("qty"))
        unit_price = _parse_decimal_safe(item.get("unit_price"))
        discount = _parse_decimal_safe(item.get("discount"))
        if discount is None:
            discount = Decimal("0.00")
        line_total = _parse_decimal_safe(item.get("line_total"))

        if qty is not None and unit_price is not None and line_total is not None:
            expected_line = (qty * unit_price) - discount
            if expected_line != line_total:
                errors.append(
                    ValidationErrorItem(
                        code=ErrorCode.ERR_LINE_MATH_MISMATCH.value,
                        row_index=r_idx,
                        field="line_total",
                        expected=str(expected_line),
                        actual=str(line_total),
                        message=(
                            f"Line {r_idx} math mismatch: ({qty} * {unit_price}) - {discount} = "
                            f"{expected_line}, extracted {line_total}"
                        ),
                    )
                )

    # 3b. Invoice total: taxable + cgst + sgst + igst + cess + round_off == grand_total (±0.01)
    taxable = _parse_decimal_safe(data.get("taxable_value"))
    cgst = _parse_decimal_safe(data.get("cgst_amount")) or Decimal("0.00")
    sgst = _parse_decimal_safe(data.get("sgst_amount")) or Decimal("0.00")
    igst = _parse_decimal_safe(data.get("igst_amount")) or Decimal("0.00")
    cess = _parse_decimal_safe(data.get("cess_amount")) or Decimal("0.00")
    round_off = _parse_decimal_safe(data.get("round_off")) or Decimal("0.00")
    grand_total = _parse_decimal_safe(data.get("grand_total"))

    if taxable is not None and grand_total is not None:
        computed_total = taxable + cgst + sgst + igst + cess + round_off
        if abs(computed_total - grand_total) > TAX_ROUNDING_TOLERANCE:
            errors.append(
                ValidationErrorItem(
                    code=ErrorCode.ERR_INVOICE_TOTAL_MISMATCH.value,
                    field="grand_total",
                    expected=str(computed_total),
                    actual=str(grand_total),
                    message=(
                        f"Invoice total mismatch: computed {computed_total} vs grand_total "
                        f"{grand_total}"
                    ),
                )
            )

    # 3c. GSTIN format validation
    vendor_gstin = data.get("vendor_gstin")
    buyer_gstin = data.get("buyer_gstin")

    vendor_gstin_valid = is_valid_gstin(vendor_gstin)
    if not vendor_gstin_valid:
        errors.append(
            ValidationErrorItem(
                code=ErrorCode.ERR_INVALID_GSTIN.value,
                field="vendor_gstin",
                actual=str(vendor_gstin) if vendor_gstin is not None else None,
                message=f"Invalid or missing vendor GSTIN: {vendor_gstin!r}",
            )
        )

    if client_tier != ClientTier.INDIVIDUAL.value:
        # B2B invoice: validate buyer GSTIN if explicitly provided on invoice, or ensure client/buyer GSTIN exists
        effective_buyer_gstin = buyer_gstin or client_gstin
        if buyer_gstin is not None and not is_valid_gstin(buyer_gstin):
            errors.append(
                ValidationErrorItem(
                    code=ErrorCode.ERR_INVALID_GSTIN.value,
                    field="buyer_gstin",
                    actual=str(buyer_gstin),
                    message=f"Invalid buyer GSTIN format: {buyer_gstin!r}",
                )
            )
        elif not effective_buyer_gstin or not is_valid_gstin(effective_buyer_gstin):
            errors.append(
                ValidationErrorItem(
                    code=ErrorCode.ERR_INVALID_GSTIN.value,
                    field="buyer_gstin",
                    actual=str(effective_buyer_gstin),
                    message="Missing or invalid buyer/client GSTIN for B2B GST invoice",
                )
            )

    # 3d. RCM / Exempt / Zero-Rated Check when total GST == 0
    total_gst = cgst + sgst + igst
    is_rcm_or_exempt = _has_rcm_or_exempt_indicator(data, raw_text=raw_text)
    if total_gst == Decimal("0.00") and not is_rcm_or_exempt:
        errors.append(
            ValidationErrorItem(
                code=ErrorCode.ERR_MISSING_TAX.value,
                field="tax",
                message=(
                    "GST invoice has zero CGST/SGST/IGST without Reverse Charge (RCM), "
                    "Exempt, or Zero Rated declaration"
                ),
            )
        )

    # 3e. GST State-Code Check (vendor_gstin[:2] vs client.gstin[:2])
    counterparty_gstin = (
        buyer_gstin
        if doc_type == DocType.GST_SALES_INVOICE.value and buyer_gstin
        else client_gstin
    )
    if (
        vendor_gstin_valid
        and counterparty_gstin
        and is_valid_gstin(counterparty_gstin)
    ):
        supplier_state = vendor_gstin.strip().upper()[:2]
        recipient_state = counterparty_gstin.strip().upper()[:2]
        if supplier_state == recipient_state:
            # Intra-state: IGST must be 0 and CGST == SGST
            if igst != Decimal("0.00") or cgst != sgst:
                errors.append(
                    ValidationErrorItem(
                        code=ErrorCode.ERR_GST_INTRASTATE_SPLIT.value,
                        field="igst_amount",
                        message=(
                            f"Intra-state GST ({supplier_state} == {recipient_state}) requires "
                            f"IGST == 0 and CGST == SGST; got CGST={cgst}, SGST={sgst}, IGST={igst}"
                        ),
                    )
                )
        else:
            # Inter-state: CGST == 0, SGST == 0, and IGST > 0 (unless legitimately RCM/Exempt 0%)
            if cgst != Decimal("0.00") or sgst != Decimal("0.00") or (
                igst <= Decimal("0.00") and not (total_gst == Decimal("0.00") and is_rcm_or_exempt)
            ):
                errors.append(
                    ValidationErrorItem(
                        code=ErrorCode.ERR_GST_INTERSTATE_SPLIT.value,
                        field="igst_amount",
                        message=(
                            f"Inter-state GST ({supplier_state} != {recipient_state}) requires "
                            f"CGST == 0, SGST == 0, IGST > 0; got CGST={cgst}, SGST={sgst}, IGST={igst}"
                        ),
                    )
                )

    # Layer 4 — Period & Duplicate Guardrails
    checked_layers.append("LAYER_4_PERIOD_AND_DUPLICATES")
    inv_date = _parse_date_safe(data.get("invoice_date"))
    if inv_date is not None:
        if inv_date.strftime("%Y-%m") != filing_period:
            errors.append(
                ValidationErrorItem(
                    code=ErrorCode.ERR_OUT_OF_PERIOD.value,
                    field="invoice_date",
                    expected=filing_period,
                    actual=inv_date.isoformat(),
                    message=(
                        f"Invoice date {inv_date.isoformat()} falls outside filing period "
                        f"{filing_period}"
                    ),
                )
            )
        inv_no = str(data.get("invoice_no") or "").strip()
        if grand_total is not None and inv_no:
            t_hash = compute_txn_hash(client_id, inv_date, grand_total, inv_no)
            txn_hashes.append(t_hash)
            if t_hash in existing_hashes:
                errors.append(
                    ValidationErrorItem(
                        code=ErrorCode.ERR_DUPLICATE_TRANSACTION.value,
                        field="txn_hash",
                        actual=t_hash,
                        message=f"Duplicate invoice transaction detected ({inv_no})",
                    )
                )

    # Layer 5 — Strict Schema Gate
    checked_layers.append("LAYER_5_SCHEMA_GATE")
    try:
        GSTInvoiceCanonical.model_validate({**data, "doc_type": doc_type})
    except ValidationError as exc:
        for err in exc.errors():
            field_path = ".".join(str(p) for p in err.get("loc", ()))
            errors.append(
                ValidationErrorItem(
                    code=ErrorCode.ERR_SCHEMA_MISSING_FIELD.value,
                    field=field_path or None,
                    message=f"Schema validation error on '{field_path}': {err.get('msg')}",
                )
            )


def _validate_simple_receipt(
    data: dict[str, Any],
    *,
    filing_period: str,
    client_id: str,
    existing_hashes: set[str],
    errors: list[ValidationErrorItem],
    checked_layers: list[str],
    txn_hashes: list[str],
) -> None:
    # Layer 3 — Receipt total check (skip GSTIN/state-code rules)
    checked_layers.append("LAYER_3_RECEIPT_TOTAL")
    amount = _parse_decimal_safe(data.get("amount"))
    tax = _parse_decimal_safe(data.get("tax_amount")) or Decimal("0.00")
    round_off = _parse_decimal_safe(data.get("round_off")) or Decimal("0.00")
    total_amount = _parse_decimal_safe(data.get("total_amount"))

    if amount is not None and total_amount is not None:
        expected = amount + tax + round_off
        if abs(expected - total_amount) > TAX_ROUNDING_TOLERANCE:
            errors.append(
                ValidationErrorItem(
                    code=ErrorCode.ERR_INVOICE_TOTAL_MISMATCH.value,
                    field="total_amount",
                    expected=str(expected),
                    actual=str(total_amount),
                    message=f"Receipt total mismatch: computed {expected} vs {total_amount}",
                )
            )

    # Layer 4 — Period & Duplicate check
    checked_layers.append("LAYER_4_PERIOD_AND_DUPLICATES")
    rec_date = _parse_date_safe(data.get("receipt_date"))
    if rec_date is not None:
        if rec_date.strftime("%Y-%m") != filing_period:
            errors.append(
                ValidationErrorItem(
                    code=ErrorCode.ERR_OUT_OF_PERIOD.value,
                    field="receipt_date",
                    expected=filing_period,
                    actual=rec_date.isoformat(),
                    message=(
                        f"Receipt date {rec_date.isoformat()} falls outside filing period "
                        f"{filing_period}"
                    ),
                )
            )
        ref = str(data.get("receipt_no") or data.get("merchant_name") or "").strip()
        if total_amount is not None and ref:
            t_hash = compute_txn_hash(client_id, rec_date, total_amount, ref)
            txn_hashes.append(t_hash)
            if t_hash in existing_hashes:
                errors.append(
                    ValidationErrorItem(
                        code=ErrorCode.ERR_DUPLICATE_TRANSACTION.value,
                        field="txn_hash",
                        actual=t_hash,
                        message=f"Duplicate receipt transaction detected ({ref})",
                    )
                )

    # Layer 5 — Strict Schema Gate
    checked_layers.append("LAYER_5_SCHEMA_GATE")
    try:
        SimpleReceiptCanonical.model_validate(data)
    except ValidationError as exc:
        for err in exc.errors():
            field_path = ".".join(str(p) for p in err.get("loc", ()))
            errors.append(
                ValidationErrorItem(
                    code=ErrorCode.ERR_SCHEMA_MISSING_FIELD.value,
                    field=field_path or None,
                    message=f"Schema validation error on '{field_path}': {err.get('msg')}",
                )
            )


async def validate_math_node(
    state: DocumentState,
    *,
    db_session: Optional[AsyncSession] = None,
) -> DocumentState:
    """Node 6: Execute 5-layer deterministic Decimal validator and store ValidationResult."""
    new_state: DocumentState = dict(state)
    canonical_data = dict(new_state.get("canonical_data") or {})
    doc_type = new_state.get("doc_type", DocType.UNKNOWN.value)
    filing_period = new_state.get("filing_period", "")
    client_profile = dict(new_state.get("client_profile") or {})
    if "id" not in client_profile and new_state.get("client_id"):
        client_profile["id"] = new_state["client_id"]
    raw_text = new_state.get("raw_text", "")

    existing_hashes: set[str] = set()
    if db_session is not None and new_state.get("client_id"):
        try:
            client_uuid = uuid.UUID(str(new_state["client_id"]))
            from backend.app.db.models import DocumentRequest

            stmt = (
                select(ExtractedTransaction.txn_hash)
                .join(DocumentRequest, ExtractedTransaction.request_id == DocumentRequest.id)
                .where(DocumentRequest.client_id == client_uuid)
            )
            if new_state.get("request_id"):
                stmt = stmt.where(
                    DocumentRequest.id != uuid.UUID(str(new_state["request_id"]))
                )
            res = await db_session.execute(stmt)
            existing_hashes = {row[0] for row in res.all()}
        except (ValueError, TypeError):
            existing_hashes = set()

    validation = validate_document_math(
        canonical_data,
        doc_type=doc_type,
        filing_period=filing_period,
        client_profile=client_profile,
        raw_text=raw_text,
        existing_txn_hashes=existing_hashes,
    )

    existing_errors = list(new_state.get("errors", []))
    combined_errors = existing_errors + [e.model_dump() for e in validation.errors]

    audit_events = list(new_state.get("audit_events", []))
    audit_events.append(
        {
            "action": "VALIDATED_MATH",
            "actor": "node_validate_math",
            "details": {
                "is_valid": validation.is_valid,
                "error_count": len(validation.errors),
                "checked_layers": validation.checked_layers,
            },
        }
    )

    new_state["validation_result"] = validation.model_dump(mode="json")
    new_state["errors"] = combined_errors
    new_state["audit_events"] = audit_events
    return new_state
