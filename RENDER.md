# Deploying on Render Free

This backend runs on a Render **Free** web service: Docker runtime, **512 MB RAM, 0.1 CPU, no persistent disk**,
spins down after 15 minutes without traffic and takes about a minute to wake up. `render.yaml` holds the settings
below. Nothing in this repository creates the Render service or changes DNS: those are manual steps.

> Render says Free instances are for testing and hobby projects, not production. Expect cold starts and
> lost jobs on every restart. For steady traffic use a paid instance (2 GB+). This is the production host for `api.mtrends.online`
> (checked 31 Dec 2026); Oracle Cloud is not used.
>
> `PUBLIC_BASE_URL` was not in effect on the live service on 31 Dec 2026 (job and download links came back as `http://`).
> Set it to `https://api.mtrends.online` in the Render dashboard; since 2.4.3 the API also upgrades links for public host names itself.

## 1. Create the service (manual)

Either **New → Blueprint** and pick this repo (Render reads `render.yaml`), or **New → Web Service**:

| Setting | Value |
|---|---|
| Repository / branch | `Flames-ui/social-media-video-downloader`, `main` |
| Runtime | Docker (`./Dockerfile`, context `.`) |
| Instance type | Free |
| Health check path | `/health` |
| Start command | leave empty (the Dockerfile's `CMD` binds `0.0.0.0:$PORT` with one worker) |
| Persistent disk | none (not available on Free) |

## 2. Environment variables

`render.yaml` sets all of these. With a manual service, enter them under **Environment**.

| Variable | Value | Why |
|---|---|---|
| `APP_ENV` | `production` | Enables start-up safety checks. |
| `SIGNING_SECRET` | generated (Render "Generate") | Signs download links. Required, ≥32 chars. Never commit it. |
| `PUBLIC_BASE_URL` | `https://api.mtrends.online` | Absolute links in API responses. |
| `CORS_ORIGINS` | `https://mtrends.online,https://www.mtrends.online` | The frontend's origins. |
| `TRUST_PROXY_HEADERS` / `TRUSTED_PROXY_HOPS` | `true` / `1` | Render's proxy adds one `X-Forwarded-For` hop. Use `2` only if the Cloudflare proxy (orange cloud) is on. |
| `DATA_DIR` | `/data` | Container filesystem (ephemeral). |
| `MEMORY_LIMIT_MB` | `512` | Memory guard thresholds are percentages of this. |
| `MAX_CONCURRENT_JOBS` / `MAX_QUEUED_JOBS` / `MAX_ACTIVE_JOBS_PER_CLIENT` | `1` / `5` / `1` | One FFmpeg/yt-dlp job at a time. |
| `MAX_DOWNLOAD_MB` / `MAX_UPLOAD_MB` | `100` / `25` | Bounds disk and processing time. |
| `MAX_MEDIA_DURATION_SECONDS` / `JOB_TIMEOUT_SECONDS` / `JOB_TTL_SECONDS` | `1800` / `300` / `900` | 30 min media, 5 min jobs, files kept 15 min. |
| `FFMPEG_THREADS` / `MAX_STREAMS` | `1` / `8` | 0.1 CPU; each extra thread costs memory. |

All other variables keep their defaults (see ENVIRONMENT.md).

## 3. Custom domain `api.mtrends.online` (manual)

1. Render: service → **Settings → Custom Domains → Add** `api.mtrends.online`.
2. Cloudflare DNS: add `CNAME api → <your-service>.onrender.com`, proxy status **DNS only** (grey cloud), and
   remove any `AAAA` record for `api`. Render needs DNS only to verify the domain and issue the certificate.
3. Wait until Render shows the certificate as issued. You can then switch the record to Proxied, with
   SSL/TLS mode **Full**, and set `TRUSTED_PROXY_HOPS=2`. Keep it at `1` while the record is DNS only, or
   clients could spoof their IP.

The Cloudflare frontend does not change: it keeps calling `https://api.mtrends.online`.

## 4. Check it

```bash
curl https://api.mtrends.online/health   # {"status":"ok","version":"2.4.0","accepting_jobs":true}
curl https://api.mtrends.online/ready    # 200 + checks; 503 while memory is above the hard limit or disk is low
```
`/ready` → `details.memory` shows process and FFmpeg memory against the 512 MB limit. `details.jobs` shows
running and queued jobs, rejections (`queue_full`, `memory`, `disk`), resource failures and open download streams.

## What the backend does to fit 512 MB

- **One job at a time**, small queue. Over capacity: `503 server_busy` with `Retry-After`. Over the per-IP limit:
  `429 too_many_active_jobs`. Uploads are rejected **before** they are read when the server is full.
- **Memory guard** (every 5 s and before each job): app + child-process RSS. Above 75 % new jobs get
  `503 memory_pressure`. Above 90 % the newest running job is stopped, its FFmpeg killed, and it fails with
  `memory_pressure`, so the instance does not get OOM-killed.
- **Disk guard**: jobs are refused below `MIN_FREE_DISK_MB`; `ENOSPC` fails the job as `insufficient_disk`.
- **Size and duration checked before download** when the platform reports them; byte counters stop the
  rest. Responses are streamed from disk, never loaded into memory.
- **FFmpeg**: one decoder and one encoder thread, its own process group, bounded stderr. Cancel, timeout,
  memory abort and shutdown send SIGTERM and then SIGKILL to the whole group, so no orphans.
- **Temporary files**: one directory per job under `/data/work`, removed after success, failure, cancel or
  timeout. Expired outputs are deleted, but never while a download of them is still streaming. On start-up,
  leftovers from a previous run are removed.
- **Shutdown** (Render sends SIGTERM on deploys and spin-down): new jobs are refused, running ones are
  given a few seconds, then stopped and marked `worker_shutdown`.

Measured in CI (`.github/workflows/docker-render-smoke.yml`: this image, `--memory 512m`, Debian FFmpeg):
idle app ≈72 MB RSS. Converting a 20 s 720p upload to MP4 succeeded with a container peak of ≈204 MB
(cgroup `memory.peak`), no OOM kill, empty work directory and no FFmpeg left over. Before the decoder thread cap,
FFmpeg decoded with one thread per host core. On a 16-core host that measured about 120 MB more for 1080p.
Bigger or longer re-encodes use more. If they reach the 90 % guard, they are stopped cleanly instead of
crashing the instance.

## Known limits on Free

- **Ephemeral storage**: the job database (`/data/jobs.sqlite3`) and all files are lost on every restart,
  redeploy and spin-down. Job ids and download links from before then return `404`.
- **Cold start**: the first request after 15 idle minutes waits about a minute. The frontend should show a
  "waking up" state and retry `/health`.
- **0.1 CPU**: re-encoding is slow. Long or high-resolution tool jobs can hit the 5-minute timeout.
- **One instance only**: job state and rate limits are in-process.
- Monthly free hours and bandwidth are shared across the workspace's Free services.

## Rollback

Render → service → **Events** → pick the previous deploy → **Rollback**, or revert the commit on `main`
(auto-deploy rebuilds). The API contract is unchanged, so the frontend works with either version.
