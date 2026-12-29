# Production verification report — MTrends Media Tools 2.2.0

Date: 2026-12-29 · Repository `Flames-ui/social-media-video-downloader`, branch `main` · Starting commit `06f5b69` (2.1.0) · Environment: Linux sandbox, Python 3.13.18, FFmpeg 9.0.2, data-centre IP. The commit that adds this file is the 2.2.0 release.

## Status: **READY WITH DOCUMENTED LIMITATIONS**

Everything below that is marked PASS was run, not inferred. Items marked NOT VERIFIED could not be run in this environment.

## Automated checks

| Check | Result |
|---|---|
| `pytest -q` | **PASS** — 213 passed, 11 skipped (the opt-in live tests) |
| `MTRENDS_LIVE=1 pytest tests/live` | **PASS** — 11/11: YouTube video, audio and thumbnail, TikTok, Facebook, Instagram, Dailymotion, Twitch, SoundCloud, Streamable, direct MP4 |
| `bandit -r mtrends` | **PASS** — 0 high, 0 medium |
| `pip-audit -r requirements.txt` | **PASS** — no known vulnerabilities |

## Production-mode run (real server, real HTTP)
Started with `APP_ENV=production uvicorn main:app --workers 1`, a 64-character signing secret, `PUBLIC_BASE_URL=https://api.mtrends.online`, local storage, 1 worker, `FFMPEG_THREADS=1`.

| Scenario | Result |
|---|---|
| `/health`, `/ready` (database, storage, FFmpeg, yt-dlp, disk, cleanup loop) | PASS — all true, version 2.2.0 |
| Unsafe config (short secret; `CORS_ORIGINS='*'`) | PASS — refuses to start with a clear message |
| Analyze YouTube "Me at the zoo" | PASS — title, duration 19 s, 25 formats, `request_id` present |
| Download it (360p request → 240p available) | PASS — 10.3 s, 629 KB, FFprobe: MP4, H.264 + AAC, 18.9 s |
| Range request `bytes=0-99` | PASS — 206, 100 bytes |
| Tampered token | PASS — 404 |
| Chain: GIF from the download (`source_job_id`) | PASS — valid 3 s GIF |
| Upload → audio extract (MP3) | PASS — valid 18.9 s MP3 |
| SSRF: metadata IP, `127.1`, IPv4-mapped IPv6, hex IP, `localhost` | PASS — all `blocked_url` |
| Queue: 3 jobs with 1 worker | PASS — running, queued, queued |
| 4th active job from one client | PASS — 429 `too_many_active_jobs` |
| Cancel running job / queued job | PASS — `cancelled`; next queued job starts |
| Expiry (`JOB_TTL_SECONDS=60`) | PASS — job `expired`, outputs empty, link 404, files deleted from disk |
| `kill -9` during a job, restart | PASS — job `failed: worker_restarted`; **no orphaned FFmpeg** (after the 2.2.0 fix; before it, one was left) |
| SIGTERM during a job, restart | PASS — job `failed: worker_shutdown`, FFmpeg stopped |
| Second process on the same data directory | PASS — refused |
| S3 storage (`STORAGE_BACKEND=s3` against a local S3-compatible server) | PASS — convert job stored in bucket, download link 307 → presigned URL, valid WebM |

## Measured performance (1 CPU thread for FFmpeg)
| Job | Time | Peak FFmpeg memory |
|---|---|---|
| Compress 60 s 1080p30 (150 MB) → 720p MP4 | 40.5 s → 5.0 MB | 420 MB |
| Extract audio from the same file (MP3) | 3.0 s | 151 MB |

On Render `standard` (1 CPU / 2 GB) keep `MAX_CONCURRENT_JOBS=1`–`2`: two 1080p encodes at once fit in memory; more will queue.

## NOT VERIFIED
- **Docker image build and run** — no Docker in this environment. The Dockerfile now uses `python:3.12-slim-trixie` (tag confirmed on Docker Hub) and prints the FFmpeg version and imports yt-dlp/boto3/FastAPI during the build, so a broken image fails the build instead of the first request. Run `docker build .` or the first Render deploy and confirm `/ready`.
- **Deployment** — nothing was deployed; the live domain was not tested.
- **Real cloud bucket** (R2/B2/AWS) — tested against a local S3-compatible server only.
- **Frontend** — the MTrends frontend was not run against this build.

## Before launch
1. Deploy (Render Blueprint). In the dashboard set `PUBLIC_BASE_URL` (now prompted) and `CORS_ORIGINS`.
2. Confirm the build log shows `ffmpeg version 7.1…` and `python deps ok`, then `/ready` all true.
3. Behind Cloudflare → Render, set `TRUSTED_PROXY_HOPS=2`.
4. From the frontend: one download, one upload tool, one chained tool.
5. Set up platform monitoring (SUPPORTED-PLATFORMS.md, "Monitoring without GitHub Actions").
