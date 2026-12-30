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


@router.get("/health", summary="Liveness: the process is up (used by Render's health check)")
async def health(request: Request):
    # Cheap and dependency-free on purpose: a busy or memory-pressured instance is still alive and must not
    # be restarted by the platform. Use /ready for "can it take work".
    mgr = getattr(request.app.state, "jobs", None)
    return {"status": "ok", "version": __version__,
            "accepting_jobs": bool(mgr and mgr.started and not mgr.shutting_down)}


@router.get("/ready", summary="Readiness: dependencies usable")
async def ready(request: Request):
    s = get_settings()
    mgr = request.app.state.jobs
    disk = shutil.disk_usage(s.data_dir)
    snap = mgr.sample_resources()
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
        "disk_free_mb_ok": disk.free >= s.min_free_disk_mb * 1024 * 1024,
        "memory_ok": snap.used_bytes < snap.hard_bytes,
        "job_manager": mgr.started and not mgr.shutting_down,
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
            "min_free_disk_mb": s.min_free_disk_mb,
            "memory": snap.to_dict(),
            "accepting_jobs": snap.used_bytes < snap.soft_bytes and mgr.started and not mgr.shutting_down,
            "jobs": mgr.stats(),
            "signing_secret_ephemeral": s.signing_secret_is_ephemeral,
        },
    }
    return JSONResponse(body, status_code=200 if ready_ else 503)
