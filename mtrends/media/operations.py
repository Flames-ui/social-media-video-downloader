"""Media operations. Each builds a validated ffmpeg argv; no user string ever
reaches ffmpeg except numbers and values from fixed allowlists."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path
from typing import Awaitable, Callable, Optional

from ..config import get_settings
from ..errors import InvalidParameter
from .ffmpeg import MediaInfo, probe, run_ffmpeg

Progress = Callable[[float], Awaitable[None] | None]

VIDEO_FORMATS = {
    "mp4": ["-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart"],
    "mov": ["-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart"],
    "webm": ["-c:v", "libvpx-vp9", "-crf", "33", "-b:v", "0", "-deadline", "realtime", "-cpu-used", "8", "-row-mt", "1", "-c:a", "libopus", "-b:a", "96k"],
    "mkv": ["-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-c:a", "aac", "-b:a", "160k"],
}
AUDIO_FORMATS = {
    "mp3": (["-c:a", "libmp3lame"], "b"),
    "aac": (["-c:a", "aac"], "b"),
    "m4a": (["-c:a", "aac"], "b"),
    "wav": (["-c:a", "pcm_s16le"], None),
    "flac": (["-c:a", "flac"], None),
    "ogg": (["-c:a", "libvorbis"], "b"),
    "opus": (["-c:a", "libopus"], "b"),
}
IMAGE_FORMATS = {"jpg": ["-q:v", "3"], "png": [], "webp": ["-quality", "85"]}
AUDIO_BITRATES = {64, 96, 128, 160, 192, 256, 320}
MIME = {
    "mp4": "video/mp4", "mov": "video/quicktime", "webm": "video/webm", "mkv": "video/x-matroska",
    "mp3": "audio/mpeg", "aac": "audio/aac", "m4a": "audio/mp4", "wav": "audio/wav", "flac": "audio/flac",
    "ogg": "audio/ogg", "opus": "audio/ogg", "gif": "image/gif", "jpg": "image/jpeg", "png": "image/png",
    "webp": "image/webp", "zip": "application/zip",
}


@dataclass
class OpContext:
    work_dir: Path
    cancel_event: Optional[asyncio.Event] = None
    on_progress: Optional[Progress] = None

    def out(self, name: str) -> Path:
        return self.work_dir / name


MP4_SAFE_AUDIO = {"aac", "mp3", "alac", "ac3", "eac3"}


def _mp4_audio(info: MediaInfo) -> list[str]:
    """Copy audio into MP4 only when MP4 can carry the codec; otherwise re-encode to AAC.

    Stream-copying e.g. Vorbis from a WebM into an MP4 makes ffmpeg fail.
    """
    if not info.has_audio:
        return ["-an"]
    if (info.audio_codec or "").lower() in MP4_SAFE_AUDIO:
        return ["-c:a", "copy"]
    return ["-c:a", "aac", "-b:a", "160k"]


def _threads() -> list[str]:
    return ["-threads", str(get_settings().ffmpeg_threads)]


def _require_video(info: MediaInfo) -> None:
    if not info.has_video or info.is_image:
        raise InvalidParameter("This tool needs a video file.")


def _require_audio(info: MediaInfo) -> None:
    if not info.has_audio:
        raise InvalidParameter("This file has no audio track.")


def _check_window(info: MediaInfo, start: float, end: Optional[float]) -> float:
    if start < 0:
        raise InvalidParameter("Start time cannot be negative.")
    dur = info.duration or 0
    if dur and start >= dur:
        raise InvalidParameter("Start time is beyond the end of the media.")
    if end is not None:
        if end <= start:
            raise InvalidParameter("End time must be after start time.")
        if dur:
            end = min(end, dur)
        return end - start
    return (dur - start) if dur else 0


async def _run(ctx: OpContext, args: list[str], duration: Optional[float]) -> None:
    await run_ffmpeg(args, duration=duration, on_progress=ctx.on_progress, cancel_event=ctx.cancel_event)


# ---------------------------------------------------------------- video tools

async def convert_video(ctx: OpContext, src: Path, info: MediaInfo, fmt: str) -> Path:
    _require_video(info)
    if fmt not in VIDEO_FORMATS:
        raise InvalidParameter(f"Unsupported video format. Choose one of: {', '.join(VIDEO_FORMATS)}.")
    out = ctx.out(f"converted.{fmt}")
    audio = [] if info.has_audio else ["-an"]
    codec = [a for a in VIDEO_FORMATS[fmt]]
    if not info.has_audio:  # drop audio codec flags
        codec = _strip_audio(codec)
    await _run(ctx, ["-y", "-i", str(src), *_threads(), "-map", "0:v:0", *(["-map", "0:a:0"] if info.has_audio else []), *codec, *audio, str(out)], info.duration)
    return out


def _strip_audio(codec: list[str]) -> list[str]:
    out, skip = [], False
    for i, tok in enumerate(codec):
        if skip:
            skip = False
            continue
        if tok in ("-c:a", "-b:a"):
            skip = True
            continue
        out.append(tok)
    return out


async def compress_video(ctx: OpContext, src: Path, info: MediaInfo, *, target_mb: Optional[float], quality: str, max_height: Optional[int]) -> Path:
    _require_video(info)
    out = ctx.out("compressed.mp4")
    vf = []
    if max_height:
        if max_height not in (240, 360, 480, 540, 720, 1080):
            raise InvalidParameter("max_height must be one of 240, 360, 480, 540, 720, 1080.")
        vf = ["-vf", f"scale=-2:'min({max_height},ih)'"]
    audio = ["-c:a", "aac", "-b:a", "96k"] if info.has_audio else ["-an"]
    if target_mb is not None:
        if not info.duration:
            raise InvalidParameter("Cannot target a size: the media duration is unknown.")
        if not 1 <= target_mb <= 2000:
            raise InvalidParameter("target_mb must be between 1 and 2000.")
        total_kbit = target_mb * 8 * 1024 * 0.95
        audio_kbit = (96 if info.has_audio else 0) * info.duration
        v_kbps = int((total_kbit - audio_kbit) / info.duration)
        if v_kbps < 50:
            raise InvalidParameter("That target size is too small for this video's length.")
        rate = ["-b:v", f"{v_kbps}k", "-maxrate", f"{int(v_kbps * 1.5)}k", "-bufsize", f"{v_kbps * 2}k"]
    else:
        crf = {"high": "23", "medium": "28", "low": "32"}.get(quality)
        if crf is None:
            raise InvalidParameter("quality must be high, medium or low.")
        rate = ["-crf", crf]
    await _run(ctx, ["-y", "-i", str(src), *_threads(), "-map", "0:v:0", *(["-map", "0:a:0"] if info.has_audio else []),
                     "-c:v", "libx264", "-preset", "veryfast", *rate, *vf, "-pix_fmt", "yuv420p", *audio, "-movflags", "+faststart", str(out)], info.duration)
    return out


async def trim(ctx: OpContext, src: Path, info: MediaInfo, *, start: float, end: Optional[float], ext: str) -> Path:
    length = _check_window(info, start, end)
    out = ctx.out(f"trimmed.{ext}")
    if info.has_video and not info.is_image:
        codec = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p"]
        codec += ["-c:a", "aac", "-b:a", "160k"] if info.has_audio else ["-an"]
        tail = ["-movflags", "+faststart"]
    else:
        codec = AUDIO_FORMATS.get(ext, AUDIO_FORMATS["mp3"])[0] + (["-b:a", "192k"] if ext in ("mp3", "aac", "m4a", "ogg", "opus") else [])
        tail = ["-vn"]
    t = ["-t", f"{length:.3f}"] if end is not None else []
    await _run(ctx, ["-y", "-ss", f"{start:.3f}", "-i", str(src), *t, *_threads(), *codec, *tail, str(out)], length or info.duration)
    return out


async def crop(ctx: OpContext, src: Path, info: MediaInfo, *, x: int, y: int, width: int, height: int) -> Path:
    _require_video(info)
    if min(width, height) < 16 or x < 0 or y < 0:
        raise InvalidParameter("Crop area must be at least 16x16 with non-negative x/y.")
    if info.width and info.height and (x + width > info.width or y + height > info.height):
        raise InvalidParameter(f"Crop area exceeds the video size ({info.width}x{info.height}).")
    width -= width % 2
    height -= height % 2
    out = ctx.out("cropped.mp4")
    audio = _mp4_audio(info)
    await _run(ctx, ["-y", "-i", str(src), *_threads(), "-vf", f"crop={width}:{height}:{x}:{y}", "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p", *audio, "-movflags", "+faststart", str(out)], info.duration)
    return out


async def resize(ctx: OpContext, src: Path, info: MediaInfo, *, width: Optional[int], height: Optional[int]) -> Path:
    _require_video(info)
    if not width and not height:
        raise InvalidParameter("Give a width, a height, or both.")
    for v in (width, height):
        if v is not None and not 16 <= v <= 7680:
            raise InvalidParameter("Width and height must be between 16 and 7680.")
    w = str(width - width % 2) if width else "-2"
    h = str(height - height % 2) if height else "-2"
    out = ctx.out("resized.mp4")
    audio = _mp4_audio(info)
    await _run(ctx, ["-y", "-i", str(src), *_threads(), "-vf", f"scale={w}:{h}", "-c:v", "libx264", "-preset", "veryfast", "-crf", "21", "-pix_fmt", "yuv420p", *audio, "-movflags", "+faststart", str(out)], info.duration)
    return out


async def rotate(ctx: OpContext, src: Path, info: MediaInfo, *, degrees: int) -> Path:
    _require_video(info)
    filt = {90: "transpose=1", 180: "transpose=1,transpose=1", 270: "transpose=2"}.get(degrees)
    if not filt:
        raise InvalidParameter("degrees must be 90, 180 or 270.")
    out = ctx.out("rotated.mp4")
    audio = _mp4_audio(info)
    await _run(ctx, ["-y", "-i", str(src), *_threads(), "-vf", filt, "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p", *audio, "-metadata:s:v:0", "rotate=0", "-movflags", "+faststart", str(out)], info.duration)
    return out


async def merge_videos(ctx: OpContext, srcs: list[Path], infos: list[MediaInfo]) -> Path:
    for i in infos:
        _require_video(i)
    first = infos[0]
    w = (first.width or 1280) - (first.width or 1280) % 2
    h = (first.height or 720) - (first.height or 720) % 2
    inputs: list[str] = []
    parts: list[str] = []
    labels: list[str] = []
    for idx, (src, info) in enumerate(zip(srcs, infos)):
        inputs += ["-i", str(src)]
        parts.append(f"[{idx}:v:0]scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps=30,format=yuv420p[v{idx}]")
        if info.has_audio:
            parts.append(f"[{idx}:a:0]aformat=sample_rates=44100:channel_layouts=stereo[a{idx}]")
        else:
            parts.append(f"anullsrc=r=44100:cl=stereo,atrim=duration={info.duration or 1:.3f}[a{idx}]")
        labels.append(f"[v{idx}][a{idx}]")
    graph = ";".join(parts) + ";" + "".join(labels) + f"concat=n={len(srcs)}:v=1:a=1[v][a]"
    out = ctx.out("merged.mp4")
    total = sum(i.duration or 0 for i in infos) or None
    await _run(ctx, ["-y", *inputs, *_threads(), "-filter_complex", graph, "-map", "[v]", "-map", "[a]", "-c:v", "libx264", "-preset", "veryfast", "-crf", "21", "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", str(out)], total)
    return out


async def thumbnail(ctx: OpContext, src: Path, info: MediaInfo, *, at: Optional[float], fmt: str, width: Optional[int]) -> Path:
    _require_video(info)
    if fmt not in IMAGE_FORMATS:
        raise InvalidParameter("Image format must be jpg, png or webp.")
    ts = at if at is not None else min(1.0, (info.duration or 0) / 2)
    if info.duration and ts >= info.duration:
        raise InvalidParameter("Timestamp is beyond the end of the video.")
    vf = ["-vf", f"scale={width - width % 2}:-2"] if width else []
    out = ctx.out(f"thumbnail.{fmt}")
    await _run(ctx, ["-y", "-ss", f"{max(0, ts):.3f}", "-i", str(src), "-frames:v", "1", *vf, *IMAGE_FORMATS[fmt], str(out)], None)
    return out


async def extract_frames(ctx: OpContext, src: Path, info: MediaInfo, *, every_seconds: float, max_frames: int, fmt: str) -> list[Path]:
    _require_video(info)
    if not 0.1 <= every_seconds <= 3600:
        raise InvalidParameter("every_seconds must be between 0.1 and 3600.")
    if not 1 <= max_frames <= 200:
        raise InvalidParameter("max_frames must be between 1 and 200.")
    if fmt not in IMAGE_FORMATS:
        raise InvalidParameter("Image format must be jpg, png or webp.")
    frames_dir = ctx.work_dir / "frames"
    frames_dir.mkdir(exist_ok=True)
    pattern = frames_dir / f"frame_%04d.{fmt}"
    await _run(ctx, ["-y", "-i", str(src), *_threads(), "-vf", f"fps=1/{every_seconds}", "-frames:v", str(max_frames), *IMAGE_FORMATS[fmt], str(pattern)], info.duration)
    return sorted(frames_dir.glob(f"frame_*.{fmt}"))


async def make_gif(ctx: OpContext, src: Path, info: MediaInfo, *, start: float, duration: float, fps: int, width: int) -> Path:
    _require_video(info)
    if not 0.5 <= duration <= 30:
        raise InvalidParameter("GIF duration must be between 0.5 and 30 seconds.")
    if not 1 <= fps <= 30:
        raise InvalidParameter("fps must be between 1 and 30.")
    if not 64 <= width <= 1280:
        raise InvalidParameter("width must be between 64 and 1280.")
    _check_window(info, start, start + duration)
    out = ctx.out("animation.gif")
    graph = f"fps={fps},scale={width}:-1:flags=lanczos,split[a][b];[a]palettegen=stats_mode=diff[p];[b][p]paletteuse=dither=bayer:bayer_scale=5"
    await _run(ctx, ["-y", "-ss", f"{start:.3f}", "-t", f"{duration:.3f}", "-i", str(src), "-filter_complex", graph, "-loop", "0", str(out)], duration)
    return out


# ---------------------------------------------------------------- audio tools

def _audio_args(fmt: str, bitrate: Optional[int]) -> list[str]:
    if fmt not in AUDIO_FORMATS:
        raise InvalidParameter(f"Unsupported audio format. Choose one of: {', '.join(AUDIO_FORMATS)}.")
    codec, uses_bitrate = AUDIO_FORMATS[fmt]
    args = list(codec)
    if uses_bitrate:
        b = bitrate or (320 if fmt == "mp3" else 192)
        if b not in AUDIO_BITRATES:
            raise InvalidParameter(f"bitrate must be one of {sorted(AUDIO_BITRATES)} kbps.")
        args += ["-b:a", f"{b}k"]
    elif bitrate:
        raise InvalidParameter(f"{fmt} is lossless; bitrate does not apply.")
    return args


async def extract_audio(ctx: OpContext, src: Path, info: MediaInfo, *, fmt: str, bitrate: Optional[int]) -> Path:
    _require_audio(info)
    out = ctx.out(f"audio.{fmt}")
    await _run(ctx, ["-y", "-i", str(src), *_threads(), "-map", "0:a:0", "-vn", *_audio_args(fmt, bitrate), str(out)], info.duration)
    return out


async def merge_audio(ctx: OpContext, srcs: list[Path], infos: list[MediaInfo], *, fmt: str, bitrate: Optional[int]) -> Path:
    for i in infos:
        _require_audio(i)
    inputs: list[str] = []
    parts = []
    for idx, src in enumerate(srcs):
        inputs += ["-i", str(src)]
        parts.append(f"[{idx}:a:0]aformat=sample_rates=44100:channel_layouts=stereo[a{idx}]")
    graph = ";".join(parts) + ";" + "".join(f"[a{i}]" for i in range(len(srcs))) + f"concat=n={len(srcs)}:v=0:a=1[a]"
    out = ctx.out(f"merged.{fmt}")
    total = sum(i.duration or 0 for i in infos) or None
    await _run(ctx, ["-y", *inputs, "-filter_complex", graph, "-map", "[a]", *_audio_args(fmt, bitrate), str(out)], total)
    return out


async def normalize_audio(ctx: OpContext, src: Path, info: MediaInfo, *, fmt: str, target_lufs: float) -> Path:
    _require_audio(info)
    if not -30 <= target_lufs <= -5:
        raise InvalidParameter("target_lufs must be between -30 and -5.")
    out = ctx.out(f"normalized.{fmt}")
    await _run(ctx, ["-y", "-i", str(src), "-map", "0:a:0", "-vn", "-af", f"loudnorm=I={target_lufs}:TP=-1.5:LRA=11", "-ar", "48000" if fmt != "mp3" else "44100", *_audio_args(fmt, None if fmt in ("wav", "flac") else 192), str(out)], info.duration)
    return out


# ---------------------------------------------------------------- image tools

def _image_quality_args(fmt: str, quality: Optional[int]) -> list[str]:
    """quality 1-100 (higher = better, larger). PNG is lossless: quality sets compression effort only."""
    if quality is None:
        return list(IMAGE_FORMATS[fmt])
    if not 1 <= quality <= 100:
        raise InvalidParameter("quality must be between 1 and 100.")
    if fmt == "jpg":
        return ["-q:v", str(max(2, min(31, round(31 - (quality / 100) * 29))))]
    if fmt == "webp":
        return ["-quality", str(quality)]
    return ["-compression_level", str(max(0, min(9, round(9 - quality / 100 * 9))))]


async def image_convert(ctx: OpContext, src: Path, info: MediaInfo, *, fmt: str, width: Optional[int], height: Optional[int],
                        quality: Optional[int] = None) -> Path:
    if not info.has_video:
        raise InvalidParameter("This tool needs an image file.")
    if fmt not in IMAGE_FORMATS:
        raise InvalidParameter("Image format must be jpg, png or webp.")
    vf = []
    if width or height:
        for v in (width, height):
            if v is not None and not 1 <= v <= 10000:
                raise InvalidParameter("Width and height must be between 1 and 10000.")
        vf = ["-vf", f"scale={width or -1}:{height or -1}"]
    out = ctx.out(f"image.{fmt}")
    await _run(ctx, ["-y", "-i", str(src), "-frames:v", "1", *vf, *_image_quality_args(fmt, quality), str(out)], None)
    return out


async def split_clips(ctx: OpContext, src: Path, info: MediaInfo, *, clip_seconds: int) -> list[Path]:
    """Split into consecutive clips (e.g. 30 s for WhatsApp Status).

    Each clip is encoded separately with exact -ss/-t windows; the segment
    muxer was rejected because it can only cut on keyframes and produced
    clips longer than the limit in testing.
    """
    _require_video(info)
    if not 5 <= clip_seconds <= 600:
        raise InvalidParameter("clip_seconds must be between 5 and 600.")
    if not info.duration:
        raise InvalidParameter("Cannot split: the media duration is unknown.")
    clips_dir = ctx.work_dir / "clips"
    clips_dir.mkdir(exist_ok=True)
    import math
    n = max(1, math.ceil(info.duration / clip_seconds - 0.02))  # ignore a sub-second tail
    if n > 200:
        raise InvalidParameter("That would create more than 200 clips; choose a longer clip length.")
    audio = ["-c:a", "aac", "-b:a", "128k"] if info.has_audio else ["-an"]
    outer = ctx.on_progress
    out: list[Path] = []
    for i in range(n):
        start = i * clip_seconds
        length = min(clip_seconds, info.duration - start)
        target = clips_dir / f"clip_{i + 1:03d}.mp4"

        async def step(frac: float, i=i) -> None:
            if outer:
                r = outer((i + frac) / n)
                if asyncio.iscoroutine(r):
                    await r
        await run_ffmpeg(["-y", "-ss", f"{start:.3f}", "-i", str(src), "-t", f"{length:.3f}", *_threads(), "-c:v", "libx264",
                          "-preset", "veryfast", "-crf", "24", "-pix_fmt", "yuv420p", *audio, "-movflags", "+faststart", str(target)],
                         duration=length, on_progress=step, cancel_event=ctx.cancel_event)
        out.append(target)
    return out
