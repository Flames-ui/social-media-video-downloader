"""Tests for the launch-hardening fixes (see CHANGELOG 2.1.0)."""
from __future__ import annotations

import asyncio
import http.server
import os
import socketserver
import subprocess
import threading
import time
import urllib.request

import pytest

from conftest import needs_ffmpeg, wait_job


# ---------------------------------------------------------------- client IP / proxy trust

class _Req:
    def __init__(self, peer, headers):
        from starlette.datastructures import Headers
        self.client = type("C", (), {"host": peer})()
        self.headers = Headers(headers)


def _ip(monkeypatch, trust, hops, peer, headers):
    from mtrends import config
    from mtrends.security import ratelimit
    s = config.get_settings()
    monkeypatch.setattr(ratelimit, "get_settings", lambda: config.Settings(
        **{**s.__dict__, "trust_proxy_headers": trust, "trusted_proxy_hops": hops}))
    return ratelimit.client_ip(_Req(peer, headers))


def test_forwarded_for_ignored_without_trust(monkeypatch):
    assert _ip(monkeypatch, False, 1, "10.0.0.5", {"x-forwarded-for": "1.2.3.4"}) == "10.0.0.5"


def test_forwarded_for_uses_rightmost_hop(monkeypatch):
    # client forged "6.6.6.6"; the proxy appended the real address 203.0.113.9
    assert _ip(monkeypatch, True, 1, "10.0.0.5", {"x-forwarded-for": "6.6.6.6, 203.0.113.9"}) == "203.0.113.9"
    # two trusted proxies (CDN + load balancer)
    assert _ip(monkeypatch, True, 2, "10.0.0.5", {"x-forwarded-for": "6.6.6.6, 203.0.113.9, 198.51.100.1"}) == "203.0.113.9"


def test_forwarded_for_garbage_falls_back_to_peer(monkeypatch):
    assert _ip(monkeypatch, True, 1, "10.0.0.5", {"x-forwarded-for": "not-an-ip"}) == "10.0.0.5"


def test_spoofed_header_cannot_dodge_rate_limit(monkeypatch, client):
    from mtrends import config
    from mtrends.security import ratelimit
    s = config.get_settings()
    fake = config.Settings(**{**s.__dict__, "trust_proxy_headers": True, "rate_limit_per_minute": 3})
    monkeypatch.setattr(ratelimit, "get_settings", lambda: fake)
    codes = [client.get("/api/v1/platforms", headers={"x-forwarded-for": f"9.9.9.{i}, 203.0.113.7"}).status_code
             for i in range(5)]
    assert codes[:3] == [200, 200, 200] and codes[3] == 429


# ---------------------------------------------------------------- production config

def test_production_requires_signing_secret(monkeypatch):
    from mtrends import config
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.delenv("SIGNING_SECRET", raising=False)
    with pytest.raises(RuntimeError, match="SIGNING_SECRET is required"):
        config.load_settings()
    monkeypatch.setenv("SIGNING_SECRET", "short")
    with pytest.raises(RuntimeError, match="at least"):
        config.load_settings()
    monkeypatch.setenv("SIGNING_SECRET", "x" * 48)
    monkeypatch.setenv("CORS_ORIGINS", "*")
    with pytest.raises(RuntimeError, match="CORS"):
        config.load_settings()
    monkeypatch.setenv("CORS_ORIGINS", "https://mtrends.online")
    assert config.load_settings().is_production


def test_bad_app_env_rejected(monkeypatch):
    from mtrends import config
    monkeypatch.setenv("APP_ENV", "prod")
    with pytest.raises(RuntimeError, match="APP_ENV"):
        config.load_settings()


# ---------------------------------------------------------------- upload size (chunked)

def test_chunked_upload_without_content_length_is_capped(client):
    cap = 20 * 1024 * 1024  # conftest MAX_UPLOAD_MB=20

    def gen():
        chunk = b"\0" * (1024 * 1024)
        yield b'--b\r\nContent-Disposition: form-data; name="file"; filename="a.mp4"\r\n\r\n'
        for _ in range(cap // len(chunk) + 3):
            yield chunk
        yield b"\r\n--b--\r\n"

    r = client.post("/api/v1/tools/inspect", content=gen(), headers={"content-type": "multipart/form-data; boundary=b"})
    assert r.status_code == 413 and r.json()["error"]["code"] == "too_large"


def test_413_has_cors_headers(client):
    r = client.post("/api/v1/tools/inspect", content=b"x", headers={
        "content-length": str(10 ** 10), "origin": "https://mtrends.online", "content-type": "multipart/form-data; boundary=b"})
    assert r.status_code == 413
    assert r.headers.get("access-control-allow-origin") == "https://mtrends.online"


# ---------------------------------------------------------------- yt-dlp network guard

@pytest.fixture()
def local_http():
    class H(http.server.SimpleHTTPRequestHandler):
        def log_message(self, *a):
            pass
    srv = socketserver.TCPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv.server_address[1]
    srv.shutdown()


def test_netguard_blocks_private_connects_only_inside_guard(local_http):
    from mtrends.security.netguard import guarded
    assert urllib.request.urlopen(f"http://127.0.0.1:{local_http}/", timeout=5).status == 200
    with guarded():
        with pytest.raises(Exception, match="private or reserved"):
            urllib.request.urlopen(f"http://127.0.0.1:{local_http}/", timeout=5)
    assert urllib.request.urlopen(f"http://127.0.0.1:{local_http}/", timeout=5).status == 200


def test_netguard_blocks_hostname_rebinding_to_loopback(local_http):
    import requests
    from mtrends.security.netguard import guarded
    with guarded():
        with pytest.raises(Exception):
            requests.get(f"http://localhost:{local_http}/", timeout=5)


def test_netguard_is_thread_local(local_http):
    from mtrends.security.netguard import guarded
    result = {}

    def other():
        result["status"] = urllib.request.urlopen(f"http://127.0.0.1:{local_http}/", timeout=5).status
    with guarded():
        t = threading.Thread(target=other)
        t.start()
        t.join()
    assert result["status"] == 200


def test_ytdlp_cannot_reach_private_address(local_http):
    import yt_dlp
    from mtrends.platforms.ytdlp_adapter import _base_opts, classify_error
    from mtrends.security.netguard import guarded
    from mtrends.errors import BlockedURL
    opts = {**_base_opts(), "force_generic_extractor": True}
    with pytest.raises(Exception) as ei:
        with guarded(), yt_dlp.YoutubeDL(opts) as y:
            y.extract_info(f"http://127.0.0.1:{local_http}/x.mp4", download=False)
    assert isinstance(classify_error(ei.value), BlockedURL)


def test_ytdlp_never_delegates_network_download_to_ffmpeg():
    from yt_dlp.downloader.external import FFmpegFD
    from mtrends.platforms import ytdlp_adapter
    assert FFmpegFD.real_download is ytdlp_adapter._refuse_ffmpeg_network_download
    opts = ytdlp_adapter._base_opts()
    assert opts["hls_prefer_native"] is True and opts["external_downloader"] == {"default": "native"}


def test_format_selectors_exclude_ffmpeg_protocols():
    import yt_dlp
    from mtrends.platforms.base import DownloadRequest, SupportStatus
    from mtrends.platforms.ytdlp_adapter import YtDlpAdapter
    a = YtDlpAdapter(id="t", name="t", domains=(), status=SupportStatus.TESTED, extractors=())
    with yt_dlp.YoutubeDL({}) as y:
        for req in (DownloadRequest(url="x"), DownloadRequest(url="x", quality="720"),
                    DownloadRequest(url="x", format_id="137+140"), DownloadRequest(url="x", mode="audio")):
            sel = a._format_selector(req)[0]
            assert "rtmp" in sel
            y.build_format_selector(sel)  # must be a valid selector


# ---------------------------------------------------------------- jobs

def test_cancel_queued_job_is_immediate(tmp_path):
    from mtrends import config
    from mtrends.jobs.manager import JobManager
    from mtrends.storage.local import LocalStorage
    s = config.Settings(**{**config.get_settings().__dict__, "data_dir": tmp_path, "max_concurrent_jobs": 1})

    async def scenario():
        m = JobManager(s, storage=LocalStorage(tmp_path / "storage"))
        await m.start()
        gate = asyncio.Event()

        async def slow(ctx):
            await gate.wait()
        a = m.submit("t", slow, client="c", params={}, require_output=False)
        b = m.submit("t", slow, client="c", params={}, require_output=False)
        await asyncio.sleep(0.05)
        assert m.get(b.id).status == "queued"
        assert m.cancel(b.id).status == "cancelled"
        await asyncio.sleep(0.05)
        assert m.get(b.id).status == "cancelled"
        gate.set()
        await asyncio.sleep(0.1)
        assert m.get(a.id).status == "succeeded"
        await m.shutdown()
    asyncio.run(scenario())


def test_heartbeat_keeps_long_silent_job_alive(tmp_path, monkeypatch):
    from mtrends import config
    from mtrends.jobs import manager as jm
    from mtrends.storage.local import LocalStorage
    monkeypatch.setattr(jm, "HEARTBEAT_SECONDS", 0.05)
    s = config.Settings(**{**config.get_settings().__dict__, "data_dir": tmp_path, "stall_timeout_seconds": 30})

    async def scenario():
        m = jm.JobManager(s, storage=LocalStorage(tmp_path / "storage"))
        await m.start()

        async def silent(ctx):
            await asyncio.sleep(0.4)  # no progress reports at all
        j = m.submit("t", silent, client=None, params={}, require_output=False)
        await asyncio.sleep(0.25)
        hb = m.store.get(j.id).heartbeat_at
        assert time.time() - hb < 0.2  # refreshed by the worker, not by the handler
        await asyncio.sleep(0.4)
        assert m.get(j.id).status == "succeeded"
        await m.shutdown()
    asyncio.run(scenario())


def test_expiry_counts_from_completion(tmp_path):
    from mtrends import config
    from mtrends.jobs.manager import JobManager
    from mtrends.storage.local import LocalStorage
    s = config.Settings(**{**config.get_settings().__dict__, "data_dir": tmp_path, "job_ttl_seconds": 100})

    async def scenario():
        m = JobManager(s, storage=LocalStorage(tmp_path / "storage"))
        await m.start()

        async def quick(ctx):
            await asyncio.sleep(0.3)
        j = m.submit("t", quick, client=None, params={}, require_output=False)
        await asyncio.sleep(0.5)
        done = m.get(j.id)
        assert done.status == "succeeded"
        assert abs(done.expires_at - (done.finished_at + 100)) < 0.01
        await m.shutdown()
    asyncio.run(scenario())


def test_running_job_is_never_expired_by_cleanup(tmp_path):
    from mtrends import config
    from mtrends.jobs.manager import JobManager
    from mtrends.storage.local import LocalStorage
    s = config.Settings(**{**config.get_settings().__dict__, "data_dir": tmp_path})

    async def scenario():
        m = JobManager(s, storage=LocalStorage(tmp_path / "storage"))
        await m.start()
        gate = asyncio.Event()

        async def slow(ctx):
            await gate.wait()
        j = m.submit("t", slow, client=None, params={}, require_output=False)
        await asyncio.sleep(0.05)
        m.store.update(j.id, expires_at=time.time() - 10)
        assert m.cleanup_once() == 0
        assert m.get(j.id).status == "running"
        gate.set()
        await asyncio.sleep(0.05)
        await m.shutdown()
    asyncio.run(scenario())


def test_shutdown_marks_unfinished_jobs(tmp_path):
    from mtrends import config
    from mtrends.jobs.manager import JobManager
    from mtrends.storage.local import LocalStorage
    s = config.Settings(**{**config.get_settings().__dict__, "data_dir": tmp_path, "max_concurrent_jobs": 1})

    async def scenario():
        m = JobManager(s, storage=LocalStorage(tmp_path / "storage"))
        await m.start()

        async def forever(ctx):
            while True:
                await ctx.progress(None, "working")
                await asyncio.sleep(0.01)
        a = m.submit("t", forever, client=None, params={}, require_output=False)
        b = m.submit("t", forever, client=None, params={}, require_output=False)
        await asyncio.sleep(0.05)
        await m.shutdown(grace=1)
        m2 = JobManager(s, storage=LocalStorage(tmp_path / "storage"))
        for jid in (a.id, b.id):
            j = m2.store.get(jid)
            assert j.status == "failed" and j.error_code == "worker_shutdown"
        m2.store.close()
    asyncio.run(scenario())


def test_second_process_on_same_data_dir_is_refused(tmp_path):
    from mtrends import config
    from mtrends.jobs.manager import DataDirLocked, JobManager
    from mtrends.storage.local import LocalStorage
    s = config.Settings(**{**config.get_settings().__dict__, "data_dir": tmp_path})
    code = (
        "import fcntl,os,sys,time;fd=os.open(sys.argv[1],os.O_RDWR|os.O_CREAT);"
        "fcntl.flock(fd,fcntl.LOCK_EX);print('locked',flush=True);time.sleep(30)")
    holder = subprocess.Popen(["python3", "-c", code, str(tmp_path / ".mtrends.lock")], stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "locked"

        async def scenario():
            m = JobManager(s, storage=LocalStorage(tmp_path / "storage"))
            with pytest.raises(DataDirLocked):
                await m.start()
            m.store.close()
        asyncio.run(scenario())
    finally:
        holder.kill()


def test_job_ids_are_128_bit():
    from mtrends.jobs.manager import JobManager
    assert len(JobManager.new_job_id()) == 32


# ---------------------------------------------------------------- links & media limits

def test_download_urls_are_absolute(client, video_mp4):
    with open(video_mp4, "rb") as fh:
        r = client.post("/api/v1/tools/thumbnail", files={"file": ("a.mp4", fh)})
    done = wait_job(client, r.json()["data"]["job_id"])
    assert done["outputs"][0]["download_url"].startswith("http://testserver/api/v1/jobs/")
    assert done["status_url"].startswith("http://testserver/")


@needs_ffmpeg
def test_too_many_streams_rejected(client, tmp_path):
    p = tmp_path / "many.mkv"
    args = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y"]
    for _ in range(18):
        args += ["-f", "lavfi", "-t", "1", "-i", "sine=frequency=300"]
    for i in range(18):
        args += ["-map", f"{i}:a"]
    subprocess.run([*args, "-c:a", "flac", str(p)], check=True)
    with open(p, "rb") as fh:
        r = client.post("/api/v1/tools/inspect", files={"file": ("many.mkv", fh)})
    assert r.status_code == 415 and "streams" in r.json()["error"]["message"]


@needs_ffmpeg
def test_huge_image_dimensions_rejected(client, tmp_path):
    p = tmp_path / "huge.png"
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                    "color=c=black:s=8000x7000", "-frames:v", "1", str(p)], check=True)
    with open(p, "rb") as fh:
        r = client.post("/api/v1/tools/inspect", files={"file": ("huge.png", fh)})
    assert r.status_code == 415 and "too large" in r.json()["error"]["message"]


@needs_ffmpeg
def test_rotate_webm_with_vorbis_audio(client, tmp_path):
    from conftest import ffprobe_json
    p = tmp_path / "v.webm"
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "testsrc=size=320x240:rate=15:duration=2",
                    "-f", "lavfi", "-i", "sine=duration=2", "-c:v", "libvpx-vp9", "-deadline", "realtime", "-cpu-used", "8",
                    "-c:a", "libvorbis", "-shortest", str(p)], check=True)
    for tool, data in (("rotate", {"degrees": "90"}), ("resize", {"width": "160"}), ("crop", {"x": "0", "y": "0", "width": "160", "height": "120"})):
        with open(p, "rb") as fh:
            r = client.post(f"/api/v1/tools/{tool}", files={"file": ("v.webm", fh)}, data=data)
        done = wait_job(client, r.json()["data"]["job_id"])
        assert done["status"] == "succeeded", (tool, done)
        got = client.get(done["outputs"][0]["download_url"])
        out = tmp_path / f"{tool}.mp4"
        out.write_bytes(got.content)
        streams = {s["codec_type"]: s for s in ffprobe_json(out)["streams"]}
        assert streams["audio"]["codec_name"] == "aac"


@needs_ffmpeg
def test_image_compression_quality(client, image_png, tmp_path):
    sizes = {}
    for q in (10, 95):
        with open(image_png, "rb") as fh:
            r = client.post("/api/v1/tools/image", files={"file": ("i.png", fh)}, data={"format": "jpg", "quality": str(q)})
        done = wait_job(client, r.json()["data"]["job_id"])
        assert done["status"] == "succeeded"
        sizes[q] = done["outputs"][0]["size_bytes"]
    assert sizes[10] < sizes[95]


def test_tool_catalogue_is_structured(client):
    tools = client.get("/api/v1/tools").json()["data"]["tools"]
    ids = {t["id"] for t in tools}
    for need in ("video-downloader", "video-compressor", "audio-normalizer", "image-converter", "media-inspector", "gif-maker"):
        assert need in ids
    for t in tools:
        assert {"name", "category", "method", "path", "async_job", "options"} <= set(t)


def test_ffmpeg_output_size_is_capped():
    """RLIMIT_FSIZE applied to media subprocesses stops runaway outputs."""
    from mtrends.media.ffmpeg import _limits
    r = subprocess.run(["python3", "-c", "open('/dev/null','wb'); import sys; f=open(sys.argv[1],'wb'); f.write(b'x'*5_000_000)",
                        os.path.join("/tmp", f"fsz-{os.getpid()}")], preexec_fn=_limits(1_000_000, 30), capture_output=True)
    assert r.returncode != 0
