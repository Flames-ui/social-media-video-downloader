"""Vimeo player route, YouTube client list and safe upstream/output hints."""
import pytest

from mtrends.media.verify import _file_hint
from mtrends.platforms.ytdlp_adapter import _base_opts, upstream_hint, vimeo_player_url


@pytest.mark.parametrize("url,expected", [
    ("https://vimeo.com/22439234", "https://player.vimeo.com/video/22439234"),
    ("https://www.vimeo.com/22439234/", "https://player.vimeo.com/video/22439234"),
    ("https://vimeo.com/22439234?share=copy", "https://player.vimeo.com/video/22439234"),
    ("https://vimeo.com/123456789/abcdef1234", "https://player.vimeo.com/video/123456789?h=abcdef1234"),
    ("https://vimeo.com/channels/staffpicks/22439234", "https://player.vimeo.com/video/22439234"),
    ("https://player.vimeo.com/video/22439234", "https://player.vimeo.com/video/22439234"),
    ("https://vimeo.com/user12345", "https://vimeo.com/user12345"),       # not a video: untouched
    ("https://evil.example/vimeo.com/22439234", "https://evil.example/vimeo.com/22439234"),
])
def test_vimeo_player_url(url, expected):
    assert vimeo_player_url(url) == expected


def test_upstream_hint_is_safe_summary():
    h = upstream_hint("ERROR: [Tumblr] 1: Unable to download webpage: HTTP Error 403: Forbidden (caused by <HTTPError 403 at 10.0.0.1>)")
    assert h == {"upstream_status": 403, "upstream_reason": "webpage_fetch_failed", "extractor": "Tumblr"}
    assert "10.0.0.1" not in str(h)
    assert upstream_hint("Sign in to confirm you're not a bot")["upstream_reason"] == "bot_check"
    assert upstream_hint("something odd") == {"upstream_reason": "unclassified"}


def test_youtube_clients_passed_to_ytdlp():
    clients = _base_opts()["extractor_args"]["youtube"]["player_client"]
    assert clients[0] == "default" and "web_embedded" in clients


def test_file_hint(tmp_path):
    p = tmp_path / "media.mp4"
    p.write_bytes(b"<!DOCTYPE html><html>blocked</html>")
    assert _file_hint(p) == {"output_reason": "probe_failed", "output_kb": 0, "output_looks_like": "html"}


def test_bot_check_is_not_reported_as_private():
    from mtrends.errors import MediaUnavailable
    from mtrends.platforms.ytdlp_adapter import classify_error

    err = classify_error(Exception(
        "ERROR: [youtube] jNQXAC9IVRw: Sign in to confirm you're not a bot. "
        "Use --cookies-from-browser or --cookies for the authentication."
    ))
    assert isinstance(err, MediaUnavailable)
    assert "private" not in err.message.lower()
