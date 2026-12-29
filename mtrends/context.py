"""Per-request context shared with code that has no Request object (response envelopes, logs)."""
from __future__ import annotations

from contextvars import ContextVar
from typing import Optional

request_id_var: ContextVar[Optional[str]] = ContextVar("mtrends_request_id", default=None)


def current_request_id() -> Optional[str]:
    return request_id_var.get()
