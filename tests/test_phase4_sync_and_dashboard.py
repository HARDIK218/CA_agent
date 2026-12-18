from __future__ import annotations

from datetime import date
from decimal import Decimal
import json
import uuid
import xml.etree.ElementTree as ET

import httpx
from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import select

from backend.app.adapters.gdrive import (
    GoogleDriveArchiveAdapter,
    StorageArchiveAdapter,
    build_archive_filename,
)
from backend.app.adapters.tally_xml import (
    TallyExportValidationError,
    TallyPrimeXMLExporter,
)
from backend.app.adapters.zoho_books import ZohoBooksClient
from backend.app.db.models import (
    AuditLog,
    Client,
    ClientLedger,
    ColumnAlias,
    DocumentRequest,
    ExtractedTransaction,
)
from backend.app.db.schemas import AliasStatus, ClientTier, DocType, RequestStatus
from backend.app.db.session import get_db
from backend.app.main import create_app
from backend.app.routers.dashboard import get_archive_adapter, get_zoho_adapter
from scripts.seed_demo_data import seed_demo_data_async
from tests.test_workflow_e2e import make_text_pdf


def test_tally_xml_escaping_draft_guid_dates_and_zero_sum():
    exporter = TallyPrimeXMLExporter()
    ledger_id = str(uuid.uuid4())
    ledgers = [
        {
            "id": ledger_id,
            "ledger_name": "Sharma & Sons <HQ>",
            "ledger_group": "Sundry Creditors",
            "gstin": "27AABCU9603R1ZM",
        },
        {"id": str(uuid.uuid4()), "ledger_name": "Purchase - GST", "ledger_group": "Purchase Accounts"},
        {"id": str(uuid.uuid4()), "ledger_name": "Input CGST", "ledger_group": "Duties & Taxes"},
        {"id": str(uuid.uuid4()), "ledger_name": "Input SGST", "ledger_group": "Duties & Taxes"},
        {"id": str(uuid.uuid4()), "ledger_name": "Round Off", "ledger_group": "Indirect Expenses"},
    ]
    txns = [
        {
            "txn_hash": "a1b2c3d4e5f6070899887766554433221100aabbccddeeff",
            "mapped_ledger_id": ledger_id,
            "is_new_vendor": False,
            "canonical_json": {
                "invoice_no": "INV/26/001",
                "invoice_date": "2026-04-14",
                "vendor_name": "Sharma & Sons <HQ>",
                "taxable_value": "10000.00",
                "cgst_amount": "900.00",
                "sgst_amount": "900.00",
                "igst_amount": "0.00",
                "round_off": "-0.50",
                "grand_total": "11799.50",
                "tax_ledgers": {"cgst": "Input CGST", "sgst": "Input SGST"},
            },
        }
    ]

    xml_str_1 = exporter.generate_vouchers_xml(
        company_name="Mehta & Co Pvt Ltd",
        doc_type=DocType.GST_PURCHASE_INVOICE.value,
        transactions=txns,
        client_ledgers=ledgers,
        archived_file_url="https://drive.google.com/file/d/abc123/view",
    )
    xml_str_2 = exporter.generate_vouchers_xml(
        company_name="Mehta & Co Pvt Ltd",
        doc_type=DocType.GST_PURCHASE_INVOICE.value,
        transactions=txns,
        client_ledgers=ledgers,
        archived_file_url="https://drive.google.com/file/d/abc123/view",
    )

    # ElementTree parses well-formed escaped XML without errors
    root = ET.fromstring(xml_str_1)
    assert root.tag == "ENVELOPE"
    voucher = root.find("./BODY/IMPORTDATA/REQUESTDATA/TALLYMESSAGE/VOUCHER")
    assert voucher is not None
    assert voucher.findtext("DATE") == "20260414"
    assert voucher.findtext("ISOPTIONAL") == "Yes"
    assert voucher.findtext("PARTYLEDGERNAME") == "Sharma & Sons <HQ>"
    assert "https://drive.google.com/file/d/abc123/view" in (voucher.findtext("NARRATION") or "")

    # Deterministic GUID & REMOTEID across repeated runs
    root2 = ET.fromstring(xml_str_2)
    v2 = root2.find("./BODY/IMPORTDATA/REQUESTDATA/TALLYMESSAGE/VOUCHER")
    assert voucher.attrib["REMOTEID"] == v2.attrib["REMOTEID"]
    assert voucher.findtext("GUID") == v2.findtext("GUID")

    # Strict double-entry sign convention & exact zero-sum
    entries = voucher.findall("ALLLEDGERENTRIES.LIST")
    total = Decimal("0.00")
    for entry in entries:
        amt = Decimal(entry.findtext("AMOUNT") or "0.00")
        is_pos = entry.findtext("ISDEEMEDPOSITIVE")
        if amt < Decimal("0.00"):
            assert is_pos == "Yes"
        else:
            assert is_pos == "No"
        total += amt
    assert total == Decimal("0.00")


def test_tally_xml_blocks_unmapped_or_new_vendor():
    exporter = TallyPrimeXMLExporter()
    with pytest.raises(TallyExportValidationError, match="is_new_vendor=True"):
        exporter.generate_vouchers_xml(
            company_name="Client Co",
            doc_type=DocType.GST_PURCHASE_INVOICE.value,
            transactions=[
                {
                    "txn_hash": "deadbeef" * 8,
                    "mapped_ledger_id": None,
                    "is_new_vendor": True,
                    "canonical_json": {"invoice_no": "1", "invoice_date": "2026-04-10"},
                }
            ],
            client_ledgers=[],
            archived_file_url="https://drive.google.com/file/d/1/view",
        )


@pytest.mark.asyncio
async def test_zoho_books_draft_payload_and_gdrive_filename():
    # 1. Google Drive filename format & multipart upload mock
    fname = build_archive_filename(
        filing_period="2026-04",
        client_name="Sharma & Sons Pvt. Ltd.",
        doc_type="GST_PURCHASE_INVOICE",
    )
    assert fname == "2026-04_Sharma_Sons_Pvt_Ltd_GST_PURCHASE_INVOICE.pdf"

    def gdrive_handler(request: httpx.Request) -> httpx.Response:
        body = request.content.decode("utf-8", errors="ignore")
        assert fname in body
        return httpx.Response(200, json={"id": "gdrive_file_789"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(gdrive_handler)) as hc:
        gdrive = GoogleDriveArchiveAdapter(access_token="gd_tok", http_client=hc)
        url = await gdrive.archive_document(
            file_bytes=b"%PDF-1.4 test",
            filing_period="2026-04",
            client_name="Sharma & Sons Pvt. Ltd.",
            doc_type="GST_PURCHASE_INVOICE",
        )
    assert url == "https://drive.google.com/file/d/gdrive_file_789/view"

    # 2. Zoho Books draft bill payload
    zoho_calls: list[dict] = []

    def zoho_handler(request: httpx.Request) -> httpx.Response:
        zoho_calls.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(201, json={"code": 0, "bill": {"status": "draft"}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(zoho_handler)) as hc:
        zoho = ZohoBooksClient(org_id="org_1", access_token="z_tok", http_client=hc)
        res = await zoho.push_draft_record(
            doc_type=DocType.GST_PURCHASE_INVOICE.value,
            transactions=[
                {
                    "canonical_json": {
                        "invoice_no": "Z-101",
                        "invoice_date": "2026-04-12",
                        "vendor_name": "Sharma & Sons",
                        "grand_total": "1180.00",
                    }
                }
            ],
            archived_file_url=url,
        )
    assert res["status"] == "draft"
    assert zoho_calls[0]["status"] == "draft"
    assert url in zoho_calls[0]["notes"]


@pytest.mark.asyncio
async def test_dashboard_ledger_importer_revalidation_promotion_and_sync(
    db_session, memory_storage
):
    client = Client(
        name="Mehta & Co",
        gstin="27AAACM4412R1Z8",
        pan="AAACM4412R",
        tier=ClientTier.SMB.value,
    )
    db_session.add(client)

    # Seed an AUTO_LEARNED alias to confirm approval promotes it to VERIFIED
    learned_alias = ColumnAlias(
        raw_header_normalized="partyledgermemo",
        canonical_field="description",
        doc_type=DocType.BANK_STATEMENT.value,
        status=AliasStatus.AUTO_LEARNED.value,
    )
    db_session.add(learned_alias)
    await db_session.flush()

    pdf_bytes = make_text_pdf(["HDFC BANK STATEMENT\nOpening 10000 Closing 14000"])
    raw_uri = await memory_storage.put_bytes(
        f"raw/{client.id}/2026-04/bank.pdf", pdf_bytes
    )

    bad_payload = {
        "doc_type": "BANK_STATEMENT",
        "bank_name": "HDFC Bank",
        "statement_start_date": "2026-04-01",
        "statement_end_date": "2026-04-30",
        "opening_balance": "10000.00",
        "closing_balance": "14000.00",
        "transactions": [
            {
                "row_index": 0,
                "txn_date": "2026-04-03",
                "description": "Office Rent",
                "ref_no": "R1",
                "debit": "1000.00",
                "credit": "0.00",
                "balance": "9000.00",
            },
            {
                "row_index": 1,
                "txn_date": "2026-04-15",
                "description": "Client Deposit",
                "ref_no": "R2",
                "debit": "0.00",
                "credit": "5000.00",
                "balance": "14500.00",  # Wrong! Should be 14000.00
            },
        ],
    }
    doc_req = DocumentRequest(
        client_id=client.id,
        filing_period="2026-04",
        doc_type=DocType.BANK_STATEMENT.value,
        internal_due_date=date(2026, 5, 10),
        status=RequestStatus.NEEDS_REVIEW.value,
        error_codes=[
            {
                "code": "ERR_ROW_BALANCE_MISMATCH",
                "row_index": 1,
                "message": "Expected 14000.00",
            }
        ],
        raw_file_uri=raw_uri,
        unlocked_file_uri=raw_uri,
        canonical_payload=bad_payload,
    )
    db_session.add(doc_req)
    await db_session.flush()

    app = create_app(storage_dep=lambda: memory_storage)

    async def override_db():
        yield db_session

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_archive_adapter] = lambda: StorageArchiveAdapter(
        memory_storage
    )

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as ac:
        # 1. Import Tally ledgers via CSV (idempotent) + XML
        csv_content = (
            "ledger_name,ledger_group,gstin\n"
            "HDFC Bank,Bank Accounts,\n"
            "Office Rent,Indirect Expenses,\n"
        )
        r_csv = await ac.post(
            f"/api/clients/{client.id}/ledgers/import",
            files={"file": ("ledgers.csv", csv_content.encode("utf-8"), "text/csv")},
        )
        assert r_csv.status_code == 200
        assert r_csv.json()["imported_count"] == 2

        # Re-importing CSV + adding XML ledger updates existing & inserts new idempotently
        xml_master = (
            "<ENVELOPE><BODY><IMPORTDATA><REQUESTDATA><TALLYMESSAGE>"
            '<LEDGER NAME="Client Deposit"><PARENT>Sundry Debtors</PARENT></LEDGER>'
            '<LEDGER NAME="Office Rent"><PARENT>Indirect Expenses</PARENT></LEDGER>'
            "</TALLYMESSAGE></REQUESTDATA></IMPORTDATA></BODY></ENVELOPE>"
        )
        r_xml = await ac.post(
            f"/api/clients/{client.id}/ledgers/import",
            files={"file": ("master.xml", xml_master.encode("utf-8"), "text/xml")},
        )
        assert r_xml.status_code == 200
        assert r_xml.json()["imported_count"] == 1
        assert r_xml.json()["updated_count"] == 1

        # 2. Verify PDF preview endpoint streams PDF bytes
        r_pdf = await ac.get(f"/api/requests/{doc_req.id}/pdf")
        assert r_pdf.status_code == 200
        assert r_pdf.headers["content-type"] == "application/pdf"
        assert r_pdf.content.startswith(b"%PDF")

        # 3. Revalidate with still-broken math -> 422 blocked!
        r_fail = await ac.post(
            f"/api/requests/{doc_req.id}/revalidate-and-approve",
            json={"canonical_payload": bad_payload},
        )
        assert r_fail.status_code == 422

        # 4. Fix balance to 14000.00 and revalidate -> 200 VERIFIED + promotes alias!
        fixed_payload = json.loads(json.dumps(bad_payload))
        fixed_payload["transactions"][1]["balance"] = "14000.00"
        r_ok = await ac.post(
            f"/api/requests/{doc_req.id}/revalidate-and-approve",
            json={"canonical_payload": fixed_payload},
        )
        assert r_ok.status_code == 200
        assert r_ok.json()["approved"] is True
        assert r_ok.json()["status"] == "VERIFIED"
        assert r_ok.json()["promoted_aliases"] == 1

        await db_session.refresh(learned_alias)
        assert learned_alias.status == AliasStatus.VERIFIED.value

        # 5. Sync to Tally Draft XML -> archives PDF as YYYY-MM_ClientName_DocType.pdf & returns XML!
        r_sync = await ac.post(
            f"/api/requests/{doc_req.id}/sync",
            json={"target": "tally"},
        )
        assert r_sync.status_code == 200
        sync_data = r_sync.json()
        assert sync_data["status"] == "SYNCED"
        assert "2026-04_Mehta_Co_BANK_STATEMENT.pdf" in sync_data["archived_file_url"]
        xml_root = ET.fromstring(sync_data["xml_content"])
        assert len(xml_root.findall(".//VOUCHER")) == 2
        assert all(
            v.findtext("ISOPTIONAL") == "Yes"
            for v in xml_root.findall(".//VOUCHER")
        )

        # 6. Summary endpoint reflects SYNCED state
        r_sum = await ac.get("/api/dashboard/summary")
        assert r_sum.status_code == 200
        assert r_sum.json()["totals"]["SYNCED"] == 1

    # Verify AuditLog recorded approval and sync
    logs = (
        await db_session.execute(
            select(AuditLog).where(AuditLog.request_id == doc_req.id)
        )
    ).scalars().all()
    actions = {l.action for l in logs}
    assert "CA_REVALIDATED_AND_APPROVED" in actions
    assert "SYNCED_TALLY_DRAFT_XML" in actions


@pytest.mark.asyncio
async def test_demo_seed_script_idempotent(db_session, memory_storage):
    first = await seed_demo_data_async(db_session, memory_storage)
    assert "verified_request_id" in first

    second = await seed_demo_data_async(db_session, memory_storage)
    assert second["status"] == "already_seeded"

    reqs = (await db_session.execute(select(DocumentRequest))).scalars().all()
    assert len(reqs) == 4
    statuses = sorted(r.status for r in reqs)
    assert statuses == ["ESCALATED", "NEEDS_REVIEW", "NEEDS_REVIEW", "VERIFIED"]


@pytest.mark.asyncio
async def test_whatsapp_demo_simulator_and_local_pdf_unlock_pipeline(
    db_session, memory_storage
):
    seed_res = await seed_demo_data_async(db_session, memory_storage)
    client_id = seed_res["client_id"]

    app = create_app(storage_dep=lambda: memory_storage)

    async def override_db():
        yield db_session

    app.dependency_overrides[get_db] = override_db

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as ac:
        samples_resp = await ac.get("/api/demo/samples")
        assert samples_resp.status_code == 200
        samples = samples_resp.json()["samples"]
        assert any(
            s["filename"] == "01_hdfc_bank_statement_LOCKED_AAACM4412R.pdf"
            for s in samples
        )

        # Trigger WhatsApp upload simulation for the PAN-locked HDFC bank statement
        wa_resp = await ac.post(
            "/api/demo/whatsapp-upload",
            data={
                "client_id": client_id,
                "filing_period": "2026-04",
                "sample_filename": "01_hdfc_bank_statement_LOCKED_AAACM4412R.pdf",
            },
        )
        assert wa_resp.status_code == 200
        wa_data = wa_resp.json()
        assert wa_data["status"] == "accepted"
        assert wa_data["provider_message_id"].startswith("wamid.wa_")
        assert len(wa_data["pipeline_results"]) == 1
        p_res = wa_data["pipeline_results"][0]
        assert p_res["is_pdf_unlocked"] is True
        assert p_res["doc_type"] == "BANK_STATEMENT"
        assert p_res["status"] == "VERIFIED"

        # Verify summary tags the WhatsApp-ingested row with source_channel == "whatsapp"
        sum_resp = await ac.get("/api/dashboard/summary")
        assert sum_resp.status_code == 200
        wa_rows = [
            r
            for r in sum_resp.json()["requests"]
            if r["id"] == p_res["request_id"]
        ]
        assert len(wa_rows) == 1
        assert wa_rows[0]["source_channel"] == "whatsapp"
        assert wa_rows[0]["provider_message_id"] == wa_data["provider_message_id"]

