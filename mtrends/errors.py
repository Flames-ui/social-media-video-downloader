"""Structured errors. Messages are safe to show users; internals stay in logs."""
from __future__ import annotations


class AppError(Exception):
    status_code = 400
    code = "bad_request"

    def __init__(self, message: str, *, code: str | None = None, status_code: int | None = None, details: dict | None = None):
        super().__init__(message)
        self.message = message
        if code:
            self.code = code
        if status_code:
            self.status_code = status_code
        self.details = details or {}


class InvalidURL(AppError):
    code = "invalid_url"


class BlockedURL(AppError):
    code = "blocked_url"


class UnsupportedPlatform(AppError):
    status_code = 422
    code = "unsupported_platform"


class MediaUnavailable(AppError):
    status_code = 422
    code = "media_unavailable"


class AuthRequired(AppError):
    status_code = 422
    code = "authentication_required"


class TooLarge(AppError):
    status_code = 413
    code = "too_large"


class InvalidFile(AppError):
    status_code = 415
    code = "invalid_file"


class InvalidParameter(AppError):
    status_code = 422
    code = "invalid_parameter"


class NotFound(AppError):
    status_code = 404
    code = "not_found"


class Conflict(AppError):
    status_code = 409
    code = "conflict"


class RateLimited(AppError):
    status_code = 429
    code = "rate_limited"


class Busy(AppError):
    status_code = 503
    code = "server_busy"


class ProcessingFailed(AppError):
    status_code = 500
    code = "processing_failed"


class ProcessingTimeout(AppError):
    status_code = 504
    code = "processing_timeout"


class Cancelled(AppError):
    status_code = 409
    code = "cancelled"
