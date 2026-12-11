from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import datetime, timedelta, timezone
import re
from typing import Any, Optional

import httpx

from backend.app.config import get_settings


DOC_TYPE_LABELS: dict[str, str] = {
    "BANK_STATEMENT": "Bank Statement",
    "GST_PURCHASE_INVOICE": "GST Purchase Invoices",
    "GST_SALES_INVOICE": "GST Sales Invoices",
    "SIMPLE_RECEIPT": "Expense Receipts",
}


def format_doc_type_list(doc_types: list[str]) -> str:
    """Convert canonical DocType strings into readable Indian CA checklist labels."""
    labels = [DOC_TYPE_LABELS.get(dt, dt.replace("_", " ").title()) for dt in doc_types]
    return ", ".join(labels)


def normalize_indian_whatsapp_number(phone: str) -> str:
    """Normalize Indian phone numbers to E.164 digits without leading `+` (e.g. `919876543210`)."""
    digits = re.sub(r"\D", "", phone or "")
    if len(digits) == 10:
        return f"91{digits}"
    if digits.startswith("0") and len(digits) == 11:
        return f"91{digits[1:]}"
    return digits


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def build_session_checklist_text(
    *,
    client_name: str,
    filing_period: str,
    missing_docs: list[str],
    upload_link: str,
    reminder_day: Optional[int] = None,
) -> str:
    """Build free-form WhatsApp session text message for a client's missing documents."""
    docs_str = "\n".join(
        f"- {DOC_TYPE_LABELS.get(d, d)}" for d in missing_docs
    )
    prefix = f"[Reminder Day {reminder_day}] " if reminder_day else ""
    return (
        f"{prefix}Namaste {client_name},\n"
        f"For filing period {filing_period}, the following compliance documents are still pending:\n"
        f"{docs_str}\n\n"
        f"Please reply with the files here or upload securely at: {upload_link}"
    )


class WhatsAppProvider(ABC):
    """Abstract interface for WhatsApp Business messaging."""

    @staticmethod
    def is_within_24h_session(
        last_inbound_message_at: Optional[datetime],
        now: Optional[datetime] = None,
    ) -> bool:
        """Return True iff `now - last_inbound_message_at < 24 hours`."""
        if last_inbound_message_at is None:
            return False
        ref_now = _ensure_utc(now or datetime.now(timezone.utc))
        inbound = _ensure_utc(last_inbound_message_at)
        delta = ref_now - inbound
        return timedelta(0) <= delta < timedelta(hours=24)

    @abstractmethod
    async def send_text_message(self, to_number: str, text: str) -> dict[str, Any]:
        """Send a free-form WhatsApp session text message."""

    @abstractmethod
    async def send_template_message(
        self,
        to_number: str,
        *,
        template_name: str,
        language_code: str,
        body_params: list[str],
    ) -> dict[str, Any]:
        """Send an approved Meta Cloud API template message."""

    async def send_checklist_reminder(
        self,
        *,
        to_number: str,
        client_name: str,
        filing_period: str,
        missing_docs: list[str],
        upload_link: str,
        last_inbound_message_at: Optional[datetime],
        now: Optional[datetime] = None,
        reminder_day: Optional[int] = None,
        template_name: Optional[str] = None,
        language_code: Optional[str] = None,
    ) -> dict[str, Any]:
        """Route automatically between 24h session text and approved Meta template."""
        settings = get_settings()
        if self.is_within_24h_session(last_inbound_message_at, now=now):
            body = build_session_checklist_text(
                client_name=client_name,
                filing_period=filing_period,
                missing_docs=missing_docs,
                upload_link=upload_link,
                reminder_day=reminder_day,
            )
            return await self.send_text_message(to_number, body)

        tpl_name = template_name or settings.whatsapp_template_name
        lang_code = language_code or settings.whatsapp_template_lang
        missing_doc_list = format_doc_type_list(missing_docs)
        return await self.send_template_message(
            to_number,
            template_name=tpl_name,
            language_code=lang_code,
            body_params=[client_name, filing_period, missing_doc_list, upload_link],
        )


class MetaWhatsAppProvider(WhatsAppProvider):
    """Meta WhatsApp Cloud API provider with mockable httpx.AsyncClient."""

    def __init__(
        self,
        *,
        access_token: Optional[str] = None,
        phone_number_id: Optional[str] = None,
        api_version: Optional[str] = None,
        http_client: Optional[httpx.AsyncClient] = None,
    ) -> None:
        settings = get_settings()
        self.access_token = (
            access_token if access_token is not None else settings.whatsapp_access_token
        )
        self.phone_number_id = (
            phone_number_id
            if phone_number_id is not None
            else settings.whatsapp_phone_number_id
        )
        self.api_version = api_version or settings.whatsapp_api_version
        self._http_client = http_client

    @property
    def messages_url(self) -> str:
        return (
            f"https://graph.facebook.com/{self.api_version}/"
            f"{self.phone_number_id}/messages"
        )

    async def _post_payload(self, payload: dict[str, Any]) -> dict[str, Any]:
        headers = {
            "Authorization": f"Bearer {self.access_token}",
            "Content-Type": "application/json",
        }
        if self._http_client is not None:
            resp = await self._http_client.post(
                self.messages_url, headers=headers, json=payload
            )
            resp.raise_for_status()
            return resp.json()

        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.post(self.messages_url, headers=headers, json=payload)
            resp.raise_for_status()
            return resp.json()

    async def send_text_message(self, to_number: str, text: str) -> dict[str, Any]:
        normalized = normalize_indian_whatsapp_number(to_number)
        payload = {
            "messaging_product": "whatsapp",
            "to": normalized,
            "type": "text",
            "text": {"preview_url": False, "body": text},
        }
        api_resp = await self._post_payload(payload)
        return {"mode": "session_text", "payload": payload, "response": api_resp}

    async def send_template_message(
        self,
        to_number: str,
        *,
        template_name: str,
        language_code: str,
        body_params: list[str],
    ) -> dict[str, Any]:
        normalized = normalize_indian_whatsapp_number(to_number)
        payload = {
            "messaging_product": "whatsapp",
            "to": normalized,
            "type": "template",
            "template": {
                "name": template_name,
                "language": {"code": language_code},
                "components": [
                    {
                        "type": "body",
                        "parameters": [
                            {"type": "text", "text": str(p)} for p in body_params
                        ],
                    }
                ],
            },
        }
        api_resp = await self._post_payload(payload)
        return {"mode": "template", "payload": payload, "response": api_resp}


class MockWhatsAppProvider(WhatsAppProvider):
    """In-memory mock WhatsApp provider capturing outbound calls for tests."""

    def __init__(self) -> None:
        self.sent_messages: list[dict[str, Any]] = []

    async def send_text_message(self, to_number: str, text: str) -> dict[str, Any]:
        record = {
            "mode": "session_text",
            "to": normalize_indian_whatsapp_number(to_number),
            "text": text,
        }
        self.sent_messages.append(record)
        return record

    async def send_template_message(
        self,
        to_number: str,
        *,
        template_name: str,
        language_code: str,
        body_params: list[str],
    ) -> dict[str, Any]:
        record = {
            "mode": "template",
            "to": normalize_indian_whatsapp_number(to_number),
            "template_name": template_name,
            "language_code": language_code,
            "body_params": body_params,
        }
        self.sent_messages.append(record)
        return record


def get_whatsapp_provider() -> WhatsAppProvider:
    return MetaWhatsAppProvider()
