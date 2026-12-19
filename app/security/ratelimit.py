"""Per-client token-bucket rate limiter (in-process adapter for the ``RateLimiter`` port).

Each (tenant, client) key gets a bucket of ``burst`` tokens refilled at ``per_minute / 60``
tokens per second. Buckets are per replica: with N replicas the effective limit is up to N x
the configured rate. ADR 0003 explains why that is acceptable here and what to swap in
(a Redis Lua token bucket behind the same port) when it is not.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass


@dataclass
class _Bucket:
    tokens: float
    updated: float


class TokenBucketLimiter:
    def __init__(
        self,
        per_minute: int,
        burst: int,
        clock: Callable[[], float] = time.monotonic,
        max_keys: int = 100_000,
    ) -> None:
        self._rate = per_minute / 60.0
        self._burst = float(burst)
        self._clock = clock
        self._max_keys = max_keys
        self._buckets: dict[str, _Bucket] = {}
        self._lock = threading.Lock()

    def try_acquire(self, key: str) -> tuple[bool, float]:
        now = self._clock()
        with self._lock:
            bucket = self._buckets.get(key)
            if bucket is None:
                if len(self._buckets) >= self._max_keys:  # bound memory under key-spraying
                    self._buckets.clear()
                bucket = _Bucket(tokens=self._burst, updated=now)
                self._buckets[key] = bucket
            bucket.tokens = min(self._burst, bucket.tokens + (now - bucket.updated) * self._rate)
            bucket.updated = now
            if bucket.tokens >= 1.0:
                bucket.tokens -= 1.0
                return True, 0.0
            return False, round((1.0 - bucket.tokens) / self._rate, 2)
