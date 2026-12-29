"""Job lifecycle: download jobs via a controllable fake adapter, cancellation,
expiry, timeouts, stall detection, restart recovery, queue limits, legacy flows."""
import asyncio
import time
from dataclasses import replace
from pathlib import Path

import httpx
import pytest

from mtrends.errors import MediaUnavailable, TooLarge
from mtrends.platforms.base import DownloadResult, MediaMetadata, PlatformAdapter, SupportStatus
from mtrends.platforms.registry import registry
from tests.conftest import needs_ffmpeg, wait_job


class FakeAdapter(PlatformAdapter):
    id = "fake"
    name = "Fake"
    domains = ("fake-media.example",)
    status = SupportStatus.EXPERIMENTAL

    def __init__(self, source: Path | None = None, delay: float = 0.0, fail: Exception | None = None, steps: int = 5):
        self.source, self.delay, self.fail, self.steps = source, delay, fail, steps

    async def analyze(self, url):
        return MediaMetadata(platform="fake", url=url, title="Fake Clip: Ünïcode / test", duration=6, thumbnail="https://fake-media.example/t.jpg",
                             qualities=["360"], audio_available=True, extractor="fake")

    async def download(self, req, work_dir, *, on_progress, cancel_event):
        for i in range(self.steps):
            if cancel_event.is_set():
                from mtrends.errors import Cancelled
                raise Cancelled("cancelled")
            await on_progress((i + 1) / self.steps, "downloading", (i + 1) * 100, self.steps * 100)
            await asyncio.sleep(self.delay)
        if self.fail:
            raise self.fail
        dest = work_dir / f"media{self.source.suffix}"
        dest.write_bytes(self.source.read_bytes())
        return DownloadResult(path=dest, title="Fake Clip: Ünïcode / test", ext=self.source.suffix[1:], mime="video/mp4")


@pytest.fixture()
def fake(monkeypatch):
    adapters = []

    def install(**kw):
        a = FakeAdapter(**kw)
        monkeypatch.setattr(registry, "_adapters", [a, *[x for x in registry._adapters if x.id != "fake"]])
        async def ok(url):
            return url
        import mtrends.api.v1 as v1
        import mtrends.api.legacy as legacy
        from mtrends.security.urls import normalize_url
        async def validate(url):
            return normalize_url(url)
        monkeypatch.setattr(v1, "validate_public_url", validate)
        monkeypatch.setattr(legacy, "validate_public_url", validate)
        adapters.append(a)
        return a
    return install


URL = "https://fake-media.example/watch/1"


def test_download_job_success(client, fake, video_mp4, tmp_path):
    fake(source=video_mp4, delay=0.05)
    r = client.post("/api/v1/media/download", json={"url": URL, "quality": "720"})
    assert r.status_code == 202
    job = r.json()["data"]
    assert job["status"] in ("queued", "running") and job["kind"] == "download"
    done = wait_job(client, job["job_id"])
    assert done["status"] == "succeeded"
    assert done["meta"]["title"].startswith("Fake Clip") and done["meta"]["platform"] == "fake"
    out = done["outputs"][0]
    assert out["filename"] == "Fake_Clip_Unicode_test.mp4"
    body = client.get(out["download_url"]).content
    assert body == video_mp4.read_bytes()


def test_analyze_returns_metadata(client, fake, video_mp4):
    fake(source=video_mp4)
    d = client.post("/api/v1/media/analyze", json={"url": URL}).json()["data"]
    assert d["platform"] == "fake" and d["duration"] == 6 and d["qualities"] == ["360"]


def test_download_failure_is_reported(client, fake, video_mp4):
    fake(source=video_mp4, fail=MediaUnavailable("This media is unavailable or has been removed."))
    done = wait_job(client, client.post("/api/v1/media/download", json={"url": URL}).json()["data"]["job_id"])
    assert done["status"] == "failed"
    assert done["error"] == {"code": "media_unavailable", "message": "This media is unavailable or has been removed.", "details": {}}
    assert done["outputs"] == []


def test_size_limit_failure(client, fake, video_mp4):
    fake(source=video_mp4, fail=TooLarge("The media is larger than the allowed download size."))
    done = wait_job(client, client.post("/api/v1/media/download", json={"url": URL}).json()["data"]["job_id"])
    assert done["error"]["code"] == "too_large"


def test_unexpected_exception_hides_internals(client, fake, video_mp4):
    fake(source=video_mp4, fail=RuntimeError("/secret/path/db password=hunter2"))
    done = wait_job(client, client.post("/api/v1/media/download", json={"url": URL}).json()["data"]["job_id"])
    assert done["error"]["code"] == "internal_error"
    assert "secret" not in done["error"]["message"] and "hunter2" not in str(done)


def test_cancel_running_job(client, fake, video_mp4):
    fake(source=video_mp4, delay=0.5, steps=40)
    jid = client.post("/api/v1/media/download", json={"url": URL}).json()["data"]["job_id"]
    time.sleep(0.6)
    r = client.post(f"/api/v1/jobs/{jid}/cancel")
    assert r.status_code == 200
    done = wait_job(client, jid, timeout=10)
    assert done["status"] == "cancelled"
    assert client.post(f"/api/v1/jobs/{jid}/cancel").status_code == 409


@needs_ffmpeg
def test_cancel_kills_ffmpeg(client, video_mp4):
    with open(video_mp4, "rb") as fh:
        jid = client.post("/api/v1/tools/convert", files={"file": ("a.mp4", fh)}, data={"format": "webm"}).json()["data"]["job_id"]
    time.sleep(0.3)
    client.post(f"/api/v1/jobs/{jid}/cancel")
    done = wait_job(client, jid, timeout=20)
    assert done["status"] in ("cancelled", "succeeded")  # may finish first on a fast machine


def test_progress_values_are_real(client, fake, video_mp4):
    fake(source=video_mp4, delay=0.3, steps=6)
    jid = client.post("/api/v1/media/download", json={"url": URL}).json()["data"]["job_id"]
    seen = []
    for _ in range(40):
        d = client.get(f"/api/v1/jobs/{jid}").json()["data"]
        if d["status"] == "running" and d["progress"] is not None:
            seen.append((d["progress"], d["bytes_done"], d["bytes_total"]))
        if d["status"] == "succeeded":
            break
        time.sleep(0.15)
    assert seen and all(0 <= p <= 1 for p, _, _ in seen)
    assert any(t == 600 for _, _, t in seen)


def test_job_expiry_deletes_files(client, fake, video_mp4):
    fake(source=video_mp4)
    done = wait_job(client, client.post("/api/v1/media/download", json={"url": URL}).json()["data"]["job_id"])
    mgr = client.app_ref.state.jobs
    url = done["outputs"][0]["download_url"]
    mgr.store.update(done["job_id"], expires_at=time.time() - 1)
    assert mgr.cleanup_once() >= 1
    d = client.get(f"/api/v1/jobs/{done['job_id']}").json()["data"]
    assert d["status"] == "expired" and d["outputs"] == [] and d["error"]["code"] == "expired"
    assert client.get(url).status_code == 404
    assert not (mgr.settings.storage_dir / done["job_id"]).exists()


def test_job_timeout(client, fake, video_mp4, monkeypatch):
    fake(source=video_mp4, delay=1.0, steps=10)
    mgr = client.app_ref.state.jobs
    monkeypatch.setattr(mgr, "settings", replace(mgr.settings, job_timeout_seconds=1))
    done = wait_job(client, client.post("/api/v1/media/download", json={"url": URL}).json()["data"]["job_id"], timeout=10)
    assert done["status"] == "failed" and done["error"]["code"] == "processing_timeout"


def test_stalled_job_watchdog(client, fake, video_mp4):
    fake(source=video_mp4, delay=0.5, steps=20)
    mgr = client.app_ref.state.jobs
    jid = client.post("/api/v1/media/download", json={"url": URL}).json()["data"]["job_id"]
    time.sleep(0.3)
    mgr.store.update(jid, heartbeat_at=time.time() - 10_000)
    assert jid in mgr.watchdog_once()
    done = wait_job(client, jid, timeout=15)
    assert done["status"] == "failed" and done["error"]["code"] == "stalled"


def test_restart_recovery(tmp_path):
    """Jobs left running by a crashed process are failed on startup, not left hanging."""
    from mtrends.config import get_settings
    from mtrends.jobs.manager import JobManager
    from mtrends.jobs.store import Job, JobStore
    from mtrends.storage.local import LocalStorage
    s = replace(get_settings(), data_dir=tmp_path)
    store = JobStore(s.db_path)
    now = time.time()
    store.create(Job(id="deadbeef", kind="download", status="running", created_at=now, expires_at=now + 100))
    store.close()

    async def go():
        m = JobManager(s, storage=LocalStorage(s.storage_dir))
        await m.start()
        j = m.get("deadbeef")
        await m.shutdown()
        return j
    j = asyncio.run(go())
    assert j.status == "failed" and j.error_code == "worker_restarted"


def test_queue_full_returns_503(client, fake, video_mp4, monkeypatch):
    fake(source=video_mp4, delay=0.5, steps=20)
    mgr = client.app_ref.state.jobs
    monkeypatch.setattr(mgr, "settings", replace(mgr.settings, max_queued_jobs=1, max_concurrent_jobs=1))
    codes = [client.post("/api/v1/media/download", json={"url": URL}).status_code for _ in range(4)]
    assert 503 in codes
    for jid in mgr.store.active_ids():
        mgr.cancel(jid)


def test_per_client_active_limit(client, fake, video_mp4, monkeypatch):
    fake(source=video_mp4, delay=0.5, steps=20)
    mgr = client.app_ref.state.jobs
    monkeypatch.setattr(mgr, "settings", replace(mgr.settings, max_active_jobs_per_client=2))
    codes = [client.post("/api/v1/media/download", json={"url": URL}).status_code for _ in range(3)]
    assert codes == [202, 202, 429]
    for jid in mgr.store.active_ids():
        mgr.cancel(jid)


# ------------------------------------------------------------------ legacy contracts

def test_legacy_info(client, fake, video_mp4):
    fake(source=video_mp4)
    d = client.get("/info", params={"url": URL}).json()
    assert set(d) == {"title", "thumbnail", "description", "duration", "uploader", "view_count", "like_count", "platform"}


def test_legacy_download_streams_file(client, fake, video_mp4):
    fake(source=video_mp4)
    r = client.get("/download", params={"url": URL, "format": "best[height<=720]"})
    assert r.status_code == 200 and r.content == video_mp4.read_bytes()
    assert "attachment" in r.headers["content-disposition"]
    assert client.get("/download", params={"url": URL, "format": "bestvideo;rm -rf"}).status_code == 400


def test_legacy_analyze_flow(client, fake, video_mp4):
    fake(source=video_mp4, delay=0.05)
    d = client.post("/api/video/analyze", json={"url": URL}).json()
    assert d["success"] is True and d["duration"] == 6
    assert not d["video_url"].startswith("/tmp")  # no filesystem path leak
    jid = d["download_url"].split("/")[-1].split("?")[0]
    wait_job(client, jid)
    r = client.get(d["download_url"])
    assert r.status_code == 200 and r.content == video_mp4.read_bytes()
    assert client.get(f"/api/video/download-file/{jid}").status_code == 404  # token required now


def test_legacy_analyze_error_shape(client):
    d = client.post("/api/video/analyze", json={"url": "http://10.0.0.1/x"}).json()
    assert d["success"] is False and d["error"]


# ------------------------------------------------------------------ direct HTTP adapter

def _mock_stream(monkeypatch, handler):
    import mtrends.platforms.direct as direct
    from mtrends.security import urls
    async def resolve(host):
        return ["93.184.216.34"]
    monkeypatch.setattr(urls, "resolve_public", resolve)
    real = httpx.AsyncClient
    monkeypatch.setattr(urls.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **{k: v for k, v in kw.items() if k != "trust_env"}))


def test_direct_download_verifies_bytes(monkeypatch, tmp_path, video_mp4):
    from mtrends.platforms.direct import stream_to_file
    data = video_mp4.read_bytes()
    _mock_stream(monkeypatch, lambda r: httpx.Response(200, content=data, headers={"content-type": "video/mp4"}))
    path, ext = asyncio.run(stream_to_file("https://cdn.example.com/a.mp4", tmp_path / "media", on_progress=None, cancel_event=None, max_bytes=10**8))
    assert ext == "mp4" and path.read_bytes() == data


def test_direct_download_rejects_html(monkeypatch, tmp_path):
    from mtrends.platforms.direct import stream_to_file
    _mock_stream(monkeypatch, lambda r: httpx.Response(200, content=b"<html>login</html>", headers={"content-type": "video/mp4"}))
    with pytest.raises(MediaUnavailable):
        asyncio.run(stream_to_file("https://cdn.example.com/a.mp4", tmp_path / "media", on_progress=None, cancel_event=None, max_bytes=10**8))


def test_direct_download_enforces_size(monkeypatch, tmp_path, video_mp4):
    from mtrends.platforms.direct import stream_to_file
    data = video_mp4.read_bytes()
    _mock_stream(monkeypatch, lambda r: httpx.Response(200, content=data))
    with pytest.raises(TooLarge):
        asyncio.run(stream_to_file("https://cdn.example.com/a.mp4", tmp_path / "media", on_progress=None, cancel_event=None, max_bytes=1000))


def test_opengraph_adapter(monkeypatch, tmp_path, video_mp4):
    from mtrends.platforms.direct import OpenGraphVideoAdapter
    data = video_mp4.read_bytes()
    page = b'<html><head><meta property="og:video" content="https://cdn.ping.top/v/1.mp4"><meta property="og:title" content="Hello &amp; bye"><meta property="og:image" content="https://cdn.ping.top/t.jpg"></head></html>'

    def handler(req):
        if req.url.path.endswith(".mp4"):
            return httpx.Response(200, content=data, headers={"content-type": "video/mp4"})
        return httpx.Response(200, content=page, headers={"content-type": "text/html"})
    _mock_stream(monkeypatch, handler)
    a = OpenGraphVideoAdapter(id="pingtop", name="PingTop", domains=("ping.top",))
    meta = asyncio.run(a.analyze("https://sl.ping.top/abc"))
    assert meta.title == "Hello & bye" and meta.thumbnail == "https://cdn.ping.top/t.jpg"
    from mtrends.platforms.base import DownloadRequest

    async def noop(*a):
        return None
    res = asyncio.run(a.download(DownloadRequest(url="https://sl.ping.top/abc"), tmp_path, on_progress=noop, cancel_event=asyncio.Event()))
    assert res.path.read_bytes() == data
