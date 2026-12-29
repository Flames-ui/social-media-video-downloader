from functools import lru_cache

from ..config import get_settings
from .base import Storage


@lru_cache(maxsize=1)
def get_storage() -> Storage:
    s = get_settings()
    if s.storage_backend == "s3":
        from .s3 import S3Storage
        return S3Storage(bucket=s.s3_bucket, prefix=s.s3_prefix, endpoint_url=s.s3_endpoint_url, region=s.s3_region,
                         link_ttl=s.download_link_ttl)
    if s.storage_backend == "r2http":
        from .r2http import R2HttpStorage
        return R2HttpStorage(base_url=s.r2_gateway_url, prefix=s.r2_prefix)
    from .local import LocalStorage
    return LocalStorage(s.storage_dir)
