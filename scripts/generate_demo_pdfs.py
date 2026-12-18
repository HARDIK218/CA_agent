"""Generate realistic Indian CA demo PDF/PNG files inside demo_samples/ for video demos."""
from __future__ import annotations

import io
from pathlib import Path
from typing import Optional

import pikepdf
from PIL import Image, ImageDraw, ImageFilter


SAMPLES_DIR = Path(__file__).resolve().parent.parent / "demo_samples"


def _build_pdf(pages_lines: list[list[str]], *, password: Optional[str] = None) -> bytes:
    pdf = pikepdf.new()
    font_regular = pikepdf.Dictionary(
        Type=pikepdf.Name.Font,
        Subtype=pikepdf.Name.Type1,
        BaseFont=pikepdf.Name.Helvetica,
    )
    font_bold = pikepdf.Dictionary(
        Type=pikepdf.Name.Font,
        Subtype=pikepdf.Name.Type1,
        BaseFont=pikepdf.Name.Helvetica_Bold,
    )
    resources = pikepdf.Dictionary(
        Font=pikepdf.Dictionary(F1=font_regular, F2=font_bold)
    )

    for lines in pages_lines:
        page = pdf.add_blank_page(page_size=(595, 842))
        cmds = ["BT", "/F2 13 Tf", "45 785 Td", "18 TL"]
        for idx, line in enumerate(lines):
            esc = line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
            if idx == 0:
                cmds.append(f"({esc}) Tj")
                cmds.append("/F1 10 Tf")
                cmds.append("16 TL")
            else:
                cmds.append(f"T* ({esc}) Tj")
        cmds.append("ET")
        page.obj[pikepdf.Name.Resources] = resources
        page.obj[pikepdf.Name.Contents] = pdf.make_stream(
            "\n".join(cmds).encode("latin-1", errors="replace")
        )

    out = io.BytesIO()
    if password:
        pdf.save(
            out,
            encryption=pikepdf.Encryption(
                owner=f"{password}_owner",
                user=password,
                R=6,
            ),
        )
    else:
        pdf.save(out)
    return out.getvalue()


def generate_all_demo_samples() -> list[Path]:
    SAMPLES_DIR.mkdir(parents=True, exist_ok=True)
    created: list[Path] = []

    # 1. Password-protected HDFC Bank Statement (Password = AAACM4412R, client PAN!)
    bank_locked = _build_pdf(
        [
            [
                "HDFC BANK LTD - STATEMENT OF ACCOUNT",
                "Bank: HDFC Bank - Current A/c",
                "Account: XXXX8842 | Customer: Mehta Precision Tools Pvt Ltd",
                "Statement Period: 01/04/2026 to 30/04/2026",
                "Opening Balance: Rs. 1,00,000.00",
                "Closing Balance: Rs. 1,25,500.00",
                "------------------------------------------------------------------------",
                "Date | Narration | Ref No | Debit | Credit | Balance",
                "04/04/2026 | Office Rent | UTR9001 | 15,000.00 | | 85,000.00",
                "11/04/2026 | Customer Receipt RTGS | UTR9002 | | 45,000.00 | 1,30,000.00",
                "19/04/2026 | Power Utility Bill | UTR9003 | 4,500.00 | | 1,25,500.00",
                "------------------------------------------------------------------------",
                "This is a computer-generated statement and does not require signature.",
            ]
        ],
        password="AAACM4412R",
    )
    p1 = SAMPLES_DIR / "01_hdfc_bank_statement_LOCKED_AAACM4412R.pdf"
    p1.write_bytes(bank_locked)
    created.append(p1)

    # 2. Valid GST Purchase Invoice from known vendor Apex Steel Suppliers -> VERIFIED
    inv_valid = _build_pdf(
        [
            [
                "TAX INVOICE (ORIGINAL FOR RECIPIENT)",
                "Supplier Name: Apex Steel Suppliers",
                "Supplier GSTIN: 27AABCU9603R1ZM",
                "Buyer Name: Mehta Precision Tools Pvt Ltd",
                "Buyer GSTIN: 27AAACM4412R1Z8",
                "Invoice No: APEX-2026-881",
                "Invoice Date: 18/04/2026",
                "------------------------------------------------------------------------",
                "Description | HSN/SAC | Qty | Rate | Line Total",
                "CNC Alloy Steel Rods | 7228 | 10 | 4000.00 | 40000.00",
                "------------------------------------------------------------------------",
                "Taxable Value: Rs. 40,000.00",
                "CGST @ 9%: Rs. 3,600.00",
                "SGST @ 9%: Rs. 3,600.00",
                "Round Off: 0.00",
                "Grand Total: Rs. 47,200.00",
            ]
        ]
    )
    p2 = SAMPLES_DIR / "02_apex_steel_gst_invoice_VALID.pdf"
    p2.write_bytes(inv_valid)
    created.append(p2)

    # 3. GST Invoice with Intra-State IGST error + Unseen Vendor -> NEEDS_REVIEW
    inv_review = _build_pdf(
        [
            [
                "TAX INVOICE (ORIGINAL FOR RECIPIENT)",
                "Supplier Name: Sharma & Sons Engineering",
                "Supplier GSTIN: 27AABCS1122D1Z4",
                "Buyer Name: Mehta Precision Tools Pvt Ltd",
                "Buyer GSTIN: 27AAACM4412R1Z8",
                "Invoice No: SSE-2026-044",
                "Invoice Date: 21/04/2026",
                "------------------------------------------------------------------------",
                "Description | HSN/SAC | Qty | Rate | Line Total",
                "Precision Lathe Calibration | 9987 | 1 | 10000.00 | 10000.00",
                "------------------------------------------------------------------------",
                "Taxable Value: Rs. 10,000.00",
                "IGST @ 18%: Rs. 1,800.00",
                "Round Off: 0.00",
                "Grand Total: Rs. 11,800.00",
            ]
        ]
    )
    p3 = SAMPLES_DIR / "03_sharma_sons_gst_error_AND_new_vendor.pdf"
    p3.write_bytes(inv_review)
    created.append(p3)

    # 4. Bundled 2-page multi-bill PDF -> Node 3 splits into 2 child DocumentRequests!
    bundled = _build_pdf(
        [
            [
                "TAX INVOICE",
                "Supplier Name: Apex Steel Suppliers",
                "Supplier GSTIN: 27AABCU9603R1ZM",
                "Buyer Name: Mehta Precision Tools Pvt Ltd",
                "Buyer GSTIN: 27AAACM4412R1Z8",
                "Invoice No: SPLIT-INV-101",
                "Invoice Date: 14/04/2026",
                "Description | HSN/SAC | Qty | Rate | Line Total",
                "Industrial Coolant | 2710 | 2 | 2500.00 | 5000.00",
                "Taxable Value: Rs. 5,000.00",
                "CGST @ 9%: Rs. 450.00",
                "SGST @ 9%: Rs. 450.00",
                "Grand Total: Rs. 5,900.00",
            ],
            [
                "TAX INVOICE",
                "Supplier Name: Metro Packaging Co",
                "Supplier GSTIN: 29AAACW3775F1Z8",
                "Buyer Name: Mehta Precision Tools Pvt Ltd",
                "Buyer GSTIN: 27AAACM4412R1Z8",
                "Invoice No: SPLIT-INV-102",
                "Invoice Date: 15/04/2026",
                "Description | HSN/SAC | Qty | Rate | Line Total",
                "Corrugated Export Boxes | 4819 | 100 | 30.00 | 3000.00",
                "Taxable Value: Rs. 3,000.00",
                "IGST @ 18%: Rs. 540.00",
                "Grand Total: Rs. 3,540.00",
            ],
        ]
    )
    p4 = SAMPLES_DIR / "04_bundled_two_tax_invoices.pdf"
    p4.write_bytes(bundled)
    created.append(p4)

    # 5. Blurry Scan PNG -> Node 2 preflight rejects immediately (ERR_UNREADABLE_SCAN)
    img = Image.new("L", (800, 1000), color=255)
    draw = ImageDraw.Draw(img)
    for y in range(60, 900, 45):
        draw.text((50, y), "TAX INVOICE 27AABCU9603R1ZM AMOUNT 11800", fill=0)
    blurry = img.filter(ImageFilter.GaussianBlur(radius=6))
    p5 = SAMPLES_DIR / "05_blurry_receipt_scan.png"
    blurry.save(p5, format="PNG")
    created.append(p5)

    return created


if __name__ == "__main__":
    files = generate_all_demo_samples()
    for f in files:
        print(f"Generated: {f} ({f.stat().st_size} bytes)")
