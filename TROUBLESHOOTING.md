# Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| `/ready` shows `"ffmpeg": false` | FFmpeg not installed / not on PATH | Use the Docker image, or install FFmpeg and/or set `FFMPEG_BIN`/`FFPROBE_BIN`. |
| Download links stop working after a restart | `SIGNING_SECRET` not set (random per start) | Set a fixed `SIGNING_SECRET`. |
| YouTube: `authentication_required` "confirm you're not a bot" | YouTube blocks many data-centre IPs | Retry later or from another IP/region. A cookies file of an account **you own** (`YTDLP_COOKIES_FILE`) may help; never use others' accounts. |
| YouTube formats missing / only low quality | yt-dlp outdated or needs a JS runtime for some formats | Upgrade yt-dlp; optionally install `deno` in the image (see yt-dlp docs). |
| A platform that worked starts failing with `extraction_failed` | Platform changed; extractor broken | Upgrade yt-dlp (`pip install -U yt-dlp`), run `MTRENDS_LIVE=1 pytest tests/live`, redeploy. If still failing, downgrade the platform's status in the registry. |
| Instagram/Vimeo/Reddit refuse | They require login from server IPs | Expected; see SUPPORTED-PLATFORMS.md. |
| `server_busy` (503) | Queue full | Raise `MAX_QUEUED_JOBS`/`MAX_CONCURRENT_JOBS` if CPU allows, or add capacity. |
| `too_many_active_jobs` (429) | One client has several jobs running | Wait, or raise `MAX_ACTIVE_JOBS_PER_CLIENT`. |
| Everyone is rate-limited together | Behind a proxy without `TRUST_PROXY_HEADERS=true` — all requests appear from the proxy IP | Set `TRUST_PROXY_HEADERS=true` (only behind a proxy you control). |
| Jobs fail with `worker_restarted` | The process restarted mid-job (deploy, crash, OOM) | Normal after deploys. If frequent, check memory (FFmpeg on large videos) and lower `MAX_CONCURRENT_JOBS`. |
| Jobs fail with `stalled` / `processing_timeout` | Very long media or slow CPU | Raise `JOB_TIMEOUT_SECONDS`/`STALL_TIMEOUT_SECONDS`, or limit `MAX_MEDIA_DURATION_SECONDS`. |
| 413 on upload behind Caddy/Nginx | Proxy body limit lower than `MAX_UPLOAD_MB` | Raise `request_body max_size` (Caddy) / `client_max_body_size` (Nginx). |
| Browser CORS error | Frontend origin not in `CORS_ORIGINS` | Add it (comma-separated, exact scheme and host). |
| Disk filling up | TTL too long or cleanup failing | Check `/ready` → `cleanup_loop`; lower `JOB_TTL_SECONDS`. |

Every error response includes `request_id`; search the logs for `rid=<id>` to see the internal cause.
