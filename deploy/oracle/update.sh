#!/usr/bin/env bash
# Weekly update run by mtrends-api-update.timer: pull the latest code, rebuild with the newest yt-dlp
# and fresh Debian packages, restart. Jobs running at restart end as worker_restarted (users retry).
set -euo pipefail
APP_DIR="${APP_DIR:-/opt/mtrends-api}"
BRANCH="${BRANCH:-main}"
cd "$APP_DIR"
git fetch -q origin "$BRANCH"
git reset -q --hard "origin/$BRANCH"
docker compose build --pull
docker compose up -d
docker image prune -f >/dev/null
echo "updated to $(git rev-parse --short HEAD)"
