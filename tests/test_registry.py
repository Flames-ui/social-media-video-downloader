import pytest

from mtrends.errors import UnsupportedPlatform
from mtrends.platforms.base import SupportStatus
from mtrends.platforms.registry import build_registry, registry
from mtrends.platforms.ytdlp_adapter import classify_error


@pytest.mark.parametrize("url,pid", [
    ("https://www.youtube.com/watch?v=jNQXAC9IVRw", "youtube"), ("https://youtu.be/jNQXAC9IVRw", "youtube"),
    ("https://m.youtube.com/shorts/abc", "youtube"), ("https://www.tiktok.com/@a/video/1", "tiktok"),
    ("https://vm.tiktok.com/ZM123/", "tiktok"), ("https://www.instagram.com/reel/abc/", "instagram"),
    ("https://fb.watch/abc/", "facebook"), ("https://x.com/a/status/1", "x"), ("https://twitter.com/a/status/1", "x"),
    ("https://www.reddit.com/r/a/comments/b/c/", "reddit"), ("https://vimeo.com/1", "vimeo"),
    ("https://www.dailymotion.com/video/x1", "dailymotion"), ("https://clips.twitch.tv/x", "twitch"),
    ("https://pin.it/abc", "pinterest"), ("https://sl.ping.top/abc", "pingtop"),
    ("https://cdn.example.com/files/clip.mp4", "direct"), ("https://cdn.example.com/a/song.MP3", "direct"),
])
def test_detection(url, pid):
    assert registry.detect(url).id == pid


def test_lookalike_domains_not_matched():
    assert registry.detect("https://notyoutube.com/watch?v=1") is None
    assert registry.detect("https://youtube.com.evil.example/watch") is None


def test_unknown_site_unsupported():
    with pytest.raises(UnsupportedPlatform):
        registry.resolve("https://example.com/page")


@pytest.mark.parametrize("url", ["https://www.netflix.com/watch/1", "https://open.spotify.com/track/1", "https://www.snapchat.com/x"])
def test_drm_and_unsupported_refused(url):
    with pytest.raises(UnsupportedPlatform):
        registry.resolve(url)


def test_every_adapter_has_status_and_unique_id():
    r = build_registry()
    ids = [a.id for a in r.all()]
    assert len(ids) == len(set(ids))
    for a in r.all():
        assert isinstance(a.status, SupportStatus)
        d = a.describe()
        assert set(d) >= {"id", "name", "status", "downloadable", "notes"}


def test_duplicate_registration_rejected():
    r = build_registry()
    with pytest.raises(ValueError):
        r.register(r.get("youtube"))


@pytest.mark.parametrize("msg,code", [
    ("ERROR: Private video. Sign in if you've been granted access", "authentication_required"),
    ("ERROR: Unsupported URL: https://x", "unsupported_platform"),
    ("ERROR: This video is DRM protected", "drm_protected"),
    ("ERROR: Video unavailable. This video has been removed", "media_unavailable"),
    ("ERROR: The uploader has not made this video available in your country", "geo_restricted"),
    ("ERROR: HTTP Error 429: Too Many Requests", "platform_rate_limited"),
    ("ERROR: something odd", "extraction_failed"),
])
def test_error_classification(msg, code):
    assert classify_error(Exception(msg)).code == code


# Status and date of every platform after the production test of 2026-12-30 against https://api.mtrends.online
# (Flames-ui/meta-trends docs/media-tools/PRODUCTION-PLATFORM-TEST-2026-12-30.md). The website's registry
# (src/config/media-tools.ts) publishes exactly the supported_* platforms; change both together after a new test.
PRODUCTION_STATUS = {
    "youtube": ("experimental", "2026-12-30"), "tiktok": ("supported_with_limitations", "2026-12-30"),
    "instagram": ("supported_with_limitations", "2026-12-30"), "facebook": ("supported_tested", "2026-12-30"),
    "x": ("supported_with_limitations", "2026-12-30"), "reddit": ("requires_authorized_authentication", "2026-12-30"),
    "vimeo": ("requires_authorized_authentication", "2026-12-30"), "dailymotion": ("experimental", "2026-12-30"),
    "twitch": ("supported_tested", "2026-12-30"), "pinterest": ("supported_with_limitations", "2026-12-30"),
    "soundcloud": ("supported_with_limitations", "2026-12-30"), "bilibili": ("supported_with_limitations", "2026-12-30"),
    "streamable": ("supported_tested", "2026-12-30"), "tumblr": ("experimental", "2026-12-30"),
    "linkedin": ("experimental", None), "direct": ("supported_tested", "2026-12-30"),
}


def test_statuses_match_production_test():
    got = {a.id: (a.status.value, a.last_verified) for a in registry.all() if a.id in PRODUCTION_STATUS}
    assert got == PRODUCTION_STATUS


def test_tool_pages_point_at_website_slugs():
    pages = {a.id: a.describe()["tool_page"] for a in registry.all() if a.id in PRODUCTION_STATUS}
    assert pages["direct"] == "/tools/direct-video-downloader"
    assert pages["x"] == "/tools/x-video-downloader"
    assert all(p and p.startswith("/tools/") for p in pages.values())
