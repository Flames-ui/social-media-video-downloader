# Changelog

## 2.4.3 — 2026-12-31

- Job `status_url` and signed `download_url` links use `https://` for public host names and in production. On the live
  service `PUBLIC_BASE_URL` was not in effect, so the API (behind Render's and Cloudflare's TLS) returned `http://` links,
  which an https page blocks as mixed content. Local hosts (localhost, IP literals, single-label names) keep `http://`.
  `PUBLIC_BASE_URL` still wins when set. Tests: `tests/test_download_link_scheme.py` (11 cases).
- Docs: Render Free is the production host for `api.mtrends.online`; the Oracle Cloud guide is reference only and not used.

## 2.4.2 — 2026-12-30

- Browser impersonation (curl_cffi 0.17.1) for TikTok and Dailymotion. Dailymotion refuses the server IP's plain
  HLS manifest request; yt-dlp then retries with a browser TLS fingerprint, which needs curl_cffi.
- New `mtrends/security/curlguard.py`: curl_cffi dials in native code, outside the `socket.connect` guard, so every
  impersonated request goes through a loopback CONNECT proxy whose outbound connections run inside `guarded()`
  (each hop and redirect is checked against the address actually dialled; ports 80/443 only).
- Impersonation is opt-in per platform (`impersonate=True`). Vimeo's player returns 403 to impersonated requests,
  so other platforms keep the handler removed and behave exactly as before.

## 2.4.1 — 2026-12-30 — Format fallback and job diagnostics

- Video downloads whose file fails the FFprobe check (a CDN answering with a web page or a broken file) are
  retried with a different format, up to 3 formats, before the job fails with `invalid_output`. The same
  quality from a second CDN counts as a different format (TikTok offers `-0`/`-1` variants). An explicit
  `format_id` is never swapped. The job stage shows `retrying with another format` while this happens.
- Failed jobs now keep their safe error details (`upstream_status`, `upstream_reason`, `extractor`,
  `upstream_code`, `output_looks_like`, `output_kb`, `formats_tried`) in `error.details`. Previously only
  synchronous errors carried them, so production job failures could not be diagnosed without server logs.
- `upstream_reason` covers more cases (`geo_restricted`, `forbidden`, `no_formats`, `format_unavailable`,
  `platform_error`) and is `unclassified` instead of missing. Raw yt-dlp messages are still never returned.

## 2.4.0 — Render Free readiness

- Conservative defaults for 512 MB / 0.1 CPU: 1 job at a time, queue 5, 1 active job per IP, 100 MB downloads,
  25 MB uploads, 30 min media, 5 min jobs, 15 min file lifetime, 1 FFmpeg thread, 8 streams.
- Memory guard (app + child RSS vs `MEMORY_LIMIT_MB`/cgroup): 503 `memory_pressure` above 75 %, newest job
  stopped above 90 %. Disk guard (`MIN_FREE_DISK_MB`, `ENOSPC` → `insufficient_disk`).
- Admission checked before upload bodies are read; legacy `/download` shares the job limits.
- FFmpeg and yt-dlp's FFmpeg run in their own process groups, tracked per job; SIGTERM → SIGKILL on cancel,
  timeout, memory abort and shutdown. Decoder threads capped (input-side `-threads`). Bounded stderr; FFmpeg
  errors classified without paths.
- Known file size and duration checked before downloading.
- Per-job work directories always removed; expired files never deleted mid-download; start-up removes leftovers.
- Jobs report a `phase` (queued, analyzing, downloading, processing, completed, failed, cancelled, expired)
  next to the unchanged `status`. Expired links return 404 `link_expired`.
- `/health` stays cheap (Render health check); `/ready` adds memory, job-manager and rejection details.
- `render.yaml`, RENDER.md; `MALLOC_ARENA_MAX=2` in the image.

## 2.3.0 — 2026-12-29 — Cloudflare Containers

Runs on Cloudflare Containers behind the `mtrends-media-api` gateway Worker (code in Flames-ui/meta-trends, `workers/media-api/`). No API changes for browsers.

### Added
- `STORAGE_BACKEND=r2http`: job outputs go to R2 through the gateway Worker's R2 binding via an outbound intercept (`R2_GATEWAY_URL`). No R2 access keys exist. Files over 64 MiB use multipart parts of 32 MiB, under Cloudflare's 100 MiB per-request limit.
- `INTERNAL_TOKEN` + `X-MTrends-Job-Id`: the gateway can assign the job id of `POST /api/v1/media/download`. The same id returns the existing job (idempotent), and after a container restart the gateway resubmits a lost download under the same id.
- Tests: `tests/test_cloudflare.py`.

### Changed
- Docker image pinned to `linux/amd64` (required by Cloudflare Containers).
- Removed `render.yaml`. Render is no longer a supported target; see DEPLOYMENT.md.

## 2.2.0 — 2026-12-29

Backend completion and hardening. No breaking API changes: every 2.1.0 request and response field is unchanged; fields were only added.

### Security
- FFmpeg/FFprobe inputs restricted to local files and an allowlist of container/image demuxers (`-protocol_whitelist file -format_whitelist …`). Untrusted uploads can no longer reach network-capable demuxers such as SDP or HLS.
- MPEG-TS detection requires three sync bytes (0, 188, 376); a lone leading `G` is no longer accepted as video.
- FFmpeg is killed by the kernel if the API process dies (`PR_SET_PDEATHSIG`), so no orphaned encodes after a crash or OOM kill.
- `GET /jobs/{id}/download` is rate-limited (poll budget).

### Reliability
- Downloads are verified with FFprobe before they are offered; jobs that should produce a file and don't, or produce an empty file, fail with `invalid_output`.
- Download outputs now include `media` (probed format, duration, streams), like tool outputs.
- Storage writes and S3 response building run off the event loop.

### API (additive)
- Top-level `request_id` in every response body (it was documented but missing). `error.request_id` kept.
- `GET /api/v1/tools`: each tool adds `status`, `limitations`, `accepts`, `content_type` and typed `fields` (name, type, required, default, min/max, choices) for building forms. `options` unchanged.

### Deployment
- Docker base image `python:3.12-slim-trixie` (Debian 13, FFmpeg 7.1) instead of bookworm (FFmpeg 5.1). Build now checks FFmpeg and Python imports.
- `boto3` is a pinned runtime dependency, so `STORAGE_BACKEND=s3` works in the image.
- `render.yaml` prompts for `PUBLIC_BASE_URL` and sets `STORAGE_BACKEND=local` explicitly.

### Docs
- New: OPEN-SOURCE-RESEARCH.md, SECURITY-AUDIT.md, PRODUCTION-VERIFICATION-REPORT.md. Updated API, frontend, testing and platform docs.

## 2.1.0 — 2026-12-29 — Launch hardening

No endpoint was removed or renamed; existing clients keep working. Behaviour changes are listed under **Changed**.

### Security
- **SSRF through yt-dlp closed**: every connection a yt-dlp thread opens is checked at connect time against the public-address rules (`security/netguard.py`). Covers redirects, CDN/manifest/fragment URLs and DNS rebinding. yt-dlp now downloads only natively (no FFmpeg/aria2c child processes fetching URLs), and formats over rtmp/rtsp/mms/f4m/ism are excluded.
- **Client-IP spoofing fixed**: the rate-limit key used the left-most `X-Forwarded-For` entry, which the client writes. It now reads `TRUSTED_PROXY_HOPS` entries from the right. Uvicorn no longer trusts forwarded headers from any IP (`--forwarded-allow-ips='*'` removed).
- **Production start-up checks**: `APP_ENV=production` refuses to start without a `SIGNING_SECRET` of ≥32 characters, with `CORS_ORIGINS=*`, or with a non-https `PUBLIC_BASE_URL`. Invalid `APP_ENV`/storage settings are refused.
- **Chunked uploads capped**: request bodies are counted while streaming, so uploads without `Content-Length` can no longer bypass `MAX_UPLOAD_MB`. The 413 keeps CORS headers so browsers can read it.
- **Decompression bombs / stream floods**: inputs with more than `MAX_STREAMS` streams or frames over `MAX_IMAGE_PIXELS` are refused.
- **FFmpeg resource limits**: lower priority, CPU-time cap, output-file-size cap, no core dumps.
- Job ids are now 128-bit (were 96-bit). Direct-download file extensions come from an allowlist.

### Fixed
- Outputs expired `JOB_TTL_SECONDS` after **creation**, so a job that queued or ran long could expire almost at once. They now expire that long after the job **finishes**; queued/running jobs are never cleaned up.
- Cancelling a **queued** job left it `queued` until a worker slot freed; it is now `cancelled` at once.
- Long FFmpeg steps that report no progress could be failed as `stalled`; the worker now writes its own heartbeat.
- On shutdown, unfinished jobs are marked `worker_shutdown` instead of being left `running`.
- Crop/resize/rotate of WebM/MKV with Vorbis/Opus audio failed (copied into MP4); incompatible audio is now re-encoded to AAC.
- S3 storage: chaining an S3-stored output into another tool failed (local files only); large prefixes are now deleted page by page; upload failures return a clean `storage_failed` error.
- Local storage writes outputs atomically.
- `download_url`/`status_url` were relative to the API, so a frontend on another origin resolved them against itself. They are now absolute.

### Added
- `/tools/image` `quality` (1–100) for JPG/WebP compression and PNG compression level.
- Richer `GET /api/v1/tools` catalogue: id, name, category, method, path, input, outputs, options, `async_job`.
- Separate polling budget `POLL_RATE_LIMIT_PER_MINUTE` (240) for `GET /jobs/{id}`.
- Only one process may use a `DATA_DIR` (file lock).
- `tests/test_hardening.py` (28 tests) and `tests/test_storage_s3.py` (S3 against a local S3 server). FRONTEND-INTEGRATION.md, PRODUCTION-READINESS-REPORT.md.

### Changed
- Invalid tool options now return **422 `invalid_parameter` before a job is created** (previously some created a job that then failed).
- `render.yaml` uses the `standard` plan (1 CPU / 2 GB) instead of `starter` (0.5 CPU / 512 MB, too small for FFmpeg), and sets `TRUSTED_PROXY_HOPS=1`, `FFMPEG_THREADS=1`.
- New settings: `TRUSTED_PROXY_HOPS`, `POLL_RATE_LIMIT_PER_MINUTE`, `MAX_IMAGE_PIXELS`, `MAX_STREAMS`.

## 2.0.0 — 2026-12-29 — MTrends Media Tools backend

Complete rebuild of the ReelsDown API into the MTrends Media Tools engine. Old endpoints keep working.

### Added
- Versioned API `/api/v1` with consistent success/error envelopes, request ids and OpenAPI docs.
- Platform registry with **tested** support statuses (`GET /api/v1/platforms`); live-verified YouTube, TikTok, Facebook, Dailymotion, Twitch, SoundCloud, Streamable, direct links; Instagram limited; Vimeo/Reddit marked as needing authorized login; DRM services refused.
- Download modes: video by max quality, audio (mp3/m4a/opus/wav/flac), thumbnail; exact `format_id`.
- Background jobs (SQLite-backed): real progress, cancellation, timeouts, stall watchdog, restart recovery, expiry and cleanup, queue and per-client limits.
- 16 FFmpeg tools: convert, compress (quality or target size), trim, crop, resize, rotate, merge, audio extract, loudness normalize, thumbnail, frames ZIP, GIF, split, WhatsApp pack, image convert, inspect. Tool chaining via signed outputs.
- Storage abstraction (local disk with HTTP Range; S3-compatible with presigned URLs). Signed expiring download links.
- Security: SSRF-safe URL validation and HTTP client, upload validation, rate limits, security headers, safe subprocess use.
- Dockerfile, docker-compose with Caddy HTTPS, fixed Render blueprint, `.env.example`.
- 160+ automated tests and an opt-in live platform suite. Full documentation set.

### Changed (compatible)
- `GET /info`, `/preview`, `/fetch/raw`, `POST /api/video/analyze`: same response shapes; now validated and safe.
- `GET /download`: `format` limited to the documented presets (`best`, `hd`, `sd`, `audio`) plus `best[height<=360|720|1080]` (the selectors the old frontend sent); other yt-dlp selector strings are refused.
- `GET /api/video/download-file/{id}` now requires the signed `token` included in the `download_url` from analyze. Clients that follow `download_url` as returned keep working.
- `POST /api/video/analyze`: `video_url` no longer exposes a server filesystem path.

### Fixed
- Render deploy could never start (`gunicorn app:app`, Python 3.10, `apt-get` in build).
- `eval()` on ffprobe output in `whatsapp_processor.py` (code execution risk).
- SSRF: any URL (including `localhost`, cloud metadata) was passed to yt-dlp and httpx.
- CORS `*` on every route; raw exception text returned to clients; files in shared `/tmp` found by prefix scanning; no size/duration limits; blocking yt-dlp calls inside async handlers; unbounded in-memory job dict.

### Removed
- Nothing user-facing. `whatsapp_processor.py` and `pingtop_handler.py` remain as thin, safe compatibility shims.
