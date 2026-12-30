"""Check that a downloaded file is real media before it is offered to a user.

A platform can answer with an HTML error page, a truncated file or an empty
container; yt-dlp and plain HTTP servers do not always notice. A job only
succeeds after ffprobe (or, for thumbnails, the image signature) confirms the
file is what the user asked for.
"""
from __future__ import annotations

from pathlib import Path

from ..errors import AppError, ProcessingFailed
from ..security.files import check_signature
from .ffmpeg import MediaInfo, probe

INVALID = "The platform returned a file that is not valid media. Please try again or choose another quality."


async def verify_download(path: Path, mode: str) -> MediaInfo | None:
    """Raise ProcessingFailed(code=invalid_output) unless ``path`` is valid for ``mode``.

    Returns the probed MediaInfo for audio/video (None for thumbnails).
    """
    try:
        if not path.is_file() or path.stat().st_size == 0:
            raise ProcessingFailed(INVALID, code="invalid_output", details={"output_reason": "empty_file"})
        if mode == "thumbnail":
            if check_signature(path) != "image":
                raise ProcessingFailed(INVALID, code="invalid_output")
            return None
        info = await probe(path)
    except ProcessingFailed:
        raise
    except AppError:  # InvalidFile / timeout from probe or the signature check
        raise ProcessingFailed(INVALID, code="invalid_output", details=_file_hint(path)) from None
    if mode == "audio" and not info.has_audio:
        raise ProcessingFailed("The downloaded file has no audio track.", code="invalid_output")
    if mode == "video" and not (info.has_video or info.has_audio):
        raise ProcessingFailed(INVALID, code="invalid_output", details={"output_reason": "no_streams"})
    if not info.duration and not info.is_image:
        raise ProcessingFailed(INVALID, code="invalid_output", details={"output_reason": "no_duration"})
    return info


def _file_hint(path: Path) -> dict:
    """Safe facts about a rejected file (size bucket and what its first bytes look like), never its content."""
    try:
        size = path.stat().st_size
        with open(path, "rb") as fh:
            head = fh.read(64).lstrip().lower()
    except OSError:
        return {"output_reason": "unreadable"}
    looks = ("html" if head.startswith((b"<!doctype", b"<html", b"<")) else "json" if head.startswith((b"{", b"["))
             else "mp4_container" if head[4:8] in (b"ftyp", b"moov", b"styp") else "unknown")
    return {"output_reason": "probe_failed", "output_kb": size // 1024, "output_looks_like": looks}
