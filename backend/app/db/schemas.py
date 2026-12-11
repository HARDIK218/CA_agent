from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from enum import Enum
import re
from typing import Annotated, Any, Literal, Optional
import uuid

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field


INDIAN_CURRENCY_PREFIX_RE = re.compile(r"(?i)(?:₹|rs\.?|inr)")


def coerce_decimal(value: Any) -> Decimal:
    """Coerce numeric inputs (int, str, Decimal, or JSON-parsed float) to Decimal safely.

    All arithmetic stays strictly in Decimal (no float arithmetic is ever performed).
    """
    if isinstance(value, bool):
        raise ValueError("Boolean cannot be coerced to Decimal")
    if isinstance(value, Decimal):
        if value.is_nan() or value.is_infinite():
            raise ValueError("NaN or infinite Decimal is not allowed")
        return value
    if isinstance(value, int):
        return Decimal(value)
    if isinstance(value, float):
        # Convert JSON-decoded float via str representation to Decimal without float math.
        dec = Decimal(str(value))
        if dec.is_nan() or dec.is_infinite():
            raise ValueError("NaN or infinite Decimal is not allowed")
        return dec
    if isinstance(value, str):
        cleaned = INDIAN_CURRENCY_PREFIX_RE.sub("", value).strip()
        if not cleaned:
            raise ValueError("Empty string cannot be coerced to Decimal")
        negative = False
        if cleaned.startswith("(") and cleaned.endswith(")"):
            negative = True
            cleaned = cleaned[1:-1].strip()
        cleaned = cleaned.replace(",", "").replace(" ", "")
        try:
            dec = Decimal(cleaned)
        except InvalidOperation as exc:
            raise ValueError(f"Invalid decimal value: {value!r}") from exc
        if negative:
            dec = -abs(dec)
        if dec.is_nan() or dec.is_infinite():
            raise ValueError("NaN or infinite Decimal is not allowed")
        return dec
    raise ValueError(f"Unsupported type for Decimal: {type(value).__name__}")


StrictDecimal = Annotated[Decimal, BeforeValidator(coerce_decimal)]


class ClientTier(str, Enum):
    INDIVIDUAL = "INDIVIDUAL"
    SMB = "SMB"
    CORPORATE = "CORPORATE"


class DocType(str, Enum):
    BANK_STATEMENT = "BANK_STATEMENT"
    GST_PURCHASE_INVOICE = "GST_PURCHASE_INVOICE"
    GST_SALES_INVOICE = "GST_SALES_INVOICE"
    SIMPLE_RECEIPT = "SIMPLE_RECEIPT"
    UNKNOWN = "UNKNOWN"


class RequestStatus(str, Enum):
    PENDING = "PENDING"
    RECEIVED = "RECEIVED"
    VERIFIED = "VERIFIED"
    NEEDS_REVIEW = "NEEDS_REVIEW"
    ESCALATED = "ESCALATED"
    SYNCED = "SYNCED"


class AliasStatus(str, Enum):
    SEEDED = "SEEDED"
    AUTO_LEARNED = "AUTO_LEARNED"
    VERIFIED = "VERIFIED"


class ErrorCode(str, Enum):
    ERR_PDF_LOCKED = "ERR_PDF_LOCKED"
    ERR_UNREADABLE_SCAN = "ERR_UNREADABLE_SCAN"
    ERR_DUPLICATE_FILE = "ERR_DUPLICATE_FILE"
    ERR_WRONG_DOC_TYPE = "ERR_WRONG_DOC_TYPE"
    ERR_ROW_BALANCE_MISMATCH = "ERR_ROW_BALANCE_MISMATCH"
    ERR_SUMMARY_MISMATCH = "ERR_SUMMARY_MISMATCH"
    ERR_LINE_MATH_MISMATCH = "ERR_LINE_MATH_MISMATCH"
    ERR_INVOICE_TOTAL_MISMATCH = "ERR_INVOICE_TOTAL_MISMATCH"
    ERR_INVALID_GSTIN = "ERR_INVALID_GSTIN"
    ERR_GST_INTRASTATE_SPLIT = "ERR_GST_INTRASTATE_SPLIT"
    ERR_GST_INTERSTATE_SPLIT = "ERR_GST_INTERSTATE_SPLIT"
    ERR_MISSING_TAX = "ERR_MISSING_TAX"
    ERR_OUT_OF_PERIOD = "ERR_OUT_OF_PERIOD"
    ERR_INCOMPLETE_PERIOD = "ERR_INCOMPLETE_PERIOD"
    ERR_DUPLICATE_TRANSACTION = "ERR_DUPLICATE_TRANSACTION"
    ERR_SCHEMA_MISSING_FIELD = "ERR_SCHEMA_MISSING_FIELD"
    ERR_NEW_VENDOR_SUSPENSE = "ERR_NEW_VENDOR_SUSPENSE"


class ValidationErrorItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str
    row_index: Optional[int] = None
    message: str
    field: Optional[str] = None
    expected: Optional[str] = None
    actual: Optional[str] = None


class ValidationResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    is_valid: bool
    errors: list[ValidationErrorItem] = Field(default_factory=list)
    warnings: list[ValidationErrorItem] = Field(default_factory=list)
    checked_layers: list[str] = Field(default_factory=list)
    txn_hashes: list[str] = Field(default_factory=list)


class BankTransactionRow(BaseModel):
    model_config = ConfigDict(extra="ignore")

    row_index: int = 0
    txn_date: date
    value_date: Optional[date] = None
    description: str = Field(..., min_length=1)
    ref_no: Optional[str] = None
    debit: StrictDecimal = Decimal("0.00")
    credit: StrictDecimal = Decimal("0.00")
    balance: StrictDecimal


class BankStatementCanonical(BaseModel):
    model_config = ConfigDict(extra="ignore")

    doc_type: Literal["BANK_STATEMENT"] = "BANK_STATEMENT"
    account_number_last4: Optional[str] = None
    bank_name: Optional[str] = None
    statement_start_date: date
    statement_end_date: date
    opening_balance: StrictDecimal
    closing_balance: StrictDecimal
    printed_total_debits: Optional[StrictDecimal] = None
    printed_total_credits: Optional[StrictDecimal] = None
    transactions: list[BankTransactionRow] = Field(..., min_length=1)


class GSTInvoiceLineItem(BaseModel):
    model_config = ConfigDict(extra="ignore")

    row_index: int = 0
    description: str = Field(..., min_length=1)
    hsn_sac: Optional[str] = None
    qty: StrictDecimal = Decimal("1")
    unit_price: StrictDecimal
    discount: StrictDecimal = Decimal("0.00")
    taxable_value: Optional[StrictDecimal] = None
    gst_rate: Optional[StrictDecimal] = None
    cgst_amount: StrictDecimal = Decimal("0.00")
    sgst_amount: StrictDecimal = Decimal("0.00")
    igst_amount: StrictDecimal = Decimal("0.00")
    cess_amount: StrictDecimal = Decimal("0.00")
    line_total: StrictDecimal


class GSTInvoiceCanonical(BaseModel):
    model_config = ConfigDict(extra="ignore")

    doc_type: Literal["GST_PURCHASE_INVOICE", "GST_SALES_INVOICE"] = "GST_PURCHASE_INVOICE"
    invoice_no: str = Field(..., min_length=1)
    invoice_date: date
    vendor_name: str = Field(..., min_length=1)
    vendor_gstin: Optional[str] = None
    buyer_name: Optional[str] = None
    buyer_gstin: Optional[str] = None
    place_of_supply: Optional[str] = None
    hsn_sac: Optional[str] = None
    is_rcm: bool = False
    is_exempt: bool = False
    is_zero_rated: bool = False
    tax_remarks: Optional[str] = None
    taxable_value: StrictDecimal
    cgst_amount: StrictDecimal = Decimal("0.00")
    sgst_amount: StrictDecimal = Decimal("0.00")
    igst_amount: StrictDecimal = Decimal("0.00")
    cess_amount: StrictDecimal = Decimal("0.00")
    round_off: StrictDecimal = Decimal("0.00")
    grand_total: StrictDecimal
    line_items: list[GSTInvoiceLineItem] = Field(default_factory=list)


class SimpleReceiptCanonical(BaseModel):
    model_config = ConfigDict(extra="ignore")

    doc_type: Literal["SIMPLE_RECEIPT"] = "SIMPLE_RECEIPT"
    receipt_no: Optional[str] = None
    receipt_date: date
    merchant_name: str = Field(..., min_length=1)
    description: Optional[str] = None
    amount: StrictDecimal
    tax_amount: StrictDecimal = Decimal("0.00")
    round_off: StrictDecimal = Decimal("0.00")
    total_amount: StrictDecimal
    payment_mode: Optional[str] = None


class ClientProfile(BaseModel):
    """Lightweight client representation used across LangGraph nodes and validators."""

    model_config = ConfigDict(from_attributes=True, extra="ignore")

    id: uuid.UUID
    name: str
    gstin: Optional[str] = None
    pan: Optional[str] = None
    dob_or_incorp_date: Optional[date] = None
    account_last4: Optional[str] = None
    whatsapp_number: Optional[str] = None
    email: Optional[str] = None
    region: str = "IN"
    tier: ClientTier = ClientTier.SMB
    last_inbound_message_at: Optional[datetime] = None


class ClientCreate(BaseModel):
    name: str
    gstin: Optional[str] = None
    pan: Optional[str] = None
    dob_or_incorp_date: Optional[date] = None
    account_last4: Optional[str] = None
    whatsapp_number: Optional[str] = None
    email: Optional[str] = None
    region: str = "IN"
    tier: ClientTier = ClientTier.SMB


class ClientRead(ClientProfile):
    is_active: bool = True
    created_at: datetime


class DocumentRequestRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    client_id: uuid.UUID
    parent_request_id: Optional[uuid.UUID] = None
    filing_period: str
    doc_type: str
    internal_due_date: date
    status: str
    reminder_count: int
    error_codes: list[dict[str, Any]]
    raw_file_uri: Optional[str] = None
    archived_file_url: Optional[str] = None
    file_sha256: Optional[str] = None


class HealthResponse(BaseModel):
    status: str
    app_name: str
    environment: str
