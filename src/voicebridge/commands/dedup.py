from __future__ import annotations

import time
from collections import OrderedDict
from collections.abc import Callable


class MessageDeduplicator:
    """In-memory TTL + size-bounded (LRU) set of seen message IDs."""

    def __init__(
        self,
        *,
        ttl_s: float = 3600.0,
        max_size: int = 10000,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if ttl_s <= 0:
            raise ValueError("ttl_s must be > 0")
        if max_size < 1:
            raise ValueError("max_size must be >= 1")
        self._ttl_s = ttl_s
        self._max_size = max_size
        self._clock = clock
        self._seen: OrderedDict[str, float] = OrderedDict()

    def __len__(self) -> int:
        self._purge_expired()
        return len(self._seen)

    def _purge_expired(self) -> None:
        now = self._clock()
        while self._seen:
            oldest_id, expires_at = next(iter(self._seen.items()))
            if expires_at > now:
                break
            self._seen.pop(oldest_id, None)

    def is_duplicate(self, message_id: str) -> bool:
        self._purge_expired()
        if message_id in self._seen:
            self._seen.move_to_end(message_id)
            self._seen[message_id] = self._clock() + self._ttl_s
            return True
        return False

    def add(self, message_id: str) -> None:
        self._purge_expired()
        self._seen[message_id] = self._clock() + self._ttl_s
        self._seen.move_to_end(message_id)
        while len(self._seen) > self._max_size:
            self._seen.popitem(last=False)

    def check_and_add(self, message_id: str) -> bool:
        """Return True if already seen; otherwise remember the ID and return False."""
        if self.is_duplicate(message_id):
            return True
        self.add(message_id)
        return False

    def discard(self, message_id: str) -> None:
        self._seen.pop(message_id, None)

    def clear(self) -> None:
        self._seen.clear()
