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
