"""Storage abstraction: local disk now, S3-compatible object storage later."""
from __future__ import annotations

from abc import ABC, abstractmethod
from pathlib import Path

from fastapi import Response


class Storage(ABC):
    name: str

    @abstractmethod
    def put(self, job_id: str, src: Path, name: str) -> int:
        """Move/copy src into storage as job_id/name. Returns size in bytes."""

    @abstractmethod
    def exists(self, job_id: str, name: str) -> bool: ...

    @abstractmethod
    def local_path(self, job_id: str, name: str) -> Path | None:
        """A local filesystem path if the backend has one (used for chaining tools)."""

    @abstractmethod
    def fetch_to(self, job_id: str, name: str, dest: Path) -> bool:
        """Copy an object to a local path (tool chaining). False if it does not exist."""

    @abstractmethod
    def response(self, job_id: str, name: str, *, filename: str, mime: str) -> Response:
        """HTTP response delivering the object (supports Range for local files)."""

    @abstractmethod
    def delete_job(self, job_id: str) -> None: ...

    @abstractmethod
    def healthy(self) -> bool: ...
