"""Adapters that fetch over our own SSRF-safe HTTP client.

* DirectMediaAdapter: a URL that points straight at a media file.
* OpenGraphVideoAdapter: share pages exposing an ``og:video`` tag (PingTop).
"""
from __future__ import annotations

import asyncio
import html as htmlmod
import re
from pathlib import Path
from typing import Optional
from urllib.parse import urljoin, urlsplit

import httpx

from ..config import get_settings
from ..errors import Cancelled, InvalidParameter, MediaUnavailable, TooLarge, UnsupportedPlatform
from ..media.operations import MIME
from ..security.files import SNIFF_BYTES, clean_title, sniff_family
from ..security.urls import safe_get_text, safe_stream
from .base import DownloadRequest, DownloadResult, MediaMetadata, PlatformAdapter, ProgressCb, SupportStatus

MEDIA_EXTS = {"mp4", "m4v", "mov", "webm", "mkv", "mp3", "m4a", "wav", "flac", "ogg", "opus", "aac"}
CT_EXT = {"video/mp4": "mp4", "video/webm": "webm", "video/quicktime": "mov", "video/x-matroska": "mkv",
          "audio/mpeg": "mp3", "audio/mp4": "m4a", "audio/wav": "wav", "audio/x-wav": "wav", "audio/flac": "flac",
          "audio/ogg": "ogg", "audio/aac": "aac", "image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}


async def stream_to_file(url: str, dest_stem: Path, *, on_progress: Optional[ProgressCb], cancel_event: Optional[asyncio.Event],
                         max_bytes: int, expect: tuple[str, ...] = ("video", "audio"), referer: Optional[str] = None) -> tuple[Path, str]:
    """Download url to dest_stem.<ext>, validating type and size while streaming."""
    headers = {"Referer": referer} if referer else None
    async with safe_stream(url, timeout=60, headers=headers) as resp:
        if resp.status_code >= 400:
            raise MediaUnavailable(f"The media server returned an error ({resp.status_code}).")
        ctype = resp.headers.get("content-type", "").split(";")[0].strip().lower()
        length = int(resp.headers.get("content-length") or 0) or None
        if length and length > max_bytes:
            raise TooLarge("The media is larger than the allowed download size.")
        ext = CT_EXT.get(ctype) or Path(urlsplit(str(resp.url)).path).suffix.lstrip(".").lower()
        # The extension becomes part of a stored file name: only accept known media extensions.
        allowed = MEDIA_EXTS | {"jpg", "jpeg", "png", "webp", "gif"}
        if ext not in allowed:
            ext = {"video": "mp4", "audio": "mp3", "image": "jpg"}.get(expect[0], "bin")
        tmp = dest_stem.with_suffix(".part")
        total = 0
        head = b""
        sniffed = False
        with open(tmp, "wb") as fh:
            async for chunk in resp.aiter_bytes(256 * 1024):
                if cancel_event is not None and cancel_event.is_set():
                    raise Cancelled("The job was cancelled.")
                if not sniffed:
                    head += chunk[:SNIFF_BYTES]
                    if len(head) >= SNIFF_BYTES:
                        sniffed = True
                        if sniff_family(head) not in expect:
                            raise MediaUnavailable("The link did not return a media file.")
                total += len(chunk)
                if total > max_bytes:
                    raise TooLarge("The media is larger than the allowed download size.")
                fh.write(chunk)
                if on_progress:
                    r = on_progress(total / length if length else None, "downloading", total, length)
                    if asyncio.iscoroutine(r):
                        await r
        if total == 0:
            raise MediaUnavailable("The media server returned an empty file.")
        if not sniffed and sniff_family(head) not in expect:  # file shorter than SNIFF_BYTES
            raise MediaUnavailable("The link did not return a media file.")
        final = dest_stem.with_suffix("." + ext)
        tmp.rename(final)
        return final, ext


class DirectMediaAdapter(PlatformAdapter):
    id = "direct"
    name = "Direct media link"
    status = SupportStatus.TESTED
    last_verified = "2026-12-30"  # production test: .mp4 and .mp3 links passed
    notes = "Public URLs that point straight at an audio/video file (e.g. .mp4, .mp3). Type is verified from the file's bytes."
    supports_thumbnail = False
    tool_slug = "direct-video-downloader"

    def matches(self, url: str) -> bool:
        if not get_settings().allow_direct_media_urls:
            return False
        ext = Path(urlsplit(url).path).suffix.lstrip(".").lower()
        return ext in MEDIA_EXTS

    async def analyze(self, url: str) -> MediaMetadata:
        name = Path(urlsplit(url).path).name or "media"
        ext = Path(name).suffix.lstrip(".").lower()
        return MediaMetadata(platform=self.id, url=url, title=Path(name).stem, extractor="direct",
                             audio_available=True, qualities=[], formats=[])

    async def download(self, req: DownloadRequest, work_dir: Path, *, on_progress: ProgressCb, cancel_event: asyncio.Event) -> DownloadResult:
        if req.mode == "thumbnail":
            raise InvalidParameter("Direct media links have no thumbnail.")
        path, ext = await stream_to_file(req.url, work_dir / "media", on_progress=on_progress, cancel_event=cancel_event,
                                         max_bytes=get_settings().max_download_bytes)
        return DownloadResult(path=path, title=Path(urlsplit(req.url).path).stem or "media", ext=ext, mime=MIME.get(ext, "application/octet-stream"))


_META = r'<meta[^>]+(?:property|name)=["\']{key}["\'][^>]+content=["\']([^"\']+)["\']|<meta[^>]+content=["\']([^"\']+)["\'][^>]+(?:property|name)=["\']{key}["\']'


def og(html: str, key: str) -> Optional[str]:
    m = re.search(_META.format(key=re.escape(key)), html, re.I)
    if not m:
        return None
    return htmlmod.unescape(m.group(1) or m.group(2)).strip()


class OpenGraphVideoAdapter(PlatformAdapter):
    """Pages that publish their public video via og:video (no login, no bypass)."""

    def __init__(self, *, id: str, name: str, domains: tuple[str, ...], notes: str = "", status: SupportStatus = SupportStatus.EXPERIMENTAL):
        self.id, self.name, self.domains, self.notes, self.status = id, name, domains, notes, status

    async def _page(self, url: str) -> tuple[str, dict]:
        final, html = await safe_get_text(url)
        video = og(html, "og:video:secure_url") or og(html, "og:video:url") or og(html, "og:video")
        if not video:
            raise MediaUnavailable("This page does not publish a downloadable video.")
        return final, {
            "video": urljoin(final, video),
            "title": og(html, "og:title") or (re.search(r"<title>([^<]{1,200})</title>", html) or [None, None])[1] or f"{self.name} video",
            "thumbnail": og(html, "og:image"),
            "description": og(html, "og:description"),
        }

    async def analyze(self, url: str) -> MediaMetadata:
        final, d = await self._page(url)
        return MediaMetadata(platform=self.id, url=final, title=htmlmod.unescape(d["title"]), thumbnail=d["thumbnail"],
                             thumbnails=[d["thumbnail"]] if d["thumbnail"] else [], description=d["description"],
                             audio_available=True, extractor="opengraph")

    async def download(self, req: DownloadRequest, work_dir: Path, *, on_progress: ProgressCb, cancel_event: asyncio.Event) -> DownloadResult:
        final, d = await self._page(req.url)
        if req.mode == "thumbnail":
            if not d["thumbnail"]:
                raise MediaUnavailable("This page has no thumbnail.")
            path, ext = await stream_to_file(d["thumbnail"], work_dir / "thumbnail", on_progress=on_progress, cancel_event=cancel_event,
                                             max_bytes=20 * 1024 * 1024, expect=("image",), referer=final)
        else:
            path, ext = await stream_to_file(d["video"], work_dir / "media", on_progress=on_progress, cancel_event=cancel_event,
                                             max_bytes=get_settings().max_download_bytes, referer=final)
        return DownloadResult(path=path, title=d["title"], ext=ext, mime=MIME.get(ext, "application/octet-stream"))
