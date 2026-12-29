# Security audit — MTrends Media Tools 2.2.0

Date: 2026-12-29 · Scope: the whole backend at commit `06f5b69` (2.1.0) and the 2.2.0 changes · Method: code review, targeted experiments with real FFmpeg 9.0.2, the test suite, `bandit`, `pip-audit`, and a production-mode run of the server. Not a third-party penetration test.

## Findings fixed in 2.2.0

| # | Severity | Finding | Evidence | Fix | Test |
|---|---|---|---|---|---|
| 1 | High | **FFmpeg/FFprobe demuxer reach from uploads.** Uploads were accepted by magic bytes, then FFprobe/FFmpeg auto-detected the format with every demuxer and protocol FFmpeg was built with. The MPEG-TS check accepted any file whose first byte is `0x47` (`G`). A crafted upload starting with `G` that is really an SDP/playlist text was accepted and parsed by FFprobe's SDP demuxer, which can open network streams. FFmpeg's default protocol rules blocked RTP in the experiment, but the API relied on defaults. | Reproduced with a crafted file: FFprobe selected the `sdp` demuxer. | Every input now gets `-protocol_whitelist file` and `-format_whitelist` (only the container/image demuxers the tools need). MPEG-TS now requires sync bytes at offsets 0, 188 and 376. | `test_v22.py`: guard on every `-i`, crafted SDP rejected at upload, crafted SDP refused by FFprobe even if it got past the sniff, HLS playlist input refused, real TS accepted |
| 2 | Medium | **Orphaned FFmpeg after a hard crash.** On `kill -9` / OOM kill of the API, the running FFmpeg kept running with parent PID 1, using CPU for a job that could never be collected. | Observed in a production-mode run: one `ffmpeg` left after `kill -9`. | Media subprocesses set `PR_SET_PDEATHSIG=SIGKILL` (Linux). | `test_media_child_dies_with_its_parent` (fails without the fix); re-run against the real server: 0 left |
| 3 | Medium | **Empty or invalid downloads could "succeed".** A platform returning an empty file or a page instead of media could produce a succeeded job; a job could succeed with no output at all. | Code review of the job manager and download handlers. | Downloads are verified with FFprobe (container, duration, required audio/video streams) before being offered; jobs that must produce output fail with `invalid_output` when they don't, or when the file is empty. | `test_v22.py` verification and missing-output tests |
| 4 | Low | **File-download route had no rate limit.** `GET /jobs/{id}/download` was unlimited (signed links still required). | Code review. | Counts against the poll budget (`POLL_RATE_LIMIT_PER_MINUTE`). | `test_file_download_route_is_rate_limited` |
| 5 | Low | **Blocking storage I/O on the event loop.** Storing outputs and building S3 responses ran synchronously in async code, stalling every other request during large writes. | Code review. | Moved to worker threads. | `test_v22.py` threaded-storage test |
| 6 | Low | **`request_id` missing from response bodies,** though the docs promised it; support could not correlate a user's error with logs. | API responses. | Top-level `request_id` on every success and error envelope (nested `error.request_id` kept for compatibility). | `test_v22.py` |
| 7 | Low (ops) | **S3 storage could not start in the shipped image** (boto3 not installed) and **production ran FFmpeg 5.1** from Debian 12, older than the tested 7+. | Dockerfile/requirements review; packages.debian.org. | boto3 pinned in requirements; base image `python:3.12-slim-trixie` (FFmpeg 7.1). | S3 end-to-end run against a local S3 server |

## Areas reviewed with no new issue found
- **SSRF**: URL validation (IPv4/IPv6, mapped, decimal/hex/octal/shorthand, link-local, metadata), DNS-rebinding peer check, redirects, and the yt-dlp connect guard. Re-tested live against the running server: `169.254.169.254`, `127.1`, `[::ffff:127.0.0.1]`, `0x7f000001` and `localhost` all refused with `blocked_url`.
- **Signed links**: HMAC tokens, expiry, tampering → 404 (re-tested live).
- **Uploads**: streaming size cap, magic bytes, filename cleaning, path traversal.
- **Command execution**: argv only, no shell; CPU-time and file-size rlimits; `-nostdin`.
- **Production config**: refuses to start with a short or missing `SIGNING_SECRET` or `CORS_ORIGINS='*'` (re-tested).
- **Concurrency**: per-client active-job cap, queue cap, one process per data directory (second process refused, re-tested).

## Scanner results (2026-12-29)
- `bandit -r mtrends`: 0 high, 0 medium, 5 low (subprocess use with fixed argv, and similar expected patterns).
- `pip-audit -r requirements.txt`: no known vulnerabilities.

## Remaining risks (not fixed; documented)
- **Rate limits are per process and in memory.** Correct for the single-instance deployment; several instances need a shared store. `TRUST_PROXY_HEADERS`/`TRUSTED_PROXY_HOPS` must match the real proxy chain or all users share one limit (or clients can spoof IPs).
- **FFmpeg is a large C codebase.** The allowlists shrink what untrusted input reaches; they do not replace patching. Rebuild the image regularly for Debian security updates.
- **Platform terms**: the API refuses DRM, private and login-required media, but operators remain responsible for how it is used.
- **No authentication** on the public API by design (anonymous tool site). Abuse control is rate limits and quotas only.
