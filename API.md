# API reference

Base path: `/api/v1`. Interactive OpenAPI: `/docs` (Swagger) and `/openapi.json`.

## Conventions

**Success**
```json
{ "success": true, "data": { ... }, "request_id": "8f1c..." }
```
**Error** (every error, including validation and 404/405)
```json
{ "success": false, "error": { "code": "media_unavailable", "message": "This media is unavailable or has been removed.", "details": {} }, "request_id": "8f1c..." }
```
Every response carries an `X-Request-ID` header (send your own to correlate logs).

### Error codes

| HTTP | code | Meaning |
|---|---|---|
| 400 | `invalid_url`, `blocked_url` | Malformed URL, or a private/loopback/metadata address, bad scheme/port, or credentials in the URL. |
| 422 | `validation_error`, `invalid_parameter` | Bad input. `details` says which field. |
| 422 | `unsupported_platform` | Site not supported (or a DRM service such as Netflix/Spotify). |
| 422 | `authentication_required` | Private media, or the platform demands a login. We do not bypass this. |
| 422 | `media_unavailable`, `drm_protected`, `geo_restricted`, `live_stream`, `extraction_failed`, `platform_rate_limited` | The platform would not give us this media; the message says why. |
| 404 | `not_found` | Unknown job, or invalid/expired download link. |
| 409 | `conflict` | e.g. cancelling a job that has already finished. |
| 413 | `too_large` | Over `MAX_DOWNLOAD_MB`/`MAX_UPLOAD_MB` or the duration limit. |
| 415 | `invalid_file` | Upload isn't a real media file of an allowed type. |
| 429 | `rate_limited`, `too_many_active_jobs` | Slow down (`Retry-After` header set where known). |
| 503 | `server_busy` | Queue full. Try again later. |
| 500 | `processing_failed`, `invalid_output`, `internal_error` | FFmpeg failed (user-safe message) or an unexpected error (details only in server logs, by `request_id`). |

Failure codes seen only inside a job's `error`: `processing_timeout`, `stalled`, `worker_restarted`, `worker_shutdown`, `cancelled`, `expired`.

## Discovery

### `GET /api/v1/platforms`
The truthful capability registry. Use it to decide what the UI shows.
```json
{ "id": "youtube", "name": "YouTube", "status": "supported_tested", "last_verified": "2026-12-29",
  "domains": ["youtube.com","youtu.be"], "features": {"video": true, "audio": true, "thumbnail": true, "metadata": true},
  "notes": "...", "auth_note": null, "tool_slug": "youtube-downloader" }
```
Statuses: `supported_tested`, `supported_with_limitations`, `experimental`, `requires_authorized_authentication`, `official_api_only`, `unsupported`.

### `GET /api/v1/tools`
Catalogue of the 22 tools for building the frontend. Each entry: `id, name, category, method, path, endpoint, input, async_job, outputs, options` (unchanged from 2.1) plus, since 2.2.0:
- `status`: `implemented_tested` or `implemented_with_limitations` (then `limitations` says what)
- `accepts`: input kinds (`video`, `audio`, `image`, `url`)
- `content_type`: `multipart/form-data` or `application/json`
- `fields[]`: `{name, type (file|files|string|number|integer|choice), required, default?, min?, max?, choices?, unit?, help?}` — the same parameters and ranges the server validates.

## Downloads

### `POST /api/v1/media/analyze`
```json
{ "url": "https://www.youtube.com/watch?v=jNQXAC9IVRw" }
```
Returns real metadata: `platform, title, id, uploader, description, duration, thumbnail, view_count, like_count, upload_date, qualities[], formats[], audio_available, is_live, extractor`. Synchronous (a few seconds). Errors as above.

### `POST /api/v1/media/download` → 202
```json
{ "url": "...", "mode": "video", "quality": "720", "audio_format": "mp3", "format_id": null }
```
- `mode`: `video` | `audio` | `thumbnail`
- `quality`: `best` or max height `2160|1440|1080|720|480|360|240`
- `audio_format` (audio mode): `mp3|m4a|opus|wav|flac`
- `format_id`: optional exact format from `/analyze`

Returns a job (see below). Poll it.

## Jobs

### `GET /api/v1/jobs/{job_id}`
```json
{ "job_id": "c0ffee...", "kind": "download", "status": "running", "stage": "downloading",
  "progress": 0.42, "bytes_done": 4404019, "bytes_total": 10485760,
  "created_at": 1767000000.1, "started_at": 1767000000.3, "finished_at": null, "expires_at": 1767003600.1,
  "outputs": [], "meta": {}, "error": null, "status_url": "https://api.mtrends.online/api/v1/jobs/c0ffee..." }
```
`progress` is **measured** (bytes or FFmpeg time). It is `null` when the total is unknown — show an indeterminate bar with `stage` then. Suggested polling: every 1–2 s (polling has its own rate-limit budget, `POLL_RATE_LIMIT_PER_MINUTE`). `status_url` and `download_url` are absolute URLs on the API origin. `expires_at` counts from when the job finished.

On success, each `outputs[]` entry has `name, filename, mime, label, size_bytes, download_url, expires_at, token` and `media` (FFprobe of the output, for downloads and media tools). Every download is verified with FFprobe before it is offered; a platform that returns an empty file or a web page instead of media fails the job with `invalid_output`.

### `POST /api/v1/jobs/{job_id}/cancel`
Cancels queued/running jobs (FFmpeg is killed). A queued job returns `status: cancelled` immediately; a running one returns `stage: cancelling` and turns `cancelled` within a moment. 409 `conflict` when already finished.

### `GET /api/v1/jobs/{job_id}/download?output=…&token=…`
Signed, expiring link. Counts against the polling rate limit. Supports `Range` (resumable downloads, video seeking). Sent as an attachment with a clean filename; S3 storage redirects to a presigned URL.

## Processing tools (multipart/form-data) → 202 job

Invalid options are rejected with **422 `invalid_parameter` before a job is created**.

Every tool accepts its input as **either**
- `file` — an upload, **or**
- `source_job_id` + `source_output` + `source_token` — an output of an earlier job (chain tools without re-uploading; values come from that job's `outputs[]`).

| Endpoint | Parameters (form fields) | Output |
|---|---|---|
| `/tools/convert` | `format` (mp4, webm, mov, mkv, mp3, wav, aac, m4a, flac, ogg, opus), `bitrate` (kbps, audio) | converted file |
| `/tools/compress` | `target_mb` **or** `quality` (low/medium/high), `max_height` | smaller MP4 |
| `/tools/trim` | `start`, `end` (seconds) | trimmed file |
| `/tools/crop` | `x`, `y`, `width`, `height` (pixels) | cropped MP4 |
| `/tools/resize` | `width` and/or `height` (keeps aspect if one given) | resized MP4 |
| `/tools/rotate` | `degrees` 90/180/270 | rotated MP4 |
| `/tools/merge` | `files` (2–10, in order), `kind` video/audio, `format`, `bitrate` | joined file |
| `/tools/audio-extract` | `format`, `bitrate` | audio file |
| `/tools/normalize` | `format`, `target_lufs` (-30…-5, default -14) | normalized audio |
| `/tools/thumbnail` | `at` (s; default 10% in), `format` jpg/png/webp, `width` | image |
| `/tools/frames` | `every_seconds` (0.1–3600), `max_frames` (1–200), `format` | ZIP of images |
| `/tools/gif` | `start`, `duration` (0.5–30), `fps` (1–30), `width` (64–1280) | GIF |
| `/tools/split` | `clip_seconds` (5–600) | ZIP of clips |
| `/tools/whatsapp` | — | MP4 under 16 MB, ZIP of 30 s Status clips, MP3 |
| `/tools/image` | `format` jpg/png/webp, `width`, `height`, `quality` (1–100; lower = smaller file) | image |
| `/tools/inspect` | — | **synchronous** ffprobe info (200, not a job) |

Example:
```bash
curl -F file=@talk.mp4 -F start=12.5 -F end=40 https://api.mtrends.online/api/v1/tools/trim
```

## Health

- `GET /health` — liveness (`{"status":"ok","version":"2.2.0"}`), cheap.
- `GET /ready` — readiness: database, storage, FFmpeg, yt-dlp, disk space, cleanup loop. 503 if any fails.

## Legacy endpoints (kept for existing clients)

| Old endpoint | Status |
|---|---|
| `GET /info?url=` | Same response shape. Now SSRF-validated and registry-checked. |
| `GET /download?url=&format=` | Streams the file as before. `format` limited to the known presets (arbitrary selector strings were a risk). |
| `GET /preview?url=` | Same; served via the safe client. |
| `GET /fetch/raw?channel_id=` | YouTube RSS; channel id validated, XML hardened. |
| `POST /api/video/analyze` | Same response shape; now creates a real job. `video_url` no longer leaks a server path. |
| `GET /api/video/download-file/{id}` | Now requires the signed `token` returned in `download_url`. |

Turn them off with `ENABLE_LEGACY_ROUTES=false` once the frontend uses v1.
