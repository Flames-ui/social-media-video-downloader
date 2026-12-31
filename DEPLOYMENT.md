# Deployment

The service is one container: FastAPI + in-process workers + FFmpeg. It needs a **persistent disk** for `/data` (job DB and files) unless you use S3 storage.

**Sizing**: the code defaults fit a 512 MB / 0.1 CPU instance (Render Free, one job at a time, 100 MB downloads; see **[RENDER.md](RENDER.md)**). For heavier use: 1 vCPU / 2 GB RAM with `MAX_CONCURRENT_JOBS=1`, 2 vCPU / 4 GB for `MAX_CONCURRENT_JOBS=2`, and raise the size/duration limits.

> Run **one instance** (one Uvicorn worker). Job state and rate limits live in that process; a second process on the same `DATA_DIR` refuses to start (`DataDirLocked`). See ARCHITECTURE.md before scaling out.

> **Production start-up checks**: with `APP_ENV=production` the app exits at start-up if `SIGNING_SECRET` is missing or shorter than 32 characters, `CORS_ORIGINS` is `*`, or `PUBLIC_BASE_URL` is not https.

> **Production on 31 Dec 2026:** `https://api.mtrends.online` is served by the Render Free service `social-media-video-downloader`
> (DNS CNAME → `social-media-video-downloader-da5y.onrender.com`; responses carry Render's `rndr-id` header; `/ready` reports a 512 MB cgroup).
> The owner has ruled out Oracle Cloud for MTrends, so the Oracle files below are kept only as reference and are **not used**.

## Render Free (Docker, 512 MB) — production

`render.yaml` + **[RENDER.md](RENDER.md)**: service settings, env vars, `api.mtrends.online` on Cloudflare DNS,
health checks, how the backend stays inside 512 MB, and the limits of ephemeral storage and cold starts.

## Option A — Oracle Cloud Always Free (reference only, not used for MTrends)

One Always Free Arm server (2 OCPU / 12 GB) runs `docker-compose.yml` (this API + Caddy for HTTPS).
Files stay on the server's disk and expire after an hour. Step-by-step: **[deploy/oracle/README.md](deploy/oracle/README.md)**;
one-command install: `deploy/oracle/install.sh`; why this host: [FREE-HOSTING-RESEARCH.md](FREE-HOSTING-RESEARCH.md).

> The earlier Cloudflare Containers setup (`workers/media-api` in Flames-ui/meta-trends) needs the
> Workers Paid plan and R2, so it is **not used**. The site calls `https://api.mtrends.online`
> directly, which the Render service answers.

## Option B — Any VPS with Docker (Hetzner, DigitalOcean, Contabo, …)

```bash
git clone https://github.com/Flames-ui/social-media-video-downloader.git mtrends-api && cd mtrends-api
cp .env.example .env
python3 -c "import secrets;print('SIGNING_SECRET='+secrets.token_urlsafe(48))" >> .env   # then remove the empty SIGNING_SECRET= line
nano deploy/Caddyfile                       # set your API hostname; point its DNS A record at the server
docker compose up -d --build
curl https://api.mtrends.online/ready
```
Caddy terminates HTTPS with automatic certificates and proxies to the API. Data lives in the `mtrends-data` volume.

Updating:
```bash
git pull && docker compose up -d --build     # in-flight jobs are marked worker_restarted on start-up
```

## Option C — Fly.io / Railway / Koyeb
Any platform that builds a Dockerfile works. Requirements: a persistent volume mounted at `/data` (or `STORAGE_BACKEND=s3`), one instance, the env vars from `.env.example`, health check on `/health`.

## Storage
- **local** (default): files under `/data/storage`, served by the API with Range support.
- **s3**: verified against a local S3-compatible server (`tests/test_storage_s3.py`); run that test against your real bucket with `S3_TEST_ENDPOINT`/`S3_TEST_BUCKET` before launch. Install boto3 (`pip install boto3`, or add it to `requirements.txt` before building), set `STORAGE_BACKEND=s3`, `S3_BUCKET`, `S3_ENDPOINT_URL` (for R2/B2/MinIO), `S3_REGION` and AWS credentials. Downloads redirect to presigned URLs. Add a bucket lifecycle rule deleting objects after 1 day as a safety net.

## Frontend integration (mtrends.online)
See **FRONTEND-INTEGRATION.md**.

## Operations
- **Logs**: stdout, one line per request with `rid=<request id>`; errors include the same id shown to users.
- **Monitoring**: alert on `/ready` failing; watch disk usage of `/data`. `/ready` → `details.memory` and `details.jobs` (rejections, resource failures, open streams) show resource pressure.
- **Keep yt-dlp fresh**: platforms break extractors weekly. Bump the pin in `requirements.txt` regularly, run `MTRENDS_LIVE=1 pytest tests/live`, redeploy.
- **Rebuild the image monthly** for FFmpeg/Debian security patches.
- **Backups**: none needed for media (temporary). `/data/jobs.sqlite3` holds only short-lived job state.

## Rollback
Cloudflare: `npx wrangler rollback` in `workers/media-api` (Flames-ui/meta-trends), or redeploy the previous image tag. Render: **Events → Rollback** to the previous deploy. Docker: `git checkout <previous commit> && docker compose up -d --build`. The previous version's endpoints are still served by the legacy routes, so the old frontend keeps working either way.
