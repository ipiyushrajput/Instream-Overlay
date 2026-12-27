"""Stopping a channel ends its output, and ad-break detection never stops unnoticed."""
import asyncio
import time
from datetime import datetime, timedelta, timezone

import pytest

from app import config, main, manifest
from app import tracking as trk
from app.adbreaks import AdBreak, BreakTracker
from app.models import Channel, CreateOverlayRequest, OverlayEvent, OverlayType, VariantInfo
from app.store import store

CID = "stopme"
CUE = ("/DBhAAAAAAAAAADAFAUAAAhnf+/+WfbmyP4AVVYYAAAAAAA8AjpDVUVJAAAAAX/fAABVVhgOJlBST0dSQU1fSUQ9IkJBTV9Q"
       "aWNrQVB1cHB5X1MwMV9FMDVfZW4iIgEB1uIFVg==")


class Origin:
    """A live origin whose clock the test moves; ``ad`` gives a segment's tags."""

    def __init__(self):
        self.t0 = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(minutes=5)
        self.last, self.reads, self.mode = 20, 0, "ok"
        self.ad = lambda s: []

    async def media(self, cid, uri, fresh=False):
        self.reads += 1
        if self.mode == "hang":
            await asyncio.Event().wait()
        if self.mode == "down":
            raise OSError("no route")
        lines = ["#EXT-X-TARGETDURATION:6", f"#EXT-X-MEDIA-SEQUENCE:{self.last - 9}"]
        for s in range(self.last - 9, self.last + 1):
            lines += self.ad(s) + [
                f"#EXT-X-PROGRAM-DATE-TIME:{(self.t0 + timedelta(seconds=6 * s)).isoformat()}",
                "#EXTINF:6,", f"{s}.ts"]
        return manifest.parse_media("\n".join(lines), "https://o.example.com/")


@pytest.fixture
def ch(monkeypatch):
    c = Channel(id=CID, name="c", master_url="m", variants=[
        VariantInfo(index=i, bandwidth=1_000_000, inf_line="#EXT-X-STREAM-INF:BANDWIDTH=1", origin_uri=f"v{i}")
        for i in range(2)])
    store.add_channel(c)
    main._teardown_processing(c), main._forget_served(CID)
    o = c.__dict__["origin"] = Origin()
    t = trk.Tracking()
    c.__dict__["alerts"] = []

    async def note(cid, a):
        c.__dict__["alerts"].append((a["kind"], a["message"]))

    t.notify = note
    monkeypatch.setattr(main, "tracking", t)
    monkeypatch.setattr(main, "_channel_media", o.media)
    monkeypatch.setattr(main, "_effective_buffer", lambda x: 2)
    main._ws_clients.clear()
    yield c
    main._ws_clients.clear()
    main._teardown_processing(c), main._forget_served(CID)
    for ov in store.overlays_for_channel(CID):
        store.delete_overlay(ov.id)
    store.delete_channel(CID)


class Req:
    headers = {"x-forwarded-for": "10.1.2.3, 10.0.0.1"}
    query_params = {}
    client = None


def child(vi=0):
    async def go():
        return (await main.serve_child(CID, "s", vi)).body.decode()
    return asyncio.run(go())


def refused(coro):
    with pytest.raises(main.HTTPException) as e:
        asyncio.run(coro)
    return e.value.status_code, e.value.detail


def test_watching_players_get_an_end_and_new_ones_are_refused(ch):
    live = child(0)
    asyncio.run(main.stop_channel(CID, Req()))
    ended = child(0)
    assert ended == live + "#EXT-X-ENDLIST\n"
    ch.__dict__["origin"].last += 5
    assert child(0) == ended                                 # it does not move on
    assert refused(main.serve_child(CID, "s", 1))[0] == 410  # nobody was watching this one
    assert refused(main.serve_master(CID, Req()))[0] == 410
    assert ch.__dict__["alerts"] == [("channel_stopped", "Channel stopped from 10.1.2.3")]
    asyncio.run(main.stop_channel(CID, Req()))               # again: nothing new to say
    assert len(ch.__dict__["alerts"]) == 1

    asyncio.run(main.start_channel(CID, Req()))
    again = child(0)
    assert "#EXT-X-ENDLIST" not in again and "25.ts" not in again and "23.ts" in again


def test_a_playlist_nobody_has_asked_for_lately_is_not_ended_but_gone(ch):
    child(0)
    k = (CID, 0)
    main._last_served[k] = (time.monotonic() - 60, main._last_served[k][1])
    asyncio.run(main.stop_channel(CID))
    assert refused(main.serve_child(CID, "s", 0))[0] == 410


def test_nothing_is_scheduled_or_transcoded_while_stopped(ch):
    now = datetime.now(timezone.utc)
    o = store.add_overlay(OverlayEvent(id="ovstop", channel_id=CID, overlay_type=OverlayType.LOGO,
                                       image_filename="x.png", start_pdt=now - timedelta(hours=1),
                                       end_pdt=now + timedelta(hours=1)))
    seg = asyncio.run(ch.__dict__["origin"].media(CID, "v0")).segments[0]
    cid, members = main._composition([o], seg)
    job = main._make_overlay_job(CID, 0, main.variant_video_params(ch.variants[0]), seg, members, cid)
    assert not main._job_obsolete(job)
    asyncio.run(main.stop_channel(CID))
    assert main._job_obsolete(job)
    code, detail = refused(main.create_overlay(CreateOverlayRequest(
        channel_id=CID, overlay_type="logo", start_pdt=now, end_pdt=now + timedelta(seconds=10))))
    assert code == 409 and detail["message"] == "Start the channel first"


def loop_for(seconds):
    async def go():
        t = asyncio.create_task(main._prewarm_loop())
        await asyncio.sleep(seconds)
        t.cancel()
    asyncio.run(go())


def test_starting_in_the_middle_of_a_break_finds_it(ch, monkeypatch):
    monkeypatch.setattr(config, "PREWARM_INTERVAL", 0.01)
    o = ch.__dict__["origin"]
    asyncio.run(main.stop_channel(CID))
    o.ad = lambda s: [f"#EXT-X-CUE-OUT-CONT:ElapsedTime={(s - 5) * 6},Duration=180"] if s > 5 else []
    loop_for(0.1)
    out = asyncio.run(main.list_ad_markers(CID))
    assert out["markers"] == [] and "stopped" in out["note"] and out["channel_status"] == "stopped"
    asyncio.run(main.start_channel(CID))
    loop_for(0.1)
    out = asyncio.run(main.list_ad_markers(CID))
    assert [b["start"] for b in out["ad_breaks"]] == [(o.t0 + timedelta(seconds=30)).isoformat()]
    assert out["note"] is None and out["segments_read"] == 10 and out["last_read"]


def test_a_stalled_console_does_not_stop_detection(ch, monkeypatch):
    monkeypatch.setattr(config, "PREWARM_INTERVAL", 0.01)
    monkeypatch.setattr(main, "WS_SEND_LIMIT", 0.05)

    class Stalled:
        async def send_json(self, m):
            await asyncio.Event().wait()

    got = []

    class Fine:
        async def send_json(self, m):
            got.append(m["type"])

    main._ws_clients.update({Stalled(), Fine()})
    o = ch.__dict__["origin"]
    o.ad = lambda s: ["#EXT-X-CUE-OUT:30"] if s == 15 else []
    loop_for(0.4)
    assert o.reads > 5 and "ad_break" in got and len(main._ws_clients) == 1


def test_a_hanging_origin_is_given_up_on_and_tried_again(ch, monkeypatch):
    monkeypatch.setattr(config, "PREWARM_INTERVAL", 0.01)
    monkeypatch.setattr(main, "PREWARM_LIMIT", 0.05)
    o = ch.__dict__["origin"]
    o.mode = "hang"

    async def go():
        t = asyncio.create_task(main._prewarm_loop())
        await asyncio.sleep(0.2)
        assert o.reads >= 2 and CID not in main._ad_read
        o.mode = "ok"
        await asyncio.sleep(0.2)
        assert CID in main._ad_read
        t.cancel()
    asyncio.run(go())


def test_an_unread_origin_is_reported_once_and_clears(ch, monkeypatch, caplog):
    monkeypatch.setattr(config, "PREWARM_INTERVAL", 0.01)
    monkeypatch.setattr(main, "AD_READ_LIMIT", timedelta(seconds=0.05))
    main._origin_warned.pop(CID, None)
    o = ch.__dict__["origin"]
    o.mode = "down"
    with caplog.at_level("WARNING"):
        loop_for(0.3)
    assert [k for k, _ in ch.__dict__["alerts"]] == ["ads_unread"]
    assert sum("can't be read" in r.message for r in caplog.records) == 1
    assert "not been read" in asyncio.run(main.list_ad_markers(CID))["note"]
    assert refused(main.channel_status(CID))[0] == 502
    health = asyncio.run(main.health(main.Response()))
    assert health["checks"]["ad_breaks"]["ok"] is False and "ad_breaks" not in health["degraded"]
    o.mode = "ok"
    loop_for(0.03)
    assert not main._ads_unread(ch)


def test_the_break_that_was_reported_missing():
    """The manifest and the saved breaks of 27 Dec, when the channel had been stopped."""
    d = datetime.fromisoformat
    tr = BreakTracker("c")
    tr.breaks = [AdBreak(id=str(i), start=d(a), end=d(b), source="OATCLS-SCTE35", planned_duration=p, closed_by=c)
                 for i, (a, b, p, c) in enumerate((
                     ("2026-12-27T09:29:01+00:00", "2026-12-27T09:30:03+00:00", 62.14, "OATCLS-SCTE35"),
                     ("2026-12-27T09:35:15+00:00", "2026-12-27T09:36:17+00:00", 62.14, "OATCLS-SCTE35"),
                     ("2026-12-27T09:49:04+00:00", "2026-12-27T09:50:36+00:00", 92.17, "CUE-OUT-CONT")))]
    lines = ["#EXT-X-MEDIA-SEQUENCE:147178", "#EXT-X-PROGRAM-DATE-TIME:2026-12-27T10:27:48.020+00:00"]
    for x in (5.972633, 6.006, 6.006, 6.006, 6.006, 1.267933):
        lines += [f"#EXTINF:{x},", "a.ts"]
    lines += [f"#EXT-OATCLS-SCTE35:{CUE}", '#EXT-X-ASSET:PROGRAM_ID="x"', "#EXT-X-CUE-OUT:62.139999",
              "#EXTINF:4.738066,", "a.ts"]
    for e, x in ((4.738056, 5.972633), (10.710678, 6.006), (16.716679, 6.006)):
        lines += [f"#EXT-X-CUE-OUT-CONT:ElapsedTime={e},Duration=62.139999,SCTE35={CUE}", f"#EXTINF:{x},", "a.ts"]
    (b,) = tr.ingest(manifest.parse_media("\n".join(lines), "https://o.example.com/"))
    assert b.start.isoformat()[:19] == "2026-12-27T10:28:19" and b.end.isoformat()[:19] == "2026-12-27T10:29:21"
    assert len(tr.breaks) == 4


@pytest.mark.parametrize("cont,start", [("ElapsedTime=12,Duration=60", -12), (None, 0)])
def test_an_old_open_break_is_not_joined_to_a_new_one(cont, start):
    """The channel was stopped during an open break and started during a later one."""
    t = datetime(2026, 12, 27, 10, 0, tzinfo=timezone.utc)
    tr = BreakTracker("c")
    tr.breaks = [AdBreak(id="old", start=t - timedelta(minutes=50), source="CUE-OUT")]
    tag = "#EXT-X-CUE-OUT-CONT" + (f":{cont}" if cont else "")
    tr.ingest(manifest.parse_media(f"{tag}\n#EXT-X-PROGRAM-DATE-TIME:{t.isoformat()}\n#EXTINF:6,\na.ts", "https://o/"))
    assert [b.start for b in tr.breaks][-1] == t + timedelta(seconds=start) and len(tr.breaks) == 2
