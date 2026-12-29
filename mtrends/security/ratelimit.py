"""In-memory sliding-window rate limiter keyed by client IP.

Suitable for a single-process deployment. With several API processes, put the
limit at the reverse proxy (see DEPLOYMENT.md) or swap this for a shared store.
"""
from __future__ import annotations

import threading
import time
from collections import defaultdict, deque

from fastapi import Request

from ..config import get_settings
from ..errors import RateLimited


class SlidingWindowLimiter:
    def __init__(self) -> None:
        self._hits: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def hit(self, key: str, limit: int, window: float) -> None:
        if limit <= 0:
            return
        now = time.monotonic()
        with self._lock:
            q = self._hits[key]
            while q and q[0] <= now - window:
                q.popleft()
            if len(q) >= limit:
                retry = max(1, int(window - (now - q[0])))
                raise RateLimited("Too many requests. Please slow down.", details={"retry_after": retry})
            q.append(now)
            if len(self._hits) > 50_000:  # bound memory
                for k in [k for k, v in self._hits.items() if not v][:10_000]:
                    self._hits.pop(k, None)

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()


limiter = SlidingWindowLimiter()


def client_ip(request: Request) -> str:
    settings = get_settings()
    if settings.trust_proxy_headers:
        fwd = request.headers.get("x-forwarded-for", "")
        if fwd:
            return fwd.split(",")[0].strip()[:64]
        real = request.headers.get("x-real-ip")
        if real:
            return real.strip()[:64]
    return request.client.host if request.client else "unknown"


def rate_limit(request: Request) -> None:
    s = get_settings()
    limiter.hit(f"req:{client_ip(request)}", s.rate_limit_per_minute, 60)


def job_rate_limit(request: Request) -> None:
    s = get_settings()
    ip = client_ip(request)
    limiter.hit(f"req:{ip}", s.rate_limit_per_minute, 60)
    limiter.hit(f"job:{ip}", s.rate_limit_jobs_per_hour, 3600)
