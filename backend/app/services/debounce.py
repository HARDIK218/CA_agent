from __future__ import annotations

from abc import ABC, abstractmethod
import json
from typing import Any, Optional

import redis.asyncio as aioredis

from backend.app.config import get_settings


class BurstDebouncer(ABC):
    """Abstract 60-second burst debounce queue keyed by `debounce:{client_id}`."""

    @staticmethod
    def key_for(client_id: str) -> str:
        return f"debounce:{client_id}"

    @abstractmethod
    async def push(self, client_id: str, item: dict[str, Any]) -> int:
        """Push an inbound upload item into `debounce:{client_id}` and refresh TTL.

        Returns the current buffered count.
        """

    @abstractmethod
    async def pop_all(self, client_id: str) -> list[dict[str, Any]]:
        """Atomically read and clear all buffered items for `client_id`."""

    @abstractmethod
    async def get_ttl(self, client_id: str) -> Optional[int]:
        """Return remaining TTL in seconds for `debounce:{client_id}` (or None if unset)."""


class RedisBurstDebouncer(BurstDebouncer):
    """Production Redis list-based burst debouncer with 60s TTL."""

    def __init__(
        self,
        redis_client: Optional[aioredis.Redis] = None,
        ttl_seconds: Optional[int] = None,
    ) -> None:
        settings = get_settings()
        self.redis = redis_client or aioredis.from_url(
            settings.redis_url, decode_responses=True
        )
        self.ttl_seconds = ttl_seconds or settings.debounce_ttl_seconds

    async def push(self, client_id: str, item: dict[str, Any]) -> int:
        key = self.key_for(client_id)
        payload = json.dumps(item)
        async with self.redis.pipeline(transaction=True) as pipe:
            pipe.rpush(key, payload)
            pipe.expire(key, self.ttl_seconds)
            pipe.llen(key)
            results = await pipe.execute()
        return int(results[-1])

    async def pop_all(self, client_id: str) -> list[dict[str, Any]]:
        key = self.key_for(client_id)
        async with self.redis.pipeline(transaction=True) as pipe:
            pipe.lrange(key, 0, -1)
            pipe.delete(key)
            results = await pipe.execute()
        raw_items = results[0] or []
        return [json.loads(entry) for entry in raw_items]

    async def get_ttl(self, client_id: str) -> Optional[int]:
        ttl = await self.redis.ttl(self.key_for(client_id))
        if ttl < 0:
            return None
        return int(ttl)


class InMemoryBurstDebouncer(BurstDebouncer):
    """In-memory burst debouncer mirroring Redis list + TTL semantics for tests."""

    def __init__(self, ttl_seconds: int = 60) -> None:
        self.ttl_seconds = ttl_seconds
        self._lists: dict[str, list[str]] = {}
        self._ttls: dict[str, int] = {}

    async def push(self, client_id: str, item: dict[str, Any]) -> int:
        key = self.key_for(client_id)
        self._lists.setdefault(key, []).append(json.dumps(item))
        self._ttls[key] = self.ttl_seconds
        return len(self._lists[key])

    async def pop_all(self, client_id: str) -> list[dict[str, Any]]:
        key = self.key_for(client_id)
        raw_items = self._lists.pop(key, [])
        self._ttls.pop(key, None)
        return [json.loads(entry) for entry in raw_items]

    async def get_ttl(self, client_id: str) -> Optional[int]:
        return self._ttls.get(self.key_for(client_id))


def format_combined_burst_reply(items: list[dict[str, Any]]) -> str:
    """Format one combined acknowledgement message for a burst of uploaded files."""
    if not items:
        return ""
    if len(items) == 1:
        filename = items[0].get("filename") or "document"
        return (
            f"Received your file ({filename}). We are extracting and verifying the numbers now "
            "and will update you shortly."
        )
    names = [str(i.get("filename") or "document") for i in items]
    preview = ", ".join(names[:5])
    extra = f" (+{len(names) - 5} more)" if len(names) > 5 else ""
    return (
        f"Received {len(items)} files ({preview}{extra}). We are processing and verifying all of "
        "them together and will send one combined update shortly."
    )
