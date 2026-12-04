"""
search_cache.py
===============
Thread-safe in-memory LRU + TTL cache for semantic search results.

Avoids repeated Ollama embedding calls + ChromaDB similarity queries when
users repeat queries, switch tabs, or toggle UI pagination. Automatically
invalidated whenever documents are ingested or deleted.
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
from collections import OrderedDict
from copy import deepcopy
from typing import Any


class TTLCache:
    """Thread-safe bounded LRU cache with per-entry TTL expiration."""

    def __init__(self, maxsize: int = 256, ttl_seconds: float = 120.0) -> None:
        self.maxsize = max(1, int(maxsize))
        self.ttl_seconds = max(0.0, float(ttl_seconds))
        self._store: OrderedDict[str, tuple[float, Any]] = OrderedDict()
        self._lock = threading.RLock()
        self._hits = 0
        self._misses = 0

    def get(self, key: str) -> Any | None:
        """Return cached copy if present and unexpired, else None."""
        now = time.monotonic()
        with self._lock:
            entry = self._store.get(key)
            if entry is None:
                self._misses += 1
                return None

            expires_at, value = entry
            if now >= expires_at:
                del self._store[key]
                self._misses += 1
                return None

            self._store.move_to_end(key)
            self._hits += 1
            return deepcopy(value)

    def set(self, key: str, value: Any) -> None:
        """Insert or update a cached value with fresh TTL."""
        expires_at = time.monotonic() + self.ttl_seconds
        with self._lock:
            if key in self._store:
                self._store.move_to_end(key)
            self._store[key] = (expires_at, deepcopy(value))
            while len(self._store) > self.maxsize:
                self._store.popitem(last=False)

    def invalidate_all(self) -> int:
        """Clear all cached entries and return number of entries evicted."""
        with self._lock:
            count = len(self._store)
            self._store.clear()
            return count

    def stats(self) -> dict[str, Any]:
        """Return cache telemetry (size, hits, misses, hit_rate)."""
        with self._lock:
            now = time.monotonic()
            expired = [k for k, (exp, _) in self._store.items() if now >= exp]
            for k in expired:
                del self._store[k]
            total = self._hits + self._misses
            hit_rate = round(self._hits / total, 4) if total else 0.0
            return {
                "size": len(self._store),
                "maxsize": self.maxsize,
                "ttl_seconds": self.ttl_seconds,
                "hits": self._hits,
                "misses": self._misses,
                "hit_rate": hit_rate,
            }


def make_cache_key(**params: Any) -> str:
    """Build a deterministic SHA-256 cache key from normalized search params."""
    normalized: dict[str, Any] = {}
    for k, v in sorted(params.items()):
        if isinstance(v, (list, tuple, set)):
            normalized[k] = sorted(str(x) for x in v)
        elif isinstance(v, str):
            normalized[k] = " ".join(v.strip().lower().split())
        else:
            normalized[k] = v
    payload = json.dumps(normalized, sort_keys=True, default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


# Module-level singleton used across search requests
_default_cache = TTLCache(maxsize=256, ttl_seconds=120.0)


def get_search_cache() -> TTLCache:
    return _default_cache


def invalidate_search_cache() -> int:
    """Called when vector DB mutates (ingest/delete) so stale hits aren't served."""
    return _default_cache.invalidate_all()
