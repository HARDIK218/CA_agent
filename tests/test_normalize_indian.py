from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import select

from backend.app.db.models import ColumnAlias
from backend.app.db.schemas import AliasStatus, DocType
from backend.app.graph.node_normalize import (
    ColumnLearner,
    ensure_chronological_bank_transactions,
    normalize_header,
    normalize_indian_data,
    parse_indian_date,
    parse_indian_decimal,
    parse_round_off,
    parse_signed_balance,
    promote_column_aliases_verified,
    resolve_columns,
    seed_column_aliases,
    split_amount_dr_cr,
)


def test_parse_indian_lakh_crore_decimal():
    assert parse_indian_decimal("₹ 1,25,000.50") == Decimal("125000.50")
    assert parse_indian_decimal("Rs. 12,34,567.89") == Decimal("1234567.89")
    assert parse_indian_decimal("INR 1,00,00,000.00") == Decimal("10000000.00")
    assert parse_indian_decimal("(4,500.25)") == Decimal("-4500.25")
    assert parse_indian_decimal("-₹ 950.00") == Decimal("-950.00")


def test_parse_indian_date_dayfirst():
    assert parse_indian_date("05/04/2026") == "2026-04-05"
    assert parse_indian_date("05-Apr-26") == "2026-04-05"
    assert parse_indian_date("05.04.2026") == "2026-04-05"
    assert parse_indian_date("2026-04-05") == "2026-04-05"


def test_split_amount_dr_cr():
    assert split_amount_dr_cr("5000.00 Cr") == (Decimal("0.00"), Decimal("5000.00"))
    assert split_amount_dr_cr("₹ 2,500.75 Dr") == (Decimal("2500.75"), Decimal("0.00"))
    assert split_amount_dr_cr("1,25,000.50", "DR") == (Decimal("125000.50"), Decimal("0.00"))
    assert split_amount_dr_cr("15,000.00", "Cr") == (Decimal("0.00"), Decimal("15000.00"))
    assert split_amount_dr_cr("-750.00") == (Decimal("750.00"), Decimal("0.00"))
    assert split_amount_dr_cr("750.00") == (Decimal("0.00"), Decimal("750.00"))


def test_parse_round_off():
    assert parse_round_off(None) == Decimal("0.00")
    assert parse_round_off("") == Decimal("0.00")
    assert parse_round_off("-0.45") == Decimal("-0.45")
    assert parse_round_off("(0.32)") == Decimal("-0.32")
    assert parse_round_off("+0.18") == Decimal("0.18")


@pytest.mark.asyncio
async def test_bank_table_stitcher_and_indian_normalization():
    raw_bank_data = {
        "bank_name": "HDFC Bank",
        "account_number_last4": "4567",
        "opening_balance": "₹ 1,00,000.00",
        "closing_balance": "₹ 1,22,500.50",
        "statement_start_date": "01/04/2026",
        "statement_end_date": "30/04/2026",
        "pages": [
            [
                {
                    "Txn Date": "05/04/2026",
                    "Value Date": "05/04/2026",
                    "Particulars": "UPI/998877/SWIGGY",
                    "Txn Amount": "2,499.50",
                    "Dr/Cr": "Dr",
                    "Running Balance": "₹ 97,500.50",
                },
                {
                    "Txn Date": "",
                    "Value Date": "",
                    "Particulars": "ORDER ID #4412 BANGALORE",
                    "Txn Amount": "",
                    "Dr/Cr": "",
                    "Running Balance": "",
                },
                {
                    "Txn Date": "",
                    "Value Date": "",
                    "Particulars": "Page 1 of 2",
                    "Txn Amount": "",
                    "Dr/Cr": "",
                    "Running Balance": "",
                },
            ],
            [
                {
                    "Txn Date": "Txn Date",
                    "Value Date": "Value Date",
                    "Particulars": "Particulars",
                    "Txn Amount": "Txn Amount",
                    "Dr/Cr": "Dr/Cr",
                    "Running Balance": "Running Balance",
                },
                {
                    "Txn Date": "12-Apr-26",
                    "Value Date": "12-Apr-26",
                    "Particulars": "NEFT/ACME ENTERPRISES",
                    "Txn Amount": "25,000.00 Cr",
                    "Dr/Cr": "",
                    "Running Balance": "Rs. 1,22,500.50",
                },
                {
                    "Txn Date": "",
                    "Value Date": "",
                    "Particulars": "This is a computer-generated statement and does not require any signature",
                    "Txn Amount": "",
                    "Dr/Cr": "",
                    "Running Balance": "",
                },
            ],
        ],
    }

    canonical, tiers = await normalize_indian_data(raw_bank_data, DocType.BANK_STATEMENT.value)

    assert tiers["Txn Date"] == "TIER_1_EXACT"
    assert tiers["Particulars"] == "TIER_1_EXACT"
    assert canonical["opening_balance"] == Decimal("100000.00")
    assert canonical["closing_balance"] == Decimal("122500.50")
    assert canonical["statement_start_date"] == "2026-04-01"
    assert canonical["statement_end_date"] == "2026-04-30"

    txns = canonical["transactions"]
    assert len(txns) == 2
    assert txns[0]["txn_date"] == "2026-04-05"
    assert txns[0]["description"] == "UPI/998877/SWIGGY ORDER ID #4412 BANGALORE"
    assert txns[0]["debit"] == Decimal("2499.50")
    assert txns[0]["credit"] == Decimal("0.00")
    assert txns[0]["balance"] == Decimal("97500.50")

    assert txns[1]["txn_date"] == "2026-04-12"
    assert txns[1]["debit"] == Decimal("0.00")
    assert txns[1]["credit"] == Decimal("25000.00")
    assert txns[1]["balance"] == Decimal("122500.50")


class MockColumnLearner(ColumnLearner):
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def learn_mappings(
        self,
        unmatched_headers: list[str],
        sample_rows: list[dict[str, Any]],
        allowed_fields: list[str],
        doc_type: str,
    ) -> dict[str, str]:
        self.calls.append(
            {
                "unmatched_headers": unmatched_headers,
                "sample_rows": sample_rows,
                "allowed_fields": allowed_fields,
            }
        )
        mapping: dict[str, str] = {}
        for h in unmatched_headers:
            if h == "Party Ledger Memo":
                mapping[h] = "description"
        return mapping


@pytest.mark.asyncio
async def test_three_tier_column_resolver_and_promotion(db_session):
    seeded_count = await seed_column_aliases(db_session)
    assert seeded_count > 20

    learner = MockColumnLearner()
    headers = [
        "Date",               # Tier 1 exact -> txn_date
        "Withdrawl Amt",      # Tier 2 fuzzy >= 88 -> debit
        "Depositt Amt",       # Tier 2 fuzzy >= 88 -> credit
        "Party Ledger Memo",  # Tier 3 LLM -> description
        "Balance",            # Tier 1 exact -> balance
    ]
    sample_rows = [
        {
            "Date": "01/04/2026",
            "Withdrawl Amt": "500.00",
            "Depositt Amt": "",
            "Party Ledger Memo": "Office Stationery",
            "Balance": "9500.00",
        },
        {
            "Date": "02/04/2026",
            "Withdrawl Amt": "",
            "Depositt Amt": "1000.00",
            "Party Ledger Memo": "Client Advance",
            "Balance": "10500.00",
        },
        {
            "Date": "03/04/2026",
            "Withdrawl Amt": "100.00",
            "Depositt Amt": "",
            "Party Ledger Memo": "Should not be sent (max 2 sample rows)",
            "Balance": "10400.00",
        },
    ]

    mapping, tiers = await resolve_columns(
        headers,
        DocType.BANK_STATEMENT.value,
        sample_rows=sample_rows,
        db_session=db_session,
        llm_learner=learner,
    )

    assert mapping["Date"] == "txn_date"
    assert tiers["Date"] == "TIER_1_EXACT"

    assert mapping["Withdrawl Amt"] == "debit"
    assert tiers["Withdrawl Amt"] == "TIER_2_FUZZY"

    assert mapping["Depositt Amt"] == "credit"
    assert tiers["Depositt Amt"] == "TIER_2_FUZZY"

    assert mapping["Party Ledger Memo"] == "description"
    assert tiers["Party Ledger Memo"] == "TIER_3_LLM"

    # Verify Tier 3 received ONLY unmatched headers and at most 2 sample rows
    assert len(learner.calls) == 1
    assert learner.calls[0]["unmatched_headers"] == ["Party Ledger Memo"]
    assert len(learner.calls[0]["sample_rows"]) == 2
    assert list(learner.calls[0]["sample_rows"][0].keys()) == ["Party Ledger Memo"]

    # Verify DB saved AUTO_LEARNED and can promote to VERIFIED
    norm = normalize_header("Party Ledger Memo")
    alias_row = (
        await db_session.execute(
            select(ColumnAlias).where(
                ColumnAlias.raw_header_normalized == norm,
                ColumnAlias.doc_type == DocType.BANK_STATEMENT.value,
            )
        )
    ).scalar_one()
    assert alias_row.status == AliasStatus.AUTO_LEARNED.value

    promoted = await promote_column_aliases_verified(db_session, DocType.BANK_STATEMENT.value)
    assert promoted == 1
    await db_session.refresh(alias_row)
    assert alias_row.status == AliasStatus.VERIFIED.value


@pytest.mark.asyncio
async def test_gst_invoice_indian_synonyms_and_normalization():
    raw_gst = {
        "Tax Invoice No": "TAX/26-27/0089",
        "Dated": "18/04/2026",
        "Supplier Name": "Bharat Logistics Pvt Ltd",
        "GSTIN/UIN": "27aabcu9603r1zm",
        "Buyer GSTIN": "27AAACC1206D1Z5",
        "HSN/SAC": "9965",
        "Assessable Value": "₹ 1,25,000.50",
        "Central Tax": "₹ 11,250.05",
        "State Tax": "₹ 11,250.05",
        "Round Off": "-0.60",
        "Net Payable": "INR 1,47,500.00",
        "items": [
            {
                "Item": "Freight Charges",
                "HSN/SAC": "9965",
                "Qty": "1",
                "Rate": "₹ 1,25,000.50",
                "Disc": "0.00",
                "Line Total": "₹ 1,25,000.50",
            }
        ],
    }

    canonical, tiers = await normalize_indian_data(
        raw_gst, DocType.GST_PURCHASE_INVOICE.value
    )

    assert tiers["Tax Invoice No"] == "TIER_1_EXACT"
    assert tiers["GSTIN/UIN"] == "TIER_1_EXACT"
    assert tiers["Assessable Value"] == "TIER_1_EXACT"
    assert tiers["Net Payable"] == "TIER_1_EXACT"

    assert canonical["invoice_no"] == "TAX/26-27/0089"
    assert canonical["invoice_date"] == "2026-04-18"
    assert canonical["vendor_gstin"] == "27AABCU9603R1ZM"
    assert canonical["taxable_value"] == Decimal("125000.50")
    assert canonical["cgst_amount"] == Decimal("11250.05")
    assert canonical["sgst_amount"] == Decimal("11250.05")
    assert canonical["round_off"] == Decimal("-0.60")
    assert canonical["grand_total"] == Decimal("147500.00")
    assert len(canonical["line_items"]) == 1
    assert canonical["line_items"][0]["line_total"] == Decimal("125000.50")


def test_parse_signed_od_cc_balance():
    assert parse_signed_balance("4,50,000.00 Dr") == Decimal("-450000.00")
    assert parse_signed_balance("₹ 1,25,000.50 DR") == Decimal("-125000.50")
    assert parse_signed_balance("50,000.00 Cr") == Decimal("50000.00")
    assert parse_signed_balance("0.00 Dr") == Decimal("0.00")
    assert parse_signed_balance("-75,000.00") == Decimal("-75000.00")


@pytest.mark.asyncio
async def test_reverse_chronological_bank_statement_and_od_cc_normalization():
    raw_reverse_od = {
        "bank_name": "SBI Overdraft Account",
        "statement_start_date": "01/04/2026",
        "statement_end_date": "30/04/2026",
        "opening_balance": "4,50,000.00 Dr",
        "closing_balance": "50,000.00 Dr",
        "rows": [
            {
                "Date": "25/04/2026",
                "Narration": "Vendor Payout NEFT",
                "Debit": "1,50,000.00",
                "Credit": "",
                "Balance": "50,000.00 Dr",
            },
            {
                "Date": "14/04/2026",
                "Narration": "Customer Collection RTGS",
                "Debit": "",
                "Credit": "6,00,000.00",
                "Balance": "1,00,000.00 Cr",
            },
            {
                "Date": "03/04/2026",
                "Narration": "Working Capital Drawdown",
                "Debit": "50,000.00",
                "Credit": "",
                "Balance": "5,00,000.00 Dr",
            },
        ],
    }

    canonical, _tiers = await normalize_indian_data(
        raw_reverse_od, DocType.BANK_STATEMENT.value
    )
    assert canonical["opening_balance"] == Decimal("-450000.00")
    assert canonical["closing_balance"] == Decimal("-50000.00")

    txns = canonical["transactions"]
    assert [t["txn_date"] for t in txns] == ["2026-04-03", "2026-04-14", "2026-04-25"]
    assert [t["row_index"] for t in txns] == [0, 1, 2]
    assert [t["balance"] for t in txns] == [
        Decimal("-500000.00"),
        Decimal("100000.00"),
        Decimal("-50000.00"),
    ]


