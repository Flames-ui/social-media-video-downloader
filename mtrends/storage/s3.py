"""S3-compatible storage (AWS S3, Cloudflare R2, Backblaze B2, MinIO, Wasabi...).

Set STORAGE_BACKEND=s3 (boto3 is a pinned runtime dependency). Downloads are served as
short-lived presigned URLs (HTTP 307 redirect), so large files never pass
through the API process. Configure a bucket lifecycle rule to delete objects
under S3_PREFIX after 1 day as a safety net for the cleanup loop.

Status: verified against a local S3-compatible server (moto's S3 server) in
tests/test_storage_s3.py: upload, existence, presigned download (content and
Content-Disposition), chaining via fetch_to, deletion and health. Not
yet verified against a specific cloud provider account (R2/B2/AWS); run that
test with S3_TEST_ENDPOINT pointing at your bucket before launch.
"""
from __future__ import annotations

import logging
from pathlib import Path
from urllib.parse import quote

from fastapi import Response
from fastapi.responses import RedirectResponse

from ..errors import NotFound, ProcessingFailed
from .base import Storage
from .local import content_disposition

log = logging.getLogger("mtrends.s3")


class S3Storage(Storage):
    name = "s3"

    def __init__(self, *, bucket: str, prefix: str, endpoint_url: str = "", region: str = "", link_ttl: int = 3600):
        try:
            import boto3  # type: ignore
        except ImportError as exc:  # pragma: no cover - depends on optional dep
            raise RuntimeError("STORAGE_BACKEND=s3 requires the boto3 package (pip install boto3)") from exc
        self.bucket, self.prefix, self.link_ttl = bucket, prefix, link_ttl
        self.client = boto3.client("s3", endpoint_url=endpoint_url or None, region_name=region or None)

    def _key(self, job_id: str, name: str) -> str:
        return f"{self.prefix}{job_id}/{name}"

    def put(self, job_id: str, src: Path, name: str) -> int:
        size = src.stat().st_size
        try:
            self.client.upload_file(str(src), self.bucket, self._key(job_id, name))  # multipart for large files
        except Exception as exc:
            log.warning("s3 upload failed for %s/%s: %s", job_id, name, exc)
            raise ProcessingFailed("The result could not be stored. Please try again.", code="storage_failed") from None
        src.unlink(missing_ok=True)
        return size

    def fetch_to(self, job_id: str, name: str, dest: Path) -> bool:
        if not self.exists(job_id, name):
            return False
        self.client.download_file(self.bucket, self._key(job_id, name), str(dest))
        return True

    def exists(self, job_id: str, name: str) -> bool:
        try:
            self.client.head_object(Bucket=self.bucket, Key=self._key(job_id, name))
            return True
        except Exception:
            return False

    def local_path(self, job_id: str, name: str) -> Path | None:
        return None

    def response(self, job_id: str, name: str, *, filename: str, mime: str) -> Response:
        if not self.exists(job_id, name):
            raise NotFound("This file has expired or does not exist.")
        url = self.client.generate_presigned_url(
            "get_object",
            Params={"Bucket": self.bucket, "Key": self._key(job_id, name),
                    "ResponseContentDisposition": content_disposition(filename), "ResponseContentType": mime},
            ExpiresIn=min(self.link_ttl, 3600),
        )
        return RedirectResponse(url, status_code=307)

    def delete_job(self, job_id: str) -> None:
        try:
            paginator = self.client.get_paginator("list_objects_v2")
            for page in paginator.paginate(Bucket=self.bucket, Prefix=f"{self.prefix}{job_id}/"):
                keys = [{"Key": o["Key"]} for o in page.get("Contents", [])]
                if keys:
                    self.client.delete_objects(Bucket=self.bucket, Delete={"Objects": keys})
        except Exception as exc:
            log.warning("s3 delete failed for %s: %s", job_id, exc)

    def healthy(self) -> bool:
        try:
            self.client.head_bucket(Bucket=self.bucket)
            return True
        except Exception:
            return False
