#!/usr/bin/env bash
# One-time setup of the MTrends media API on a fresh Ubuntu 24.04 server (Oracle Cloud Always Free,
# Ampere A1, 2 OCPU / 12 GB). Safe to run again: it keeps an existing .env and its secret.
#
#   curl -fsSL https://raw.githubusercontent.com/Flames-ui/social-media-video-downloader/main/deploy/oracle/install.sh | sudo bash
#
# Optional environment: API_HOST (default api.mtrends.online), REPO_URL, BRANCH, APP_DIR.
set -euo pipefail

API_HOST="${API_HOST:-api.mtrends.online}"
REPO_URL="${REPO_URL:-https://github.com/Flames-ui/social-media-video-downloader.git}"
BRANCH="${BRANCH:-main}"
APP_DIR="${APP_DIR:-/opt/mtrends-api}"

[ "$(id -u)" = 0 ] || { echo "Run as root (sudo)." >&2; exit 1; }
export DEBIAN_FRONTEND=noninteractive

echo "==> Packages (Docker, Compose, git)"
apt-get update -q
apt-get install -y -q docker.io docker-compose-v2 git ca-certificates curl iptables-persistent
systemctl enable --now docker

echo "==> Open ports 80 and 443 in the server firewall"
# Oracle's Ubuntu images ship iptables rules that reject everything except SSH, even when the
# VCN security list allows the port. Insert ACCEPT rules before the REJECT rule and persist them.
for port in 80 443; do
  iptables -C INPUT -p tcp -m state --state NEW --dport "$port" -j ACCEPT 2>/dev/null \
    || iptables -I INPUT 5 -p tcp -m state --state NEW --dport "$port" -j ACCEPT
done
netfilter-persistent save >/dev/null

echo "==> Code in $APP_DIR"
if [ -d "$APP_DIR/.git" ]; then
  git -C "$APP_DIR" fetch -q origin "$BRANCH" && git -C "$APP_DIR" reset -q --hard "origin/$BRANCH"
else
  git clone -q --branch "$BRANCH" "$REPO_URL" "$APP_DIR"
fi
cd "$APP_DIR"

if [ ! -f .env ]; then
  echo "==> New .env with a generated signing secret"
  SECRET="$(head -c 48 /dev/urandom | base64 | tr -d '\n/+=' | head -c 64)"
  grep -v '^SIGNING_SECRET=' example.env > .env
  {
    echo "SIGNING_SECRET=$SECRET"
    echo "API_HOST=$API_HOST"
    echo "PUBLIC_BASE_URL=https://$API_HOST"
    echo "TRUSTED_PROXY_HOPS=1"
    echo "API_MEMORY_LIMIT=6g"
    echo "YTDLP_LATEST=1"
  } >> .env
  # Later lines win in env files, but keep one definition of each to avoid confusion.
  sed -i '0,/^PUBLIC_BASE_URL=/{/^PUBLIC_BASE_URL=/d}' .env
  chmod 600 .env
else
  echo "==> Keeping existing .env"
fi

echo "==> Build and start (first build takes a few minutes)"
docker compose up -d --build

echo "==> Weekly self-update (newest yt-dlp + OS image patches)"
install -m 755 deploy/oracle/update.sh /usr/local/bin/mtrends-api-update
cat > /etc/systemd/system/mtrends-api-update.service <<UNIT
[Unit]
Description=Update MTrends media API (git pull, rebuild with newest yt-dlp)
After=docker.service network-online.target
[Service]
Type=oneshot
Environment=APP_DIR=$APP_DIR BRANCH=$BRANCH
ExecStart=/usr/local/bin/mtrends-api-update
UNIT
cat > /etc/systemd/system/mtrends-api-update.timer <<UNIT
[Unit]
Description=Weekly MTrends media API update
[Timer]
OnCalendar=Mon *-*-* 04:00:00
RandomizedDelaySec=1h
Persistent=true
[Install]
WantedBy=timers.target
UNIT
systemctl daemon-reload
systemctl enable --now mtrends-api-update.timer

echo "==> Waiting for the API"
for _ in $(seq 1 60); do
  if docker compose exec -T api python -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8000/health',timeout=3)" 2>/dev/null; then
    echo "API is up inside the server."
    echo "Next: point $API_HOST (DNS only, grey cloud) at this server's public IP, then open https://$API_HOST/ready"
    exit 0
  fi
  sleep 5
done
echo "The API did not answer within 5 minutes. Logs: cd $APP_DIR && docker compose logs api" >&2
exit 1
