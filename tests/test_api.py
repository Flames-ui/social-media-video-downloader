from tests.conftest import needs_ffmpeg


def test_health_and_root(client):
    assert client.get("/health").json()["status"] == "ok"
    r = client.get("/")
    assert r.json()["status"] == "active"
    assert "X-Request-ID" in r.headers and r.headers["X-Content-Type-Options"] == "nosniff"


@needs_ffmpeg
def test_ready(client):
    r = client.get("/ready")
    body = r.json()
    assert r.status_code == 200, body
    assert all(body["checks"].values())
    assert body["details"]["storage_backend"] == "local"


def test_platforms_schema(client):
    data = client.get("/api/v1/platforms").json()
    assert data["success"] is True
    ids = {p["id"] for p in data["data"]["platforms"]}
    assert {"youtube", "tiktok", "instagram", "facebook", "x", "reddit", "direct"} <= ids
    legend = data["data"]["status_legend"]
    for p in data["data"]["platforms"]:
        assert p["status"] in legend


def test_tools_catalog(client):
    d = client.get("/api/v1/tools").json()["data"]
    assert d["limits"]["max_upload_mb"] == 20
    assert "mp4" in d["formats"]["video"] and "mp3" in d["formats"]["audio"]
    assert any(t["id"] == "gif-maker" for t in d["tools"])


def test_openapi_lists_endpoints(client):
    paths = client.get("/openapi.json").json()["paths"]
    for p in ["/api/v1/platforms", "/api/v1/media/analyze", "/api/v1/media/download", "/api/v1/jobs/{job_id}",
              "/api/v1/jobs/{job_id}/cancel", "/api/v1/jobs/{job_id}/download", "/api/v1/tools/convert",
              "/api/v1/tools/compress", "/api/v1/tools/trim", "/api/v1/tools/crop", "/api/v1/tools/merge",
              "/api/v1/tools/audio-extract", "/api/v1/tools/thumbnail", "/api/v1/tools/gif", "/api/v1/tools/inspect",
              "/health", "/ready", "/info", "/download", "/api/video/analyze"]:
        assert p in paths, p


def test_error_envelope_for_blocked_url(client):
    r = client.post("/api/v1/media/analyze", json={"url": "http://169.254.169.254/latest"})
    assert r.status_code == 400
    body = r.json()
    assert body["success"] is False and body["error"]["code"] == "blocked_url" and body["error"]["request_id"]


def test_unsupported_platform(client):
    r = client.post("/api/v1/media/analyze", json={"url": "https://example.com/some/page"})
    assert r.status_code == 422 and r.json()["error"]["code"] == "unsupported_platform"


def test_drm_service_refused(client):
    r = client.post("/api/v1/media/download", json={"url": "https://www.netflix.com/watch/80100172"})
    assert r.status_code == 422 and r.json()["error"]["code"] == "unsupported_platform"


def test_validation_error_shape(client):
    r = client.post("/api/v1/media/download", json={"url": "https://youtu.be/x", "mode": "hack", "extra": 1})
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "invalid_request"


def test_unknown_job(client):
    r = client.get("/api/v1/jobs/doesnotexist")
    assert r.status_code == 404 and r.json()["error"]["code"] == "not_found"


def test_legacy_error_shape_preserved(client):
    r = client.get("/info", params={"url": "http://127.0.0.1:8000/"})
    assert r.status_code == 400 and "detail" in r.json()


def test_oversized_upload_rejected_by_content_length(client):
    r = client.post("/api/v1/tools/inspect", content=b"x", headers={"content-length": str(500 * 1024 * 1024),
                                                                    "content-type": "multipart/form-data; boundary=x"})
    assert r.status_code == 413


def test_rate_limit_returns_429(client, monkeypatch):
    from mtrends.config import get_settings
    from dataclasses import replace
    import mtrends.security.ratelimit as rl
    s = replace(get_settings(), rate_limit_per_minute=3)
    monkeypatch.setattr(rl, "get_settings", lambda: s)
    codes = [client.get("/api/v1/platforms").status_code for _ in range(5)]
    assert codes[:3] == [200, 200, 200] and codes[3] == 429
    r = client.get("/api/v1/platforms")
    assert r.json()["error"]["code"] == "rate_limited" and "Retry-After" in r.headers


def test_cors_only_allows_configured_origins(client):
    ok = client.options("/api/v1/platforms", headers={"Origin": "https://mtrends.online", "Access-Control-Request-Method": "GET"})
    assert ok.headers.get("access-control-allow-origin") == "https://mtrends.online"
    bad = client.options("/api/v1/platforms", headers={"Origin": "https://evil.example", "Access-Control-Request-Method": "GET"})
    assert "access-control-allow-origin" not in bad.headers
