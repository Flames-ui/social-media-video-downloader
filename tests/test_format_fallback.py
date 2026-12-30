"""A video whose first downloaded file fails verification is retried with a different format, and failed
jobs keep their safe diagnostic details (upstream status/reason) so production failures can be told apart."""
from __future__ import annotations

import asyncio

from mtrends.errors import MediaUnavailable
from mtrends.platforms.base import DownloadRequest, DownloadResult
from mtrends.platforms.ytdlp_adapter import YtDlpAdapter, upstream_hint
from mtrends.platforms.base import SupportStatus

from tests.conftest import wait_job
from tests.test_jobs import URL, FakeAdapter, fake  # noqa: F401 - fixture


class FlakyCdnAdapter(FakeAdapter):
    """First format returns an HTML page (as a blocked CDN does); any other format returns real media."""

    def __init__(self, **kw):
        super().__init__(**kw)
        self.requests: list[DownloadRequest] = []

    async def download(self, req, work_dir, *, on_progress, cancel_event):
        self.requests.append(req)
        if "h264_540p-0" not in req.avoid_formats:
            dest = work_dir / "media.mp4"
            dest.write_bytes(b"<!doctype html><html>Access denied</html>")
            return DownloadResult(path=dest, title="clip", ext="mp4", mime="video/mp4", format_id="h264_540p-0")
        dest = work_dir / "media.mp4"
        dest.write_bytes(self.source.read_bytes())
        return DownloadResult(path=dest, title="clip", ext="mp4", mime="video/mp4", format_id="h264_540p-1")


def _install(monkeypatch, adapter):
    from mtrends.platforms.registry import registry
    import mtrends.api.v1 as v1
    from mtrends.security.urls import normalize_url
    monkeypatch.setattr(registry, "_adapters", [adapter, *[x for x in registry._adapters if x.id != "fake"]])

    async def validate(url):
        return normalize_url(url)
    monkeypatch.setattr(v1, "validate_public_url", validate)


def test_invalid_output_retries_another_format(client, monkeypatch, video_mp4):
    a = FlakyCdnAdapter(source=video_mp4)
    _install(monkeypatch, a)
    done = wait_job(client, client.post("/api/v1/media/download", json={"url": URL}).json()["data"]["job_id"])
    assert done["status"] == "succeeded", done
    assert len(a.requests) == 2 and a.requests[1].avoid_formats == ("h264_540p-0",)
    assert client.get(done["outputs"][0]["download_url"]).content == video_mp4.read_bytes()


def test_invalid_output_gives_up_after_limit(client, monkeypatch, video_mp4):
    class AlwaysBroken(FlakyCdnAdapter):
        async def download(self, req, work_dir, *, on_progress, cancel_event):
            self.requests.append(req)
            dest = work_dir / "media.mp4"
            dest.write_bytes(b"<html>blocked</html>")
            return DownloadResult(path=dest, title="clip", ext="mp4", mime="video/mp4", format_id=f"f{len(self.requests)}")
    a = AlwaysBroken(source=video_mp4)
    _install(monkeypatch, a)
    done = wait_job(client, client.post("/api/v1/media/download", json={"url": URL}).json()["data"]["job_id"])
    assert done["status"] == "failed" and done["error"]["code"] == "invalid_output"
    assert len(a.requests) == 3
    d = done["error"]["details"]
    assert d["formats_tried"] == 3 and d["output_looks_like"] == "html"
    assert "error_details" not in done["meta"]


def test_explicit_format_is_not_swapped(client, monkeypatch, video_mp4):
    a = FlakyCdnAdapter(source=video_mp4)
    _install(monkeypatch, a)
    r = client.post("/api/v1/media/download", json={"url": URL, "format_id": "h264_540p-0"})
    done = wait_job(client, r.json()["data"]["job_id"])
    assert done["status"] == "failed" and len(a.requests) == 1


def test_failed_job_keeps_upstream_hint(client, monkeypatch, video_mp4):
    err = MediaUnavailable("This media is unavailable.", details={"upstream_status": 403, "upstream_reason": "forbidden"})
    a = FakeAdapter(source=video_mp4, fail=err)
    _install(monkeypatch, a)
    done = wait_job(client, client.post("/api/v1/media/download", json={"url": URL}).json()["data"]["job_id"])
    assert done["error"]["details"] == {"upstream_status": 403, "upstream_reason": "forbidden"}


def test_upstream_hint_is_safe_and_specific():
    h = upstream_hint("ERROR: [Dailymotion] x7tgad0: Dailymotion said: DM007 Video geo-restricted by the owner. secret=abc")
    assert h["extractor"] == "Dailymotion" and h["upstream_code"] == "DM007" and h["upstream_reason"] == "geo_restricted"
    assert "secret" not in str(h)
    assert upstream_hint("something odd")["upstream_reason"] == "unclassified"


def test_selector_excludes_avoided_formats():
    a = YtDlpAdapter(id="t", name="T", domains=("t.example",), status=SupportStatus.LIMITED, extractors=("t",))
    sel, _ = a._format_selector(DownloadRequest(url="https://t.example/1", avoid_formats=("137+140", "bad id!")))
    assert "[format_id!=137]" in sel and "[format_id!=140]" in sel and "bad id" not in sel
