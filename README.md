# MTrends Media Tools — backend

Secure, self-hosted API behind the media tools on **https://mtrends.online**: download public media from supported platforms, and convert, compress, trim, crop, resize, rotate, merge, extract audio, make GIFs/thumbnails/frames, normalize loudness and inspect files.

Built on **FastAPI**, **yt-dlp** and **FFmpeg**. No paid APIs. One Docker container. Started from the original ReelsDown downloader; every old endpoint still works (see [CHANGELOG.md](CHANGELOG.md)).

| | |
|---|---|
| API reference | [API.md](API.md) · live OpenAPI at `/docs` |
| How it works | [ARCHITECTURE.md](ARCHITECTURE.md) · [PROCESSING-ENGINE.md](PROCESSING-ENGINE.md) |
| Platforms (tested status) | [SUPPORTED-PLATFORMS.md](SUPPORTED-PLATFORMS.md) |
| Run it in production | [DEPLOYMENT.md](DEPLOYMENT.md) · [RENDER.md](RENDER.md) (Render Free) · [ENVIRONMENT.md](ENVIRONMENT.md) |
| Security model | [SECURITY.md](SECURITY.md) |
| Security audit (2.2.0) | [SECURITY-AUDIT.md](SECURITY-AUDIT.md) |
| Production verification (2.2.0) | [PRODUCTION-VERIFICATION-REPORT.md](PRODUCTION-VERIFICATION-REPORT.md) |
| Open-source research | [OPEN-SOURCE-RESEARCH.md](OPEN-SOURCE-RESEARCH.md) |
| Tests | [TESTING.md](TESTING.md) |
| When things break | [TROUBLESHOOTING.md](TROUBLESHOOTING.md) |
| Audit, research and report | [ENGINEERING-REPORT.md](ENGINEERING-REPORT.md) |

## Quick start (local)

Needs Python 3.12+ and FFmpeg on PATH.

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
uvicorn main:app --reload --port 8000
# open http://localhost:8000/docs
```

Or with Docker:

```bash
cp .env.example .env   # set SIGNING_SECRET
docker build -t mtrends-api . && docker run --rm -p 8000:8000 --env-file .env -v mtrends-data:/data mtrends-api
```

## Two-minute tour

```bash
# What can the frontend offer? (truthful, tested status per platform)
curl -s localhost:8000/api/v1/platforms

# Read real metadata and qualities
curl -s -X POST localhost:8000/api/v1/media/analyze -H 'content-type: application/json' \
     -d '{"url":"https://www.youtube.com/watch?v=jNQXAC9IVRw"}'

# Start a download job, then poll it
curl -s -X POST localhost:8000/api/v1/media/download -H 'content-type: application/json' \
     -d '{"url":"https://www.youtube.com/watch?v=jNQXAC9IVRw","quality":"720"}'
curl -s localhost:8000/api/v1/jobs/<job_id>          # status, real progress, signed download_url

# Process your own file
curl -s -F file=@clip.mp4 -F format=mp3 localhost:8000/api/v1/tools/convert
```

## Tests

```bash
pytest -q                          # 194 tests: security, registry, API, real FFmpeg processing, jobs, S3
MTRENDS_LIVE=1 pytest tests/live -v  # live downloads from real platforms (network-dependent)
```

## Responsible use

MTrends only processes media that is publicly accessible or that the user is authorized to process. It never bypasses DRM, paywalls, private-content restrictions or logins, and refuses such content with a clear error. Users are responsible for respecting copyright and platform terms.
