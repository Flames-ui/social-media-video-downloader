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
from .ytdlp_adapter import YtDlpAdapter, vimeo_player_url

# Latest live production test against https://api.mtrends.online (Render). Evidence:
# Flames-ui/meta-trends docs/media-tools/PRODUCTION-PLATFORM-TEST-2026-12-30.md and SUPPORTED-PLATFORMS.md.
LIVE_TEST_DATE = "2026-12-30"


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
    T = LIVE_TEST_DATE
    r.register(y(id="youtube", name="YouTube", domains=("youtube.com", "youtu.be", "youtube-nocookie.com"),
                 extractors=("youtube",), status=S.EXPERIMENTAL, last_verified=T, tool_slug="youtube-downloader",
                 notes="Production test 2026-12-30: 3 of 3 public links refused from the Render server (authentication_required, "
                       "media_unavailable). YouTube blocks many data-centre IP addresses. Not offered on mtrends.online.",
                 auth_note="Age-restricted or members-only content is refused unless the operator supplies cookies for an account authorized to view it (YTDLP_COOKIES_FILE)."))
    r.register(y(id="tiktok", name="TikTok", domains=("tiktok.com",), extractors=("tiktok",), status=S.LIMITED, last_verified=T,
                 impersonate=True,
                 tool_slug="tiktok-downloader",
                 notes="Production tests 2026-12-30: MP3 audio passed; MP4 video passed 3 of 3 on 2.4.1-2.4.2 (H.264+AAC) after "
                       "invalid CDN copies started being replaced by another format. Photo slideshows are not supported."))
    r.register(y(id="instagram", name="Instagram", domains=("instagram.com", "instagr.am"), extractors=("instagram",),
                 status=S.LIMITED, last_verified=T, tool_slug="instagram-downloader",
                 notes="Production test 2026-12-30: a public Reel and an older public video post downloaded as MP4 without login (3 of 3). "
                       "Audio not tested. Instagram may still demand login from server IPs at busy times; private accounts and Stories are refused.",
                 auth_note="Works only for content visible without login, or with operator-supplied cookies of an authorized account."))
    r.register(y(id="facebook", name="Facebook", domains=("facebook.com", "fb.watch", "fb.com"), extractors=("facebook",),
                 status=S.TESTED, last_verified=T, tool_slug="facebook-downloader",
                 notes="Production test 2026-12-30: a public Watch video passed as MP4 and MP3. Group, private and friends-only videos are refused."))
    r.register(y(id="x", name="X (Twitter)", domains=("x.com", "twitter.com"), extractors=("twitter",), status=S.LIMITED, last_verified=T,
                 tool_slug="x-video-downloader",
                 notes="Production test 2026-12-30: a public post passed as video (delivered as MKV, 1080p-240p offered) and as MP3. "
                       "Protected and sensitive-media posts need login and are refused."))
    r.register(y(id="reddit", name="Reddit", domains=("reddit.com", "redd.it"), extractors=("reddit",), status=S.AUTH_REQUIRED, last_verified=T,
                 tool_slug="reddit-downloader", notes="Production test 2026-12-30: Reddit demanded account authentication from the server IP. Works only with operator-supplied cookies of an authorized account.",
                 auth_note="Set YTDLP_COOKIES_FILE to cookies of an account you are authorized to use."))
    r.register(y(id="vimeo", name="Vimeo", domains=("vimeo.com",), extractors=("vimeo",), status=S.LIMITED, last_verified=T,
                 tool_slug="vimeo-downloader", rewrite_url=vimeo_player_url,
                 notes="Production test 2026-12-30: vimeo.com page links need a login from the server, so links are fetched through "
                       "Vimeo's public embed player. A public, unencrypted video passed (player.vimeo.com, 66 MB). Many Vimeo videos "
                       "now stream with FairPlay DRM and are refused (drm_protected); private, password-protected and "
                       "embed-restricted videos are refused too."))
    r.register(y(id="dailymotion", name="Dailymotion", domains=("dailymotion.com", "dai.ly"), extractors=("dailymotion",),
                 impersonate=True,
                 status=S.EXPERIMENTAL, last_verified=T, tool_slug="dailymotion-downloader",
                 notes="Production tests 2026-12-30: 2 of 2 failed (extraction_failed); with impersonation (2.4.2) 1 of 6 jobs "
                       "succeeded, 5 failed no_formats: Dailymotion refuses most requests from the server IP. Not offered on mtrends.online."))
    r.register(y(id="twitch", name="Twitch", domains=("twitch.tv",), extractors=("twitch",), status=S.TESTED, last_verified=T,
                 tool_slug="twitch-downloader",
                 notes="Production test 2026-12-30: a public clip passed as MP4 and M4A (clips.twitch.tv and twitch.tv/clip links). "
                       "Past broadcasts (VODs) not tested. Live streams and subscriber-only VODs are refused."))
    r.register(y(id="pinterest", name="Pinterest", domains=("pinterest.com", "pin.it"), extractors=("pinterest",),
                 status=S.LIMITED, last_verified=T, tool_slug="pinterest-downloader",
                 notes="Production test 2026-12-30: a public video pin passed as MP4 (1440p-360p offered) and MP3. "
                       "A pin.it short link failed (media_unavailable); use full pinterest.com/pin/ links. Video pins only."))
    r.register(y(id="soundcloud", name="SoundCloud", domains=("soundcloud.com",), extractors=("soundcloud",),
                 status=S.LIMITED, last_verified=T, tool_slug="soundcloud-downloader",
                 notes="Production test 2026-12-30: a public track passed as the original stream (M4A) and MP3. Single tracks only; "
                       "playlists not offered. Go+ (paid) and private tracks are refused.", supports_audio=True))
    r.register(y(id="bilibili", name="Bilibili", domains=("bilibili.com", "b23.tv"), extractors=("bili",),
                 status=S.LIMITED, last_verified=T, tool_slug="bilibili-downloader",
                 notes="Production test 2026-12-30: a public video passed as MP4 (720p, 480p, 360p offered without login). Higher qualities need login and are not offered."))
    r.register(y(id="streamable", name="Streamable", domains=("streamable.com",), extractors=("streamable",),
                 status=S.TESTED, last_verified=T, tool_slug="streamable-downloader",
                 notes="Production test 2026-12-30: a public video passed as MP4 (720p, 360p offered). Audio not tested (the test video had none)."))
    r.register(y(id="tumblr", name="Tumblr", domains=("tumblr.com",), extractors=("tumblr",), status=S.EXPERIMENTAL, last_verified=T,
                 tool_slug="tumblr-downloader",
                 notes="Production test 2026-12-30: a public video post failed analysis (extraction_failed). Not offered on mtrends.online."))
    r.register(y(id="linkedin", name="LinkedIn", domains=("linkedin.com",), extractors=("linkedin",), status=S.EXPERIMENTAL,
                 tool_slug="linkedin-downloader",
                 notes="Not live-tested. Public video posts only; most LinkedIn content requires login and is refused."))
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
