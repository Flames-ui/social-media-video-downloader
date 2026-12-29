# Environment variables

All settings are read once at start-up (`mtrends/config.py`). Invalid combinations stop the app with a clear message.

| Variable | Default | Purpose |
|---|---|---|
| `APP_ENV` | `development` | `development`, `test`, `staging` or `production`. In `production` the app **refuses to start** without a `SIGNING_SECRET` of ≥32 characters, with `CORS_ORIGINS=*`, or with a non-https `PUBLIC_BASE_URL`. |
| `PORT` | `8000` | Port (Docker / Cloudflare Container `defaultPort`). |
| `DATA_DIR` | `/tmp/mtrends` | Job DB, work files, local storage. Use a persistent volume (`/data` in Docker). |
| `SIGNING_SECRET` | random per start (dev only) | **Required in production** (≥32 chars). HMAC key for download links. |
| `PUBLIC_BASE_URL` | empty (derived from the request) | Absolute base for `download_url`/`status_url`, e.g. `https://api.mtrends.online`. When empty, links are built from the request's host (and `X-Forwarded-Proto/Host` when proxies are trusted), so they are always absolute. |
| `DOWNLOAD_LINK_TTL_SECONDS` | `3600` | Max lifetime of a signed link (never beyond the job's expiry). |
| `CORS_ORIGINS` | mtrends.online, www | Comma list of allowed browser origins. `*` is refused in production. |
| `TRUST_PROXY_HEADERS` | `false` | Use `X-Forwarded-For` for client IP. Only `true` behind a proxy you control (Cloudflare gateway Worker, Caddy). |
| `TRUSTED_PROXY_HOPS` | `1` | Number of trusted proxies that append to `X-Forwarded-For`. The client IP is read that many entries from the **right**; entries further left are client-controlled and ignored. Cloudflare gateway Worker or Caddy alone: `1`. |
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
| `POLL_RATE_LIMIT_PER_MINUTE` | `240` | Separate per-IP budget for `GET /api/v1/jobs/{id}` polling, so polling does not consume `RATE_LIMIT_PER_MINUTE`. |
| `MAX_IMAGE_PIXELS` | `50000000` | Largest frame/image (width × height) accepted; stops decompression bombs. |
| `MAX_STREAMS` | `16` | Most streams (video/audio/subtitle tracks) an input may contain. |
| `STORAGE_BACKEND` | `local` | `local`, `s3`, or `r2http` (Cloudflare Containers: R2 through the gateway Worker's binding, no access keys). |
| `R2_GATEWAY_URL` | `http://media-r2.internal` | `r2http` only: virtual host the gateway Worker intercepts and answers with its R2 binding. |
| `R2_PREFIX` | `media/` | `r2http` only: key prefix for job outputs (lowercase, ends with `/`). |
| `INTERNAL_TOKEN` | empty | Shared secret with the Cloudflare gateway Worker (≥32 chars in production). With it the gateway may set `X-MTrends-Job-Id`, making submission idempotent and letting a download be resubmitted under the same id after a container restart. Empty = header ignored. |
| `S3_BUCKET`, `S3_ENDPOINT_URL`, `S3_REGION`, `S3_PREFIX` | — / — / — / `mtrends/` | S3-compatible storage (AWS, Cloudflare R2, Backblaze B2, MinIO). Needs `boto3`; credentials via standard `AWS_ACCESS_KEY_ID`/`AWS_SECRET_ACCESS_KEY`. |
| `YTDLP_COOKIES_FILE` | empty | Netscape cookie file of an account **you are authorized to use**. Never use shared, bought or other people's accounts. |
| `ALLOW_GENERIC_EXTRACTOR` | `false` | Let yt-dlp try unknown sites. Off: only registered platforms. |
| `ALLOW_DIRECT_MEDIA_URLS` | `true` | Allow direct `.mp4/.mp3/...` URLs (verified by content). |
| `FFMPEG_THREADS` | `2` | Threads per FFmpeg process. FFmpeg/ffprobe also run at lower priority with per-process CPU-time and output-file-size limits. |
| `FFMPEG_BIN`, `FFPROBE_BIN` | `ffmpeg`, `ffprobe` | Binary paths. |
| `ENABLE_LEGACY_ROUTES` | `true` | Keep old endpoints. |
| `LOG_LEVEL` | `INFO` | Logging level. Errors are logged with their `request_id`. |

Never commit `.env` (it is in `.gitignore`). `.env.example` lists every variable.
