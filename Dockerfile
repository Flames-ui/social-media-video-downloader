# syntax=docker/dockerfile:1
# MTrends Media Tools API — production image (Debian slim + FFmpeg + Python 3.12)
FROM python:3.12-slim-bookworm AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    APP_ENV=production \
    DATA_DIR=/data \
    PORT=8000

# FFmpeg/FFprobe from Debian (LGPL/GPL build; see SECURITY.md for patching guidance).
# deno is optional JS runtime used by yt-dlp for some YouTube formats; not installed here
# to keep the image small — see TROUBLESHOOTING.md if YouTube formats go missing.
RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg ca-certificates tini \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt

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
CMD ["sh", "-c", "exec uvicorn main:app --host 0.0.0.0 --port ${PORT} --no-proxy-headers --timeout-graceful-shutdown 20 --workers 1"]
