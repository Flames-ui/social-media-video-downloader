"""Deprecated compatibility shim for the original PingTop handler.

PingTop is now the ``pingtop`` adapter in ``mtrends.platforms.registry``
(an og:video adapter). This wrapper keeps ``get_pingtop_video`` working with
the same return shape, but every fetch now goes through the SSRF-safe client
(validated redirects, private-network blocking, size limits).
"""
from __future__ import annotations

from typing import Optional

from mtrends.errors import AppError
from mtrends.platforms.registry import registry


async def get_pingtop_video(url: str) -> Optional[dict]:
    adapter = registry.get("pingtop")
    try:
        from mtrends.security.urls import validate_public_url
        page_url = await validate_public_url(url)
        final, d = await adapter._page(page_url)  # type: ignore[union-attr]
    except AppError:
        return None
    return {"video_url": d["video"], "thumbnail": d["thumbnail"], "title": d["title"], "platform": "pingtop"}
