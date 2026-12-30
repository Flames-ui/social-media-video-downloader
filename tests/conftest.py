import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

_TMP = Path(tempfile.mkdtemp(prefix="mtrends-tests-"))
os.environ.update({
    "DATA_DIR": str(_TMP / "data"),
    "SIGNING_SECRET": "test-secret-not-for-production",
    "RATE_LIMIT_PER_MINUTE": "10000",
    "RATE_LIMIT_JOBS_PER_HOUR": "10000",
    "MAX_ACTIVE_JOBS_PER_CLIENT": "50",
    "MAX_CONCURRENT_JOBS": "2",
    "CLEANUP_INTERVAL_SECONDS": "3600",
    "MAX_UPLOAD_MB": "20",
    "LOG_LEVEL": "WARNING",
    # Deterministic resource guards on any CI machine (the lifecycle tests patch them explicitly).
    "MEMORY_LIMIT_MB": "8192",
    "MIN_FREE_DISK_MB": "50",
    "MAX_DOWNLOAD_MB": "500",
})

FFMPEG = shutil.which("ffmpeg") is not None
needs_ffmpeg = pytest.mark.skipif(not FFMPEG, reason="ffmpeg not installed")


def _gen(path: Path, args: list[str]) -> Path:
    if not path.exists():
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *args, str(path)], check=True)
    return path


@pytest.fixture(scope="session")
def fixtures_dir() -> Path:
    d = _TMP / "fixtures"
    d.mkdir(exist_ok=True)
    return d


@pytest.fixture(scope="session")
def video_mp4(fixtures_dir) -> Path:
    """6 s, 640x360, 25 fps H.264 + 1 kHz AAC stereo."""
    return _gen(fixtures_dir / "sample.mp4", ["-f", "lavfi", "-i", "testsrc2=size=640x360:rate=25:duration=6",
                                             "-f", "lavfi", "-i", "sine=frequency=1000:sample_rate=44100:duration=6",
                                             "-ac", "2", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                                             "-c:a", "aac", "-shortest"])


@pytest.fixture(scope="session")
def video_long(fixtures_dir) -> Path:
    """65 s 854x480 clip (for split/WhatsApp/compress/progress tests), kept under the 20 MB test upload cap."""
    return _gen(fixtures_dir / "long.mp4", ["-f", "lavfi", "-i", "testsrc2=size=854x480:rate=30:duration=65",
                                           "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100:duration=65",
                                           "-ac", "2", "-c:v", "libx264", "-preset", "veryfast", "-crf", "28", "-pix_fmt", "yuv420p",
                                           "-c:a", "aac", "-shortest"])


@pytest.fixture(scope="session")
def video_silent(fixtures_dir) -> Path:
    return _gen(fixtures_dir / "silent.webm", ["-f", "lavfi", "-i", "testsrc=size=320x240:rate=15:duration=3",
                                              "-c:v", "libvpx-vp9", "-deadline", "realtime", "-cpu-used", "8"])


@pytest.fixture(scope="session")
def audio_wav(fixtures_dir) -> Path:
    return _gen(fixtures_dir / "tone.wav", ["-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100:duration=4", "-ac", "2"])


@pytest.fixture(scope="session")
def image_png(fixtures_dir) -> Path:
    return _gen(fixtures_dir / "image.png", ["-f", "lavfi", "-i", "testsrc=size=400x300:rate=1", "-frames:v", "1"])


@pytest.fixture()
def client():
    from fastapi.testclient import TestClient

    from mtrends.app import create_app
    from mtrends.security.ratelimit import limiter
    limiter.reset()
    app = create_app()
    with TestClient(app) as c:
        c.app_ref = app
        yield c


def wait_job(client, job_id: str, timeout: float = 120) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        r = client.get(f"/api/v1/jobs/{job_id}")
        assert r.status_code == 200, r.text
        data = r.json()["data"]
        if data["status"] not in ("queued", "running"):
            return data
        time.sleep(0.2)
    raise AssertionError(f"job {job_id} did not finish in {timeout}s")


def ffprobe_json(path: Path) -> dict:
    import json
    out = subprocess.run(["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(path)],
                         capture_output=True, check=True)
    return json.loads(out.stdout)
