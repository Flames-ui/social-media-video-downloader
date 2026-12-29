"""Live platform tests against public, freely accessible content.

Opt-in: MTRENDS_LIVE=1 pytest tests/live -v
Results depend on the network/IP you run from. Record outcomes and dates in
SUPPORTED-PLATFORMS.md and the registry before changing any status.
"""
import os

import pytest

from tests.conftest import ffprobe_json, wait_job

pytestmark = pytest.mark.skipif(os.environ.get("MTRENDS_LIVE") != "1", reason="live tests are opt-in (MTRENDS_LIVE=1)")

CASES = {
    "youtube": ("https://www.youtube.com/watch?v=jNQXAC9IVRw", "video", 19),           # "Me at the zoo"
    "youtube_audio": ("https://www.youtube.com/watch?v=jNQXAC9IVRw", "audio", 19),
    "tiktok": ("https://www.tiktok.com/@scout2015/video/6718335390845095173", "video", 10),
    "dailymotion": ("https://www.dailymotion.com/video/x7tgad0", "video", 87),
    "twitch": ("https://clips.twitch.tv/FaintLightGullWholeWheat", "video", 32),
    "facebook": ("https://www.facebook.com/watch/?v=10153231379946729", "video", 74),
    "instagram": ("https://www.instagram.com/p/BQ0eAlwhDrw/", "video", None),
    "streamable": ("https://streamable.com/dnd1", "video", 61),
    "soundcloud": ("https://soundcloud.com/ethmusic/lostin-powers-she-so-heavy", "audio", 143),
    "direct": ("https://download.samplelib.com/mp4/sample-5s.mp4", "video", 5),
    "youtube_thumbnail": ("https://www.youtube.com/watch?v=jNQXAC9IVRw", "thumbnail", None),
}


@pytest.mark.parametrize("case", list(CASES))
def test_live_download(client, case, tmp_path):
    url, mode, duration = CASES[case]
    body = {"url": url, "mode": mode}
    if mode == "video":
        body["quality"] = "480"
    r = client.post("/api/v1/media/download", json=body)
    assert r.status_code == 202, r.text
    done = wait_job(client, r.json()["data"]["job_id"], timeout=300)
    assert done["status"] == "succeeded", done.get("error")
    out = done["outputs"][0]
    f = tmp_path / out["name"]
    f.write_bytes(client.get(out["download_url"]).content)
    info = ffprobe_json(f)
    types = {s["codec_type"] for s in info["streams"]}
    if mode == "video":
        assert "video" in types
    elif mode == "audio":
        assert types == {"audio"}
    else:
        assert info["streams"][0]["codec_name"] in ("mjpeg", "png", "webp")
    if duration:
        assert abs(float(info["format"]["duration"]) - duration) < 3
    print(f"\nLIVE {case}: {out['filename']} {out['size_bytes']} bytes {sorted(types)}")
