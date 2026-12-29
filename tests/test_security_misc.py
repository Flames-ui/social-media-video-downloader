import time
from pathlib import Path

import pytest

from mtrends.errors import InvalidFile, RateLimited
from mtrends.security.files import check_signature, clean_title, safe_child, sniff_family
from mtrends.security.ratelimit import SlidingWindowLimiter
from mtrends.security.signing import make_token, verify_token


def test_signatures(video_mp4, audio_wav, image_png, video_silent, tmp_path):
    assert check_signature(video_mp4) == "video"
    assert check_signature(audio_wav) == "audio"
    assert check_signature(image_png) == "image"
    assert check_signature(video_silent) == "video"
    fake = tmp_path / "evil.mp4"
    fake.write_text("#!/bin/sh\nrm -rf /\n")
    with pytest.raises(InvalidFile):
        check_signature(fake)
    assert sniff_family(b"<html>") is None


@pytest.mark.parametrize("name", ["../etc/passwd", "..", ".hidden", "a/b", "a\\b", "", "x" * 200, "file\x00.mp4"])
def test_safe_child_rejects_traversal(tmp_path, name):
    with pytest.raises(InvalidFile):
        safe_child(tmp_path, name)


def test_safe_child_ok(tmp_path):
    assert safe_child(tmp_path, "media.mp4") == (tmp_path / "media.mp4").resolve()


def test_clean_title():
    assert clean_title('My "Video" / ../../etc: 2026!') == "My_Video_etc_2026"
    assert clean_title(None) == "mtrends-media"
    assert clean_title("日本語") == "mtrends-media"
    assert len(clean_title("a" * 500)) == 80


def test_signed_tokens():
    tok, exp = make_token("s", "job1", "media.mp4", 60)
    assert verify_token("s", "job1", "media.mp4", tok)
    assert not verify_token("s", "job2", "media.mp4", tok)
    assert not verify_token("s", "job1", "other.mp4", tok)
    assert not verify_token("other-secret", "job1", "media.mp4", tok)
    assert not verify_token("s", "job1", "media.mp4", "garbage")
    expired, _ = make_token("s", "job1", "media.mp4", -5)
    assert not verify_token("s", "job1", "media.mp4", expired)


def test_rate_limiter_window():
    lim = SlidingWindowLimiter()
    for _ in range(3):
        lim.hit("a", 3, 0.5)
    with pytest.raises(RateLimited) as e:
        lim.hit("a", 3, 0.5)
    assert e.value.details["retry_after"] >= 1
    lim.hit("b", 3, 0.5)  # other client unaffected
    time.sleep(0.55)
    lim.hit("a", 3, 0.5)
