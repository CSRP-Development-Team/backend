import asyncio
import time
from typing import Any, Awaitable, Callable, Generic, TypeVar

T = TypeVar("T")


class TtlCache(Generic[T]):
    """Small async TTL cache with single-flight loading and stale fallback.

    Mirrors the semantics the frontend expects: a failed refresh should keep
    serving the previous value rather than collapsing a page to null.
    """

    def __init__(self, ttl: float, max_entries: int = 5000):
        self._ttl = ttl
        self._max = max_entries
        self._entries: dict[str, tuple[T, float]] = {}
        self._inflight: dict[str, asyncio.Task[Any]] = {}

    def get(self, key: str) -> T | None:
        entry = self._entries.get(key)
        if not entry:
            return None
        return entry[0] if entry[1] > time.monotonic() else None

    def stale(self, key: str) -> T | None:
        entry = self._entries.get(key)
        return entry[0] if entry else None

    def set(self, key: str, value: T, ttl: float | None = None) -> None:
        if len(self._entries) >= self._max:
            self._prune()
        self._entries[key] = (value, time.monotonic() + (ttl if ttl is not None else self._ttl))

    def delete(self, key: str) -> None:
        self._entries.pop(key, None)

    def clear(self) -> None:
        self._entries.clear()

    async def dedupe(self, key: str, loader: Callable[[], Awaitable[T]]) -> T:
        pending = self._inflight.get(key)
        if pending is not None:
            return await asyncio.shield(pending)

        task = asyncio.ensure_future(loader())
        self._inflight[key] = task
        try:
            return await asyncio.shield(task)
        finally:
            if self._inflight.get(key) is task:
                self._inflight.pop(key, None)

    async def fetch(self, key: str, loader: Callable[[], Awaitable[T]]) -> T | None:
        cached = self.get(key)
        if cached is not None:
            return cached

        async def run() -> T:
            value = await loader()
            if value is not None:
                self.set(key, value)
            return value

        try:
            value = await self.dedupe(key, run)
        except Exception:
            return self.stale(key)
        return value if value is not None else self.stale(key)

    def _prune(self) -> None:
        now = time.monotonic()
        for key in [k for k, (_, expires) in self._entries.items() if expires <= now]:
            self._entries.pop(key, None)
        if len(self._entries) < self._max:
            return
        overflow = len(self._entries) - self._max // 2
        for key in list(self._entries.keys())[:overflow]:
            self._entries.pop(key, None)
