"""FFmpeg / FFprobe execution.

* Always argv lists, never a shell.
* Real progress from ``-progress pipe:1`` (out_time vs. known duration).
* Hard timeout, cooperative cancellation: SIGTERM to the process group first,
  SIGKILL after PROCESS_KILL_GRACE_SECONDS. Every child is registered in
  ``media.procs`` under its job so the job manager can stop it and never deletes
  files a live process still uses.
* stderr is captured in a bounded buffer for logs and classified into a short,
  safe message; raw output is never returned to API clients.
"""
from __future__ import annotations

import asyncio
import ctypes
import ctypes.util
import json
import logging
import os
import resource
import shutil
import signal
import sys
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path
from typing import Awaitable, Callable, Optional

from ..config import get_settings
from ..errors import Cancelled, InvalidFile, ProcessingFailed, ProcessingTimeout
from . import procs

log = logging.getLogger("mtrends.ffmpeg")

ProgressCb = Callable[[float], Awaitable[None] | None]

# Demuxers FFmpeg may pick for an input. Without this list FFmpeg chooses the demuxer from the file's
# content, so a crafted upload (e.g. one starting with the MPEG-TS sync byte 'G') could be routed to the
# SDP/RTP, HLS, concat or other playlist demuxers, which open further URLs or local files. Only plain
# container/codec demuxers are allowed; names match FFmpeg's (a list entry matches any alias of a
# demuxer, so "mov" covers "mov,mp4,m4a,3gp,3g2,mj2" and "matroska" covers "matroska,webm").
INPUT_DEMUXERS = ("mov", "matroska", "avi", "flv", "mpegts", "mpeg", "mpegvideo", "asf", "mp3", "aac", "ogg",
                  "flac", "wav", "image2", "png_pipe", "jpeg_pipe", "gif", "webp_pipe", "bmp_pipe")
# Inputs are always local files we wrote ourselves: no network or other protocols, ever.
INPUT_GUARD = ["-protocol_whitelist", "file", "-format_whitelist", ",".join(INPUT_DEMUXERS)]


def guard_inputs(args: list[str]) -> list[str]:
    """Insert INPUT_GUARD before every ``-i`` so each input is restricted, whatever the caller built."""
    out: list[str] = []
    for i, tok in enumerate(args):
        if tok == "-i" and (i == 0 or args[i - 1] != "-protocol_whitelist"):
            out.extend(INPUT_GUARD)
        out.append(tok)
    return out


def limit_decoder_threads(args: list[str], threads: int) -> list[str]:
    """Put ``-threads N`` on every input as well. ``-threads`` after ``-i`` only limits the encoder; without an
    input-side one FFmpeg decodes with one frame thread per *host* core (16+ on shared hosts, whatever the
    container's CPU quota), each holding its own frames. Measured on a 1080p H.264 decode: 309 MB -> 189 MB RSS."""
    out: list[str] = []
    for i, tok in enumerate(args):
        if tok == "-i" and not (i >= 2 and args[i - 2] == "-threads"):
            out.extend(["-threads", str(threads)])
        out.append(tok)
    return out


_PR_SET_PDEATHSIG = 1
try:  # resolved in the parent: the child must not import or look anything up
    _prctl = ctypes.CDLL(ctypes.util.find_library("c") or "libc.so.6", use_errno=True).prctl if sys.platform.startswith("linux") else None
except OSError:  # pragma: no cover - non-glibc platforms
    _prctl = None


def _limits(max_file_bytes: int, cpu_seconds: int):
    """preexec_fn for media subprocesses: lower priority, cap any single output file's size and CPU time.

    Only async-signal-safe calls (setrlimit/nice); no Python locks are taken.
    """
    def apply() -> None:  # pragma: no cover - runs in the child
        # If the API process dies abruptly (OOM kill, kill -9), the kernel kills this child too instead of
        # leaving an orphaned ffmpeg burning CPU on a job nobody can collect.
        if _prctl is not None:
            _prctl(_PR_SET_PDEATHSIG, signal.SIGKILL, 0, 0, 0)
        try:
            os.nice(5)
            resource.setrlimit(resource.RLIMIT_FSIZE, (max_file_bytes, max_file_bytes))
            resource.setrlimit(resource.RLIMIT_CPU, (cpu_seconds, cpu_seconds + 5))
            resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        except (OSError, ValueError):
            pass
    return apply


def subprocess_limits(timeout: float):
    s = get_settings()
    # an output can legitimately be bigger than its input (e.g. WAV from MP3); 4x the larger cap is generous
    max_file = 4 * max(s.max_download_bytes, s.max_upload_bytes) + 64 * 1024 * 1024
    cpu = int(timeout * max(1, s.ffmpeg_threads) * 2) + 30
    return _limits(max_file, cpu)


def ffmpeg_available() -> bool:
    s = get_settings()
    return shutil.which(s.ffmpeg_bin) is not None and shutil.which(s.ffprobe_bin) is not None


def _ratio(value: str | None) -> float | None:
    if not value or value in {"0/0", "N/A"}:
        return None
    try:
        f = float(Fraction(value))
        return round(f, 3) if f > 0 else None
    except (ValueError, ZeroDivisionError):
        return None


def _num(value, cast=float):
    try:
        if value in (None, "N/A", ""):
            return None
        return cast(value)
    except (TypeError, ValueError):
        return None


@dataclass
class MediaInfo:
    format_name: str
    duration: float | None
    size_bytes: int | None
    bitrate: int | None
    has_video: bool
    has_audio: bool
    video_codec: str | None
    audio_codec: str | None
    width: int | None
    height: int | None
    fps: float | None
    aspect_ratio: str | None
    audio_channels: int | None
    audio_sample_rate: int | None
    rotation: int | None
    is_image: bool
    # Media Inspector only (inspect_dict); kept out of to_dict() so job outputs stay small.
    details: dict = field(default_factory=dict, repr=False, compare=False)

    def to_dict(self) -> dict:
        return {k: v for k, v in self.__dict__.items() if k != "details"}

    def inspect_dict(self) -> dict:
        return {**self.to_dict(), **self.details}


MAX_TAGS = 40
MAX_TAG_LEN = 300


def _clean_tags(tags) -> dict:
    """Container/stream tags as short printable strings: at most MAX_TAGS keys, values cut to MAX_TAG_LEN."""
    out: dict = {}
    if not isinstance(tags, dict):
        return out
    for k, v in tags.items():
        if len(out) >= MAX_TAGS:
            break
        key = "".join(ch for ch in str(k) if ch.isprintable())[:64]
        val = "".join(ch for ch in str(v) if ch.isprintable() or ch == " ")[:MAX_TAG_LEN]
        if key and val:
            out[key] = val
    return out


def _stream_details(x: dict) -> dict:
    kind = x.get("codec_type") or "data"
    disp = x.get("disposition") or {}
    tags = x.get("tags") or {}
    d = {
        "index": _num(x.get("index"), int), "type": kind, "codec": x.get("codec_name"), "codec_long": x.get("codec_long_name"),
        "profile": x.get("profile"), "bitrate": _num(x.get("bit_rate"), int), "duration": _num(x.get("duration")),
        "language": tags.get("language"), "title": (str(tags["title"])[:MAX_TAG_LEN] if tags.get("title") else None),
        "default": bool(disp.get("default")), "attached_pic": bool(disp.get("attached_pic")),
    }
    if kind == "video":
        rot = None
        for sd in x.get("side_data_list", []) or []:
            if "rotation" in sd:
                rot = _num(sd.get("rotation"), int)
        d.update({"width": _num(x.get("width"), int), "height": _num(x.get("height"), int), "pix_fmt": x.get("pix_fmt"),
                  "fps": _ratio(x.get("avg_frame_rate") or x.get("r_frame_rate")), "color_space": x.get("color_space"),
                  "field_order": x.get("field_order"), "rotation": rot})
    elif kind == "audio":
        d.update({"channels": _num(x.get("channels"), int), "channel_layout": x.get("channel_layout"),
                  "sample_rate": _num(x.get("sample_rate"), int), "sample_fmt": x.get("sample_fmt")})
    return d


IMAGE_CODECS = {"png", "mjpeg", "gif", "webp", "bmp", "jpeg2000", "tiff"}


async def probe(path: Path, timeout: float = 30) -> MediaInfo:
    s = get_settings()
    cmd = [s.ffprobe_bin, "-v", "error", *INPUT_GUARD, "-print_format", "json", "-show_format", "-show_streams", "--", str(path)]
    proc = await _spawn(cmd, timeout)
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        await stop_process(proc)
        raise ProcessingTimeout("Inspecting the file took too long.")
    except BaseException:
        await stop_process(proc)
        raise
    finally:
        procs.unregister(proc)
    if len(out) > 8 * 1024 * 1024:  # a probe of one file is a few KB; refuse absurd output
        raise InvalidFile("The file has too much metadata to process safely.")
    if proc.returncode != 0:
        log.info("ffprobe rejected file: %s", err.decode(errors="replace")[:300])
        raise InvalidFile("The file could not be read as media.")
    try:
        data = json.loads(out or b"{}")
    except ValueError:
        raise InvalidFile("The file could not be read as media.") from None
    streams = data.get("streams", [])
    if len(streams) > s.max_streams:
        raise InvalidFile(f"The file has too many streams ({len(streams)}); the limit is {s.max_streams}.")
    fmt = data.get("format", {})
    v = next((x for x in streams if x.get("codec_type") == "video" and not (x.get("disposition") or {}).get("attached_pic")), None)
    a = next((x for x in streams if x.get("codec_type") == "audio"), None)
    if v is None and a is None:
        raise InvalidFile("The file has no audio or video streams.")
    fmt_name = fmt.get("format_name", "")
    is_image = bool(v) and not a and (v.get("codec_name") in IMAGE_CODECS) and (
        "image2" in fmt_name or "_pipe" in fmt_name or fmt_name in {"gif", "webp", "bmp"}
    )
    rotation = None
    if v:
        for sd in v.get("side_data_list", []) or []:
            if "rotation" in sd:
                rotation = _num(sd.get("rotation"), int)
        if rotation is None:
            rotation = _num((v.get("tags") or {}).get("rotate"), int)
    duration = _num(fmt.get("duration")) or (_num(v.get("duration")) if v else None) or (_num(a.get("duration")) if a else None)
    width = _num(v.get("width"), int) if v else None
    height = _num(v.get("height"), int) if v else None
    aspect = None
    if v:
        aspect = v.get("display_aspect_ratio") if v.get("display_aspect_ratio") not in (None, "0:1", "N/A") else None
        if not aspect and width and height:
            fr = Fraction(width, height)
            aspect = f"{fr.numerator}:{fr.denominator}"
    if width and height and width * height > s.max_image_pixels:
        raise InvalidFile("The picture size is too large to process safely.")
    return MediaInfo(
        format_name=fmt_name,
        duration=round(duration, 3) if duration else None,
        size_bytes=_num(fmt.get("size"), int),
        bitrate=_num(fmt.get("bit_rate"), int),
        has_video=v is not None,
        has_audio=a is not None,
        video_codec=v.get("codec_name") if v else None,
        audio_codec=a.get("codec_name") if a else None,
        width=width,
        height=height,
        fps=_ratio(v.get("avg_frame_rate") or v.get("r_frame_rate")) if v else None,
        aspect_ratio=aspect,
        audio_channels=_num(a.get("channels"), int) if a else None,
        audio_sample_rate=_num(a.get("sample_rate"), int) if a else None,
        rotation=rotation,
        is_image=is_image,
        details={
            "format_long": fmt.get("format_long_name"),
            "stream_count": len(streams),
            "streams": [_stream_details(x) for x in streams],
            "tags": _clean_tags(fmt.get("tags")),
        },
    )


async def run_ffmpeg(
    args: list[str],
    *,
    duration: Optional[float] = None,
    on_progress: Optional[ProgressCb] = None,
    cancel_event: Optional[asyncio.Event] = None,
    timeout: Optional[float] = None,
) -> None:
    """Run ffmpeg with ``args`` (everything after the binary, minus progress flags)."""
    s = get_settings()
    timeout = timeout or s.job_timeout_seconds
    cmd = [s.ffmpeg_bin, "-hide_banner", "-nostdin", "-loglevel", "error", "-progress", "pipe:1", "-nostats",
           "-filter_threads", str(max(1, s.ffmpeg_threads)),
           *guard_inputs(limit_decoder_threads(args, max(1, s.ffmpeg_threads)))]
    proc = await _spawn(cmd, timeout)

    stderr_buf = bytearray()

    async def read_stderr() -> None:
        assert proc.stderr
        while True:
            chunk = await proc.stderr.read(4096)
            if not chunk:
                break
            if len(stderr_buf) < STDERR_CAP:  # bounded: the rest is read and dropped
                stderr_buf.extend(chunk[: STDERR_CAP - len(stderr_buf)])

    async def read_progress() -> None:
        assert proc.stdout
        while True:
            line = await proc.stdout.readline()
            if not line:
                break
            key, _, val = line.decode(errors="replace").strip().partition("=")
            if key in ("out_time_us", "out_time_ms") and duration and on_progress:
                us = _num(val, int)
                if us is not None and us >= 0:
                    frac = min(0.999, (us / 1_000_000) / duration)
                    r = on_progress(frac)
                    if asyncio.iscoroutine(r):
                        await r

    async def watch_cancel() -> None:
        if cancel_event is None:
            await asyncio.Event().wait()
        await cancel_event.wait()

    readers = asyncio.gather(read_stderr(), read_progress())
    waiter = asyncio.ensure_future(proc.wait())
    canceller = asyncio.ensure_future(watch_cancel())
    try:
        done, _ = await asyncio.wait({waiter, canceller}, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
        if waiter not in done:
            await stop_process(proc)
            if canceller in done:
                raise Cancelled("The job was cancelled.")
            raise ProcessingTimeout("Processing took longer than the allowed time.")
        # Process exited by itself: its pipes hit EOF, so the readers finish promptly. A Cancelled
        # raised by a progress callback surfaces here.
        await readers
    finally:
        canceller.cancel()
        if proc.returncode is None:  # cancelled from outside (job timeout / shutdown) or a callback raised
            await asyncio.shield(stop_process(proc))
        procs.unregister(proc)
        if not readers.done():
            readers.cancel()
            try:
                await readers
            except BaseException:  # noqa: BLE001 - the primary error is already propagating
                pass
    if proc.returncode != 0:
        text = stderr_buf.decode(errors="replace")
        log.warning("ffmpeg failed (exit %s): %s", proc.returncode, _redact(text[-1500:]))
        raise classify_ffmpeg_failure(proc.returncode, text)


STDERR_CAP = 16_384


async def _spawn(cmd: list[str], timeout: float):
    proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                                                stdin=asyncio.subprocess.DEVNULL, start_new_session=True,
                                                preexec_fn=subprocess_limits(timeout))  # nosec B603 - argv list, no shell
    procs.register(proc)
    return proc


async def stop_process(proc, grace: Optional[float] = None) -> None:
    """Graceful then forced termination of a media child and its process group."""
    if proc.returncode is not None:
        return
    grace = get_settings().process_kill_grace_seconds if grace is None else grace
    procs._signal_group(proc.pid, signal.SIGTERM)
    try:
        await asyncio.wait_for(proc.wait(), timeout=grace)
        return
    except asyncio.TimeoutError:
        pass
    log.warning("ffmpeg did not exit after SIGTERM; sending SIGKILL")
    procs._signal_group(proc.pid, signal.SIGKILL)
    try:
        await asyncio.wait_for(proc.wait(), timeout=5)
    except asyncio.TimeoutError:  # pragma: no cover - the kernel always delivers SIGKILL
        log.error("ffmpeg process could not be reaped")


def _redact(text: str) -> str:
    """Drop file-system paths from FFmpeg output before it is logged."""
    import re
    return re.sub(r"(/[\w.\-]+)+", "<path>", text)


def classify_ffmpeg_failure(returncode: Optional[int], stderr: str) -> Exception:
    """Map an FFmpeg failure to a short, user-safe error (never the raw output)."""
    low = stderr.lower()
    if "no space left on device" in low:
        return ProcessingFailed("The server ran out of temporary disk space. Please try again later.", code="insufficient_disk",
                                status_code=507)
    if "cannot allocate memory" in low or "out of memory" in low:
        return ProcessingFailed("The server ran out of memory processing this file. Try a smaller file.", code="memory_pressure",
                                status_code=503)
    if returncode is not None and returncode < 0:
        sig = -returncode
        if sig == signal.SIGXCPU:
            return ProcessingTimeout("Processing used more CPU time than allowed.")
        if sig == signal.SIGXFSZ:
            return ProcessingFailed("The output would be larger than the allowed size.", code="too_large", status_code=413)
        if sig == signal.SIGKILL:
            return ProcessingFailed("Processing was stopped by the server (resource limit).", code="processing_killed")
        return ProcessingFailed("Media processing stopped unexpectedly.", code="processing_crashed")
    if "invalid data found" in low or "moov atom not found" in low or "error while decoding" in low or "corrupt" in low:
        return InvalidFile("The media appears to be damaged or incomplete.")
    if "unknown encoder" in low or "encoder not found" in low or "not supported" in low or "unsupported" in low:
        return ProcessingFailed("This conversion is not supported for this media.", code="unsupported_media", status_code=422)
    return ProcessingFailed("Media processing failed. The file may be damaged or the options unsupported.")
