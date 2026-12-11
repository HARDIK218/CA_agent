from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
import json
import re
from typing import Any, Optional

from dateutil import parser as dateutil_parser
import httpx
from rapidfuzz import fuzz, process
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.config import get_settings
from backend.app.db.models import ColumnAlias
from backend.app.db.schemas import AliasStatus, DocType
from backend.app.graph.state import DocumentState


def normalize_header(header: str) -> str:
    """Normalize a raw table/field header to lowercase alphanumeric only."""
    return re.sub(r"[^a-z0-9]", "", str(header).lower())


# Seeded Indian synonym dictionary mapping canonical_field -> list of raw header variants
SEEDED_RAW_SYNONYMS: dict[str, dict[str, list[str]]] = {
    DocType.BANK_STATEMENT.value: {
        "txn_date": [
            "Date",
            "Txn Date",
            "Transaction Date",
            "Value Date",
            "Tran Date",
        ],
        "description": [
            "Narration",
            "Particulars",
            "Description",
            "Transaction Remarks",
            "Details",
        ],
        "debit": [
            "Withdrawal",
            "Withdrawal Amt.",
            "Debit",
            "Dr",
            "Dr. Amount",
            "Paid Out",
        ],
        "credit": [
            "Deposit",
            "Deposit Amt.",
            "Credit",
            "Cr",
            "Cr. Amount",
            "Paid In",
        ],
        "amount_signed": [
            "Amount",
            "Txn Amount",
        ],
        "dr_cr_flag": [
            "Dr/Cr",
            "Type",
            "Cr/Dr",
        ],
        "balance": [
            "Balance",
            "Closing Balance",
            "Running Balance",
            "Bal",
        ],
        "ref_no": [
            "Ref No",
            "Chq./Ref.No.",
            "Cheque No",
            "UTR",
            "Reference No",
        ],
    },
    DocType.GST_PURCHASE_INVOICE.value: {
        "invoice_no": [
            "Invoice No",
            "Inv No.",
            "Bill No",
            "Tax Invoice No",
            "Document No",
        ],
        "invoice_date": [
            "Invoice Date",
            "Bill Date",
            "Dated",
            "Doc Date",
        ],
        "vendor_gstin": [
            "GSTIN",
            "GSTIN/UIN",
            "GST No.",
            "Supplier GSTIN",
        ],
        "buyer_gstin": [
            "Buyer GSTIN",
            "Recipient GSTIN",
        ],
        "vendor_name": [
            "Vendor Name",
            "Supplier Name",
            "Party Name",
            "Seller Name",
        ],
        "buyer_name": [
            "Buyer Name",
            "Customer Name",
        ],
        "hsn_sac": [
            "HSN",
            "HSN/SAC",
            "HSN Code",
            "SAC Code",
        ],
        "taxable_value": [
            "Taxable Value",
            "Taxable Amt",
            "Assessable Value",
            "Sub Total",
            "Basic Value",
        ],
        "cgst_amount": [
            "CGST",
            "Central Tax",
        ],
        "sgst_amount": [
            "SGST",
            "State Tax",
            "UTGST",
        ],
        "igst_amount": [
            "IGST",
            "Integrated Tax",
        ],
        "cess_amount": [
            "Cess",
            "CESS",
        ],
        "round_off": [
            "Round Off",
            "Rounding",
        ],
        "grand_total": [
            "Grand Total",
            "Total Invoice Value",
            "Net Payable",
            "Bill Amount",
        ],
        # Line-item table synonyms
        "description": [
            "Description",
            "Particulars",
            "Item",
            "Item Description",
        ],
        "qty": [
            "Qty",
            "Quantity",
        ],
        "unit_price": [
            "Rate",
            "Unit Price",
            "Price",
        ],
        "discount": [
            "Discount",
            "Disc",
        ],
        "line_total": [
            "Amount",
            "Line Total",
            "Total",
        ],
    },
}
# Sales GST invoices share the exact same Indian header vocabulary
SEEDED_RAW_SYNONYMS[DocType.GST_SALES_INVOICE.value] = dict(
    SEEDED_RAW_SYNONYMS[DocType.GST_PURCHASE_INVOICE.value]
)

SEEDED_RAW_SYNONYMS[DocType.SIMPLE_RECEIPT.value] = {
    "receipt_no": ["Receipt No", "Bill No", "Ref No", "Token No"],
    "receipt_date": ["Date", "Receipt Date", "Bill Date", "Dated"],
    "merchant_name": ["Merchant", "Merchant Name", "Vendor", "Store", "Paid To"],
    "description": ["Description", "Particulars", "Items", "Details"],
    "amount": ["Amount", "Sub Total", "Net Amount"],
    "tax_amount": ["Tax", "GST", "Tax Amount"],
    "round_off": ["Round Off", "Rounding"],
    "total_amount": ["Total", "Grand Total", "Total Amount", "Paid Amount"],
    "payment_mode": ["Payment Mode", "Mode", "Paid Via"],
}


def build_seeded_alias_lookup(doc_type: str) -> dict[str, str]:
    """Return `{raw_header_normalized: canonical_field}` from the seeded dictionary."""
    raw_map = SEEDED_RAW_SYNONYMS.get(doc_type, {})
    lookup: dict[str, str] = {}
    for canonical_field, variants in raw_map.items():
        # Include the canonical field name itself (normalized) as an exact alias
        lookup[normalize_header(canonical_field)] = canonical_field
        for variant in variants:
            lookup[normalize_header(variant)] = canonical_field
    return lookup


CANONICAL_FIELDS_BY_DOC_TYPE: dict[str, list[str]] = {
    doc_type: list(fields.keys()) + (["value_date"] if doc_type == DocType.BANK_STATEMENT.value else [])
    for doc_type, fields in SEEDED_RAW_SYNONYMS.items()
}


async def seed_column_aliases(db_session: AsyncSession) -> int:
    """Idempotently seed the Indian synonym dictionary into `column_aliases`."""
    stmt = select(ColumnAlias.raw_header_normalized, ColumnAlias.doc_type)
    existing_rows = await db_session.execute(stmt)
    existing_keys = {(row[0], row[1]) for row in existing_rows.all()}

    inserted = 0
    for doc_type, fields in SEEDED_RAW_SYNONYMS.items():
        for canonical_field, variants in fields.items():
            for variant in variants:
                norm = normalize_header(variant)
                if (norm, doc_type) not in existing_keys:
                    db_session.add(
                        ColumnAlias(
                            raw_header_normalized=norm,
                            canonical_field=canonical_field,
                            doc_type=doc_type,
                            status=AliasStatus.SEEDED.value,
                        )
                    )
                    existing_keys.add((norm, doc_type))
                    inserted += 1
    if inserted:
        await db_session.flush()
    return inserted


async def promote_column_aliases_verified(
    db_session: AsyncSession,
    doc_type: str,
    raw_headers: Optional[list[str]] = None,
) -> int:
    """Promote AUTO_LEARNED column aliases to VERIFIED when a CA approves a document."""
    stmt = (
        update(ColumnAlias)
        .where(
            ColumnAlias.doc_type == doc_type,
            ColumnAlias.status == AliasStatus.AUTO_LEARNED.value,
        )
        .values(status=AliasStatus.VERIFIED.value)
    )
    if raw_headers:
        norms = [normalize_header(h) for h in raw_headers]
        stmt = stmt.where(ColumnAlias.raw_header_normalized.in_(norms))
    result = await db_session.execute(stmt)
    await db_session.flush()
    return int(result.rowcount or 0)


class ColumnLearner(ABC):
    """Interface for Tier-3 LLM column auto-learning constrained to canonical fields."""

    @abstractmethod
    async def learn_mappings(
        self,
        unmatched_headers: list[str],
        sample_rows: list[dict[str, Any]],
        allowed_fields: list[str],
        doc_type: str,
    ) -> dict[str, str]:
        """Return `{raw_header: canonical_field}` strictly from `allowed_fields`."""


class OpenAIColumnLearner(ColumnLearner):
    """Tier-3 LLM header mapper sending ONLY unmatched headers + up to 2 sample rows."""

    def __init__(self, api_key: Optional[str] = None, model: Optional[str] = None) -> None:
        settings = get_settings()
        self.api_key = api_key or settings.openai_api_key
        self.model = model or settings.openai_model

    async def learn_mappings(
        self,
        unmatched_headers: list[str],
        sample_rows: list[dict[str, Any]],
        allowed_fields: list[str],
        doc_type: str,
    ) -> dict[str, str]:
        if not self.api_key or not unmatched_headers:
            return {}

        # Restrict sample rows to max 2 rows and ONLY unmatched header keys
        filtered_samples = [
            {h: row.get(h) for h in unmatched_headers if h in row}
            for row in sample_rows[:2]
        ]

        schema = {
            "type": "object",
            "properties": {
                "mappings": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "raw_header": {"type": "string", "enum": unmatched_headers},
                            "canonical_field": {
                                "type": "string",
                                "enum": allowed_fields + ["UNMAPPED"],
                            },
                        },
                        "required": ["raw_header", "canonical_field"],
                        "additionalProperties": False,
                    },
                }
            },
            "required": ["mappings"],
            "additionalProperties": False,
        }

        payload = {
            "model": self.model,
            "messages": [
                {
                    "role": "system",
                    "content": (
                        "Map each Indian financial document column header to its exact canonical field. "
                        "Use UNMAPPED if unsure. Never invent field names outside the enum."
                    ),
                },
                {
                    "role": "user",
                    "content": json.dumps(
                        {
                            "doc_type": doc_type,
                            "unmatched_headers": unmatched_headers,
                            "sample_rows": filtered_samples,
                        }
                    ),
                },
            ],
            "response_format": {
                "type": "json_schema",
                "json_schema": {
                    "name": "column_mapping_response",
                    "strict": True,
                    "schema": schema,
                },
            },
            "temperature": 0,
        }

        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.post(
                "https://api.openai.com/v1/chat/completions",
                headers={"Authorization": f"Bearer {self.api_key}"},
                json=payload,
            )
            resp.raise_for_status()
            data = resp.json()

        content = data["choices"][0]["message"]["content"]
        parsed = json.loads(content)
        allowed_set = set(allowed_fields)
        result: dict[str, str] = {}
        for item in parsed.get("mappings", []):
            raw_h = item.get("raw_header")
            canon = item.get("canonical_field")
            if raw_h in unmatched_headers and canon in allowed_set:
                result[raw_h] = canon
        return result


async def resolve_columns(
    headers: list[str],
    doc_type: str,
    *,
    sample_rows: Optional[list[dict[str, Any]]] = None,
    db_session: Optional[AsyncSession] = None,
    llm_learner: Optional[ColumnLearner] = None,
    fuzzy_cutoff: float = 88.0,
) -> tuple[dict[str, str], dict[str, str]]:
    """3-Tier Column Resolver: Exact DB/Seeded -> Fuzzy >= 88 -> Constrained LLM Auto-Learn.

    Returns:
        `(header_mapping, resolution_tiers)` where:
        - `header_mapping` maps `{raw_header: canonical_field}`
        - `resolution_tiers` maps `{raw_header: 'TIER_1_EXACT' | 'TIER_2_FUZZY' | 'TIER_3_LLM'}`
    """
    alias_lookup = build_seeded_alias_lookup(doc_type)

    if db_session is not None:
        stmt = select(ColumnAlias).where(ColumnAlias.doc_type == doc_type)
        result = await db_session.execute(stmt)
        for row in result.scalars().all():
            alias_lookup[row.raw_header_normalized] = row.canonical_field

    mapping: dict[str, str] = {}
    tiers: dict[str, str] = {}
    unmatched: list[str] = []
    known_norms = list(alias_lookup.keys())

    # Special case: if table has both a primary date header (Date/Txn Date/Transaction Date/Tran Date)
    # AND Value Date, map Value Date to value_date instead of txn_date.
    normalized_headers = {h: normalize_header(h) for h in headers}
    primary_bank_date_norms = {"date", "txndate", "transactiondate", "trandate"}
    has_primary_bank_date = (
        doc_type == DocType.BANK_STATEMENT.value
        and any(norm in primary_bank_date_norms for norm in normalized_headers.values())
    )

    for raw_header in headers:
        norm = normalized_headers[raw_header]
        if not norm:
            continue

        if has_primary_bank_date and norm == "valuedate":
            mapping[raw_header] = "value_date"
            tiers[raw_header] = "TIER_1_EXACT"
            continue

        # Tier 1: Exact normalized lookup
        if norm in alias_lookup:
            mapping[raw_header] = alias_lookup[norm]
            tiers[raw_header] = "TIER_1_EXACT"
            continue

        # Tier 2: RapidFuzz normalized full-string similarity >= 88
        match = process.extractOne(
            norm,
            known_norms,
            scorer=fuzz.ratio,
            score_cutoff=fuzzy_cutoff,
        )
        if match is not None:
            matched_norm, _score, _idx = match
            mapping[raw_header] = alias_lookup[matched_norm]
            tiers[raw_header] = "TIER_2_FUZZY"
            continue

        unmatched.append(raw_header)

    # Tier 3: Constrained LLM Auto-Learn (ONLY unmatched headers + max 2 sample rows)
    if unmatched and llm_learner is not None:
        allowed_fields = CANONICAL_FIELDS_BY_DOC_TYPE.get(doc_type, [])
        sample_subset = [
            {h: row.get(h) for h in unmatched if isinstance(row, dict)}
            for row in (sample_rows or [])[:2]
        ]
        learned = await llm_learner.learn_mappings(
            unmatched_headers=unmatched,
            sample_rows=sample_subset,
            allowed_fields=allowed_fields,
            doc_type=doc_type,
        )
        allowed_set = set(allowed_fields)
        for raw_header, canon_field in learned.items():
            if raw_header in unmatched and canon_field in allowed_set:
                mapping[raw_header] = canon_field
                tiers[raw_header] = "TIER_3_LLM"
                norm = normalize_header(raw_header)
                if db_session is not None and norm:
                    existing_q = await db_session.execute(
                        select(ColumnAlias).where(
                            ColumnAlias.raw_header_normalized == norm,
                            ColumnAlias.doc_type == doc_type,
                        )
                    )
                    existing_alias = existing_q.scalar_one_or_none()
                    if existing_alias is None:
                        db_session.add(
                            ColumnAlias(
                                raw_header_normalized=norm,
                                canonical_field=canon_field,
                                doc_type=doc_type,
                                status=AliasStatus.AUTO_LEARNED.value,
                            )
                        )
                    else:
                        existing_alias.canonical_field = canon_field
                        if existing_alias.status != AliasStatus.VERIFIED.value:
                            existing_alias.status = AliasStatus.AUTO_LEARNED.value
        if db_session is not None and learned:
            await db_session.flush()

    return mapping, tiers


# --- Multi-Page Bank Table Stitcher ---

PAGE_FOOTER_PATTERNS = [
    re.compile(r"(?i)^\s*page\s*\d+(\s*(?:of|/)\s*\d+)?\s*$"),
    re.compile(r"(?i)this is a computer[\s-]*generated\s+(?:statement|document)"),
    re.compile(r"(?i)does not require (?:any )?signature"),
    re.compile(r"(?i)^\s*\*+\s*end of statement\s*\*+\s*$"),
    re.compile(r"(?i)^\s*continued (?:on|to) next page"),
    re.compile(r"(?i)^\s*(?:statement of account|account statement)\s*$"),
    re.compile(r"(?i)please (?:report|notify) any discrepancy"),
]

BANK_HEADER_NORM_TOKENS = set(build_seeded_alias_lookup(DocType.BANK_STATEMENT.value).keys())


def _is_empty_cell(value: Any) -> bool:
    if value is None:
        return True
    text = str(value).strip()
    return text == "" or text in {"-", "--", "N/A", "NA"}


def _is_page_noise_row(row: dict[str, Any]) -> bool:
    non_empty_vals = [str(v).strip() for v in row.values() if not _is_empty_cell(v)]
    if not non_empty_vals:
        return True

    joined = " ".join(non_empty_vals)
    for pattern in PAGE_FOOTER_PATTERNS:
        if pattern.search(joined):
            # Only treat as footer/disclaimer if no date & amount columns are populated
            has_date = not _is_empty_cell(row.get("txn_date"))
            has_amt = any(
                not _is_empty_cell(row.get(k))
                for k in ("debit", "credit", "amount_signed", "balance")
            )
            if not has_date and not has_amt:
                return True

    # Repeated column header row mid-table (e.g. "Date" | "Narration" | "Debit" | "Balance")
    if len(non_empty_vals) >= 2:
        header_hits = sum(1 for v in non_empty_vals if normalize_header(v) in BANK_HEADER_NORM_TOKENS)
        if header_hits >= 2 and header_hits >= len(non_empty_vals) - 1:
            return True

    return False


def _extract_grid_rows(grid: list[list[Any]], default_headers: Optional[list[str]] = None) -> tuple[list[dict[str, Any]], list[str]]:
    """Convert a 2D table grid (from OCR) into row dicts, carrying forward headers across pages."""
    if not grid:
        return [], default_headers or []
    first_row = [str(c).strip() if c is not None else "" for c in grid[0]]
    header_hits = sum(1 for c in first_row if normalize_header(c) in BANK_HEADER_NORM_TOKENS)
    if header_hits >= 2 or not default_headers:
        headers = first_row
        data_rows = grid[1:]
    else:
        headers = default_headers
        data_rows = grid

    dict_rows: list[dict[str, Any]] = []
    for raw_r in data_rows:
        row_dict: dict[str, Any] = {}
        for idx, h in enumerate(headers):
            if h:
                row_dict[h] = raw_r[idx] if idx < len(raw_r) else None
        dict_rows.append(row_dict)
    return dict_rows, headers


def stitch_bank_table_rows(canonical_rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Remove repeated page headers/footers/disclaimers and merge continuation narrations."""
    stitched: list[dict[str, Any]] = []
    for row in canonical_rows:
        if _is_page_noise_row(row):
            continue

        has_date = not _is_empty_cell(row.get("txn_date"))
        has_money = any(
            not _is_empty_cell(row.get(k))
            for k in ("debit", "credit", "amount_signed", "balance")
        )
        desc = str(row.get("description") or "").strip()

        if not has_date and not has_money and desc:
            if stitched:
                prev_desc = str(stitched[-1].get("description") or "").strip()
                stitched[-1]["description"] = f"{prev_desc} {desc}".strip()
            continue

        stitched.append(dict(row))
    return stitched


# --- Indian Data Normalizers ---

_CURRENCY_CLEAN_RE = re.compile(r"(?i)(?:₹|rs\.?|inr)")
_DR_CR_INLINE_RE = re.compile(
    r"^\s*([+-]?\s*(?:₹|rs\.?|inr)?\s*\(?[0-9,]+(?:\.[0-9]+)?\)?)\s*(cr|credit|dr|debit)\s*\.?\s*$",
    re.IGNORECASE,
)
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def parse_indian_decimal(value: Any, *, default: Optional[Decimal] = None) -> Decimal:
    """Parse Indian currency/comma strings (e.g. '₹ 1,25,000.50') strictly into Decimal."""
    if value is None:
        if default is not None:
            return default
        raise ValueError("Cannot parse None as Decimal")
    if isinstance(value, bool):
        raise ValueError("Cannot parse bool as Decimal")
    if isinstance(value, Decimal):
        return value
    if isinstance(value, int):
        return Decimal(value)
    if isinstance(value, float):
        return Decimal(str(value))

    text = str(value).strip()
    if text == "" or text in {"-", "--", "nil", "NIL"}:
        if default is not None:
            return default
        raise ValueError(f"Empty/blank decimal value: {value!r}")

    text = _CURRENCY_CLEAN_RE.sub("", text).strip()
    negative = False
    if text.startswith("(") and text.endswith(")"):
        negative = True
        text = text[1:-1].strip()
    text = text.replace(",", "").replace(" ", "")
    if not text:
        if default is not None:
            return default
        raise ValueError(f"Empty decimal after cleaning: {value!r}")
    try:
        dec = Decimal(text)
    except InvalidOperation as exc:
        raise ValueError(f"Invalid Indian decimal format: {value!r}") from exc
    return -abs(dec) if negative else dec


def split_amount_dr_cr(
    amount_val: Any,
    dr_cr_flag: Any = None,
) -> tuple[Decimal, Decimal]:
    """Split a single signed or DR/CR-annotated amount into `(debit, credit)` Decimals."""
    if _is_empty_cell(amount_val):
        return Decimal("0.00"), Decimal("0.00")

    flag_text = str(dr_cr_flag).strip().lower() if not _is_empty_cell(dr_cr_flag) else ""
    if isinstance(amount_val, str):
        inline_match = _DR_CR_INLINE_RE.match(amount_val.strip())
        if inline_match:
            num_part, inline_flag = inline_match.group(1), inline_match.group(2).lower()
            amt = abs(parse_indian_decimal(num_part))
            if inline_flag.startswith("cr"):
                return Decimal("0.00"), amt
            return amt, Decimal("0.00")

    dec_val = parse_indian_decimal(amount_val)
    if flag_text:
        if flag_text in {"dr", "d", "debit", "withdrawal", "paid out"}:
            return abs(dec_val), Decimal("0.00")
        if flag_text in {"cr", "c", "credit", "deposit", "paid in"}:
            return Decimal("0.00"), abs(dec_val)

    # Signed convention without explicit DR/CR flag: negative -> debit, positive -> credit
    if dec_val < Decimal("0"):
        return abs(dec_val), Decimal("0.00")
    return Decimal("0.00"), dec_val


def parse_indian_date(value: Any) -> str:
    """Parse Indian date strings (`DD/MM/YYYY`, `DD-MMM-YY`, `DD.MM.YYYY`, ISO) to `YYYY-MM-DD`."""
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if value is None:
        raise ValueError("Date value cannot be None")

    text = str(value).strip()
    if not text:
        raise ValueError("Date string cannot be empty")

    if _ISO_DATE_RE.match(text):
        return date.fromisoformat(text).isoformat()

    parsed = dateutil_parser.parse(text, dayfirst=True)
    return parsed.date().isoformat()


def parse_round_off(value: Any) -> Decimal:
    """Extract signed round_off as Decimal, defaulting to Decimal('0.00')."""
    if _is_empty_cell(value):
        return Decimal("0.00")
    return parse_indian_decimal(value, default=Decimal("0.00"))


def parse_signed_balance(value: Any, dr_cr_flag: Any = None) -> Decimal:
    """Parse running/opening/closing balance, treating trailing 'Dr' as negative (OD/CC).

    Examples:
        '4,50,000.00 Dr' -> Decimal('-450000.00')
        '₹ 50,000.00 Cr' -> Decimal('50000.00')
        '-45,000.00'     -> Decimal('-45000.00')
    """
    if isinstance(value, str):
        inline_match = _DR_CR_INLINE_RE.match(value.strip())
        if inline_match:
            num_part, inline_flag = inline_match.group(1), inline_match.group(2).lower()
            amt = abs(parse_indian_decimal(num_part))
            if amt == Decimal("0"):
                return Decimal("0.00")
            return -amt if inline_flag.startswith("dr") else amt

    dec_val = parse_indian_decimal(value)
    if dec_val == Decimal("0"):
        return Decimal("0.00")

    flag_text = str(dr_cr_flag).strip().lower() if not _is_empty_cell(dr_cr_flag) else ""
    if flag_text in {"dr", "d", "debit"}:
        return -abs(dec_val)
    if flag_text in {"cr", "c", "credit"}:
        return abs(dec_val)
    return dec_val


def _parse_iso_or_indian_date_obj(value: Any) -> Optional[date]:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if _is_empty_cell(value):
        return None
    try:
        return date.fromisoformat(parse_indian_date(value))
    except (ValueError, TypeError):
        return None


def _safe_dec_for_order_check(value: Any) -> Optional[Decimal]:
    if _is_empty_cell(value):
        return None
    try:
        return parse_signed_balance(value)
    except (ValueError, TypeError):
        return None


def ensure_chronological_bank_transactions(
    transactions: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], bool]:
    """Detect reverse-chronological (newest-first) bank rows and normalize to oldest-first.

    Detection checks date monotonicity AND compares forward running-balance transitions
    (`balance[i] + credit[i+1] - debit[i+1] == balance[i+1]`) against reverse transitions
    (`balance[i+1] + credit[i] - debit[i] == balance[i]`).
    """
    if len(transactions) < 2:
        return [dict(t) for t in transactions], False

    dates: list[Optional[date]] = [
        _parse_iso_or_indian_date_obj(t.get("txn_date")) for t in transactions
    ]
    valid_dates = [d for d in dates if d is not None]
    all_dates_present = len(valid_dates) == len(transactions)

    dates_non_increasing = (
        all_dates_present
        and all(valid_dates[i] >= valid_dates[i + 1] for i in range(len(valid_dates) - 1))
        and valid_dates[0] > valid_dates[-1]
    )
    dates_non_decreasing = (
        all_dates_present
        and all(valid_dates[i] <= valid_dates[i + 1] for i in range(len(valid_dates) - 1))
        and valid_dates[0] < valid_dates[-1]
    )

    forward_matches = 0
    reverse_matches = 0
    for i in range(len(transactions) - 1):
        curr = transactions[i]
        nxt = transactions[i + 1]
        bal_i = _safe_dec_for_order_check(curr.get("balance"))
        bal_next = _safe_dec_for_order_check(nxt.get("balance"))
        if bal_i is None or bal_next is None:
            continue

        deb_i = _safe_dec_for_order_check(curr.get("debit")) or Decimal("0.00")
        crd_i = _safe_dec_for_order_check(curr.get("credit")) or Decimal("0.00")
        deb_next = _safe_dec_for_order_check(nxt.get("debit")) or Decimal("0.00")
        crd_next = _safe_dec_for_order_check(nxt.get("credit")) or Decimal("0.00")

        if bal_i + crd_next - deb_next == bal_next:
            forward_matches += 1
        if bal_next + crd_i - deb_i == bal_i:
            reverse_matches += 1

    is_reverse = (
        (dates_non_increasing and reverse_matches >= forward_matches)
        or (not dates_non_decreasing and reverse_matches > forward_matches)
    )

    if not is_reverse:
        return [dict(t) for t in transactions], False

    chronological: list[dict[str, Any]] = []
    for new_idx, row in enumerate(reversed(transactions)):
        copied = dict(row)
        copied["row_index"] = new_idx
        chronological.append(copied)
    return chronological, True


def _clean_debit_or_credit_cell(value: Any, expected_side: str) -> Decimal:
    """Parse a dedicated debit/credit cell, handling stray 'Dr'/'Cr' suffixes gracefully."""
    if _is_empty_cell(value):
        return Decimal("0.00")
    if isinstance(value, str):
        m = _DR_CR_INLINE_RE.match(value.strip())
        if m:
            num_part, inline_flag = m.group(1), m.group(2).lower()
            amt = abs(parse_indian_decimal(num_part))
            if expected_side == "debit" and inline_flag.startswith("cr"):
                return Decimal("0.00")
            if expected_side == "credit" and inline_flag.startswith("dr"):
                return Decimal("0.00")
            return amt
    return abs(parse_indian_decimal(value, default=Decimal("0.00")))


async def normalize_indian_data(
    raw_data: dict[str, Any],
    doc_type: str,
    *,
    db_session: Optional[AsyncSession] = None,
    llm_learner: Optional[ColumnLearner] = None,
) -> tuple[dict[str, Any], dict[str, str]]:
    """Normalize extracted bank/invoice/receipt JSON using 3-tier mapping & Indian formatters.

    Returns `(canonical_dict, resolution_tiers)`.
    """
    if doc_type == DocType.BANK_STATEMENT.value:
        return await _normalize_bank_statement(
            raw_data, db_session=db_session, llm_learner=llm_learner
        )
    if doc_type in {DocType.GST_PURCHASE_INVOICE.value, DocType.GST_SALES_INVOICE.value}:
        return await _normalize_gst_invoice(
            raw_data, doc_type=doc_type, db_session=db_session, llm_learner=llm_learner
        )
    if doc_type == DocType.SIMPLE_RECEIPT.value:
        return await _normalize_simple_receipt(
            raw_data, db_session=db_session, llm_learner=llm_learner
        )
    return dict(raw_data), {}


async def _normalize_bank_statement(
    raw_data: dict[str, Any],
    *,
    db_session: Optional[AsyncSession] = None,
    llm_learner: Optional[ColumnLearner] = None,
) -> tuple[dict[str, Any], dict[str, str]]:
    raw_rows: list[dict[str, Any]] = []
    if "pages" in raw_data and isinstance(raw_data["pages"], list):
        carried_headers: Optional[list[str]] = None
        for page in raw_data["pages"]:
            if isinstance(page, list):
                if page and isinstance(page[0], list):
                    page_dicts, carried_headers = _extract_grid_rows(page, carried_headers)
                    raw_rows.extend(page_dicts)
                else:
                    raw_rows.extend(r for r in page if isinstance(r, dict))
    elif "tables" in raw_data and isinstance(raw_data["tables"], list):
        carried_headers = None
        for tbl in raw_data["tables"]:
            if isinstance(tbl, list) and tbl and isinstance(tbl[0], list):
                page_dicts, carried_headers = _extract_grid_rows(tbl, carried_headers)
                raw_rows.extend(page_dicts)
    else:
        raw_rows = list(raw_data.get("transactions") or raw_data.get("rows") or [])

    all_headers: list[str] = []
    seen_h: set[str] = set()
    for r in raw_rows:
        if isinstance(r, dict):
            for k in r.keys():
                if k not in seen_h:
                    seen_h.add(k)
                    all_headers.append(k)

    header_map, tiers = await resolve_columns(
        all_headers,
        DocType.BANK_STATEMENT.value,
        sample_rows=raw_rows[:2],
        db_session=db_session,
        llm_learner=llm_learner,
    )

    mapped_rows: list[dict[str, Any]] = []
    for r in raw_rows:
        if not isinstance(r, dict):
            continue
        mapped: dict[str, Any] = {}
        for k, v in r.items():
            canon_k = header_map.get(k, k)
            # Do not overwrite a non-empty canonical key with an empty alias
            if canon_k not in mapped or _is_empty_cell(mapped[canon_k]):
                mapped[canon_k] = v
        mapped_rows.append(mapped)

    stitched_rows = stitch_bank_table_rows(mapped_rows)

    normalized_txns: list[dict[str, Any]] = []
    for idx, row in enumerate(stitched_rows):
        if "amount_signed" in row and not _is_empty_cell(row.get("amount_signed")):
            debit, credit = split_amount_dr_cr(
                row.get("amount_signed"), row.get("dr_cr_flag")
            )
        else:
            debit = _clean_debit_or_credit_cell(row.get("debit"), "debit")
            credit = _clean_debit_or_credit_cell(row.get("credit"), "credit")
            # Also handle edge case where debit/credit wasn't separate and 'amount' wasn't mapped
            if debit == Decimal("0.00") and credit == Decimal("0.00") and "dr_cr_flag" in row:
                # If raw debit had CR inline or vice versa, check raw cells
                raw_debit_str = str(row.get("debit") or "")
                raw_credit_str = str(row.get("credit") or "")
                if raw_debit_str and _DR_CR_INLINE_RE.match(raw_debit_str):
                    debit, credit = split_amount_dr_cr(raw_debit_str)
                elif raw_credit_str and _DR_CR_INLINE_RE.match(raw_credit_str):
                    debit, credit = split_amount_dr_cr(raw_credit_str)

        balance = parse_signed_balance(row.get("balance"), row.get("balance_dr_cr"))
        txn_date = parse_indian_date(row.get("txn_date"))
        value_date = (
            parse_indian_date(row.get("value_date"))
            if not _is_empty_cell(row.get("value_date"))
            else None
        )
        description = str(row.get("description") or "").strip()
        ref_no = str(row["ref_no"]).strip() if not _is_empty_cell(row.get("ref_no")) else None

        normalized_txns.append(
            {
                "row_index": idx,
                "txn_date": txn_date,
                "value_date": value_date,
                "description": description,
                "ref_no": ref_no,
                "debit": debit,
                "credit": credit,
                "balance": balance,
            }
        )

    normalized_txns, _was_reversed = ensure_chronological_bank_transactions(normalized_txns)

    opening_balance = (
        parse_signed_balance(raw_data["opening_balance"])
        if not _is_empty_cell(raw_data.get("opening_balance"))
        else (
            normalized_txns[0]["balance"]
            - normalized_txns[0]["credit"]
            + normalized_txns[0]["debit"]
            if normalized_txns
            else Decimal("0.00")
        )
    )
    closing_balance = (
        parse_signed_balance(raw_data["closing_balance"])
        if not _is_empty_cell(raw_data.get("closing_balance"))
        else (normalized_txns[-1]["balance"] if normalized_txns else Decimal("0.00"))
    )

    statement_start_date = (
        parse_indian_date(raw_data["statement_start_date"])
        if not _is_empty_cell(raw_data.get("statement_start_date"))
        else (normalized_txns[0]["txn_date"] if normalized_txns else None)
    )
    statement_end_date = (
        parse_indian_date(raw_data["statement_end_date"])
        if not _is_empty_cell(raw_data.get("statement_end_date"))
        else (normalized_txns[-1]["txn_date"] if normalized_txns else None)
    )

    printed_total_debits = (
        parse_indian_decimal(raw_data["printed_total_debits"])
        if not _is_empty_cell(raw_data.get("printed_total_debits"))
        else None
    )
    printed_total_credits = (
        parse_indian_decimal(raw_data["printed_total_credits"])
        if not _is_empty_cell(raw_data.get("printed_total_credits"))
        else None
    )

    canonical: dict[str, Any] = {
        "doc_type": DocType.BANK_STATEMENT.value,
        "account_number_last4": raw_data.get("account_number_last4"),
        "bank_name": raw_data.get("bank_name"),
        "statement_start_date": statement_start_date,
        "statement_end_date": statement_end_date,
        "opening_balance": opening_balance,
        "closing_balance": closing_balance,
        "printed_total_debits": printed_total_debits,
        "printed_total_credits": printed_total_credits,
        "transactions": normalized_txns,
    }
    return canonical, tiers


async def _normalize_gst_invoice(
    raw_data: dict[str, Any],
    *,
    doc_type: str,
    db_session: Optional[AsyncSession] = None,
    llm_learner: Optional[ColumnLearner] = None,
) -> tuple[dict[str, Any], dict[str, str]]:
    top_keys = [
        k
        for k in raw_data.keys()
        if k not in {"line_items", "items", "rows"}
    ]
    top_map, top_tiers = await resolve_columns(
        top_keys,
        doc_type,
        sample_rows=[{k: raw_data[k] for k in top_keys}],
        db_session=db_session,
        llm_learner=llm_learner,
    )

    mapped_top: dict[str, Any] = {}
    for k, v in raw_data.items():
        if k in {"line_items", "items", "rows"}:
            continue
        canon_k = top_map.get(k, k)
        if canon_k not in mapped_top or _is_empty_cell(mapped_top[canon_k]):
            mapped_top[canon_k] = v

    raw_items = list(raw_data.get("line_items") or raw_data.get("items") or raw_data.get("rows") or [])
    item_headers: list[str] = []
    seen_ih: set[str] = set()
    for item in raw_items:
        if isinstance(item, dict):
            for k in item.keys():
                if k not in seen_ih:
                    seen_ih.add(k)
                    item_headers.append(k)

    item_map: dict[str, str] = {}
    item_tiers: dict[str, str] = {}
    if item_headers:
        item_map, item_tiers = await resolve_columns(
            item_headers,
            doc_type,
            sample_rows=raw_items[:2],
            db_session=db_session,
            llm_learner=llm_learner,
        )

    normalized_items: list[dict[str, Any]] = []
    for idx, item in enumerate(raw_items):
        if not isinstance(item, dict):
            continue
        m_item: dict[str, Any] = {}
        for k, v in item.items():
            canon_k = item_map.get(k, k)
            if canon_k not in m_item or _is_empty_cell(m_item[canon_k]):
                m_item[canon_k] = v

        qty = (
            parse_indian_decimal(m_item.get("qty"), default=Decimal("1"))
            if "qty" in m_item
            else Decimal("1")
        )
        unit_price = (
            parse_indian_decimal(m_item.get("unit_price"), default=Decimal("0.00"))
            if not _is_empty_cell(m_item.get("unit_price"))
            else Decimal("0.00")
        )
        discount = parse_indian_decimal(m_item.get("discount"), default=Decimal("0.00"))
        line_total = (
            parse_indian_decimal(m_item.get("line_total"))
            if not _is_empty_cell(m_item.get("line_total"))
            else (qty * unit_price) - discount
        )
        normalized_items.append(
            {
                "row_index": idx,
                "description": str(m_item.get("description") or "").strip(),
                "hsn_sac": str(m_item["hsn_sac"]).strip() if not _is_empty_cell(m_item.get("hsn_sac")) else None,
                "qty": qty,
                "unit_price": unit_price,
                "discount": discount,
                "taxable_value": (
                    parse_indian_decimal(m_item.get("taxable_value"))
                    if not _is_empty_cell(m_item.get("taxable_value"))
                    else None
                ),
                "gst_rate": (
                    parse_indian_decimal(m_item.get("gst_rate"))
                    if not _is_empty_cell(m_item.get("gst_rate"))
                    else None
                ),
                "cgst_amount": parse_indian_decimal(m_item.get("cgst_amount"), default=Decimal("0.00")),
                "sgst_amount": parse_indian_decimal(m_item.get("sgst_amount"), default=Decimal("0.00")),
                "igst_amount": parse_indian_decimal(m_item.get("igst_amount"), default=Decimal("0.00")),
                "cess_amount": parse_indian_decimal(m_item.get("cess_amount"), default=Decimal("0.00")),
                "line_total": line_total,
            }
        )

    invoice_date_val = mapped_top.get("invoice_date")
    invoice_date_iso = (
        parse_indian_date(invoice_date_val) if not _is_empty_cell(invoice_date_val) else None
    )

    canonical: dict[str, Any] = {
        "doc_type": doc_type,
        "invoice_no": str(mapped_top.get("invoice_no") or "").strip() or None,
        "invoice_date": invoice_date_iso,
        "vendor_name": str(mapped_top.get("vendor_name") or "").strip() or None,
        "vendor_gstin": (
            str(mapped_top["vendor_gstin"]).strip().upper()
            if not _is_empty_cell(mapped_top.get("vendor_gstin"))
            else None
        ),
        "buyer_name": (
            str(mapped_top["buyer_name"]).strip()
            if not _is_empty_cell(mapped_top.get("buyer_name"))
            else None
        ),
        "buyer_gstin": (
            str(mapped_top["buyer_gstin"]).strip().upper()
            if not _is_empty_cell(mapped_top.get("buyer_gstin"))
            else None
        ),
        "place_of_supply": (
            str(mapped_top["place_of_supply"]).strip()
            if not _is_empty_cell(mapped_top.get("place_of_supply"))
            else None
        ),
        "hsn_sac": (
            str(mapped_top["hsn_sac"]).strip()
            if not _is_empty_cell(mapped_top.get("hsn_sac"))
            else None
        ),
        "is_rcm": bool(mapped_top.get("is_rcm", False)),
        "is_exempt": bool(mapped_top.get("is_exempt", False)),
        "is_zero_rated": bool(mapped_top.get("is_zero_rated", False)),
        "tax_remarks": mapped_top.get("tax_remarks"),
        "taxable_value": (
            parse_indian_decimal(mapped_top["taxable_value"])
            if not _is_empty_cell(mapped_top.get("taxable_value"))
            else None
        ),
        "cgst_amount": parse_indian_decimal(mapped_top.get("cgst_amount"), default=Decimal("0.00")),
        "sgst_amount": parse_indian_decimal(mapped_top.get("sgst_amount"), default=Decimal("0.00")),
        "igst_amount": parse_indian_decimal(mapped_top.get("igst_amount"), default=Decimal("0.00")),
        "cess_amount": parse_indian_decimal(mapped_top.get("cess_amount"), default=Decimal("0.00")),
        "round_off": parse_round_off(mapped_top.get("round_off")),
        "grand_total": (
            parse_indian_decimal(mapped_top["grand_total"])
            if not _is_empty_cell(mapped_top.get("grand_total"))
            else None
        ),
        "line_items": normalized_items,
    }
    combined_tiers = {**top_tiers, **item_tiers}
    return canonical, combined_tiers


async def _normalize_simple_receipt(
    raw_data: dict[str, Any],
    *,
    db_session: Optional[AsyncSession] = None,
    llm_learner: Optional[ColumnLearner] = None,
) -> tuple[dict[str, Any], dict[str, str]]:
    keys = list(raw_data.keys())
    col_map, tiers = await resolve_columns(
        keys,
        DocType.SIMPLE_RECEIPT.value,
        sample_rows=[raw_data],
        db_session=db_session,
        llm_learner=llm_learner,
    )
    mapped: dict[str, Any] = {}
    for k, v in raw_data.items():
        canon_k = col_map.get(k, k)
        if canon_k not in mapped or _is_empty_cell(mapped[canon_k]):
            mapped[canon_k] = v

    receipt_date_val = mapped.get("receipt_date")
    total_amt = (
        parse_indian_decimal(mapped["total_amount"])
        if not _is_empty_cell(mapped.get("total_amount"))
        else None
    )
    amount_val = (
        parse_indian_decimal(mapped["amount"])
        if not _is_empty_cell(mapped.get("amount"))
        else total_amt
    )
    canonical = {
        "doc_type": DocType.SIMPLE_RECEIPT.value,
        "receipt_no": mapped.get("receipt_no"),
        "receipt_date": parse_indian_date(receipt_date_val) if not _is_empty_cell(receipt_date_val) else None,
        "merchant_name": str(mapped.get("merchant_name") or "").strip() or None,
        "description": mapped.get("description"),
        "amount": amount_val,
        "tax_amount": parse_indian_decimal(mapped.get("tax_amount"), default=Decimal("0.00")),
        "round_off": parse_round_off(mapped.get("round_off")),
        "total_amount": total_amt,
        "payment_mode": mapped.get("payment_mode"),
    }
    return canonical, tiers


async def normalize_node(
    state: DocumentState,
    *,
    db_session: Optional[AsyncSession] = None,
    llm_learner: Optional[ColumnLearner] = None,
) -> DocumentState:
    """Node 5: Run table stitcher, 3-tier column mapper, and Indian data normalizer."""
    new_state: DocumentState = dict(state)
    raw_data = dict(new_state.get("raw_extracted_json") or {})
    doc_type = new_state.get("doc_type", DocType.UNKNOWN.value)

    canonical_data, tiers = await normalize_indian_data(
        raw_data,
        doc_type=doc_type,
        db_session=db_session,
        llm_learner=llm_learner,
    )
    audit_events = list(new_state.get("audit_events", []))
    audit_events.append(
        {
            "action": "NORMALIZED_DATA",
            "actor": "node_normalize",
            "details": {"doc_type": doc_type, "column_tiers": tiers},
        }
    )

    new_state["canonical_data"] = canonical_data
    new_state["audit_events"] = audit_events
    return new_state
