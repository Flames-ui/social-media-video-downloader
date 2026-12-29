"""Cloudflare R2 through the Worker's R2 binding (STORAGE_BACKEND=r2http).

On Cloudflare Containers the gateway Worker registers an outbound intercept for a
virtual hostname (R2_GATEWAY_URL, default ``http://media-r2.internal``). Requests
the container sends there never leave Cloudflare: a ``WorkerEntrypoint`` in the
gateway (workers/media-api/src/r2gateway.ts in Flames-ui/meta-trends) answers them
with the R2 binding. No R2 access keys exist anywhere, and the intercept is only
reachable from inside this container.

Protocol (keys are always ``<prefix><job_id>/<name>``; the gateway re-validates them):

* ``GET /_health``                               -> 200 when the bucket answers
* ``PUT /o/<key>`` (Content-Length)              -> store one object (<= SINGLE_PUT_MAX)
* ``HEAD /o/<key>`` / ``GET /o/<key>`` / ``DELETE /o/<key>``
* ``DELETE /p/<prefix>``                         -> delete every object under a job prefix
* ``POST /mpu/<key>``                            -> {"upload_id"}
* ``PUT /mpu/<key>?upload_id=&part=<n>``         -> {"part_number", "etag"}
* ``POST /mpu/<key>/complete?upload_id=``        -> body {"parts": [...]}
* ``DELETE /mpu/<key>?upload_id=``               -> abort

Each request body stays below Cloudflare's 100 MiB outbound-request limit for
Containers: files above SINGLE_PUT_MAX use multipart parts of PART_SIZE.
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Iterator
from urllib.parse import quote

import httpx
from fastapi import Response
from fastapi.responses import StreamingResponse

from ..errors import NotFound, ProcessingFailed
from .base import Storage
from .local import content_disposition

log = logging.getLogger("mtrends.r2http")

SINGLE_PUT_MAX = 64 * 1024 * 1024
PART_SIZE = 32 * 1024 * 1024  # R2 needs >= 5 MiB for every part except the last


def _chunks(path: Path, start: int, length: int, size: int = 1024 * 1024) -> Iterator[bytes]:
    with path.open("rb") as fh:
        fh.seek(start)
        left = length
        while left > 0:
            b = fh.read(min(size, left))
            if not b:
                break
            left -= len(b)
            yield b


class R2HttpStorage(Storage):
    name = "r2http"

    def __init__(self, *, base_url: str, prefix: str = "media/", timeout: float = 120.0,
                 client: httpx.Client | None = None):
        self.base = base_url.rstrip("/")
        self.prefix = prefix
        self.client = client or httpx.Client(timeout=httpx.Timeout(timeout, connect=10.0), follow_redirects=False)

    def _key(self, job_id: str, name: str) -> str:
        return f"{self.prefix}{job_id}/{name}"

    def _u(self, kind: str, key: str) -> str:
        return f"{self.base}/{kind}/{quote(key, safe='/')}"

    # ------------------------------------------------------------- writes
    def put(self, job_id: str, src: Path, name: str) -> int:
        size = src.stat().st_size
        key = self._key(job_id, name)
        try:
            if size <= SINGLE_PUT_MAX:
                r = self.client.put(self._u("o", key), content=_chunks(src, 0, size),
                                    headers={"Content-Length": str(size), "Content-Type": "application/octet-stream"})
                r.raise_for_status()
            else:
                self._multipart(key, src, size)
        except Exception as exc:
            log.warning("r2 upload failed for %s: %s", key, exc)
            raise ProcessingFailed("The result could not be stored. Please try again.", code="storage_failed") from None
        src.unlink(missing_ok=True)
        return size

    def _multipart(self, key: str, src: Path, size: int) -> None:
        r = self.client.post(self._u("mpu", key))
        r.raise_for_status()
        upload_id = r.json()["upload_id"]
        parts = []
        try:
            offset, n = 0, 1
            while offset < size:
                length = min(PART_SIZE, size - offset)
                pr = self.client.put(self._u("mpu", key), params={"upload_id": upload_id, "part": n},
                                     content=_chunks(src, offset, length), headers={"Content-Length": str(length)})
                pr.raise_for_status()
                parts.append(pr.json())
                offset += length
                n += 1
            cr = self.client.post(self._u("mpu", key) + "/complete", params={"upload_id": upload_id}, json={"parts": parts})
            cr.raise_for_status()
        except Exception:
            try:
                self.client.delete(self._u("mpu", key), params={"upload_id": upload_id})
            except Exception:
                pass
            raise

    def delete_job(self, job_id: str) -> None:
        try:
            self.client.delete(self._u("p", f"{self.prefix}{job_id}/"))
        except Exception as exc:
            log.warning("r2 delete failed for %s: %s", job_id, exc)

    # ------------------------------------------------------------- reads
    def exists(self, job_id: str, name: str) -> bool:
        try:
            return self.client.head(self._u("o", self._key(job_id, name))).status_code == 200
        except Exception:
            return False

    def local_path(self, job_id: str, name: str) -> Path | None:
        return None

    def fetch_to(self, job_id: str, name: str, dest: Path) -> bool:
        with self.client.stream("GET", self._u("o", self._key(job_id, name))) as r:
            if r.status_code == 404:
                return False
            r.raise_for_status()
            with dest.open("wb") as fh:
                for chunk in r.iter_bytes(1024 * 1024):
                    fh.write(chunk)
        return True

    def response(self, job_id: str, name: str, *, filename: str, mime: str) -> Response:
        # The gateway normally serves downloads straight from R2 and never reaches this; kept so the
        # container's own /download route still works (e.g. legacy routes).
        req = self.client.build_request("GET", self._u("o", self._key(job_id, name)))
        r = self.client.send(req, stream=True)
        if r.status_code != 200:
            r.close()
            raise NotFound("This file has expired or does not exist.")
        headers = {"Content-Disposition": content_disposition(filename), "Cache-Control": "private, no-store",
                   "X-Content-Type-Options": "nosniff"}
        if r.headers.get("content-length"):
            headers["Content-Length"] = r.headers["content-length"]

        def body() -> Iterator[bytes]:
            try:
                yield from r.iter_bytes(1024 * 1024)
            finally:
                r.close()
        return StreamingResponse(body(), media_type=mime, headers=headers)

    def healthy(self) -> bool:
        try:
            return self.client.get(f"{self.base}/_health", timeout=5).status_code == 200
        except Exception:
            return False
