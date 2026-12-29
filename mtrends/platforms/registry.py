"""Platform registry: URL -> adapter. Add a platform by registering an adapter.

Status values are deliberately conservative. A platform is only marked
``supported_tested`` after a live test passed; see SUPPORTED-PLATFORMS.md for
the evidence and dates. Re-run ``tests/live/test_platforms_live.py`` after
yt-dlp upgrades and update the statuses here.
"""
from __future__ import annotations

from typing import Optional

from ..errors import UnsupportedPlatform
from .base import PlatformAdapter, SupportStatus as S
from .direct import DirectMediaAdapter, OpenGraphVideoAdapter
from .ytdlp_adapter import YtDlpAdapter

LIVE_TEST_DATE = "2026-12-29"


class PlatformRegistry:
    def __init__(self) -> None:
        self._adapters: list[PlatformAdapter] = []

    def register(self, adapter: PlatformAdapter) -> None:
        if any(a.id == adapter.id for a in self._adapters):
            raise ValueError(f"duplicate adapter id {adapter.id}")
        self._adapters.append(adapter)

    def all(self) -> list[PlatformAdapter]:
        return list(self._adapters)

    def get(self, adapter_id: str) -> Optional[PlatformAdapter]:
        return next((a for a in self._adapters if a.id == adapter_id), None)

    def detect(self, url: str) -> Optional[PlatformAdapter]:
        for a in self._adapters:
            if a.matches(url):
                return a
        return None

    def resolve(self, url: str) -> PlatformAdapter:
        a = self.detect(url)
        if a is None:
            raise UnsupportedPlatform("This website is not supported yet.")
        if a.status in (S.UNSUPPORTED, S.OFFICIAL_API_ONLY):
            raise UnsupportedPlatform(f"{a.name} downloads are not supported. {a.notes}".strip())
        return a


def build_registry() -> PlatformRegistry:
    r = PlatformRegistry()
    y = YtDlpAdapter
    r.register(y(id="youtube", name="YouTube", domains=("youtube.com", "youtu.be", "youtube-nocookie.com"),
                 extractors=("youtube",), status=S.TESTED, last_verified=LIVE_TEST_DATE, tool_slug="youtube-downloader",
                 notes="Public videos and Shorts. YouTube frequently blocks data-centre IP addresses ('confirm you're not a bot'); "
                       "reliability depends on the server's IP reputation. Private, members-only and age-restricted videos are refused.",
                 auth_note="Age-restricted or members-only content is refused unless the operator supplies cookies for an account authorized to view it (YTDLP_COOKIES_FILE)."))
    r.register(y(id="tiktok", name="TikTok", domains=("tiktok.com",), extractors=("tiktok",), status=S.TESTED, last_verified=LIVE_TEST_DATE, 
                 tool_slug="tiktok-downloader", notes="Public videos. Photo slideshows are not supported. TikTok may block some server IPs."))
    r.register(y(id="instagram", name="Instagram", domains=("instagram.com", "instagr.am"), extractors=("instagram",),
                 status=S.LIMITED, last_verified=LIVE_TEST_DATE, tool_slug="instagram-downloader",
                 notes="A public post downloaded without login in testing, but Instagram usually demands a logged-in session for reels and posts from server IPs. Expect frequent refusals.",
                 auth_note="Works only for content visible without login, or with operator-supplied cookies of an authorized account."))
    r.register(y(id="facebook", name="Facebook", domains=("facebook.com", "fb.watch", "fb.com"), extractors=("facebook",),
                 status=S.TESTED, last_verified=LIVE_TEST_DATE, tool_slug="facebook-downloader",
                 notes="Public videos and reels only. Group, private and friends-only videos are refused."))
    r.register(y(id="x", name="X (Twitter)", domains=("x.com", "twitter.com"), extractors=("twitter",), status=S.EXPERIMENTAL,
                 tool_slug="x-video-downloader",
                 notes="Implemented; not live-verified (no stable public test post with video was available). Some posts need login; those are refused."))
    r.register(y(id="reddit", name="Reddit", domains=("reddit.com", "redd.it"), extractors=("reddit",), status=S.AUTH_REQUIRED, last_verified=LIVE_TEST_DATE, 
                 tool_slug="reddit-downloader", notes="In testing Reddit demanded account authentication from a server IP. Works only with operator-supplied cookies of an authorized account.",
                 auth_note="Set YTDLP_COOKIES_FILE to cookies of an account you are authorized to use."))
    r.register(y(id="vimeo", name="Vimeo", domains=("vimeo.com",), extractors=("vimeo",), status=S.AUTH_REQUIRED, last_verified=LIVE_TEST_DATE, 
                 notes="In testing Vimeo required a logged-in session even for a public video. Private or password-protected videos are always refused.",
                 auth_note="Set YTDLP_COOKIES_FILE to cookies of an account you are authorized to use."))
    r.register(y(id="dailymotion", name="Dailymotion", domains=("dailymotion.com", "dai.ly"), extractors=("dailymotion",),
                 status=S.TESTED, last_verified=LIVE_TEST_DATE, notes="Public videos."))
    r.register(y(id="twitch", name="Twitch", domains=("twitch.tv",), extractors=("twitch",), status=S.TESTED, last_verified=LIVE_TEST_DATE, 
                 notes="Tested with a clip. Clips and past broadcasts (VODs). Live streams are refused. Subscriber-only VODs are refused."))
    r.register(y(id="pinterest", name="Pinterest", domains=("pinterest.com", "pin.it"), extractors=("pinterest",),
                 status=S.EXPERIMENTAL, notes="Video pins only."))
    r.register(y(id="soundcloud", name="SoundCloud", domains=("soundcloud.com",), extractors=("soundcloud",),
                 status=S.TESTED, last_verified=LIVE_TEST_DATE, notes="Public tracks that the artist made streamable (audio only). Go+ (paid) tracks are refused.", supports_audio=True))
    r.register(y(id="bilibili", name="Bilibili", domains=("bilibili.com", "b23.tv"), extractors=("bili",),
                 status=S.EXPERIMENTAL, notes="Public videos; higher qualities may need login."))
    r.register(y(id="streamable", name="Streamable", domains=("streamable.com",), extractors=("streamable",),
                 status=S.TESTED, last_verified=LIVE_TEST_DATE, notes="Public videos."))
    r.register(y(id="tumblr", name="Tumblr", domains=("tumblr.com",), extractors=("tumblr",), status=S.EXPERIMENTAL,
                 notes="Public video posts."))
    r.register(y(id="linkedin", name="LinkedIn", domains=("linkedin.com",), extractors=("linkedin",), status=S.EXPERIMENTAL,
                 notes="Public video posts only; most LinkedIn content requires login and is refused."))
    r.register(OpenGraphVideoAdapter(id="pingtop", name="PingTop", domains=("ping.top", "pingtop.com"),
                                     notes="Share links that publish an og:video tag. Carried over from the original pingtop_handler.py."))
    r.register(_Unsupported("snapchat", "Snapchat", ("snapchat.com",), "No reliable open-source extraction method; not offered."))
    r.register(_Unsupported("netflix", "Netflix", ("netflix.com",), "DRM-protected streaming service; downloading is not offered."))
    r.register(_Unsupported("spotify", "Spotify", ("spotify.com",), "DRM-protected; only the official Spotify API (metadata) is permitted.", official=True))
    r.register(DirectMediaAdapter())
    return r


class _Unsupported(PlatformAdapter):
    def __init__(self, id: str, name: str, domains: tuple[str, ...], notes: str, official: bool = False):
        self.id, self.name, self.domains, self.notes = id, name, domains, notes
        self.status = S.OFFICIAL_API_ONLY if official else S.UNSUPPORTED
        self.supports_audio = self.supports_thumbnail = False

    async def analyze(self, url):  # pragma: no cover - resolve() refuses first
        raise UnsupportedPlatform(self.notes)

    async def download(self, *a, **k):  # pragma: no cover
        raise UnsupportedPlatform(self.notes)


registry = build_registry()
