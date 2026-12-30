"""Response wrapper that runs a callback once the response has been fully sent, or the client went away.

Used so a file is never deleted while it is still being streamed: the job manager counts open streams
per job and expiry/cleanup waits for them to finish.
"""
from __future__ import annotations

import logging
from typing import Callable

from starlette.responses import Response

log = logging.getLogger("mtrends.streaming")


class LifecycleResponse(Response):
    def __init__(self, inner: Response, on_close: Callable[[], None]):  # noqa: D107 - no super().__init__: we delegate
        self._inner = inner
        self._on_close = on_close
        self._closed = False
        self.status_code = inner.status_code
        self.raw_headers = inner.raw_headers
        self.background = None
        self.media_type = getattr(inner, "media_type", None)

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            try:
                self._on_close()
            except Exception:  # pragma: no cover - never let cleanup break the response
                log.exception("response close callback failed")

    async def __call__(self, scope, receive, send) -> None:
        try:
            await self._inner(scope, receive, send)
        finally:
            self.close()

    def __del__(self):  # a response FastAPI never sent (e.g. exception after creation) still releases
        try:
            self.close()
        except Exception:  # pragma: no cover
            pass
