> Historical report for 2.1.0. The current release is verified in [PRODUCTION-VERIFICATION-REPORT.md](PRODUCTION-VERIFICATION-REPORT.md) (2.2.0).

# Production readiness report — MTrends Media Tools 2.1.0

Date: 2026-12-29 · Repository: `Flames-ui/social-media-video-downloader`, branch `main` · Starting commit: `30be814` ("MTrends Media Tools 2.0: secure modular media engine"). The commit that adds this file is the 2.1.0 release.

## Launch status: **READY WITH DOCUMENTED LIMITATIONS**

The code, tests and live platform checks pass. Three things could not be verified in the audit environment and must be checked on the real deployment (see "Before launch").

## What was verified, and how

| Check | Command | Result |
|---|---|---|
| Full test suite | `pytest -q` (Python 3.13, FFmpeg present) | **194 passed, 11 skipped** (the 11 are the opt-in live tests) |
| Live platform downloads | `MTRENDS_LIVE=1 pytest tests/live -v` | **11 / 11 passed**: YouTube (video, audio, thumbnail), TikTok, Facebook, Instagram, Dailymotion, Twitch, SoundCloud, Streamable, direct media URL — with the new yt-dlp connection guard active |
| S3 storage | `pytest tests/test_storage_s3.py` against moto's S3 server | 2 passed: upload (incl. 20 MB multipart), exists, presigned download with content + Content-Disposition, chaining, deletion, health |
| Static security scan | `bandit -r mtrends -ll` | 0 medium, 0 high |
| Dependency audit | `pip-audit -r requirements.txt` | No known vulnerabilities |

Platform statuses in `GET /api/v1/platforms` are unchanged: only platforms that passed a live test are `supported_tested` (Instagram stays `supported_with_limitations`; X, Pinterest, Tumblr, LinkedIn etc. stay `experimental`; Vimeo/Reddit `requires_authorized_authentication`; DRM services refused). Live results depend on the platforms and can change any week.

## Repairs in this release
Full list in CHANGELOG.md 2.1.0. The ones that mattered for launch:

1. **SSRF via yt-dlp** — yt-dlp's own requests (redirects, CDN, HLS/DASH fragments) bypassed the URL checks. Now every connect from a yt-dlp thread is checked against the actual address; FFmpeg/external downloaders can no longer fetch URLs. Tested: urllib, requests and yt-dlp itself are blocked from 127.0.0.1/localhost; other threads unaffected.
2. **Rate-limit bypass** — client could set its own IP via `X-Forwarded-For`. Fixed (right-most trusted hop), tested.
3. **Ephemeral signing key in production** — now a start-up error.
4. **Upload size bypass** with chunked bodies — now capped while streaming (413), tested.
5. **Job lifecycle** — early expiry of slow jobs, queued cancel, heartbeat, shutdown state, single-process lock, 128-bit ids. All tested.
6. **Media** — WebM/Opus/Vorbis inputs to crop/resize/rotate failed; stream and pixel limits; FFmpeg CPU/file-size limits; image quality/compression added. Tested with real FFmpeg.
7. **Frontend links** — `download_url`/`status_url` now absolute.
8. **Input validation** — every tool rejects bad options with 422 before creating a job.
9. **Render plan** — `starter` (512 MB) → `standard` (1 CPU / 2 GB).

## Not verified here (limitations)
- **Docker image**: Docker was not available in the audit sandbox, so the image was not built or run. The Dockerfile change is one line (uvicorn flags). Verify with `docker build . && docker run` or the first Render deploy.
- **Real cloud bucket**: S3 code is tested against an S3-compatible local server, not R2/B2/AWS. Run `S3_TEST_ENDPOINT=… S3_TEST_BUCKET=… pytest tests/test_storage_s3.py` against your bucket if you use S3. Local disk storage (the default) is fully tested.
- **Deployment**: nothing was deployed. Render pricing/plan names were checked on 2026-12-29 (`standard` = 1 CPU / 2 GB).
- **Scale**: one process, in-memory rate limits, SQLite job DB. Fine for one instance; see ARCHITECTURE.md before running several.

## Before launch (checklist)
1. Deploy the Render Blueprint (or Docker). Confirm the build succeeds and `/ready` returns all `true`.
2. If Cloudflare proxies the API domain, set `TRUSTED_PROXY_HOPS=2`.
3. Set `PUBLIC_BASE_URL` to the API's https domain; confirm `CORS_ORIGINS`.
4. From the frontend, run one download, one upload tool, and one chained tool end to end.
5. Schedule: bump yt-dlp and rerun `MTRENDS_LIVE=1 pytest tests/live` regularly; rebuild the image monthly.
