"""2.2.0 changes: response envelope request_id, FFmpeg input allowlist, stricter MPEG-TS sniffing,
download output verification, "no output = failure", storage uploads off the event loop and the
structured tool catalogue."""
import asyncio
import subprocess
import threading

import pytest

from mtrends.errors import InvalidFile, ProcessingFailed
from tests.conftest import needs_ffmpeg, wait_job
from tests.test_jobs import URL, fake  # noqa: F401 - fixture re-export


# ---------------------------------------------------------------- envelope

def test_success_envelope_has_request_id(client):
    r = client.get("/api/v1/tools", headers={"X-Request-ID": "abc123"})
    body = r.json()
    assert body["success"] is True and body["request_id"] == "abc123" == r.headers["X-Request-ID"]


def test_error_envelope_has_top_level_request_id(client):
    r = client.get("/api/v1/jobs/" + "0" * 32, headers={"X-Request-ID": "rid42"})
    body = r.json()
    assert r.status_code == 404 and body["success"] is False
    assert body["request_id"] == "rid42" and body["error"]["request_id"] == "rid42"  # 2.1 location kept
    assert set(body["error"]) >= {"code", "message", "details"}


def test_validation_error_envelope(client):
    r = client.post("/api/v1/media/analyze", json={})
    body = r.json()
    assert r.status_code == 422 and body["error"]["code"] == "invalid_request" and body["request_id"]


def test_generated_request_id_when_header_is_unsafe(client):
    r = client.get("/api/v1/tools", headers={"X-Request-ID": "<script>"})
    assert r.json()["request_id"] == r.headers["X-Request-ID"] != "<script>"


# ---------------------------------------------------------------- sniffing / ffmpeg input guard

SDP = (b"G\nv=0\no=- 0 0 IN IP4 127.0.0.1\ns=x\nc=IN IP4 127.0.0.1\nt=0 0\n"
       b"m=video 5004 RTP/AVP 96\na=rtpmap:96 H264/90000\n")


def test_lone_g_byte_is_not_mpegts():
    from mtrends.security.files import sniff_family
    assert sniff_family(SDP) is None
    assert sniff_family(b"GET / HTTP/1.1\r\n" * 40) is None


@needs_ffmpeg
def test_real_mpegts_still_accepted(tmp_path, video_mp4):
    from mtrends.security.files import check_signature
    ts = tmp_path / "x.ts"
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-i", str(video_mp4), "-c", "copy", "-f", "mpegts", str(ts)], check=True)
    assert check_signature(ts) == "video"


@needs_ffmpeg
def test_sdp_upload_is_rejected(client, tmp_path):
    p = tmp_path / "evil.ts"
    p.write_bytes(SDP)
    r = client.post("/api/v1/tools/inspect", files={"file": ("evil.ts", p.read_bytes(), "video/mp2t")})
    assert r.status_code == 415, r.text


@needs_ffmpeg
def test_probe_refuses_network_demuxers_even_with_ts_sync_bytes(tmp_path):
    """Bytes 0/188/376 are 'G' (passes the sniff) and the text is an SDP description."""
    from mtrends.media.ffmpeg import probe
    lines = SDP.replace(b"\n", b"\n" + b" " * 0)
    buf = bytearray(lines.ljust(400, b"\n"))
    buf[188] = buf[376] = 0x47
    p = tmp_path / "evil.ts"
    p.write_bytes(bytes(buf))
    with pytest.raises(InvalidFile):
        asyncio.run(probe(p))


def test_guard_inserted_before_every_input():
    from mtrends.media.ffmpeg import INPUT_GUARD, guard_inputs
    args = guard_inputs(["-y", "-i", "a.mp4", "-i", "b.mp4", "out.mp4"])
    assert args.count("-protocol_whitelist") == 2 and args.count("-format_whitelist") == 2
    i = args.index("-i")
    assert args[i - len(INPUT_GUARD):i] == INPUT_GUARD
    assert "hls" not in INPUT_GUARD[3].split(",") and "concat" not in INPUT_GUARD[3].split(",")


@needs_ffmpeg
def test_hls_playlist_input_is_refused(tmp_path):
    from mtrends.media.ffmpeg import run_ffmpeg
    m3u = tmp_path / "list.m3u8"
    m3u.write_text("#EXTM3U\n#EXT-X-TARGETDURATION:1\n#EXTINF:1,\nfile:///etc/passwd\n#EXT-X-ENDLIST\n")
    with pytest.raises(ProcessingFailed):
        asyncio.run(run_ffmpeg(["-y", "-i", str(m3u), "-f", "null", "-"]))


# ---------------------------------------------------------------- download verification

@needs_ffmpeg
def test_verify_download_modes(tmp_path, video_mp4, video_silent, image_png):
    from mtrends.media.verify import verify_download
    html = tmp_path / "media.mp4"
    html.write_bytes(b"<!doctype html><html>blocked</html>")
    with pytest.raises(ProcessingFailed) as e:
        asyncio.run(verify_download(html, "video"))
    assert e.value.code == "invalid_output"
    assert asyncio.run(verify_download(video_mp4, "video")).has_video
    with pytest.raises(ProcessingFailed):
        asyncio.run(verify_download(video_silent, "audio"))
    assert asyncio.run(verify_download(image_png, "thumbnail")) is None
    with pytest.raises(ProcessingFailed):
        asyncio.run(verify_download(video_mp4, "thumbnail"))
    empty = tmp_path / "e.mp4"
    empty.write_bytes(b"")
    with pytest.raises(ProcessingFailed):
        asyncio.run(verify_download(empty, "video"))


@needs_ffmpeg
def test_download_job_fails_when_platform_returns_html(client, fake, tmp_path):  # noqa: F811
    bogus = tmp_path / "page.mp4"
    bogus.write_bytes(b"<html><body>Please sign in</body></html>" * 50)
    fake(source=bogus)
    r = client.post("/api/v1/media/download", json={"url": URL})
    done = wait_job(client, r.json()["data"]["job_id"])
    assert done["status"] == "failed" and done["error"]["code"] == "invalid_output" and done["outputs"] == []


@needs_ffmpeg
def test_download_output_carries_probed_media_info(client, fake, video_mp4):  # noqa: F811
    fake(source=video_mp4)
    r = client.post("/api/v1/media/download", json={"url": URL})
    done = wait_job(client, r.json()["data"]["job_id"])
    media = done["outputs"][0]["media"]
    assert done["status"] == "succeeded" and media["width"] == 640 and media["height"] == 360 and media["has_audio"]


# ---------------------------------------------------------------- job manager

def _manager(tmp_path, storage=None):
    from mtrends import config
    from mtrends.jobs.manager import JobManager
    from mtrends.storage.local import LocalStorage
    s = config.Settings(**{**config.get_settings().__dict__, "data_dir": tmp_path})
    return JobManager(s, storage=storage or LocalStorage(tmp_path / "storage"))


def test_job_without_output_fails(tmp_path):
    async def scenario():
        m = _manager(tmp_path)
        await m.start()

        async def nothing(ctx):
            return {"x": 1}
        j = m.submit("t", nothing, client=None, params={})
        await asyncio.sleep(0.2)
        done = m.get(j.id)
        assert done.status == "failed" and done.error_code == "invalid_output"
        await m.shutdown()
    asyncio.run(scenario())


def test_empty_output_file_fails(tmp_path):
    async def scenario():
        m = _manager(tmp_path)
        await m.start()

        async def empty(ctx):
            p = ctx.work_dir / "out.mp4"
            p.write_bytes(b"")
            ctx.add_output(p, name="out.mp4", filename="o.mp4", mime="video/mp4", label="x")
        j = m.submit("t", empty, client=None, params={})
        await asyncio.sleep(0.2)
        assert m.get(j.id).status == "failed" and m.get(j.id).error_code == "invalid_output"
        await m.shutdown()
    asyncio.run(scenario())


def test_storage_put_runs_off_the_event_loop(tmp_path):
    from mtrends.storage.local import LocalStorage

    class Recording(LocalStorage):
        threads: list = []

        def put(self, job_id, src, name):
            self.threads.append(threading.get_ident())
            return super().put(job_id, src, name)

    async def scenario():
        st = Recording(tmp_path / "storage")
        m = _manager(tmp_path, st)
        await m.start()
        loop_thread = threading.get_ident()

        async def h(ctx):
            p = ctx.work_dir / "out.bin"
            p.write_bytes(b"data")
            ctx.add_output(p, name="out.bin", filename="o.bin", mime="application/octet-stream", label="x")
        j = m.submit("t", h, client=None, params={})
        for _ in range(50):
            await asyncio.sleep(0.05)
            if m.get(j.id).status != "running" and m.get(j.id).status != "queued":
                break
        done = m.get(j.id)
        assert done.status == "succeeded" and done.outputs[0]["size_bytes"] == 4
        assert st.threads and loop_thread not in st.threads
        assert st.exists(j.id, "out.bin")
        await m.shutdown()
    asyncio.run(scenario())


# ---------------------------------------------------------------- catalogue

def test_tool_fields_match_real_endpoint_parameters(client):
    tools = client.get("/api/v1/tools").json()["data"]["tools"]
    spec = client.get("/openapi.json").json()
    schemas = spec["components"]["schemas"]
    for t in tools:
        assert t["status"] in ("implemented_tested", "implemented_with_limitations", "experimental", "unsupported")
        assert t["fields"], t["id"]
        op = spec["paths"][t["path"]]["post"]
        content = op["requestBody"]["content"]
        ref = next(iter(content.values()))["schema"]["$ref"].rsplit("/", 1)[-1]
        props = set(schemas[ref]["properties"])
        names = {f["name"] for f in t["fields"]}
        assert names <= props, (t["id"], names - props)
        required = set(schemas[ref].get("required", []))
        assert required <= names, (t["id"], required - names)


def test_file_download_route_is_rate_limited(client, monkeypatch):
    from dataclasses import replace

    from mtrends.security import ratelimit
    tight = replace(ratelimit.get_settings(), poll_rate_limit_per_minute=3)
    monkeypatch.setattr(ratelimit, "get_settings", lambda: tight)
    codes = [client.get(f"/api/v1/jobs/{'0' * 32}/download", params={"token": "1.x"}).status_code for _ in range(5)]
    assert codes[:3] == [404, 404, 404] and codes[3:] == [429, 429]


@needs_ffmpeg
def test_media_child_dies_with_its_parent(tmp_path):
    """kill -9 of the API must not leave ffmpeg running (PR_SET_PDEATHSIG)."""
    import os
    import signal
    import sys
    import time
    if not sys.platform.startswith("linux"):
        pytest.skip("Linux only")
    script = tmp_path / "parent.py"
    pidfile = tmp_path / "child.pid"
    script.write_text(f"""
import asyncio, sys
sys.path.insert(0, {str(__import__('pathlib').Path(__file__).resolve().parents[1])!r})
from mtrends.media.ffmpeg import subprocess_limits
async def main():
    p = await asyncio.create_subprocess_exec("sleep", "60", preexec_fn=subprocess_limits(60))
    open({str(pidfile)!r}, "w").write(str(p.pid))
    await asyncio.sleep(60)
asyncio.run(main())
""")
    parent = subprocess.Popen([sys.executable, str(script)], env={**os.environ})
    for _ in range(100):
        if pidfile.exists() and pidfile.read_text():
            break
        time.sleep(0.05)
    child = int(pidfile.read_text())
    os.kill(parent.pid, signal.SIGKILL)
    parent.wait()
    for _ in range(100):
        try:
            os.kill(child, 0)
        except ProcessLookupError:
            return
        time.sleep(0.05)
    os.kill(child, signal.SIGKILL)
    raise AssertionError("child outlived its killed parent")
