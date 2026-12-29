"""Receiving untrusted uploads safely."""
from __future__ import annotations

from pathlib import Path
from typing import Optional

from fastapi import UploadFile

from ..config import get_settings
from ..errors import InvalidFile, InvalidParameter, NotFound, TooLarge
from ..media.ffmpeg import MediaInfo, probe
from ..security.files import ALLOWED_EXTENSIONS, check_signature
from ..security.signing import verify_token
from ..storage import get_storage

CHUNK = 1024 * 1024


async def save_upload(upload: UploadFile, dest_dir: Path, index: int = 0, *, expect: tuple[str, ...] = ("video", "audio")) -> tuple[Path, MediaInfo]:
    s = get_settings()
    original = (upload.filename or "").rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
    ext = original.rsplit(".", 1)[-1].lower() if "." in original else ""
    if ext and ext not in ALLOWED_EXTENSIONS:
        raise InvalidFile("This file type is not supported.")
    dest = dest_dir / f"input_{index}.{ext or 'bin'}"  # never use the client's filename on disk
    total = 0
    with open(dest, "wb") as fh:
        while True:
            chunk = await upload.read(CHUNK)
            if not chunk:
                break
            total += len(chunk)
            if total > s.max_upload_bytes:
                raise TooLarge(f"Uploads are limited to {s.max_upload_bytes // (1024 * 1024)} MB.")
            fh.write(chunk)
    await upload.close()
    if total == 0:
        raise InvalidFile("The uploaded file is empty.")
    return dest, await validate_media(dest, expect)


async def validate_media(path: Path, expect: tuple[str, ...]) -> MediaInfo:
    s = get_settings()
    family = check_signature(path)
    if family not in expect:
        want = " or ".join(expect)
        raise InvalidFile(f"This tool needs a {want} file.")
    info = await probe(path)
    if info.duration and info.duration > s.max_media_duration_seconds:
        raise TooLarge("The media is longer than the allowed maximum duration.")
    return info


async def resolve_source(*, file: Optional[UploadFile], source_job_id: Optional[str], source_output: Optional[str],
                         source_token: Optional[str], dest_dir: Path, index: int = 0,
                         expect: tuple[str, ...] = ("video", "audio")) -> tuple[Path, MediaInfo, Optional[str]]:
    """Input is either an upload or the signed output of an earlier job (tool chaining).

    Returns (path, info, title_hint).
    """
    if file is not None and getattr(file, "filename", None):
        p, info = await save_upload(file, dest_dir, index, expect=expect)
        title = (file.filename or "").rsplit(".", 1)[0] or None
        return p, info, title
    if source_job_id:
        if not (source_output and source_token):
            raise InvalidParameter("source_output and source_token are required with source_job_id.")
        if not verify_token(get_settings().signing_secret, source_job_id, source_output, source_token):
            raise NotFound("The source file link is invalid or has expired.")
        import asyncio
        import re
        ext = Path(source_output).suffix.lower()
        if not re.fullmatch(r"\.[a-z0-9]{1,5}", ext):
            raise InvalidParameter("Invalid source_output.")
        dest = dest_dir / f"input_{index}{ext}"
        try:
            found = await asyncio.to_thread(get_storage().fetch_to, source_job_id, source_output, dest)
        except Exception:
            found = False
        if not found:
            raise NotFound("The source file has expired or does not exist.")
        return dest, await validate_media(dest, expect), None
    raise InvalidParameter("Upload a file, or pass source_job_id/source_output/source_token from a previous job.")
