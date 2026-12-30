"""yt-dlp backed adapters (one class, configured per platform)."""
from __future__ import annotations

import asyncio
import logging
import re
import shutil
import threading
from pathlib import Path
from typing import Callable, Optional

import yt_dlp
from yt_dlp.utils import DownloadCancelled, DownloadError, ExtractorError

from ..config import get_settings
from ..errors import AuthRequired, Cancelled, InvalidParameter, MediaUnavailable, ProcessingFailed, TooLarge, UnsupportedPlatform
from ..media.operations import MIME
from ..security import curlguard
from ..security.netguard import BlockedConnection, guarded
from .base import (DownloadRequest, DownloadResult, FormatOption, MediaMetadata, PlatformAdapter, ProgressCb,
                   SupportStatus)

log = logging.getLogger("mtrends.ytdlp")

QUALITIES = ("2160", "1440", "1080", "720", "480", "360", "240")
AUDIO_FORMATS = ("mp3", "m4a", "opus", "wav", "flac")
MAX_FORMATS = 100
FORMAT_ID_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,40}(\+[A-Za-z0-9_.\-]{1,40})?$")



def _refuse_ffmpeg_network_download(self, filename, info_dict):  # pragma: no cover - exercised in tests via direct call
    """yt-dlp's HLS downloader can 'delegate' a stream to an ffmpeg child process, which would fetch
    URLs outside netguard. MTrends never needs that (live streams are refused), so it is disabled."""
    self.report_error("Network download through ffmpeg is disabled on this server.")
    return False


from yt_dlp.downloader.external import FFmpegFD as _FFmpegFD  # noqa: E402

_FFmpegFD.real_download = _refuse_ffmpeg_network_download  # type: ignore[method-assign]

# Browser-impersonation requests (curl_cffi, native sockets) go through the guarded local proxy.
IMPERSONATION_AVAILABLE = curlguard.install()

# Analysis runs yt-dlp in threads; bound it so analyze spam can't eat the box. Each extraction can hold
# several MB of metadata, so small hosts keep this low (ANALYZE_CONCURRENCY, default 2).
_ANALYZE_SLOTS = threading.BoundedSemaphore(get_settings().analyze_concurrency)


def _pp_preexec():
    from ..media.ffmpeg import subprocess_limits
    return subprocess_limits(get_settings().job_timeout_seconds)


# yt-dlp's FFmpeg post-processors (merging video+audio, audio extraction) start their own ffmpeg children.
# Track them per job so cancellation/timeout/shutdown terminates them, and apply the same rlimits.
from ..media import procs as _procs  # noqa: E402

_procs.install_ytdlp_tracking(_pp_preexec, [])

# How long a cancelled download may take to notice the cancel flag (checked on every received chunk;
# socket_timeout bounds a stalled read) before its work directory is released anyway.
THREAD_STOP_GRACE = 25.0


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
    if "not a bot" in low:
        # yt-dlp's bot-check text also says "Sign in ... cookies ... authentication", so it must be matched
        # before the private/sign-in branch or a public video is reported as private.
        return MediaUnavailable(
            "YouTube is refusing downloads from this server (bot verification). Try another video host for now.",
        )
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


_HTTP_STATUS_RE = re.compile(r"HTTP Error (\d{3})")
_REASONS = (  # (substring in yt-dlp's message, safe public reason token)
    ("not a bot", "bot_check"), ("unable to download webpage", "webpage_fetch_failed"),
    ("unable to download json", "api_fetch_failed"), ("unable to download", "fetch_failed"),
    ("unable to extract", "page_layout_changed"), ("no video could be found", "no_video_in_post"),
    ("drm", "drm"), ("timed out", "timeout"), ("ssl", "tls_error"), ("connection", "connection_error"),
    ("geo", "geo_restricted"), ("in your country", "geo_restricted"), ("forbidden", "forbidden"),
    ("no video formats", "no_formats"), ("requested format is not available", "format_unavailable"),
    (" said:", "platform_error"), ("unable to", "fetch_failed"),
)
_EXTRACTOR_RE = re.compile(r"\[([A-Za-z][A-Za-z0-9:_]{1,30})\]")
_PLATFORM_CODE_RE = re.compile(r"\b(DM\d{3})\b")


def upstream_hint(msg: str) -> dict:
    """A short, safe summary of why the platform refused (HTTP status + reason token), never the raw message,
    so operators can tell an IP block from a broken extractor without server logs."""
    low = msg.lower()
    out: dict = {}
    m = _HTTP_STATUS_RE.search(msg)
    if m:
        out["upstream_status"] = int(m.group(1))
    reason = next((tok for key, tok in _REASONS if key in low), None)
    out["upstream_reason"] = reason or "unclassified"
    m = _EXTRACTOR_RE.search(msg)
    if m:
        out["extractor"] = m.group(1)
    m = _PLATFORM_CODE_RE.search(msg)
    if m:
        out["upstream_code"] = m.group(1)
    return out


def classify_with_hint(exc: Exception) -> Exception:
    err = classify_error(exc)
    if hasattr(err, "details"):
        err.details = {**(getattr(err, "details", None) or {}), **upstream_hint(str(exc))}
    return err


_VIMEO_PAGE_RE = re.compile(
    r"^https?://(?:www\.)?vimeo\.com/(?:channels/[\w-]+/|groups/[\w-]+/videos/|showcase/\d+/video/)?(\d{3,12})(?:/([0-9a-f]{6,20}))?/?(?:[?#].*)?$")


def vimeo_player_url(url: str) -> str:
    """vimeo.com/<id>[/<hash>] -> player.vimeo.com/video/<id>[?h=<hash>].

    Since late 2026 yt-dlp's vimeo.com page route needs a logged-in session, while the public embed player
    still serves embeddable public videos anonymously (the route cobalt and similar tools use). Privacy,
    domain restrictions and DRM are enforced by Vimeo on the player too: DRM streams are still refused."""
    m = _VIMEO_PAGE_RE.match(url)
    if not m:
        return url
    vid, h = m.groups()
    return f"https://player.vimeo.com/video/{vid}" + (f"?h={h}" if h else "")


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
        # Post-processing FFmpeg: thread cap (CPU/memory), no stats spam, errors only (bounded output).
        "postprocessor_args": {"ffmpeg": ["-threads", str(s.ffmpeg_threads), "-nostats", "-loglevel", "error"]},
        "lazy_playlist": True,
    }
    if s.youtube_player_clients:
        opts["extractor_args"] = {"youtube": {"player_client": list(s.youtube_player_clients)}}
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
                 supports_audio: bool = True, rewrite_url: Optional[Callable[[str], str]] = None,
                 impersonate: bool = False):
        self.id, self.name, self.domains, self.status = id, name, domains, status
        self.extractor_prefixes = tuple(e.lower() for e in extractors)
        self.notes, self.auth_note, self.tool_slug, self.last_verified = notes, auth_note, tool_slug, last_verified
        self.supports_audio = supports_audio
        self.rewrite_url = rewrite_url or (lambda u: u)
        # Browser impersonation (curl_cffi) only where a live test showed it helps. Elsewhere it can hurt:
        # Vimeo's player answers 403 to yt-dlp's impersonated request but serves the plain one.
        self.impersonate = impersonate

    def _ydl(self, opts: dict) -> "yt_dlp.YoutubeDL":
        ydl = yt_dlp.YoutubeDL(opts)
        if not self.impersonate:
            # Without the curl_cffi handler yt-dlp behaves exactly as when curl_cffi is not installed.
            director = getattr(ydl, "_request_director", None)
            if director is not None:
                director.handlers.pop("CurlCFFI", None)
        return ydl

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
            with guarded(), self._ydl(_base_opts()) as ydl:
                info = ydl.extract_info(self.rewrite_url(url), download=False)
        except (DownloadError, ExtractorError) as exc:
            raise classify_with_hint(exc) from None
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
        fmts = fmts[-MAX_FORMATS:]  # yt-dlp orders worst -> best; keep the best ones, bounded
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
        for fid in req.avoid_formats:
            if FORMAT_ID_RE.match(fid):
                safe += "".join(f"[format_id!={part}]" for part in fid.split("+"))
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
            with guarded(), self._ydl(opts) as ydl:
                info = ydl.extract_info(self.rewrite_url(req.url), download=False)
                if not info:
                    raise MediaUnavailable("We could not read this media from the platform.")
                if info.get("_type") == "playlist":
                    entries = [e for e in (info.get("entries") or []) if e]
                    if not entries:
                        raise MediaUnavailable("This link has no downloadable media.")
                    info = entries[0]
                self._check_extractor(info)
                # Reject before any byte is downloaded whenever the metadata is reliable.
                if info.get("is_live"):
                    raise MediaUnavailable("Live streams cannot be downloaded while they are live.", code="live_stream")
                dur = info.get("duration")
                if dur and dur > s.max_media_duration_seconds:
                    raise TooLarge("This media is longer than the allowed maximum duration.", code="too_long")
                _check_known_size(info, s.max_download_bytes, req.mode)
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
            raise classify_with_hint(exc) from None
        files = [p for p in work_dir.iterdir() if p.is_file() and p.name.startswith("media.") and not p.name.endswith((".part", ".ytdl", ".temp"))]
        if not files:
            raise MediaUnavailable("The platform did not return a downloadable file (it may exceed the size limit).")
        path = max(files, key=lambda p: p.stat().st_size)
        if path.stat().st_size > s.max_download_bytes:
            raise TooLarge("The media is larger than the allowed download size.")
        ext = path.suffix.lstrip(".").lower()
        return DownloadResult(path=path, title=info.get("title") or "media", ext=ext, mime=MIME.get(ext, "application/octet-stream"),
                              format_id=str(info.get("format_id")) if info.get("format_id") else None)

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
        worker = asyncio.ensure_future(asyncio.to_thread(self._download_sync, req, work_dir, loop, on_progress, flag))
        try:
            return await asyncio.shield(worker)
        except BaseException:
            # Cancelled, timed out or failed: stop the thread and its ffmpeg children, and wait for the thread
            # to let go of the work directory before the caller deletes it.
            flag.set()
            job = _procs.current_job.get()
            if job:
                await _procs.terminate(job, get_settings().process_kill_grace_seconds)
            if not worker.done():
                try:
                    await asyncio.wait_for(asyncio.shield(worker), timeout=THREAD_STOP_GRACE)
                except BaseException:  # noqa: BLE001 - the primary error is propagating
                    pass
            raise
        finally:
            flag.set()  # stop the worker thread on cancel/timeout; harmless if finished
            watcher.cancel()


def _check_known_size(info: dict, max_bytes: int, mode: str) -> None:
    """Refuse media whose every candidate format is reliably known to exceed the size limit.

    Only exact ``filesize`` values count (``filesize_approx`` is often wrong), and only when all formats
    report one: otherwise yt-dlp's max_filesize check and the byte counter in the progress hook still
    stop the download as soon as the limit is crossed.
    """
    fmts = [f for f in (info.get("formats") or [info]) if not f.get("has_drm")]
    if mode == "audio":
        fmts = [f for f in fmts if (f.get("acodec") or "none") != "none"] or fmts
    sizes = [f.get("filesize") for f in fmts]
    if sizes and all(isinstance(x, (int, float)) and x > 0 for x in sizes) and min(sizes) > max_bytes:
        raise TooLarge("The media is larger than the allowed download size.")


def _add_filter(part: str, flt: str) -> str:
    """Append a filter to every format in a selector piece like 'bv*[height<=720]+ba'."""
    return "+".join(p + flt for p in part.split("+"))


async def _maybe_await(r):
    if asyncio.iscoroutine(r):
        await r
