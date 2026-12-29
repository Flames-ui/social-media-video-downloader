# Supported platforms

Status is **evidence-based**. "Tested" means a real public URL was downloaded end-to-end and the file verified with ffprobe on the date shown, from a data-centre IP. Platforms change often and may block server IPs; re-run `MTRENDS_LIVE=1 pytest tests/live -v` before relying on a status, and update `mtrends/platforms/registry.py` with the result.

The API exposes the same data at `GET /api/v1/platforms`.

| Platform | Status | Last verified | Video | Audio | Thumbnail | Notes |
|---|---|---|---|---|---|---|
| YouTube | supported_tested | 2026-12-29 | ✓ | ✓ | ✓ | Public videos and Shorts. YouTube frequently blocks data-centre IPs ("sign in to confirm you're not a bot"); expect intermittent `authentication_required`. Age-restricted/members-only refused. |
| TikTok | supported_tested | 2026-12-29 | ✓ | ✓ | ✓ | Public videos. |
| Facebook | supported_tested | 2026-12-29 | ✓ | ✓ | ✓ | Public videos/reels. Private or group content refused. |
| Dailymotion | supported_tested | 2026-12-29 | ✓ | ✓ | ✓ | Public videos. |
| Twitch | supported_tested | 2026-12-29 | ✓ | ✓ | ✓ | Tested with a clip. Past broadcasts depend on the channel; live streams refused. |
| SoundCloud | supported_tested | 2026-12-29 | — | ✓ | ✓ | Public streamable tracks. Go+ tracks refused. |
| Streamable | supported_tested | 2026-12-29 | ✓ | ✓ | ✓ | Public videos. |
| Direct media URL | supported_tested | 2026-12-29 | ✓ | ✓ | — | `.mp4/.webm/.mov/.mp3/...` links; content verified by magic bytes. |
| Instagram | supported_with_limitations | 2026-12-29 | ✓ | ✓ | ✓ | One public post worked without login, but Instagram usually requires login from server IPs. Expect frequent refusals. |
| Vimeo | requires_authorized_authentication | 2026-12-29 | | | | Required login even for a public test video. Works only with operator cookies of an authorized account. |
| Reddit | requires_authorized_authentication | 2026-12-29 | | | | Demanded authentication from a server IP. |
| X (Twitter) | experimental | not verified | | | | Implemented via yt-dlp; no stable public test post with video was available. |
| Pinterest, Bilibili, Tumblr, LinkedIn | experimental | not verified | | | | Implemented via yt-dlp extractors; untested. |
| PingTop | experimental | not verified | ✓ | | ✓ | `og:video` page adapter carried over from the old code; now SSRF-safe. |
| Snapchat | unsupported | — | | | | No reliable public extraction. |
| Netflix | unsupported | — | | | | DRM. Never supported. |
| Spotify | official_api_only | — | | | | DRM audio. Only Spotify's official API/embeds. |

## Frontend guidance
- Show download buttons for `supported_tested` and `supported_with_limitations` (with the note).
- Show `experimental` behind a "beta" label, or hide.
- For `requires_authorized_authentication`, `official_api_only` and `unsupported`, show the note — never a working-looking button.
