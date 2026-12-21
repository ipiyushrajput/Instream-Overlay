"""XMLTV programme guides, for automation rules that fire at programme starts.

An XMLTV file lists ``<programme start=".." stop=".." channel="id"><title>..</title>``
entries. Guides are fetched on demand and cached for 15 minutes per URL; parsing is
bounded (size cap, standard-library parser with expat's entity-expansion limits).
"""
from __future__ import annotations

import logging
import re
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional

import httpx

log = logging.getLogger("overlay.epg")

CACHE_TTL = 15 * 60
MAX_BYTES = 25 * 1024 * 1024


@dataclass
class Programme:
    channel: str
    start: datetime
    stop: Optional[datetime]
    title: str


@dataclass
class Guide:
    channels: dict          # id -> display name
    programmes: list        # [Programme], sorted by start
    fetched_at: float


_cache: dict[str, Guide] = {}


def parse_time(value: str) -> Optional[datetime]:
    """XMLTV time: ``YYYYMMDDhhmmss`` with an optional ``+hhmm`` offset (UTC if none)."""
    m = re.match(r"^\s*(\d{4})(\d{2})(\d{2})(\d{2})(\d{2})(\d{2})?\s*([+-]\d{4})?", value or "")
    if not m:
        return None
    y, mo, d, h, mi, s, off = m.groups()
    tz = timezone.utc
    if off:
        sign = 1 if off[0] == "+" else -1
        tz = timezone(sign * timedelta(hours=int(off[1:3]), minutes=int(off[3:5])))
    try:
        return datetime(int(y), int(mo), int(d), int(h), int(mi), int(s or 0), tzinfo=tz) \
            .astimezone(timezone.utc)
    except ValueError:
        return None


def parse(text: str) -> Guide:
    root = ET.fromstring(text)
    channels = {}
    for ch in root.iter("channel"):
        cid = ch.get("id") or ""
        name = (ch.findtext("display-name") or cid).strip()
        if cid:
            channels[cid] = name
    progs = []
    for p in root.iter("programme"):
        start = parse_time(p.get("start", ""))
        if start is None:
            continue
        progs.append(Programme(channel=p.get("channel", ""), start=start,
                               stop=parse_time(p.get("stop", "")),
                               title=(p.findtext("title") or "").strip()))
    progs.sort(key=lambda p: p.start)
    return Guide(channels=channels, programmes=progs, fetched_at=time.monotonic())


async def load(http: httpx.AsyncClient, url: str, force: bool = False) -> Guide:
    g = _cache.get(url)
    if g and not force and time.monotonic() - g.fetched_at < CACHE_TTL:
        return g
    async with http.stream("GET", url, timeout=30.0) as resp:
        resp.raise_for_status()
        chunks, size = [], 0
        async for chunk in resp.aiter_bytes():
            size += len(chunk)
            if size > MAX_BYTES:
                raise ValueError("the guide is larger than 25 MB")
            chunks.append(chunk)
    raw = b"".join(chunks)
    if url.endswith(".gz") or raw[:2] == b"\x1f\x8b":
        import gzip
        raw = gzip.decompress(raw)[:MAX_BYTES * 4]
    g = parse(raw.decode("utf-8", errors="replace"))
    _cache[url] = g
    log.info("guide loaded url=%s channels=%d programmes=%d", url, len(g.channels), len(g.programmes))
    return g


def cached(url: str) -> Optional[Guide]:
    return _cache.get(url)


def matches(p: Programme, channel: str, title_match: Optional[str]) -> bool:
    if p.channel != channel:
        return False
    if not title_match:
        return True
    return title_match.lower() in p.title.lower()
