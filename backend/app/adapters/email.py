from __future__ import annotations

from abc import ABC, abstractmethod
import asyncio
from email.message import EmailMessage
import html
import smtplib
from typing import Any, Optional

import httpx

from backend.app.adapters.whatsapp import DOC_TYPE_LABELS
from backend.app.config import get_settings


def build_checklist_email_content(
    *,
    client_name: str,
    filing_period: str,
    missing_docs: list[str],
    upload_link: str,
    reminder_day: Optional[int] = None,
) -> tuple[str, str, str]:
    """Build `(subject, html_body, text_body)` for consolidated compliance checklists."""
    labels = [DOC_TYPE_LABELS.get(d, d.replace("_", " ").title()) for d in missing_docs]
    stage = f"Reminder (Day {reminder_day}) - " if reminder_day else ""
    subject = f"{stage}Pending Compliance Documents for {filing_period} - {client_name}"

    text_lines = "\n".join(f"  - {lbl}" for lbl in labels)
    text_body = (
        f"Dear {client_name},\n\n"
        f"Please share the following pending documents for filing period {filing_period}:\n"
        f"{text_lines}\n\n"
        f"You can reply to this email with attachments or upload directly at:\n"
        f"{upload_link}\n\n"
        f"Regards,\nYour CA Compliance Team"
    )

    escaped_name = html.escape(client_name)
    escaped_period = html.escape(filing_period)
    escaped_link = html.escape(upload_link)
    html_items = "".join(f"<li>{html.escape(lbl)}</li>" for lbl in labels)
    html_body = (
        "<html><body>"
        f"<p>Dear {escaped_name},</p>"
        f"<p>Please share the following pending documents for filing period "
        f"<strong>{escaped_period}</strong>:</p>"
        f"<ul>{html_items}</ul>"
        f"<p>You may reply to this email with attachments or upload securely here: "
        f"<a href=\"{escaped_link}\">{escaped_link}</a></p>"
        "<p>Regards,<br/>Your CA Compliance Team</p>"
        "</body></html>"
    )
    return subject, html_body, text_body


class EmailProvider(ABC):
    """Abstract email delivery interface."""

    @abstractmethod
    async def send_email(
        self,
        *,
        to_email: str,
        subject: str,
        html_body: str,
        text_body: str,
    ) -> dict[str, Any]:
        """Send an email with both HTML and plain-text bodies."""

    async def send_checklist_reminder(
        self,
        *,
        to_email: str,
        client_name: str,
        filing_period: str,
        missing_docs: list[str],
        upload_link: str,
        reminder_day: Optional[int] = None,
    ) -> dict[str, Any]:
        subject, html_body, text_body = build_checklist_email_content(
            client_name=client_name,
            filing_period=filing_period,
            missing_docs=missing_docs,
            upload_link=upload_link,
            reminder_day=reminder_day,
        )
        return await self.send_email(
            to_email=to_email,
            subject=subject,
            html_body=html_body,
            text_body=text_body,
        )


class ResendEmailProvider(EmailProvider):
    """Resend HTTP API email adapter with mockable httpx.AsyncClient."""

    def __init__(
        self,
        *,
        api_key: Optional[str] = None,
        from_address: Optional[str] = None,
        http_client: Optional[httpx.AsyncClient] = None,
    ) -> None:
        settings = get_settings()
        self.api_key = api_key if api_key is not None else settings.resend_api_key
        self.from_address = from_address or settings.email_from_address
        self._http_client = http_client

    async def send_email(
        self,
        *,
        to_email: str,
        subject: str,
        html_body: str,
        text_body: str,
    ) -> dict[str, Any]:
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        payload = {
            "from": self.from_address,
            "to": [to_email],
            "subject": subject,
            "html": html_body,
            "text": text_body,
        }
        if self._http_client is not None:
            resp = await self._http_client.post(
                "https://api.resend.com/emails", headers=headers, json=payload
            )
            resp.raise_for_status()
            return {"provider": "resend", "payload": payload, "response": resp.json()}

        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.post(
                "https://api.resend.com/emails", headers=headers, json=payload
            )
            resp.raise_for_status()
            return {"provider": "resend", "payload": payload, "response": resp.json()}


class SMTPEmailProvider(EmailProvider):
    """Fallback SMTP adapter using Python standard library smtplib."""

    def __init__(
        self,
        *,
        host: Optional[str] = None,
        port: Optional[int] = None,
        username: Optional[str] = None,
        password: Optional[str] = None,
        from_address: Optional[str] = None,
    ) -> None:
        settings = get_settings()
        self.host = host or settings.smtp_host
        self.port = port if port is not None else settings.smtp_port
        self.username = username if username is not None else settings.smtp_username
        self.password = password if password is not None else settings.smtp_password
        self.from_address = from_address or settings.email_from_address

    def _send_sync(
        self, to_email: str, subject: str, html_body: str, text_body: str
    ) -> dict[str, Any]:
        msg = EmailMessage()
        msg["Subject"] = subject
        msg["From"] = self.from_address
        msg["To"] = to_email
        msg.set_content(text_body)
        msg.add_alternative(html_body, subtype="html")

        with smtplib.SMTP(self.host, self.port, timeout=15) as server:
            if self.username and self.password:
                server.starttls()
                server.login(self.username, self.password)
            server.send_message(msg)
        return {"provider": "smtp", "to": to_email, "subject": subject}

    async def send_email(
        self,
        *,
        to_email: str,
        subject: str,
        html_body: str,
        text_body: str,
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            self._send_sync, to_email, subject, html_body, text_body
        )


class MockEmailProvider(EmailProvider):
    """In-memory mock email provider capturing outbound emails for tests."""

    def __init__(self) -> None:
        self.sent_emails: list[dict[str, Any]] = []

    async def send_email(
        self,
        *,
        to_email: str,
        subject: str,
        html_body: str,
        text_body: str,
    ) -> dict[str, Any]:
        record = {
            "provider": "mock_email",
            "to_email": to_email,
            "subject": subject,
            "html_body": html_body,
            "text_body": text_body,
        }
        self.sent_emails.append(record)
        return record


def get_email_provider() -> EmailProvider:
    settings = get_settings()
    if settings.email_provider.lower() == "smtp":
        return SMTPEmailProvider()
    return ResendEmailProvider()
