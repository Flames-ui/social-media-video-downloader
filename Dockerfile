# syntax=docker/dockerfile:1
# MTrends Media Tools API — production image (Debian 13 slim + FFmpeg 7.1 + Python 3.12)
# Debian 13 (trixie, current stable) ships FFmpeg 7.1. The previous base, Debian 12 (bookworm, now
# oldstable), ships FFmpeg 5.1, older than the FFmpeg 7+ the engine and its tests target.
# Multi-arch: builds natively on amd64 and on arm64 (Oracle Cloud Always Free Ampere A1, the free host
# this service runs on; see deploy/oracle/README.md). Every base image used here publishes both.
FROM denoland/deno:bin-2.9.10 AS deno
FROM python:3.12-slim-trixie AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    APP_ENV=production \
    DATA_DIR=/data \
    PORT=8000 \
    MALLOC_ARENA_MAX=2

# FFmpeg/FFprobe from Debian (GPL build with libx264; see OPEN-SOURCE-RESEARCH.md for licence notes
# and SECURITY.md for patching guidance: rebuild the image regularly to pick up Debian security fixes).
# Deno is the JavaScript runtime yt-dlp uses to solve YouTube's player challenges (with the yt-dlp-ejs
# package from yt-dlp[default]). Without it some or all YouTube formats go missing. Single static binary.
RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg ca-certificates tini \
 && rm -rf /var/lib/apt/lists/*

COPY --from=deno /deno /usr/local/bin/deno
# The container filesystem is read-only except /data and /tmp; Deno keeps its cache in /tmp.
ENV DENO_DIR=/tmp/deno

WORKDIR /app
COPY requirements.txt .
# YTDLP_LATEST=1 installs the newest yt-dlp on top of the pin. The weekly self-update on the server
# (deploy/oracle/update.sh) builds with it, because platforms break old extractors within days.
ARG YTDLP_LATEST=0
RUN pip install -r requirements.txt \
 && if [ "$YTDLP_LATEST" = "1" ]; then pip install -U "yt-dlp[default]"; fi \
 && deno --version | head -1 \
 && ffmpeg -hide_banner -version | head -1 \
 && python -c "import yt_dlp, boto3, fastapi; print('python deps ok')"

COPY mtrends ./mtrends
COPY main.py whatsapp_processor.py pingtop_handler.py ./

# Unprivileged user; only /data is writable.
RUN useradd --system --uid 10001 --home /nonexistent --shell /usr/sbin/nologin mtrends \
 && mkdir -p /data && chown mtrends:mtrends /data
USER mtrends
VOLUME ["/data"]
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD python -c "import os,urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.environ.get(\"PORT\",\"8000\")}/health', timeout=4)" || exit 1

# One process: jobs run in-process (see ARCHITECTURE.md). tini forwards SIGTERM for graceful shutdown.
ENTRYPOINT ["/usr/bin/tini", "--"]
# Forwarded headers are handled by the app (TRUST_PROXY_HEADERS / TRUSTED_PROXY_HOPS), which reads the
# right-most hop; uvicorn's --forwarded-allow-ips='*' trusted the client-written left-most one.
# One worker: the job queue and DATA_DIR lock are per process (see ARCHITECTURE.md).
CMD ["sh", "-c", "exec uvicorn main:app --host 0.0.0.0 --port ${PORT} --no-proxy-headers --timeout-graceful-shutdown 15 --workers 1"]
