"""When a queued transcode is no longer worth doing, and when a segment is due."""
import time
from datetime import datetime, timedelta, timezone

import pytest

from app import main
from app.codecs import VideoParams
from app.manifest import MediaPlaylist, MediaSegment
from app.models import Channel, OverlayEvent, OverlayType
from app.store import store

T = datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc)


@pytest.fixture
def setup(monkeypatch):
    ch = Channel(id="obs", name="c", master_url="m")
    o = OverlayEvent(id="o1", channel_id="obs", overlay_type=OverlayType.LOGO, image_filename="x.png",
                     start_pdt=T, end_pdt=T + timedelta(seconds=30))
    store.add_channel(ch)
    store.add_overlay(o)
    store._seq_overlay.pop("obs", None)
    monkeypatch.setattr(main, "_effective_buffer", lambda c: 6)
    seg = MediaSegment(uri="s", duration=6.0, seq=10, pdt=(T + timedelta(seconds=6)).isoformat())
    cid, members = main._composition([o], seg)
    yield ch, o, seg, main._make_overlay_job("obs", 0, VideoParams(), seg, members, cid)
    store._seq_overlay.pop("obs", None)
    store.delete_overlay("o1")
    store.delete_channel("obs")


def test_a_live_job_is_kept(setup):
    *_, job = setup
    assert not main._job_obsolete(job)
    store.record_seq_decision("obs", 10, job.overlay_id)
    assert not main._job_obsolete(job)


def test_already_out_without_the_overlay(setup):
    *_, job = setup
    store.record_seq_decision("obs", 10, None)
    assert main._job_obsolete(job)


def test_overlay_moved_or_deleted(setup):
    _, o, _, job = setup
    o.start_pdt, o.end_pdt = T + timedelta(hours=1), T + timedelta(hours=2)
    store.add_overlay(o)
    assert main._job_obsolete(job)
    store.delete_overlay("o1")
    assert main._job_obsolete(job)


def test_due_when_the_origin_is_a_hold_back_ahead(setup):
    ch, *_ = setup
    pl = MediaPlaylist(target_duration=6)
    pl.segments = [MediaSegment(uri="s", duration=6.0, seq=s) for s in range(95, 101)]
    assert main._due(ch, pl, 100) - time.monotonic() == pytest.approx(36, abs=0.5)
    assert main._due(ch, pl, 96) - time.monotonic() == pytest.approx(12, abs=0.5)
    assert main._due(ch, pl, 90) - time.monotonic() == pytest.approx(0, abs=0.5)
