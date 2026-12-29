# Testing

```bash
pip install -r requirements-dev.txt     # needs FFmpeg on PATH for processing tests
pytest -q                               # full offline suite
MTRENDS_LIVE=1 pytest tests/live -v -s  # live platform downloads (network)
pip-audit -r requirements.txt           # dependency vulnerabilities
bandit -r mtrends -ll                   # static security scan
```

## What is covered (164 tests offline + 11 live)

| File | Covers |
|---|---|
| `test_security_urls.py` | URL normalisation; blocking of private/loopback/link-local/CGNAT/multicast/metadata addresses, IPv6 and IPv4-mapped forms, decimal/hex/octal/shorthand IPs, bad schemes/ports, credentials in URLs; DNS-rebinding peer check; redirect to private host. |
| `test_security_misc.py` | Signed link tampering/expiry, path traversal, upload magic-byte spoofing, filename cleaning, rate limiter. |
| `test_registry.py` | Platform detection by domain, look-alike domains not matched, DRM services refused, unknown sites refused, statuses well-formed, yt-dlp error classification. |
| `test_api.py` | Health/ready, platform/tool catalogues, OpenAPI, error envelopes, DRM/unsupported refusal, validation errors, unknown jobs, legacy error shape, body-size cap, rate limiting, CORS. |
| `test_tools.py` | Every processing tool end-to-end on real generated media, outputs verified with ffprobe (codec, duration, size, dimensions, ZIP contents, clip lengths), Range requests, signed-link enforcement, tool chaining, invalid parameter and fake/oversized/wrong-type upload rejection. |
| `test_jobs.py` | Download jobs with a controllable adapter: success, failures, hidden internals, cancellation (incl. killing FFmpeg), measured progress, expiry/cleanup, timeout, stall watchdog, restart recovery, queue and per-client limits; legacy endpoint contracts; direct HTTP adapter (byte verification, HTML rejection, size cap); og:video adapter. |
| `tests/live/` | Real downloads: YouTube (video, audio, thumbnail), TikTok, Dailymotion, Twitch, Facebook, Instagram, Streamable, SoundCloud, direct MP4. |

Test media is generated with FFmpeg at session start (no binary fixtures in the repo, no network).

## Results for this release (2026-12-29, Python 3.13, FFmpeg 9.0.2)
- Offline suite: all passed.
- Live suite: 11/11 passed from a data-centre IP. Vimeo and Reddit were separately probed and demanded authentication (recorded as `requires_authorized_authentication`).
- Docker image: **not built in the release environment** (no Docker daemon available). The production start command was run directly with `APP_ENV=production`; `/health`, `/ready` and a live analyze call succeeded and SIGTERM shut down cleanly. Build the image once with `docker build .` before the first deploy.
