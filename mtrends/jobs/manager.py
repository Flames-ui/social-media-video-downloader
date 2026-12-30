"""In-process job manager.

* Bounded concurrency (MAX_CONCURRENT_JOBS, default 1) via a semaphore; excess jobs wait in state
  ``queued`` (bounded by MAX_QUEUED_JOBS). Admission (``admit``) is synchronous, with no await between
  the capacity check and the record being created, so concurrent requests on the single event loop
  cannot both take the last place.
* Per-client active-job cap (v1 jobs and legacy synchronous downloads counted together).
* Resource admission: no new job while memory is above MEMORY_SOFT_LIMIT_PERCENT of the budget or free
  disk is below MIN_FREE_DISK_MB plus one maximum-size download. A resource loop stops the newest
  running job when memory crosses MEMORY_HARD_LIMIT_PERCENT or the disk fills up.
* Real progress only: callers report fractions they actually measured, or ``None`` with a stage name.
* Hard per-job timeout; cooperative cancellation. Every media subprocess is registered per job
  (``media.procs``) and terminated (SIGTERM, then SIGKILL after PROCESS_KILL_GRACE_SECONDS) when the job
  ends for any reason, before its work directory is removed.
* Each job has its own work directory ``DATA_DIR/work/<job id>``. Deletion only ever targets a direct
  child of that root, never one reserved by an upload in progress, owned by a live task, or used by a
  live process; such directories are retried by the cleanup loop.
* Outputs being streamed to a client are never deleted mid-response: expiry waits for the stream to end.
* Heartbeat + watchdog: stalled or overdue jobs are failed.
* One owner per data directory (exclusive file lock), so ``--workers 2`` cannot corrupt state.
* Startup recovery: queued/running jobs from a previous process are marked failed (``worker_restarted``);
  leftover work directories and orphaned output directories are removed.
"""
from __future__ import annotations

import asyncio
import errno
import fcntl
import logging
import os
import secrets
import shutil
import time
from collections import Counter
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import AsyncIterator, Awaitable, Callable, Optional

from .. import resources
from ..config import Settings, get_settings
from ..errors import (AppError, Busy, Cancelled, Conflict, NotFound, ProcessingFailed, ProcessingTimeout, RateLimited)
from ..media import procs
from ..storage import get_storage
from ..storage.base import Storage
from .store import ACTIVE, TERMINAL, Job, JobStore

log = logging.getLogger("mtrends.jobs")

HEARTBEAT_SECONDS = 10
RESOURCE_LOG_SECONDS = 60
_JOB_DIR_CHARS = set("0123456789abcdefABCDEF")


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


def safe_details(details: dict) -> dict:
    """Error details kept on a failed job: short scalar values only (they are shown to the client)."""
    out: dict = {}
    for k, v in list((details or {}).items())[:12]:
        if isinstance(k, str) and len(k) <= 40 and (isinstance(v, (int, float, bool)) or (isinstance(v, str) and len(v) <= 80)):
            out[k] = v
    return out


def memory_pressure_error() -> Busy:
    return Busy("The server is low on memory right now. Please try again in a minute.", code="memory_pressure",
                details={"retry_after": 30})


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
        self._aborts: dict[str, AppError] = {}       # why a job was stopped by the server (memory, disk, timeout)
        self._reserved: set[str] = set()             # work dirs created for uploads not yet submitted
        self._pending_delete: set[str] = set()       # work dirs whose deletion had to wait for a process
        self._streams: Counter[str] = Counter()      # job id -> responses currently streaming its files
        self._inline: Counter[str] = Counter()       # client -> legacy synchronous downloads in progress
        self._bg: list[asyncio.Task] = []
        self._running = 0
        self.started_at = time.time()
        self.last_cleanup: Optional[float] = None
        self.last_watchdog: Optional[float] = None
        self.last_resource_check: Optional[float] = None
        self.last_memory: Optional[resources.MemorySnapshot] = None
        self.rejected: Counter[str] = Counter()      # reason -> jobs refused at admission
        self.resource_failures: Counter[str] = Counter()  # reason -> running jobs stopped by the resource loop
        self._last_resource_log = 0.0
        self._lock_fd: Optional[int] = None
        self._shutting_down = False
        self.started = False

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
        removed = await asyncio.to_thread(self.startup_cleanup)
        if removed:
            log.info("startup cleanup removed %d stale directories", removed)
        self.sample_resources()
        self._bg = [asyncio.create_task(self._cleanup_loop(), name="cleanup"),
                    asyncio.create_task(self._watchdog_loop(), name="watchdog"),
                    asyncio.create_task(self._resource_loop(), name="resources")]
        self.started = True

    async def shutdown(self, grace: float = 10.0) -> None:
        self._shutting_down = True
        self.started = False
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
        # Nothing may outlive the process: stop any media child still registered (jobs or legacy downloads).
        killed = await asyncio.to_thread(procs.terminate_all_sync, self.settings.process_kill_grace_seconds)
        if killed:
            log.warning("shutdown terminated %d media processes", killed)
        # anything still marked active belongs to no live task any more
        for jid in self.store.active_ids():
            self.store.update(jid, status="failed", stage=None, error_code="worker_shutdown",
                              error_message="The server shut down before this job finished. Please submit it again.",
                              finished_at=time.time())
        for name in list(self._pending_delete):
            self._remove_work_dir(name)
        self.store.close()
        self._release_lock()

    @property
    def shutting_down(self) -> bool:
        return self._shutting_down

    # ------------------------------------------------------------ admission
    def _active_total(self) -> int:
        return self.store.count_active() + sum(self._inline.values())

    def admit(self, client: Optional[str]) -> None:
        """Raise if a new job must not start now. Call before accepting an upload or a download."""
        s = self.settings
        if self._shutting_down:
            self.rejected["shutting_down"] += 1
            raise Busy("The server is restarting. Please try again in a minute.", details={"retry_after": 30})
        if self._active_total() >= s.max_queued_jobs + s.max_concurrent_jobs:
            self.rejected["queue_full"] += 1
            raise Busy("The server is busy. Please try again in a few minutes.", details={"retry_after": 60})
        if client and self.store.count_active(client) + self._inline[client] >= s.max_active_jobs_per_client:
            self.rejected["client_limit"] += 1
            raise RateLimited("You already have a job running. Wait for it to finish.", code="too_many_active_jobs")
        snap = self.sample_resources()
        if snap.used_bytes >= snap.soft_bytes:
            self.rejected["memory"] += 1
            log.warning("job refused: memory %.0f MB >= threshold %.0f MB (active=%d, rejected_memory=%d)",
                        snap.used_bytes / 1048576, snap.soft_bytes / 1048576, self._active_total(), self.rejected["memory"])
            raise memory_pressure_error()
        need = s.min_free_disk_mb * 1024 * 1024 + s.max_download_bytes
        free = resources.disk_free_bytes(self.settings.data_dir)
        if free < need:
            self.rejected["disk"] += 1
            log.warning("job refused: free disk %d MB below the %d MB needed", free // 1048576, need // 1048576)
            raise Busy("The server is low on temporary disk space. Please try again later.", code="insufficient_disk",
                       details={"retry_after": 120})

    # ------------------------------------------------------------ submission
    def submit(self, kind: str, handler: Handler, *, client: Optional[str], params: dict,
               meta: Optional[dict] = None, prepared_dir: Optional[Path] = None, require_output: bool = True,
               job_id: Optional[str] = None, admitted: bool = False) -> Job:
        """Queue ``handler``. With require_output (the default for every API job) a handler that returns
        without registering a file is recorded as failed, never as succeeded."""
        s = self.settings
        if not admitted:
            try:
                self.admit(client)
            except AppError:
                if prepared_dir:
                    self.release_dir(prepared_dir)
                raise
        job_id = prepared_dir.name if prepared_dir else (job_id or self.new_job_id())
        now = time.time()
        job = Job(id=job_id, kind=kind, status="queued", created_at=now, expires_at=now + s.job_ttl_seconds,
                  stage="queued", client=client, params=params, meta=meta or {})
        self.store.create(job)
        work = prepared_dir or self.prepare_dir(job_id)
        ev = asyncio.Event()
        self._cancel[job_id] = ev
        self._tasks[job_id] = asyncio.create_task(self._run(job_id, handler, work, ev, require_output), name=f"job-{job_id}")
        self._reserved.discard(job_id)  # the task owns the directory now
        return job

    @staticmethod
    def new_job_id() -> str:
        return secrets.token_hex(16)  # 128-bit: the job id is the access capability

    def prepare_dir(self, job_id: Optional[str] = None) -> Path:
        """Create an isolated work directory. It stays reserved (safe from cleanup) until it is submitted
        as a job or released."""
        name = job_id or self.new_job_id()
        d = self.work_root / name
        self._reserved.add(name)
        try:
            d.mkdir(parents=True, exist_ok=False)
        except BaseException:
            self._reserved.discard(name)
            raise
        return d

    def release_dir(self, path: Path) -> bool:
        """Delete an unsubmitted work directory (upload failed, synchronous request finished)."""
        self._reserved.discard(path.name)
        return self._remove_work_dir(path.name)

    def _remove_work_dir(self, name: str) -> bool:
        """Delete ``work_root/name`` if nothing uses it. Never touches anything outside the work root."""
        if not name or set(name) - _JOB_DIR_CHARS or len(name) > 64:
            log.warning("refusing to delete a work directory with an unexpected name")
            return False
        root = self.work_root.resolve()
        target = (self.work_root / name)
        try:
            resolved = target.resolve()
        except OSError:
            return False
        if resolved.parent != root or target.is_symlink():
            log.warning("refusing to delete a work directory outside the work root")
            return False
        if name in self._reserved or name in self._tasks or procs.alive(name):
            self._pending_delete.add(name)
            return False
        if not target.exists():
            self._pending_delete.discard(name)
            return True
        errors: list[str] = []
        shutil.rmtree(resolved, onerror=lambda *_a: errors.append("x"))
        if errors and resolved.exists():
            log.warning("could not fully remove work directory of job %s (%d errors); will retry", name, len(errors))
            self._pending_delete.add(name)
            return False
        self._pending_delete.discard(name)
        return True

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

    def abort(self, job_id: str, error: AppError) -> bool:
        """Stop a running job for a server-side reason (memory, disk, overdue). It is recorded as failed
        with ``error``'s code, not as cancelled by the user."""
        ev = self._cancel.get(job_id)
        if ev is None:
            return False
        self._aborts.setdefault(job_id, error)
        ev.set()
        return True

    async def _run(self, job_id: str, handler: Handler, work: Path, ev: asyncio.Event, require_output: bool = True) -> None:
        hb: Optional[asyncio.Task] = None
        procs.current_job.set(job_id)  # attributes every media subprocess started below to this job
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
                    # Only now, with every output stored, does the job report success.
                    self._finish(job_id, status="succeeded", progress=1.0, stage="done", outputs=ctx.outputs,
                                 meta=merged, heartbeat_at=time.time())
                finally:
                    self._running -= 1
        except Cancelled:
            await self._stop_job_processes(job_id)
            await asyncio.to_thread(self.storage.delete_job, job_id)
            reason = self._aborts.get(job_id)
            if reason is not None:
                self._finish(job_id, status="failed", stage=None, error_code=reason.code, error_message=reason.message)
            elif self._shutting_down:
                self._finish(job_id, status="failed", stage=None, error_code="worker_shutdown",
                             error_message="The server shut down before this job finished. Please submit it again.")
            else:
                self._finish(job_id, status="cancelled", stage=None, error_code="cancelled",
                             error_message="The job was cancelled.")
        except AppError as exc:
            await self._stop_job_processes(job_id)
            await asyncio.to_thread(self.storage.delete_job, job_id)
            reason = self._aborts.get(job_id) or exc
            extra = {}
            if reason.details:
                job = self.store.get(job_id)
                extra["meta"] = {**(job.meta if job else {}), "error_details": safe_details(reason.details)}
            self._finish(job_id, status="failed", stage=None, error_code=reason.code, error_message=reason.message, **extra)
        except asyncio.CancelledError:
            procs.terminate_sync(job_id, self.settings.process_kill_grace_seconds)
            self.storage.delete_job(job_id)
            self._finish(job_id, status="failed", stage=None, error_code="worker_shutdown",
                         error_message="The server shut down before this job finished. Please submit it again.")
            raise
        except OSError as exc:
            await self._stop_job_processes(job_id)
            await asyncio.to_thread(self.storage.delete_job, job_id)
            if exc.errno in (errno.ENOSPC, errno.EDQUOT):
                log.warning("job %s failed: disk full", job_id)
                self._finish(job_id, status="failed", stage=None, error_code="insufficient_disk",
                             error_message="The server ran out of temporary disk space. Please try again later.")
            elif exc.errno == errno.ENOMEM:
                self.resource_failures["memory"] += 1
                self._finish(job_id, status="failed", stage=None, error_code="memory_pressure",
                             error_message="The server ran out of memory for this job. Try a smaller file.")
            else:
                log.exception("job %s crashed (I/O)", job_id)
                self._finish(job_id, status="failed", stage=None, error_code="internal_error",
                             error_message="An unexpected error occurred while processing.")
        except MemoryError:
            self.resource_failures["memory"] += 1
            await self._stop_job_processes(job_id)
            await asyncio.to_thread(self.storage.delete_job, job_id)
            self._finish(job_id, status="failed", stage=None, error_code="memory_pressure",
                         error_message="The server ran out of memory for this job. Try a smaller file.")
        except Exception:
            log.exception("job %s crashed", job_id)
            await self._stop_job_processes(job_id)
            await asyncio.to_thread(self.storage.delete_job, job_id)
            self._finish(job_id, status="failed", stage=None, error_code="internal_error",
                         error_message="An unexpected error occurred while processing.")
        finally:
            if hb is not None:
                hb.cancel()
            # Success paths too: no media process outlives its job. Synchronous: we may be in a cancelled task.
            if procs.alive(job_id):
                procs.terminate_sync(job_id, self.settings.process_kill_grace_seconds)
            self._tasks.pop(job_id, None)
            self._cancel.pop(job_id, None)
            self._aborts.pop(job_id, None)
            self._reserved.discard(job_id)
            self._remove_work_dir(work.name)

    async def _stop_job_processes(self, job_id: str) -> None:
        if procs.alive(job_id):
            n = await procs.terminate(job_id, self.settings.process_kill_grace_seconds)
            if n:
                log.info("terminated %d media processes of job %s", n, job_id)

    # ------------------------------------------------------------ legacy synchronous downloads
    @asynccontextmanager
    async def inline_job(self, client: Optional[str], work: Path) -> AsyncIterator[None]:
        """Run a synchronous (legacy) download under the same limits as queued jobs: the global
        concurrency semaphore, the per-client cap and process tracking."""
        key = client or "-"
        self._inline[key] += 1
        token = procs.current_job.set(work.name)
        try:
            async with self._sem:
                self._running += 1
                try:
                    yield
                finally:
                    self._running -= 1
                    if procs.alive(work.name):
                        await procs.terminate(work.name, self.settings.process_kill_grace_seconds)
        finally:
            procs.current_job.reset(token)
            self._inline[key] -= 1
            if self._inline[key] <= 0:
                del self._inline[key]

    # ------------------------------------------------------------ streaming
    def stream_opened(self, job_id: str) -> None:
        self._streams[job_id] += 1

    def stream_closed(self, job_id: str) -> None:
        self._streams[job_id] -= 1
        if self._streams[job_id] <= 0:
            del self._streams[job_id]

    def is_streaming(self, job_id: str) -> bool:
        return self._streams.get(job_id, 0) > 0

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
        mem = self.last_memory.to_dict() if self.last_memory else None
        return {"running": self._running, "in_process_tasks": len(self._tasks),
                "max_concurrent": self.settings.max_concurrent_jobs, "max_queued": self.settings.max_queued_jobs,
                "legacy_inline": sum(self._inline.values()), "by_status": self.store.counts(),
                "rejected": dict(self.rejected), "resource_failures": dict(self.resource_failures),
                "active_streams": sum(self._streams.values()), "media_processes": len(procs.pids()),
                "memory": mem, "last_cleanup": self.last_cleanup, "last_watchdog": self.last_watchdog,
                "last_resource_check": self.last_resource_check}

    # ------------------------------------------------------------ maintenance
    def _expire(self, job_id: str) -> bool:
        if self.is_streaming(job_id):
            return False  # a client is still receiving the file; retried on the next cleanup pass
        ev = self._cancel.get(job_id)
        if ev:
            ev.set()
        if procs.alive(job_id):
            procs.terminate_sync(job_id, self.settings.process_kill_grace_seconds)
        self.storage.delete_job(job_id)
        self.store.update(job_id, status="expired", outputs=[])
        return True

    def startup_cleanup(self) -> int:
        """Remove what a previous process left behind. Safe because we hold the DATA_DIR lock and no job of
        this process has started yet."""
        removed = 0
        for d in list(self.work_root.iterdir()) if self.work_root.exists() else []:
            try:
                if d.is_symlink() or not d.is_dir():
                    d.unlink(missing_ok=True)
                    removed += 1
                    continue
                if self._remove_work_dir(d.name):
                    removed += 1
                elif set(d.name) - _JOB_DIR_CHARS:
                    log.warning("left an unexpected entry in the work directory")
            except OSError:
                log.warning("startup cleanup could not remove a work directory")
        removed += self._storage_orphans(min_age=0)
        return removed

    def _storage_orphans(self, *, min_age: float) -> int:
        """Delete stored outputs (local storage) whose job no longer exists or holds no downloadable file."""
        root = getattr(self.storage, "root", None)
        if self.storage.name != "local" or root is None or not Path(root).exists():
            return 0
        now, removed = time.time(), 0
        for d in list(Path(root).iterdir()):
            name = d.name
            if not d.is_dir() or d.is_symlink() or set(name) - _JOB_DIR_CHARS or name in self._tasks or self.is_streaming(name):
                continue
            job = self.store.get(name)
            if job is not None and job.status in ACTIVE:
                continue
            if job is not None and job.status == "succeeded" and job.expires_at >= now:
                continue
            try:
                if now - d.stat().st_mtime < min_age:
                    continue
            except OSError:
                continue
            self.storage.delete_job(name)
            removed += 1
        return removed

    def cleanup_once(self) -> int:
        now = time.time()
        expired = [jid for jid in self.store.expired(now) if self._expire(jid)]
        self.store.purge_old(now - 7 * 86400)
        # Work dirs whose deletion had to wait for a process to exit.
        for name in list(self._pending_delete):
            self._remove_work_dir(name)
        # Orphaned work dirs (interrupted uploads, crash leftovers) older than the TTL.
        ttl = self.settings.job_ttl_seconds
        for d in list(self.work_root.iterdir()) if self.work_root.exists() else []:
            try:
                if d.name in self._tasks or d.name in self._reserved:
                    continue
                if now - d.stat().st_mtime > ttl:
                    self._remove_work_dir(d.name)
            except OSError:
                pass
        self._storage_orphans(min_age=ttl)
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
            if procs.alive(jid):
                procs.terminate_sync(jid, self.settings.process_kill_grace_seconds)
        # Belt and braces for the per-job timeout: a job running well past it is stopped here.
        overdue = self.store.overdue(time.time() - self.settings.job_timeout_seconds - 60)
        for jid in overdue:
            if jid in stalled:
                continue
            log.warning("job %s exceeded its maximum run time; stopping it", jid)
            if not self.abort(jid, ProcessingTimeout("The job took longer than the allowed time.")):
                self._finish(jid, status="failed", stage=None, error_code="processing_timeout",
                             error_message="The job took longer than the allowed time.")
        self.last_watchdog = time.time()
        return stalled

    async def _watchdog_loop(self) -> None:
        while True:
            await asyncio.sleep(min(30, self.settings.stall_timeout_seconds / 2))
            try:
                self.watchdog_once()
            except Exception:
                log.exception("watchdog failed")

    # ------------------------------------------------------------ resources
    def sample_resources(self) -> resources.MemorySnapshot:
        s = self.settings
        snap = resources.memory_snapshot(configured_limit_mb=s.memory_limit_mb, soft_percent=s.memory_soft_limit_percent,
                                         hard_percent=s.memory_hard_limit_percent, child_pids=procs.pids())
        self.last_memory = snap
        self.last_resource_check = snap.taken_at
        return snap

    def resource_check_once(self) -> Optional[str]:
        """Sample memory and disk; stop the newest running job when a hard limit is crossed.
        Returns the id of the job that was stopped, if any."""
        snap = self.sample_resources()
        free = resources.disk_free_bytes(self.settings.data_dir)
        active = self._active_total()
        now = time.time()
        if active and now - self._last_resource_log >= RESOURCE_LOG_SECONDS:
            self._last_resource_log = now
            log.info("resources: memory=%.0fMB (process %.0fMB + media %.0fMB) soft=%.0fMB hard=%.0fMB limit=%.0fMB[%s] "
                     "disk_free=%dMB active_jobs=%d rejected=%s memory_failures=%d",
                     snap.used_bytes / 1048576, snap.process_bytes / 1048576, snap.children_bytes / 1048576,
                     snap.soft_bytes / 1048576, snap.hard_bytes / 1048576, snap.limit_bytes / 1048576, snap.limit_source,
                     free // 1048576, active, dict(self.rejected), self.resource_failures["memory"])
        running = self.store.running_newest_first()
        if not running:
            return None
        victim = running[0]
        if snap.used_bytes >= snap.hard_bytes:
            if self.abort(victim, ProcessingFailed("The server ran out of memory for this job. Try a smaller file or "
                                                   "a lower quality.", code="memory_pressure", status_code=503)):
                self.resource_failures["memory"] += 1
                log.warning("memory %.0f MB above hard threshold %.0f MB: stopping job %s (memory_failures=%d)",
                            snap.used_bytes / 1048576, snap.hard_bytes / 1048576, victim, self.resource_failures["memory"])
                return victim
        if free < self.settings.min_free_disk_mb * 1024 * 1024 // 2:
            if self.abort(victim, ProcessingFailed("The server ran out of temporary disk space. Please try again later.",
                                                   code="insufficient_disk", status_code=507)):
                self.resource_failures["disk"] += 1
                log.warning("free disk %d MB critically low: stopping job %s", free // 1048576, victim)
                return victim
        return None

    async def _resource_loop(self) -> None:
        idle_every = max(30, self.settings.resource_check_interval_seconds)
        while True:
            busy = bool(self._running or self._tasks or self._inline)
            await asyncio.sleep(self.settings.resource_check_interval_seconds if busy else idle_every)
            try:
                self.resource_check_once()  # cheap /proc reads; on the loop because it sets asyncio events
            except Exception:
                log.exception("resource check failed")
