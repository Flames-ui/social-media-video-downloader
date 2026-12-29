"""Deprecated compatibility shim for the original WhatsApp processor.

The WhatsApp pipeline now lives in the MTrends engine and is exposed as
``POST /api/v1/tools/whatsapp`` (MP4 under 16 MB, 30-second Status clips, MP3).
This module keeps the old import names working for any external script.

Fixed here: the original ``ffprobe_info`` used ``eval()`` on ffprobe output
(code-execution risk). It now parses frame rates with ``fractions.Fraction``.
"""
from __future__ import annotations

import json
import subprocess
from fractions import Fraction

WHATSAPP_MAX_MB = 16
WHATSAPP_MAX_BYTES = 16 * 1024 * 1024
WHATSAPP_MAX_WIDTH = 720
WHATSAPP_STATUS_DURATION = 30


def _fps(value: str) -> float:
    try:
        return float(Fraction(value))
    except (ValueError, ZeroDivisionError, TypeError):
        return 0.0


def ffprobe_info(input_path: str) -> dict:
    """Same return shape as before, without eval()."""
    cmd = ["ffprobe", "-v", "quiet", "-print_format", "json", "-show_streams", "-show_format", "--", input_path]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=30, check=False)
        data = json.loads(result.stdout or "{}")
    except (subprocess.TimeoutExpired, ValueError, OSError):
        return {"duration": 0, "size_bytes": 0, "size_mb": 0, "width": 0, "height": 0}
    v = next((s for s in data.get("streams", []) if s.get("codec_type") == "video"), {})
    a = next((s for s in data.get("streams", []) if s.get("codec_type") == "audio"), {})
    fmt = data.get("format", {})
    size = int(fmt.get("size", 0) or 0)
    return {
        "duration": float(fmt.get("duration", 0) or 0),
        "size_bytes": size,
        "size_mb": size / (1024 * 1024),
        "width": int(v.get("width", 0) or 0),
        "height": int(v.get("height", 0) or 0),
        "video_codec": v.get("codec_name", ""),
        "audio_codec": a.get("codec_name", ""),
        "fps": _fps(v.get("r_frame_rate", "30/1")),
    }


def calculate_target_bitrate(duration: float, target_mb: float = 15.0) -> int:
    if duration <= 0:
        return 1000
    target_bits = target_mb * 8 * 1024 * 1024
    audio_bits = 128 * 1024 * duration
    return max(200, min(4000, int((target_bits - audio_bits) / duration / 1024)))
