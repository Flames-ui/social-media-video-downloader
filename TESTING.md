# Testing

```bash
pip install -r requirements-dev.txt     # needs FFmpeg on PATH for processing tests
pytest -q                               # full offline suite
MTRENDS_LIVE=1 pytest tests/live -v -s  # live platform downloads (network)
pip-audit -r requirements.txt           # dependency vulnerabilities
bandit -r mtrends -ll                   # static security scan
```

## What is covered (213 tests offline + 11 live)

| File | Covers |
|---|---|
| `test_security_urls.py` | URL normalisation; blocking of private/loopback/link-local/CGNAT/multicast/metadata addresses, IPv6 and IPv4-mapped forms, decimal/hex/octal/shorthand IPs, bad schemes/ports, credentials in URLs; DNS-rebinding peer check; redirect to private host. |
| `test_security_misc.py` | Signed link tampering/expiry, path traversal, upload magic-byte spoofing, filename cleaning, rate limiter. |
| `test_registry.py` | Platform detection by domain, look-alike domains not matched, DRM services refused, unknown sites refused, statuses well-formed, yt-dlp error classification. |
| `test_api.py` | Health/ready, platform/tool catalogues, OpenAPI, error envelopes, DRM/unsupported refusal, validation errors, unknown jobs, legacy error shape, body-size cap, rate limiting, CORS. |
| `test_tools.py` | Every processing tool end-to-end on real generated media, outputs verified with ffprobe (codec, duration, size, dimensions, ZIP contents, clip lengths), Range requests, signed-link enforcement, tool chaining, invalid parameter and fake/oversized/wrong-type upload rejection. |
| `test_jobs.py` | Download jobs with a controllable adapter: success, failures, hidden internals, cancellation (incl. killing FFmpeg), measured progress, expiry/cleanup, timeout, stall watchdog, restart recovery, queue and per-client limits; legacy endpoint contracts; direct HTTP adapter (byte verification, HTML rejection, size cap); og:video adapter. |
| `test_v22.py` | 2.2.0 hardening: top-level `request_id`, FFmpeg input allowlists (SDP/HLS refused, guard on every input), MPEG-TS sniffing, download verification, missing/empty outputs fail, storage off the event loop, tool `fields` match the real endpoint parameters, download-route rate limit, FFmpeg dies with a killed parent. |
| `test_storage_s3.py` | S3 backend against moto's S3 server (needs `moto[server]`). |
| `tests/live/` | Real downloads: YouTube (video, audio, thumbnail), TikTok, Dailymotion, Twitch, Facebook, Instagram, Streamable, SoundCloud, direct MP4. |

Test media is generated with FFmpeg at session start (no binary fixtures in the repo, no network).

## Results for this release (2026-12-29, 2.2.0, Python 3.13, FFmpeg 9.0.2)
- Offline suite: 213 passed, 11 skipped (live, opt-in).
- Live suite: 11/11 passed from a data-centre IP.
- Production-mode server run (downloads, tools, chaining, cancel, expiry, crash/shutdown recovery, S3): see PRODUCTION-VERIFICATION-REPORT.md.
- Docker image: **not built** (no Docker daemon in the release environment). Build once with `docker build .` before deploying.
