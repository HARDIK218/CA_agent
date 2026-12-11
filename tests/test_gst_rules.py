from decimal import Decimal
import uuid

from backend.app.db.schemas import ClientTier, DocType, ErrorCode
from backend.app.graph.node_validate_math import validate_document_math


def _base_gst_invoice(**overrides) -> dict:
    data = {
        "doc_type": "GST_PURCHASE_INVOICE",
        "invoice_no": "INV-2026-041",
        "invoice_date": "2026-04-14",
        "vendor_name": "Maharashtra Office Supplies",
        "vendor_gstin": "27AABCU9603R1ZM",
        "buyer_gstin": "27AAACC1206D1Z5",
        "taxable_value": Decimal("10000.00"),
        "cgst_amount": Decimal("900.00"),
        "sgst_amount": Decimal("900.00"),
        "igst_amount": Decimal("0.00"),
        "cess_amount": Decimal("0.00"),
        "round_off": Decimal("0.00"),
        "grand_total": Decimal("11800.00"),
        "line_items": [
            {
                "row_index": 0,
                "description": "Printer Cartridges",
                "qty": Decimal("10"),
                "unit_price": Decimal("1000.00"),
                "discount": Decimal("0.00"),
                "line_total": Decimal("10000.00"),
            }
        ],
    }
    data.update(overrides)
    return data


def test_intrastate_cgst_sgst_valid():
    invoice = _base_gst_invoice()
    result = validate_document_math(
        invoice,
        doc_type=DocType.GST_PURCHASE_INVOICE.value,
        filing_period="2026-04",
        client_profile={"id": str(uuid.uuid4()), "gstin": "27AAACC1206D1Z5", "tier": "SMB"},
    )
    assert result.is_valid is True


def test_intrastate_with_igst_or_unequal_cgst_sgst_fails():
    # Same state (27 == 27) but IGST charged
    inv1 = _base_gst_invoice(
        cgst_amount=Decimal("0.00"),
        sgst_amount=Decimal("0.00"),
        igst_amount=Decimal("1800.00"),
    )
    res1 = validate_document_math(
        inv1,
        doc_type=DocType.GST_PURCHASE_INVOICE.value,
        filing_period="2026-04",
        client_profile={"id": str(uuid.uuid4()), "gstin": "27AAACC1206D1Z5", "tier": "SMB"},
    )
    assert res1.is_valid is False
    assert any(e.code == ErrorCode.ERR_GST_INTRASTATE_SPLIT.value for e in res1.errors)

    # Same state (27 == 27) with CGST != SGST
    inv2 = _base_gst_invoice(
        cgst_amount=Decimal("1000.00"),
        sgst_amount=Decimal("800.00"),
        igst_amount=Decimal("0.00"),
    )
    res2 = validate_document_math(
        inv2,
        doc_type=DocType.GST_PURCHASE_INVOICE.value,
        filing_period="2026-04",
        client_profile={"id": str(uuid.uuid4()), "gstin": "27AAACC1206D1Z5", "tier": "SMB"},
    )
    assert res2.is_valid is False
    assert any(e.code == ErrorCode.ERR_GST_INTRASTATE_SPLIT.value for e in res2.errors)


def test_interstate_igst_valid_and_cgst_sgst_mismatch_fails():
    # Vendor in Karnataka (29), Client in Maharashtra (27) -> IGST valid
    valid_inter = _base_gst_invoice(
        vendor_gstin="29AAACW3775F1Z8",
        cgst_amount=Decimal("0.00"),
        sgst_amount=Decimal("0.00"),
        igst_amount=Decimal("1800.00"),
    )
    res_ok = validate_document_math(
        valid_inter,
        doc_type=DocType.GST_PURCHASE_INVOICE.value,
        filing_period="2026-04",
        client_profile={"id": str(uuid.uuid4()), "gstin": "27AAACC1206D1Z5", "tier": "SMB"},
    )
    assert res_ok.is_valid is True

    # Vendor 29, Client 27, but mistakenly split into CGST + SGST
    invalid_inter = _base_gst_invoice(
        vendor_gstin="29AAACW3775F1Z8",
        cgst_amount=Decimal("900.00"),
        sgst_amount=Decimal("900.00"),
        igst_amount=Decimal("0.00"),
    )
    res_bad = validate_document_math(
        invalid_inter,
        doc_type=DocType.GST_PURCHASE_INVOICE.value,
        filing_period="2026-04",
        client_profile={"id": str(uuid.uuid4()), "gstin": "27AAACC1206D1Z5", "tier": "SMB"},
    )
    assert res_bad.is_valid is False
    assert any(e.code == ErrorCode.ERR_GST_INTERSTATE_SPLIT.value for e in res_bad.errors)


def test_round_off_and_tax_rounding_tolerance():
    # Signed round_off makes grand_total exact
    inv_round = _base_gst_invoice(
        taxable_value=Decimal("1000.00"),
        cgst_amount=Decimal("90.30"),
        sgst_amount=Decimal("90.30"),
        round_off=Decimal("-0.60"),
        grand_total=Decimal("1180.00"),
        line_items=[],
    )
    res_round = validate_document_math(
        inv_round,
        doc_type=DocType.GST_PURCHASE_INVOICE.value,
        filing_period="2026-04",
        client_profile={"id": str(uuid.uuid4()), "gstin": "27AAACC1206D1Z5", "tier": "SMB"},
    )
    assert res_round.is_valid is True

    # 0.01 final tax rounding tolerance passes
    inv_tol = _base_gst_invoice(
        taxable_value=Decimal("1000.00"),
        cgst_amount=Decimal("90.00"),
        sgst_amount=Decimal("90.00"),
        round_off=Decimal("0.00"),
        grand_total=Decimal("1180.01"),
        line_items=[],
    )
    res_tol = validate_document_math(
        inv_tol,
        doc_type=DocType.GST_PURCHASE_INVOICE.value,
        filing_period="2026-04",
        client_profile={"id": str(uuid.uuid4()), "gstin": "27AAACC1206D1Z5", "tier": "SMB"},
    )
    assert res_tol.is_valid is True

    # 0.02 difference fails with ERR_INVOICE_TOTAL_MISMATCH
    inv_bad = _base_gst_invoice(
        taxable_value=Decimal("1000.00"),
        cgst_amount=Decimal("90.00"),
        sgst_amount=Decimal("90.00"),
        round_off=Decimal("0.00"),
        grand_total=Decimal("1180.02"),
        line_items=[],
    )
    res_bad = validate_document_math(
        inv_bad,
        doc_type=DocType.GST_PURCHASE_INVOICE.value,
        filing_period="2026-04",
        client_profile={"id": str(uuid.uuid4()), "gstin": "27AAACC1206D1Z5", "tier": "SMB"},
    )
    assert res_bad.is_valid is False
    assert any(e.code == ErrorCode.ERR_INVOICE_TOTAL_MISMATCH.value for e in res_bad.errors)


def test_rcm_and_exempt_zero_tax_rules():
    # Zero tax with RCM flag or raw text passes (including interstate RCM)
    inv_rcm = _base_gst_invoice(
        vendor_gstin="29AAACW3775F1Z8",
        cgst_amount=Decimal("0.00"),
        sgst_amount=Decimal("0.00"),
        igst_amount=Decimal("0.00"),
        grand_total=Decimal("10000.00"),
        is_rcm=True,
    )
    res_rcm = validate_document_math(
        inv_rcm,
        doc_type=DocType.GST_PURCHASE_INVOICE.value,
        filing_period="2026-04",
        client_profile={"id": str(uuid.uuid4()), "gstin": "27AAACC1206D1Z5", "tier": "SMB"},
        raw_text="Tax payable under Reverse Charge Mechanism (RCM)",
    )
    assert res_rcm.is_valid is True

    # Zero tax with "Exempt" in raw_text passes
    inv_exempt = _base_gst_invoice(
        cgst_amount=Decimal("0.00"),
        sgst_amount=Decimal("0.00"),
        igst_amount=Decimal("0.00"),
        grand_total=Decimal("10000.00"),
    )
    res_exempt = validate_document_math(
        inv_exempt,
        doc_type=DocType.GST_PURCHASE_INVOICE.value,
        filing_period="2026-04",
        client_profile={"id": str(uuid.uuid4()), "gstin": "27AAACC1206D1Z5", "tier": "SMB"},
        raw_text="Supply is Exempt under GST Notification",
    )
    assert res_exempt.is_valid is True

    # Zero tax without RCM/Exempt/Zero Rated fails with ERR_MISSING_TAX
    inv_missing_tax = _base_gst_invoice(
        cgst_amount=Decimal("0.00"),
        sgst_amount=Decimal("0.00"),
        igst_amount=Decimal("0.00"),
        grand_total=Decimal("10000.00"),
    )
    res_missing = validate_document_math(
        inv_missing_tax,
        doc_type=DocType.GST_PURCHASE_INVOICE.value,
        filing_period="2026-04",
        client_profile={"id": str(uuid.uuid4()), "gstin": "27AAACC1206D1Z5", "tier": "SMB"},
    )
    assert res_missing.is_valid is False
    assert any(e.code == ErrorCode.ERR_MISSING_TAX.value for e in res_missing.errors)


def test_gstin_regex_and_individual_or_simple_receipt_bypass():
    # Bad GSTIN on B2B fails
    inv_bad_gstin = _base_gst_invoice(vendor_gstin="27INVALIDGSTIN1")
    res_bad = validate_document_math(
        inv_bad_gstin,
        doc_type=DocType.GST_PURCHASE_INVOICE.value,
        filing_period="2026-04",
        client_profile={"id": str(uuid.uuid4()), "gstin": "27AAACC1206D1Z5", "tier": "SMB"},
    )
    assert res_bad.is_valid is False
    assert any(e.code == ErrorCode.ERR_INVALID_GSTIN.value for e in res_bad.errors)

    # Individual tier skips buyer GSTIN requirement
    inv_indiv = _base_gst_invoice(buyer_gstin=None)
    res_indiv = validate_document_math(
        inv_indiv,
        doc_type=DocType.GST_PURCHASE_INVOICE.value,
        filing_period="2026-04",
        client_profile={"id": str(uuid.uuid4()), "gstin": None, "tier": ClientTier.INDIVIDUAL.value},
    )
    assert res_indiv.is_valid is True

    # SIMPLE_RECEIPT skips GSTIN & GST split rules entirely
    receipt = {
        "doc_type": "SIMPLE_RECEIPT",
        "receipt_no": "RCP-101",
        "receipt_date": "2026-04-18",
        "merchant_name": "Local Cab Service",
        "amount": Decimal("450.00"),
        "tax_amount": Decimal("0.00"),
        "round_off": Decimal("0.00"),
        "total_amount": Decimal("450.00"),
    }
    res_rcpt = validate_document_math(
        receipt,
        doc_type=DocType.SIMPLE_RECEIPT.value,
        filing_period="2026-04",
        client_profile={"id": str(uuid.uuid4()), "tier": ClientTier.SMB.value},
    )
    assert res_rcpt.is_valid is True
