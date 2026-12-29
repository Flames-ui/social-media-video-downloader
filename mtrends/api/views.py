from __future__ import annotations

from urllib.parse import urlencode

from ..config import get_settings
from ..jobs.store import Job
from ..security.signing import make_token


def job_view(job: Job) -> dict:
    s = get_settings()
    base = s.public_base_url
    outputs = []
    if job.status == "succeeded":
        for o in job.outputs:
            token, exp = make_token(s.signing_secret, job.id, o["name"], min(s.download_link_ttl, max(60, int(job.expires_at - __import__("time").time()))))
            qs = urlencode({"output": o["name"], "token": token})
            outputs.append({**o, "download_url": f"{base}/api/v1/jobs/{job.id}/download?{qs}", "expires_at": exp, "token": token})
    error = None
    if job.status in ("failed", "cancelled", "expired"):
        code = job.error_code or job.status
        msg = job.error_message or ("This job's files have expired." if job.status == "expired" else "The job did not complete.")
        error = {"code": code, "message": msg, "details": {}}
    return {
        "job_id": job.id,
        "kind": job.kind,
        "status": job.status,
        "stage": job.stage if job.status in ("queued", "running") else None,
        "progress": job.progress,
        "bytes_done": job.bytes_done,
        "bytes_total": job.bytes_total,
        "created_at": job.created_at,
        "started_at": job.started_at,
        "finished_at": job.finished_at,
        "expires_at": job.expires_at,
        "outputs": outputs,
        "meta": job.meta,
        "error": error,
        "status_url": f"{base}/api/v1/jobs/{job.id}",
    }
