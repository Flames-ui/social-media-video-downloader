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
            raise ProcessingFailed(INVALID, code="invalid_output")
        if mode == "thumbnail":
            if check_signature(path) != "image":
                raise ProcessingFailed(INVALID, code="invalid_output")
            return None
        info = await probe(path)
    except ProcessingFailed:
        raise
    except AppError:  # InvalidFile / timeout from probe or the signature check
        raise ProcessingFailed(INVALID, code="invalid_output") from None
    if mode == "audio" and not info.has_audio:
        raise ProcessingFailed("The downloaded file has no audio track.", code="invalid_output")
    if mode == "video" and not (info.has_video or info.has_audio):
        raise ProcessingFailed(INVALID, code="invalid_output")
    if not info.duration and not info.is_image:
        raise ProcessingFailed(INVALID, code="invalid_output")
    return info
