# Supported platforms

Status is **evidence-based**. "Tested" means a real public URL was analysed, downloaded through a signed link and its file signature checked on the date shown, from the production server. Platforms change often and may block server IPs; re-run `MTRENDS_LIVE=1 pytest tests/live -v` before relying on a status, and update `mtrends/platforms/registry.py` with the result.

The API exposes the same data at `GET /api/v1/platforms`.

Statuses below come from the **production test of 2026-12-30** against `https://api.mtrends.online` (Render Free), recorded in
`Flames-ui/meta-trends` → `docs/media-tools/PRODUCTION-PLATFORM-TEST-2026-12-30.md`. `tests/test_registry.py::PRODUCTION_STATUS` keeps
`mtrends/platforms/registry.py` in line with it. mtrends.online publishes a downloader only for `supported_*` platforms.

| Platform | Status | Last verified | Passed | Not offered (why) |
|---|---|---|---|---|
| Facebook | supported_tested | 2026-12-30 | MP4, MP3 | private, group and friends-only videos |
| Twitch | supported_tested | 2026-12-30 | clips as MP4, M4A | VODs not tested; live streams refused |
| Streamable | supported_tested | 2026-12-30 | MP4 (720p, 360p) | audio not tested (test video was silent) |
| Direct media URL | supported_tested | 2026-12-30 | original file, MP3 | web pages with a player |
| Instagram | supported_with_limitations | 2026-12-30 | MP4 (Reels, video posts) | audio not tested; private accounts and Stories |
| X (Twitter) | supported_with_limitations | 2026-12-30 | video (delivered as MKV), MP3 | protected and sensitive-media posts |
| Pinterest | supported_with_limitations | 2026-12-30 | MP4 (1440p–360p), MP3 | pin.it short link failed (`media_unavailable`) |
| SoundCloud | supported_with_limitations | 2026-12-30 | original stream (M4A), MP3 | playlists; Go+ and private tracks |
| Bilibili | supported_with_limitations | 2026-12-30 | MP4 up to 720p | higher qualities need login |
| TikTok | supported_with_limitations | 2026-12-30 | audio (MP3) | video failed twice (`invalid_output`) |
| YouTube | experimental | 2026-12-30 | — | 3 of 3 refused (`authentication_required`, `media_unavailable`) |
| Dailymotion | experimental | 2026-12-30 | — | 2 of 2 `extraction_failed` |
| Tumblr | experimental | 2026-12-30 | — | `extraction_failed` |
| Vimeo | requires_authorized_authentication | 2026-12-30 | — | login required even for a public video |
| Reddit | requires_authorized_authentication | 2026-12-30 | — | authentication demanded from the server IP |
| LinkedIn | experimental | not verified | — | not tested; most posts need login |
| PingTop | experimental | not verified | — | `og:video` adapter carried over from the old code; SSRF-safe |
| Snapchat | unsupported | — | — | no reliable public extraction |
| Netflix | unsupported | — | — | DRM; never supported |
| Spotify | official_api_only | — | — | DRM audio; official API/embeds only |

A status describes the platform as a whole; a pass shows the tested links worked from this server on that day, not that every post will.

## Frontend guidance
- Show download buttons for `supported_tested` and `supported_with_limitations` (with the note).
- Show `experimental` behind a "beta" label, or hide.
- For `requires_authorized_authentication`, `official_api_only` and `unsupported`, show the note — never a working-looking button.

## Monitoring without GitHub Actions
Platforms break without warning, so re-check them on a schedule. Production runs on Render Free, which rebuilds the image (and yt-dlp) on every deploy of `main`; there is no server cron there. If you self-host on a VPS, a daily live check can be a cron entry like this:

```bash
# daily at 06:00: update yt-dlp in a scratch venv, run the live suite, ping a dead-man's switch only on success
0 6 * * * cd /opt/mtrends && . venv/bin/activate && pip install -q -U yt-dlp && \
  MTRENDS_LIVE=1 pytest tests/live -q > /var/log/mtrends-live.log 2>&1 && curl -fsS "$HEALTHCHECKS_URL" >/dev/null
```

`HEALTHCHECKS_URL` is a check URL from Healthchecks (BSD-3, hosted or self-hosted): when the run fails or stops reporting, you are alerted. Point an uptime monitor (e.g. Uptime Kuma, MIT) at `https://<api>/ready` for the service itself. When a platform fails twice in a row, change its status in `mtrends/platforms/registry.py`; when a newer yt-dlp fixes it, bump the pin in `requirements.txt` and redeploy.
