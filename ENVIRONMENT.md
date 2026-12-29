# Environment variables

All settings are read once at start-up (`mtrends/config.py`). Invalid combinations stop the app with a clear message.

| Variable | Default | Purpose |
|---|---|---|
| `APP_ENV` | `development` | `production` or `development`. A warning is logged at start-up whenever `SIGNING_SECRET` is missing. |
| `PORT` | `8000` | Port (Docker/Render). |
| `DATA_DIR` | `/tmp/mtrends` | Job DB, work files, local storage. Use a persistent volume (`/data` in Docker). |
| `SIGNING_SECRET` | random per start | **Set in production.** HMAC key for download links. If unset, links break on every restart. |
| `PUBLIC_BASE_URL` | empty (relative links) | Absolute base for `download_url`, e.g. `https://api.mtrends.online`. |
| `DOWNLOAD_LINK_TTL_SECONDS` | `3600` | Max lifetime of a signed link (never beyond the job's expiry). |
| `CORS_ORIGINS` | mtrends.online, www | Comma list of allowed browser origins. `*` is accepted but not recommended. |
| `TRUST_PROXY_HEADERS` | `false` | Use `X-Forwarded-For` for client IP. Only `true` behind a proxy you control (Render, Caddy). |
| `MAX_CONCURRENT_JOBS` | `2` | Jobs running at once. ~1 per 1–2 CPU cores (FFmpeg is CPU-heavy). |
| `MAX_QUEUED_JOBS` | `50` | Waiting + running limit; beyond this → 503 `server_busy`. |
| `MAX_ACTIVE_JOBS_PER_CLIENT` | `3` | Per-IP active jobs; beyond → 429 `too_many_active_jobs`. |
| `JOB_TTL_SECONDS` | `3600` | How long outputs are kept before deletion. |
| `JOB_TIMEOUT_SECONDS` | `900` | Hard limit per job. |
| `STALL_TIMEOUT_SECONDS` | `300` | No progress for this long → job failed as `stalled`. |
| `CLEANUP_INTERVAL_SECONDS` | `120` | How often expired files are deleted. |
| `MAX_DOWNLOAD_MB` | `500` | Largest platform/remote download. |
| `MAX_UPLOAD_MB` | `200` | Largest upload (per file). |
| `MAX_MEDIA_DURATION_SECONDS` | `10800` | Longest media accepted (3 h). |
| `MAX_MERGE_INPUTS` | `10` | Files per merge. |
| `RATE_LIMIT_PER_MINUTE` | `30` | General per-IP request rate. |
| `RATE_LIMIT_JOBS_PER_HOUR` | `60` | Per-IP job/analyze rate. |
| `STORAGE_BACKEND` | `local` | `local` or `s3`. |
| `S3_BUCKET`, `S3_ENDPOINT_URL`, `S3_REGION`, `S3_PREFIX` | — / — / — / `mtrends/` | S3-compatible storage (AWS, Cloudflare R2, Backblaze B2, MinIO). Needs `boto3`; credentials via standard `AWS_ACCESS_KEY_ID`/`AWS_SECRET_ACCESS_KEY`. |
| `YTDLP_COOKIES_FILE` | empty | Netscape cookie file of an account **you are authorized to use**. Never use shared, bought or other people's accounts. |
| `ALLOW_GENERIC_EXTRACTOR` | `false` | Let yt-dlp try unknown sites. Off: only registered platforms. |
| `ALLOW_DIRECT_MEDIA_URLS` | `true` | Allow direct `.mp4/.mp3/...` URLs (verified by content). |
| `FFMPEG_THREADS` | `2` | Threads per FFmpeg process. |
| `FFMPEG_BIN`, `FFPROBE_BIN` | `ffmpeg`, `ffprobe` | Binary paths. |
| `ENABLE_LEGACY_ROUTES` | `true` | Keep old endpoints. |
| `LOG_LEVEL` | `INFO` | Logging level. Errors are logged with their `request_id`. |

Never commit `.env` (it is in `.gitignore`). `.env.example` lists every variable.
