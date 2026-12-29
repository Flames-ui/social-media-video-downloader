"""FFmpeg / FFprobe execution.

* Always argv lists, never a shell.
* Real progress from ``-progress pipe:1`` (out_time vs. known duration).
* Hard timeout, cooperative cancellation (process is killed), stderr captured
  for logs but never returned to API clients.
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
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Awaitable, Callable, Optional

from ..config import get_settings
from ..errors import Cancelled, InvalidFile, ProcessingFailed, ProcessingTimeout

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

    def to_dict(self) -> dict:
        return dict(self.__dict__)


IMAGE_CODECS = {"png", "mjpeg", "gif", "webp", "bmp", "jpeg2000", "tiff"}


async def probe(path: Path, timeout: float = 30) -> MediaInfo:
    s = get_settings()
    cmd = [s.ffprobe_bin, "-v", "error", *INPUT_GUARD, "-print_format", "json", "-show_format", "-show_streams", "--", str(path)]
    proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                                                preexec_fn=subprocess_limits(timeout))  # nosec B603 - argv list, no shell
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        raise ProcessingTimeout("Inspecting the file took too long.")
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
    cmd = [s.ffmpeg_bin, "-hide_banner", "-nostdin", "-loglevel", "error", "-progress", "pipe:1", "-nostats", *guard_inputs(args)]
    proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                                                preexec_fn=subprocess_limits(timeout))  # nosec B603 - argv list, no shell

    stderr_buf = bytearray()

    async def read_stderr() -> None:
        assert proc.stderr
        while True:
            chunk = await proc.stderr.read(4096)
            if not chunk:
                break
            if len(stderr_buf) < 16_384:
                stderr_buf.extend(chunk)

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
            proc.kill()
            await proc.wait()
            if canceller in done:
                raise Cancelled("The job was cancelled.")
            raise ProcessingTimeout("Processing took longer than the allowed time.")
        # Process exited by itself: its pipes hit EOF, so the readers finish promptly. A Cancelled
        # raised by a progress callback surfaces here.
        await readers
    finally:
        canceller.cancel()
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
        if not readers.done():
            readers.cancel()
            try:
                await readers
            except BaseException:  # noqa: BLE001 - the primary error is already propagating
                pass
    if proc.returncode != 0:
        log.warning("ffmpeg failed (%s): %s", proc.returncode, stderr_buf.decode(errors="replace")[-1500:])
        raise ProcessingFailed("Media processing failed. The file may be damaged or the options unsupported.")
