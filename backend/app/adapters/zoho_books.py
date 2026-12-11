from __future__ import annotations

from abc import ABC, abstractmethod
from decimal import Decimal
from typing import Any, Optional

import httpx

from backend.app.config import get_settings
from backend.app.db.schemas import DocType, coerce_decimal


class ZohoBooksAdapter(ABC):
    """Abstract interface for pushing draft-only entries to Zoho Books."""

    @abstractmethod
    async def push_draft_record(
        self,
        *,
        doc_type: str,
        transactions: list[dict[str, Any]],
        archived_file_url: str,
        canonical_payload: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        """Push draft bills/invoices/bank transactions with `status='draft'`."""


class ZohoBooksClient(ZohoBooksAdapter):
    """Zoho Books REST v3 draft adapter with mockable httpx.AsyncClient."""

    def __init__(
        self,
        *,
        org_id: Optional[str] = None,
        access_token: Optional[str] = None,
        base_url: Optional[str] = None,
        http_client: Optional[httpx.AsyncClient] = None,
    ) -> None:
        settings = get_settings()
        self.org_id = org_id if org_id is not None else settings.zoho_books_org_id
        self.access_token = (
            access_token if access_token is not None else settings.zoho_books_access_token
        )
        self.base_url = (base_url or settings.zoho_books_base_url).rstrip("/")
        self._http_client = http_client

    async def _post(self, endpoint: str, json_payload: dict[str, Any]) -> dict[str, Any]:
        url = f"{self.base_url}/{endpoint.lstrip('/')}?organization_id={self.org_id}"
        headers = {
            "Authorization": f"Zoho-oauthtoken {self.access_token}",
            "Content-Type": "application/json",
        }
        if self._http_client is not None:
            resp = await self._http_client.post(url, headers=headers, json=json_payload)
            resp.raise_for_status()
            return resp.json()
        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.post(url, headers=headers, json=json_payload)
            resp.raise_for_status()
            return resp.json()

    def build_draft_payload(
        self,
        *,
        doc_type: str,
        txn_json: dict[str, Any],
        archived_file_url: str,
    ) -> tuple[str, dict[str, Any]]:
        if doc_type in {DocType.GST_PURCHASE_INVOICE.value, DocType.SIMPLE_RECEIPT.value}:
            is_receipt = doc_type == DocType.SIMPLE_RECEIPT.value
            bill_no = str(
                txn_json.get("receipt_no" if is_receipt else "invoice_no") or "DRAFT-BILL"
            )
            bill_date = str(
                txn_json.get("receipt_date" if is_receipt else "invoice_date") or ""
            )
            vendor_name = str(
                txn_json.get("merchant_name" if is_receipt else "vendor_name") or ""
            )
            total = coerce_decimal(
                txn_json.get("total_amount" if is_receipt else "grand_total") or "0.00"
            )
            items = []
            for li in txn_json.get("line_items") or []:
                items.append(
                    {
                        "name": li.get("description") or "Line Item",
                        "rate": str(coerce_decimal(li.get("unit_price") or "0.00")),
                        "quantity": str(coerce_decimal(li.get("qty") or "1")),
                    }
                )
            if not items:
                items.append(
                    {
                        "name": txn_json.get("description") or vendor_name or "Expense",
                        "rate": str(total),
                        "quantity": "1",
                    }
                )

            return "bills", {
                "status": "draft",
                "bill_number": bill_no,
                "date": bill_date,
                "vendor_name": vendor_name,
                "reference_number": bill_no,
                "notes": f"Archived Source PDF: {archived_file_url}",
                "total": str(total),
                "line_items": items,
            }

        if doc_type == DocType.GST_SALES_INVOICE.value:
            inv_no = str(txn_json.get("invoice_no") or "DRAFT-INV")
            return "invoices", {
                "status": "draft",
                "invoice_number": inv_no,
                "date": str(txn_json.get("invoice_date") or ""),
                "customer_name": str(txn_json.get("buyer_name") or ""),
                "reference_number": inv_no,
                "notes": f"Archived Source PDF: {archived_file_url}",
                "total": str(coerce_decimal(txn_json.get("grand_total") or "0.00")),
            }

        # BANK_STATEMENT entry
        debit = coerce_decimal(txn_json.get("debit") or "0.00")
        credit = coerce_decimal(txn_json.get("credit") or "0.00")
        txn_type = "withdrawal" if debit > Decimal("0.00") else "deposit"
        amount = debit if debit > Decimal("0.00") else credit
        return "banktransactions", {
            "status": "draft",
            "transaction_type": txn_type,
            "date": str(txn_json.get("txn_date") or ""),
            "amount": str(amount),
            "reference_number": str(txn_json.get("ref_no") or ""),
            "description": (
                f"{txn_json.get('description', '')} | Archived Source PDF: {archived_file_url}"
            ).strip(),
        }

    async def push_draft_record(
        self,
        *,
        doc_type: str,
        transactions: list[dict[str, Any]],
        archived_file_url: str,
        canonical_payload: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        pushed: list[dict[str, Any]] = []
        for txn in transactions:
            txn_json = dict(txn.get("canonical_json") or {})
            endpoint, payload = self.build_draft_payload(
                doc_type=doc_type,
                txn_json=txn_json,
                archived_file_url=archived_file_url,
            )
            resp = await self._post(endpoint, payload)
            pushed.append({"endpoint": endpoint, "payload": payload, "response": resp})
        return {"provider": "zoho_books", "status": "draft", "records": pushed}


class MockZohoBooksClient(ZohoBooksClient):
    """Offline mock Zoho Books client capturing draft payloads for tests/demo."""

    def __init__(self) -> None:
        super().__init__(org_id="mock_org", access_token="mock_token")
        self.pushed_payloads: list[dict[str, Any]] = []

    async def _post(self, endpoint: str, json_payload: dict[str, Any]) -> dict[str, Any]:
        self.pushed_payloads.append({"endpoint": endpoint, "payload": json_payload})
        return {"code": 0, "message": "Draft created", "status": "draft"}
