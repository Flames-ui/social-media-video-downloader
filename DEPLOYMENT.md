# Deployment

The service is one container: FastAPI + in-process workers + FFmpeg. It needs a **persistent disk** for `/data` (job DB and files) unless you use S3 storage.

**Sizing**: at least 1 vCPU / 2 GB RAM with `MAX_CONCURRENT_JOBS=1`; 2 vCPU / 4 GB for `MAX_CONCURRENT_JOBS=2`. Instances with 512 MB RAM are not suitable for video processing.

> Run **one instance** (one Uvicorn worker). Job state and rate limits live in that process; a second process on the same `DATA_DIR` refuses to start (`DataDirLocked`). See ARCHITECTURE.md before scaling out.

> **Production start-up checks**: with `APP_ENV=production` the app exits at start-up if `SIGNING_SECRET` is missing or shorter than 32 characters, `CORS_ORIGINS` is `*`, or `PUBLIC_BASE_URL` is not https.

## Option A — Cloudflare Containers (production for mtrends.online)

The production setup is the `mtrends-media-api` Worker in **Flames-ui/meta-trends** (`workers/media-api/`). It owns `api.mtrends.online`, keeps job records in D1, serves finished files straight from R2, and starts this image as a Cloudflare Container (one instance, `standard-2`: 1 vCPU, 6 GiB, 12 GB disk). Full steps, costs and limits: `workers/media-api/README.md` in that repo.

Requirements: Workers Paid plan (Containers), R2 enabled, Docker (or a compatible builder) on the machine that runs `wrangler deploy`, because Wrangler builds this Dockerfile and pushes it to Cloudflare's registry.

The Worker passes these variables when it starts the container: `APP_ENV=production`, `STORAGE_BACKEND=r2http`, `R2_GATEWAY_URL=http://media-r2.internal`, `PUBLIC_BASE_URL=https://api.mtrends.online`, `TRUST_PROXY_HEADERS=true`, `TRUSTED_PROXY_HOPS=1`, `MAX_CONCURRENT_JOBS=1`, and the secrets `SIGNING_SECRET` and `INTERNAL_TOKEN` (Worker secrets, never in git).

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
- **Monitoring**: alert on `/ready` failing; watch disk usage of `/data`.
- **Keep yt-dlp fresh**: platforms break extractors weekly. Bump the pin in `requirements.txt` regularly, run `MTRENDS_LIVE=1 pytest tests/live`, redeploy.
- **Rebuild the image monthly** for FFmpeg/Debian security patches.
- **Backups**: none needed for media (temporary). `/data/jobs.sqlite3` holds only short-lived job state.

## Rollback
Cloudflare: `npx wrangler rollback` in `workers/media-api` (Flames-ui/meta-trends), or redeploy the previous image tag. Docker: `git checkout <previous commit> && docker compose up -d --build`. The previous version's endpoints are still served by the legacy routes, so the old frontend keeps working either way.
