"""File validation helpers: signatures, safe names, safe paths."""
from __future__ import annotations

import re
import secrets
import unicodedata
from pathlib import Path

from ..errors import InvalidFile

# (offset, signature bytes, family)
_SIGNATURES: list[tuple[int, bytes, str]] = [
    (4, b"ftyp", "video"),          # MP4 / MOV / M4A / 3GP (family refined by ffprobe)
    (0, b"\x1a\x45\xdf\xa3", "video"),  # Matroska / WebM
    (0, b"RIFF", "riff"),           # WAV / AVI / WEBP
    (0, b"OggS", "audio"),          # Ogg (Vorbis/Opus/Theora)
    (0, b"fLaC", "audio"),
    (0, b"ID3", "audio"),           # MP3 with ID3
    (0, b"\xff\xfb", "audio"), (0, b"\xff\xf3", "audio"), (0, b"\xff\xf2", "audio"),  # MP3 frames
    (0, b"\xff\xf1", "audio"), (0, b"\xff\xf9", "audio"),  # AAC ADTS
    (0, b"FLV", "video"),
    (0, b"\x00\x00\x01\xba", "video"), (0, b"\x00\x00\x01\xb3", "video"),  # MPEG-PS
    (0, b"\x47", "mpegts"),         # MPEG-TS sync byte; must repeat every 188 bytes (checked below)
    (0, b"0&\xb2u\x8ef\xcf\x11", "video"),  # ASF / WMV
    (0, b"\x89PNG\r\n\x1a\n", "image"),
    (0, b"\xff\xd8\xff", "image"),
    (0, b"GIF87a", "image"), (0, b"GIF89a", "image"),
    (0, b"BM", "image"),
]

ALLOWED_EXTENSIONS = {
    "mp4", "m4v", "mov", "mkv", "webm", "avi", "flv", "wmv", "mpg", "mpeg", "ts", "3gp",
    "mp3", "wav", "aac", "m4a", "flac", "ogg", "opus", "wma",
    "png", "jpg", "jpeg", "gif", "webp", "bmp",
}


SNIFF_BYTES = 1024


def sniff_family(head: bytes) -> str | None:
    for offset, sig, family in _SIGNATURES:
        if head[offset:offset + len(sig)] == sig:
            if family == "mpegts":
                # A lone 'G' is not evidence of a transport stream (any text starting with G matched).
                if len(head) >= 377 and head[188] == 0x47 and head[376] == 0x47:
                    return "video"
                continue
            if family == "riff":
                kind = head[8:12]
                return {b"WAVE": "audio", b"AVI ": "video", b"WEBP": "image"}.get(kind)
            return family
    return None


def check_signature(path: Path) -> str:
    with open(path, "rb") as fh:
        head = fh.read(SNIFF_BYTES)
    family = sniff_family(head)
    if family is None:
        raise InvalidFile("The file is not a recognised audio, video or image format.")
    return family


def random_name(ext: str) -> str:
    ext = re.sub(r"[^a-z0-9]", "", ext.lower())[:5] or "bin"
    return f"{secrets.token_hex(12)}.{ext}"


def clean_title(title: str | None, max_len: int = 80) -> str:
    """User-facing download filename stem (ASCII, no path characters)."""
    if not title:
        return "mtrends-media"
    t = unicodedata.normalize("NFKD", str(title)).encode("ascii", "ignore").decode("ascii")
    t = re.sub(r"[^\w\s-]", "", t)
    t = re.sub(r"[-\s]+", "_", t).strip("_")
    return t[:max_len] or "mtrends-media"


def safe_child(base: Path, name: str) -> Path:
    """Resolve name inside base, rejecting traversal."""
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,128}", name) or name.startswith("."):
        raise InvalidFile("Invalid file name.")
    p = (base / name).resolve()
    if base.resolve() not in p.parents:
        raise InvalidFile("Invalid file name.")
    return p
