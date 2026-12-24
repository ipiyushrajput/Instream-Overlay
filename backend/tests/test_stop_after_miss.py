"""A short overlay ends at the first segment it misses once on air; a long one comes back."""
import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from app import config, main, manifest
from app import tracking as trk
from app.models import Channel, OverlayEvent, OverlayType, VariantInfo
from app.store import store
from app.worker import JobStatus, TranscodePool

T = datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc)
CH = "stop"


def at(seq):
    return T + timedelta(seconds=6 * (seq - 100))


def playlist(last):
    lines = ["#EXTM3U", "#EXT-X-VERSION:3", "#EXT-X-TARGETDURATION:6", "#EXT-X-MEDIA-SEQUENCE:100"]
    for i in range(100, last + 1):
        lines += [f"#EXT-X-PROGRAM-DATE-TIME:{at(i).isoformat()}", "#EXTINF:6.0,", f"s{i}.ts"]
    return manifest.parse_media("\n".join(lines), "https://origin.example.com/v.m3u8")


class Stage:
    """Two variants; ``ready`` marks segments transcoded for the overlays covering them."""

    def __init__(self, monkeypatch):
        self.pool, self.t, self.pl, self.alerts = TranscodePool(), trk.Tracking(), playlist(111), []
        self.ch = Channel(id=CH, name="c", master_url="m", ad_guard_seconds=0, variants=[
            VariantInfo(index=i, bandwidth=3_000_000, inf_line="", origin_uri=f"https://o/{i}.m3u8")
            for i in range(2)])
        store.add_channel(self.ch)

        async def media(*a, **kw):
            return self.pl

        async def alert(cid, kind, sev, msg, **kw):
            self.alerts.append((kind, msg))

        self.t.alert = alert
        monkeypatch.setattr(main, "_channel_media", media)
        monkeypatch.setattr(main, "pool", self.pool)
        monkeypatch.setattr(main, "tracking", self.t)
        monkeypatch.setattr(main, "_effective_buffer", lambda c: 0)

    def overlay(self, oid, first, last, kind=OverlayType.BOTTOM_BAND):
        o = OverlayEvent(id=oid, channel_id=CH, overlay_type=kind, image_filename="x.png",
                         start_pdt=at(first), end_pdt=at(last + 1))
        return store.add_overlay(o)

    def ready(self, seqs, but=()):
        """Transcode ``seqs`` for whatever covers them now, except variant 1 of ``but``."""
        overlays = store.overlays_for_channel(CH)
        for seg in self.pl.segments:
            cid, _ = main._composition(overlays, seg)
            if seg.seq in seqs and cid:
                for vi in range(2):
                    bad = seg.seq in but and vi == 1
                    self.pool._status[(CH, vi, cid, seg.seq)] = (
                        JobStatus.PROCESSING if bad else JobStatus.READY)

    def play(self, vi=0, upto=111):
        """Which segments of variant ``vi`` carry an overlay, at live edge ``upto``."""
        full, self.pl = self.pl, playlist(upto)
        body = asyncio.run(main.serve_child(CH, "s", vi)).body.decode()
        self.pl = full
        return [int(ln.split("/")[-1].split(".")[0]) for ln in body.splitlines() if "/segment/" in ln]


@pytest.fixture
def stage(monkeypatch):
    def clear():
        main._drop_timelines(CH)
        store._seq_overlay.pop(CH, None)
        main._trackers.pop(CH, None)
        for o in store.overlays_for_channel(CH):
            store.delete_overlay(o.id)
    clear()
    yield Stage(monkeypatch)
    clear()
    store.delete_channel(CH)


def test_a_miss_in_the_middle_ends_a_short_overlay(stage):
    o = stage.overlay("a", 102, 106)
    stage.ready(range(102, 107), but=[104])
    assert stage.play(0) == [102, 103] and stage.play(1) == [102, 103]   # 105, 106 were ready
    assert o.end_pdt == at(104) and o.requested_seconds == 30
    assert o.history[-1]["event"] == "ended_early" and "missed segment 104" in o.history[-1]["reason"]
    assert stage.alerts == [("cut_short", "bottom band stopped after missing segment 104 (transcode late)")]
    rec = stage.t.get("a").to_dict()
    assert main._outcome(o, rec, "completed") == "partial"


def test_a_miss_before_it_starts_only_delays_it(stage):
    o = stage.overlay("a", 102, 105)
    stage.ready(range(102, 106), but=[102])
    assert stage.play(0) == [103, 104, 105]
    assert stage.play(1) == [103, 104, 105]      # passes the old miss once it is on air
    assert o.end_pdt == at(106) and [k for k, _ in stage.alerts] == ["skip"]


def test_a_variant_running_behind_gets_what_aired(stage):
    stage.overlay("a", 102, 106)
    stage.ready(range(102, 107), but=[104])
    assert stage.play(1, upto=102) == [102]
    assert stage.play(0) == [102, 103]
    assert stage.play(1) == [102, 103]


def test_a_long_overlay_comes_back(stage):
    o = stage.overlay("a", 102, 130)
    stage.ready(range(102, 112), but=[104])
    assert stage.play(0) == stage.play(1) == [102, 103, *range(105, 112)]
    assert o.end_pdt == at(131) and [k for k, _ in stage.alerts] == ["skip"]


def test_switched_off(stage, monkeypatch):
    monkeypatch.setattr(config, "STOP_AFTER_MISS_SECONDS", 0)
    stage.overlay("a", 102, 106)
    stage.ready(range(102, 107), but=[104])
    assert stage.play(0) == [102, 103, 105, 106]


def test_only_the_short_one_of_a_stack_stops(stage):
    band = stage.overlay("band", 102, 106)
    logo = stage.overlay("logo", 100, 140, OverlayType.LOGO)
    stage.ready(range(100, 112), but=[104])
    stage.play(0, upto=104)
    assert band.end_pdt == at(104) and logo.end_pdt == at(141)
    # What was rendered as "band + logo" is wanted as the logo alone from here on.
    seg = next(s for s in stage.pl.segments if s.seq == 105)
    cid, members = main._composition(store.overlays_for_channel(CH), seg)
    assert [m.id for m in members] == ["logo"]
    stage.ready([105])
    assert stage.play(0, upto=105) == [100, 101, 102, 103, 105]


def test_an_ad_break_is_not_a_miss(stage, monkeypatch):
    o = stage.overlay("a", 102, 106)
    stage.ready(range(102, 107))
    main._tracker(CH).breaks = [object()]
    monkeypatch.setattr(main.adpolicy, "segment_in_break", lambda b, s, e: s == at(104))
    assert stage.play(0) == [102, 103, 105, 106]
    assert o.end_pdt == at(107) and stage.alerts == []
