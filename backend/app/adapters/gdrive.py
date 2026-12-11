from __future__ import annotations

from abc import ABC, abstractmethod
import json
import re
from typing import Optional

import httpx

from backend.app.adapters.storage import StorageBackend
from backend.app.config import get_settings


def sanitize_client_name(client_name: str) -> str:
    """Sanitize a client name for safe archival filenames."""
    cleaned = re.sub(r"[^A-Za-z0-9]+", "_", (client_name or "").strip())
    return cleaned.strip("_") or "Client"


def build_archive_filename(
    *,
    filing_period: str,
    client_name: str,
    doc_type: str,
    ext: str = "pdf",
) -> str:
    """Format exact archive filename: `YYYY-MM_ClientName_DocType.pdf`."""
    safe_period = re.sub(r"[^0-9-]", "", filing_period or "") or "0000-00"
    safe_client = sanitize_client_name(client_name)
    safe_doc = re.sub(r"[^A-Za-z0-9_]+", "_", (doc_type or "DOC").strip()).strip("_")
    safe_ext = (ext or "pdf").lstrip(".").lower()
    return f"{safe_period}_{safe_client}_{safe_doc}.{safe_ext}"


class ArchiveStorageAdapter(ABC):
    """Abstract adapter for renaming and archiving verified source PDFs."""

    @abstractmethod
    async def archive_document(
        self,
        *,
        file_bytes: bytes,
        filing_period: str,
        client_name: str,
        doc_type: str,
        mime_type: str = "application/pdf",
        ext: str = "pdf",
    ) -> str:
        """Archive document and return its persistent `archived_file_url`."""


class GoogleDriveArchiveAdapter(ArchiveStorageAdapter):
    """Google Drive v3 multipart upload adapter with mockable httpx.AsyncClient."""

    def __init__(
        self,
        *,
        access_token: Optional[str] = None,
        parent_folder_id: Optional[str] = None,
        http_client: Optional[httpx.AsyncClient] = None,
    ) -> None:
        settings = get_settings()
        self.access_token = access_token or settings.gdrive_credentials_json
        self.parent_folder_id = parent_folder_id or settings.gdrive_parent_folder_id
        self._http_client = http_client

    async def archive_document(
        self,
        *,
        file_bytes: bytes,
        filing_period: str,
        client_name: str,
        doc_type: str,
        mime_type: str = "application/pdf",
        ext: str = "pdf",
    ) -> str:
        filename = build_archive_filename(
            filing_period=filing_period,
            client_name=client_name,
            doc_type=doc_type,
            ext=ext,
        )
        metadata: dict[str, object] = {"name": filename}
        if self.parent_folder_id:
            metadata["parents"] = [self.parent_folder_id]

        files = {
            "metadata": (
                "metadata",
                json.dumps(metadata),
                "application/json; charset=UTF-8",
            ),
            "file": (filename, file_bytes, mime_type),
        }
        headers = {"Authorization": f"Bearer {self.access_token}"}
        url = "https://www.googleapis.com/upload/drive/v3/files?uploadType=multipart"

        if self._http_client is not None:
            resp = await self._http_client.post(url, headers=headers, files=files)
            resp.raise_for_status()
            file_id = resp.json()["id"]
        else:
            async with httpx.AsyncClient(timeout=30.0) as client:
                resp = await client.post(url, headers=headers, files=files)
                resp.raise_for_status()
                file_id = resp.json()["id"]

        return f"https://drive.google.com/file/d/{file_id}/view"


class StorageArchiveAdapter(ArchiveStorageAdapter):
    """Fallback archive adapter persisting renamed PDFs in StorageBackend (S3/MinIO/local)."""

    def __init__(self, storage: StorageBackend) -> None:
        self.storage = storage

    async def archive_document(
        self,
        *,
        file_bytes: bytes,
        filing_period: str,
        client_name: str,
        doc_type: str,
        mime_type: str = "application/pdf",
        ext: str = "pdf",
    ) -> str:
        filename = build_archive_filename(
            filing_period=filing_period,
            client_name=client_name,
            doc_type=doc_type,
            ext=ext,
        )
        safe_client = sanitize_client_name(client_name)
        key = f"archived/{safe_client}/{filing_period}/{filename}"
        return await self.storage.put_bytes(key, file_bytes, content_type=mime_type)
