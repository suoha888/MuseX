"""A tiny token bucket, one per host.

Endpoints that are polite stay polite even when six legs run at once: the
bucket is shared, so concurrency never turns into a burst against a volunteer
instance.
"""
from __future__ import annotations

import threading
import time
from typing import Dict

DEFAULT_RATE = 5.0     # requests per second
DEFAULT_BURST = 4.0


class Bucket:
    def __init__(self, rate: float = DEFAULT_RATE, burst: float = DEFAULT_BURST):
        self.rate = max(0.01, rate)
        self.burst = max(1.0, burst)
        self.tokens = self.burst
        self.updated = time.monotonic()
        self._lock = threading.Lock()

    def acquire(self, budget: float = 5.0) -> bool:
        """Block until a token is available or `budget` seconds pass.

        Returns False when the wait was cut short, so the caller can mark the
        result partial rather than hang.
        """
        deadline = time.monotonic() + budget
        while True:
            with self._lock:
                now = time.monotonic()
                self.tokens = min(self.burst, self.tokens + (now - self.updated) * self.rate)
                self.updated = now
                if self.tokens >= 1.0:
                    self.tokens -= 1.0
                    return True
                wait = (1.0 - self.tokens) / self.rate
            if time.monotonic() + wait > deadline:
                return False
            time.sleep(min(wait, 0.25))


_buckets: Dict[str, Bucket] = {}
_lock = threading.Lock()


def bucket_for(host: str, rate: float = DEFAULT_RATE, burst: float = DEFAULT_BURST) -> Bucket:
    with _lock:
        b = _buckets.get(host)
        if b is None:
            b = Bucket(rate, burst)
            _buckets[host] = b
        return b
