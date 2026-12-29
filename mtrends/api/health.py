from __future__ import annotations

import shutil
import time

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from .. import __version__
from ..config import get_settings
from ..media.ffmpeg import ffmpeg_available
from ..storage import get_storage

router = APIRouter(tags=["health"])


@router.get("/health", summary="Liveness: the process is up")
async def health():
    return {"status": "ok", "version": __version__}


@router.get("/ready", summary="Readiness: dependencies usable")
async def ready(request: Request):
    s = get_settings()
    mgr = request.app.state.jobs
    disk = shutil.disk_usage(s.data_dir)
    try:
        import yt_dlp.version
        ytv = yt_dlp.version.__version__
    except Exception:  # pragma: no cover
        ytv = None
    checks = {
        "database": mgr.store.ping(),
        "storage": get_storage().healthy(),
        "ffmpeg": ffmpeg_available(),
        "yt_dlp": ytv is not None,
        "disk_free_mb_ok": disk.free > 1024 * 1024 * 1024,
        "cleanup_loop": mgr.last_cleanup is not None and time.time() - mgr.last_cleanup < s.cleanup_interval_seconds * 3,
    }
    ready_ = all(checks.values())
    body = {
        "status": "ready" if ready_ else "degraded",
        "checks": checks,
        "details": {
            "version": __version__,
            "yt_dlp_version": ytv,
            "storage_backend": get_storage().name,
            "disk_free_mb": disk.free // (1024 * 1024),
            "jobs": mgr.stats(),
            "signing_secret_ephemeral": s.signing_secret_is_ephemeral,
        },
    }
    return JSONResponse(body, status_code=200 if ready_ else 503)
