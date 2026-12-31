"""Signed download/status links must be https on the public API host (Render/Cloudflare terminate TLS,
so the app itself sees http), and must stay http for local development."""
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from mtrends.api import views


def _settings(public_base_url="", production=False):
    return SimpleNamespace(public_base_url=public_base_url, is_production=production)


@pytest.mark.parametrize("derived,production,expected", [
    ("http://api.mtrends.online", False, "https://api.mtrends.online"),       # live case seen 31 Dec 2026
    ("http://social-media-video-downloader-da5y.onrender.com", False, "https://social-media-video-downloader-da5y.onrender.com"),
    ("https://api.mtrends.online", False, "https://api.mtrends.online"),
    ("http://localhost:8000", False, "http://localhost:8000"),
    ("http://127.0.0.1:8000", False, "http://127.0.0.1:8000"),
    ("http://[::1]:8000", False, "http://[::1]:8000"),
    ("http://testserver", False, "http://testserver"),
    ("http://api:8000", False, "http://api:8000"),
    ("http://127.0.0.1:8000", True, "https://127.0.0.1:8000"),                # production always https
])
def test_links_use_https_on_public_hosts(derived, production, expected):
    with patch.object(views, "get_settings", return_value=_settings(production=production)), \
         patch.object(views, "request_scheme_host", return_value=derived):
        assert views.api_base(object()) == expected


def test_public_base_url_wins():
    with patch.object(views, "get_settings", return_value=_settings("https://api.example.org")), \
         patch.object(views, "request_scheme_host", return_value="http://api.mtrends.online"):
        assert views.api_base(object()) == "https://api.example.org"


def test_no_request_no_base():
    with patch.object(views, "get_settings", return_value=_settings()):
        assert views.api_base(None) == ""
