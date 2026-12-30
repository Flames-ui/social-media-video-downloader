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
| `MAX_CONCURRENT_JOBS` | `1` | Jobs running at once. 1 on 512 MB; ~1 per 1–2 CPU cores and 2 GB on bigger hosts. |
| `MAX_QUEUED_JOBS` | `5` | Waiting + running limit; beyond this → 503 `server_busy` with `Retry-After`. Checked before an upload body is read. |
| `MAX_ACTIVE_JOBS_PER_CLIENT` | `1` | Per-IP active jobs (legacy `/download` included); beyond → 429 `too_many_active_jobs`. |
| `JOB_TTL_SECONDS` | `900` | How long outputs are kept before deletion (never while a download is streaming). |
| `JOB_TIMEOUT_SECONDS` | `300` | Hard limit per job; FFmpeg/yt-dlp children are killed. |
| `STALL_TIMEOUT_SECONDS` | `300` | No progress for this long → job failed as `stalled`. |
| `CLEANUP_INTERVAL_SECONDS` | `120` | How often expired files are deleted. |
| `MAX_DOWNLOAD_MB` | `100` | Largest platform/remote download. Checked before download when the size is known, then by byte counters. |
| `MAX_UPLOAD_MB` | `25` | Largest upload (per file). |
| `MAX_MEDIA_DURATION_SECONDS` | `1800` | Longest media accepted (30 min), checked before download. |
| `MEMORY_LIMIT_MB` | `0` (auto) | Memory budget for the guards. `0` reads the cgroup limit, else host RAM. Set `512` on Render Free. |
| `MEMORY_SOFT_LIMIT_PERCENT` | `75` | Above this (app + child RSS) new jobs get 503 `memory_pressure`. |
| `MEMORY_HARD_LIMIT_PERCENT` | `90` | Above this the newest running job is stopped (`memory_pressure`) and `/ready` returns 503. |
| `RESOURCE_CHECK_INTERVAL_SECONDS` | `5` | How often memory is sampled while jobs run. |
| `MIN_FREE_DISK_MB` | `512` | Jobs are refused (503 `insufficient_disk`) below this free space on `DATA_DIR`. |
| `PROCESS_KILL_GRACE_SECONDS` | `3` | SIGTERM → SIGKILL delay for FFmpeg/yt-dlp process groups. |
| `ANALYZE_CONCURRENCY` | `2` | Concurrent metadata look-ups (`/analyze`, `/info`). |
| `MAX_MERGE_INPUTS` | `10` | Files per merge. |
| `RATE_LIMIT_PER_MINUTE` | `30` | General per-IP request rate. |
| `RATE_LIMIT_JOBS_PER_HOUR` | `60` | Per-IP job/analyze rate. |
| `POLL_RATE_LIMIT_PER_MINUTE` | `240` | Separate per-IP budget for `GET /api/v1/jobs/{id}` polling, so polling does not consume `RATE_LIMIT_PER_MINUTE`. |
| `MAX_IMAGE_PIXELS` | `50000000` | Largest frame/image (width × height) accepted; stops decompression bombs. |
| `MAX_STREAMS` | `8` | Most streams (video/audio/subtitle tracks) an input may contain. |
| `STORAGE_BACKEND` | `local` | `local`, `s3`, or `r2http` (Cloudflare Containers: R2 through the gateway Worker's binding, no access keys). |
| `R2_GATEWAY_URL` | `http://media-r2.internal` | `r2http` only: virtual host the gateway Worker intercepts and answers with its R2 binding. |
| `R2_PREFIX` | `media/` | `r2http` only: key prefix for job outputs (lowercase, ends with `/`). |
| `INTERNAL_TOKEN` | empty | Shared secret with the Cloudflare gateway Worker (≥32 chars in production). With it the gateway may set `X-MTrends-Job-Id`, making submission idempotent and letting a download be resubmitted under the same id after a container restart. Empty = header ignored. |
| `S3_BUCKET`, `S3_ENDPOINT_URL`, `S3_REGION`, `S3_PREFIX` | — / — / — / `mtrends/` | S3-compatible storage (AWS, Cloudflare R2, Backblaze B2, MinIO). Needs `boto3`; credentials via standard `AWS_ACCESS_KEY_ID`/`AWS_SECRET_ACCESS_KEY`. |
| `YTDLP_COOKIES_FILE` | empty | Netscape cookie file of an account **you are authorized to use**. Never use shared, bought or other people's accounts. |
| `ALLOW_GENERIC_EXTRACTOR` | `false` | Let yt-dlp try unknown sites. Off: only registered platforms. |
| `ALLOW_DIRECT_MEDIA_URLS` | `true` | Allow direct `.mp4/.mp3/...` URLs (verified by content). |
| `FFMPEG_THREADS` | `1` | Decoder, filter and encoder threads per FFmpeg process (input-side too: FFmpeg otherwise decodes with one thread per host core). FFmpeg/ffprobe also run at lower priority with per-process CPU-time and output-file-size limits. |
| `FFMPEG_BIN`, `FFPROBE_BIN` | `ffmpeg`, `ffprobe` | Binary paths. |
| `ENABLE_LEGACY_ROUTES` | `true` | Keep old endpoints. |
| `LOG_LEVEL` | `INFO` | Logging level. Errors are logged with their `request_id`. |

Never commit `.env` (it is in `.gitignore`). `.env.example` lists every variable.
