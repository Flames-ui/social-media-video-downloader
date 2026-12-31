"""End-to-end processing tests: upload real media, run the job, download the
result and verify it with ffprobe (format, duration, dimensions, codecs)."""
import io
import subprocess
import time
import zipfile

import pytest

from tests.conftest import ffprobe_json, needs_ffmpeg, wait_job

pytestmark = needs_ffmpeg


def _submit(client, path, endpoint, data=None, name=None):
    with open(path, "rb") as fh:
        r = client.post(f"/api/v1/tools/{endpoint}", files={"file": (name or path.name, fh)}, data=data or {})
    assert r.status_code == 202, r.text
    return r.json()["data"]


def _run(client, path, endpoint, data=None, tmp_path=None):
    job = _submit(client, path, endpoint, data)
    assert job["status"] in ("queued", "running")
    done = wait_job(client, job["job_id"])
    assert done["status"] == "succeeded", done
    assert done["progress"] == 1.0
    return done


def _fetch(client, output, tmp_path, name="out"):
    r = client.get(output["download_url"])
    assert r.status_code == 200, r.text
    assert r.headers["content-type"].startswith(output["mime"].split(";")[0])
    assert "attachment" in r.headers["content-disposition"]
    p = tmp_path / f"{name}.{output['name'].rsplit('.', 1)[-1]}"
    p.write_bytes(r.content)
    assert len(r.content) == output["size_bytes"]
    return p


def _streams(info):
    v = next((s for s in info["streams"] if s["codec_type"] == "video"), None)
    a = next((s for s in info["streams"] if s["codec_type"] == "audio"), None)
    return v, a


@pytest.mark.parametrize("fmt,vcodec,acodec", [("mp4", "h264", "aac"), ("webm", "vp9", "opus"), ("mov", "h264", "aac"), ("mkv", "h264", "aac")])
def test_convert_video(client, video_mp4, tmp_path, fmt, vcodec, acodec):
    done = _run(client, video_mp4, "convert", {"format": fmt})
    out = _fetch(client, done["outputs"][0], tmp_path)
    v, a = _streams(ffprobe_json(out))
    assert v["codec_name"] == vcodec and a["codec_name"] == acodec
    assert abs(float(ffprobe_json(out)["format"]["duration"]) - 6) < 0.3


@pytest.mark.parametrize("fmt,codec", [("mp3", "mp3"), ("wav", "pcm_s16le"), ("aac", "aac"), ("flac", "flac"), ("ogg", "vorbis")])
def test_convert_audio(client, audio_wav, tmp_path, fmt, codec):
    done = _run(client, audio_wav, "convert", {"format": fmt})
    out = _fetch(client, done["outputs"][0], tmp_path)
    info = ffprobe_json(out)
    _, a = _streams(info)
    assert a["codec_name"] == codec
    assert abs(float(info["format"]["duration"]) - 4) < 0.2


def test_convert_silent_video(client, video_silent, tmp_path):
    done = _run(client, video_silent, "convert", {"format": "mp4"})
    v, a = _streams(ffprobe_json(_fetch(client, done["outputs"][0], tmp_path)))
    assert v["codec_name"] == "h264" and a is None


def test_audio_extract_mp3(client, video_mp4, tmp_path):
    done = _run(client, video_mp4, "audio-extract", {"format": "mp3", "bitrate": "192"})
    info = ffprobe_json(_fetch(client, done["outputs"][0], tmp_path))
    v, a = _streams(info)
    assert v is None and a["codec_name"] == "mp3"
    assert 180_000 <= int(info["format"]["bit_rate"]) <= 200_000


def test_audio_extract_rejects_silent_video(client, video_silent):
    done = wait_job(client, _submit(client, video_silent, "audio-extract")["job_id"])
    assert done["status"] == "failed" and done["error"]["code"] == "invalid_parameter"


def test_compress_target_size(client, video_long, tmp_path):
    done = _run(client, video_long, "compress", {"target_mb": "2", "max_height": "360"})
    out = _fetch(client, done["outputs"][0], tmp_path)
    info = ffprobe_json(out)
    v, _ = _streams(info)
    assert v["height"] == 360
    assert out.stat().st_size < 2.3 * 1024 * 1024  # within ~15% of target (2-pass not used)


def test_trim_video(client, video_mp4, tmp_path):
    done = _run(client, video_mp4, "trim", {"start": "1.5", "end": "4"})
    info = ffprobe_json(_fetch(client, done["outputs"][0], tmp_path))
    assert abs(float(info["format"]["duration"]) - 2.5) < 0.15


def test_trim_audio_keeps_format(client, audio_wav, tmp_path):
    done = _run(client, audio_wav, "trim", {"start": "1", "end": "2"})
    out = _fetch(client, done["outputs"][0], tmp_path)
    assert out.suffix == ".wav"
    assert abs(float(ffprobe_json(out)["format"]["duration"]) - 1) < 0.05


def test_trim_invalid_window_fails_cleanly(client, video_mp4):
    done = wait_job(client, _submit(client, video_mp4, "trim", {"start": "10"})["job_id"])
    assert done["status"] == "failed" and done["error"]["code"] == "invalid_parameter"


def test_crop(client, video_mp4, tmp_path):
    done = _run(client, video_mp4, "crop", {"x": "100", "y": "50", "width": "320", "height": "200"})
    v, _ = _streams(ffprobe_json(_fetch(client, done["outputs"][0], tmp_path)))
    assert (v["width"], v["height"]) == (320, 200)


def test_crop_out_of_bounds(client, video_mp4):
    done = wait_job(client, _submit(client, video_mp4, "crop", {"x": "500", "y": "0", "width": "320", "height": "200"})["job_id"])
    assert done["status"] == "failed" and "exceeds" in done["error"]["message"]


def test_resize(client, video_mp4, tmp_path):
    done = _run(client, video_mp4, "resize", {"width": "320"})
    v, _ = _streams(ffprobe_json(_fetch(client, done["outputs"][0], tmp_path)))
    assert (v["width"], v["height"]) == (320, 180)


def test_rotate(client, video_mp4, tmp_path):
    done = _run(client, video_mp4, "rotate", {"degrees": "90"})
    v, _ = _streams(ffprobe_json(_fetch(client, done["outputs"][0], tmp_path)))
    assert (v["width"], v["height"]) == (360, 640)


def test_merge_videos(client, video_mp4, video_silent, tmp_path):
    with open(video_mp4, "rb") as a, open(video_silent, "rb") as b:
        r = client.post("/api/v1/tools/merge", files=[("files", ("a.mp4", a)), ("files", ("b.webm", b))], data={"kind": "video"})
    assert r.status_code == 202, r.text
    done = wait_job(client, r.json()["data"]["job_id"])
    assert done["status"] == "succeeded", done
    info = ffprobe_json(_fetch(client, done["outputs"][0], tmp_path))
    assert abs(float(info["format"]["duration"]) - 9) < 0.4
    v, a = _streams(info)
    assert (v["width"], v["height"]) == (640, 360) and a is not None


def test_merge_audio(client, audio_wav, video_mp4, tmp_path):
    with open(audio_wav, "rb") as a, open(video_mp4, "rb") as b:
        r = client.post("/api/v1/tools/merge", files=[("files", ("a.wav", a)), ("files", ("b.mp4", b))], data={"kind": "audio", "format": "mp3"})
    done = wait_job(client, r.json()["data"]["job_id"])
    assert done["status"] == "succeeded", done
    info = ffprobe_json(_fetch(client, done["outputs"][0], tmp_path))
    assert abs(float(info["format"]["duration"]) - 10) < 0.3


def test_merge_needs_two_files(client, video_mp4):
    with open(video_mp4, "rb") as a:
        r = client.post("/api/v1/tools/merge", files=[("files", ("a.mp4", a))])
    assert r.status_code == 422


@pytest.mark.parametrize("fmt", ["jpg", "png", "webp"])
def test_thumbnail(client, video_mp4, tmp_path, fmt):
    done = _run(client, video_mp4, "thumbnail", {"at": "2", "format": fmt, "width": "320"})
    v, _ = _streams(ffprobe_json(_fetch(client, done["outputs"][0], tmp_path)))
    assert v["width"] == 320


def test_frames_zip(client, video_mp4, tmp_path):
    done = _run(client, video_mp4, "frames", {"every_seconds": "2", "max_frames": "10"})
    out = _fetch(client, done["outputs"][0], tmp_path)
    names = zipfile.ZipFile(out).namelist()
    assert len(names) == 3 and all(n.endswith(".jpg") for n in names)
    assert done["meta"]["frame_count"] == 3


def test_gif(client, video_mp4, tmp_path):
    done = _run(client, video_mp4, "gif", {"start": "1", "duration": "2", "fps": "10", "width": "240"})
    out = _fetch(client, done["outputs"][0], tmp_path)
    assert out.read_bytes()[:6] == b"GIF89a"
    v, _ = _streams(ffprobe_json(out))
    assert v["codec_name"] == "gif" and v["width"] == 240


def test_normalize(client, audio_wav, tmp_path):
    done = _run(client, audio_wav, "normalize", {"format": "wav", "target_lufs": "-16"})
    _, a = _streams(ffprobe_json(_fetch(client, done["outputs"][0], tmp_path)))
    assert a["codec_name"] == "pcm_s16le"


def test_split(client, video_long, tmp_path):
    done = _run(client, video_long, "split", {"clip_seconds": "30"})
    z = zipfile.ZipFile(_fetch(client, done["outputs"][0], tmp_path))
    assert len(z.namelist()) == 3
    z.extractall(tmp_path / "clips")
    durations = [float(ffprobe_json(tmp_path / "clips" / n)["format"]["duration"]) for n in sorted(z.namelist())]
    assert all(d <= 30.2 for d in durations) and abs(sum(durations) - 65) < 0.6, durations


def test_whatsapp_pack(client, video_long, tmp_path):
    done = _run(client, video_long, "whatsapp")
    names = {o["name"].split(".")[0] for o in done["outputs"]}
    assert names == {"whatsapp", "status_clips", "audio"}
    wa = next(o for o in done["outputs"] if o["name"].startswith("whatsapp"))
    assert wa["under_16mb"] is True and wa["size_bytes"] < 16 * 1024 * 1024


def test_image_convert(client, image_png, tmp_path):
    done = _run(client, image_png, "image", {"format": "webp", "width": "200"})
    out = _fetch(client, done["outputs"][0], tmp_path)
    assert out.read_bytes()[8:12] == b"WEBP"


def test_inspect(client, video_mp4):
    with open(video_mp4, "rb") as fh:
        r = client.post("/api/v1/tools/inspect", files={"file": ("x.mp4", fh)})
    d = r.json()["data"]
    assert d["video_codec"] == "h264" and d["audio_codec"] == "aac"
    assert (d["width"], d["height"], d["fps"]) == (640, 360, 25.0)
    assert d["aspect_ratio"] == "16:9" and d["audio_channels"] == 2
    assert abs(d["duration"] - 6) < 0.1 and d["size_bytes"] > 0 and d["bitrate"] > 0


def test_inspect_streams_and_tags(client, video_mp4, tmp_path):
    tagged = tmp_path / "tagged.mp4"
    long_title = "T" * 500 + "\x07"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(video_mp4), "-c", "copy", "-metadata", f"title={long_title}",
                    "-metadata", "artist=MTrends Test", "-metadata:s:a:0", "language=eng", str(tagged)], check=True)
    with open(tagged, "rb") as fh:
        d = client.post("/api/v1/tools/inspect", files={"file": ("t.mp4", fh)}).json()["data"]
    assert d["stream_count"] == 2 and d["format_long"] == "QuickTime / MOV"
    v, a = d["streams"]
    assert (v["type"], v["codec"], v["width"], v["height"], v["fps"], v["pix_fmt"]) == ("video", "h264", 640, 360, 25.0, "yuv420p")
    assert (a["type"], a["codec"], a["channels"], a["sample_rate"], a["language"]) == ("audio", "aac", 2, 44100, "eng")
    assert d["tags"]["artist"] == "MTrends Test"
    assert len(d["tags"]["title"]) == 300 and "\x07" not in d["tags"]["title"]


def test_inspect_audio_only(client, audio_wav):
    with open(audio_wav, "rb") as fh:
        d = client.post("/api/v1/tools/inspect", files={"file": ("a.wav", fh)}).json()["data"]
    assert d["width"] is None and d["fps"] is None and d["stream_count"] == 1
    assert d["streams"][0]["type"] == "audio" and d["streams"][0]["sample_rate"] == 44100


def test_job_outputs_do_not_carry_inspector_details(client, video_mp4):
    from mtrends.media.ffmpeg import probe
    import asyncio
    info = asyncio.run(probe(video_mp4))
    assert "streams" not in info.to_dict() and "tags" not in info.to_dict()
    assert info.inspect_dict()["streams"]


def test_fake_media_rejected(client, tmp_path):
    fake = tmp_path / "x.mp4"
    fake.write_bytes(b"<?php system($_GET['c']); ?>" * 10)
    with open(fake, "rb") as fh:
        r = client.post("/api/v1/tools/convert", files={"file": ("x.mp4", fh)}, data={"format": "mp4"})
    assert r.status_code == 415 and r.json()["error"]["code"] == "invalid_file"


def test_disallowed_extension(client, tmp_path):
    f = tmp_path / "a.exe"
    f.write_bytes(b"MZ" + b"\0" * 100)
    with open(f, "rb") as fh:
        r = client.post("/api/v1/tools/inspect", files={"file": ("a.exe", fh)})
    assert r.status_code == 415


def test_upload_size_limit_streamed(client, tmp_path):
    big = tmp_path / "big.mp4"
    big.write_bytes(b"\0\0\0\x18ftypmp42" + b"\0" * (21 * 1024 * 1024))
    with open(big, "rb") as fh:
        r = client.post("/api/v1/tools/inspect", files={"file": ("big.mp4", fh)})
    assert r.status_code == 413


def test_wrong_media_type_for_tool(client, audio_wav):
    with open(audio_wav, "rb") as fh:
        r = client.post("/api/v1/tools/gif", files={"file": ("a.wav", fh)})
    assert r.status_code == 415


def test_invalid_params_rejected(client, video_mp4):
    # Invalid options are rejected before any job is created (no wasted upload processing).
    with open(video_mp4, "rb") as fh:
        r = client.post("/api/v1/tools/rotate", files={"file": ("a.mp4", fh)}, data={"degrees": "45"})
    assert r.status_code == 422 and r.json()["error"]["code"] == "invalid_parameter"
    for endpoint, data in [("normalize", {"format": "exe"}), ("audio-extract", {"format": "mp3", "bitrate": "77"}),
                           ("frames", {"max_frames": "0"}), ("thumbnail", {"format": "bmp"}), ("gif", {"duration": "99"}),
                           ("split", {"clip_seconds": "1"}), ("trim", {"start": "5", "end": "2"}),
                           ("compress", {"quality": "ultra"}), ("image", {"quality": "0"})]:
        with open(video_mp4, "rb") as fh:
            r = client.post(f"/api/v1/tools/{endpoint}", files={"file": ("a.mp4", fh)}, data=data)
        assert r.status_code == 422, (endpoint, r.text)
    r = client.post("/api/v1/tools/convert", files={"file": ("a.mp4", open(video_mp4, "rb"))}, data={"format": "exe"})
    assert r.status_code == 422


def test_range_request(client, video_mp4):
    done = _run(client, video_mp4, "convert", {"format": "mp4"})
    url = done["outputs"][0]["download_url"]
    r = client.get(url, headers={"Range": "bytes=0-99"})
    assert r.status_code == 206 and len(r.content) == 100
    assert r.headers["content-range"].startswith("bytes 0-99/")
    assert r.headers.get("accept-ranges") == "bytes"


def test_download_requires_valid_token(client, video_mp4):
    done = _run(client, video_mp4, "thumbnail")
    jid = done["job_id"]
    name = done["outputs"][0]["name"]
    assert client.get(f"/api/v1/jobs/{jid}/download", params={"output": name, "token": "1.bad"}).status_code == 404
    assert client.get(f"/api/v1/jobs/{jid}/download", params={"output": name}).status_code == 422
    assert client.get(f"/api/v1/jobs/{jid}/download", params={"output": "../../jobs.sqlite3", "token": done["outputs"][0]["token"]}).status_code == 404


def test_chaining_previous_output(client, video_mp4, tmp_path):
    first = _run(client, video_mp4, "trim", {"start": "0", "end": "3"})
    o = first["outputs"][0]
    r = client.post("/api/v1/tools/audio-extract", data={"source_job_id": first["job_id"], "source_output": o["name"],
                                                          "source_token": o["token"], "format": "wav"})
    assert r.status_code == 202, r.text
    done = wait_job(client, r.json()["data"]["job_id"])
    info = ffprobe_json(_fetch(client, done["outputs"][0], tmp_path))
    assert abs(float(info["format"]["duration"]) - 3) < 0.15
    bad = client.post("/api/v1/tools/audio-extract", data={"source_job_id": first["job_id"], "source_output": o["name"], "source_token": "1.x"})
    assert bad.status_code == 404


def test_progress_is_reported_from_ffmpeg(client, video_long):
    job = _submit(client, video_long, "convert", {"format": "webm"})
    seen = set()
    deadline = time.time() + 120
    while time.time() < deadline:
        d = client.get(f"/api/v1/jobs/{job['job_id']}").json()["data"]
        if d["progress"] is not None:
            seen.add(round(d["progress"], 2))
        if d["status"] not in ("queued", "running"):
            break
        time.sleep(0.1)
    assert d["status"] == "succeeded"
    intermediate = {p for p in seen if 0 < p < 1}
    assert intermediate, f"no intermediate progress observed: {seen}"
