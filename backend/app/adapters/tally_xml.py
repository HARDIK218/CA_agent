from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
import uuid
import xml.etree.ElementTree as ET
from typing import Any, Optional

from backend.app.config import get_settings
from backend.app.db.schemas import DocType, coerce_decimal


SUSPENSE_LEDGER_NAME = "Suspense / New Vendor"


class TallyExportValidationError(ValueError):
    """Raised when transactions cannot be exported cleanly to TallyPrime Draft XML."""


@dataclass(frozen=True)
class TallyLedgerLine:
    ledger_name: str
    amount: Decimal  # Negative = Debit (ISDEEMEDPOSITIVE=Yes), Positive = Credit (ISDEEMEDPOSITIVE=No)

    @property
    def is_deemed_positive(self) -> str:
        return "Yes" if self.amount < Decimal("0.00") else "No"


def _format_yyyymmdd(val: Any) -> str:
    if isinstance(val, datetime):
        return val.date().strftime("%Y%m%d")
    if isinstance(val, date):
        return val.strftime("%Y%m%d")
    if isinstance(val, str):
        clean = val.strip()
        return date.fromisoformat(clean).strftime("%Y%m%d")
    raise TallyExportValidationError(f"Invalid voucher date: {val!r}")


def _quantize_2dp(val: Decimal) -> Decimal:
    return val.quantize(Decimal("0.01"))


class TallyExporter(ABC):
    """Abstract interface for exporting verified draft vouchers to Tally XML."""

    @abstractmethod
    def generate_vouchers_xml(
        self,
        *,
        company_name: str,
        doc_type: str,
        transactions: list[dict[str, Any]],
        client_ledgers: list[dict[str, Any]],
        archived_file_url: str,
        canonical_payload: Optional[dict[str, Any]] = None,
    ) -> str:
        """Generate TallyPrime XML string for verified transactions."""


class TallyPrimeXMLExporter(TallyExporter):
    """TallyPrime Draft/Optional XML exporter built strictly via xml.etree.ElementTree."""

    def _find_ledger_name(
        self,
        candidates: list[str],
        ledger_names_by_lower: dict[str, str],
        default: str,
    ) -> str:
        for cand in candidates:
            if cand.lower() in ledger_names_by_lower:
                return ledger_names_by_lower[cand.lower()]
        return default

    def _build_gst_invoice_entries(
        self,
        *,
        is_sales: bool,
        party_ledger_name: str,
        payload: dict[str, Any],
        ledger_names_by_lower: dict[str, str],
    ) -> tuple[str, str, str, list[TallyLedgerLine]]:
        voucher_type = "Sales" if is_sales else "Purchase"
        voucher_no = str(payload.get("invoice_no") or "").strip() or "DRAFT-INV"
        vch_date = _format_yyyymmdd(payload.get("invoice_date"))

        taxable = _quantize_2dp(coerce_decimal(payload.get("taxable_value") or "0.00"))
        cgst = _quantize_2dp(coerce_decimal(payload.get("cgst_amount") or "0.00"))
        sgst = _quantize_2dp(coerce_decimal(payload.get("sgst_amount") or "0.00"))
        igst = _quantize_2dp(coerce_decimal(payload.get("igst_amount") or "0.00"))
        cess = _quantize_2dp(coerce_decimal(payload.get("cess_amount") or "0.00"))
        round_off = _quantize_2dp(coerce_decimal(payload.get("round_off") or "0.00"))
        grand_total = _quantize_2dp(coerce_decimal(payload.get("grand_total") or "0.00"))

        computed = taxable + cgst + sgst + igst + cess + round_off
        residual = grand_total - computed
        if abs(residual) > Decimal("0.01"):
            raise TallyExportValidationError(
                f"Invoice {voucher_no} cannot balance to zero: computed {computed} vs grand_total {grand_total}"
            )
        effective_round_off = round_off + residual

        tax_ledgers_map = payload.get("tax_ledgers") or {}
        head_prefix = "Output" if is_sales else "Input"
        contra_ledger = (
            self._find_ledger_name(
                ["Sales Account", "Sales - GST", "Sales"],
                ledger_names_by_lower,
                "Sales Account",
            )
            if is_sales
            else self._find_ledger_name(
                ["Purchase - GST", "Purchase Account", "Purchases", "Purchase"],
                ledger_names_by_lower,
                "Purchase - GST",
            )
        )

        entries: list[TallyLedgerLine] = []
        if is_sales:
            # Sales: Buyer Debit (-grand_total), Sales/Taxes/RoundOff Credit (+amounts)
            entries.append(TallyLedgerLine(party_ledger_name, -grand_total))
            if taxable != Decimal("0.00"):
                entries.append(TallyLedgerLine(contra_ledger, taxable))
            if cgst != Decimal("0.00"):
                cgst_name = self._find_ledger_name(
                    [str(tax_ledgers_map.get("cgst") or ""), f"{head_prefix} CGST", "CGST"],
                    ledger_names_by_lower,
                    f"{head_prefix} CGST",
                )
                entries.append(TallyLedgerLine(cgst_name, cgst))
            if sgst != Decimal("0.00"):
                sgst_name = self._find_ledger_name(
                    [str(tax_ledgers_map.get("sgst") or ""), f"{head_prefix} SGST", "SGST"],
                    ledger_names_by_lower,
                    f"{head_prefix} SGST",
                )
                entries.append(TallyLedgerLine(sgst_name, sgst))
            if igst != Decimal("0.00"):
                igst_name = self._find_ledger_name(
                    [str(tax_ledgers_map.get("igst") or ""), f"{head_prefix} IGST", "IGST"],
                    ledger_names_by_lower,
                    f"{head_prefix} IGST",
                )
                entries.append(TallyLedgerLine(igst_name, igst))
            if cess != Decimal("0.00"):
                cess_name = self._find_ledger_name(
                    [f"{head_prefix} Cess", "Cess"],
                    ledger_names_by_lower,
                    f"{head_prefix} Cess",
                )
                entries.append(TallyLedgerLine(cess_name, cess))
            if effective_round_off != Decimal("0.00"):
                ro_name = self._find_ledger_name(
                    ["Round Off", "Rounding Off"],
                    ledger_names_by_lower,
                    "Round Off",
                )
                entries.append(TallyLedgerLine(ro_name, effective_round_off))
        else:
            # Purchase: Expense/Taxes/RoundOff Debit (-amounts), Supplier Party Credit (+grand_total)
            if taxable != Decimal("0.00"):
                entries.append(TallyLedgerLine(contra_ledger, -taxable))
            if cgst != Decimal("0.00"):
                cgst_name = self._find_ledger_name(
                    [str(tax_ledgers_map.get("cgst") or ""), f"{head_prefix} CGST", "CGST"],
                    ledger_names_by_lower,
                    f"{head_prefix} CGST",
                )
                entries.append(TallyLedgerLine(cgst_name, -cgst))
            if sgst != Decimal("0.00"):
                sgst_name = self._find_ledger_name(
                    [str(tax_ledgers_map.get("sgst") or ""), f"{head_prefix} SGST", "SGST"],
                    ledger_names_by_lower,
                    f"{head_prefix} SGST",
                )
                entries.append(TallyLedgerLine(sgst_name, -sgst))
            if igst != Decimal("0.00"):
                igst_name = self._find_ledger_name(
                    [str(tax_ledgers_map.get("igst") or ""), f"{head_prefix} IGST", "IGST"],
                    ledger_names_by_lower,
                    f"{head_prefix} IGST",
                )
                entries.append(TallyLedgerLine(igst_name, -igst))
            if cess != Decimal("0.00"):
                cess_name = self._find_ledger_name(
                    [f"{head_prefix} Cess", "Cess"],
                    ledger_names_by_lower,
                    f"{head_prefix} Cess",
                )
                entries.append(TallyLedgerLine(cess_name, -cess))
            if effective_round_off != Decimal("0.00"):
                ro_name = self._find_ledger_name(
                    ["Round Off", "Rounding Off"],
                    ledger_names_by_lower,
                    "Round Off",
                )
                entries.append(TallyLedgerLine(ro_name, -effective_round_off))
            entries.append(TallyLedgerLine(party_ledger_name, grand_total))

        return voucher_type, voucher_no, vch_date, entries

    def _build_bank_txn_entries(
        self,
        *,
        party_ledger_name: str,
        txn_json: dict[str, Any],
        bank_ledger_name: str,
    ) -> tuple[str, str, str, list[TallyLedgerLine]]:
        vch_date = _format_yyyymmdd(txn_json.get("txn_date"))
        debit = _quantize_2dp(coerce_decimal(txn_json.get("debit") or "0.00"))
        credit = _quantize_2dp(coerce_decimal(txn_json.get("credit") or "0.00"))
        ref_no = str(txn_json.get("ref_no") or f"ROW-{txn_json.get('row_index', 0)}").strip()

        if debit > Decimal("0.00") and credit == Decimal("0.00"):
            voucher_type = "Payment"
            entries = [
                TallyLedgerLine(party_ledger_name, -debit),
                TallyLedgerLine(bank_ledger_name, debit),
            ]
        elif credit > Decimal("0.00") and debit == Decimal("0.00"):
            voucher_type = "Receipt"
            entries = [
                TallyLedgerLine(bank_ledger_name, -credit),
                TallyLedgerLine(party_ledger_name, credit),
            ]
        else:
            raise TallyExportValidationError(
                f"Bank transaction {ref_no} must have strictly either debit or credit > 0"
            )
        return voucher_type, ref_no, vch_date, entries

    def _build_receipt_entries(
        self,
        *,
        party_ledger_name: str,
        txn_json: dict[str, Any],
        ledger_names_by_lower: dict[str, str],
    ) -> tuple[str, str, str, list[TallyLedgerLine]]:
        vch_date = _format_yyyymmdd(txn_json.get("receipt_date"))
        total_amt = _quantize_2dp(coerce_decimal(txn_json.get("total_amount") or "0.00"))
        voucher_no = str(txn_json.get("receipt_no") or "RCPT-01").strip()
        cash_ledger = self._find_ledger_name(
            ["Cash", "Petty Cash", "Cash-in-Hand"],
            ledger_names_by_lower,
            "Cash",
        )
        entries = [
            TallyLedgerLine(party_ledger_name, -total_amt),
            TallyLedgerLine(cash_ledger, total_amt),
        ]
        return "Payment", voucher_no, vch_date, entries

    def generate_vouchers_xml(
        self,
        *,
        company_name: str,
        doc_type: str,
        transactions: list[dict[str, Any]],
        client_ledgers: list[dict[str, Any]],
        archived_file_url: str,
        canonical_payload: Optional[dict[str, Any]] = None,
    ) -> str:
        if not transactions:
            raise TallyExportValidationError("No extracted transactions available for Tally XML export")

        ledger_by_id = {str(l["id"]): l for l in client_ledgers if l.get("id")}
        ledger_names_by_lower = {
            str(l["ledger_name"]).strip().lower(): str(l["ledger_name"]).strip()
            for l in client_ledgers
            if l.get("ledger_name")
        }

        envelope = ET.Element("ENVELOPE")
        header = ET.SubElement(envelope, "HEADER")
        ET.SubElement(header, "TALLYREQUEST").text = "Import Data"

        body = ET.SubElement(envelope, "BODY")
        import_data = ET.SubElement(body, "IMPORTDATA")
        req_desc = ET.SubElement(import_data, "REQUESTDESC")
        ET.SubElement(req_desc, "REPORTNAME").text = "Vouchers"
        static_vars = ET.SubElement(req_desc, "STATICVARIABLES")
        ET.SubElement(static_vars, "SVCURRENTCOMPANY").text = (
            company_name or get_settings().tally_company_name
        )

        req_data = ET.SubElement(import_data, "REQUESTDATA")

        bank_ledger_name = "Bank Account"
        if canonical_payload and canonical_payload.get("bank_ledger_name"):
            bank_ledger_name = str(canonical_payload["bank_ledger_name"])
        else:
            for l in client_ledgers:
                if "bank" in str(l.get("ledger_group", "")).lower():
                    bank_ledger_name = str(l["ledger_name"])
                    break

        for txn in transactions:
            if txn.get("is_new_vendor"):
                raise TallyExportValidationError(
                    "Cannot export Tally XML: transaction has unresolved is_new_vendor=True"
                )

            mapped_id = str(txn.get("mapped_ledger_id") or "")
            txn_json = dict(txn.get("canonical_json") or {})
            party_ledger_name: Optional[str] = None
            if mapped_id and mapped_id in ledger_by_id:
                party_ledger_name = str(ledger_by_id[mapped_id]["ledger_name"])
            elif txn_json.get("mapped_ledger_name"):
                cand = str(txn_json["mapped_ledger_name"]).strip()
                if cand != SUSPENSE_LEDGER_NAME and cand.lower() in ledger_names_by_lower:
                    party_ledger_name = ledger_names_by_lower[cand.lower()]

            if not party_ledger_name or party_ledger_name == SUSPENSE_LEDGER_NAME:
                raise TallyExportValidationError(
                    "Cannot export Tally XML: transaction has an unmapped ledger"
                )

            txn_hash = str(txn.get("txn_hash") or "")
            if not txn_hash:
                raise TallyExportValidationError("Transaction missing deterministic txn_hash")

            if doc_type in {DocType.GST_PURCHASE_INVOICE.value, DocType.GST_SALES_INVOICE.value}:
                is_sales = doc_type == DocType.GST_SALES_INVOICE.value
                vch_type, vch_no, vch_date, entries = self._build_gst_invoice_entries(
                    is_sales=is_sales,
                    party_ledger_name=party_ledger_name,
                    payload=txn_json,
                    ledger_names_by_lower=ledger_names_by_lower,
                )
                narration_core = f"{vch_type} Inv {vch_no} - {party_ledger_name}"
            elif doc_type == DocType.BANK_STATEMENT.value:
                vch_type, vch_no, vch_date, entries = self._build_bank_txn_entries(
                    party_ledger_name=party_ledger_name,
                    txn_json=txn_json,
                    bank_ledger_name=bank_ledger_name,
                )
                desc = str(txn_json.get("description") or "").strip()
                narration_core = f"{desc} ({vch_no})"
            elif doc_type == DocType.SIMPLE_RECEIPT.value:
                vch_type, vch_no, vch_date, entries = self._build_receipt_entries(
                    party_ledger_name=party_ledger_name,
                    txn_json=txn_json,
                    ledger_names_by_lower=ledger_names_by_lower,
                )
                narration_core = f"Receipt {vch_no} - {party_ledger_name}"
            else:
                raise TallyExportValidationError(f"Unsupported doc_type for Tally XML: {doc_type}")

            # Strict double-entry zero-sum assertion
            total_sum = sum((e.amount for e in entries), Decimal("0.00"))
            if total_sum != Decimal("0.00"):
                raise TallyExportValidationError(
                    f"Voucher {vch_no} double-entry sum is {total_sum}, expected 0.00"
                )

            remote_id = f"ca-{txn_hash}"
            guid = str(uuid.uuid5(uuid.NAMESPACE_OID, txn_hash))
            narration = f"{narration_core} | Archived PDF: {archived_file_url}"

            tally_msg = ET.SubElement(req_data, "TALLYMESSAGE", {"xmlns:UDF": "TallyUDF"})
            voucher = ET.SubElement(
                tally_msg,
                "VOUCHER",
                {
                    "REMOTEID": remote_id,
                    "VCHTYPE": vch_type,
                    "ACTION": "Create",
                },
            )
            ET.SubElement(voucher, "DATE").text = vch_date
            ET.SubElement(voucher, "GUID").text = guid
            ET.SubElement(voucher, "VOUCHERTYPENAME").text = vch_type
            ET.SubElement(voucher, "VOUCHERNUMBER").text = vch_no
            ET.SubElement(voucher, "PARTYLEDGERNAME").text = party_ledger_name
            ET.SubElement(voucher, "NARRATION").text = narration
            ET.SubElement(voucher, "ISOPTIONAL").text = "Yes"

            for entry in entries:
                line_el = ET.SubElement(voucher, "ALLLEDGERENTRIES.LIST")
                ET.SubElement(line_el, "LEDGERNAME").text = entry.ledger_name
                ET.SubElement(line_el, "ISDEEMEDPOSITIVE").text = entry.is_deemed_positive
                ET.SubElement(line_el, "AMOUNT").text = f"{entry.amount:.2f}"

        ET.indent(envelope, space="  ")
        return ET.tostring(envelope, encoding="unicode", xml_declaration=True)
