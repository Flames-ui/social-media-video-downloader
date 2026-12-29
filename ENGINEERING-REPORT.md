# Engineering report — MTrends Media Tools backend (2026-12-29)

## 1. Initial audit (commit `8b26216`)

The repository was a single-file FastAPI app (`main.py`, 431 lines) plus `whatsapp_processor.py` and `pingtop_handler.py`.

| # | Finding | Severity |
|---|---|---|
| 1 | **Deployment broken**: `render.yaml` started `gunicorn app:app` (no `app.py`; gunicorn not a dependency), used Python 3.10 (yt-dlp requires ≥3.11) and ran `apt-get` in the build command, which Render's Python runtime rejects. | Critical |
| 2 | **SSRF**: every endpoint passed the user URL straight to yt-dlp (generic extractor on) and `httpx` — `http://169.254.169.254/…`, `localhost` and internal hosts were reachable. | Critical |
| 3 | **Code execution risk**: `eval()` on ffprobe `r_frame_rate` output in `whatsapp_processor.py`. | High |
| 4 | **Arbitrary yt-dlp format strings** accepted from the query (`/download?format=`). | Medium |
| 5 | **Blocking work in async handlers**: `YoutubeDL.extract_info/download` called directly in `async def` routes, freezing the server during downloads. | High |
| 6 | **No limits**: no size, duration, concurrency, rate or queue limits; downloads could exhaust disk/CPU. | High |
| 7 | **Unsafe file handling**: outputs in shared `/tmp`, located by prefix scan (`startswith(uid)` on 8 hex chars), no cleanup on failure; filesystem path returned to clients (`video_url`). | Medium |
| 8 | **Error leakage**: raw exception strings returned (`detail=f"Error: {e}"`). | Medium |
| 9 | **CORS `*`** for all routes. | Low/Medium |
| 10 | In-memory job/status dicts lost on restart; no progress reporting; no tests; README described features that did not exist. | Medium |

## 2. Research and decisions

Versions and licences checked on PyPI on 2026-12-29.

| Need | Options evaluated | Choice | Why |
|---|---|---|---|
| Extraction | yt-dlp 2026.12.12 (Unlicense), gallery-dl 1.32.23 (GPL-2.0-only), streamlink 8.7.0 (BSD-2), you-get 0.4.1743 (MIT) | **yt-dlp** | Broadest maintained extractor set, permissive licence, Python API with progress hooks, size/duration filters. gallery-dl (images) is GPL — would affect distribution; streamlink is live-stream focused; you-get far less maintained. |
| Media processing | FFmpeg CLI via subprocess; ffmpeg-python 0.2.0 (last release 2019) | **FFmpeg CLI with argv lists** | Full control, real progress via `-progress`, kill on timeout. ffmpeg-python is unmaintained and adds nothing safety-wise. |
| Background jobs | Celery 5.7.0 (BSD-3), RQ 3.1.0 (BSD-2), Dramatiq 2.2.1 (LGPL-3+), ARQ 0.28.0 (MIT), Huey 3.6.0 (MIT) | **In-process asyncio manager + SQLite** | All five need a broker (Redis/RabbitMQ) = extra paid/managed service. One server doesn't need it; the interface allows moving to Dramatiq/RQ later (ARCHITECTURE.md). |
| Storage | local disk; S3-compatible via boto3 1.45.9 (Apache-2.0) | **Local by default, S3 optional** | Zero-cost start; R2/B2/MinIO when scaling. boto3 only imported when enabled. |
| File type checks | python-magic 0.4.27 (needs libmagic) | **Built-in magic-byte sniffing + ffprobe** | No native dependency; ffprobe is the real authority for media anyway. |
| Rate limiting | slowapi 0.1.10 (MIT) | **Small in-house sliding window** | Few lines, no extra dependency; documented move to proxy/Redis for multi-instance. |
| Server | Gunicorn+Uvicorn workers, Uvicorn | **Uvicorn, 1 worker** | Jobs live in-process; multiple workers would split job state. |

## 3. What was built
See ARCHITECTURE.md (design), API.md (endpoints), PROCESSING-ENGINE.md (tools), SECURITY.md (controls), SUPPORTED-PLATFORMS.md (evidence), DEPLOYMENT.md.

## 4. Verification
- Offline test suite: all tests pass (see TESTING.md for coverage and count).
- Live downloads (data-centre IP): YouTube video/audio/thumbnail, TikTok, Dailymotion, Twitch clip, Facebook, Instagram (one public post), Streamable, SoundCloud, direct MP4 — 11/11 passed, each output verified with ffprobe (streams and duration).
- Vimeo and Reddit: refused with login requirements → statuses set accordingly. X: no stable public test post → left `experimental`.
- `pip-audit`: no known vulnerabilities. `bandit`: no high findings; mediums fixed or annotated.
- Production start command run locally with `APP_ENV=production`: `/health`, `/ready` and a live analyze succeeded; SIGTERM shut down cleanly.
- Found and fixed during verification: the video splitter (segment muxer produced a 38 s clip for a 30 s target — replaced with exact per-clip encoding) and an SSRF gap for decimal/hex/octal/shorthand IPv4 hosts.

## 5. Not verified / remaining work
- **Docker image not built** here (no Docker daemon available in the release environment). Build once before first deploy.
- **S3 backend** is implemented but was not run against a real bucket (no credentials); local storage is the tested default.
- Live platform results depend on IP and date; YouTube and Instagram in particular often block server IPs.
- Frontend (mtrends.online) integration with `/api/v1` is not part of this repository.
- For multiple instances: move job state, rate limits and storage to shared services (ARCHITECTURE.md "Scaling path").
