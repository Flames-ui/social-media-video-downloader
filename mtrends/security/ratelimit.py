"""In-memory sliding-window rate limiter keyed by client IP.

Suitable for a single-process deployment. With several API processes, put the
limit at the reverse proxy (see DEPLOYMENT.md) or swap this for a shared store.
"""
from __future__ import annotations

import ipaddress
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


def _valid_ip(value: str) -> str | None:
    v = value.strip().strip('"')
    if v.startswith("[") and "]" in v:  # [IPv6]:port
        v = v[1:v.index("]")]
    elif v.count(":") == 1:  # IPv4:port
        v = v.split(":", 1)[0]
    try:
        return str(ipaddress.ip_address(v))
    except ValueError:
        return None


def client_ip(request: Request) -> str:
    """The address of the real client.

    Without TRUST_PROXY_HEADERS the TCP peer is used and forwarded headers are
    ignored. With it, the address is taken from the RIGHT of X-Forwarded-For:
    each of the TRUSTED_PROXY_HOPS proxies appends the address it received the
    request from, so entries further left were written by the client and can be
    forged. Taking the left-most entry (the previous behaviour) let any client
    pick its own rate-limit key.
    """
    settings = get_settings()
    peer = request.client.host if request.client else "unknown"
    if not settings.trust_proxy_headers:
        return peer
    hops = [h for h in (x.strip() for x in ",".join(request.headers.getlist("x-forwarded-for")).split(",")) if h]
    if hops:
        idx = len(hops) - settings.trusted_proxy_hops
        candidate = hops[max(0, idx)]
        ip = _valid_ip(candidate)
        if ip:
            return ip
    real = _valid_ip(request.headers.get("x-real-ip", ""))
    return real or peer


def request_scheme_host(request: Request) -> str:
    """Public base URL of this API as seen by the client (used when PUBLIC_BASE_URL is unset)."""
    settings = get_settings()
    scheme = request.url.scheme
    host = request.headers.get("host") or request.url.netloc
    if settings.trust_proxy_headers:
        proto = request.headers.get("x-forwarded-proto", "").split(",")[-1].strip().lower()
        if proto in ("http", "https"):
            scheme = proto
        fwd_host = request.headers.get("x-forwarded-host", "").split(",")[-1].strip()
        if fwd_host and all(c.isalnum() or c in ".-:[]" for c in fwd_host):
            host = fwd_host
    if not all(c.isalnum() or c in ".-:[]" for c in host):
        host = request.url.netloc
    return f"{scheme}://{host}"


def rate_limit(request: Request) -> None:
    s = get_settings()
    limiter.hit(f"req:{client_ip(request)}", s.rate_limit_per_minute, 60)


def job_rate_limit(request: Request) -> None:
    s = get_settings()
    ip = client_ip(request)
    limiter.hit(f"req:{ip}", s.rate_limit_per_minute, 60)
    limiter.hit(f"job:{ip}", s.rate_limit_jobs_per_hour, 3600)


def poll_rate_limit(request: Request) -> None:
    """Generous separate bucket for job status polling (frontends poll every 1-2 s)."""
    s = get_settings()
    limiter.hit(f"poll:{client_ip(request)}", s.poll_rate_limit_per_minute, 60)
