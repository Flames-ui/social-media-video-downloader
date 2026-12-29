from __future__ import annotations

import shutil
from pathlib import Path
from urllib.parse import quote

from fastapi import Response
from fastapi.responses import FileResponse

from ..errors import NotFound
from ..security.files import safe_child
from .base import Storage


def content_disposition(filename: str) -> str:
    ascii_name = filename.encode("ascii", "ignore").decode() or "download"
    ascii_name = ascii_name.replace('"', "").replace("\\", "")
    return f'attachment; filename="{ascii_name}"; filename*=UTF-8\'\'{quote(filename)}'


class LocalStorage(Storage):
    name = "local"

    def __init__(self, root: Path):
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)

    def _dir(self, job_id: str) -> Path:
        return safe_child(self.root, job_id)

    def put(self, job_id: str, src: Path, name: str) -> int:
        d = self._dir(job_id)
        d.mkdir(parents=True, exist_ok=True)
        dest = safe_child(d, name)
        tmp = dest.with_name(f".{dest.name}.partial")
        shutil.move(str(src), tmp)  # same filesystem: rename; otherwise copy, then atomic rename below
        tmp.replace(dest)
        return dest.stat().st_size

    def exists(self, job_id: str, name: str) -> bool:
        try:
            return safe_child(self._dir(job_id), name).is_file()
        except Exception:
            return False

    def local_path(self, job_id: str, name: str) -> Path | None:
        p = safe_child(self._dir(job_id), name)
        return p if p.is_file() else None

    def fetch_to(self, job_id: str, name: str, dest: Path) -> bool:
        try:
            src = self.local_path(job_id, name)
        except Exception:
            return False
        if src is None:
            return False
        shutil.copyfile(src, dest)
        return True

    def response(self, job_id: str, name: str, *, filename: str, mime: str) -> Response:
        p = self.local_path(job_id, name)
        if p is None:
            raise NotFound("This file has expired or does not exist.")
        # Starlette's FileResponse streams in chunks and honours Range requests.
        return FileResponse(p, media_type=mime, headers={"Content-Disposition": content_disposition(filename),
                                                         "Cache-Control": "private, no-store",
                                                         "X-Content-Type-Options": "nosniff"})

    def delete_job(self, job_id: str) -> None:
        try:
            shutil.rmtree(self._dir(job_id), ignore_errors=True)
        except Exception:
            pass

    def healthy(self) -> bool:
        try:
            probe = self.root / ".healthcheck"
            probe.write_text("ok")
            probe.unlink()
            return True
        except OSError:
            return False
