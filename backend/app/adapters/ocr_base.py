from __future__ import annotations

from abc import ABC, abstractmethod
import base64
import hashlib
import io
import json
import re
from typing import Any, Callable, Optional

import httpx
from pydantic import BaseModel, Field
from pypdf import PdfReader

from backend.app.config import get_settings


class OCRExtractionResult(BaseModel):
    """Normalized container returned by any OCRProvider implementation."""

    raw_json: dict[str, Any] = Field(default_factory=dict)
    raw_text: str = ""
    provider_name: str = "unknown"
    page_texts: list[str] = Field(default_factory=list)


class OCRProvider(ABC):
    """Abstract OCR/document extraction interface."""

    @abstractmethod
    async def extract(
        self,
        file_bytes: bytes,
        *,
        doc_type: str,
        filename: str = "document.pdf",
    ) -> OCRExtractionResult:
        """Extract unnormalized structured JSON tables/fields and raw text."""


class LlamaParseOCRProvider(OCRProvider):
    """LlamaParse REST API adapter (default OCR provider)."""

    def __init__(
        self,
        api_key: Optional[str] = None,
        base_url: str = "https://api.cloud.llamaindex.ai/api/parsing",
    ) -> None:
        settings = get_settings()
        self.api_key = api_key if api_key is not None else settings.llama_cloud_api_key
        self.base_url = base_url.rstrip("/")

    async def extract(
        self,
        file_bytes: bytes,
        *,
        doc_type: str,
        filename: str = "document.pdf",
    ) -> OCRExtractionResult:
        if not self.api_key:
            raise RuntimeError("LLAMA_CLOUD_API_KEY is not configured")

        headers = {"Authorization": f"Bearer {self.api_key}"}
        async with httpx.AsyncClient(timeout=60.0) as client:
            files = {"file": (filename, file_bytes, "application/pdf")}
            upload_resp = await client.post(
                f"{self.base_url}/upload",
                headers=headers,
                files=files,
            )
            upload_resp.raise_for_status()
            job_id = upload_resp.json()["id"]

            result_resp = await client.get(
                f"{self.base_url}/job/{job_id}/result/json",
                headers=headers,
            )
            result_resp.raise_for_status()
            payload = result_resp.json()

        pages = payload.get("pages") or []
        page_texts = [p.get("text", "") for p in pages if isinstance(p, dict)]
        raw_text = "\n".join(page_texts)
        return OCRExtractionResult(
            raw_json=payload,
            raw_text=raw_text,
            provider_name="llamaparse",
            page_texts=page_texts,
        )


class VisionOCRProvider(OCRProvider):
    """OpenAI Vision fallback adapter for scanned PDFs/images."""

    def __init__(
        self,
        api_key: Optional[str] = None,
        model: Optional[str] = None,
    ) -> None:
        settings = get_settings()
        self.api_key = api_key if api_key is not None else settings.openai_api_key
        self.model = model or settings.openai_model

    async def extract(
        self,
        file_bytes: bytes,
        *,
        doc_type: str,
        filename: str = "document.pdf",
    ) -> OCRExtractionResult:
        if not self.api_key:
            raise RuntimeError("OPENAI_API_KEY is not configured for Vision fallback")

        encoded = base64.b64encode(file_bytes).decode("ascii")
        mime = "application/pdf" if file_bytes[:4] == b"%PDF" else "image/png"
        body = {
            "model": self.model,
            "messages": [
                {
                    "role": "system",
                    "content": (
                        f"Extract structured tables and fields for Indian {doc_type} into raw JSON. "
                        "Preserve exact printed numbers, dates, and column headers without doing math."
                    ),
                },
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": f"Extract all fields from {filename} as JSON."},
                        {
                            "type": "image_url",
                            "image_url": {"url": f"data:{mime};base64,{encoded}"},
                        },
                    ],
                },
            ],
            "response_format": {"type": "json_object"},
            "temperature": 0,
        }
        async with httpx.AsyncClient(timeout=60.0) as client:
            resp = await client.post(
                "https://api.openai.com/v1/chat/completions",
                headers={"Authorization": f"Bearer {self.api_key}"},
                json=body,
            )
            resp.raise_for_status()
            data = resp.json()

        raw_content = data["choices"][0]["message"]["content"]
        parsed_json = json.loads(raw_content)
        return OCRExtractionResult(
            raw_json=parsed_json,
            raw_text=str(parsed_json.get("raw_text") or ""),
            provider_name="vision",
        )


class LocalTextPDFOCRProvider(OCRProvider):
    """Pure-Python text-layer parser fallback when LlamaParse/OpenAI keys are absent."""

    async def extract(
        self,
        file_bytes: bytes,
        *,
        doc_type: str,
        filename: str = "document.pdf",
    ) -> OCRExtractionResult:
        page_texts: list[str] = []
        if file_bytes.startswith(b"%PDF"):
            reader = PdfReader(io.BytesIO(file_bytes))
            page_texts = [(p.extract_text() or "").strip() for p in reader.pages]
        raw_text = "\n".join(page_texts)

        if doc_type == "BANK_STATEMENT":
            raw_json = self._parse_bank_statement_text(raw_text)
        elif doc_type in {"GST_PURCHASE_INVOICE", "GST_SALES_INVOICE"}:
            raw_json = self._parse_gst_invoice_text(raw_text)
        elif doc_type == "SIMPLE_RECEIPT":
            raw_json = self._parse_receipt_text(raw_text)
        else:
            raw_json = {"raw_text": raw_text}

        return OCRExtractionResult(
            raw_json=raw_json,
            raw_text=raw_text,
            provider_name="local_pdf_text",
            page_texts=page_texts,
        )

    def _parse_bank_statement_text(self, text: str) -> dict[str, Any]:
        data: dict[str, Any] = {"rows": []}
        for line in text.splitlines():
            clean = line.strip()
            if not clean:
                continue
            if m := re.search(r"(?i)bank\s*[:\-]\s*(.+?)(?:\||$)", clean):
                data.setdefault("bank_name", m.group(1).strip())
            if m := re.search(r"(?i)account\s*[:\-]\s*X*(\d{4})", clean):
                data["account_number_last4"] = m.group(1)
            if m := re.search(
                r"(?i)statement\s+period\s*[:\-]\s*(\d{2}[/-]\d{2}[/-]\d{4})\s+to\s+(\d{2}[/-]\d{2}[/-]\d{4})",
                clean,
            ):
                data["statement_start_date"] = m.group(1)
                data["statement_end_date"] = m.group(2)
            if m := re.search(r"(?i)opening\s+balance\s*[:\-]?\s*([₹Rs.\s0-9,.-]+(?:Dr|Cr)?)", clean):
                data["opening_balance"] = m.group(1).strip()
            if m := re.search(r"(?i)closing\s+balance\s*[:\-]?\s*([₹Rs.\s0-9,.-]+(?:Dr|Cr)?)", clean):
                data["closing_balance"] = m.group(1).strip()

            # Pipe-delimited transaction row: Date | Narration | Ref | Debit | Credit | Balance
            if "|" in clean:
                parts = [p.strip() for p in clean.split("|")]
                if len(parts) >= 5 and re.match(r"^\d{2}[/-]\d{2}[/-]\d{2,4}$", parts[0]):
                    if len(parts) >= 6:
                        txn_date, desc, ref, deb, cred, bal = parts[:6]
                    else:
                        txn_date, desc, deb, cred, bal = parts[:5]
                        ref = ""
                    data["rows"].append(
                        {
                            "Date": txn_date,
                            "Narration": desc,
                            "Ref No": ref,
                            "Debit": deb,
                            "Credit": cred,
                            "Balance": bal,
                        }
                    )
        return data

    def _parse_gst_invoice_text(self, text: str) -> dict[str, Any]:
        data: dict[str, Any] = {"line_items": []}
        for line in text.splitlines():
            clean = line.strip()
            if not clean:
                continue
            if m := re.search(r"(?i)(?:tax\s+)?invoice\s+no\s*[:#\-]\s*([A-Z0-9/_-]+)", clean):
                data["Invoice No"] = m.group(1).strip()
            if m := re.search(r"(?i)(?:invoice\s+date|dated)\s*[:\-]\s*(\d{2}[/-]\d{2}[/-]\d{2,4}|\d{4}-\d{2}-\d{2})", clean):
                data["Invoice Date"] = m.group(1).strip()
            if m := re.search(r"(?i)(?:supplier|vendor)\s+name\s*[:\-]\s*(.+)$", clean):
                data["Vendor Name"] = m.group(1).strip()
            if m := re.search(r"(?i)(?:supplier|vendor)\s+gstin\s*[:\-]\s*([0-9A-Z]{15})", clean):
                data["GSTIN"] = m.group(1).strip()
            if m := re.search(r"(?i)buyer\s+name\s*[:\-]\s*(.+)$", clean):
                data["Buyer Name"] = m.group(1).strip()
            if m := re.search(r"(?i)buyer\s+gstin\s*[:\-]\s*([0-9A-Z]{15})", clean):
                data["Buyer GSTIN"] = m.group(1).strip()
            if m := re.search(r"(?i)taxable\s+value\s*[:\-]\s*([₹Rs.\s0-9,.-]+)", clean):
                data["Taxable Value"] = m.group(1).strip()
            if m := re.search(r"(?i)cgst(?:\s*@\s*[0-9.]+%)?\s*[:\-]\s*([₹Rs.\s0-9,.-]+)", clean):
                data["CGST"] = m.group(1).strip()
            if m := re.search(r"(?i)sgst(?:\s*@\s*[0-9.]+%)?\s*[:\-]\s*([₹Rs.\s0-9,.-]+)", clean):
                data["SGST"] = m.group(1).strip()
            if m := re.search(r"(?i)igst(?:\s*@\s*[0-9.]+%)?\s*[:\-]\s*([₹Rs.\s0-9,.-]+)", clean):
                data["IGST"] = m.group(1).strip()
            if m := re.search(r"(?i)round\s+off\s*[:\-]\s*([₹Rs.\s0-9,.+-]+)", clean):
                data["Round Off"] = m.group(1).strip()
            if m := re.search(r"(?i)(?:grand\s+total|net\s+payable)\s*[:\-]\s*([₹Rs.\s0-9,.-]+)", clean):
                data["Grand Total"] = m.group(1).strip()

            if "|" in clean:
                parts = [p.strip() for p in clean.split("|")]
                if len(parts) >= 5 and re.match(r"^[0-9.]+$", parts[2].replace(",", "")):
                    data["line_items"].append(
                        {
                            "Description": parts[0],
                            "HSN/SAC": parts[1],
                            "Qty": parts[2],
                            "Rate": parts[3],
                            "Line Total": parts[4],
                        }
                    )
        return data

    def _parse_receipt_text(self, text: str) -> dict[str, Any]:
        data: dict[str, Any] = {}
        for line in text.splitlines():
            clean = line.strip()
            if m := re.search(r"(?i)receipt\s+no\s*[:#\-]\s*([A-Z0-9/_-]+)", clean):
                data["receipt_no"] = m.group(1).strip()
            if m := re.search(r"(?i)date\s*[:\-]\s*(\d{2}[/-]\d{2}[/-]\d{2,4})", clean):
                data["receipt_date"] = m.group(1).strip()
            if m := re.search(r"(?i)(?:merchant|paid\s+to)\s*[:\-]\s*(.+)$", clean):
                data["merchant_name"] = m.group(1).strip()
            if m := re.search(r"(?i)total\s*[:\-]\s*([₹Rs.\s0-9,.-]+)", clean):
                data["total_amount"] = m.group(1).strip()
                data.setdefault("amount", m.group(1).strip())
        return data


class CompositeOCRProvider(OCRProvider):
    """Tries LlamaParse, then VisionOCRProvider, then LocalTextPDFOCRProvider when keys are unset."""

    def __init__(
        self,
        primary: Optional[OCRProvider] = None,
        fallback: Optional[OCRProvider] = None,
        local_fallback: Optional[OCRProvider] = None,
    ) -> None:
        self.primary = primary or LlamaParseOCRProvider()
        self.fallback = fallback or VisionOCRProvider()
        self.local_fallback = local_fallback or LocalTextPDFOCRProvider()

    async def extract(
        self,
        file_bytes: bytes,
        *,
        doc_type: str,
        filename: str = "document.pdf",
    ) -> OCRExtractionResult:
        try:
            return await self.primary.extract(
                file_bytes, doc_type=doc_type, filename=filename
            )
        except Exception:
            try:
                return await self.fallback.extract(
                    file_bytes, doc_type=doc_type, filename=filename
                )
            except Exception:
                return await self.local_fallback.extract(
                    file_bytes, doc_type=doc_type, filename=filename
                )


class MockOCRProvider(OCRProvider):
    """Deterministic mock OCR provider for tests (lookup by sha256, doc_type, or callback)."""

    def __init__(
        self,
        *,
        by_sha256: Optional[dict[str, OCRExtractionResult | dict[str, Any]]] = None,
        by_doc_type: Optional[dict[str, OCRExtractionResult | dict[str, Any]]] = None,
        default_result: Optional[OCRExtractionResult | dict[str, Any]] = None,
        extractor_fn: Optional[Callable[[bytes, str, str], OCRExtractionResult | dict[str, Any]]] = None,
    ) -> None:
        self.by_sha256 = by_sha256 or {}
        self.by_doc_type = by_doc_type or {}
        self.default_result = default_result
        self.extractor_fn = extractor_fn
        self.calls: list[dict[str, Any]] = []

    def _to_result(self, obj: OCRExtractionResult | dict[str, Any]) -> OCRExtractionResult:
        if isinstance(obj, OCRExtractionResult):
            return obj
        return OCRExtractionResult(
            raw_json=dict(obj),
            raw_text=str(obj.get("raw_text") or ""),
            provider_name="mock_ocr",
        )

    async def extract(
        self,
        file_bytes: bytes,
        *,
        doc_type: str,
        filename: str = "document.pdf",
    ) -> OCRExtractionResult:
        sha = hashlib.sha256(file_bytes).hexdigest()
        self.calls.append({"sha256": sha, "doc_type": doc_type, "filename": filename})

        if self.extractor_fn is not None:
            return self._to_result(self.extractor_fn(file_bytes, doc_type, filename))
        if sha in self.by_sha256:
            return self._to_result(self.by_sha256[sha])
        if doc_type in self.by_doc_type:
            return self._to_result(self.by_doc_type[doc_type])
        if self.default_result is not None:
            return self._to_result(self.default_result)
        return OCRExtractionResult(raw_json={}, raw_text="", provider_name="mock_ocr")


def get_ocr_provider() -> OCRProvider:
    """Return configured OCR provider (LlamaParse primary with Vision fallback)."""
    return CompositeOCRProvider()
