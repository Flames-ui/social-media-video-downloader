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
from .context import request_id_var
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
    # request_id is top-level (documented envelope) and also kept inside "error" for clients built on 2.1.
    return JSONResponse({"success": False, "error": {"code": code, "message": message, "request_id": rid, "details": details or {}},
                         "request_id": rid}, status_code=status, headers=headers)


class BodySizeLimit:
    """Pure ASGI guard that counts request-body bytes as they stream in.

    The Content-Length check alone is bypassed by chunked uploads (no
    Content-Length), which Starlette would otherwise spool to disk without
    limit before any handler runs.
    """

    def __init__(self, app, *, single_cap: int, merge_cap: int, message: str):
        self.app, self.single_cap, self.merge_cap, self.message = app, single_cap, merge_cap, message

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope.get("method") not in ("POST", "PUT", "PATCH"):
            return await self.app(scope, receive, send)
        cap = self.merge_cap if scope.get("path", "").endswith("/tools/merge") else self.single_cap
        for k, v in scope.get("headers", []):
            if k == b"content-length" and v.isdigit() and int(v) > cap:
                return await self._reject(scope, send)
        seen = 0
        exceeded = False
        replaced = False

        async def guarded_receive():
            nonlocal seen, exceeded
            msg = await receive()
            if msg["type"] == "http.request":
                seen += len(msg.get("body", b""))
                if seen > cap:
                    exceeded = True
                    raise _BodyTooLarge()
            return msg

        async def guarded_send(msg):
            # Whatever the framework answers after an over-limit body (FastAPI turns parse
            # errors into 400) is replaced by one consistent 413.
            nonlocal replaced
            if exceeded:
                if not replaced:
                    replaced = True
                    await self._reject(scope, send)
                return
            await send(msg)

        try:
            await self.app(scope, guarded_receive, guarded_send)
        except _BodyTooLarge:
            if not replaced:
                await self._reject(scope, send)

    async def _reject(self, scope, send):
        import json
        body = json.dumps({"success": False, "error": {"code": "too_large", "message": self.message,
                                                       "request_id": None, "details": {}}, "request_id": None}).encode()
        await send({"type": "http.response.start", "status": 413,
                    "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode()),
                                (b"connection", b"close")]})
        await send({"type": "http.response.body", "body": body})


class _BodyTooLarge(Exception):
    pass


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
        snap = app.state.jobs.last_memory
        log.info("MTrends Media Tools %s started (storage=%s, max_concurrent_jobs=%d, max_queued=%d, memory_limit=%.0fMB[%s], "
                 "ffmpeg_threads=%d)", __version__, settings.storage_backend, settings.max_concurrent_jobs,
                 settings.max_queued_jobs, (snap.limit_bytes / 1048576) if snap else 0, snap.limit_source if snap else "?",
                 settings.ffmpeg_threads)
        try:
            yield
        finally:
            await app.state.jobs.shutdown()

    app = FastAPI(
        title="MTrends Media Tools API",
        version=__version__,
        description="MTrends Media Tools: media download, conversion and processing backend for https://mtrends.online. "
                    "See API.md and FRONTEND-INTEGRATION.md.",
        contact={"name": "MTrends Media Tools", "url": "https://mtrends.online"},
        lifespan=lifespan,
        docs_url="/docs",
        redoc_url="/redoc",
    )

    upload_cap = settings.max_upload_bytes * settings.max_merge_inputs + 1024 * 1024
    single_cap = settings.max_upload_bytes + 1024 * 1024
    app.add_middleware(BodySizeLimit, single_cap=single_cap, merge_cap=upload_cap,
                       message=f"Uploads are limited to {settings.max_upload_bytes // 1048576} MB per file.")

    app.add_middleware(  # added after BodySizeLimit so CORS wraps it and 413s stay readable by the browser
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=False,
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["Content-Type", "Range"],
        expose_headers=["Content-Disposition", "Content-Length", "Content-Range", "Accept-Ranges", "X-Request-ID", "Retry-After"],
        max_age=600,
    )


    @app.middleware("http")
    async def request_context(request: Request, call_next):
        rid = request.headers.get("x-request-id", "")
        rid = rid if rid.isalnum() and len(rid) <= 64 else secrets.token_hex(8)
        request.state.request_id = rid
        token = request_id_var.set(rid)
        start = time.perf_counter()
        try:
            response = await call_next(request)
        finally:
            request_id_var.reset(token)
        response.headers["X-Request-ID"] = rid
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Cross-Origin-Resource-Policy", "cross-origin")
        if not request.url.path.startswith(("/docs", "/redoc")):
            response.headers.setdefault("Content-Security-Policy", "default-src 'none'; frame-ancestors 'none'")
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
