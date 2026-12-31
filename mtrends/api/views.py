from __future__ import annotations

import ipaddress
import time
from typing import Optional
from urllib.parse import urlencode

from fastapi import Request

from ..config import get_settings
from ..jobs.store import Job, phase_of
from ..security.ratelimit import request_scheme_host
from ..security.signing import make_token


def api_base(request: Optional[Request]) -> str:
    """Absolute API origin for links. PUBLIC_BASE_URL wins; otherwise derived from the request.

    Links must be absolute: the frontend runs on another origin (mtrends.online), so a
    relative /api/v1/... link would resolve against the website instead of the API.
    """
    s = get_settings()
    if s.public_base_url:
        return s.public_base_url
    base = request_scheme_host(request) if request is not None else ""
    # Behind Render/Cloudflare the app sees plain http even though clients used https, and an http
    # link on an https page is blocked as mixed content. Upgrade links for public host names and in
    # production; keep http for local development hosts (localhost, IPs, single-label names).
    if base.startswith("http://") and (s.is_production or _is_public_host(base[len("http://"):])):
        base = "https://" + base[len("http://"):]
    return base


def _is_public_host(hostport: str) -> bool:
    host = hostport.rsplit(":", 1)[0] if not hostport.startswith("[") else hostport
    host = host.strip("[]").lower()
    if not host or "." not in host or host == "localhost" or host.endswith((".localhost", ".local", ".internal")):
        return False
    try:
        ipaddress.ip_address(host)
        return False  # IP literal: a developer or private host, not the public API name
    except ValueError:
        return True


def job_view(job: Job, request: Optional[Request] = None) -> dict:
    s = get_settings()
    base = api_base(request)
    outputs = []
    if job.status == "succeeded":
        for o in job.outputs:
            token, exp = make_token(s.signing_secret, job.id, o["name"], min(s.download_link_ttl, max(60, int(job.expires_at - time.time()))))
            qs = urlencode({"output": o["name"], "token": token})
            outputs.append({**o, "download_url": f"{base}/api/v1/jobs/{job.id}/download?{qs}", "expires_at": exp, "token": token})
    error = None
    if job.status in ("failed", "cancelled", "expired"):
        code = job.error_code or job.status
        msg = job.error_message or ("This job's files have expired." if job.status == "expired" else "The job did not complete.")
        error = {"code": code, "message": msg, "details": dict((job.meta or {}).get("error_details") or {})}
    return {
        "job_id": job.id,
        "kind": job.kind,
        "status": job.status,
        # Finer lifecycle phase: queued|analyzing|downloading|processing|cancelling|completed|failed|cancelled|expired
        "phase": phase_of(job.status, job.stage),
        "stage": job.stage if job.status in ("queued", "running") else None,
        "progress": job.progress,
        "bytes_done": job.bytes_done,
        "bytes_total": job.bytes_total,
        "created_at": job.created_at,
        "started_at": job.started_at,
        "finished_at": job.finished_at,
        "expires_at": job.expires_at,
        "outputs": outputs,
        "meta": {k: v for k, v in (job.meta or {}).items() if k != "error_details"},
        "error": error,
        "status_url": f"{base}/api/v1/jobs/{job.id}",
    }
