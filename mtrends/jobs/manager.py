"""In-process job manager.

* Bounded concurrency (MAX_CONCURRENT_JOBS) via a semaphore; excess jobs wait
  in state ``queued`` (bounded by MAX_QUEUED_JOBS).
* Per-client active-job cap.
* Real progress only: callers report fractions they actually measured, or
  ``None`` with a stage name when the total is unknown.
* Hard per-job timeout; cooperative cancellation that kills ffmpeg / stops
  yt-dlp at the next progress callback.
* Heartbeat + watchdog: running jobs that stop reporting are failed.
* Startup recovery: jobs that were queued/running when the process died are
  marked failed (``worker_restarted``) instead of hanging forever.
* Cleanup loop deletes expired outputs and work directories.
"""
from __future__ import annotations

import asyncio
import logging
import secrets
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Awaitable, Callable, Optional

from ..config import Settings, get_settings
from ..errors import AppError, Busy, Cancelled, Conflict, NotFound, ProcessingTimeout, RateLimited
from ..storage import get_storage
from ..storage.base import Storage
from .store import ACTIVE, TERMINAL, Job, JobStore

log = logging.getLogger("mtrends.jobs")


@dataclass
class JobContext:
    job_id: str
    work_dir: Path
    cancel_event: asyncio.Event
    manager: "JobManager"
    _last_write: float = 0.0
    outputs: list = field(default_factory=list)

    async def progress(self, fraction: Optional[float], stage: Optional[str] = None,
                       bytes_done: Optional[int] = None, bytes_total: Optional[int] = None) -> None:
        if self.cancel_event.is_set():
            raise Cancelled("The job was cancelled.")
        now = time.time()
        if fraction is not None and fraction < 0.999 and now - self._last_write < 0.5:
            return  # throttle DB writes
        self._last_write = now
        fields: dict = {"heartbeat_at": now}
        if fraction is not None:
            fields["progress"] = round(max(0.0, min(1.0, fraction)), 4)
        if stage is not None:
            fields["stage"] = stage
            if fraction is None:
                fields["progress"] = None  # unknown: don't show a stale number
        if bytes_done is not None:
            fields["bytes_done"] = bytes_done
        if bytes_total is not None:
            fields["bytes_total"] = bytes_total
        self.manager.store.update(self.job_id, **fields)

    def stage(self, name: str) -> Awaitable[None]:
        return self.progress(None, name)

    def scaled(self, lo: float, hi: float, stage: str) -> Callable[[float], Awaitable[None]]:
        """Map a sub-step's 0..1 progress into [lo, hi] of the overall job."""
        async def cb(frac: float) -> None:
            await self.progress(lo + (hi - lo) * frac, stage)
        return cb

    def add_output(self, path: Path, *, name: str, filename: str, mime: str, label: str, extra: Optional[dict] = None) -> dict:
        size = self.manager.storage.put(self.job_id, path, name)
        out = {"name": name, "filename": filename, "mime": mime, "label": label, "size_bytes": size, **(extra or {})}
        self.outputs.append(out)
        return out


Handler = Callable[[JobContext], Awaitable[Optional[dict]]]


class JobManager:
    def __init__(self, settings: Optional[Settings] = None, storage: Optional[Storage] = None):
        self.settings = settings or get_settings()
        self.store = JobStore(self.settings.db_path)
        self.storage = storage or get_storage()
        self.work_root = self.settings.work_dir
        self.work_root.mkdir(parents=True, exist_ok=True)
        self._sem = asyncio.Semaphore(self.settings.max_concurrent_jobs)
        self._tasks: dict[str, asyncio.Task] = {}
        self._cancel: dict[str, asyncio.Event] = {}
        self._bg: list[asyncio.Task] = []
        self._running = 0
        self.started_at = time.time()
        self.last_cleanup: Optional[float] = None
        self.last_watchdog: Optional[float] = None

    # ------------------------------------------------------------ lifecycle
    async def start(self) -> None:
        for jid in self.store.active_ids():
            self.store.update(jid, status="failed", error_code="worker_restarted",
                              error_message="The server restarted before this job finished. Please submit it again.",
                              finished_at=time.time(), stage=None)
        self._bg = [asyncio.create_task(self._cleanup_loop(), name="cleanup"),
                    asyncio.create_task(self._watchdog_loop(), name="watchdog")]

    async def shutdown(self, grace: float = 10.0) -> None:
        for t in self._bg:
            t.cancel()
        for ev in self._cancel.values():
            ev.set()
        if self._tasks:
            await asyncio.wait(list(self._tasks.values()), timeout=grace)
        self.store.close()

    # ------------------------------------------------------------ submission
    def submit(self, kind: str, handler: Handler, *, client: Optional[str], params: dict,
               meta: Optional[dict] = None, prepared_dir: Optional[Path] = None) -> Job:
        s = self.settings
        if self.store.count_active() >= s.max_queued_jobs + s.max_concurrent_jobs:
            if prepared_dir:
                shutil.rmtree(prepared_dir, ignore_errors=True)
            raise Busy("The server is busy. Please try again in a few minutes.")
        if client and self.store.count_active(client) >= s.max_active_jobs_per_client:
            if prepared_dir:
                shutil.rmtree(prepared_dir, ignore_errors=True)
            raise RateLimited("You already have several jobs running. Wait for them to finish.", code="too_many_active_jobs")
        job_id = prepared_dir.name if prepared_dir else self.new_job_id()
        now = time.time()
        job = Job(id=job_id, kind=kind, status="queued", created_at=now, expires_at=now + s.job_ttl_seconds,
                  stage="queued", client=client, params=params, meta=meta or {})
        self.store.create(job)
        work = prepared_dir or self.prepare_dir(job_id)
        ev = asyncio.Event()
        self._cancel[job_id] = ev
        self._tasks[job_id] = asyncio.create_task(self._run(job_id, handler, work, ev), name=f"job-{job_id}")
        return job

    @staticmethod
    def new_job_id() -> str:
        return secrets.token_hex(12)

    def prepare_dir(self, job_id: Optional[str] = None) -> Path:
        d = self.work_root / (job_id or self.new_job_id())
        d.mkdir(parents=True, exist_ok=False)
        return d

    async def _run(self, job_id: str, handler: Handler, work: Path, ev: asyncio.Event) -> None:
        try:
            async with self._sem:
                if ev.is_set():
                    raise Cancelled("The job was cancelled.")
                self._running += 1
                try:
                    now = time.time()
                    self.store.update(job_id, status="running", started_at=now, heartbeat_at=now, stage="starting")
                    ctx = JobContext(job_id=job_id, work_dir=work, cancel_event=ev, manager=self)
                    try:
                        meta = await asyncio.wait_for(handler(ctx), timeout=self.settings.job_timeout_seconds)
                    except asyncio.TimeoutError:
                        ev.set()
                        raise ProcessingTimeout("The job took longer than the allowed time.")
                    if ev.is_set():
                        raise Cancelled("The job was cancelled.")
                    job = self.store.get(job_id)
                    merged = {**(job.meta if job else {}), **(meta or {})}
                    self.store.update(job_id, status="succeeded", progress=1.0, stage="done", outputs=ctx.outputs,
                                      meta=merged, finished_at=time.time(), heartbeat_at=time.time())
                finally:
                    self._running -= 1
        except Cancelled:
            current = self.store.get(job_id)
            if current and current.status == "failed":  # watchdog already recorded why
                self.storage.delete_job(job_id)
                return
            self.store.update(job_id, status="cancelled", stage=None, error_code="cancelled",
                              error_message="The job was cancelled.", finished_at=time.time())
            self.storage.delete_job(job_id)
        except AppError as exc:
            self.store.update(job_id, status="failed", stage=None, error_code=exc.code, error_message=exc.message,
                              finished_at=time.time())
            self.storage.delete_job(job_id)
        except asyncio.CancelledError:
            self.store.update(job_id, status="failed", stage=None, error_code="worker_shutdown",
                              error_message="The server shut down before this job finished.", finished_at=time.time())
            raise
        except Exception:
            log.exception("job %s crashed", job_id)
            self.store.update(job_id, status="failed", stage=None, error_code="internal_error",
                              error_message="An unexpected error occurred while processing.", finished_at=time.time())
            self.storage.delete_job(job_id)
        finally:
            shutil.rmtree(work, ignore_errors=True)
            self._tasks.pop(job_id, None)
            self._cancel.pop(job_id, None)

    # ------------------------------------------------------------ queries
    def get(self, job_id: str) -> Job:
        job = self.store.get(job_id) if job_id and len(job_id) <= 64 else None
        if job is None:
            raise NotFound("Job not found.")
        if job.status not in ("expired",) and job.expires_at < time.time():
            self._expire(job_id)
            job = self.store.get(job_id)
        return job  # type: ignore[return-value]

    def cancel(self, job_id: str) -> Job:
        job = self.get(job_id)
        if job.status in TERMINAL:
            raise Conflict(f"The job is already {job.status}.")
        ev = self._cancel.get(job_id)
        if ev:
            ev.set()
        else:  # not owned by this process (should not happen in a single process)
            self.store.update(job_id, status="cancelled", finished_at=time.time(), error_code="cancelled",
                              error_message="The job was cancelled.")
        self.store.update(job_id, stage="cancelling")
        return self.get(job_id)

    def stats(self) -> dict:
        return {"running": self._running, "in_process_tasks": len(self._tasks),
                "max_concurrent": self.settings.max_concurrent_jobs, "by_status": self.store.counts(),
                "last_cleanup": self.last_cleanup, "last_watchdog": self.last_watchdog}

    # ------------------------------------------------------------ maintenance
    def _expire(self, job_id: str) -> None:
        ev = self._cancel.get(job_id)
        if ev:
            ev.set()
        self.storage.delete_job(job_id)
        self.store.update(job_id, status="expired", outputs=[])

    def cleanup_once(self) -> int:
        now = time.time()
        expired = self.store.expired(now)
        for jid in expired:
            self._expire(jid)
        self.store.purge_old(now - 7 * 86400)
        # orphaned work dirs (crash leftovers)
        ttl = self.settings.job_ttl_seconds
        for d in self.work_root.iterdir() if self.work_root.exists() else []:
            try:
                if d.name not in self._tasks and now - d.stat().st_mtime > ttl:
                    shutil.rmtree(d, ignore_errors=True)
            except OSError:
                pass
        self.last_cleanup = now
        return len(expired)

    async def _cleanup_loop(self) -> None:
        while True:
            try:
                n = await asyncio.to_thread(self.cleanup_once)
                if n:
                    log.info("cleanup expired %d jobs", n)
            except Exception:
                log.exception("cleanup failed")
            await asyncio.sleep(self.settings.cleanup_interval_seconds)

    def watchdog_once(self) -> list[str]:
        cutoff = time.time() - self.settings.stall_timeout_seconds
        stalled = self.store.stalled(cutoff)
        for jid in stalled:
            log.warning("job %s stalled; failing it", jid)
            ev = self._cancel.get(jid)
            if ev:
                ev.set()
            self.store.update(jid, status="failed", stage=None, error_code="stalled",
                              error_message="The job stopped making progress and was stopped.", finished_at=time.time())
        self.last_watchdog = time.time()
        return stalled

    async def _watchdog_loop(self) -> None:
        while True:
            await asyncio.sleep(min(30, self.settings.stall_timeout_seconds / 2))
            try:
                self.watchdog_once()
            except Exception:
                log.exception("watchdog failed")
