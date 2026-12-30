"""Runtime configuration, read once from environment variables.

Every value has a safe default so the service starts locally with no .env file.
See ENVIRONMENT.md for the full list.
"""
from __future__ import annotations

import logging
import os
import re
import secrets
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

log = logging.getLogger("mtrends.config")


def _int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw)
    except ValueError as exc:  # fail fast on typos
        raise RuntimeError(f"Environment variable {name} must be an integer, got {raw!r}") from exc


def _bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _list(name: str, default: list[str]) -> list[str]:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    return [x.strip() for x in raw.split(",") if x.strip()]


@dataclass(frozen=True)
class Settings:
    env: str = "development"
    data_dir: Path = Path("/tmp/mtrends")  # nosec B108 - dev default; Docker sets DATA_DIR=/data
    storage_backend: str = "local"  # local | s3 | r2http (Cloudflare Containers: R2 through the Worker binding)
    r2_gateway_url: str = "http://media-r2.internal"
    r2_prefix: str = "media/"
    # Shared with the Cloudflare gateway Worker. Lets the gateway assign job ids (idempotent submission and
    # resubmission after a container restart). Empty = feature off.
    internal_token: str = ""
    s3_bucket: str = ""
    s3_endpoint_url: str = ""
    s3_region: str = ""
    s3_prefix: str = "mtrends/"
    public_base_url: str = ""

    signing_secret: str = ""
    signing_secret_is_ephemeral: bool = False
    download_link_ttl: int = 3600

    cors_origins: list[str] = field(default_factory=lambda: ["https://mtrends.online", "https://www.mtrends.online"])

    # Conservative defaults sized for a 512 MB / 0.1 CPU host (Render Free). Raise them with environment
    # variables on bigger machines; see DEPLOYMENT.md "Increasing concurrency safely".
    max_concurrent_jobs: int = 1
    max_queued_jobs: int = 5
    max_active_jobs_per_client: int = 1
    job_ttl_seconds: int = 900
    job_timeout_seconds: int = 300
    stall_timeout_seconds: int = 300
    cleanup_interval_seconds: int = 120

    max_download_bytes: int = 100 * 1024 * 1024
    max_upload_bytes: int = 25 * 1024 * 1024
    max_media_duration_seconds: int = 1800

    # Memory / disk guards (mtrends/resources.py)
    memory_limit_mb: int = 0  # 0 = detect from the container cgroup, else 512
    memory_soft_limit_percent: int = 75  # refuse new jobs above this
    memory_hard_limit_percent: int = 90  # stop the newest running job above this
    resource_check_interval_seconds: int = 5
    min_free_disk_mb: int = 512
    process_kill_grace_seconds: float = 3.0
    analyze_concurrency: int = 2
    max_merge_inputs: int = 10

    rate_limit_per_minute: int = 30
    rate_limit_jobs_per_hour: int = 60
    trust_proxy_headers: bool = False
    trusted_proxy_hops: int = 1
    max_image_pixels: int = 50_000_000
    max_streams: int = 8
    poll_rate_limit_per_minute: int = 240

    allow_generic_extractor: bool = False
    allow_direct_media_urls: bool = True
    ytdlp_cookies_file: str = ""
    # YouTube InnerTube clients yt-dlp tries, in order ("default" = yt-dlp's own choice). More clients = more chances
    # one is not blocked from a data-centre IP, at the cost of extra requests per analysis.
    youtube_player_clients: tuple = ("default", "web_embedded", "android_vr", "mweb")
    ffmpeg_threads: int = 1
    ffmpeg_bin: str = "ffmpeg"
    ffprobe_bin: str = "ffprobe"

    enable_legacy_routes: bool = True
    log_level: str = "INFO"

    @property
    def is_production(self) -> bool:
        return self.env == "production"

    @property
    def storage_dir(self) -> Path:
        return self.data_dir / "storage"

    @property
    def work_dir(self) -> Path:
        return self.data_dir / "work"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "jobs.sqlite3"


def load_settings() -> Settings:
    secret = os.environ.get("SIGNING_SECRET", "").strip()
    ephemeral = False
    if not secret:
        secret = secrets.token_urlsafe(32)
        ephemeral = True
    s = Settings(
        env=os.environ.get("APP_ENV", "development").strip().lower(),
        data_dir=Path(os.environ.get("DATA_DIR", "/tmp/mtrends")),  # nosec B108
        storage_backend=os.environ.get("STORAGE_BACKEND", "local").strip().lower(),
        r2_gateway_url=os.environ.get("R2_GATEWAY_URL", "http://media-r2.internal").rstrip("/"),
        r2_prefix=os.environ.get("R2_PREFIX", "media/"),
        internal_token=os.environ.get("INTERNAL_TOKEN", "").strip(),
        s3_bucket=os.environ.get("S3_BUCKET", ""),
        s3_endpoint_url=os.environ.get("S3_ENDPOINT_URL", ""),
        s3_region=os.environ.get("S3_REGION", ""),
        s3_prefix=os.environ.get("S3_PREFIX", "mtrends/"),
        public_base_url=os.environ.get("PUBLIC_BASE_URL", "").rstrip("/"),
        signing_secret=secret,
        signing_secret_is_ephemeral=ephemeral,
        download_link_ttl=_int("DOWNLOAD_LINK_TTL_SECONDS", 3600),
        cors_origins=_list("CORS_ORIGINS", ["https://mtrends.online", "https://www.mtrends.online"]),
        max_concurrent_jobs=max(1, _int("MAX_CONCURRENT_JOBS", 1)),
        max_queued_jobs=max(1, _int("MAX_QUEUED_JOBS", 5)),
        max_active_jobs_per_client=max(1, _int("MAX_ACTIVE_JOBS_PER_CLIENT", 1)),
        job_ttl_seconds=max(60, _int("JOB_TTL_SECONDS", 900)),
        job_timeout_seconds=max(10, _int("JOB_TIMEOUT_SECONDS", 300)),
        stall_timeout_seconds=max(30, _int("STALL_TIMEOUT_SECONDS", 300)),
        cleanup_interval_seconds=max(10, _int("CLEANUP_INTERVAL_SECONDS", 120)),
        max_download_bytes=_int("MAX_DOWNLOAD_MB", 100) * 1024 * 1024,
        max_upload_bytes=_int("MAX_UPLOAD_MB", 25) * 1024 * 1024,
        max_media_duration_seconds=_int("MAX_MEDIA_DURATION_SECONDS", 1800),
        memory_limit_mb=max(0, _int("MEMORY_LIMIT_MB", 0)),
        memory_soft_limit_percent=min(99, max(10, _int("MEMORY_SOFT_LIMIT_PERCENT", 75))),
        memory_hard_limit_percent=min(99, max(10, _int("MEMORY_HARD_LIMIT_PERCENT", 90))),
        resource_check_interval_seconds=max(1, _int("RESOURCE_CHECK_INTERVAL_SECONDS", 5)),
        min_free_disk_mb=max(0, _int("MIN_FREE_DISK_MB", 512)),
        process_kill_grace_seconds=max(0.5, float(_int("PROCESS_KILL_GRACE_SECONDS", 3))),
        analyze_concurrency=max(1, _int("ANALYZE_CONCURRENCY", 2)),
        max_merge_inputs=max(2, _int("MAX_MERGE_INPUTS", 10)),
        rate_limit_per_minute=_int("RATE_LIMIT_PER_MINUTE", 30),
        rate_limit_jobs_per_hour=_int("RATE_LIMIT_JOBS_PER_HOUR", 60),
        trust_proxy_headers=_bool("TRUST_PROXY_HEADERS", False),
        trusted_proxy_hops=max(1, _int("TRUSTED_PROXY_HOPS", 1)),
        max_image_pixels=max(1_000_000, _int("MAX_IMAGE_PIXELS", 50_000_000)),
        max_streams=max(2, _int("MAX_STREAMS", 8)),
        poll_rate_limit_per_minute=_int("POLL_RATE_LIMIT_PER_MINUTE", 240),
        allow_generic_extractor=_bool("ALLOW_GENERIC_EXTRACTOR", False),
        allow_direct_media_urls=_bool("ALLOW_DIRECT_MEDIA_URLS", True),
        ytdlp_cookies_file=os.environ.get("YTDLP_COOKIES_FILE", ""),
        youtube_player_clients=tuple(c.strip() for c in os.environ.get("YTDLP_YOUTUBE_CLIENTS", "default,web_embedded,android_vr,mweb").split(",") if re.fullmatch(r"-?[a-z_]{2,30}", c.strip())),
        ffmpeg_threads=max(1, _int("FFMPEG_THREADS", 1)),
        ffmpeg_bin=os.environ.get("FFMPEG_BIN", "ffmpeg"),
        ffprobe_bin=os.environ.get("FFPROBE_BIN", "ffprobe"),
        enable_legacy_routes=_bool("ENABLE_LEGACY_ROUTES", True),
        log_level=os.environ.get("LOG_LEVEL", "INFO").upper(),
    )
    validate_settings(s)
    return s


MIN_SECRET_LENGTH = 32


def validate_settings(s: Settings) -> None:
    """Refuse unsafe configurations. In production a missing/weak secret is fatal."""
    if s.env not in {"development", "test", "staging", "production"}:
        raise RuntimeError("APP_ENV must be development, test, staging or production")
    if s.is_production:
        if s.signing_secret_is_ephemeral:
            raise RuntimeError("SIGNING_SECRET is required when APP_ENV=production (download links must survive restarts).")
        if len(s.signing_secret) < MIN_SECRET_LENGTH:
            raise RuntimeError(f"SIGNING_SECRET must be at least {MIN_SECRET_LENGTH} characters in production.")
        if "*" in s.cors_origins:
            raise RuntimeError("CORS_ORIGINS='*' is not allowed in production; list the MTrends origins.")
        if s.public_base_url and not s.public_base_url.startswith("https://"):
            raise RuntimeError("PUBLIC_BASE_URL must use https:// in production.")
    if s.storage_backend not in {"local", "s3", "r2http"}:
        raise RuntimeError("STORAGE_BACKEND must be 'local', 's3' or 'r2http'")
    if s.storage_backend == "r2http" and not s.r2_gateway_url.startswith(("http://", "https://")):
        raise RuntimeError("STORAGE_BACKEND=r2http requires R2_GATEWAY_URL (http://… virtual host of the gateway Worker)")
    if s.is_production and s.internal_token and len(s.internal_token) < MIN_SECRET_LENGTH:
        raise RuntimeError(f"INTERNAL_TOKEN must be at least {MIN_SECRET_LENGTH} characters in production.")
    if not re.fullmatch(r"[a-z0-9][a-z0-9/_-]{0,62}/", s.r2_prefix):
        raise RuntimeError("R2_PREFIX must be lowercase letters/digits/-/_ and end with '/'")
    if s.storage_backend == "s3" and not s.s3_bucket:
        raise RuntimeError("STORAGE_BACKEND=s3 requires S3_BUCKET")
    if s.memory_soft_limit_percent >= s.memory_hard_limit_percent:
        raise RuntimeError("MEMORY_SOFT_LIMIT_PERCENT must be lower than MEMORY_HARD_LIMIT_PERCENT")
    if s.max_concurrent_jobs > 1 and s.memory_limit_mb and s.memory_limit_mb <= 512:
        log.warning("MAX_CONCURRENT_JOBS=%d on a %d MB instance: only raise it after the memory tests in "
                    "DEPLOYMENT.md show headroom.", s.max_concurrent_jobs, s.memory_limit_mb)
    for name in ("max_download_bytes", "max_upload_bytes", "max_media_duration_seconds"):
        if getattr(s, name) <= 0:
            raise RuntimeError(f"{name.upper()} must be positive")


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return load_settings()
