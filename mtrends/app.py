"""FastAPI application factory."""
from __future__ import annotations

import logging
import secrets
import time
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import __version__
from .config import get_settings
from .errors import AppError
from .jobs.manager import JobManager

log = logging.getLogger("mtrends")


def _configure_logging(level: str) -> None:
    logging.basicConfig(level=level, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)


def _error(status: int, code: str, message: str, request: Request, details: dict | None = None) -> JSONResponse:
    rid = getattr(request.state, "request_id", None)
    headers = {}
    if details and "retry_after" in details:
        headers["Retry-After"] = str(details["retry_after"])
    return JSONResponse({"success": False, "error": {"code": code, "message": message, "request_id": rid, "details": details or {}}},
                        status_code=status, headers=headers)


def _is_legacy(request: Request) -> bool:
    return not request.url.path.startswith("/api/v1")


def create_app() -> FastAPI:
    settings = get_settings()
    _configure_logging(settings.log_level)
    settings.data_dir.mkdir(parents=True, exist_ok=True)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if settings.signing_secret_is_ephemeral:
            log.warning("SIGNING_SECRET is not set: using a random secret. Download links break on restart. Set it in production.")
        app.state.jobs = JobManager(settings)
        await app.state.jobs.start()
        log.info("MTrends Media Tools %s started (storage=%s, workers=%d)", __version__, settings.storage_backend,
                 settings.max_concurrent_jobs)
        try:
            yield
        finally:
            await app.state.jobs.shutdown()

    app = FastAPI(
        title="MTrends Media Tools API",
        version=__version__,
        description="Media download, conversion and processing backend for https://mtrends.online. See API.md.",
        lifespan=lifespan,
        docs_url="/docs",
        redoc_url="/redoc",
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=False,
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["Content-Type", "Range"],
        expose_headers=["Content-Disposition", "Content-Length", "Content-Range", "Accept-Ranges", "X-Request-ID", "Retry-After"],
        max_age=600,
    )

    upload_cap = settings.max_upload_bytes * settings.max_merge_inputs + 1024 * 1024
    single_cap = settings.max_upload_bytes + 1024 * 1024

    @app.middleware("http")
    async def request_context(request: Request, call_next):
        rid = request.headers.get("x-request-id", "")
        rid = rid if rid.isalnum() and len(rid) <= 64 else secrets.token_hex(8)
        request.state.request_id = rid
        if request.method == "POST":
            cl = request.headers.get("content-length")
            cap = upload_cap if request.url.path.endswith("/tools/merge") else single_cap
            if cl and cl.isdigit() and int(cl) > cap:
                return _error(413, "too_large", f"Uploads are limited to {settings.max_upload_bytes // 1048576} MB per file.", request)
        start = time.perf_counter()
        response = await call_next(request)
        response.headers["X-Request-ID"] = rid
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault("X-Frame-Options", "DENY")
        log.info("%s %s %s %.0fms rid=%s", request.method, request.url.path, response.status_code,
                 (time.perf_counter() - start) * 1000, rid)
        return response

    @app.exception_handler(AppError)
    async def app_error(request: Request, exc: AppError):
        if _is_legacy(request) and request.url.path not in ("/",):
            return JSONResponse({"detail": exc.message}, status_code=exc.status_code)
        return _error(exc.status_code, exc.code, exc.message, request, exc.details)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError):
        errs = [{"field": ".".join(str(p) for p in e.get("loc", [])[1:]), "message": e.get("msg")} for e in exc.errors()][:10]
        if _is_legacy(request):
            return JSONResponse({"detail": errs}, status_code=422)
        return _error(422, "invalid_request", "The request is invalid.", request, {"fields": errs})

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException):
        if _is_legacy(request):
            return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)
        code = {404: "not_found", 405: "method_not_allowed"}.get(exc.status_code, "http_error")
        return _error(exc.status_code, code, str(exc.detail), request)

    @app.exception_handler(Exception)
    async def unhandled(request: Request, exc: Exception):
        log.exception("unhandled error rid=%s", getattr(request.state, "request_id", None))
        return _error(500, "internal_error", "An unexpected error occurred.", request)

    from .api import health, v1
    app.include_router(health.router)
    app.include_router(v1.router)
    if settings.enable_legacy_routes:
        from .api import legacy
        app.include_router(legacy.router)

    @app.get("/", tags=["health"])
    async def root():
        return {"message": "MTrends Media Tools API operational", "status": "active", "version": __version__,
                "docs": "/docs", "platforms": "/api/v1/platforms"}

    return app
