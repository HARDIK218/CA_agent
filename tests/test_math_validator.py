from decimal import Decimal
import uuid

from backend.app.db.schemas import ClientTier, DocType, ErrorCode
from backend.app.graph.node_validate_math import compute_txn_hash, validate_document_math


def _valid_bank_payload() -> dict:
    return {
        "doc_type": "BANK_STATEMENT",
        "account_number_last4": "1234",
        "bank_name": "ICICI Bank",
        "statement_start_date": "2026-04-01",
        "statement_end_date": "2026-04-30",
        "opening_balance": Decimal("10000.00"),
        "closing_balance": Decimal("14499.70"),
        "printed_total_debits": Decimal("1500.30"),
        "printed_total_credits": Decimal("6000.00"),
        "transactions": [
            {
                "row_index": 0,
                "txn_date": "2026-04-02",
                "description": "Opening Rent Transfer",
                "ref_no": "UTR001",
                "debit": Decimal("1000.10"),
                "credit": Decimal("0.00"),
                "balance": Decimal("8999.90"),
            },
            {
                "row_index": 1,
                "txn_date": "2026-04-12",
                "description": "Client Payment NEFT",
                "ref_no": "UTR002",
                "debit": Decimal("0.00"),
                "credit": Decimal("6000.00"),
                "balance": Decimal("14999.90"),
            },
            {
                "row_index": 2,
                "txn_date": "2026-04-22",
                "description": "Internet Fiber Bill",
                "ref_no": "UTR003",
                "debit": Decimal("500.20"),
                "credit": Decimal("0.00"),
                "balance": Decimal("14499.70"),
            },
        ],
    }


def test_valid_bank_statement_passes_all_layers():
    payload = _valid_bank_payload()
    result = validate_document_math(
        payload,
        doc_type=DocType.BANK_STATEMENT.value,
        filing_period="2026-04",
        client_profile={"id": str(uuid.uuid4()), "tier": ClientTier.SMB.value},
    )
    assert result.is_valid is True
    assert result.errors == []
    assert "LAYER_1_BANK_ROW_BALANCE" in result.checked_layers
    assert "LAYER_2_BANK_SUMMARY" in result.checked_layers
    assert "LAYER_4_PERIOD_AND_DUPLICATES" in result.checked_layers
    assert "LAYER_5_SCHEMA_GATE" in result.checked_layers


def test_bank_row_balance_mismatch_pinpoints_exact_row_index():
    payload = _valid_bank_payload()
    # Corrupt row 1 balance by 100.00 and keep row 2 relative to corrupted row 1
    payload["transactions"][1]["balance"] = Decimal("15099.90")
    payload["transactions"][2]["balance"] = Decimal("14599.70")

    result = validate_document_math(
        payload,
        doc_type=DocType.BANK_STATEMENT.value,
        filing_period="2026-04",
        client_profile={"id": str(uuid.uuid4())},
    )

    assert result.is_valid is False
    row_errors = [e for e in result.errors if e.code == ErrorCode.ERR_ROW_BALANCE_MISMATCH.value]
    assert len(row_errors) == 1
    assert row_errors[0].row_index == 1
    assert row_errors[0].expected == "14999.90"
    assert row_errors[0].actual == "15099.90"


def test_bank_summary_printed_totals_mismatch():
    payload = _valid_bank_payload()
    payload["printed_total_debits"] = Decimal("2000.00")

    result = validate_document_math(
        payload,
        doc_type=DocType.BANK_STATEMENT.value,
        filing_period="2026-04",
        client_profile={"id": str(uuid.uuid4())},
    )

    assert result.is_valid is False
    codes = {e.code for e in result.errors}
    assert ErrorCode.ERR_SUMMARY_MISMATCH.value in codes


def test_period_continuity_duplicate_and_schema_collect_all_errors():
    client_id = str(uuid.uuid4())
    payload = _valid_bank_payload()
    # Early statement end + out-of-period row + duplicate hash
    payload["statement_end_date"] = "2026-04-18"
    payload["transactions"][2]["txn_date"] = "2026-05-02"
    dup_hash = compute_txn_hash(client_id, "2026-04-12", Decimal("6000.00"), "UTR002")

    result = validate_document_math(
        payload,
        doc_type=DocType.BANK_STATEMENT.value,
        filing_period="2026-04",
        client_profile={"id": client_id},
        existing_txn_hashes={dup_hash},
    )

    assert result.is_valid is False
    codes = {e.code for e in result.errors}
    assert ErrorCode.ERR_INCOMPLETE_PERIOD.value in codes
    assert ErrorCode.ERR_OUT_OF_PERIOD.value in codes
    assert ErrorCode.ERR_DUPLICATE_TRANSACTION.value in codes


def test_decimal_precision_no_float_drift():
    # Classic binary float failure 0.1 + 0.2 != 0.3 must work cleanly with Decimal
    payload = {
        "doc_type": "BANK_STATEMENT",
        "statement_start_date": "2026-04-01",
        "statement_end_date": "2026-04-30",
        "opening_balance": Decimal("0.10"),
        "closing_balance": Decimal("0.30"),
        "transactions": [
            {
                "row_index": 0,
                "txn_date": "2026-04-05",
                "description": "Small Credit",
                "debit": Decimal("0.00"),
                "credit": Decimal("0.20"),
                "balance": Decimal("0.30"),
            },
            {
                "row_index": 1,
                "txn_date": "2026-04-15",
                "description": "Zero Fee Adjustment",
                "debit": Decimal("0.00"),
                "credit": Decimal("0.00"),
                "balance": Decimal("0.30"),
            },
        ],
    }
    result = validate_document_math(
        payload,
        doc_type=DocType.BANK_STATEMENT.value,
        filing_period="2026-04",
        client_profile={"id": str(uuid.uuid4())},
    )
    assert result.is_valid is True


def test_invoice_line_math_mismatch_and_schema_missing_field():
    client_id = str(uuid.uuid4())
    invoice = {
        "doc_type": "GST_PURCHASE_INVOICE",
        "invoice_no": "",  # missing required string -> Layer 5 ERR_SCHEMA_MISSING_FIELD
        "invoice_date": "2026-04-10",
        "vendor_name": "Acme Cloud Pvt Ltd",
        "vendor_gstin": "27AABCU9603R1ZM",
        "taxable_value": Decimal("1900.00"),
        "cgst_amount": Decimal("171.00"),
        "sgst_amount": Decimal("171.00"),
        "igst_amount": Decimal("0.00"),
        "round_off": Decimal("0.00"),
        "grand_total": Decimal("2242.00"),
        "line_items": [
            {
                "row_index": 0,
                "description": "Cloud Hosting",
                "qty": Decimal("2"),
                "unit_price": Decimal("1000.00"),
                "discount": Decimal("100.00"),
                "line_total": Decimal("1950.00"),  # Should be 1900.00
            }
        ],
    }

    result = validate_document_math(
        invoice,
        doc_type=DocType.GST_PURCHASE_INVOICE.value,
        filing_period="2026-04",
        client_profile={
            "id": client_id,
            "gstin": "27AAACC1206D1Z5",
            "tier": ClientTier.SMB.value,
        },
    )
    assert result.is_valid is False
    codes = {e.code for e in result.errors}
    assert ErrorCode.ERR_LINE_MATH_MISMATCH.value in codes
    assert ErrorCode.ERR_SCHEMA_MISSING_FIELD.value in codes


def test_reverse_chronological_and_overdraft_layer1_layer2_validation():
    from backend.app.graph.node_normalize import normalize_indian_data
    import asyncio

    raw_od_stmt = {
        "bank_name": "HDFC CC Account",
        "statement_start_date": "01/04/2026",
        "statement_end_date": "30/04/2026",
        "opening_balance": "4,50,000.00 Dr",
        "closing_balance": "50,000.00 Dr",
        "printed_total_debits": "2,00,000.00",
        "printed_total_credits": "6,00,000.00",
        "rows": [
            {
                "Date": "26/04/2026",
                "Narration": "Supplier Settlement",
                "Debit": "1,50,000.00",
                "Credit": "",
                "Balance": "50,000.00 Dr",
            },
            {
                "Date": "15/04/2026",
                "Narration": "Receivable Realized",
                "Debit": "",
                "Credit": "6,00,000.00",
                "Balance": "1,00,000.00 Cr",
            },
            {
                "Date": "02/04/2026",
                "Narration": "Salary Overdraft",
                "Debit": "50,000.00",
                "Credit": "",
                "Balance": "5,00,000.00 Dr",
            },
        ],
    }

    canonical, _ = asyncio.run(
        normalize_indian_data(raw_od_stmt, DocType.BANK_STATEMENT.value)
    )
    result = validate_document_math(
        canonical,
        doc_type=DocType.BANK_STATEMENT.value,
        filing_period="2026-04",
        client_profile={"id": str(uuid.uuid4())},
    )
    assert result.is_valid is True
    assert result.errors == []

    # Also verify direct validate_document_math on reverse-chronological input catches row mismatch cleanly
    raw_reversed_direct = {
        "doc_type": "BANK_STATEMENT",
        "statement_start_date": "2026-04-01",
        "statement_end_date": "2026-04-30",
        "opening_balance": Decimal("-450000.00"),
        "closing_balance": Decimal("-50000.00"),
        "transactions": [
            {
                "row_index": 0,
                "txn_date": "2026-04-26",
                "description": "Supplier Settlement",
                "debit": Decimal("150000.00"),
                "credit": Decimal("0.00"),
                "balance": Decimal("-50000.00"),
            },
            {
                "row_index": 1,
                "txn_date": "2026-04-15",
                "description": "Receivable Realized",
                "debit": Decimal("0.00"),
                "credit": Decimal("600000.00"),
                "balance": Decimal("100000.00"),
            },
            {
                "row_index": 2,
                "txn_date": "2026-04-02",
                "description": "Salary Overdraft",
                "debit": Decimal("50000.00"),
                "credit": Decimal("0.00"),
                "balance": Decimal("-500000.00"),
            },
        ],
    }
    res_direct = validate_document_math(
        raw_reversed_direct,
        doc_type=DocType.BANK_STATEMENT.value,
        filing_period="2026-04",
        client_profile={"id": str(uuid.uuid4())},
    )
    assert res_direct.is_valid is True

