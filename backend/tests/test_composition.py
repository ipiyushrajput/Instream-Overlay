"""Stacking: a logo on top of a squeeze layout, rendered as one composition.

What must hold: squeezes go first and only one at a time; a lone overlay keeps the
id (and so the paths) it always had; editing an overlay gives its segments a new id
so stale renders are never reused; and the timeline puts a discontinuity wherever the
composition changes, because each composition's timestamps restart."""
from datetime import datetime, timedelta, timezone

import pytest

from app.codecs import Layer, VideoParams, build_composite_filter, logo_geometry
from app.manifest import MediaSegment
from app.models import OverlayEvent, OverlayType
from app.timeline import VariantTimeline

BASE = datetime(2026, 12, 21, 10, 0, 0, tzinfo=timezone.utc)
VP = VideoParams(codec="h264", width=1280, height=720, fps=25, has_audio=True)


def ov(oid, otype, start, end, rev=0, **options):
    return OverlayEvent(id=oid, channel_id="ch", overlay_type=otype, image_filename="x.png",
                        start_pdt=BASE + timedelta(seconds=start),
                        end_pdt=BASE + timedelta(seconds=end), rev=rev, options=options)


def seg(seq, start, duration=6.0):
    return MediaSegment(uri=f"s{seq}.ts", duration=duration, seq=seq,
                        pdt=(BASE + timedelta(seconds=start)).isoformat())


# --- the filter graph ------------------------------------------------------------

def test_one_layer_is_exactly_the_old_graph():
    from app.codecs import build_squeeze_filter
    alone = build_composite_filter(VP, [Layer("lband", 0.0, 12.0)], 6.0)
    assert alone == build_squeeze_filter(VP, "lband", 0.0, 12.0, 6.0)


def test_logo_goes_on_top_of_the_squeeze_whatever_the_order_given():
    g = build_composite_filter(VP, [Layer("logo", 0.0, 12.0), Layer("pip", 0.0, 12.0)], 6.0)
    # PIP art is input 2 and is used first; the logo (input 1) is drawn over its result.
    assert g.index("[2:v]") < g.index("[1:v]")
    assert g.rstrip().endswith("[outv]") and g.count("[outv]") == 1


def test_two_squeezes_are_refused():
    with pytest.raises(ValueError):
        build_composite_filter(VP, [Layer("lband", 0, 10), Layer("top_band", 0, 10)], 6.0)


def test_logo_geometry_defaults_and_corners():
    g = logo_geometry(VP, {})
    assert g["corner"] == "top_right" and g["h"] == 58  # 8 % of 720, even
    assert g["x"].startswith("main_w-overlay_w") and g["y"] == str(round(720 * 0.05))
    bl = logo_geometry(VP, {"corner": "bottom_left", "size": 0.2})
    assert bl["x"] == str(round(1280 * 0.04)) and bl["y"].startswith("main_h-overlay_h")
    assert logo_geometry(VP, {"corner": "middle"})["corner"] == "top_right"


# --- compositions ----------------------------------------------------------------

def test_composition_order_and_ids():
    from app import main
    band = ov("band", OverlayType.LBAND, 0, 30)
    logo = ov("logo", OverlayType.LOGO, 0, 30)
    cid, members = main._composition([logo, band], seg(1, 6))
    assert [m.id for m in members] == ["band", "logo"]
    assert cid.startswith("c") and cid == main.comp_id([band, logo])
    # A lone overlay at its first revision keeps its own id, as before stacking.
    assert main._composition([band], seg(1, 6))[0] == "band"
    # After an edit (rev 1) the id changes, so old renders are never reused.
    assert main.comp_id([ov("band", OverlayType.LBAND, 0, 30, rev=1)]) != "band"


def test_a_second_squeeze_never_reaches_the_graph():
    from app import main
    a = ov("a", OverlayType.LBAND, 0, 30)
    b = ov("b", OverlayType.TOP_BAND, 10, 40)
    _, members = main._composition([a, b], seg(2, 12))
    assert [m.id for m in members] == ["a"]


def test_scheduling_refuses_overlapping_squeezes_but_not_a_logo(monkeypatch):
    from app import main
    existing = ov("band", OverlayType.LBAND, 0, 30)
    monkeypatch.setattr(main.store, "overlays_for_channel", lambda cid: [existing])
    start, end = BASE + timedelta(seconds=10), BASE + timedelta(seconds=40)
    assert main._clash("ch", "top_band", start, end).id == "band"
    assert main._clash("ch", "logo", start, end) is None
    assert main._clash("ch", "top_band", start, end, exclude_id="band") is None
    assert main._clash("ch", "pip", BASE + timedelta(seconds=30), end) is None  # touching


# --- the timeline -------------------------------------------------------------------

def test_a_change_of_composition_is_a_discontinuity():
    """Two overlays back to back with no origin segment between them used to splice
    with no discontinuity, although each restarts its timestamps."""
    segs = [MediaSegment(uri=f"s{i}", duration=6.0, seq=i) for i in range(10)]
    plan = {3: "A", 4: "A", 5: "B", 6: "B"}

    def decide(s):
        c = plan.get(s.seq)
        return ("overlay", f"/seg/{c}/{s.seq}", c) if c else ("origin", s.uri, None)

    tl = VariantTimeline()
    tl.advance(segs, 0, decide, 10)
    out = tl.render(0, 6)
    disc = [s.seq for s in out.segments if s.discontinuity_before]
    assert disc == [3, 5, 7]


def test_output_timestamps_do_not_depend_on_the_playlist_window():
    """A 60 s overlay outlives a 6-segment origin window. Each segment's PTS offset
    must still follow on from the previous one; it used to be measured from the
    earliest covered segment still in the window, which jumped backwards once that
    segment scrolled out."""
    from app import main
    o = ov("long", OverlayType.LBAND, 3, 63)
    offsets = []
    for i in range(12):                       # 12 x 6 s segments, created one at a time
        job = main._make_overlay_job("ch", 0, VP, seg(i, i * 6.0), [o], "long")
        offsets.append(job.mux_offset)
    steps = {round(b - a, 3) for a, b in zip(offsets, offsets[1:])}
    assert steps == {6.0}, offsets
    assert min(offsets) >= 0
