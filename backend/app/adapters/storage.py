from abc import ABC, abstractmethod
import asyncio
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

import boto3
from botocore.exceptions import ClientError

from backend.app.config import get_settings


class StorageBackend(ABC):
    """Abstract object storage interface for raw, unlocked, and archived files."""

    @abstractmethod
    async def put_bytes(
        self, key: str, data: bytes, content_type: str = "application/pdf"
    ) -> str:
        """Persist raw bytes at the specified object key and return its URI."""

    @abstractmethod
    async def get_bytes(self, uri_or_key: str) -> bytes:
        """Fetch raw bytes from the given URI or object key."""

    @abstractmethod
    async def exists(self, uri_or_key: str) -> bool:
        """Return True if an object exists at the given URI or key."""


class S3StorageBackend(StorageBackend):
    """S3 / MinIO storage backend powered by boto3."""

    def __init__(
        self,
        endpoint_url: Optional[str] = None,
        access_key: Optional[str] = None,
        secret_key: Optional[str] = None,
        bucket_name: Optional[str] = None,
        region: Optional[str] = None,
    ) -> None:
        settings = get_settings()
        self.bucket_name = bucket_name or settings.s3_bucket_name
        self._client = boto3.client(
            "s3",
            endpoint_url=endpoint_url or settings.s3_endpoint_url,
            aws_access_key_id=access_key or settings.s3_access_key,
            aws_secret_access_key=secret_key or settings.s3_secret_key,
            region_name=region or settings.s3_region,
        )

    def _extract_key(self, uri_or_key: str) -> str:
        if uri_or_key.startswith("s3://"):
            parsed = urlparse(uri_or_key)
            return parsed.path.lstrip("/")
        return uri_or_key.lstrip("/")

    def _ensure_bucket_sync(self) -> None:
        try:
            self._client.head_bucket(Bucket=self.bucket_name)
        except ClientError:
            self._client.create_bucket(Bucket=self.bucket_name)

    def _put_sync(self, key: str, data: bytes, content_type: str) -> str:
        clean_key = self._extract_key(key)
        self._ensure_bucket_sync()
        self._client.put_object(
            Bucket=self.bucket_name,
            Key=clean_key,
            Body=data,
            ContentType=content_type,
        )
        return f"s3://{self.bucket_name}/{clean_key}"

    def _get_sync(self, uri_or_key: str) -> bytes:
        clean_key = self._extract_key(uri_or_key)
        response = self._client.get_object(Bucket=self.bucket_name, Key=clean_key)
        return response["Body"].read()

    def _exists_sync(self, uri_or_key: str) -> bool:
        clean_key = self._extract_key(uri_or_key)
        try:
            self._client.head_object(Bucket=self.bucket_name, Key=clean_key)
            return True
        except ClientError:
            return False

    async def put_bytes(
        self, key: str, data: bytes, content_type: str = "application/pdf"
    ) -> str:
        return await asyncio.to_thread(self._put_sync, key, data, content_type)

    async def get_bytes(self, uri_or_key: str) -> bytes:
        return await asyncio.to_thread(self._get_sync, uri_or_key)

    async def exists(self, uri_or_key: str) -> bool:
        return await asyncio.to_thread(self._exists_sync, uri_or_key)


class InMemoryStorageBackend(StorageBackend):
    """In-memory object storage implementation for unit and integration testing."""

    def __init__(self, bucket_name: str = "ca-documents") -> None:
        self.bucket_name = bucket_name
        self._store: dict[str, bytes] = {}

    def _normalize_uri(self, uri_or_key: str) -> str:
        if uri_or_key.startswith("s3://"):
            return uri_or_key
        clean_key = uri_or_key.lstrip("/")
        return f"s3://{self.bucket_name}/{clean_key}"

    async def put_bytes(
        self, key: str, data: bytes, content_type: str = "application/pdf"
    ) -> str:
        uri = self._normalize_uri(key)
        self._store[uri] = data
        return uri

    async def get_bytes(self, uri_or_key: str) -> bytes:
        uri = self._normalize_uri(uri_or_key)
        if uri not in self._store:
            raise FileNotFoundError(f"Object not found in memory storage: {uri}")
        return self._store[uri]

    async def exists(self, uri_or_key: str) -> bool:
        uri = self._normalize_uri(uri_or_key)
        return uri in self._store


class LocalDiskStorageBackend(StorageBackend):
    """Local filesystem storage backend for zero-Docker demo and development runs."""

    def __init__(self, base_dir: Optional[str] = None) -> None:
        settings = get_settings()
        self.base_path = Path(base_dir or settings.local_storage_dir).resolve()
        self.base_path.mkdir(parents=True, exist_ok=True)

    def _resolve_path(self, uri_or_key: str) -> Path:
        clean = uri_or_key
        if clean.startswith("local://"):
            clean = clean[len("local://") :]
        elif clean.startswith("s3://"):
            parsed = urlparse(clean)
            clean = parsed.path
        rel = clean.lstrip("/")
        target = (self.base_path / rel).resolve()
        if not str(target).startswith(str(self.base_path)):
            raise ValueError(f"Unsafe storage path traversal: {uri_or_key!r}")
        return target

    async def put_bytes(
        self, key: str, data: bytes, content_type: str = "application/pdf"
    ) -> str:
        clean = key.lstrip("/")
        target = self._resolve_path(clean)
        target.parent.mkdir(parents=True, exist_ok=True)
        await asyncio.to_thread(target.write_bytes, data)
        return f"local://{clean}"

    async def get_bytes(self, uri_or_key: str) -> bytes:
        target = self._resolve_path(uri_or_key)
        if not target.exists():
            raise FileNotFoundError(f"Object not found in local storage: {target}")
        return await asyncio.to_thread(target.read_bytes)

    async def exists(self, uri_or_key: str) -> bool:
        target = self._resolve_path(uri_or_key)
        return target.exists()


def get_configured_storage() -> StorageBackend:
    """Return LocalDiskStorageBackend or S3StorageBackend based on settings."""
    settings = get_settings()
    if settings.storage_backend.lower() == "local":
        return LocalDiskStorageBackend()
    return S3StorageBackend()
