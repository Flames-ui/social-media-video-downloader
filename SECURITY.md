# Security

## Reporting
Please report vulnerabilities privately to the repository owner (GitHub security advisory or direct message), not in a public issue.

## Threat model and controls

| Threat | Control | Where |
|---|---|---|
| **SSRF** (fetching internal services, cloud metadata `169.254.169.254`, localhost) | Only `http/https`, ports 80/443, no `user:pass@`. Decimal/hex/octal/shorthand IPv4 forms (`2130706433`, `0x7f000001`, `127.1`) are decoded and refused. Host resolved and **every** address must be public (private, loopback, link-local, CGNAT, multicast, reserved, IPv4-mapped/6to4/Teredo forms rejected). Redirects followed manually, each hop re-validated. After connecting, the actual peer IP is checked again (defeats DNS rebinding). | `security/urls.py` |
| **SSRF through yt-dlp** (redirects, CDN/manifest/fragment URLs, DNS rebinding) | Every socket `connect()` made by a yt-dlp worker thread is checked against the same public-address rules at connect time, with the address actually dialled (`security/netguard.py`, thread-local so S3/DB connections are unaffected). yt-dlp is configured to download only natively in Python (`external_downloader=native`, `hls_prefer_native`), format selectors exclude rtmp/rtsp/mms/f4m/ism, and yt-dlp's HLS fallback to an FFmpeg child process is disabled, so no network fetch leaves the guarded code path. | `security/netguard.py`, `ytdlp_adapter.py` |
| **Unknown/arbitrary sites via yt-dlp** | Registry allowlist of domains → extractor. yt-dlp's generic extractor disabled unless `ALLOW_GENERIC_EXTRACTOR=true`. Extractor key checked against the adapter after extraction. | `platforms/registry.py`, `ytdlp_adapter.py` |
| **Command injection** | FFmpeg/ffprobe run with `asyncio.create_subprocess_exec` and an argv list. No shell. User input never reaches the argv as a string: only validated numbers, enums and server-generated paths. Input paths are passed after `-i` and always absolute; `--` used for ffprobe. The old `eval()` of ffprobe output was removed. | `media/` |
| **Malicious uploads** | Request bodies are counted as they stream in by an ASGI guard (also for chunked uploads without `Content-Length`) and cut off with 413 at the cap; files are streamed to disk with a byte cap (no full read into memory), stream-count and frame-pixel limits, extension allowlist, magic-byte sniffing, then ffprobe must parse it and report expected streams. Stored under random names; the client's filename is only used, cleaned, for the download name. | `api/uploads.py`, `security/files.py` |
| **Path traversal** | All storage paths built by `safe_child()` which resolves and checks containment; job ids and output names validated by regex. | `security/files.py`, `storage/` |
| **Unauthorised file access** | Download links are HMAC-SHA256 signed over job id + output name + expiry and compared in constant time. Job ids are 128-bit random. | `security/signing.py` |
| **Client-IP spoofing** | Forwarded headers are ignored unless `TRUST_PROXY_HEADERS=true`; then the client IP is taken `TRUSTED_PROXY_HOPS` entries from the right of `X-Forwarded-For` (the left part is client-written). Uvicorn runs with `--no-proxy-headers`. | `security/ratelimit.py`, `Dockerfile` |
| **Abuse / DoS** | Per-IP request and job rate limits (polling has its own bucket), per-IP active-job cap, global queue cap, concurrency semaphore, per-job timeout, stall watchdog, size and duration limits, merge input cap, request body cap in middleware, output expiry and cleanup. FFmpeg/ffprobe run niced with `RLIMIT_CPU`, `RLIMIT_FSIZE` and no core dumps. One process per data directory is enforced by a file lock. | `ratelimit.py`, `jobs/manager.py`, `app.py` |
| **Information leakage** | Errors return stable codes and user-safe messages; stack traces, paths and raw tool output only go to logs with a request id. The legacy analyze response no longer returns a server path. | `errors.py`, `app.py` |
| **XML attacks** (legacy RSS) | Fixed feed host, size cap, DTD/entity declarations rejected before parsing. | `api/legacy.py` |
| **Secrets** | Only from environment. Production refuses to start without a ≥32-character `SIGNING_SECRET`. `.env` and cookie files git-ignored. Cookie file only for an account the operator is authorized to use. | `config.py` |
| **CORS** | Explicit origin list (mtrends.online by default). | `config.py` |
| **Container** | Non-root user, read-only root filesystem in compose, `no-new-privileges`, all capabilities dropped, only `/data` writable, CPU/memory limits, `tini` for signal handling. | `Dockerfile`, `docker-compose.yml` |

## Content policy
The service refuses — and tells the user why — DRM-protected media, private/members-only/age-gated content, and media that requires logging in. It never bypasses paywalls, encryption or access controls. DRM-only services (Netflix, Spotify, etc.) are registered as `unsupported` / `official_api_only` so the UI never offers them.

## Residual risks (known, accepted for now)
- **Defence in depth for egress**: the connect-time guard covers all Python networking in yt-dlp threads. A future yt-dlp release could add a new non-Python download path; `tests/test_hardening.py` pins the current settings so an upgrade that changes them fails CI. Where the platform allows it, also block egress to private ranges at the network level.
- **Rate limits are per process** and in memory. Behind several API instances use the reverse proxy or a shared store (see ARCHITECTURE.md).
- **FFmpeg parsers** are a large attack surface. Keep the base image updated (rebuild regularly) and keep size/duration limits.
- **Platform cookies**: if you configure `YTDLP_COOKIES_FILE`, that account's access is used for every request. Use a dedicated account you control.

## Checks run for release 2.1.0 (2026-12-29)
See PRODUCTION-READINESS-REPORT.md for the exact commands and results of this release.

## Checks run for release 2.0.0 (2026-12-29)
- `pip-audit -r requirements.txt` — no known vulnerabilities.
- `bandit -r mtrends -ll` — no high findings; medium findings reviewed and fixed or annotated (`# nosec` with reason).
- 164 automated tests including SSRF (private ranges, IPv6 forms, decimal/hex/octal/shorthand IPs, redirects to private hosts, DNS rebinding peer check), traversal, signature tampering/expiry, upload spoofing and command-injection attempts.
