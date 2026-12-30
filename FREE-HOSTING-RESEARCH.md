# Free hosting research (30 December 2026)

Requirement: run this API (Python, yt-dlp, FFmpeg, Deno; video downloads and conversions up to
`MAX_DOWNLOAD_MB`) for **$0**, with no paid plan, no R2 and no GitHub Actions. The API needs about
1 vCPU / 2 GB RAM per concurrent job, a few GB of temporary disk, long requests, and enough
outbound transfer for video files.

| Option | Free allowance | Fits? | Why |
|---|---|---|---|
| **Oracle Cloud Always Free (Ampere A1)** | 2 OCPU, 12 GB RAM, 200 GB disk, always on | **Yes — chosen** | Only free option with enough RAM and no request or transfer cap that video breaks. Card for identity check; capacity can be short; idle servers may be stopped. |
| Cloudflare Workers (free) | 100k requests/day, 10 ms CPU | No | Cannot run yt-dlp or FFmpeg processes. |
| Cloudflare Containers | — | No | Needs Workers Paid ($5/month minimum). |
| Hugging Face Spaces | CPU Basic 2 vCPU / 16 GB | No | New Docker Spaces need a PRO subscription since 2026. |
| Leapcell Hobby | Serverless, 3 GB-hours compute, 2 GB network / month | No | 2 GB of transfer a month is a handful of videos; no persistent server. |
| Koyeb free | 0.1 vCPU, 512 MB | No | Too small for video; new users need a paid plan/card hold. |
| Back4app Containers free | 0.25 CPU, 256 MB | No | Too small. |
| Northflank Sandbox | ~$20/month of resources | Possible, not chosen | Card required; "not for production"; egress billed at $0.06/GB beyond the credit. |
| Google Cloud Run / e2-micro | Request-based free tier / 1 GB VM | No | Billing account required and outbound transfer beyond the free GB is charged; e2-micro has 1 GB RAM. |
| Render / Railway / Fly.io | Sleep timers or small credits | No | Render is excluded by the project brief; the others run out of credit or need a card with billing. |
| Own computer + Cloudflare Tunnel | Free | No | Cloudflare's free terms don't allow serving video through its proxy (Tunnel always proxies); needs the computer on 24/7. |

Sources (checked 30 Dec 2026): Oracle Always Free resources (docs.oracle.com), InfoQ/Linuxiac on the
June 2026 A1 reduction, Hugging Face Spaces docs, Leapcell pricing and limits, Koyeb/Back4app/Northflank
pricing pages, Cloudflare Tunnel routing docs (video terms note), yt-dlp issue tracker on YouTube bot checks.

**YouTube caveat:** YouTube blocks many data-centre IPs regardless of host. The API's downloads of
other platforms (TikTok, Facebook, Dailymotion, Twitch, SoundCloud, Streamable) were verified from
a data-centre IP on 29 Dec 2026; YouTube worked from one on 30 Dec 2026 but may fail intermittently.
