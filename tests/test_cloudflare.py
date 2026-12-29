"""2.3.0: Cloudflare Containers support - R2 through the Worker binding (r2http) and gateway-assigned job ids."""
import json
import re

import httpx
import pytest

from mtrends.storage import r2http
from mtrends.storage.r2http import R2HttpStorage
from tests.test_jobs import URL, fake  # noqa: F401 - fixture re-export


class FakeR2Gateway:
    """In-memory implementation of the gateway Worker's R2 protocol (workers/media-api/src/r2gateway.ts)."""

    def __init__(self):
        self.objects: dict[str, bytes] = {}
        self.uploads: dict[str, dict[int, bytes]] = {}
        self.max_body = 0

    def __call__(self, req: httpx.Request) -> httpx.Response:
        path = req.url.path
        body = req.read()
        self.max_body = max(self.max_body, len(body))
        if path == "/_health":
            return httpx.Response(200, json={"ok": True})
        m = re.fullmatch(r"/(o|p|mpu)/(.+?)(/complete)?", path)
        kind, key, complete = m.group(1), m.group(2), m.group(3)
        if kind == "o":
            if req.method == "PUT":
                assert int(req.headers["content-length"]) == len(body)
                self.objects[key] = body
                return httpx.Response(200, json={"ok": True})
            if key not in self.objects:
                return httpx.Response(404)
            if req.method == "HEAD":
                return httpx.Response(200, headers={"content-length": str(len(self.objects[key]))})
            if req.method == "GET":
                return httpx.Response(200, content=self.objects[key])
            if req.method == "DELETE":
                del self.objects[key]
                return httpx.Response(204)
        if kind == "p" and req.method == "DELETE":
            for k in [k for k in self.objects if k.startswith(key)]:
                del self.objects[k]
            return httpx.Response(204)
        if kind == "mpu":
            uid = req.url.params.get("upload_id")
            if req.method == "POST" and not complete:
                self.uploads["u1"] = {}
                return httpx.Response(200, json={"upload_id": "u1"})
            if req.method == "PUT":
                n = int(req.url.params["part"])
                self.uploads[uid][n] = body
                return httpx.Response(200, json={"part_number": n, "etag": f"e{n}"})
            if complete:
                parts = json.loads(body)["parts"]
                stored = self.uploads.pop(uid)
                self.objects[key] = b"".join(stored[p["part_number"]] for p in parts)
                return httpx.Response(200, json={"ok": True})
            if req.method == "DELETE":
                self.uploads.pop(uid, None)
                return httpx.Response(204)
        return httpx.Response(400)


@pytest.fixture()
def r2():
    gw = FakeR2Gateway()
    st = R2HttpStorage(base_url="http://media-r2.internal", client=httpx.Client(transport=httpx.MockTransport(gw)))
    return gw, st


def test_r2http_single_put_roundtrip(r2, tmp_path):
    gw, st = r2
    src = tmp_path / "a.mp4"
    src.write_bytes(b"x" * 1000)
    assert st.put("j" * 32, src, "media.mp4") == 1000
    assert not src.exists()  # local copy removed once stored
    assert "media/" + "j" * 32 + "/media.mp4" in gw.objects
    assert st.exists("j" * 32, "media.mp4") and not st.exists("j" * 32, "other.mp4")
    dest = tmp_path / "back.mp4"
    assert st.fetch_to("j" * 32, "media.mp4", dest) and dest.read_bytes() == b"x" * 1000
    assert st.fetch_to("j" * 32, "nope.mp4", tmp_path / "n") is False
    assert st.healthy()


def test_r2http_multipart_keeps_each_request_small(r2, tmp_path, monkeypatch):
    gw, st = r2
    monkeypatch.setattr(r2http, "SINGLE_PUT_MAX", 1000)
    monkeypatch.setattr(r2http, "PART_SIZE", 400)
    data = bytes(range(256)) * 10  # 2560 bytes -> 7 parts
    src = tmp_path / "big.bin"
    src.write_bytes(data)
    st.put("k" * 32, src, "big.bin")
    assert gw.objects["media/" + "k" * 32 + "/big.bin"] == data
    assert gw.max_body <= 400 + 200  # part bodies (+ small JSON) only, never the whole file
    assert gw.uploads == {}


def test_r2http_delete_job_removes_prefix_only(r2, tmp_path):
    gw, st = r2
    for jid in ("a" * 32, "b" * 32):
        p = tmp_path / jid
        p.write_bytes(b"1")
        st.put(jid, p, "x.mp3")
    st.delete_job("a" * 32)
    assert list(gw.objects) == ["media/" + "b" * 32 + "/x.mp3"]


def test_r2http_response_streams_with_attachment(r2, tmp_path):
    gw, st = r2
    p = tmp_path / "f"
    p.write_bytes(b"hello")
    st.put("c" * 32, p, "media.mp3")
    resp = st.response("c" * 32, "media.mp3", filename="Song.mp3", mime="audio/mpeg")
    assert resp.headers["content-disposition"].startswith("attachment") and resp.media_type == "audio/mpeg"


def test_r2http_unhealthy_when_gateway_down():
    def down(req):
        raise httpx.ConnectError("no route")
    st = R2HttpStorage(base_url="http://media-r2.internal", client=httpx.Client(transport=httpx.MockTransport(down)))
    assert st.healthy() is False and st.exists("a" * 32, "x") is False


def test_config_accepts_r2http_and_rejects_bad_prefix(monkeypatch):
    from mtrends import config
    monkeypatch.setenv("STORAGE_BACKEND", "r2http")
    config.get_settings.cache_clear()
    try:
        assert config.get_settings().storage_backend == "r2http"
        monkeypatch.setenv("R2_PREFIX", "../evil")
        config.get_settings.cache_clear()
        with pytest.raises(RuntimeError):
            config.get_settings()
    finally:
        monkeypatch.delenv("STORAGE_BACKEND")
        monkeypatch.delenv("R2_PREFIX")
        config.get_settings.cache_clear()


# ------------------------------------------------------------- gateway job ids

TOKEN = "t" * 40


@pytest.fixture()
def gw_client(monkeypatch):
    from mtrends import config
    monkeypatch.setenv("INTERNAL_TOKEN", TOKEN)
    config.get_settings.cache_clear()
    from fastapi.testclient import TestClient

    from mtrends.app import create_app
    from mtrends.security.ratelimit import limiter
    limiter.reset()
    with TestClient(create_app()) as c:
        yield c
    monkeypatch.delenv("INTERNAL_TOKEN")
    config.get_settings.cache_clear()


def test_gateway_job_id_is_used_and_idempotent(gw_client, fake, video_mp4):  # noqa: F811
    fake(source=video_mp4, delay=0.05)
    jid = "f" * 32
    h = {"X-MTrends-Job-Id": jid, "X-MTrends-Internal": TOKEN}
    r1 = gw_client.post("/api/v1/media/download", json={"url": URL, "mode": "video"}, headers=h)
    assert r1.status_code == 202, r1.text
    assert r1.json()["data"]["job_id"] == jid
    r2 = gw_client.post("/api/v1/media/download", json={"url": URL, "mode": "video"}, headers=h)
    assert r2.status_code == 202 and r2.json()["data"]["job_id"] == jid


def test_gateway_job_id_needs_internal_token(gw_client, fake, video_mp4):  # noqa: F811
    fake(source=video_mp4)
    r = gw_client.post("/api/v1/media/download", json={"url": URL, "mode": "video"},
                       headers={"X-MTrends-Job-Id": "e" * 32, "X-MTrends-Internal": "wrong"})
    assert r.status_code == 403
    r = gw_client.post("/api/v1/media/download", json={"url": URL, "mode": "video"},
                       headers={"X-MTrends-Job-Id": "NOT-HEX", "X-MTrends-Internal": TOKEN})
    assert r.status_code in (400, 422) and r.json()["error"]["code"] in ("invalid_parameter", "invalid_request")


def test_job_id_header_ignored_without_internal_token(client, fake, video_mp4):  # noqa: F811
    fake(source=video_mp4)
    r = client.post("/api/v1/media/download", json={"url": URL, "mode": "video"}, headers={"X-MTrends-Job-Id": "d" * 32})
    assert r.status_code == 202 and r.json()["data"]["job_id"] != "d" * 32
