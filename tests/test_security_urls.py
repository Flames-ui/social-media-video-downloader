import asyncio

import httpx
import pytest

from mtrends.errors import BlockedURL, InvalidURL
from mtrends.security import urls
from mtrends.security.urls import normalize_url, validate_public_url


@pytest.mark.parametrize("url", [
    "http://127.0.0.1/", "http://localhost/x", "http://10.0.0.5/", "http://192.168.1.1/", "http://172.16.0.1/",
    "http://169.254.169.254/latest/meta-data/", "http://[::1]/", "http://[::ffff:127.0.0.1]/", "http://0.0.0.0/",
    "http://100.64.0.1/", "http://[fe80::1]/", "http://foo.internal/", "http://printer.local/", "http://224.0.0.1/", "http://2130706433/", "http://0x7f000001/", "http://017700000001/", "http://127.1/", "http://0177.0.0.1/", "http://10.1/",
])
def test_private_and_reserved_hosts_blocked(url):
    with pytest.raises(BlockedURL):
        normalize_url(url)


@pytest.mark.parametrize("url", ["file:///etc/passwd", "ftp://example.com/a", "gopher://x.com", "javascript:alert(1)",
                                 "http://user:pw@example.com/", "http://example.com:22/", "http://example.com:6379/"])
def test_bad_schemes_ports_credentials_blocked(url):
    with pytest.raises((BlockedURL, InvalidURL)):
        normalize_url(url)


@pytest.mark.parametrize("url", ["", "   ", "http://", "http://exa mple.com", "https://intranet/", "a" * 3000, "http://ex\nample.com"])
def test_invalid_urls(url):
    with pytest.raises((InvalidURL, BlockedURL)):
        normalize_url(url)


def test_normalizes_and_adds_scheme():
    assert normalize_url("youtube.com/watch?v=abc#t=1") == "https://youtube.com/watch?v=abc"
    assert normalize_url("HTTPS://WWW.TikTok.com/@a/video/1") == "https://www.tiktok.com/@a/video/1"


def test_dns_resolving_to_private_is_blocked(monkeypatch):
    async def fake_getaddrinfo(host, port, type=0):
        return [(2, 1, 6, "", ("10.1.2.3", 0))]
    loop = asyncio.new_event_loop()
    monkeypatch.setattr(loop, "getaddrinfo", fake_getaddrinfo)
    try:
        with pytest.raises(BlockedURL):
            loop.run_until_complete(validate_public_url("https://rebind.example.com/video.mp4"))
    finally:
        loop.close()


def test_unresolvable_host_is_invalid():
    with pytest.raises(InvalidURL):
        asyncio.run(validate_public_url("https://does-not-exist.invalid-tld-mtrends-test/"))


def test_redirect_to_private_address_is_blocked(monkeypatch):
    calls = []

    async def resolve(host):
        calls.append(host)
        if host == "public.example.com":
            return ["93.184.216.34"]
        raise BlockedURL("This address resolves to a private or reserved network.")

    monkeypatch.setattr(urls, "resolve_public", resolve)

    def handler(request: httpx.Request):
        if request.url.host == "public.example.com":
            return httpx.Response(302, headers={"location": "http://internal-admin.example.com/secret"})
        return httpx.Response(200, text="secret")

    async def go():
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False)
        async with urls.safe_stream("https://public.example.com/v.mp4", client=client) as r:
            return r.status_code
    with pytest.raises(BlockedURL):
        asyncio.run(go())
    assert calls == ["public.example.com", "internal-admin.example.com"]


def test_redirect_to_literal_metadata_ip_blocked(monkeypatch):
    async def resolve(host):
        return ["93.184.216.34"]
    monkeypatch.setattr(urls, "resolve_public", resolve)

    def handler(request):
        return httpx.Response(301, headers={"location": "http://169.254.169.254/latest/meta-data"})

    async def go():
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        async with urls.safe_stream("https://public.example.com/", client=client):
            pass
    with pytest.raises(BlockedURL):
        asyncio.run(go())


def test_too_many_redirects(monkeypatch):
    async def resolve(host):
        return ["93.184.216.34"]
    monkeypatch.setattr(urls, "resolve_public", resolve)

    def handler(request):
        return httpx.Response(302, headers={"location": "/again"})

    async def go():
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        async with urls.safe_stream("https://public.example.com/", client=client):
            pass
    with pytest.raises(BlockedURL):
        asyncio.run(go())


@pytest.mark.parametrize("url", ["http://134744072/", "http://8.8.8.010/"])
def test_public_numeric_shorthand_rejected(url):
    from mtrends.errors import InvalidURL
    with pytest.raises(InvalidURL):
        normalize_url(url)
