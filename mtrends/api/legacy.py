"""Backwards-compatible routes from the original ReelsDown main.py.

Same paths, parameters and response shapes as before, now running through the
SSRF checks, platform registry, size limits, timeouts and cleanup of the new
engine. Behaviour changes are listed in CHANGELOG.md. Disable with
ENABLE_LEGACY_ROUTES=false once the frontend uses /api/v1.
"""
from __future__ import annotations

import asyncio
import json
import logging
import random
import shutil
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from typing import List, Optional

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel
from starlette.background import BackgroundTask

from ..config import get_settings
from ..errors import AppError
from ..media.verify import verify_download
from ..platforms.base import DownloadRequest
from ..platforms.registry import registry
from ..security.files import clean_title
from ..security.ratelimit import job_rate_limit, rate_limit
from ..security.urls import validate_public_url
from ..storage.local import content_disposition

router = APIRouter(tags=["legacy"], include_in_schema=True)


def _http(exc: AppError) -> HTTPException:
    return HTTPException(status_code=exc.status_code, detail=exc.message)


class VideoAnalysisRequest(BaseModel):
    url: str
    user_id: Optional[str] = None


class VideoAnalysisResponse(BaseModel):
    success: bool
    video_url: Optional[str] = None
    title: Optional[str] = None
    description: Optional[str] = None
    summary: Optional[str] = None
    tags: Optional[List[str]] = None
    duration: Optional[int] = None
    thumbnail: Optional[str] = None
    download_url: Optional[str] = None
    error: Optional[str] = None


WWE_RSS_FEEDS = [
    "https://www.youtube.com/feeds/videos.xml?channel_id=UCJ5v_MCY6GNUBTO8-D3XoAg",
    "https://www.youtube.com/feeds/videos.xml?channel_id=UCFgpoFswJFyJCXzB4L3VQ_w",
    "https://www.youtube.com/feeds/videos.xml?channel_id=UCjC7hBxJC6k9YlNhY6Yy4ZQ",
    "https://www.youtube.com/feeds/videos.xml?channel_id=UCaiNqY7UhE4jdpB6zrHkTOg",
    "https://www.youtube.com/feeds/videos.xml?channel_id=UCzFdx53syVlYlZZL2zVhROg",
    "https://www.youtube.com/feeds/videos.xml?channel_id=UCtTMN8Gg7SHM0IrnCJZJgYg",
    "https://www.youtube.com/feeds/videos.xml?channel_id=UCz3H0IC_kU5V3B4cV1V1y5g",
    "https://www.youtube.com/feeds/videos.xml?channel_id=UCVjYtUoy3Fy7TaZY4iFiG1w",
    "https://www.youtube.com/feeds/videos.xml?channel_id=UCrD2TNR6cH9nB2g3nGVEp5A",
    "https://www.youtube.com/feeds/videos.xml?channel_id=UCtC0NgR0wG3m3pH8q5LwZ5w",
    "https://www.youtube.com/feeds/videos.xml?channel_id=UCAeEAtK6hvmVnZxwMPhHkBg",
]
AEW_RSS_FEEDS = ["https://www.youtube.com/feeds/videos.xml?channel_id=UCFN4JkGP_bVhAdBsoV9xftA"]
KNOWN_WRESTLERS = ["Oba Femi", "Roman Reigns", "Cody Rhodes", "Rhea Ripley", "Bianca Belair", "Seth Rollins", "LA Knight",
                   "Logan Paul", "Bayley", "Iyo Sky", "Sami Zayn", "Kevin Owens", "Drew McIntyre", "CM Punk", "Darby Allin",
                   "MJF", "Toni Storm", "Will Ospreay", "Kenny Omega", "The Rock", "John Cena"]


def extract_wrestler_from_title(title: str, uploader: str) -> str:
    for w in KNOWN_WRESTLERS:
        if w.lower() in (title or "").lower() or w.lower() in (uploader or "").lower():
            return w
    return uploader


async def fetch_single_rss(client: httpx.AsyncClient, feed_url: str, platform: str) -> List[dict]:
    """Fixed, server-defined YouTube feeds (no user input). Parsing unchanged."""
    videos: list[dict] = []
    try:
        resp = await client.get(feed_url)
        resp.raise_for_status()
        if len(resp.content) > 5 * 1024 * 1024:
            return videos
        if b"<!DOCTYPE" in resp.content[:2048] or b"<!ENTITY" in resp.content:
            return videos  # Atom feeds never need DTDs; refuse entity-expansion payloads
        root = ET.fromstring(resp.content)  # nosec B314 - fixed YouTube feeds, DTD/entities rejected above
        for entry in root.findall(".//{*}entry"):
            try:
                id_elem = entry.find(".//{*}videoId")
                if id_elem is None or not id_elem.text:
                    continue
                vid = id_elem.text
                title_elem = entry.find(".//{*}title")
                title = title_elem.text if title_elem is not None and title_elem.text else "Wrestling Video"
                thumb = entry.find(".//{*}thumbnail")
                desc = entry.find(".//{*}description")
                stats = entry.find(".//{*}statistics")
                author = entry.find(".//{*}author/{*}name")
                pub = entry.find(".//{*}published")
                uploader = author.text if author is not None and author.text else platform.upper()
                videos.append({
                    "id": f"yt-{vid}", "platform": "youtube", "original_id": vid, "original_title": title,
                    "original_description": (desc.text or "")[:500] if desc is not None else "",
                    "thumbnail": thumb.get("url") if thumb is not None else "",
                    "video_url": f"https://www.youtube.com/watch?v={vid}", "uploader": uploader,
                    "wrestler": extract_wrestler_from_title(title, uploader),
                    "duration": 0,  # YouTube RSS does not publish duration; 0 means unknown (unchanged behaviour)
                    "view_count": int(stats.get("views", 0)) if stats is not None else 0,
                    "upload_timestamp": pub.text if pub is not None else None,
                    "platform_category": platform,
                })
            except (ValueError, AttributeError):
                continue
    except (httpx.HTTPError, ET.ParseError) as exc:
        logging.getLogger("mtrends.legacy").info("RSS fetch failed for %s: %s", feed_url, type(exc).__name__)
    return videos


def generate_viral_metadata(original_title: str) -> tuple:
    """Template-based (NOT AI) title/description helper kept for the old client."""
    title = original_title[:60]
    hook = random.choice(["You Won't Believe What Happens Next!", "This Will Change Everything You Know!",
                          "Must Watch - Incredible Moments!", "The Best Moments You've Ever Seen!",
                          "This Video Will Blow Your Mind!"])
    description = f"{original_title}\n\n🔥 Don't forget to like, share, and subscribe for more!\n\n#viral #trending #mustwatch #incredible #amazing"
    return f"{title} | {hook}", description, f"In this video: {original_title[:200]}", \
        ["viral", "trending", "mustwatch", "incredible", "amazing", "youtube", "video"]


async def _resolve(url: str):
    try:
        u = await validate_public_url(url)
        return u, registry.resolve(u)
    except AppError as exc:
        raise _http(exc)


@router.get("/info", dependencies=[Depends(job_rate_limit)])
async def get_video_info(url: str = Query(..., max_length=2048)):
    u, adapter = await _resolve(url)
    try:
        m = await adapter.analyze(u)
    except AppError as exc:
        raise _http(exc)
    return {"title": m.title or "Unknown", "thumbnail": m.thumbnail or "", "description": (m.description or "")[:500],
            "duration": m.duration or 0, "uploader": m.uploader or "", "view_count": m.view_count or 0,
            "like_count": m.like_count or 0, "platform": m.extractor or adapter.id}


async def _noop_progress(*_args) -> None:
    return None


LEGACY_FORMATS = {"best": "best", "hd": "720", "sd": "480", "audio": "audio",
                  "best[height<=360]": "360", "best[height<=720]": "720", "best[height<=1080]": "1080"}


@router.get("/download", dependencies=[Depends(job_rate_limit)])
async def download_video(request: Request, url: str = Query(..., max_length=2048), format: str = Query("best", max_length=40)):
    """Synchronous download kept for old clients. Prefer POST /api/v1/media/download."""
    u, adapter = await _resolve(url)
    mapped = LEGACY_FORMATS.get(format)
    if mapped is None:
        raise HTTPException(status_code=400, detail="Unsupported format. Use best, hd, sd, audio, or best[height<=N] for 360/720/1080.")
    mgr = request.app.state.jobs
    if mgr.store.count_active() >= get_settings().max_concurrent_jobs + get_settings().max_queued_jobs:
        raise HTTPException(status_code=503, detail="The server is busy. Please try again shortly.")
    work = mgr.prepare_dir()
    req = DownloadRequest(url=u, mode="audio" if mapped == "audio" else "video", quality="best" if mapped in ("best", "audio") else mapped,
                          audio_format="mp3")
    try:
        async with mgr._sem:  # share the global concurrency limit with v1 jobs
            res = await asyncio.wait_for(
                adapter.download(req, work, on_progress=_noop_progress, cancel_event=asyncio.Event()),
                timeout=get_settings().job_timeout_seconds)
    except AppError as exc:
        shutil.rmtree(work, ignore_errors=True)
        raise _http(exc)
    except asyncio.TimeoutError:
        shutil.rmtree(work, ignore_errors=True)
        raise HTTPException(status_code=504, detail="Download took too long.")
    except BaseException:
        shutil.rmtree(work, ignore_errors=True)
        raise
    try:
        await verify_download(res.path, req.mode)
    except AppError as exc:
        shutil.rmtree(work, ignore_errors=True)
        raise _http(exc)
    filename = f"{clean_title(res.title, 50)}.{res.ext}"
    return FileResponse(res.path, media_type=res.mime, headers={"Content-Disposition": content_disposition(filename)},
                        background=BackgroundTask(shutil.rmtree, work, True))


@router.get("/fetch/raw", dependencies=[Depends(rate_limit)])
async def fetch_raw_videos():
    async with httpx.AsyncClient(timeout=20.0, follow_redirects=False, trust_env=False) as client:
        results = await asyncio.gather(*[fetch_single_rss(client, f, "wwe") for f in WWE_RSS_FEEDS],
                                       *[fetch_single_rss(client, f, "aew") for f in AEW_RSS_FEEDS])
    videos = [v for r in results for v in r]
    state_file = get_settings().data_dir / "fetch_state.json"
    try:
        state = json.loads(state_file.read_text()) if state_file.exists() else {}
    except (OSError, ValueError):
        state = {}
    state.update({"last_fetch": datetime.now(timezone.utc).isoformat(), "total_fetched": len(videos)})
    try:
        state_file.write_text(json.dumps(state))
    except OSError:
        pass
    return {"success": True, "videos": videos, "total": len(videos)}


@router.get("/preview", dependencies=[Depends(job_rate_limit)])
async def get_preview_url(url: str = Query(..., max_length=2048)):
    """Returns a direct, short-lived platform media URL when one exists (progressive formats only)."""
    u, adapter = await _resolve(url)
    try:
        m = await adapter.analyze(u)
    except AppError as exc:
        raise _http(exc)
    # A playable direct URL is only meaningful for yt-dlp extractions; re-extract via yt-dlp info.
    video_url = ""
    if hasattr(adapter, "_extract"):
        try:
            info = await asyncio.to_thread(adapter._extract, u)  # type: ignore[attr-defined]
            prog = [f for f in (info.get("formats") or []) if f.get("vcodec") not in (None, "none")
                    and f.get("acodec") not in (None, "none") and f.get("protocol", "").startswith("http") and f.get("ext") == "mp4"]
            video_url = (prog[-1]["url"] if prog else info.get("url")) or ""
        except AppError:
            video_url = ""
    return {"video_url": video_url, "thumbnail": m.thumbnail or "", "title": m.title}


@router.post("/api/video/analyze", response_model=VideoAnalysisResponse)
async def analyze_video(body: VideoAnalysisRequest, request: Request):
    """Old contract: starts a real download and returns metadata immediately.

    Changed: ``video_url`` no longer leaks a server filesystem path (now the
    job status URL), and ``download_url`` is a signed link that becomes valid
    once the job finishes. Poll ``video_url`` for progress.
    """
    try:
        job_rate_limit(request)
        u = await validate_public_url(body.url)
        adapter = registry.resolve(u)
        meta = await adapter.analyze(u)
    except AppError as exc:
        return VideoAnalysisResponse(success=False, error=exc.message)
    from .v1 import download as v1_download
    from .schemas import DownloadRequestModel
    try:
        resp = await v1_download(DownloadRequestModel(url=u), request, request.app.state.jobs)
    except AppError as exc:
        return VideoAnalysisResponse(success=False, error=exc.message)
    job = json.loads(resp.body)["data"]
    title, description, summary, tags = generate_viral_metadata(meta.title or "video")
    from ..security.signing import make_token
    s = get_settings()
    token, _ = make_token(s.signing_secret, job["job_id"], "media.mp4", s.download_link_ttl)
    from .views import api_base
    return VideoAnalysisResponse(success=True, video_url=job["status_url"],
                                 download_url=f"{api_base(request)}/api/video/download-file/{job['job_id']}?token={token}",
                                 title=title, description=description, summary=summary, tags=tags,
                                 duration=int(meta.duration or 0), thumbnail=meta.thumbnail or "")


@router.get("/api/video/download-file/{uid}")
async def download_video_file(uid: str, request: Request, token: Optional[str] = Query(None, max_length=200)):
    from ..security.signing import verify_token
    from ..storage import get_storage
    mgr = request.app.state.jobs
    try:
        job = mgr.get(uid)
    except AppError:
        raise HTTPException(status_code=404, detail="Video not found")
    if job.status in ("queued", "running"):
        raise HTTPException(status_code=425, detail="Video is still being prepared. Try again shortly.")
    if job.status != "succeeded" or not job.outputs:
        raise HTTPException(status_code=404, detail="Video not found")
    out = job.outputs[0]
    # token was signed for "media.mp4" at request time; accept it for the actual output of that job
    s = get_settings()
    if not token or not (verify_token(s.signing_secret, uid, "media.mp4", token) or verify_token(s.signing_secret, uid, out["name"], token)):
        raise HTTPException(status_code=404, detail="Video not found")
    return await asyncio.to_thread(get_storage().response, uid, out["name"], filename=out["filename"], mime=out["mime"])
