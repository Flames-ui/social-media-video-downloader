# Architecture

A **modular monolith**: one FastAPI process that also runs the background workers. This was chosen deliberately (see "Why not Celery/Redis" below); every responsibility sits behind an interface so pieces can be split out later without rewriting.

```
                ┌─────────────────────────── FastAPI process ───────────────────────────┐
 client ──HTTP──► middleware (request id, size cap, security headers, CORS)             │
                │   ├─ /health /ready                                                   │
                │   ├─ /api/v1/*  ── rate limiter ── URL validator (SSRF) ── registry ──┐│
                │   └─ legacy routes (/info, /download, …) ─────────────────────────────┤│
                │                                                                      ▼│
                │   JobManager ── semaphore(MAX_CONCURRENT_JOBS) ── handlers           ││
                │     │  SQLite job store (status, progress, outputs, heartbeat)       ││
                │     │  watchdog (stalled jobs) · cleanup loop (expired files)        ││
                │     ▼                                                                ││
                │   Platform adapters (yt-dlp, og:video, direct)   FFmpeg engine       ││
                │     │                                             (argv only)        ││
                │     ▼                                                                ││
                │   Storage (local disk │ S3-compatible) ── signed, expiring links ────►│
                └───────────────────────────────────────────────────────────────────────┘
```

## Package layout

| Module | Responsibility |
|---|---|
| `main.py` | Entry point (`uvicorn main:app`). Kept at root so old commands work. |
| `mtrends/app.py` | App factory, middleware, error envelopes, lifespan (start/stop workers). |
| `mtrends/config.py` | All settings from env vars, validated at start-up. |
| `mtrends/errors.py` | Typed errors with stable `code`s and user-safe messages. |
| `mtrends/security/urls.py` | URL normalisation, DNS checks, SSRF-safe HTTP client. |
| `mtrends/security/files.py` | Magic-byte validation, safe names, traversal-proof paths. |
| `mtrends/security/signing.py` | HMAC-signed expiring download tokens. |
| `mtrends/security/ratelimit.py` | Per-IP sliding-window limits. |
| `mtrends/platforms/` | Adapter interface, registry, yt-dlp / og:video / direct adapters. |
| `mtrends/media/ffmpeg.py` | ffprobe inspection, ffmpeg runner (progress, timeout, cancel). |
| `mtrends/media/operations.py` | Each tool as a validated ffmpeg recipe. |
| `mtrends/jobs/` | SQLite store + in-process job manager. |
| `mtrends/storage/` | `Storage` interface, local and S3 backends. |
| `mtrends/api/` | v1 routes, legacy routes, health, schemas, uploads. |

## Request → job → file

1. **Validate**: URL normalised, scheme/port/credentials checked, host resolved, every address must be public. Uploads are streamed to disk with a byte cap, magic bytes checked, then `ffprobe` must parse them.
2. **Resolve platform**: the registry picks the adapter by domain. Unknown sites, DRM services and generic pages are refused.
3. **Submit**: `JobManager.submit` checks the global queue cap and the per-client cap, stores the job (`queued`) and schedules it.
4. **Run**: a semaphore limits concurrent jobs. The handler reports *measured* progress (bytes from yt-dlp/httpx, `out_time` from ffmpeg). When a total is unknown it reports a stage name with `progress: null`.
5. **Store**: outputs move into storage under `<job_id>/<fixed name>` — never a client-supplied name.
6. **Deliver**: `GET /api/v1/jobs/{id}` returns outputs with HMAC-signed, expiring links. Local storage serves with HTTP Range support; S3 redirects to a presigned URL.
7. **Expire**: `JOB_TTL_SECONDS` after a job **finishes** (not after it was created — a long queue wait no longer eats into download time) the cleanup loop deletes its files and marks it `expired`. Queued and running jobs are never expired.

## Job states

`queued → running → succeeded | failed | cancelled`, and any job becomes `expired` after its TTL.
Failures carry `error.code` (e.g. `media_unavailable`, `authentication_required`, `too_large`, `processing_timeout`, `stalled`, `worker_restarted`).

Reliability rules:
- **Timeout**: each job is bounded by `JOB_TIMEOUT_SECONDS`; ffmpeg is killed, yt-dlp is stopped at its next progress callback.
- **Cancel**: `POST /jobs/{id}/cancel` sets an event; ffmpeg is killed immediately. A job still `queued` is recorded as `cancelled` at once and leaves the queue.
- **Heartbeat/watchdog**: the worker writes a heartbeat every 10 s while a job runs; jobs whose heartbeat stops for `STALL_TIMEOUT_SECONDS` are failed as `stalled`.
- **Shutdown**: on SIGTERM running jobs get a grace period, then anything unfinished is marked `worker_shutdown` before the process exits.
- **Single process**: an exclusive lock on `DATA_DIR/.mtrends.lock` stops a second worker/process from sharing the job DB.
- **Restart recovery**: on start-up, jobs left `queued/running` by a dead process are marked `worker_restarted` (clients get a clear error instead of polling forever).

## How to add a platform

1. If yt-dlp supports it, add one `YtDlpAdapter(...)` line in `mtrends/platforms/registry.py` with its domains and extractor prefix, status `EXPERIMENTAL`.
2. Otherwise subclass `PlatformAdapter` (see `direct.py` for an example using the SSRF-safe client) and implement `analyze` and `download`.
3. Add detection tests in `tests/test_registry.py` and a public test URL to `tests/live/test_platforms_live.py`.
4. Run the live test. Only after it passes, set `status=S.TESTED, last_verified=...` and update SUPPORTED-PLATFORMS.md.

## How to add a processing tool

1. Write a function in `mtrends/media/operations.py` that validates its numeric/enum inputs and builds an ffmpeg argv (no user strings in the argv).
2. Add a route in `mtrends/api/v1.py` using `_tool_job(...)` — it handles upload/chaining, validation, job submission and output storage.
3. Add it to `TOOLS` (the frontend catalogue) and write an end-to-end test in `tests/test_tools.py` that verifies the output with ffprobe.

## Why not Celery/Redis (yet)

Research summary (full table in ENGINEERING-REPORT.md): Celery, RQ, Dramatiq, ARQ and Huey are all maintained and permissively licensed, but every one needs a broker (Redis/Valkey/RabbitMQ) — an extra service to run, secure and pay for. For one server, an in-process `asyncio` manager with SQLite persistence gives the same guarantees that matter here (bounded concurrency, persistence of status, timeouts, cancellation, expiry, restart recovery) with zero extra infrastructure.

**Scaling path** when one machine is not enough:
1. Move job state to Postgres or Redis (replace `JobStore`).
2. Run workers as separate processes with **Dramatiq** (LGPL, Redis or RabbitMQ broker) or **RQ** (BSD, Redis/Valkey) and keep the API stateless.
   If job state moves to Postgres, **Procrastinate** (MIT, PostgreSQL-only, maintained — see OPEN-SOURCE-RESEARCH.md) avoids adding a broker at all.
3. Switch `STORAGE_BACKEND=s3` so any worker's output can be served by any API node.
4. Move rate limiting to the reverse proxy or a shared Redis counter.

The `JobManager`, `Storage` and adapter interfaces were designed so these swaps don't touch route code.
