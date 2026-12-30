"""Platform adapter interface and capability vocabulary."""
from __future__ import annotations

import asyncio
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Awaitable, Callable, Optional
from urllib.parse import urlsplit


class SupportStatus(str, Enum):
    TESTED = "supported_tested"              # passed a live test on the date recorded
    LIMITED = "supported_with_limitations"   # works for some public content; known gaps
    AUTH_REQUIRED = "requires_authorized_authentication"
    OFFICIAL_API_ONLY = "official_api_only"
    EXPERIMENTAL = "experimental"            # implemented, not live-verified
    UNSUPPORTED = "unsupported"


@dataclass
class FormatOption:
    format_id: str
    ext: str
    kind: str  # video+audio | video | audio
    height: Optional[int] = None
    width: Optional[int] = None
    fps: Optional[float] = None
    vcodec: Optional[str] = None
    acodec: Optional[str] = None
    filesize: Optional[int] = None
    abr: Optional[float] = None
    tbr: Optional[float] = None


@dataclass
class MediaMetadata:
    platform: str
    url: str
    title: str
    id: Optional[str] = None
    uploader: Optional[str] = None
    description: Optional[str] = None
    duration: Optional[float] = None
    thumbnail: Optional[str] = None
    thumbnails: list[str] = field(default_factory=list)
    view_count: Optional[int] = None
    like_count: Optional[int] = None
    upload_date: Optional[str] = None
    is_live: bool = False
    formats: list[FormatOption] = field(default_factory=list)
    qualities: list[str] = field(default_factory=list)
    audio_available: bool = False
    extractor: Optional[str] = None


ProgressCb = Callable[[Optional[float], str, Optional[int], Optional[int]], Awaitable[None] | None]


@dataclass
class DownloadRequest:
    url: str
    mode: str = "video"          # video | audio | thumbnail
    quality: str = "best"        # best | 2160 | 1440 | 1080 | 720 | 480 | 360 | 240
    audio_format: str = "mp3"
    format_id: Optional[str] = None
    # Formats already tried whose file failed verification; the next attempt picks a different one
    # (another quality, or the same quality from another CDN, as TikTok offers).
    avoid_formats: tuple[str, ...] = ()


@dataclass
class DownloadResult:
    path: Path
    title: str
    ext: str
    mime: str
    format_id: Optional[str] = None  # yt-dlp's chosen format (e.g. "137+140"), when known


class PlatformAdapter(ABC):
    id: str
    name: str
    domains: tuple[str, ...] = ()
    status: SupportStatus = SupportStatus.EXPERIMENTAL
    last_verified: Optional[str] = None
    notes: str = ""
    auth_note: str = ""
    tool_slug: Optional[str] = None
    supports_audio: bool = True
    supports_thumbnail: bool = True

    def matches(self, url: str) -> bool:
        host = (urlsplit(url).hostname or "").lower()
        return any(host == d or host.endswith("." + d) for d in self.domains)

    @abstractmethod
    async def analyze(self, url: str) -> MediaMetadata: ...

    @abstractmethod
    async def download(self, req: DownloadRequest, work_dir: Path, *, on_progress: ProgressCb,
                       cancel_event: asyncio.Event) -> DownloadResult: ...

    def describe(self) -> dict:
        return {
            "id": self.id,
            "name": self.name,
            "domains": list(self.domains),
            "status": self.status.value,
            "last_verified": self.last_verified,
            "downloadable": self.status not in (SupportStatus.UNSUPPORTED, SupportStatus.OFFICIAL_API_ONLY),
            "audio": self.supports_audio,
            "thumbnail": self.supports_thumbnail,
            "notes": self.notes,
            "authentication": self.auth_note or None,
            "tool_page": f"/tools/{self.tool_slug}" if self.tool_slug else None,
        }
