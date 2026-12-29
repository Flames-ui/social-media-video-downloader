"""S3 storage against a real S3 HTTP API.

By default this starts moto's S3 server locally (requires `moto[server]`, in requirements-dev.txt).
Point S3_TEST_ENDPOINT / S3_TEST_BUCKET (plus AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY) at a real
bucket (R2, B2, AWS, MinIO) to verify that provider before launch.
"""
from __future__ import annotations

import os
import urllib.parse

import httpx
import pytest

moto_server = pytest.importorskip("moto.server")


@pytest.fixture(scope="module")
def s3_env():
    endpoint = os.environ.get("S3_TEST_ENDPOINT")
    bucket = os.environ.get("S3_TEST_BUCKET", "mtrends-test")
    server = None
    old = {k: os.environ.get(k) for k in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_DEFAULT_REGION")}
    if not endpoint:
        server = moto_server.ThreadedMotoServer(ip_address="127.0.0.1", port=0)
        server.start()
        host, port = server.get_host_and_port()
        endpoint = f"http://{host}:{port}"
        os.environ.update(AWS_ACCESS_KEY_ID="test", AWS_SECRET_ACCESS_KEY="test", AWS_DEFAULT_REGION="us-east-1")
        import boto3
        boto3.client("s3", endpoint_url=endpoint, region_name="us-east-1").create_bucket(Bucket=bucket)
    yield endpoint, bucket
    if server:
        server.stop()
    for k, v in old.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v


def test_s3_roundtrip(s3_env, tmp_path):
    from mtrends.storage.s3 import S3Storage
    endpoint, bucket = s3_env
    st = S3Storage(bucket=bucket, prefix="ci/", endpoint_url=endpoint, region="us-east-1", link_ttl=120)
    assert st.healthy()
    src = tmp_path / "out.mp4"
    payload = os.urandom(3 * 1024 * 1024)
    src.write_bytes(payload)
    assert st.put("job1", src, "out.mp4") == len(payload)
    assert not src.exists()
    assert st.exists("job1", "out.mp4") and not st.exists("job1", "missing.mp4")
    assert st.local_path("job1", "out.mp4") is None

    resp = st.response("job1", "out.mp4", filename="My video.mp4", mime="video/mp4")
    assert resp.status_code in (302, 307)
    url = resp.headers["location"]
    q = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
    assert any(k.lower().startswith("x-amz-") or k == "Signature" for k in q)
    got = httpx.get(url)
    assert got.status_code == 200 and got.content == payload
    assert "attachment" in got.headers.get("content-disposition", "")

    dest = tmp_path / "chain.mp4"
    assert st.fetch_to("job1", "out.mp4", dest) and dest.read_bytes() == payload
    assert not st.fetch_to("job1", "nope.mp4", tmp_path / "x")

    st.delete_job("job1")
    assert not st.exists("job1", "out.mp4")


def test_s3_large_multipart_upload(s3_env, tmp_path):
    from mtrends.storage.s3 import S3Storage
    endpoint, bucket = s3_env
    st = S3Storage(bucket=bucket, prefix="ci/", endpoint_url=endpoint, region="us-east-1")
    src = tmp_path / "big.bin"
    with open(src, "wb") as fh:
        fh.write(os.urandom(20 * 1024 * 1024))  # boto3 switches to multipart above 8 MiB
    assert st.put("job2", src, "big.bin") == 20 * 1024 * 1024
    assert st.exists("job2", "big.bin")
    st.delete_job("job2")
    assert not st.exists("job2", "big.bin")
