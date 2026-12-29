"""yt-dlp backed adapters (one class, configured per platform)."""
from __future__ import annotations

import asyncio
import logging
import re
import shutil
import threading
from pathlib import Path
from typing import Optional

import yt_dlp
from yt_dlp.utils import DownloadCancelled, DownloadError, ExtractorError

from ..config import get_settings
from ..errors import AuthRequired, Cancelled, InvalidParameter, MediaUnavailable, ProcessingFailed, TooLarge, UnsupportedPlatform
from ..media.operations import MIME
from ..security.netguard import BlockedConnection, guarded
from .base import (DownloadRequest, DownloadResult, FormatOption, MediaMetadata, PlatformAdapter, ProgressCb,
                   SupportStatus)

log = logging.getLogger("mtrends.ytdlp")

QUALITIES = ("2160", "1440", "1080", "720", "480", "360", "240")
AUDIO_FORMATS = ("mp3", "m4a", "opus", "wav", "flac")
FORMAT_ID_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,40}(\+[A-Za-z0-9_.\-]{1,40})?$")



def _refuse_ffmpeg_network_download(self, filename, info_dict):  # pragma: no cover - exercised in tests via direct call
    """yt-dlp's HLS downloader can 'delegate' a stream to an ffmpeg child process, which would fetch
    URLs outside netguard. MTrends never needs that (live streams are refused), so it is disabled."""
    self.report_error("Network download through ffmpeg is disabled on this server.")
    return False


from yt_dlp.downloader.external import FFmpegFD as _FFmpegFD  # noqa: E402

_FFmpegFD.real_download = _refuse_ffmpeg_network_download  # type: ignore[method-assign]

# Analysis runs yt-dlp in threads; bound it so analyze spam can't eat the box.
_ANALYZE_SLOTS = threading.BoundedSemaphore(4)


class _SizeExceeded(Exception):
    pass


def _blocked_in_chain(exc: BaseException) -> bool:
    seen = 0
    cur: BaseException | None = exc
    while cur is not None and seen < 10:
        if isinstance(cur, BlockedConnection) or "blocked connection to a private" in str(cur).lower():
            return True
        nxt = getattr(cur, "exc_info", None)
        cur = (nxt[1] if nxt and len(nxt) > 1 and nxt[1] is not cur else None) or cur.__cause__ or cur.__context__
        seen += 1
    return False


def classify_error(exc: Exception) -> Exception:
    msg = str(exc)
    low = msg.lower()
    log.info("yt-dlp error: %s", msg[:500])
    if _blocked_in_chain(exc):
        from ..errors import BlockedURL
        return BlockedURL("This link leads to a private or reserved network address.")
    if "unsupported url" in low:
        return UnsupportedPlatform("This link is not a supported media page.")
    if "drm" in low:
        return MediaUnavailable("This media is DRM-protected and cannot be downloaded.", code="drm_protected")
    if any(k in low for k in ("private", "sign in", "log in", "login", "logged-in", "cookies", "authentication", "members-only", "confirm your age", "age-restricted")):
        return AuthRequired("This media is private or needs a signed-in account, so it cannot be downloaded.")
    if any(k in low for k in ("in your country", "geo restrict", "geo-restrict", "blocked it in your country")):
        return MediaUnavailable("This media is not available from our server's region.", code="geo_restricted")
    if "rate" in low and "limit" in low or "429" in low or "too many requests" in low:
        return MediaUnavailable("The platform is temporarily limiting requests. Try again later.", code="platform_rate_limited")
    if "max_filesize" in low or "larger than max-filesize" in low or "file is larger" in low:
        return TooLarge("The media is larger than the allowed download size.")
    if any(k in low for k in ("not available", "removed", "does not exist", "404", "unavailable", "no video formats", "no media", "no video could be found")):
        return MediaUnavailable("This media is unavailable or has been removed.")
    if "live" in low and "not" in low and "started" in low:
        return MediaUnavailable("This live stream has not started.")
    return MediaUnavailable("We could not read this media from the platform.", code="extraction_failed")


class _QuietLogger:
    """Route yt-dlp's own messages to our logger at debug level (it otherwise prints ERROR lines to stderr)."""
    def debug(self, msg):  # noqa: D401
        log.debug(msg)
    info = warning = debug

    def error(self, msg):
        log.debug(msg)


def _base_opts() -> dict:
    s = get_settings()
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "noplaylist": True,
        "playlist_items": "1",
        "no_color": True,
        "socket_timeout": 20,
        "retries": 3,
        "fragment_retries": 3,
        "extractor_retries": 2,
        "skip_unavailable_fragments": False,
        "restrictfilenames": True,
        "windowsfilenames": True,
        "noplaylist_items": True,
        "cachedir": False,
        "overwrites": True,
        "max_filesize": s.max_download_bytes,
        "allow_unplayable_formats": False,  # never touch DRM formats
        "logger": _QuietLogger(),
        # Network downloads stay inside Python (where netguard checks every connect): never hand a
        # URL to an ffmpeg/aria2c/curl child process, which would bypass the guard.
        "hls_prefer_native": True,
        "external_downloader": {"default": "native"},
        "concurrent_fragment_downloads": 1,
        "noprogress": True,
        "check_formats": False,
    }
    if s.ytdlp_cookies_file and Path(s.ytdlp_cookies_file).is_file():
        opts["cookiefile"] = s.ytdlp_cookies_file  # operator-provided, authorized account only
    if not s.allow_generic_extractor:
        opts["force_generic_extractor"] = False
    return opts


def _fmt_option(f: dict) -> Optional[FormatOption]:
    if f.get("has_drm"):
        return None
    vc = f.get("vcodec") or "none"
    ac = f.get("acodec") or "none"
    if vc == "none" and ac == "none":
        if f.get("ext") in ("mhtml",) or (f.get("format_note") or "").lower().startswith("storyboard"):
            return None
    kind = "video+audio" if vc != "none" and ac != "none" else ("video" if vc != "none" else "audio")
    if vc == "none" and ac == "none":
        kind = "video+audio"  # unknown codecs (common on direct mp4 / some extractors)
    return FormatOption(
        format_id=str(f.get("format_id")),
        ext=f.get("ext") or "",
        kind=kind,
        height=f.get("height"),
        width=f.get("width"),
        fps=f.get("fps"),
        vcodec=None if vc == "none" else vc,
        acodec=None if ac == "none" else ac,
        filesize=f.get("filesize") or f.get("filesize_approx"),
        abr=f.get("abr"),
        tbr=f.get("tbr"),
    )


def _qualities(formats: list[FormatOption]) -> list[str]:
    heights = sorted({f.height for f in formats if f.height and f.kind != "audio"}, reverse=True)
    q = []
    for h in heights:
        bucket = next((x for x in QUALITIES if h >= int(x) * 0.9), None)
        if bucket and bucket not in q:
            q.append(bucket)
    return q


class YtDlpAdapter(PlatformAdapter):
    extractor_prefixes: tuple[str, ...] = ()

    def __init__(self, *, id: str, name: str, domains: tuple[str, ...], status: SupportStatus, extractors: tuple[str, ...],
                 notes: str = "", auth_note: str = "", tool_slug: Optional[str] = None, last_verified: Optional[str] = None,
                 supports_audio: bool = True):
        self.id, self.name, self.domains, self.status = id, name, domains, status
        self.extractor_prefixes = tuple(e.lower() for e in extractors)
        self.notes, self.auth_note, self.tool_slug, self.last_verified = notes, auth_note, tool_slug, last_verified
        self.supports_audio = supports_audio

    # -------------------------------------------------------------- analyze
    def _check_extractor(self, info: dict) -> None:
        key = (info.get("extractor_key") or info.get("extractor") or "").lower()
        if key == "generic" and not get_settings().allow_generic_extractor:
            raise UnsupportedPlatform("This link is not a supported media page.")
        if self.extractor_prefixes and not any(key.startswith(p) for p in self.extractor_prefixes):
            log.warning("extractor mismatch for %s: %s", self.id, key)
            raise UnsupportedPlatform("This link is not a supported media page.")

    def _extract(self, url: str) -> dict:
        if not _ANALYZE_SLOTS.acquire(timeout=30):
            from ..errors import Busy
            raise Busy("The server is busy. Please try again shortly.")
        try:
            with guarded(), yt_dlp.YoutubeDL(_base_opts()) as ydl:
                info = ydl.extract_info(url, download=False)
        except (DownloadError, ExtractorError) as exc:
            raise classify_error(exc) from None
        finally:
            _ANALYZE_SLOTS.release()
        if not info:
            raise MediaUnavailable("We could not read this media from the platform.", code="extraction_failed")
        if info.get("_type") == "playlist":
            entries = [e for e in (info.get("entries") or []) if e]
            if not entries:
                raise MediaUnavailable("This link has no downloadable media.")
            info = entries[0]
        self._check_extractor(info)
        return info

    async def analyze(self, url: str) -> MediaMetadata:
        info = await asyncio.wait_for(asyncio.to_thread(self._extract, url), timeout=60)
        if info.get("is_live"):
            raise MediaUnavailable("Live streams cannot be downloaded while they are live.", code="live_stream")
        dur = info.get("duration")
        if dur and dur > get_settings().max_media_duration_seconds:
            raise TooLarge("This media is longer than the allowed maximum duration.")
        fmts = [o for o in (_fmt_option(f) for f in (info.get("formats") or [info])) if o]
        if not fmts and not info.get("url"):
            raise MediaUnavailable("No downloadable formats were found for this media.")
        thumbs = [t.get("url") for t in (info.get("thumbnails") or []) if t.get("url", "").startswith("http")]
        audio = any(f.acodec or f.kind != "video" for f in fmts)
        return MediaMetadata(
            platform=self.id,
            url=info.get("webpage_url") or url,
            title=info.get("title") or info.get("fulltitle") or "Untitled",
            id=info.get("id"),
            uploader=info.get("uploader") or info.get("channel"),
            description=(info.get("description") or "")[:1000] or None,
            duration=dur,
            thumbnail=info.get("thumbnail") or (thumbs[-1] if thumbs else None),
            thumbnails=thumbs[-5:],
            view_count=info.get("view_count"),
            like_count=info.get("like_count"),
            upload_date=info.get("upload_date"),
            is_live=bool(info.get("is_live")),
            formats=fmts,
            qualities=_qualities(fmts),
            audio_available=audio and self.supports_audio,
            extractor=info.get("extractor_key"),
        )

    # -------------------------------------------------------------- download
    def _format_selector(self, req: DownloadRequest) -> tuple[str, dict]:
        has_ffmpeg = shutil.which(get_settings().ffmpeg_bin) is not None
        extra: dict = {}
        if req.mode == "audio":
            if req.audio_format not in AUDIO_FORMATS:
                raise InvalidParameter(f"audio_format must be one of {', '.join(AUDIO_FORMATS)}.")
            if not has_ffmpeg:
                raise ProcessingFailed("Audio conversion is unavailable: FFmpeg is not installed on the server.")
            extra["postprocessors"] = [{"key": "FFmpegExtractAudio", "preferredcodec": req.audio_format,
                                        "preferredquality": "0" if req.audio_format in ("wav", "flac") else "192"}]
            safe = "[protocol!*=rtmp][protocol!*=rtsp][protocol!*=mms][protocol!=f4m][protocol!=ism]"
            return f"bestaudio{safe}/best{safe}", extra
        if req.format_id:
            if not FORMAT_ID_RE.match(req.format_id):
                raise InvalidParameter("Invalid format_id.")
            sel = req.format_id
        elif req.quality == "best":
            sel = "bv*+ba/b" if has_ffmpeg else "b"
        elif req.quality in QUALITIES:
            h = req.quality
            sel = f"bv*[height<={h}]+ba/b[height<={h}]/bv*+ba/b" if has_ffmpeg else f"b[height<={h}]/b"
        else:
            raise InvalidParameter(f"quality must be 'best' or one of {', '.join(QUALITIES)}.")
        # Only protocols yt-dlp downloads natively in Python (no rtmp/rtsp/mms/f4m handed to ffmpeg).
        safe = "[protocol!*=rtmp][protocol!*=rtsp][protocol!*=mms][protocol!=f4m][protocol!=ism]"
        sel = "/".join(_add_filter(part, safe) for part in sel.split("/"))
        if has_ffmpeg:
            extra["merge_output_format"] = "mp4/mkv"
            extra["format_sort"] = ["vcodec:h264", "acodec:aac", "ext:mp4:m4a"]
        return sel, extra

    def _download_sync(self, req: DownloadRequest, work_dir: Path, loop: asyncio.AbstractEventLoop,
                       on_progress: ProgressCb, cancel_flag: threading.Event) -> DownloadResult:
        s = get_settings()
        selector, extra = self._format_selector(req)
        state = {"part": 0, "seen": set()}

        def hook(d: dict) -> None:
            if cancel_flag.is_set():
                raise DownloadCancelled("cancelled")
            if d.get("status") == "downloading":
                fn = d.get("filename") or d.get("tmpfilename")
                if fn not in state["seen"]:
                    state["seen"].add(fn)
                    state["part"] = len(state["seen"])
                done = d.get("downloaded_bytes") or 0
                total = d.get("total_bytes") or d.get("total_bytes_estimate")
                if done > s.max_download_bytes or (total and d.get("total_bytes") and total > s.max_download_bytes):
                    raise _SizeExceeded()
                frac = (done / total) if total else None
                stage = "downloading" if state["part"] <= 1 else f"downloading part {state['part']}"
                asyncio.run_coroutine_threadsafe(_maybe_await(on_progress(frac, stage, done, total)), loop)
            elif d.get("status") == "finished":
                asyncio.run_coroutine_threadsafe(_maybe_await(on_progress(None, "finalizing", None, None)), loop)

        def pp_hook(d: dict) -> None:
            if cancel_flag.is_set():
                raise DownloadCancelled("cancelled")
            if d.get("status") == "started":
                asyncio.run_coroutine_threadsafe(_maybe_await(on_progress(None, "post-processing", None, None)), loop)

        opts = {
            **_base_opts(),
            **extra,
            "format": selector,
            "outtmpl": {"default": str(work_dir / "media.%(ext)s")},
            "paths": {"home": str(work_dir), "temp": str(work_dir)},
            "progress_hooks": [hook],
            "postprocessor_hooks": [pp_hook],
            "match_filter": yt_dlp.utils.match_filter_func(f"!is_live & duration <=? {s.max_media_duration_seconds}"),
        }
        try:
            with guarded(), yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(req.url, download=False)
                if not info:
                    raise MediaUnavailable("We could not read this media from the platform.")
                if info.get("_type") == "playlist":
                    entries = [e for e in (info.get("entries") or []) if e]
                    if not entries:
                        raise MediaUnavailable("This link has no downloadable media.")
                    info = entries[0]
                self._check_extractor(info)
                info = ydl.process_ie_result(info, download=True)
        except DownloadCancelled:
            raise Cancelled("The job was cancelled.") from None
        except _SizeExceeded:
            raise TooLarge("The media is larger than the allowed download size.") from None
        except (DownloadError, ExtractorError) as exc:
            if isinstance(getattr(exc, "exc_info", [None, None])[1], _SizeExceeded):
                raise TooLarge("The media is larger than the allowed download size.") from None
            if cancel_flag.is_set():
                raise Cancelled("The job was cancelled.") from None
            raise classify_error(exc) from None
        files = [p for p in work_dir.iterdir() if p.is_file() and p.name.startswith("media.") and not p.name.endswith((".part", ".ytdl", ".temp"))]
        if not files:
            raise MediaUnavailable("The platform did not return a downloadable file (it may exceed the size limit).")
        path = max(files, key=lambda p: p.stat().st_size)
        if path.stat().st_size > s.max_download_bytes:
            raise TooLarge("The media is larger than the allowed download size.")
        ext = path.suffix.lstrip(".").lower()
        return DownloadResult(path=path, title=info.get("title") or "media", ext=ext, mime=MIME.get(ext, "application/octet-stream"))

    async def download(self, req: DownloadRequest, work_dir: Path, *, on_progress: ProgressCb,
                       cancel_event: asyncio.Event) -> DownloadResult:
        if req.mode == "thumbnail":
            from .direct import stream_to_file
            meta = await self.analyze(req.url)
            if not meta.thumbnail:
                raise MediaUnavailable("This media has no thumbnail.")
            path, ext = await stream_to_file(meta.thumbnail, work_dir / "thumbnail", on_progress=on_progress,
                                             cancel_event=cancel_event, max_bytes=20 * 1024 * 1024, expect=("image",))
            return DownloadResult(path=path, title=meta.title, ext=ext, mime=MIME.get(ext, "application/octet-stream"))
        loop = asyncio.get_running_loop()
        flag = threading.Event()

        async def relay() -> None:
            await cancel_event.wait()
            flag.set()

        watcher = asyncio.ensure_future(relay())
        try:
            return await asyncio.to_thread(self._download_sync, req, work_dir, loop, on_progress, flag)
        finally:
            flag.set()  # stop the worker thread on cancel/timeout; harmless if finished
            watcher.cancel()


def _add_filter(part: str, flt: str) -> str:
    """Append a filter to every format in a selector piece like 'bv*[height<=720]+ba'."""
    return "+".join(p + flt for p in part.split("+"))


async def _maybe_await(r):
    if asyncio.iscoroutine(r):
        await r
