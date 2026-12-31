"""Versioned public API: /api/v1/..."""
from __future__ import annotations

import dataclasses

import asyncio
import logging
import hmac
import re
import time
import zipfile
from dataclasses import asdict
from pathlib import Path
from typing import Awaitable, Callable, Optional

from fastapi import APIRouter, Depends, File, Form, Query, Request, UploadFile
from fastapi.responses import JSONResponse

from ..config import get_settings
from ..context import current_request_id
from ..errors import AppError, InvalidParameter, NotFound, ProcessingFailed
from ..jobs.manager import JobContext, JobManager
from ..media import operations as ops
from ..media.ffmpeg import MediaInfo
from ..media.verify import verify_download
from ..platforms.base import DownloadRequest
from ..platforms.registry import registry
from ..security.files import clean_title
from ..security.ratelimit import client_ip, job_rate_limit, poll_rate_limit, rate_limit
from ..security.signing import token_state, verify_token
from ..security.urls import validate_public_url
from ..storage import get_storage
from .deps import get_manager
from .schemas import AnalyzeRequest, DownloadRequestModel, ErrorResponse
from .streaming import LifecycleResponse
from .uploads import resolve_source
from .views import job_view

log = logging.getLogger("mtrends.api")
router = APIRouter(prefix="/api/v1", responses={400: {"model": ErrorResponse}, 404: {"model": ErrorResponse},
                                                413: {"model": ErrorResponse}, 415: {"model": ErrorResponse},
                                                422: {"model": ErrorResponse}, 429: {"model": ErrorResponse},
                                                503: {"model": ErrorResponse}})


def ok(data, status: int = 200) -> JSONResponse:
    return JSONResponse({"success": True, "data": data, "request_id": current_request_id()}, status_code=status)


# ------------------------------------------------------------------ catalog

def _f(name, type, *, required=False, default=None, enum=None, min=None, max=None, unit=None, help=None):
    """One form field the frontend can render without hardcoding: types are string, integer, number, file, files."""
    d = {"name": name, "type": type, "required": required}
    for k, v in (("default", default), ("enum", enum), ("min", min), ("max", max), ("unit", unit), ("help", help)):
        if v is not None:
            d[k] = v
    return d


AUDIO_FMT_ENUM = ["mp3", "aac", "m4a", "wav", "flac", "ogg", "opus"]
BITRATE_ENUM = [64, 96, 128, 160, 192, 256, 320]
IMAGE_FMT_ENUM = ["jpg", "png", "webp"]
# Input source for tools that accept one file: an upload, or the signed output of an earlier job (chaining).
SOURCE_FIELDS = [
    _f("file", "file", help="Upload. Omit when chaining from an earlier job."),
    _f("source_job_id", "string", help="Chain: job_id of a finished job."),
    _f("source_output", "string", help="Chain: outputs[].name of that job."),
    _f("source_token", "string", help="Chain: outputs[].token of that output."),
]
# Every tool below has an automated test that runs it on a real file and checks the result with ffprobe
# (tests/test_tools.py, tests/test_hardening.py). Status values: implemented_tested,
# implemented_with_limitations, experimental, unsupported.
TESTED, LIMITED = "implemented_tested", "implemented_with_limitations"


def _t(id, name, category, method, path, input, outputs, options, endpoint=None, sync=False, fields=None, status=TESTED,
       limitations=None, accepts=None, source=True):
    return {"id": id, "name": name, "category": category, "method": method, "path": path,
            "endpoint": endpoint or f"{method} {path}", "input": input, "async_job": not sync,
            "outputs": outputs, "options": options, "status": status, "limitations": limitations,
            "accepts": accepts or [], "content_type": "application/json" if not source else "multipart/form-data",
            "fields": [*(SOURCE_FIELDS if source else []), *(fields or [])]}


_SRC = "file (multipart) or source_job_id+source_output+source_token"
_V, _A, _I = ["video"], ["video", "audio"], ["image"]
_QUALITY = ["best", "2160", "1440", "1080", "720", "480", "360", "240"]
TOOLS = [
    _t("video-downloader", "Video Downloader", "download", "POST", "/api/v1/media/download", "url", ["video"],
       {"mode": "video", "quality": "best|2160|1440|1080|720|480|360|240", "format_id": "from /media/analyze"}, source=False,
       fields=[_f("url", "string", required=True), _f("mode", "string", default="video", enum=["video"]),
               _f("quality", "string", default="best", enum=_QUALITY),
               _f("format_id", "string", help="Optional: a formats[].format_id from /media/analyze")],
       limitations="Depends on the platform; see GET /api/v1/platforms for each platform's status."),
    _t("video-to-mp3", "Video to MP3", "download", "POST", "/api/v1/media/download", "url|file", ["audio"],
       {"mode": "audio", "audio_format": "mp3|m4a|opus|wav|flac"}, source=False,
       endpoint="POST /api/v1/media/download (mode=audio) or POST /api/v1/tools/audio-extract",
       fields=[_f("url", "string", required=True), _f("mode", "string", default="audio", enum=["audio"]),
               _f("audio_format", "string", default="mp3", enum=["mp3", "m4a", "opus", "wav", "flac"])],
       limitations="For uploaded files use the audio-extractor tool."),
    _t("thumbnail-downloader", "Thumbnail Downloader", "download", "POST", "/api/v1/media/download", "url", ["image"],
       {"mode": "thumbnail"}, endpoint="POST /api/v1/media/download (mode=thumbnail)", source=False,
       fields=[_f("url", "string", required=True), _f("mode", "string", default="thumbnail", enum=["thumbnail"])],
       limitations="Only platforms that publish a thumbnail; direct media links have none."),
    _t("video-converter", "Video Converter", "video", "POST", "/api/v1/tools/convert", _SRC, ["video"], {"format": "mp4|webm|mov|mkv"},
       accepts=_V, fields=[_f("format", "string", required=True, enum=["mp4", "webm", "mov", "mkv"])]),
    _t("video-compressor", "Video Compressor", "video", "POST", "/api/v1/tools/compress", _SRC, ["video"],
       {"quality": "high|medium|low", "target_mb": "1-2000", "max_height": "240|360|480|540|720|1080"}, accepts=_V,
       fields=[_f("quality", "string", default="medium", enum=["high", "medium", "low"]),
               _f("target_mb", "number", min=1, max=2000, unit="MB", help="Overrides quality; output is MP4."),
               _f("max_height", "integer", enum=[240, 360, 480, 540, 720, 1080], unit="px")],
       limitations="target_mb is approximate (two-pass encoding is not used); output is always H.264 MP4."),
    _t("video-trimmer", "Video Trimmer", "video", "POST", "/api/v1/tools/trim", _SRC, ["video"], {"start": "seconds", "end": "seconds"},
       accepts=_A, fields=[_f("start", "number", default=0, min=0, unit="s"), _f("end", "number", min=0, unit="s")]),
    _t("video-cropper", "Video Cropper", "video", "POST", "/api/v1/tools/crop", _SRC, ["video"], {"x": "px", "y": "px", "width": "px>=16", "height": "px>=16"},
       accepts=_V, fields=[_f("x", "integer", required=True, min=0, unit="px"), _f("y", "integer", required=True, min=0, unit="px"),
                           _f("width", "integer", required=True, min=16, unit="px"), _f("height", "integer", required=True, min=16, unit="px")]),
    _t("video-resizer", "Video Resizer", "video", "POST", "/api/v1/tools/resize", _SRC, ["video"], {"width": "16-7680", "height": "16-7680"},
       accepts=_V, fields=[_f("width", "integer", min=16, max=7680, unit="px"), _f("height", "integer", min=16, max=7680, unit="px")],
       limitations="Give width, height or both; the other side keeps the aspect ratio."),
    _t("video-rotator", "Video Rotator", "video", "POST", "/api/v1/tools/rotate", _SRC, ["video"], {"degrees": "90|180|270"},
       accepts=_V, fields=[_f("degrees", "integer", required=True, enum=[90, 180, 270], unit="° clockwise")]),
    _t("video-merger", "Video Merger", "video", "POST", "/api/v1/tools/merge", "files (2..MAX_MERGE_INPUTS)", ["video"], {"kind": "video"},
       endpoint="POST /api/v1/tools/merge (kind=video)", source=False, accepts=_V,
       fields=[_f("files", "files", required=True, help="2 to limits.max_merge_inputs files, in order"),
               _f("kind", "string", default="video", enum=["video"])],
       limitations="Uploads only (no chaining). Clips are scaled/padded to the first clip's size at 30 fps."),
    _t("video-splitter", "Video Splitter", "video", "POST", "/api/v1/tools/split", _SRC, ["zip"], {"clip_seconds": "5-600"},
       accepts=_V, fields=[_f("clip_seconds", "integer", default=30, min=5, max=600, unit="s")]),
    _t("gif-maker", "Video to GIF", "video", "POST", "/api/v1/tools/gif", _SRC, ["image"],
       {"start": "seconds", "duration": "0.5-30", "fps": "1-30", "width": "64-1280"}, accepts=_V,
       fields=[_f("start", "number", default=0, min=0, unit="s"), _f("duration", "number", default=5, min=0.5, max=30, unit="s"),
               _f("fps", "integer", default=12, min=1, max=30), _f("width", "integer", default=480, min=64, max=1280, unit="px")]),
    _t("frame-extractor", "Frame Extractor", "video", "POST", "/api/v1/tools/frames", _SRC, ["zip"],
       {"every_seconds": "0.1-3600", "max_frames": "1-200", "format": "jpg|png|webp"}, accepts=_V,
       fields=[_f("every_seconds", "number", default=1, min=0.1, max=3600, unit="s"),
               _f("max_frames", "integer", default=30, min=1, max=200), _f("format", "string", default="jpg", enum=IMAGE_FMT_ENUM)]),
    _t("thumbnail-maker", "Thumbnail Generator", "video", "POST", "/api/v1/tools/thumbnail", _SRC, ["image"],
       {"at": "seconds", "format": "jpg|png|webp", "width": "px"}, accepts=_V,
       fields=[_f("at", "number", min=0, unit="s", help="Default: 1 s, or the middle of shorter videos"),
               _f("format", "string", default="jpg", enum=IMAGE_FMT_ENUM), _f("width", "integer", min=16, max=7680, unit="px")]),
    _t("whatsapp-video", "WhatsApp Video Pack", "video", "POST", "/api/v1/tools/whatsapp", _SRC, ["video", "zip", "audio"], {},
       accepts=_V, status=LIMITED,
       limitations="Targets 15 MB at up to 720p; very long videos can still exceed 16 MB (outputs[].under_16mb says so). "
                   "Status clips are only made for videos longer than 30 s."),
    _t("audio-extractor", "Audio Extractor", "audio", "POST", "/api/v1/tools/audio-extract", _SRC, ["audio"],
       {"format": "mp3|aac|m4a|wav|flac|ogg|opus", "bitrate": "64|96|128|160|192|256|320"}, accepts=_A,
       fields=[_f("format", "string", default="mp3", enum=AUDIO_FMT_ENUM),
               _f("bitrate", "integer", enum=BITRATE_ENUM, unit="kbps", help="Lossy formats only")]),
    _t("audio-converter", "Audio Converter (MP3/WAV/AAC/FLAC)", "audio", "POST", "/api/v1/tools/convert", _SRC, ["audio"],
       {"format": "mp3|aac|m4a|wav|flac|ogg|opus", "bitrate": "64|96|128|160|192|256|320"},
       endpoint="POST /api/v1/tools/convert (format=mp3|wav|aac|flac|...)", accepts=_A,
       fields=[_f("format", "string", required=True, enum=AUDIO_FMT_ENUM),
               _f("bitrate", "integer", enum=BITRATE_ENUM, unit="kbps", help="Lossy formats only")]),
    _t("audio-trimmer", "Audio Trimmer", "audio", "POST", "/api/v1/tools/trim", _SRC, ["audio"], {"start": "seconds", "end": "seconds"},
       accepts=_A, fields=[_f("start", "number", default=0, min=0, unit="s"), _f("end", "number", min=0, unit="s")]),
    _t("audio-merger", "Audio Merger", "audio", "POST", "/api/v1/tools/merge", "files (2..MAX_MERGE_INPUTS)", ["audio"],
       {"kind": "audio", "format": "mp3|aac|m4a|wav|flac|ogg|opus"}, endpoint="POST /api/v1/tools/merge (kind=audio)",
       source=False, accepts=_A,
       fields=[_f("files", "files", required=True, help="2 to limits.max_merge_inputs files, in order"),
               _f("kind", "string", default="audio", enum=["audio"]), _f("format", "string", default="mp3", enum=AUDIO_FMT_ENUM),
               _f("bitrate", "integer", enum=BITRATE_ENUM, unit="kbps")],
       limitations="Uploads only (no chaining); output is resampled to 44.1 kHz stereo."),
    _t("audio-normalizer", "Audio Normalizer", "audio", "POST", "/api/v1/tools/normalize", _SRC, ["audio"],
       {"format": "mp3|aac|m4a|wav|flac|ogg|opus", "target_lufs": "-30..-5"}, accepts=_A,
       fields=[_f("format", "string", default="mp3", enum=AUDIO_FMT_ENUM),
               _f("target_lufs", "number", default=-14, min=-30, max=-5, unit="LUFS")],
       limitations="Single-pass EBU R128 loudnorm: accurate to about ±1 LU."),
    _t("image-converter", "Image Converter / Resizer / Compressor", "image", "POST", "/api/v1/tools/image", _SRC, ["image"],
       {"format": "jpg|png|webp", "width": "1-10000", "height": "1-10000", "quality": "1-100"}, accepts=_I,
       fields=[_f("format", "string", default="jpg", enum=IMAGE_FMT_ENUM),
               _f("width", "integer", min=1, max=10000, unit="px"), _f("height", "integer", min=1, max=10000, unit="px"),
               _f("quality", "integer", min=1, max=100, help="Lower = smaller file")],
       limitations="Inputs: PNG, JPEG, GIF (first frame), WebP, BMP. Outputs: JPG, PNG, WebP."),
    _t("media-inspector", "Media Inspector (video, audio, image)", "inspect", "POST", "/api/v1/tools/inspect", _SRC, ["json"], {},
       sync=True, accepts=["video", "audio", "image"]),
]


def _check_audio_format(fmt: str, bitrate: Optional[int] = None) -> str:
    fmt = (fmt or "").lower().strip()
    if fmt not in ops.AUDIO_FORMATS:
        raise InvalidParameter(f"format must be one of {', '.join(ops.AUDIO_FORMATS)}.")
    if bitrate is not None and bitrate not in ops.AUDIO_BITRATES:
        raise InvalidParameter(f"bitrate must be one of {sorted(ops.AUDIO_BITRATES)} kbps.")
    return fmt


def _check_image_format(fmt: str) -> str:
    fmt = (fmt or "").lower().strip()
    if fmt == "jpeg":
        fmt = "jpg"
    if fmt not in ops.IMAGE_FORMATS:
        raise InvalidParameter("format must be jpg, png or webp.")
    return fmt


@router.get("/platforms", summary="Platform capability registry", dependencies=[Depends(rate_limit)])
async def platforms():
    return ok({"platforms": [a.describe() for a in registry.all()],
               "status_legend": {
                   "supported_tested": "Passed a live test on last_verified.",
                   "supported_with_limitations": "Works for some public content; see notes.",
                   "requires_authorized_authentication": "Usually needs a signed-in, authorized account.",
                   "official_api_only": "Only an official API is permitted; downloads are not offered.",
                   "experimental": "Implemented but not live-verified.",
                   "unsupported": "Not offered.",
               }})


@router.get("/tools", summary="Tool catalogue for the MTrends frontend", dependencies=[Depends(rate_limit)])
async def tools():
    s = get_settings()
    from ..media.ffmpeg import ffmpeg_available
    return ok({"tools": TOOLS, "ffmpeg_available": ffmpeg_available(),
               "limits": {"max_upload_mb": s.max_upload_bytes // 1048576, "max_download_mb": s.max_download_bytes // 1048576,
                          "max_duration_seconds": s.max_media_duration_seconds, "max_merge_inputs": s.max_merge_inputs,
                          "job_ttl_seconds": s.job_ttl_seconds},
               "formats": {"video": list(ops.VIDEO_FORMATS), "audio": list(ops.AUDIO_FORMATS), "image": list(ops.IMAGE_FORMATS)}})


# ------------------------------------------------------------------ media

@router.post("/media/analyze", summary="Detect platform and read real metadata/formats", dependencies=[Depends(job_rate_limit)])
async def analyze(body: AnalyzeRequest):
    url = await validate_public_url(body.url)
    adapter = registry.resolve(url)
    meta = await adapter.analyze(url)
    data = asdict(meta)
    data["platform_info"] = adapter.describe()
    return ok(data)


_JOB_ID = re.compile(r"[0-9a-f]{32}")


def gateway_job_id(request: Request) -> Optional[str]:
    """A job id chosen by the Cloudflare gateway (X-MTrends-Job-Id), honoured only with the shared INTERNAL_TOKEN.

    The gateway uses it to make submission idempotent and to resubmit a URL download under the same id after a
    container restart, so links and the frontend's job id stay valid. Browsers cannot reach the container directly.
    """
    s = get_settings()
    jid = request.headers.get("x-mtrends-job-id", "")
    tok = request.headers.get("x-mtrends-internal", "")
    if not jid or not s.internal_token:
        return None
    if not hmac.compare_digest(tok.encode(), s.internal_token.encode()):
        raise AppError("Not allowed.", code="forbidden", status_code=403)
    if not _JOB_ID.fullmatch(jid):
        raise InvalidParameter("Invalid job id.")
    return jid


MAX_FORMAT_ATTEMPTS = 3


@router.post("/media/download", status_code=202, summary="Start a download job", dependencies=[Depends(job_rate_limit)])
async def download(body: DownloadRequestModel, request: Request, mgr: JobManager = Depends(get_manager)):
    wanted = gateway_job_id(request)
    if wanted:
        existing = mgr.store.get(wanted)
        if existing is not None:  # idempotent: the same id returns the job that already exists
            return ok(job_view(existing, request), 202)
    client = client_ip(request)
    mgr.admit(client)  # capacity, per-client, memory and disk checks before any network work
    url = await validate_public_url(body.url)
    adapter = registry.resolve(url)
    if body.mode == "audio" and not adapter.supports_audio:
        raise InvalidParameter(f"Audio-only download is not available for {adapter.name}.")
    req = DownloadRequest(url=url, mode=body.mode, quality=body.quality, audio_format=body.audio_format, format_id=body.format_id)
    if body.mode == "video" and not body.format_id and body.quality != "best" and body.quality not in ("2160", "1440", "1080", "720", "480", "360", "240"):
        raise InvalidParameter("quality must be 'best' or one of 2160, 1440, 1080, 720, 480, 360, 240.")

    async def handler(ctx: JobContext):
        await ctx.stage("fetching media information")
        attempt_req, tried = req, []
        while True:
            res = await adapter.download(attempt_req, ctx.work_dir, on_progress=ctx.progress, cancel_event=ctx.cancel_event)
            await ctx.stage("verifying file")
            try:
                info = await verify_download(res.path, body.mode)
                break
            except ProcessingFailed as exc:
                # A CDN can hand back a page or a broken file for one format while another format (or the same
                # quality from a second CDN) is fine. Try up to MAX_FORMAT_ATTEMPTS different formats, then fail.
                if (exc.code != "invalid_output" or body.mode == "thumbnail" or req.format_id or not res.format_id
                        or len(tried) + 1 >= MAX_FORMAT_ATTEMPTS):
                    exc.details = {**(exc.details or {}), "formats_tried": len(tried) + 1}
                    raise
                tried.append(res.format_id)
                log.info("job output failed verification (format %s); trying another format", res.format_id)
                for p in ctx.work_dir.iterdir():
                    if p.is_file():
                        p.unlink(missing_ok=True)
                attempt_req = dataclasses.replace(req, avoid_formats=tuple(tried))
                await ctx.stage("retrying with another format")
        name = f"{'thumbnail' if body.mode == 'thumbnail' else 'media'}.{res.ext}"
        label = {"audio": f"Audio ({res.ext.upper()})", "thumbnail": "Thumbnail"}.get(body.mode, f"Video ({res.ext.upper()})")
        ctx.add_output(res.path, name=name, filename=f"{clean_title(res.title)}.{res.ext}", mime=res.mime, label=label,
                       extra={"media": info.to_dict()} if info else None)
        return {"title": res.title, "platform": adapter.id}

    job = mgr.submit("download", handler, client=client, params={"url": url, "mode": body.mode, "quality": body.quality},
                     meta={"platform": adapter.id}, job_id=wanted)
    return ok(job_view(job, request), 202)


# ------------------------------------------------------------------ jobs

@router.get("/jobs/{job_id}", summary="Job status (poll this)", dependencies=[Depends(poll_rate_limit)])
async def job_status(job_id: str, request: Request, mgr: JobManager = Depends(get_manager)):
    return ok(job_view(mgr.get(job_id), request))


@router.post("/jobs/{job_id}/cancel", summary="Cancel a queued or running job", dependencies=[Depends(rate_limit)])
async def job_cancel(job_id: str, request: Request, mgr: JobManager = Depends(get_manager)):
    return ok(job_view(mgr.cancel(job_id), request))


@router.get("/jobs/{job_id}/download", summary="Download a job output (signed link; supports HTTP Range)",
            dependencies=[Depends(poll_rate_limit)])
async def job_download(job_id: str, token: str = Query(..., max_length=200), output: Optional[str] = Query(None, max_length=128),
                       mgr: JobManager = Depends(get_manager)):
    job = mgr.get(job_id)
    if job.status == "expired" or (job.status == "succeeded" and job.expires_at < time.time()):
        raise link_expired()
    if job.status != "succeeded" or not job.outputs:
        raise NotFound("This file is not available.")
    out = next((o for o in job.outputs if o["name"] == (output or job.outputs[0]["name"])), None)
    if out is None:
        raise NotFound("This download link is invalid or has expired.")
    state = token_state(get_settings().signing_secret, job_id, out["name"], token)
    if state == "expired":
        raise link_expired()
    if state != "valid":
        raise NotFound("This download link is invalid or has expired.")
    return await tracked_file_response(mgr, job_id, out)


def link_expired() -> AppError:
    # 404 like every other unavailable link (API contract of 2.x); the code tells clients it was an expiry.
    return AppError("This download link has expired. Run the job again to get a new file.", code="link_expired",
                    status_code=404)


async def tracked_file_response(mgr: JobManager, job_id: str, out: dict):
    """Stream an output while holding it open: expiry/cleanup will not delete it until the response ends."""
    mgr.stream_opened(job_id)
    try:
        # S3 does a HEAD request and presigns; keep that network I/O off the event loop.
        inner = await asyncio.to_thread(get_storage().response, job_id, out["name"], filename=out["filename"], mime=out["mime"])
    except BaseException:
        mgr.stream_closed(job_id)
        raise
    return LifecycleResponse(inner, lambda: mgr.stream_closed(job_id))


# ------------------------------------------------------------------ tools helpers

Op = Callable[[JobContext, Path, MediaInfo, Optional[str]], Awaitable[Optional[dict]]]


async def _tool_job(kind: str, request: Request, mgr: JobManager, *, file: Optional[UploadFile], source_job_id, source_output,
                    source_token, op: Op, params: dict, expect=("video", "audio")):
    job_rate_limit(request)
    client = client_ip(request)
    mgr.admit(client)  # refuse before accepting the upload
    work = mgr.prepare_dir()
    try:
        src, info, title = await resolve_source(file=file, source_job_id=source_job_id, source_output=source_output,
                                                source_token=source_token, dest_dir=work, expect=expect)
    except BaseException:
        mgr.release_dir(work)
        raise

    async def handler(ctx: JobContext):
        return await op(ctx, src, info, title)

    job = mgr.submit(kind, handler, client=client, params=params, meta={"input": info.to_dict()}, prepared_dir=work)
    return ok(job_view(job, request), 202)


def _octx(ctx: JobContext, stage: str) -> ops.OpContext:
    return ops.OpContext(work_dir=ctx.work_dir, cancel_event=ctx.cancel_event, on_progress=ctx.scaled(0.0, 0.99, stage))


def _store(ctx: JobContext, path: Path, title: Optional[str], suffix: str, label: str, extra: Optional[dict] = None) -> dict:
    ext = path.suffix.lstrip(".")
    return ctx.add_output(path, name=f"{suffix}.{ext}", filename=f"{clean_title(title)}_{suffix}.{ext}",
                          mime=ops.MIME.get(ext, "application/octet-stream"), label=label, extra=extra)


async def _store_with_info(ctx: JobContext, path: Path, title, suffix, label) -> dict:
    from ..media.ffmpeg import probe
    info = await probe(path)
    _store(ctx, path, title, suffix, label, extra={"media": info.to_dict()})
    return {"output_media": info.to_dict()}


# ------------------------------------------------------------------ tools

@router.post("/tools/convert", status_code=202, summary="Convert video (mp4/webm/mov/mkv) or audio (mp3/wav/aac/flac/...)")
async def tool_convert(request: Request, format: str = Form(...), bitrate: Optional[int] = Form(None),
                       file: Optional[UploadFile] = File(None), source_job_id: Optional[str] = Form(None),
                       source_output: Optional[str] = Form(None), source_token: Optional[str] = Form(None),
                       mgr: JobManager = Depends(get_manager)):
    fmt = format.lower().strip()
    if fmt not in ops.VIDEO_FORMATS and fmt not in ops.AUDIO_FORMATS:
        raise InvalidParameter(f"format must be one of {', '.join([*ops.VIDEO_FORMATS, *ops.AUDIO_FORMATS])}.")

    async def op(ctx, src, info, title):
        await ctx.stage("converting")
        if fmt in ops.VIDEO_FORMATS:
            out = await ops.convert_video(_octx(ctx, "converting"), src, info, fmt)
        else:
            out = await ops.extract_audio(_octx(ctx, "converting"), src, info, fmt=fmt, bitrate=bitrate)
        return await _store_with_info(ctx, out, title, "converted", f"Converted ({fmt.upper()})")

    return await _tool_job("convert", request, mgr, file=file, source_job_id=source_job_id, source_output=source_output,
                           source_token=source_token, op=op, params={"format": fmt})


@router.post("/tools/compress", status_code=202, summary="Compress video by quality or to a target size")
async def tool_compress(request: Request, target_mb: Optional[float] = Form(None), quality: str = Form("medium"),
                        max_height: Optional[int] = Form(None), file: Optional[UploadFile] = File(None),
                        source_job_id: Optional[str] = Form(None), source_output: Optional[str] = Form(None),
                        source_token: Optional[str] = Form(None), mgr: JobManager = Depends(get_manager)):
    if quality not in ("high", "medium", "low"):
        raise InvalidParameter("quality must be high, medium or low.")
    if max_height is not None and max_height not in (240, 360, 480, 540, 720, 1080):
        raise InvalidParameter("max_height must be one of 240, 360, 480, 540, 720, 1080.")
    if target_mb is not None and not 1 <= target_mb <= 2000:
        raise InvalidParameter("target_mb must be between 1 and 2000.")

    async def op(ctx, src, info, title):
        out = await ops.compress_video(_octx(ctx, "compressing"), src, info, target_mb=target_mb, quality=quality, max_height=max_height)
        return await _store_with_info(ctx, out, title, "compressed", "Compressed MP4")
    return await _tool_job("compress", request, mgr, file=file, source_job_id=source_job_id, source_output=source_output,
                           source_token=source_token, op=op, params={"target_mb": target_mb, "quality": quality, "max_height": max_height},
                           expect=("video",))


@router.post("/tools/trim", status_code=202, summary="Trim video or audio")
async def tool_trim(request: Request, start: float = Form(0.0), end: Optional[float] = Form(None),
                    file: Optional[UploadFile] = File(None), source_job_id: Optional[str] = Form(None),
                    source_output: Optional[str] = Form(None), source_token: Optional[str] = Form(None),
                    mgr: JobManager = Depends(get_manager)):
    if start < 0 or (end is not None and end <= start):
        raise InvalidParameter("start must be >= 0 and end must be after start.")

    async def op(ctx, src, info, title):
        ext = "mp4" if info.has_video and not info.is_image else ("mp3" if src.suffix.lower() not in (".wav", ".flac", ".m4a", ".aac", ".ogg", ".opus") else src.suffix.lstrip(".").lower())
        out = await ops.trim(_octx(ctx, "trimming"), src, info, start=start, end=end, ext=ext)
        return await _store_with_info(ctx, out, title, "trimmed", "Trimmed")
    return await _tool_job("trim", request, mgr, file=file, source_job_id=source_job_id, source_output=source_output,
                           source_token=source_token, op=op, params={"start": start, "end": end})


@router.post("/tools/crop", status_code=202, summary="Crop video to a rectangle")
async def tool_crop(request: Request, x: int = Form(...), y: int = Form(...), width: int = Form(...), height: int = Form(...),
                    file: Optional[UploadFile] = File(None), source_job_id: Optional[str] = Form(None),
                    source_output: Optional[str] = Form(None), source_token: Optional[str] = Form(None),
                    mgr: JobManager = Depends(get_manager)):
    async def op(ctx, src, info, title):
        out = await ops.crop(_octx(ctx, "cropping"), src, info, x=x, y=y, width=width, height=height)
        return await _store_with_info(ctx, out, title, "cropped", "Cropped MP4")
    return await _tool_job("crop", request, mgr, file=file, source_job_id=source_job_id, source_output=source_output,
                           source_token=source_token, op=op, params={"x": x, "y": y, "width": width, "height": height}, expect=("video",))


@router.post("/tools/resize", status_code=202, summary="Resize video")
async def tool_resize(request: Request, width: Optional[int] = Form(None), height: Optional[int] = Form(None),
                      file: Optional[UploadFile] = File(None), source_job_id: Optional[str] = Form(None),
                      source_output: Optional[str] = Form(None), source_token: Optional[str] = Form(None),
                      mgr: JobManager = Depends(get_manager)):
    async def op(ctx, src, info, title):
        out = await ops.resize(_octx(ctx, "resizing"), src, info, width=width, height=height)
        return await _store_with_info(ctx, out, title, "resized", "Resized MP4")
    return await _tool_job("resize", request, mgr, file=file, source_job_id=source_job_id, source_output=source_output,
                           source_token=source_token, op=op, params={"width": width, "height": height}, expect=("video",))


@router.post("/tools/rotate", status_code=202, summary="Rotate video 90/180/270 degrees clockwise")
async def tool_rotate(request: Request, degrees: int = Form(...), file: Optional[UploadFile] = File(None),
                      source_job_id: Optional[str] = Form(None), source_output: Optional[str] = Form(None),
                      source_token: Optional[str] = Form(None), mgr: JobManager = Depends(get_manager)):
    if degrees not in (90, 180, 270):
        raise InvalidParameter("degrees must be 90, 180 or 270.")

    async def op(ctx, src, info, title):
        out = await ops.rotate(_octx(ctx, "rotating"), src, info, degrees=degrees)
        return await _store_with_info(ctx, out, title, "rotated", "Rotated MP4")
    return await _tool_job("rotate", request, mgr, file=file, source_job_id=source_job_id, source_output=source_output,
                           source_token=source_token, op=op, params={"degrees": degrees}, expect=("video",))


@router.post("/tools/merge", status_code=202, summary="Merge several videos or audio files in order")
async def tool_merge(request: Request, files: list[UploadFile] = File(...), kind: str = Form("video"),
                     format: str = Form("mp3"), bitrate: Optional[int] = Form(None), mgr: JobManager = Depends(get_manager)):
    from .uploads import save_upload
    job_rate_limit(request)
    s = get_settings()
    if kind not in ("video", "audio"):
        raise InvalidParameter("kind must be video or audio.")
    if not 2 <= len(files) <= s.max_merge_inputs:
        raise InvalidParameter(f"Upload between 2 and {s.max_merge_inputs} files.")
    if kind == "audio":
        format = _check_audio_format(format, bitrate)
    mgr.admit(client_ip(request))
    work = mgr.prepare_dir()
    try:
        saved = [await save_upload(f, work, i, expect=("video",) if kind == "video" else ("video", "audio")) for i, f in enumerate(files)]
    except BaseException:
        mgr.release_dir(work)
        raise
    paths = [p for p, _ in saved]
    infos = [i for _, i in saved]

    async def handler(ctx: JobContext):
        if kind == "video":
            out = await ops.merge_videos(_octx(ctx, "merging"), paths, infos)
        else:
            out = await ops.merge_audio(_octx(ctx, "merging"), paths, infos, fmt=format, bitrate=bitrate)
        return await _store_with_info(ctx, out, "merged", "merged", f"Merged {kind}")

    job = mgr.submit("merge", handler, client=client_ip(request), params={"kind": kind, "inputs": len(paths)},
                     meta={"inputs": [i.to_dict() for i in infos]}, prepared_dir=work)
    return ok(job_view(job, request), 202)


@router.post("/tools/audio-extract", status_code=202, summary="Extract the audio track (video to MP3 etc.)")
async def tool_audio_extract(request: Request, format: str = Form("mp3"), bitrate: Optional[int] = Form(None),
                             file: Optional[UploadFile] = File(None), source_job_id: Optional[str] = Form(None),
                             source_output: Optional[str] = Form(None), source_token: Optional[str] = Form(None),
                             mgr: JobManager = Depends(get_manager)):
    fmt = _check_audio_format(format, bitrate)

    async def op(ctx, src, info, title):
        out = await ops.extract_audio(_octx(ctx, "extracting audio"), src, info, fmt=fmt, bitrate=bitrate)
        return await _store_with_info(ctx, out, title, "audio", f"Audio ({fmt.upper()})")
    return await _tool_job("audio-extract", request, mgr, file=file, source_job_id=source_job_id, source_output=source_output,
                           source_token=source_token, op=op, params={"format": fmt, "bitrate": bitrate})


@router.post("/tools/normalize", status_code=202, summary="Loudness-normalize audio (EBU R128)")
async def tool_normalize(request: Request, format: str = Form("mp3"), target_lufs: float = Form(-14.0),
                         file: Optional[UploadFile] = File(None), source_job_id: Optional[str] = Form(None),
                         source_output: Optional[str] = Form(None), source_token: Optional[str] = Form(None),
                         mgr: JobManager = Depends(get_manager)):
    fmt = _check_audio_format(format)
    if not -30 <= target_lufs <= -5:
        raise InvalidParameter("target_lufs must be between -30 and -5.")

    async def op(ctx, src, info, title):
        out = await ops.normalize_audio(_octx(ctx, "normalizing"), src, info, fmt=fmt, target_lufs=target_lufs)
        return await _store_with_info(ctx, out, title, "normalized", "Normalized audio")
    return await _tool_job("normalize", request, mgr, file=file, source_job_id=source_job_id, source_output=source_output,
                           source_token=source_token, op=op, params={"format": fmt, "target_lufs": target_lufs})


@router.post("/tools/thumbnail", status_code=202, summary="Grab a still image from a video")
async def tool_thumbnail(request: Request, at: Optional[float] = Form(None), format: str = Form("jpg"), width: Optional[int] = Form(None),
                         file: Optional[UploadFile] = File(None), source_job_id: Optional[str] = Form(None),
                         source_output: Optional[str] = Form(None), source_token: Optional[str] = Form(None),
                         mgr: JobManager = Depends(get_manager)):
    fmt = _check_image_format(format)
    if width is not None and not 16 <= width <= 7680:
        raise InvalidParameter("width must be between 16 and 7680.")
    if at is not None and at < 0:
        raise InvalidParameter("at cannot be negative.")

    async def op(ctx, src, info, title):
        await ctx.stage("extracting frame")
        out = await ops.thumbnail(_octx(ctx, "extracting frame"), src, info, at=at, fmt=fmt, width=width)
        return await _store_with_info(ctx, out, title, "thumbnail", "Thumbnail")
    return await _tool_job("thumbnail", request, mgr, file=file, source_job_id=source_job_id, source_output=source_output,
                           source_token=source_token, op=op, params={"at": at, "format": format}, expect=("video",))


@router.post("/tools/frames", status_code=202, summary="Extract frames at an interval (ZIP)")
async def tool_frames(request: Request, every_seconds: float = Form(1.0), max_frames: int = Form(30), format: str = Form("jpg"),
                      file: Optional[UploadFile] = File(None), source_job_id: Optional[str] = Form(None),
                      source_output: Optional[str] = Form(None), source_token: Optional[str] = Form(None),
                      mgr: JobManager = Depends(get_manager)):
    fmt = _check_image_format(format)
    if not 0.1 <= every_seconds <= 3600:
        raise InvalidParameter("every_seconds must be between 0.1 and 3600.")
    if not 1 <= max_frames <= 200:
        raise InvalidParameter("max_frames must be between 1 and 200.")

    async def op(ctx, src, info, title):
        frames = await ops.extract_frames(_octx(ctx, "extracting frames"), src, info, every_seconds=every_seconds,
                                          max_frames=max_frames, fmt=fmt)
        if not frames:
            raise AppError("No frames could be extracted.", code="processing_failed", status_code=500)
        await ctx.stage("packaging")
        zpath = ctx.work_dir / "frames.zip"
        with zipfile.ZipFile(zpath, "w", zipfile.ZIP_STORED) as z:
            for f in frames:
                z.write(f, f.name)
        _store(ctx, zpath, title, "frames", f"{len(frames)} frames (ZIP)", extra={"frame_count": len(frames)})
        return {"frame_count": len(frames)}
    return await _tool_job("frames", request, mgr, file=file, source_job_id=source_job_id, source_output=source_output,
                           source_token=source_token, op=op, params={"every_seconds": every_seconds, "max_frames": max_frames},
                           expect=("video",))


@router.post("/tools/gif", status_code=202, summary="Make a GIF from part of a video")
async def tool_gif(request: Request, start: float = Form(0.0), duration: float = Form(5.0), fps: int = Form(12), width: int = Form(480),
                   file: Optional[UploadFile] = File(None), source_job_id: Optional[str] = Form(None),
                   source_output: Optional[str] = Form(None), source_token: Optional[str] = Form(None),
                   mgr: JobManager = Depends(get_manager)):
    if not 0.5 <= duration <= 30 or not 1 <= fps <= 30 or not 64 <= width <= 1280 or start < 0:
        raise InvalidParameter("GIF options: start>=0, duration 0.5-30 s, fps 1-30, width 64-1280.")

    async def op(ctx, src, info, title):
        out = await ops.make_gif(_octx(ctx, "making GIF"), src, info, start=start, duration=duration, fps=fps, width=width)
        return await _store_with_info(ctx, out, title, "animation", "Animated GIF")
    return await _tool_job("gif", request, mgr, file=file, source_job_id=source_job_id, source_output=source_output,
                           source_token=source_token, op=op, params={"start": start, "duration": duration, "fps": fps, "width": width},
                           expect=("video",))


@router.post("/tools/split", status_code=202, summary="Split a video into equal-length clips (ZIP)")
async def tool_split(request: Request, clip_seconds: int = Form(30), file: Optional[UploadFile] = File(None),
                     source_job_id: Optional[str] = Form(None), source_output: Optional[str] = Form(None),
                     source_token: Optional[str] = Form(None), mgr: JobManager = Depends(get_manager)):
    if not 5 <= clip_seconds <= 600:
        raise InvalidParameter("clip_seconds must be between 5 and 600.")

    async def op(ctx, src, info, title):
        clips = await ops.split_clips(_octx(ctx, "splitting"), src, info, clip_seconds=clip_seconds)
        await ctx.stage("packaging")
        zpath = ctx.work_dir / "clips.zip"
        with zipfile.ZipFile(zpath, "w", zipfile.ZIP_STORED) as z:
            for c in clips:
                z.write(c, c.name)
        _store(ctx, zpath, title, "clips", f"{len(clips)} clips (ZIP)", extra={"clip_count": len(clips)})
        return {"clip_count": len(clips)}
    return await _tool_job("split", request, mgr, file=file, source_job_id=source_job_id, source_output=source_output,
                           source_token=source_token, op=op, params={"clip_seconds": clip_seconds}, expect=("video",))


@router.post("/tools/whatsapp", status_code=202, summary="WhatsApp pack: <16 MB MP4, 30 s Status clips, MP3")
async def tool_whatsapp(request: Request, file: Optional[UploadFile] = File(None), source_job_id: Optional[str] = Form(None),
                        source_output: Optional[str] = Form(None), source_token: Optional[str] = Form(None),
                        mgr: JobManager = Depends(get_manager)):
    async def op(ctx, src, info, title):
        from ..media.ffmpeg import probe
        oc = ops.OpContext(work_dir=ctx.work_dir, cancel_event=ctx.cancel_event, on_progress=ctx.scaled(0, 0.5, "compressing for WhatsApp"))
        small = await ops.compress_video(oc, src, info, target_mb=15.0 if (info.size_bytes or 0) > 15 * 1048576 else None,
                                         quality="high", max_height=720)
        sinfo = await probe(small)
        _store(ctx, small, title, "whatsapp", f"WhatsApp-ready MP4 ({(sinfo.size_bytes or 0) / 1048576:.1f} MB)",
               extra={"under_16mb": (sinfo.size_bytes or 0) < 16 * 1048576})
        result = {}
        if (info.duration or 0) > 30:
            oc.on_progress = ctx.scaled(0.5, 0.85, "making Status clips")
            clips = await ops.split_clips(oc, src, info, clip_seconds=30)
            zpath = ctx.work_dir / "status_clips.zip"
            with zipfile.ZipFile(zpath, "w", zipfile.ZIP_STORED) as z:
                for c in clips:
                    z.write(c, c.name)
            _store(ctx, zpath, title, "status_clips", f"{len(clips)} Status clips, 30 s each (ZIP)")
            result["clip_count"] = len(clips)
        if info.has_audio:
            oc.on_progress = ctx.scaled(0.85, 0.99, "extracting audio")
            mp3 = await ops.extract_audio(oc, src, info, fmt="mp3", bitrate=192)
            _store(ctx, mp3, title, "audio", "Audio MP3")
        return result
    return await _tool_job("whatsapp", request, mgr, file=file, source_job_id=source_job_id, source_output=source_output,
                           source_token=source_token, op=op, params={}, expect=("video",))


@router.post("/tools/image", status_code=202, summary="Convert / resize an image (jpg, png, webp)")
async def tool_image(request: Request, format: str = Form("jpg"), width: Optional[int] = Form(None), height: Optional[int] = Form(None),
                     quality: Optional[int] = Form(None, description="1-100; lower = smaller file (compression)"),
                     file: Optional[UploadFile] = File(None), source_job_id: Optional[str] = Form(None),
                     source_output: Optional[str] = Form(None), source_token: Optional[str] = Form(None),
                     mgr: JobManager = Depends(get_manager)):
    fmt = _check_image_format(format)
    if quality is not None and not 1 <= quality <= 100:
        raise InvalidParameter("quality must be between 1 and 100.")
    for v in (width, height):
        if v is not None and not 1 <= v <= 10000:
            raise InvalidParameter("Width and height must be between 1 and 10000.")

    async def op(ctx, src, info, title):
        await ctx.stage("converting image")
        out = await ops.image_convert(_octx(ctx, "converting image"), src, info, fmt=fmt, width=width, height=height,
                                      quality=quality)
        return await _store_with_info(ctx, out, title, "image", f"Image ({fmt.upper()})")
    return await _tool_job("image", request, mgr, file=file, source_job_id=source_job_id, source_output=source_output,
                           source_token=source_token, op=op, params={"format": fmt, "width": width, "height": height, "quality": quality},
                           expect=("image",))


@router.post("/tools/inspect", summary="Read real media information with ffprobe (synchronous)")
async def tool_inspect(request: Request, file: Optional[UploadFile] = File(None), source_job_id: Optional[str] = Form(None),
                       source_output: Optional[str] = Form(None), source_token: Optional[str] = Form(None),
                       mgr: JobManager = Depends(get_manager)):
    job_rate_limit(request)
    work = mgr.prepare_dir()
    try:
        src, info, _ = await resolve_source(file=file, source_job_id=source_job_id, source_output=source_output,
                                            source_token=source_token, dest_dir=work, expect=("video", "audio", "image"))
        data = info.inspect_dict()
        data["size_bytes"] = data["size_bytes"] or src.stat().st_size
        return ok(data)
    finally:
        mgr.release_dir(work)
