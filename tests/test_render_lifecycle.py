"""Render Free readiness: temporary-file lifecycle, FFmpeg process management, concurrency and queue limits,
memory/disk guards, oversized-media rejection, streaming-safe expiry, restart behaviour and deploy files.

Everything runs offline with mocked subprocesses (shell scripts standing in for ffmpeg) and fake adapters.
"""
import asyncio
import os
import stat
import threading
import time
from dataclasses import replace
from pathlib import Path

import pytest

from mtrends import resources
from mtrends.config import get_settings
from mtrends.errors import Busy, Cancelled, MediaUnavailable, ProcessingTimeout, RateLimited, TooLarge
from mtrends.jobs.manager import JobManager
from mtrends.jobs.store import Job, phase_of
from mtrends.media import procs
from mtrends.storage.local import LocalStorage
from tests.conftest import wait_job
from tests.test_jobs import URL, fake  # noqa: F401 - fixture

ROOT = Path(__file__).resolve().parents[1]


# ----------------------------------------------------------------------------- helpers

def run(coro):
    return asyncio.run(coro)


def make_manager(tmp_path: Path, **overrides) -> JobManager:
    s = replace(get_settings(), data_dir=tmp_path, max_active_jobs_per_client=50, **overrides)
    return JobManager(s, storage=LocalStorage(s.storage_dir))


def gone(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    try:
        with open(f"/proc/{pid}/stat") as fh:
            return fh.read().rsplit(")", 1)[1].split()[0] == "Z"
    except OSError:
        return True


def wait_gone(pid: int, timeout: float = 8.0) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        if gone(pid):
            return True
        time.sleep(0.05)
    return gone(pid)


def write_output(ctx, name="out.bin", data=b"result"):
    p = ctx.work_dir / name
    p.write_bytes(data)
    ctx.add_output(p, name=name, filename=name, mime="application/octet-stream", label="out")


async def wait_status(m: JobManager, job_id: str, timeout: float = 15.0) -> Job:
    end = time.time() + timeout
    while time.time() < end:
        j = m.store.get(job_id)
        if j and j.status not in ("queued", "running") and job_id not in m._tasks:
            return j
        await asyncio.sleep(0.02)
    raise AssertionError(f"job {job_id} did not finish")


@pytest.fixture()
def fake_ffmpeg(tmp_path, monkeypatch):
    """Install a shell script as FFMPEG_BIN. ``kind``: 'graceful' exits on SIGTERM, 'stubborn' ignores it
    (forcing SIGKILL). Both start a grandchild ``sleep`` and record its pid, to check group termination."""
    import mtrends.media.ffmpeg as ff

    def install(kind="graceful", grace=0.5):
        script = tmp_path / f"ffmpeg-{kind}.sh"
        trap = "trap '' TERM\n" if kind == "stubborn" else ""
        script.write_text(f"#!/bin/sh\n{trap}echo $$ > \"$FAKE_FF_PID\"\nsleep 300 &\necho $! > \"$FAKE_FF_CHILD\"\nwait\n")
        script.chmod(script.stat().st_mode | stat.S_IEXEC)
        monkeypatch.setenv("FAKE_FF_PID", str(tmp_path / f"{kind}.pid"))
        monkeypatch.setenv("FAKE_FF_CHILD", str(tmp_path / f"{kind}.child"))
        patched = replace(get_settings(), ffmpeg_bin=str(script), process_kill_grace_seconds=grace)
        monkeypatch.setattr(ff, "get_settings", lambda: patched)
        return tmp_path / f"{kind}.pid", tmp_path / f"{kind}.child"
    return install


async def _read_pid(path: Path, timeout: float = 5.0) -> int:
    end = time.time() + timeout
    while time.time() < end:
        if path.exists() and path.read_text().strip():
            return int(path.read_text().strip())
        await asyncio.sleep(0.02)
    raise AssertionError("fake ffmpeg did not start")


# ----------------------------------------------------------------------------- 1-6 temporary files

def test_success_removes_work_dir_and_keeps_output(tmp_path):
    async def go():
        m = make_manager(tmp_path)
        await m.start()
        seen = {}

        async def h(ctx):
            (ctx.work_dir / "scratch.part").write_bytes(b"x" * 1000)
            seen["dir"] = ctx.work_dir
            write_output(ctx)
        job = m.submit("t", h, client=None, params={})
        done = await wait_status(m, job.id)
        assert done.status == "succeeded" and phase_of(done.status, done.stage) == "completed"
        assert not seen["dir"].exists()
        assert (m.settings.storage_dir / job.id / "out.bin").read_bytes() == b"result"
        await m.shutdown()
    run(go())


def test_failure_removes_partial_download(tmp_path):
    async def go():
        m = make_manager(tmp_path)
        await m.start()

        async def h(ctx):
            (ctx.work_dir / "media.mp4.part").write_bytes(b"x" * 5000)
            raise MediaUnavailable("gone")
        job = m.submit("t", h, client=None, params={})
        done = await wait_status(m, job.id)
        assert done.status == "failed" and done.error_code == "media_unavailable"
        assert not (m.work_root / job.id).exists() and not (m.settings.storage_dir / job.id).exists()
        await m.shutdown()
    run(go())


def test_cancel_removes_partial_files(tmp_path):
    async def go():
        m = make_manager(tmp_path)
        await m.start()
        started = asyncio.Event()

        async def h(ctx):
            (ctx.work_dir / "media.mp4.part").write_bytes(b"x" * 5000)
            started.set()
            for _ in range(200):
                await ctx.progress(None, "downloading")
                await asyncio.sleep(0.02)
        job = m.submit("t", h, client=None, params={})
        await asyncio.wait_for(started.wait(), 5)
        m.cancel(job.id)
        done = await wait_status(m, job.id)
        assert done.status == "cancelled"
        assert not (m.work_root / job.id).exists()
        await m.shutdown()
    run(go())


def test_timeout_removes_partial_files(tmp_path):
    async def go():
        m = make_manager(tmp_path, job_timeout_seconds=1)
        await m.start()

        async def h(ctx):
            (ctx.work_dir / "media.mp4.part").write_bytes(b"x" * 5000)
            await asyncio.sleep(30)
        job = m.submit("t", h, client=None, params={})
        done = await wait_status(m, job.id)
        assert done.status == "failed" and done.error_code == "processing_timeout"
        assert not (m.work_root / job.id).exists()
        await m.shutdown()
    run(go())


def test_expired_jobs_are_cleaned(tmp_path):
    async def go():
        m = make_manager(tmp_path)
        await m.start()
        job = m.submit("t", lambda ctx: _write_async(ctx), client=None, params={})
        await wait_status(m, job.id)
        assert (m.settings.storage_dir / job.id).exists()
        m.store.update(job.id, expires_at=time.time() - 1)
        assert m.cleanup_once() == 1
        assert m.store.get(job.id).status == "expired"
        assert not (m.settings.storage_dir / job.id).exists()
        assert m.cleanup_once() == 0  # a second pass is a no-op, not an error
        await m.shutdown()
    run(go())


async def _write_async(ctx):
    write_output(ctx)


def test_startup_cleanup_removes_orphans_only(tmp_path):
    async def go():
        m = make_manager(tmp_path)
        now = time.time()
        keep, failed, orphan = "a" * 32, "b" * 32, "c" * 32
        m.store.create(Job(id=keep, kind="t", status="succeeded", created_at=now, expires_at=now + 600))
        m.store.create(Job(id=failed, kind="t", status="failed", created_at=now, expires_at=now + 600))
        for jid in (keep, failed, orphan):
            d = m.settings.storage_dir / jid
            d.mkdir(parents=True)
            (d / "media.mp4").write_bytes(b"x")
        stale_work = m.work_root / ("d" * 32)
        stale_work.mkdir(parents=True)
        (stale_work / "media.mp4.part").write_bytes(b"x")
        outside = tmp_path / "outside.txt"
        outside.write_text("keep me")
        await m.start()
        assert not stale_work.exists()
        assert (m.settings.storage_dir / keep / "media.mp4").exists()
        assert not (m.settings.storage_dir / failed).exists()
        assert not (m.settings.storage_dir / orphan).exists()
        assert outside.read_text() == "keep me"
        await m.shutdown()
    run(go())


def test_cleanup_never_leaves_the_work_root_or_touches_other_jobs(tmp_path):
    async def go():
        m = make_manager(tmp_path)
        await m.start()
        victim = tmp_path / "victim"
        victim.mkdir()
        (victim / "f").write_text("x")
        link = m.work_root / ("e" * 32)
        link.symlink_to(victim, target_is_directory=True)
        assert m._remove_work_dir("../victim") is False
        assert m._remove_work_dir(link.name) is False
        assert (victim / "f").exists()
        # A reserved (upload in progress) directory is not deleted by cleanup, even when old.
        d = m.prepare_dir()
        os.utime(d, (time.time() - 99999, time.time() - 99999))
        m.cleanup_once()
        assert d.exists()
        m.release_dir(d)
        assert not d.exists()
        link.unlink()
        # One job failing does not remove a running job's directory.
        gate = asyncio.Event()

        async def slow(ctx):
            await gate.wait()
            write_output(ctx)

        async def bad(ctx):
            raise MediaUnavailable("x")
        a = m.submit("t", slow, client=None, params={})
        b = m.submit("t", bad, client=None, params={})
        await wait_status(m, b.id)
        assert (m.work_root / a.id).exists()
        gate.set()
        assert (await wait_status(m, a.id)).status == "succeeded"
        await m.shutdown()
    run(go())


# ----------------------------------------------------------------------------- 7-10 processes

def test_ffmpeg_terminated_on_cancel(fake_ffmpeg):
    from mtrends.media.ffmpeg import run_ffmpeg
    pid_file, child_file = fake_ffmpeg("graceful")

    async def go():
        ev = asyncio.Event()
        procs.current_job.set("f" * 32)
        task = asyncio.ensure_future(run_ffmpeg(["-i", "in.mp4", "out.mp4"], cancel_event=ev, timeout=60))
        pid = await _read_pid(pid_file)
        child = await _read_pid(child_file)
        assert pid in procs.pids("f" * 32)
        ev.set()
        with pytest.raises(Cancelled):
            await task
        return pid, child
    pid, child = run(go())
    assert wait_gone(pid) and wait_gone(child)
    assert procs.pids("f" * 32) == []


def test_ffmpeg_terminated_on_timeout_with_sigkill_escalation(fake_ffmpeg):
    from mtrends.media.ffmpeg import run_ffmpeg
    pid_file, child_file = fake_ffmpeg("stubborn", grace=0.3)

    async def go():
        t0 = time.time()
        with pytest.raises(ProcessingTimeout):
            await run_ffmpeg(["-i", "in.mp4", "out.mp4"], timeout=1)
        return await _read_pid(pid_file), await _read_pid(child_file), time.time() - t0
    pid, child, took = run(go())
    assert wait_gone(pid) and wait_gone(child)  # SIGTERM ignored -> SIGKILL to the whole group
    assert took < 10


def test_job_end_kills_ffmpeg_children(tmp_path, fake_ffmpeg):
    """A job whose handler is cancelled by the job timeout leaves no ffmpeg or grandchild behind."""
    from mtrends.media.ffmpeg import run_ffmpeg
    pid_file, child_file = fake_ffmpeg("stubborn", grace=0.3)

    async def go():
        m = make_manager(tmp_path, job_timeout_seconds=2)
        await m.start()

        async def h(ctx):
            await run_ffmpeg(["-i", "in.mp4", "out.mp4"], cancel_event=ctx.cancel_event, timeout=60)
        job = m.submit("t", h, client=None, params={})
        pid, child = await _read_pid(pid_file), await _read_pid(child_file)
        done = await wait_status(m, job.id)
        await m.shutdown()
        return done, pid, child
    done, pid, child = run(go())
    assert done.error_code == "processing_timeout"
    assert wait_gone(pid) and wait_gone(child)


def test_ytdlp_ffmpeg_children_are_tracked_and_killed():
    import yt_dlp.postprocessor.ffmpeg as ytpp

    import mtrends.platforms.ytdlp_adapter  # noqa: F401 - installs tracking
    assert getattr(ytpp.Popen, "_mtrends_tracked", False)
    jid = "1" * 32
    token = procs.current_job.set(jid)
    try:
        p = ytpp.Popen(["sleep", "30"])
        assert p.pid in procs.pids(jid)
        assert os.getpgid(p.pid) == p.pid  # own process group
        assert procs.terminate_sync(jid, 0.5) == 1
        assert p.poll() is not None and procs.pids(jid) == []
        out, _, rc = ytpp.Popen.run(["true"])
        assert rc == 0 and procs.pids(jid) == []
    finally:
        procs.current_job.reset(token)


def test_graceful_shutdown_stops_jobs_and_processes(tmp_path, fake_ffmpeg):
    from mtrends.media.ffmpeg import run_ffmpeg
    pid_file, child_file = fake_ffmpeg("graceful")

    async def go():
        m = make_manager(tmp_path)
        await m.start()

        async def h(ctx):
            await run_ffmpeg(["-i", "in.mp4", "out.mp4"], cancel_event=ctx.cancel_event, timeout=60)
        job = m.submit("t", h, client=None, params={})
        pid, child = await _read_pid(pid_file), await _read_pid(child_file)
        await m.shutdown(grace=5)
        return m, job, pid, child
    m, job, pid, child = run(go())
    assert wait_gone(pid) and wait_gone(child)
    m2 = make_manager(tmp_path)  # the lock was released and the record is final
    j = m2.store.get(job.id)
    assert j.status == "failed" and j.error_code == "worker_shutdown"
    assert not (m2.work_root / job.id).exists()
    m2.store.close()


# ----------------------------------------------------------------------------- 11-12 concurrency & queue

@pytest.mark.parametrize("limit", [1, 2])
def test_concurrency_limit_enforced(tmp_path, limit):
    async def go():
        m = make_manager(tmp_path, max_concurrent_jobs=limit, max_queued_jobs=5)
        await m.start()
        state = {"now": 0, "peak": 0}

        async def h(ctx):
            state["now"] += 1
            state["peak"] = max(state["peak"], state["now"])
            await asyncio.sleep(0.3)
            state["now"] -= 1
            write_output(ctx)
        jobs = [m.submit("t", h, client=None, params={}) for _ in range(4)]
        await asyncio.sleep(0.1)
        queued = sum(1 for j in jobs if m.store.get(j.id).status == "queued")
        for j in jobs:
            assert (await wait_status(m, j.id)).status == "succeeded"
        await m.shutdown()
        return state["peak"], queued
    peak, queued = run(go())
    assert peak == limit
    assert queued == 4 - limit


def test_queue_capacity_and_slot_release(tmp_path):
    async def go():
        m = make_manager(tmp_path, max_concurrent_jobs=1, max_queued_jobs=1)
        await m.start()
        gate = asyncio.Event()

        async def h(ctx):
            await gate.wait()
            write_output(ctx)
        a = m.submit("t", h, client=None, params={})
        b = m.submit("t", h, client=None, params={})
        with pytest.raises(Busy) as e:
            m.submit("t", h, client=None, params={})
        assert e.value.status_code == 503 and e.value.details["retry_after"]
        m.cancel(b.id)  # a cancelled job releases its place at once
        c = m.submit("t", h, client=None, params={})
        gate.set()
        for j in (a, c):
            await wait_status(m, j.id)
        assert m.rejected["queue_full"] == 1
        await m.shutdown()
    run(go())


def test_per_client_limit_counts_legacy_downloads(tmp_path):
    async def go():
        m = make_manager(tmp_path)
        m.settings = replace(m.settings, max_active_jobs_per_client=1)
        await m.start()
        work = m.prepare_dir()
        async with m.inline_job("9.9.9.9", work):
            with pytest.raises(RateLimited):
                m.admit("9.9.9.9")
            m.admit("8.8.8.8")  # another client is fine
        m.admit("9.9.9.9")
        m.release_dir(work)
        await m.shutdown()
    run(go())


# ----------------------------------------------------------------------------- 13 memory

def test_memory_soft_threshold_refuses_new_jobs(client, monkeypatch, fake, video_mp4):
    fake(source=video_mp4)
    mgr = client.app_ref.state.jobs
    monkeypatch.setattr(resources, "pid_rss_bytes", lambda pid="self": 7000 * 1024 * 1024)  # ~85% of 8 GB
    r = client.post("/api/v1/media/download", json={"url": URL})
    assert r.status_code == 503
    body = r.json()
    assert body["error"]["code"] == "memory_pressure" and r.headers.get("Retry-After")
    assert mgr.rejected["memory"] >= 1
    ready = client.get("/ready").json()
    assert ready["details"]["memory"]["level"] == "high" and ready["details"]["accepting_jobs"] is False


def test_memory_hard_threshold_stops_running_job(client, monkeypatch, fake, video_mp4):
    fake(source=video_mp4, delay=0.3, steps=30)
    mgr = client.app_ref.state.jobs
    jid = client.post("/api/v1/media/download", json={"url": URL}).json()["data"]["job_id"]
    end = time.time() + 5
    while mgr.store.get(jid).status != "running" and time.time() < end:
        time.sleep(0.05)
    monkeypatch.setattr(resources, "pid_rss_bytes", lambda pid="self": 8000 * 1024 * 1024)
    # run the check on the app's loop, as the resource loop does
    victim = client.portal.call(_async_check, mgr)
    assert victim == jid
    done = wait_job(client, jid)
    assert done["status"] == "failed" and done["error"]["code"] == "memory_pressure"
    assert mgr.resource_failures["memory"] >= 1
    assert client.get("/ready").status_code == 503  # memory_ok false while above the hard limit


async def _async_check(mgr):
    return mgr.resource_check_once()


def test_memory_snapshot_reads_real_values():
    snap = resources.memory_snapshot(configured_limit_mb=512, soft_percent=75, hard_percent=90)
    assert snap.process_bytes > 10 * 1024 * 1024
    assert snap.limit_bytes == 512 * 1024 * 1024 and snap.soft_bytes < snap.hard_bytes
    d = snap.to_dict()
    assert {"process_mb", "used_mb", "limit_mb", "level"} <= set(d)


# ----------------------------------------------------------------------------- 14-16 limits

def _yt_adapter():
    from mtrends.platforms.base import SupportStatus
    from mtrends.platforms.ytdlp_adapter import YtDlpAdapter
    return YtDlpAdapter(id="t", name="T", domains=("t.example",), status=SupportStatus.EXPERIMENTAL, extractors=("youtube",))


class _FakeYDL:
    info: dict = {}
    downloaded = False

    def __init__(self, opts):
        self.opts = opts

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def extract_info(self, url, download=False):
        return dict(self.info)

    def process_ie_result(self, info, download=True):
        type(self).downloaded = True
        raise AssertionError("must not download")


def _run_sync_download(monkeypatch, tmp_path, info):
    import mtrends.platforms.ytdlp_adapter as ya
    from mtrends.platforms.base import DownloadRequest
    _FakeYDL.info, _FakeYDL.downloaded = info, False
    monkeypatch.setattr(ya.yt_dlp, "YoutubeDL", _FakeYDL)
    loop = asyncio.new_event_loop()
    try:
        return _yt_adapter()._download_sync(DownloadRequest(url="https://t.example/v"), tmp_path, loop,
                                            lambda *a: None, threading.Event())
    finally:
        loop.close()


def test_oversized_media_rejected_before_download(monkeypatch, tmp_path):
    big = get_settings().max_download_bytes + 1
    info = {"extractor_key": "Youtube", "duration": 60,
            "formats": [{"format_id": "1", "filesize": big}, {"format_id": "2", "filesize": big * 2}]}
    with pytest.raises(TooLarge):
        _run_sync_download(monkeypatch, tmp_path, info)
    assert _FakeYDL.downloaded is False
    # unknown sizes are not guessed: the download proceeds (and the byte counter guards it)
    info["formats"].append({"format_id": "3"})
    with pytest.raises(AssertionError, match="must not download"):
        _run_sync_download(monkeypatch, tmp_path, info)


def test_download_byte_counter_aborts(monkeypatch, tmp_path):
    """The progress hook stops a download whose received bytes cross MAX_DOWNLOAD_MB."""
    import mtrends.platforms.ytdlp_adapter as ya
    from mtrends.platforms.base import DownloadRequest

    class Streaming(_FakeYDL):
        def process_ie_result(self, info, download=True):
            for hook in self.opts["progress_hooks"]:
                hook({"status": "downloading", "filename": "media.mp4", "downloaded_bytes": get_settings().max_download_bytes + 1})
    Streaming.info = {"extractor_key": "Youtube", "duration": 10, "formats": [{"format_id": "1"}]}
    monkeypatch.setattr(ya.yt_dlp, "YoutubeDL", Streaming)
    loop = asyncio.new_event_loop()
    try:
        with pytest.raises(TooLarge):
            _yt_adapter()._download_sync(DownloadRequest(url="https://t.example/v"), tmp_path, loop, lambda *a: None, threading.Event())
    finally:
        loop.close()


def test_duration_limit_enforced_before_download(monkeypatch, tmp_path):
    info = {"extractor_key": "Youtube", "duration": get_settings().max_media_duration_seconds + 1, "formats": [{"format_id": "1"}]}
    with pytest.raises(TooLarge) as e:
        _run_sync_download(monkeypatch, tmp_path, info)
    assert e.value.code == "too_long" and _FakeYDL.downloaded is False


def test_upload_size_limit(client, video_long):
    r = client.post("/api/v1/tools/convert", data={"format": "webm"},
                    files={"file": ("big.mp4", b"\x00" * (21 * 1024 * 1024), "video/mp4")})
    assert r.status_code == 413


def test_disk_guard_refuses_and_fails_safely(client, monkeypatch, fake, video_mp4, tmp_path):
    fake(source=video_mp4)
    mgr = client.app_ref.state.jobs
    monkeypatch.setattr(resources, "disk_free_bytes", lambda p: 10 * 1024 * 1024)
    r = client.post("/api/v1/media/download", json={"url": URL})
    assert r.status_code == 503 and r.json()["error"]["code"] == "insufficient_disk"
    monkeypatch.undo()

    async def go():
        m = make_manager(tmp_path)
        await m.start()

        async def h(ctx):
            (ctx.work_dir / "media.mp4.part").write_bytes(b"x")
            raise OSError(28, "No space left on device")
        job = m.submit("t", h, client=None, params={})
        done = await wait_status(m, job.id)
        assert done.error_code == "insufficient_disk"
        assert not (m.work_root / job.id).exists()
        await m.shutdown()
    run(go())


def test_ffmpeg_errors_are_sanitized():
    from mtrends.media.ffmpeg import classify_ffmpeg_failure
    e = classify_ffmpeg_failure(1, "/data/work/abc/input_0.mp4: No space left on device")
    assert e.code == "insufficient_disk" and "/data" not in e.message
    assert classify_ffmpeg_failure(1, "moov atom not found").code == "invalid_file"
    assert classify_ffmpeg_failure(-9, "").code == "processing_killed"
    assert classify_ffmpeg_failure(1, "something odd").code == "processing_failed"


# ----------------------------------------------------------------------------- 17-18 links & streaming

def test_expired_download_link_is_clear(client, fake, video_mp4, monkeypatch):
    fake(source=video_mp4)
    done = wait_job(client, client.post("/api/v1/media/download", json={"url": URL}).json()["data"]["job_id"])
    url = done["outputs"][0]["download_url"]
    from mtrends.security import signing
    real = time.time
    monkeypatch.setattr(signing.time, "time", lambda: real() + 10 * 3600)  # token past its expiry
    r = client.get(url)
    assert r.status_code == 404 and r.json()["error"]["code"] == "link_expired"
    monkeypatch.undo()
    client.app_ref.state.jobs.store.update(done["job_id"], expires_at=time.time() - 1)  # job itself expired
    r = client.get(url)
    assert r.status_code == 404 and r.json()["error"]["code"] == "link_expired"
    bad = url.replace("token=", "token=1")
    assert client.get(bad).json()["error"]["code"] in ("not_found", "link_expired")


def test_no_deletion_while_streaming(client, fake, video_mp4):
    fake(source=video_mp4)
    done = wait_job(client, client.post("/api/v1/media/download", json={"url": URL}).json()["data"]["job_id"])
    mgr = client.app_ref.state.jobs
    jid = done["job_id"]
    assert client.get(done["outputs"][0]["download_url"]).content == video_mp4.read_bytes()
    assert not mgr.is_streaming(jid)  # the response released its hold when it finished
    mgr.stream_opened(jid)  # a client is mid-download
    mgr.store.update(jid, expires_at=time.time() - 1)
    assert mgr.cleanup_once() == 0
    assert (mgr.settings.storage_dir / jid / "media.mp4").exists()
    mgr.stream_closed(jid)
    assert mgr.cleanup_once() == 1
    assert not (mgr.settings.storage_dir / jid).exists()


def test_lifecycle_response_releases_on_disconnect():
    from starlette.responses import Response

    from mtrends.api.streaming import LifecycleResponse
    closed = []
    resp = LifecycleResponse(Response(b"x" * 10), lambda: closed.append(1))

    async def send(msg):
        raise OSError("client went away")

    async def receive():
        return {"type": "http.disconnect"}
    with pytest.raises(OSError):
        run(resp({"type": "http", "method": "GET", "headers": []}, receive, send))
    assert closed == [1]
    resp.close()
    assert closed == [1]  # idempotent


def test_legacy_download_releases_its_work_dir(client, fake, video_mp4):
    fake(source=video_mp4)
    mgr = client.app_ref.state.jobs
    r = client.get("/download", params={"url": URL})
    assert r.status_code == 200 and r.content == video_mp4.read_bytes()
    assert not mgr._reserved and not mgr._inline
    assert [p for p in mgr.work_root.iterdir()] == []


# ----------------------------------------------------------------------------- 19 SQLite across restarts

def test_sqlite_state_after_restart(tmp_path):
    async def first():
        m = make_manager(tmp_path)
        await m.start()
        job = m.submit("t", _write_async, client=None, params={})
        await wait_status(m, job.id)
        now = time.time()
        m.store.create(Job(id="f" * 32, kind="t", status="running", created_at=now, expires_at=now + 600))
        await m.shutdown()
        return job.id

    async def second(jid):
        m = make_manager(tmp_path)
        await m.start()
        ok = m.get(jid)
        assert ok.status == "succeeded" and (m.settings.storage_dir / jid / "out.bin").exists()
        assert m.get("f" * 32).status == "failed"
        await m.shutdown()
    jid = run(first())
    run(second(jid))


def test_fresh_data_dir_after_restart_forgets_jobs(tmp_path):
    """What Render Free does on every restart: a new, empty filesystem. Old job ids return 404."""
    from mtrends.errors import NotFound

    async def go(d):
        m = make_manager(d)
        await m.start()
        job = m.submit("t", _write_async, client=None, params={})
        await wait_status(m, job.id)
        await m.shutdown()
        return job.id
    jid = run(go(tmp_path / "boot1"))

    async def after():
        m = make_manager(tmp_path / "boot2")
        await m.start()
        with pytest.raises(NotFound):
            m.get(jid)
        await m.shutdown()
    run(after())


# ----------------------------------------------------------------------------- API, health and deploy files

def test_phase_reported_and_health_endpoints(client, fake, video_mp4):
    fake(source=video_mp4)
    done = wait_job(client, client.post("/api/v1/media/download", json={"url": URL}).json()["data"]["job_id"])
    assert done["status"] == "succeeded" and done["phase"] == "completed"
    assert phase_of("running", "downloading part 2") == "downloading"
    assert phase_of("running", "fetching media information") == "analyzing"
    assert phase_of("running", "compressing") == "processing"
    h = client.get("/health").json()
    assert h["status"] == "ok" and h["accepting_jobs"] is True
    r = client.get("/ready")
    body = r.json()
    assert r.status_code == 200, body
    assert body["checks"]["memory_ok"] and body["checks"]["job_manager"]
    assert body["details"]["memory"]["limit_mb"] == 8192
    assert "rejected" in body["details"]["jobs"] and "media_processes" in body["details"]["jobs"]


def test_conservative_defaults(monkeypatch):
    from mtrends.config import load_settings
    for k in ("MAX_CONCURRENT_JOBS", "MAX_QUEUED_JOBS", "MAX_ACTIVE_JOBS_PER_CLIENT", "MAX_DOWNLOAD_MB", "MAX_UPLOAD_MB",
              "MAX_MEDIA_DURATION_SECONDS", "JOB_TIMEOUT_SECONDS", "JOB_TTL_SECONDS", "FFMPEG_THREADS", "MAX_STREAMS",
              "MEMORY_LIMIT_MB", "MIN_FREE_DISK_MB"):
        monkeypatch.delenv(k, raising=False)
    s = load_settings()
    assert (s.max_concurrent_jobs, s.max_queued_jobs, s.max_active_jobs_per_client) == (1, 5, 1)
    assert s.max_download_bytes == 100 * 1048576 and s.max_upload_bytes == 25 * 1048576
    assert (s.max_media_duration_seconds, s.job_timeout_seconds, s.job_ttl_seconds) == (1800, 300, 900)
    assert (s.ffmpeg_threads, s.max_streams) == (1, 8)


def _env_file(path: Path) -> dict:
    out = {}
    for line in path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            out[k] = v
    return out


def test_render_blueprint_and_env_example():
    import yaml  # PyYAML ships with the dev requirements (moto)
    bp = yaml.safe_load((ROOT / "render.yaml").read_text())
    svc = bp["services"][0]
    assert svc["runtime"] == "docker" and svc["plan"] == "free" and svc["healthCheckPath"] == "/health"
    assert "disk" not in svc  # Render Free has no persistent disks
    env = {e["key"]: e for e in svc["envVars"]}
    assert env["SIGNING_SECRET"].get("generateValue") is True and "value" not in env["SIGNING_SECRET"]
    assert env["PUBLIC_BASE_URL"]["value"] == "https://api.mtrends.online"
    assert env["MAX_CONCURRENT_JOBS"]["value"] == "1"
    example = _env_file(ROOT / ".env.example")
    assert example["PUBLIC_BASE_URL"] == "https://api.mtrends.online"
    assert example["SIGNING_SECRET"] == ""  # never a real secret in the repo
    for k, v in {"MAX_CONCURRENT_JOBS": "1", "MAX_QUEUED_JOBS": "5", "MAX_ACTIVE_JOBS_PER_CLIENT": "1", "MAX_DOWNLOAD_MB": "100",
                 "MAX_UPLOAD_MB": "25", "MAX_MEDIA_DURATION_SECONDS": "1800", "JOB_TIMEOUT_SECONDS": "300",
                 "JOB_TTL_SECONDS": "900", "FFMPEG_THREADS": "1", "MAX_STREAMS": "8"}.items():
        assert example[k] == v, k
        assert env[k]["value"] == v, k
    for k in ("CORS_ORIGINS", "TRUST_PROXY_HEADERS", "TRUSTED_PROXY_HOPS", "MEMORY_LIMIT_MB", "DATA_DIR", "APP_ENV"):
        assert k in example and k in env, k


def test_dockerfile_binds_render_port_with_one_worker():
    df = (ROOT / "Dockerfile").read_text()
    cmd = [l for l in df.splitlines() if l.startswith("CMD")][0]
    assert "--host 0.0.0.0" in cmd and "${PORT}" in cmd and "--workers 1" in cmd
    assert "MALLOC_ARENA_MAX" in df


def test_decoder_threads_are_capped_per_input():
    from mtrends.media.ffmpeg import INPUT_GUARD, guard_inputs, limit_decoder_threads
    args = guard_inputs(limit_decoder_threads(["-y", "-i", "a.mp4", "-threads", "2", "-i", "b.mp4", "-threads", "1", "o.mp4"], 1))
    first = args.index("-i")
    assert args[first - len(INPUT_GUARD) - 2:first - len(INPUT_GUARD)] == ["-threads", "1"]
    second = args.index("-i", first + 1)
    assert args[second - len(INPUT_GUARD) - 2:second - len(INPUT_GUARD)] == ["-threads", "2"]  # caller's choice kept
    assert args.count("-threads") == 3
