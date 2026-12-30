# Free hosting: Oracle Cloud Always Free

The media API runs on one **Oracle Cloud Always Free** Arm server. It costs $0: no paid plan, no R2,
no Cloudflare Containers, no GitHub Actions. Why this host: see [FREE-HOSTING-RESEARCH.md](../../FREE-HOSTING-RESEARCH.md).

| | |
|---|---|
| Server | `VM.Standard.A1.Flex`, 2 OCPU, 12 GB RAM (the Always Free Arm allowance since June 2026) |
| Disk | 50 GB boot volume (Always Free includes 200 GB of block storage) |
| Software | Ubuntu 24.04 (aarch64), Docker, this repo's `docker-compose.yml` (API + Caddy for HTTPS) |
| Files | Kept on the server's own disk (`STORAGE_BACKEND=local`), deleted after `JOB_TTL_SECONDS` (1 hour) |
| Updates | `mtrends-api-update.timer`, Mondays 04:00: git pull, rebuild with the newest yt-dlp |

## Steps

1. **Account.** Sign up at <https://www.oracle.com/cloud/free/>. Oracle asks for a card to verify
   your identity; an Always Free account that is never upgraded to Pay As You Go is not charged.
   Pick the home region carefully: Always Free servers can only be created there, and it cannot be
   changed later.
2. **Create the server.** Compute → Instances → Create instance:
   - Image: *Canonical Ubuntu 24.04* (the aarch64 build is chosen automatically for Arm).
   - Shape: *Ampere* → `VM.Standard.A1.Flex`, **2 OCPUs, 12 GB memory**. Keep the "Always Free-eligible" label.
   - Networking: create or use the default VCN and public subnet; **assign a public IPv4 address**.
   - SSH keys: upload or download a key so you can log in if needed.
   - Show advanced options → Management → *Paste cloud-init script*: paste [`cloud-init.sh`](cloud-init.sh).
   - "Out of host capacity" means no free Arm servers are left in that availability domain right
     now: pick another availability domain or try again later.
3. **Open ports 80 and 443.** Networking → Virtual cloud networks → your VCN → the public subnet's
   security list → Add ingress rules: source `0.0.0.0/0`, TCP, destination ports `80` and `443`.
   (The installer opens the same ports in the server's own firewall.)
4. **DNS.** In Cloudflare, add an `A` record `api` → the server's public IP, **Proxy status: DNS only
   (grey cloud)**. Cloudflare's free plan terms don't allow serving video through its proxy, and
   Caddy needs direct traffic to get its HTTPS certificate.
5. **Check.** `https://api.mtrends.online/ready` returns `{"status":"ready",...}`. Then run the live
   platform checks from the server: `cd /opt/mtrends-api && docker compose exec api python -m pytest tests/live -q`
   (needs `MTRENDS_LIVE=1`; see TESTING.md) and update `mtrends/platforms/registry.py` with the result.

The install takes about 5–10 minutes after the server boots. Progress: `sudo tail -f /var/log/mtrends-install.log`.
Without cloud-init, run on the server: `curl -fsSL https://raw.githubusercontent.com/Flames-ui/social-media-video-downloader/main/deploy/oracle/install.sh | sudo bash`.

## Limits to know

- **Idle reclaim.** Oracle may stop an Always Free server that is idle for 7 days (95th-percentile CPU,
  network and memory all under 20%). A stopped server can be started again from the console; the
  disk and settings are kept. Do not generate fake load: it breaks Oracle's terms.
- **YouTube** often refuses data-centre IP addresses ("Sign in to confirm you're not a bot"). The
  API reports this as `authentication_required`/`media_unavailable` and the site shows that message.
  No free host avoids it reliably; since December 2026 it also happens on some home connections.
- **One server**, `MAX_CONCURRENT_JOBS=2`. Raise it only if CPU stays low under real traffic.
- **Account idle 30+ days** (nobody signs in to the console) can be treated as abandoned by Oracle:
  sign in occasionally.

## Operate

```bash
cd /opt/mtrends-api
docker compose ps                 # running?
docker compose logs -f api        # logs (one line per request, rid=...)
sudo systemctl start mtrends-api-update   # update now
systemctl list-timers mtrends-api-update.timer
```
