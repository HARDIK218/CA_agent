"""Idempotent CLI script seeding realistic Indian CA Maker-Checker demo data."""
from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import io
import uuid

import pikepdf
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.adapters.storage import StorageBackend, get_configured_storage
from backend.app.db.models import (
    AuditLog,
    Base,
    Client,
    ClientLedger,
    DocumentRequest,
    ExtractedTransaction,
)
from backend.app.db.schemas import ClientTier, DocType, ErrorCode, RequestStatus
from backend.app.db.session import create_engine_and_sessionmaker
from backend.app.graph.node_map_ledgers import SUSPENSE_LEDGER_NAME
from backend.app.graph.node_normalize import seed_column_aliases
from backend.app.graph.node_validate_math import compute_txn_hash


DEMO_CLIENT_PAN = "AAACM4412R"
DEMO_PERIOD = "2026-04"


def _make_demo_pdf(lines: list[str]) -> bytes:
    pdf = pikepdf.new()
    font_dict = pikepdf.Dictionary(
        Type=pikepdf.Name.Font,
        Subtype=pikepdf.Name.Type1,
        BaseFont=pikepdf.Name.Helvetica,
    )
    resources = pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=font_dict))
    page = pdf.add_blank_page(page_size=(595, 842))

    stream_cmds = ["BT", "/F1 11 Tf", "50 780 Td", "15 TL"]
    for idx, line in enumerate(lines):
        esc = line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        stream_cmds.append(f"({esc}) Tj" if idx == 0 else f"T* ({esc}) Tj")
    stream_cmds.append("ET")
    page.obj[pikepdf.Name.Resources] = resources
    page.obj[pikepdf.Name.Contents] = pdf.make_stream(
        "\n".join(stream_cmds).encode("latin-1", errors="replace")
    )
    out = io.BytesIO()
    pdf.save(out)
    return out.getvalue()


async def seed_demo_data_async(
    db: AsyncSession, storage: StorageBackend
) -> dict[str, str]:
    """Seed sample client, Tally ledgers, and 4 traffic-light documents idempotently."""
    await seed_column_aliases(db)

    client = (
        await db.execute(select(Client).where(Client.pan == DEMO_CLIENT_PAN))
    ).scalar_one_or_none()
    if client is None:
        client = Client(
            name="Mehta Precision Tools Pvt Ltd",
            gstin="27AAACM4412R1Z8",
            pan=DEMO_CLIENT_PAN,
            dob_or_incorp_date=date(2016, 4, 15),
            account_last4="8842",
            whatsapp_number="+919820011223",
            email="accounts@mehtatools.in",
            tier=ClientTier.SMB.value,
            internal_due_day=10,
            is_active=True,
        )
        db.add(client)
        await db.flush()

    ledger_defs = [
        ("Apex Steel Suppliers", "Sundry Creditors", "27AABCU9603R1ZM"),
        ("Purchase - GST", "Purchase Accounts", None),
        ("Input CGST", "Duties & Taxes", None),
        ("Input SGST", "Duties & Taxes", None),
        ("Input IGST", "Duties & Taxes", None),
        ("Round Off", "Indirect Expenses", None),
        ("HDFC Bank - Current A/c", "Bank Accounts", None),
        ("Office Rent", "Indirect Expenses", None),
        ("Power Utility Bill", "Indirect Expenses", None),
        ("Customer Receipt RTGS", "Sundry Debtors", None),
    ]
    existing_ledgers = {
        l.ledger_name: l
        for l in (
            await db.execute(
                select(ClientLedger).where(ClientLedger.client_id == client.id)
            )
        )
        .scalars()
        .all()
    }
    for lname, lgroup, lgstin in ledger_defs:
        if lname not in existing_ledgers:
            obj = ClientLedger(
                client_id=client.id,
                ledger_name=lname,
                ledger_group=lgroup,
                gstin=lgstin,
            )
            db.add(obj)
            existing_ledgers[lname] = obj
    await db.flush()

    # Check if demo requests already seeded for this client
    existing_reqs = (
        await db.execute(
            select(DocumentRequest).where(DocumentRequest.client_id == client.id)
        )
    ).scalars().all()
    if len(existing_reqs) >= 4:
        await db.commit()
        return {"client_id": str(client.id), "status": "already_seeded"}

    # 1. VERIFIED GST Purchase Invoice ready for Tally Draft XML export
    inv_ok_pdf = _make_demo_pdf(
        [
            "TAX INVOICE",
            "Supplier: Apex Steel Suppliers (GSTIN: 27AABCU9603R1ZM)",
            "Buyer: Mehta Precision Tools Pvt Ltd (GSTIN: 27AAACM4412R1Z8)",
            "Invoice No: APEX/26-27/104 | Dated: 08/04/2026",
            "Taxable Value: Rs. 25,000.00 | CGST 9%: 2,250.00 | SGST 9%: 2,250.00",
            "Grand Total: Rs. 29,500.00",
        ]
    )
    inv_ok_uri = await storage.put_bytes(
        f"raw/{client.id}/{DEMO_PERIOD}/verified_apex_invoice.pdf", inv_ok_pdf
    )
    inv_ok_canonical = {
        "doc_type": DocType.GST_PURCHASE_INVOICE.value,
        "invoice_no": "APEX/26-27/104",
        "invoice_date": "2026-04-08",
        "vendor_name": "Apex Steel Suppliers",
        "vendor_gstin": "27AABCU9603R1ZM",
        "buyer_name": client.name,
        "buyer_gstin": client.gstin,
        "taxable_value": "25000.00",
        "cgst_amount": "2250.00",
        "sgst_amount": "2250.00",
        "igst_amount": "0.00",
        "cess_amount": "0.00",
        "round_off": "0.00",
        "grand_total": "29500.00",
        "mapped_ledger_name": "Apex Steel Suppliers",
        "tax_ledgers": {"cgst": "Input CGST", "sgst": "Input SGST"},
    }
    req_verified = DocumentRequest(
        client_id=client.id,
        filing_period=DEMO_PERIOD,
        doc_type=DocType.GST_PURCHASE_INVOICE.value,
        internal_due_date=date(2026, 5, 10),
        status=RequestStatus.VERIFIED.value,
        error_codes=[],
        raw_file_uri=inv_ok_uri,
        unlocked_file_uri=inv_ok_uri,
        file_sha256=hashlib.sha256(inv_ok_pdf).hexdigest(),
        canonical_payload=inv_ok_canonical,
    )
    db.add(req_verified)
    await db.flush()
    db.add(
        ExtractedTransaction(
            request_id=req_verified.id,
            txn_hash=compute_txn_hash(
                client.id, "2026-04-08", Decimal("29500.00"), "APEX/26-27/104"
            ),
            canonical_json=inv_ok_canonical,
            mapped_ledger_id=existing_ledgers["Apex Steel Suppliers"].id,
            is_new_vendor=False,
        )
    )

    # 2. NEEDS_REVIEW Bank Statement with pinpoint ERR_ROW_BALANCE_MISMATCH on row 1
    bank_pdf = _make_demo_pdf(
        [
            "HDFC BANK - STATEMENT OF ACCOUNT (01/04/2026 to 30/04/2026)",
            "Account: XXXX8842 | Opening Balance: Rs. 50,000.00 | Closing: Rs. 63,500.00",
            "02/04/2026 | Office Rent | Debit 12,000.00 | Balance 38,000.00",
            "12/04/2026 | Customer Receipt RTGS | Credit 30,000.00 | Balance 68,000.00",
            "24/04/2026 | Power Utility Bill | Debit 4,500.00 | Balance 63,500.00",
        ]
    )
    bank_uri = await storage.put_bytes(
        f"raw/{client.id}/{DEMO_PERIOD}/needs_review_hdfc_bank.pdf", bank_pdf
    )
    bank_txns = [
        {
            "row_index": 0,
            "txn_date": "2026-04-02",
            "description": "Office Rent",
            "ref_no": "UTR1001",
            "debit": "12000.00",
            "credit": "0.00",
            "balance": "38000.00",
            "mapped_ledger_name": "Office Rent",
        },
        {
            "row_index": 1,
            "txn_date": "2026-04-12",
            "description": "Customer Receipt RTGS",
            "ref_no": "UTR1002",
            "debit": "0.00",
            "credit": "30000.00",
            "balance": "68500.00",  # OCR misread 68,000.00 as 68,500.00 -> fixable inline!
            "mapped_ledger_name": "Customer Receipt RTGS",
        },
        {
            "row_index": 2,
            "txn_date": "2026-04-24",
            "description": "Power Utility Bill",
            "ref_no": "UTR1003",
            "debit": "4500.00",
            "credit": "0.00",
            "balance": "63500.00",
            "mapped_ledger_name": "Power Utility Bill",
        },
    ]
    bank_canonical = {
        "doc_type": DocType.BANK_STATEMENT.value,
        "account_number_last4": "8842",
        "bank_name": "HDFC Bank - Current A/c",
        "bank_ledger_name": "HDFC Bank - Current A/c",
        "statement_start_date": "2026-04-01",
        "statement_end_date": "2026-04-30",
        "opening_balance": "50000.00",
        "closing_balance": "63500.00",
        "transactions": bank_txns,
    }
    req_bank_err = DocumentRequest(
        client_id=client.id,
        filing_period=DEMO_PERIOD,
        doc_type=DocType.BANK_STATEMENT.value,
        internal_due_date=date(2026, 5, 10),
        status=RequestStatus.NEEDS_REVIEW.value,
        error_codes=[
            {
                "code": ErrorCode.ERR_ROW_BALANCE_MISMATCH.value,
                "row_index": 1,
                "field": "balance",
                "expected": "68000.00",
                "actual": "68500.00",
                "message": "Row 1 balance mismatch: expected 68000.00, extracted 68500.00",
            },
            {
                "code": ErrorCode.ERR_ROW_BALANCE_MISMATCH.value,
                "row_index": 2,
                "field": "balance",
                "expected": "64000.00",
                "actual": "63500.00",
                "message": "Row 2 balance mismatch due to Row 1 error: expected 64000.00, extracted 63500.00",
            },
        ],
        raw_file_uri=bank_uri,
        unlocked_file_uri=bank_uri,
        file_sha256=hashlib.sha256(bank_pdf).hexdigest(),
        canonical_payload=bank_canonical,
    )
    db.add(req_bank_err)
    await db.flush()
    for row in bank_txns:
        net = Decimal(row["credit"]) - Decimal(row["debit"])
        db.add(
            ExtractedTransaction(
                request_id=req_bank_err.id,
                txn_hash=compute_txn_hash(client.id, row["txn_date"], net, row["ref_no"]),
                canonical_json=row,
                mapped_ledger_id=existing_ledgers[row["mapped_ledger_name"]].id,
                is_new_vendor=False,
            )
        )

    # 3. NEEDS_REVIEW GST Invoice with unseen vendor (is_new_vendor = True)
    nv_pdf = _make_demo_pdf(
        [
            "TAX INVOICE",
            "Supplier: Kaveri Cloud Tech Pvt Ltd (GSTIN: 29AAACW3775F1Z8)",
            "Buyer: Mehta Precision Tools Pvt Ltd (GSTIN: 27AAACM4412R1Z8)",
            "Invoice No: KCT/2026/019 | Dated: 17/04/2026",
            "Taxable Value: Rs. 5,000.00 | IGST 18%: Rs. 900.00 | Total: Rs. 5,900.00",
        ]
    )
    nv_uri = await storage.put_bytes(
        f"raw/{client.id}/{DEMO_PERIOD}/new_vendor_kaveri.pdf", nv_pdf
    )
    nv_canonical = {
        "doc_type": DocType.GST_PURCHASE_INVOICE.value,
        "invoice_no": "KCT/2026/019",
        "invoice_date": "2026-04-17",
        "vendor_name": "Kaveri Cloud Tech Pvt Ltd",
        "vendor_gstin": "29AAACW3775F1Z8",
        "buyer_name": client.name,
        "buyer_gstin": client.gstin,
        "taxable_value": "5000.00",
        "cgst_amount": "0.00",
        "sgst_amount": "0.00",
        "igst_amount": "900.00",
        "cess_amount": "0.00",
        "round_off": "0.00",
        "grand_total": "5900.00",
        "mapped_ledger_name": SUSPENSE_LEDGER_NAME,
        "tax_ledgers": {"igst": "Input IGST"},
    }
    req_new_vendor = DocumentRequest(
        client_id=client.id,
        filing_period=DEMO_PERIOD,
        doc_type=DocType.GST_PURCHASE_INVOICE.value,
        internal_due_date=date(2026, 5, 10),
        status=RequestStatus.NEEDS_REVIEW.value,
        error_codes=[],
        raw_file_uri=nv_uri,
        unlocked_file_uri=nv_uri,
        file_sha256=hashlib.sha256(nv_pdf).hexdigest(),
        canonical_payload=nv_canonical,
    )
    db.add(req_new_vendor)
    await db.flush()
    db.add(
        ExtractedTransaction(
            request_id=req_new_vendor.id,
            txn_hash=compute_txn_hash(
                client.id, "2026-04-17", Decimal("5900.00"), "KCT/2026/019"
            ),
            canonical_json=nv_canonical,
            mapped_ledger_id=None,
            is_new_vendor=True,
        )
    )

    # 4. ESCALATED Day-10 missing document
    req_escalated = DocumentRequest(
        client_id=client.id,
        filing_period=DEMO_PERIOD,
        doc_type=DocType.GST_SALES_INVOICE.value,
        internal_due_date=date(2026, 5, 10),
        status=RequestStatus.ESCALATED.value,
        is_seeded=True,
        seeded_at=datetime.now(timezone.utc) - timedelta(days=10),
        reminder_count=3,
        last_reminded_at=datetime.now(timezone.utc) - timedelta(days=3),
        error_codes=[],
    )
    db.add(req_escalated)
    await db.flush()
    db.add(
        AuditLog(
            request_id=req_escalated.id,
            action="ESCALATED_DAY_10",
            actor="seed_demo_data",
            details={"note": "Demo Day-10 escalated missing GST Sales Invoice"},
        )
    )
    await db.commit()

    return {
        "client_id": str(client.id),
        "verified_request_id": str(req_verified.id),
        "bank_needs_review_id": str(req_bank_err.id),
        "new_vendor_needs_review_id": str(req_new_vendor.id),
        "escalated_request_id": str(req_escalated.id),
    }


async def main_async() -> None:
    engine, session_factory = create_engine_and_sessionmaker()
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    storage = get_configured_storage()
    async with session_factory() as session:
        result = await seed_demo_data_async(session, storage)
    await engine.dispose()
    print("Demo seed complete:", result)


if __name__ == "__main__":
    asyncio.run(main_async())
