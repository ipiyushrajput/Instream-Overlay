"""Delivery tracking: aired/skipped segments, hits, impressions, persistence shape."""
import asyncio
from datetime import datetime, timezone

from app.models import OverlayEvent, OverlayType
from app.tracking import Record, Tracking

T = datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc)


def ov(oid="a"):
    return OverlayEvent(id=oid, channel_id="c", overlay_type=OverlayType.LOGO,
                        image_filename="x.png", start_pdt=T, end_pdt=T)


def test_aired_and_skipped_segments():
    t = Tracking()
    o = ov()
    assert t.skipped(o, 10) is True          # first skip raises an alert
    assert t.skipped(o, 11) is False
    assert t.skipped(o, 10) is False         # counted once
    t.aired(o, 11, "2026-12-21T12:00:06+00:00", 6.0, "a")   # later aired after all
    t.aired(o, 12, "2026-12-21T12:00:12+00:00", 6.0, "a")
    t.aired(o, 12, "2026-12-21T12:00:12+00:00", 6.0, "a")   # other variant: no double count
    r = t.get("a")
    assert sorted(r.aired) == [11, 12] and r.skipped == {10}
    assert r.on_air_seconds() == 12.0
    first, end = r.air_window()
    assert first.isoformat() == "2026-12-21T12:00:06+00:00"
    assert end.isoformat() == "2026-12-21T12:00:18+00:00"


def test_hits_count_requests_and_distinct_viewers():
    t = Tracking()
    t.aired(ov("a"), 1, "2026-12-21T12:00:00+00:00", 6.0, "c1")
    t.aired(ov("b"), 1, "2026-12-21T12:00:00+00:00", 6.0, "c1")
    for sess, vi in (("s1", 0), ("s1", 0), ("s2", 1)):
        t.hit(("a", "b"), vi, sess)
    t.hit(("unknown",), 0, "s3")             # never aired: ignored
    a = t.get("a")
    assert a.requests == 3 and a.sessions == {"s1", "s2"}
    assert a.by_variant == {"0": 2, "1": 1}
    assert t.get("b").requests == 3


def test_record_round_trip():
    t = Tracking()
    t.aired(ov(), 5, "2026-12-21T12:00:00+00:00", 6.0, "a")
    t.hit(("a",), 0, "s1")
    d = t.get("a").to_dict()
    r = Record.from_dict(d)
    assert r.aired == {5: ("2026-12-21T12:00:00+00:00", 6.0, "a")}
    assert r.sessions == {"s1"} and r.requests == 1
    assert d["aired_from"] == "2026-12-21T12:00:00+00:00"


def test_alert_once_per_key():
    t = Tracking()
    sent = []

    async def notify(cid, a):
        sent.append(a)
    t.notify = notify

    async def go():
        await t.alert("c", "skip", "warning", "missed", overlay_id="a")
        await t.alert("c", "skip", "warning", "missed again", overlay_id="a")
        await t.alert("c", "skip", "warning", "other", overlay_id="b")
    asyncio.run(go())
    assert [a["overlay_id"] for a in sent] == ["a", "b"]
