"""Registry of media subprocesses, per job.

Every FFmpeg/FFprobe child the app starts (directly in ``media.ffmpeg`` or indirectly through yt-dlp's
FFmpeg post-processors) is registered under the job that started it, so the job manager can

* terminate them when the job is cancelled, times out, expires or the server shuts down
  (SIGTERM to the whole process group first, SIGKILL after a grace period),
* refuse to delete a job's work directory while one of its processes is still alive, and
* add their memory to the memory monitor.

Children are started in their own session (process group) so a signal reaches any helper processes
they spawn as well. ``PR_SET_PDEATHSIG`` (set in ``media.ffmpeg``) still kills them if the API process
itself dies abruptly.

The current job is carried in a ContextVar: it is set inside the job's asyncio task and copied into
``asyncio.to_thread`` workers, so yt-dlp's own Popen calls are attributed to the right job.
"""
from __future__ import annotations

import asyncio
import contextvars
import logging
import os
import signal
import subprocess  # nosec B404 - argv lists only, never a shell
import threading
import time
from typing import Optional

log = logging.getLogger("mtrends.procs")

current_job: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar("mtrends_current_job", default=None)

_lock = threading.Lock()
_by_job: dict[str, dict[int, object]] = {}  # job id -> pid -> process object (asyncio Process or Popen)
UNATTRIBUTED = "-"


def _alive_obj(proc: object) -> bool:
    if isinstance(proc, subprocess.Popen):
        return proc.poll() is None
    return getattr(proc, "returncode", 0) is None


def register(proc: object, job_id: Optional[str] = None) -> str:
    key = job_id or current_job.get() or UNATTRIBUTED
    with _lock:
        _by_job.setdefault(key, {})[proc.pid] = proc  # type: ignore[attr-defined]
    return key


def unregister(proc: object, job_id: Optional[str] = None) -> None:
    pid = getattr(proc, "pid", None)
    with _lock:
        keys = [job_id] if job_id else list(_by_job)
        for k in keys:
            procs = _by_job.get(k)
            if procs and pid in procs:
                procs.pop(pid, None)
                if not procs:
                    _by_job.pop(k, None)


def _prune() -> None:
    with _lock:
        for k in list(_by_job):
            for pid, p in list(_by_job[k].items()):
                if not _alive_obj(p):
                    _by_job[k].pop(pid, None)
            if not _by_job[k]:
                _by_job.pop(k, None)


def pids(job_id: Optional[str] = None) -> list[int]:
    _prune()
    with _lock:
        if job_id is not None:
            return list(_by_job.get(job_id, {}))
        return [pid for procs in _by_job.values() for pid in procs]


def alive(job_id: str) -> bool:
    return bool(pids(job_id))


def job_ids() -> list[str]:
    _prune()
    with _lock:
        return list(_by_job)


def _signal_group(pid: int, sig: int) -> None:
    try:
        pgid = os.getpgid(pid)
    except ProcessLookupError:
        return
    try:
        if pgid == pid:  # it leads its own group (start_new_session): signal helpers too
            os.killpg(pgid, sig)
        else:  # never signal our own group
            os.kill(pid, sig)
    except ProcessLookupError:
        pass
    except PermissionError:  # pragma: no cover
        log.warning("not permitted to signal a media process")


def _reap(proc: object) -> None:
    if isinstance(proc, subprocess.Popen):
        try:
            proc.wait(timeout=0)
        except subprocess.TimeoutExpired:
            pass


def terminate_sync(job_id: str, grace: float) -> int:
    """SIGTERM every process of the job, wait up to ``grace`` seconds, SIGKILL survivors. Returns how many
    processes were signalled. Blocking: call from a thread or at shutdown."""
    with _lock:
        procs = dict(_by_job.get(job_id, {}))
    live = {pid: p for pid, p in procs.items() if _alive_obj(p)}
    if not live:
        _prune()
        return 0
    for pid in live:
        _signal_group(pid, signal.SIGTERM)
    deadline = time.monotonic() + max(0.0, grace)
    while time.monotonic() < deadline:
        for p in live.values():
            _reap(p)
        if not any(_alive_pid(pid, p) for pid, p in live.items()):
            break
        time.sleep(0.05)
    for pid, p in live.items():
        if _alive_pid(pid, p):
            log.warning("media process did not stop after SIGTERM; killing it (job %s)", job_id)
            _signal_group(pid, signal.SIGKILL)
    for p in live.values():
        if isinstance(p, subprocess.Popen):
            try:
                p.wait(timeout=2)
            except subprocess.TimeoutExpired:  # pragma: no cover
                pass
    _prune()
    return len(live)


def _alive_pid(pid: int, proc: object) -> bool:
    if isinstance(proc, subprocess.Popen):
        return proc.poll() is None
    if getattr(proc, "returncode", None) is not None:
        return False
    try:  # asyncio Process: the event loop reaps it; probe the pid directly
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:  # pragma: no cover
        return True
    # zombie (exited, not yet reaped) counts as stopped
    try:
        with open(f"/proc/{pid}/stat") as fh:
            return fh.read().split(")")[-1].split()[0] != "Z"
    except OSError:
        return True


async def terminate(job_id: str, grace: float) -> int:
    return await asyncio.to_thread(terminate_sync, job_id, grace)


def terminate_all_sync(grace: float) -> int:
    n = 0
    for jid in job_ids():
        n += terminate_sync(jid, grace)
    return n


# --------------------------------------------------------------- yt-dlp integration

def install_ytdlp_tracking(preexec_factory, extra_args: list[str]) -> None:
    """Make yt-dlp's FFmpeg post-processors start tracked, resource-limited children.

    ``preexec_factory()`` returns the preexec_fn applied to every child (nice, rlimits, PDEATHSIG).
    yt-dlp calls ``Popen.run(...)``; a subclass keeps that API.
    """
    import yt_dlp.postprocessor.ffmpeg as ytpp
    from yt_dlp.utils import Popen as YtPopen

    if getattr(ytpp.Popen, "_mtrends_tracked", False):
        return

    class TrackedPopen(YtPopen):  # type: ignore[misc, valid-type]
        _mtrends_tracked = True

        def __init__(self, args, *a, **kw):
            kw.setdefault("start_new_session", True)
            if kw.get("preexec_fn") is None:
                kw["preexec_fn"] = preexec_factory()
            super().__init__(args, *a, **kw)
            self._mtrends_job = register(self)

        def wait(self, *a, **kw):
            try:
                return super().wait(*a, **kw)
            finally:
                if self.returncode is not None:
                    unregister(self, self._mtrends_job)

    ytpp.Popen = TrackedPopen  # type: ignore[misc]
