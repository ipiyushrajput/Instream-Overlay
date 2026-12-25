"""S3 storage for overlaid segments, overlay art and proof stills.

On only when ``S3_BUCKET`` is set; otherwise nothing here runs and everything stays
on local disk, as in local development. With it on:

* ``segments/`` is what players fetch, through CloudFront (``CDN_BASE_URL``). The key
  carries a hash of the content, so a URL's bytes never change and can be cached for good.
* ``art/`` and ``proof/`` are private; only this server reads them. The local copy of
  the art is a cache that ffmpeg reads, fetched again whenever it is missing.

All calls block: use ``asyncio.to_thread``, or ``submit`` for fire-and-forget work,
because the event loop is also serving live playlists.
"""
from __future__ import annotations

import hashlib
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Optional

from . import config

log = logging.getLogger("overlay.storage")

# A segment's URL never changes content; S3 expires the object after about a day.
SEGMENT_CACHE = "public, max-age=86400, immutable"
CONTENT_TYPES = {".ts": "video/mp2t", ".png": "image/png", ".jpg": "image/jpeg",
                 ".mp4": "video/mp4", ".mov": "video/quicktime"}

_client = None
_lock = threading.Lock()
_background = ThreadPoolExecutor(max_workers=4, thread_name_prefix="s3")


class StorageError(RuntimeError):
    """An S3 call that failed after its retries."""


def enabled() -> bool:
    return bool(config.S3_BUCKET)


def client():
    global _client
    with _lock:
        if _client is None:
            import boto3
            from botocore.config import Config
            # Credentials: AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY when set, else the
            # instance's IAM role. Short timeouts: a segment is only useful for seconds.
            _client = boto3.client(
                "s3", region_name=config.S3_REGION, endpoint_url=config.S3_ENDPOINT_URL,
                config=Config(connect_timeout=2, read_timeout=5,
                              retries={"total_max_attempts": 3, "mode": "standard"},
                              max_pool_connections=max(16, config.MAX_TRANSCODE_WORKERS + 8)))
        return _client


def _key(*parts) -> str:
    return "/".join([config.S3_PREFIX, *(str(p) for p in parts)])


def _missing(exc: Exception) -> bool:
    code = str((getattr(exc, "response", None) or {}).get("Error", {}).get("Code", ""))
    return code in ("404", "NoSuchKey", "NotFound")


def _put(key: str, path: Path, cache: Optional[str] = None) -> None:
    args = {"Bucket": config.S3_BUCKET, "Key": key,
            "ContentType": CONTENT_TYPES.get(path.suffix.lower(), "application/octet-stream")}
    if cache:
        args["CacheControl"] = cache
    try:
        with path.open("rb") as body:
            client().put_object(Body=body, **args)
    except Exception as exc:  # noqa: BLE001 (botocore's errors have no common base)
        raise StorageError(f"upload to S3 failed: {exc}") from exc


def _get(key: str) -> Optional[bytes]:
    """The object's bytes, or None when there is no such object."""
    try:
        return client().get_object(Bucket=config.S3_BUCKET, Key=key)["Body"].read()
    except Exception as exc:  # noqa: BLE001
        if _missing(exc):
            return None
        raise StorageError(f"read from S3 failed: {exc}") from exc


def _exists(key: str) -> bool:
    try:
        client().head_object(Bucket=config.S3_BUCKET, Key=key)
        return True
    except Exception as exc:  # noqa: BLE001
        if _missing(exc):
            return False
        raise StorageError(f"S3 lookup failed: {exc}") from exc


def _fetch(key: str, dest: Path) -> bool:
    data = _get(key)
    if data is None:
        return False
    dest.parent.mkdir(parents=True, exist_ok=True)
    # A name of its own, then a rename: ffmpeg never opens half a file, and two
    # encodes fetching the same art do not write over each other.
    tmp = dest.with_name(f".{dest.name}.{threading.get_ident()}.part")
    tmp.write_bytes(data)
    tmp.replace(dest)
    return True


def _log_failure(future) -> None:
    exc = future.exception()
    if exc is not None:
        log.warning("%s", exc)


def submit(fn, *args) -> None:
    """Run a storage call in the background; a failure is logged."""
    _background.submit(fn, *args).add_done_callback(_log_failure)


# --- segments ----------------------------------------------------------------

def put_segment(path: Path, channel_id: str, variant_index: int, comp_id: str,
                seq: int) -> str:
    """Upload a transcoded segment and return the URL players fetch it from."""
    digest = hashlib.sha256(path.read_bytes()).hexdigest()[:8]
    key = _key("segments", channel_id, variant_index, comp_id, f"{seq}-{digest}.ts")
    _put(key, path, SEGMENT_CACHE)
    return f"{config.CDN_BASE_URL}/{key}"


def fetch_segment(url: str, dest: Path) -> bool:
    """Copy a published segment back, straight from S3: the CDN may be restricted to
    viewers' networks, which this server is not on."""
    return _fetch(url[len(config.CDN_BASE_URL) + 1:], dest)


# --- overlay art -------------------------------------------------------------

def put_art(filename: str) -> None:
    _put(_key("art", filename), config.UPLOAD_DIR / filename)


def ensure_art(filename: str) -> bool:
    """Make sure the art is on local disk, fetching it from S3 if needed."""
    name = Path(filename).name
    dest = config.UPLOAD_DIR / name
    if dest.exists():
        return True
    if not enabled():
        return False
    found = _fetch(_key("art", name), dest)
    if found:
        log.info("fetched art %s from S3", name)
    return found


def delete_art(filename: str) -> None:
    try:
        client().delete_object(Bucket=config.S3_BUCKET, Key=_key("art", filename))
    except Exception as exc:  # noqa: BLE001
        raise StorageError(f"delete from S3 failed: {exc}") from exc


# --- proof stills ------------------------------------------------------------

def put_proof(path: Path) -> None:
    _put(_key("proof", path.name), path)


def get_proof(overlay_id: str) -> Optional[bytes]:
    return _get(_key("proof", f"{Path(overlay_id).name}.jpg"))


# --- copying what is already here -----------------------------------------------

def upload_if_missing(kind: str, path: Path) -> bool:
    """Upload ``path`` under ``art/`` or ``proof/`` unless it is there. True if sent."""
    key = _key(kind, path.name)
    if _exists(key):
        return False
    _put(key, path)
    return True


# --- health ------------------------------------------------------------------

_health: tuple = (0.0, False, "not checked")


def ping(max_age: float = 60.0) -> tuple[bool, str]:
    """(ok, detail), asking S3 at most once a minute: health is polled often."""
    global _health
    at, ok, detail = _health
    if at and time.monotonic() - at < max_age:
        return ok, detail
    try:
        client().head_bucket(Bucket=config.S3_BUCKET)
        ok, detail = True, f"s3://{config.S3_BUCKET}/{config.S3_PREFIX}"
    except Exception as exc:  # noqa: BLE001
        ok, detail = False, f"s3://{config.S3_BUCKET}: {exc}"
    _health = (time.monotonic(), ok, detail)
    return ok, detail
