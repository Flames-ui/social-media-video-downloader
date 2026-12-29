"""In-process job manager.

* Bounded concurrency (MAX_CONCURRENT_JOBS) via a semaphore; excess jobs wait
  in state ``queued`` (bounded by MAX_QUEUED_JOBS).
* Per-client active-job cap.
* Real progress only: callers report fractions they actually measured, or
  ``None`` with a stage name when the total is unknown.
* Hard per-job timeout; cooperative cancellation that kills ffmpeg / stops
  yt-dlp at the next progress callback.
* Heartbeat + watchdog: the worker loop refreshes ``heartbeat_at`` every
  HEARTBEAT_SECONDS while a job's task is alive, so long steps with no
  measurable progress are not mistaken for hangs; a job whose task died
  without recording a result is failed by the watchdog.
* One owner per data directory: an exclusive file lock stops a second
  process (e.g. ``--workers 2``) from silently failing the first one's jobs
  during startup recovery. Scale with more machines + a shared queue
  instead (ARCHITECTURE.md, "Scaling path").
* Startup recovery: jobs that were queued/running when the process died are
  marked failed (``worker_restarted``) instead of hanging forever.
* Cleanup loop deletes expired outputs and work directories.
"""
from __future__ import annotations

import asyncio
import fcntl
import logging
import os
import secrets
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Awaitable, Callable, Optional

from ..config import Settings, get_settings
from ..errors import AppError, Busy, Cancelled, Conflict, NotFound, ProcessingFailed, ProcessingTimeout, RateLimited
from ..storage import get_storage
from ..storage.base import Storage
from .store import ACTIVE, TERMINAL, Job, JobStore

log = logging.getLogger("mtrends.jobs")

HEARTBEAT_SECONDS = 10


class DataDirLocked(RuntimeError):
    pass


@dataclass
class JobContext:
    job_id: str
    work_dir: Path
    cancel_event: asyncio.Event
    manager: "JobManager"
    _last_write: float = 0.0
    outputs: list = field(default_factory=list)
    pending: list = field(default_factory=list)  # (path, name, output dict) stored after the handler returns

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
        """Register a finished file. It is written to storage by the manager after the handler returns,
        in a worker thread, so a slow S3 upload never blocks the event loop (and every other request)."""
        size = path.stat().st_size
        if size <= 0:
            raise ProcessingFailed("Processing produced an empty file.", code="invalid_output")
        out = {"name": name, "filename": filename, "mime": mime, "label": label, "size_bytes": size, **(extra or {})}
        self.outputs.append(out)
        self.pending.append((path, name, out))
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
        self._lock_fd: Optional[int] = None
        self._shutting_down = False

    # ------------------------------------------------------------ lifecycle
    def _acquire_lock(self) -> None:
        path = self.settings.data_dir / ".mtrends.lock"
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            raise DataDirLocked(
                f"Another MTrends process already uses DATA_DIR={self.settings.data_dir}. Run one API process per data "
                "directory (uvicorn --workers 1); see ARCHITECTURE.md.") from None
        os.ftruncate(fd, 0)
        os.write(fd, str(os.getpid()).encode())
        self._lock_fd = fd

    def _release_lock(self) -> None:
        if self._lock_fd is not None:
            try:
                fcntl.flock(self._lock_fd, fcntl.LOCK_UN)
                os.close(self._lock_fd)
            finally:
                self._lock_fd = None

    async def start(self) -> None:
        self._acquire_lock()
        for jid in self.store.active_ids():
            self.store.update(jid, status="failed", error_code="worker_restarted",
                              error_message="The server restarted before this job finished. Please submit it again.",
                              finished_at=time.time(), stage=None)
        self._bg = [asyncio.create_task(self._cleanup_loop(), name="cleanup"),
                    asyncio.create_task(self._watchdog_loop(), name="watchdog")]

    async def shutdown(self, grace: float = 10.0) -> None:
        self._shutting_down = True
        for t in self._bg:
            t.cancel()
        for ev in self._cancel.values():
            ev.set()
        if self._tasks:
            await asyncio.wait(list(self._tasks.values()), timeout=grace)
        for t in list(self._tasks.values()):  # still running after the grace period
            t.cancel()
        if self._tasks:
            await asyncio.wait(list(self._tasks.values()), timeout=2)
        # anything still marked active belongs to no live task any more
        for jid in self.store.active_ids():
            self.store.update(jid, status="failed", stage=None, error_code="worker_shutdown",
                              error_message="The server shut down before this job finished. Please submit it again.",
                              finished_at=time.time())
        self.store.close()
        self._release_lock()

    # ------------------------------------------------------------ submission
    def submit(self, kind: str, handler: Handler, *, client: Optional[str], params: dict,
               meta: Optional[dict] = None, prepared_dir: Optional[Path] = None, require_output: bool = True,
               job_id: Optional[str] = None) -> Job:
        """Queue ``handler``. With require_output (the default for every API job) a handler that returns
        without registering a file is recorded as failed, never as succeeded."""
        s = self.settings
        if self.store.count_active() >= s.max_queued_jobs + s.max_concurrent_jobs:
            if prepared_dir:
                shutil.rmtree(prepared_dir, ignore_errors=True)
            raise Busy("The server is busy. Please try again in a few minutes.")
        if client and self.store.count_active(client) >= s.max_active_jobs_per_client:
            if prepared_dir:
                shutil.rmtree(prepared_dir, ignore_errors=True)
            raise RateLimited("You already have several jobs running. Wait for them to finish.", code="too_many_active_jobs")
        job_id = prepared_dir.name if prepared_dir else (job_id or self.new_job_id())
        now = time.time()
        job = Job(id=job_id, kind=kind, status="queued", created_at=now, expires_at=now + s.job_ttl_seconds,
                  stage="queued", client=client, params=params, meta=meta or {})
        self.store.create(job)
        work = prepared_dir or self.prepare_dir(job_id)
        ev = asyncio.Event()
        self._cancel[job_id] = ev
        self._tasks[job_id] = asyncio.create_task(self._run(job_id, handler, work, ev, require_output), name=f"job-{job_id}")
        return job

    @staticmethod
    def new_job_id() -> str:
        return secrets.token_hex(16)  # 128-bit: the job id is the access capability

    def prepare_dir(self, job_id: Optional[str] = None) -> Path:
        d = self.work_root / (job_id or self.new_job_id())
        d.mkdir(parents=True, exist_ok=False)
        return d

    async def _heartbeat(self, job_id: str) -> None:
        while True:
            await asyncio.sleep(HEARTBEAT_SECONDS)
            self.store.update(job_id, heartbeat_at=time.time())

    def _finish(self, job_id: str, **fields) -> None:
        """Record a terminal state unless one was already recorded (watchdog, cancel of a queued job)."""
        current = self.store.get(job_id)
        if current is not None and current.status in TERMINAL:
            return
        now = time.time()
        # Outputs stay available for JOB_TTL_SECONDS after the job finishes, not after it was created.
        self.store.update(job_id, finished_at=now, expires_at=now + self.settings.job_ttl_seconds, **fields)

    async def _run(self, job_id: str, handler: Handler, work: Path, ev: asyncio.Event, require_output: bool = True) -> None:
        hb: Optional[asyncio.Task] = None
        try:
            async with self._sem:
                if ev.is_set():
                    raise Cancelled("The job was cancelled.")
                self._running += 1
                try:
                    now = time.time()
                    self.store.update(job_id, status="running", started_at=now, heartbeat_at=now, stage="starting")
                    hb = asyncio.create_task(self._heartbeat(job_id), name=f"hb-{job_id}")
                    ctx = JobContext(job_id=job_id, work_dir=work, cancel_event=ev, manager=self)
                    try:
                        meta = await asyncio.wait_for(handler(ctx), timeout=self.settings.job_timeout_seconds)
                    except asyncio.TimeoutError:
                        ev.set()
                        raise ProcessingTimeout("The job took longer than the allowed time.")
                    if ev.is_set():
                        raise Cancelled("The job was cancelled.")
                    if require_output and not ctx.outputs:
                        raise ProcessingFailed("Processing finished without producing a file.", code="invalid_output")
                    await ctx.stage("storing file")
                    for path, name, out in ctx.pending:
                        out["size_bytes"] = await asyncio.to_thread(self.storage.put, job_id, path, name)
                        if ev.is_set():
                            raise Cancelled("The job was cancelled.")
                    job = self.store.get(job_id)
                    merged = {**(job.meta if job else {}), **(meta or {})}
                    self._finish(job_id, status="succeeded", progress=1.0, stage="done", outputs=ctx.outputs,
                                 meta=merged, heartbeat_at=time.time())
                finally:
                    self._running -= 1
        except Cancelled:
            await asyncio.to_thread(self.storage.delete_job, job_id)
            if self._shutting_down:
                self._finish(job_id, status="failed", stage=None, error_code="worker_shutdown",
                             error_message="The server shut down before this job finished. Please submit it again.")
            else:
                self._finish(job_id, status="cancelled", stage=None, error_code="cancelled",
                             error_message="The job was cancelled.")
        except AppError as exc:
            await asyncio.to_thread(self.storage.delete_job, job_id)
            self._finish(job_id, status="failed", stage=None, error_code=exc.code, error_message=exc.message)
        except asyncio.CancelledError:
            self.storage.delete_job(job_id)
            self._finish(job_id, status="failed", stage=None, error_code="worker_shutdown",
                         error_message="The server shut down before this job finished. Please submit it again.")
            raise
        except Exception:
            log.exception("job %s crashed", job_id)
            await asyncio.to_thread(self.storage.delete_job, job_id)
            self._finish(job_id, status="failed", stage=None, error_code="internal_error",
                         error_message="An unexpected error occurred while processing.")
        finally:
            if hb is not None:
                hb.cancel()
            shutil.rmtree(work, ignore_errors=True)
            self._tasks.pop(job_id, None)
            self._cancel.pop(job_id, None)

    # ------------------------------------------------------------ queries
    def get(self, job_id: str) -> Job:
        job = self.store.get(job_id) if job_id and len(job_id) <= 64 else None
        if job is None:
            raise NotFound("Job not found.")
        if job.status in ("succeeded", "failed", "cancelled") and job.expires_at < time.time():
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
        if job.status == "queued" or ev is None:
            # Not started yet (or no live task owns it): record the cancellation now instead of
            # leaving the job "queued" until a worker slot frees up.
            self._finish(job_id, status="cancelled", stage=None, error_code="cancelled",
                         error_message="The job was cancelled.")
            task = self._tasks.get(job_id)
            if task is not None and job.status == "queued":
                task.cancel()  # frees its queue place at once
        else:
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
            self._finish(jid, status="failed", stage=None, error_code="stalled",
                         error_message="The job stopped responding and was stopped. Please submit it again.")
        self.last_watchdog = time.time()
        return stalled

    async def _watchdog_loop(self) -> None:
        while True:
            await asyncio.sleep(min(30, self.settings.stall_timeout_seconds / 2))
            try:
                self.watchdog_once()
            except Exception:
                log.exception("watchdog failed")
