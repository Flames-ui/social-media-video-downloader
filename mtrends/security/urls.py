"""URL validation and SSRF protection.

Every user-supplied URL goes through ``validate_public_url`` before anything
fetches it. Direct HTTP fetches made by this service use ``safe_get`` /
``safe_stream`` which re-validate each redirect hop and check the IP address
actually connected to (defends against DNS rebinding between check and use).
"""
from __future__ import annotations

import asyncio
import ipaddress
import re
import socket
from contextlib import asynccontextmanager
from typing import AsyncIterator
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpx

from ..errors import BlockedURL, InvalidURL, TooLarge

ALLOWED_SCHEMES = {"http", "https"}
ALLOWED_PORTS = {None, 80, 443}
MAX_URL_LENGTH = 2048
MAX_REDIRECTS = 5
USER_AGENT = "Mozilla/5.0 (compatible; MTrendsMediaTools/2.0; +https://mtrends.online)"


def _is_public_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return not (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
        or (isinstance(ip, ipaddress.IPv4Address) and ip in ipaddress.ip_network("100.64.0.0/10"))  # CGNAT
        or (isinstance(ip, ipaddress.IPv6Address) and ip.sixtofour is not None and not _is_public_ip(ip.sixtofour))
        or (isinstance(ip, ipaddress.IPv6Address) and ip.teredo is not None)
    )


_LEGACY_NUMERIC_HOST = re.compile(r"^(0x[0-9a-f]*|[0-9]+)(\.(0x[0-9a-f]*|[0-9]+)){0,3}$")


def normalize_url(raw: str) -> str:
    """Syntactic validation. Raises InvalidURL / BlockedURL. Does no network I/O."""
    if not isinstance(raw, str):
        raise InvalidURL("URL must be a string.")
    url = raw.strip()
    if not url:
        raise InvalidURL("URL is empty.")
    if len(url) > MAX_URL_LENGTH:
        raise InvalidURL("URL is too long.")
    if any(c in url for c in ("\r", "\n", "\t", " ")) or any(ord(c) < 32 for c in url):
        raise InvalidURL("URL contains whitespace or control characters.")
    if "://" not in url:
        url = "https://" + url
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError as exc:
        raise InvalidURL("URL could not be parsed.") from exc
    scheme = parts.scheme.lower()
    if scheme not in ALLOWED_SCHEMES:
        raise BlockedURL("Only http and https URLs are allowed.")
    if parts.username or parts.password:
        raise BlockedURL("URLs with embedded credentials are not allowed.")
    host = (parts.hostname or "").rstrip(".").lower()
    if not host:
        raise InvalidURL("URL has no host.")
    if port not in ALLOWED_PORTS:
        raise BlockedURL("Only the standard web ports (80, 443) are allowed.")
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is None and _LEGACY_NUMERIC_HOST.match(host):
        # Shorthand/decimal/hex/octal IPv4 forms (127.1, 2130706433, 0x7f000001, 0177.0.0.1) that
        # resolvers and inet_aton accept. Decode them the same way and never treat them as names.
        try:
            decoded = ipaddress.IPv4Address(socket.inet_aton(host))
        except OSError as exc:
            raise InvalidURL("URL host is not a valid address.") from exc
        if not _is_public_ip(decoded):
            raise BlockedURL("This address is not allowed.")
        raise InvalidURL("Use the normal dotted form of the IP address.")
    if literal is not None:
        if not _is_public_ip(literal):
            raise BlockedURL("This address is not allowed.")
    else:
        if host == "localhost" or host.endswith((".localhost", ".local", ".internal", ".lan", ".home.arpa")):
            raise BlockedURL("This address is not allowed.")
        if "." not in host:
            raise InvalidURL("URL host must be a public domain name.")
        try:
            host.encode("idna")
        except UnicodeError as exc:
            raise InvalidURL("URL host is not a valid domain name.") from exc
    netloc = host if port is None else f"{host}:{port}"
    return urlunsplit((scheme, netloc, parts.path or "/", parts.query, ""))


async def resolve_public(host: str) -> list[str]:
    """Resolve host and require every address to be public."""
    try:
        ipaddress.ip_address(host)
        addrs = [host]
    except ValueError:
        loop = asyncio.get_running_loop()
        try:
            infos = await asyncio.wait_for(loop.getaddrinfo(host, None, type=socket.SOCK_STREAM), timeout=10)
        except (socket.gaierror, asyncio.TimeoutError, UnicodeError) as exc:
            raise InvalidURL("The website address could not be found.") from exc
        addrs = sorted({info[4][0] for info in infos})
    if not addrs:
        raise InvalidURL("The website address could not be found.")
    for a in addrs:
        if not _is_public_ip(ipaddress.ip_address(a.split("%")[0])):
            raise BlockedURL("This address resolves to a private or reserved network.")
    return addrs


async def validate_public_url(raw: str) -> str:
    url = normalize_url(raw)
    await resolve_public(urlsplit(url).hostname or "")
    return url


def _check_peer(response: httpx.Response) -> None:
    stream = response.extensions.get("network_stream")
    if stream is None:
        return
    addr = stream.get_extra_info("server_addr")
    if addr and not _is_public_ip(ipaddress.ip_address(str(addr[0]).split("%")[0])):
        raise BlockedURL("This address resolves to a private or reserved network.")


@asynccontextmanager
async def safe_stream(url: str, *, timeout: float = 30.0, headers: dict | None = None,
                      client: httpx.AsyncClient | None = None) -> AsyncIterator[httpx.Response]:
    """GET with manual, validated redirects. Yields an open streaming response."""
    own = client is None
    client = client or httpx.AsyncClient(
        timeout=httpx.Timeout(timeout, connect=10.0),
        follow_redirects=False,
        headers={"User-Agent": USER_AGENT, **(headers or {})},
        trust_env=False,
    )
    try:
        current = await validate_public_url(url)
        for _ in range(MAX_REDIRECTS + 1):
            req = client.build_request("GET", current)
            resp = await client.send(req, stream=True)
            try:
                _check_peer(resp)
            except Exception:
                await resp.aclose()
                raise
            if resp.is_redirect:
                location = resp.headers.get("location", "")
                await resp.aclose()
                current = await validate_public_url(urljoin(current, location))
                continue
            try:
                yield resp
            finally:
                await resp.aclose()
            return
        raise BlockedURL("Too many redirects.")
    finally:
        if own:
            await client.aclose()


async def safe_get_text(url: str, *, max_bytes: int = 2 * 1024 * 1024, **kw) -> tuple[str, str]:
    """Fetch a small text document. Returns (final_url, text)."""
    async with safe_stream(url, **kw) as resp:
        resp.raise_for_status()
        chunks: list[bytes] = []
        total = 0
        async for chunk in resp.aiter_bytes():
            total += len(chunk)
            if total > max_bytes:
                raise TooLarge("The page is too large to read.")
            chunks.append(chunk)
        enc = resp.encoding or "utf-8"
        return str(resp.url), b"".join(chunks).decode(enc, errors="replace")
