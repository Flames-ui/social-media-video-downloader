# Open-source research — MTrends Media Tools 2.2.0

Date: 2026-12-29. Licence and activity data was read from the GitHub REST API on that date (`/repos/{owner}/{repo}`, `/license`, `/releases/latest`). Where GitHub reports `NOASSERTION`, the licence was read from the repository's own LICENSE file. "Last push" is the most recent push to the repository, not a release date.

The rule applied: adopt a project only when it fixes a real gap in this backend, has a licence compatible with a hosted commercial API, is actively maintained, and does not add a new service to run for a one-instance deployment. Everything adopted was tested here; nothing was copied from another project's source.

## Decision summary

| Area | Adopted | Considered and not adopted (why) |
|---|---|---|
| Extraction | **yt-dlp 2026.12.12** (already used; latest release, 2026-12-13) | youtube-dl (far slower extractor fixes), gallery-dl (GPL-2.0, image galleries — out of scope), streamlink (live streams only; the API refuses live streams) |
| Media processing | **FFmpeg CLI** (already used) — now FFmpeg **7.1** in the image via Debian 13 | PyAV (in-process decoding: a crash or OOM takes down the API; CLI subprocess is isolatable), MoviePy (wraps FFmpeg, slower, adds NumPy), ffmpeg-python (last push 2024-08, unmaintained), ImageMagick (large attack surface; FFmpeg already handles the image tool) |
| Job queue | **Keep the built-in SQLite + in-process queue** | Celery, RQ, Dramatiq, arq, taskiq need Redis/RabbitMQ — a second service. Procrastinate (MIT, PostgreSQL) is the best fit **if/when** the API runs more than one instance; noted in ARCHITECTURE.md |
| Object storage | **boto3 1.45.9** (now installed by default) against R2/B2/S3 | MinIO server (**archived** on GitHub; AGPL-3.0), Garage (AGPL-3.0, self-hosting burden), SeaweedFS (Apache-2.0, but another service to run), aiobotocore (async S3; not needed now that storage calls run in threads) |
| Rate limiting | **Keep built-in limiter** | slowapi (MIT; same in-memory model, no gain), fastapi-limiter (**custom "MIT + NO CLAUDE" licence, LicenseRef-MITNC-1.0** — not a standard OSI licence; rejected) |
| File-type detection | **Keep built-in magic-byte checks** (tightened this release) | python-magic (MIT, needs libmagic; broader than the allowlist we need) |
| Observability | **None added** — structured logs with `request_id` already exist | prometheus-fastapi-instrumentator (ISC), OpenTelemetry (Apache-2.0), sentry-sdk (MIT): worthwhile once there is somewhere to send metrics/errors; each needs an external endpoint the operator chooses |
| Security tooling | **pip-audit, bandit** (dev only, already used) | osv-scanner (Apache-2.0, a Go binary; pip-audit covers the Python deps), Renovate (AGPL-3.0 bot; GitHub Actions not used here) |
| Uptime / platform monitoring | Documented options only | Uptime Kuma (MIT), Healthchecks (BSD-3-Clause) — external services the operator can point at `/ready`; see "Monitoring without GitHub Actions" in SUPPORTED-PLATFORMS.md |

## Activity and licence data (2026-12-29)

| Project | Licence | Last push | Latest release | Notes |
|---|---|---|---|---|
| yt-dlp/yt-dlp | Unlicense | 2026-12-26 | 2026.12.12 (2026-12-13) | Pinned version = latest |
| ytdl-org/youtube-dl | Unlicense | 2026-11-28 | — | |
| mikf/gallery-dl | GPL-2.0 | 2026-12-22 | — | |
| streamlink/streamlink | BSD-2-Clause | 2026-12-27 | 8.7.0 (2026-12-27) | |
| FFmpeg/FFmpeg | LGPL-2.1+ (some parts GPL) | 2026-12-29 | — | Debian's build enables GPL parts (libx264): the image as a whole is GPL; the API calls it as a separate program and does not link it |
| PyAV-Org/PyAV | BSD-3-Clause | 2026-12-29 | v19.1.0 (2026-12-12) | |
| Zulko/moviepy | MIT | 2026-08-26 | — | |
| kkroening/ffmpeg-python | Apache-2.0 | 2024-08-04 | — | Unmaintained |
| ImageMagick/ImageMagick | ImageMagick licence | 2026-12-29 | — | |
| python-pillow/Pillow | MIT-CMU (HPND) | 2026-12-29 | — | |
| celery/celery | BSD-3-Clause | 2026-12-26 | — | |
| rq/rq | BSD-2-Clause | 2026-12-29 | — | |
| Bogdanp/dramatiq | LGPL-3.0 | 2026-11-10 | — | |
| python-arq/arq | MIT | 2026-04-16 | v0.28.0 (2026-04-16) | |
| taskiq-python/taskiq | MIT | 2026-12-29 | 0.13.0 (2026-09-26) | |
| procrastinate-org/procrastinate | MIT | 2026-12-28 | 3.12.0 (2026-11-19) | PostgreSQL-only queue; multi-instance path |
| minio/minio | AGPL-3.0 | 2026-04-24 | — | **Archived** |
| deuxfleurs-org/garage | AGPL-3.0 | 2026-12-21 | — | |
| seaweedfs/seaweedfs | Apache-2.0 | 2026-12-29 | 4.59 (2026-12-21) | |
| boto/boto3 | Apache-2.0 | 2026-12-29 | — | 1.45.9 on PyPI |
| aio-libs/aiobotocore | Apache-2.0 | 2026-12-27 | — | |
| laurents/slowapi | MIT | 2026-12-28 | — | |
| long2ice/fastapi-limiter | LicenseRef-MITNC-1.0 | 2026-12-20 | — | Non-standard licence |
| ahupp/python-magic | MIT | 2026-12-22 | — | |
| prometheus/client_python | Apache-2.0 | 2026-12-15 | — | |
| trallnag/prometheus-fastapi-instrumentator | ISC | 2026-12-11 | — | |
| open-telemetry/opentelemetry-python | Apache-2.0 | 2026-12-29 | — | |
| getsentry/sentry-python | MIT | 2026-12-29 | — | |
| hynek/structlog | MIT or Apache-2.0 | 2026-12-14 | — | |
| pypa/pip-audit | Apache-2.0 | 2026-12-23 | — | |
| PyCQA/bandit | Apache-2.0 | 2026-12-13 | — | |
| google/osv-scanner | Apache-2.0 | 2026-12-29 | — | |
| renovatebot/renovate | AGPL-3.0 | 2026-12-29 | — | |
| louislam/uptime-kuma | MIT | 2026-12-29 | — | |
| healthchecks/healthchecks | BSD-3-Clause | 2026-12-28 | — | |

## What the research changed in the code
1. **Docker base image Debian 12 → Debian 13.** Debian 12 is now *oldstable* and ships FFmpeg **5.1.9**; Debian 13 (stable) ships **7.1.6** (packages.debian.org, 2026-12-29). The engine and its tests target FFmpeg 7+, so production was running an older FFmpeg than anything tested. `python:3.12-slim-trixie` exists on Docker Hub (updated 2026-12-23).
2. **boto3 installed by default**, so `STORAGE_BACKEND=s3` works in the shipped image (previously it was an optional extra the Dockerfile never installed: switching to S3 would have crashed at start-up).
3. **FFmpeg input allowlists** (`-protocol_whitelist file`, `-format_whitelist …`) on every FFprobe/FFmpeg input, following FFmpeg's own security guidance for untrusted input. See SECURITY-AUDIT.md.
