"""Which variant ad markers are read from, and the endpoints that show them."""
import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from app import main, manifest
from app.models import Channel, VariantInfo
from app.store import store


def media(tags=()):
    now = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(seconds=60)
    lines = ["#EXT-X-TARGETDURATION:6", "#EXT-X-MEDIA-SEQUENCE:0"]
    for i in range(10):
        lines += (list(tags) if i == 4 else []) + [
            f"#EXT-X-PROGRAM-DATE-TIME:{(now + timedelta(seconds=6 * i)).isoformat()}", "#EXTINF:6,", f"{i}.ts"]
    return manifest.parse_media("\n".join(lines), "http://o/")


@pytest.fixture
def ch(monkeypatch):
    c = Channel(id="adsrc", name="c", master_url="m", variants=[
        VariantInfo(index=i, inf_line="", origin_uri=f"v{i}") for i in range(3)])
    store.add_channel(c)
    main._forget_ads(c.id)
    c.__dict__["fetched"] = []
    c.__dict__["tags"] = {}

    async def get(cid, uri, fresh=False):
        c.__dict__["fetched"].append(uri)
        return media(c.__dict__["tags"].get(uri, ()))

    monkeypatch.setattr(main, "_channel_media", get)
    yield c
    main._forget_ads(c.id)
    store.delete_channel(c.id)


def tick(ch):
    async def go():
        t = main._tracker(ch.id)
        t.ingest(await main._ad_playlist(ch, t, await main._channel_media(ch.id, "v0")))
        return t
    return asyncio.run(go())


def test_markers_only_in_another_variant_are_found(ch):
    ch.__dict__["tags"] = {"v2": ["#EXT-X-CUE-OUT:30"]}
    assert len(tick(ch).breaks) == 1 and main._ad_variant[ch.id] == 2
    ch.__dict__["fetched"].clear()
    tick(ch)
    assert ch.__dict__["fetched"] == ["v0", "v2"]


def test_the_others_are_not_asked_every_time(ch):
    tick(ch), tick(ch)
    assert ch.__dict__["fetched"].count("v1") == 1
    main._forget_ads(ch.id)
    ch.__dict__["tags"] = {"v0": ["#EXT-X-CUE-OUT:30"]}
    ch.__dict__["fetched"].clear()
    tick(ch)
    assert ch.__dict__["fetched"] == ["v0"]


def test_endpoints(ch, monkeypatch):
    ch.__dict__["tags"] = {"v0": ["#EXT-X-CUE-OUT:30", "#EXT-X-MY-AD-START:x"]}
    b = tick(ch).breaks[0]
    out = asyncio.run(main.list_ad_markers(ch.id))
    assert [(m["tag"], m["ad_break"]) for m in out["markers"]] == [
        ("#EXT-X-CUE-OUT:30", b.id), ("#EXT-X-MY-AD-START:x", b.id)]
    assert out["markers"][1]["read_as"] == "not recognised"
    # A saved row the tracker no longer agrees with is not shown beside its own picture.
    row = lambda i, t: {"id": i, "start": t.isoformat(), "end": None, "source": "s",  # noqa: E731
                        "planned_duration": None, "closed_by": None, "duration": None}
    old = b.start - timedelta(hours=3)
    monkeypatch.setattr(main.db, "load_ad_breaks", lambda *a, **k: [row("stale", b.start), row("old", old)])
    got = asyncio.run(main.list_ad_breaks(ch.id))
    assert [g["id"] for g in got] == [b.id, "old"]
    assert got[1]["effective_end"] == (old + timedelta(minutes=10)).isoformat()
