# Changelog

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
