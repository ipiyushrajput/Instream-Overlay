"""Ad-break policy (delay / end early + replay / drop) and automation occurrences."""
from datetime import datetime, timedelta, timezone

from app import adpolicy, automation
from app.adbreaks import AdBreak
from app.models import OverlayEvent, OverlayRule, OverlayType

T0 = datetime(2026, 12, 21, 12, 0, 0, tzinfo=timezone.utc)
_ids = iter(f"new{i}" for i in range(1000))


def s(sec):
    return T0 + timedelta(seconds=sec)


def ov(oid, start, dur, typ=OverlayType.LBAND, **kw):
    return OverlayEvent(id=oid, channel_id="c", overlay_type=typ, image_filename="x.png",
                        start_pdt=s(start), end_pdt=s(start + dur), **kw)


def brk(start, end=None):
    return AdBreak(id=f"b{start}", start=s(start), end=s(end) if end is not None else None)


def ctx(edge=0, earliest=10, guard=10):
    return adpolicy.Context(output_edge=s(edge), earliest=s(earliest), guard=guard, now=s(edge))


def run(overlays, breaks, c, injected=None):
    inj = injected or {}
    return adpolicy.apply(overlays, breaks, c, lambda i: inj.get(i, 0), lambda: next(_ids))


def test_no_breaks_no_change():
    o = ov("a", 30, 10)
    assert run([o], [], ctx()) == []
    assert o.start_pdt == s(30) and o.rev == 0


def test_not_started_overlay_is_delayed_past_break_plus_guard():
    o = ov("a", 30, 10)
    changes = run([o], [brk(25, 60)], ctx())
    assert changes == [("updated", o)]
    assert o.start_pdt == s(70) and o.end_pdt == s(80)
    assert o.requested_start == s(30) and o.rev == 1
    assert o.history[-1]["event"] == "delayed"


def test_overlay_ending_inside_guard_window_is_delayed():
    o = ov("a", 62, 5)   # starts 2 s after the break ends: inside the 10 s guard
    run([o], [brk(25, 60)], ctx())
    assert o.start_pdt == s(70)


def test_open_break_pushes_then_cue_in_pulls_back():
    o = ov("a", 30, 10)
    b = brk(25)                       # open: assumed 600 s
    run([o], [b], ctx())
    assert o.start_pdt == s(25 + 600 + 10)
    b.end = s(50)                     # CUE-IN arrives
    changes = run([o], [b], ctx(edge=45, earliest=55))
    assert changes and o.start_pdt == s(60)
    assert o.history[-1]["event"] == "rescheduled"
    assert o.rev == 2


def test_pull_back_never_goes_before_earliest():
    o = ov("a", 30, 10)
    b = brk(25)
    run([o], [b], ctx())
    b.end = s(40)                     # break ended; requested 30, guard ⇒ 50
    run([o], [b], ctx(edge=60, earliest=70))
    assert o.start_pdt == s(70)


def test_on_air_overlay_ends_at_break_and_replays_in_full():
    o = ov("a", 0, 60)
    changes = run([o], [brk(20, 50)], ctx(edge=10, earliest=20), injected={"a": 2})
    assert o.end_pdt == s(20) and o.rev == 0          # no new revision
    assert o.history[-1]["event"] == "ended_early"
    created = [x for a, x in changes if a == "created"]
    assert len(created) == 1
    r = created[0]
    assert r.replay_of == "a" and r.start_pdt == s(60) and r.end_pdt == s(120)
    # A second tick does nothing more.
    assert run([o, r], [brk(20, 50)], ctx(edge=12, earliest=22), injected={"a": 3}) == []


def test_a_replay_cut_short_is_not_replayed_again():
    r = ov("r", 0, 30, replay_of="orig")
    changes = run([r], [brk(20, 40)], ctx(edge=10, earliest=20), injected={"r": 1})
    assert r.end_pdt == s(20)
    assert [a for a, _ in changes] == ["updated"]          # no new replay
    assert "not replayed again" in r.history[-1]["reason"]


def test_replay_waits_for_open_break_cue_in():
    o = ov("a", 0, 30)
    b = brk(20)
    changes = run([o], [b], ctx(edge=10, earliest=20), injected={"a": 1})
    r = [x for a, x in changes if a == "created"][0]
    assert r.start_pdt == s(630)
    b.end = s(45)
    run([o, r], [b], ctx(edge=30, earliest=40), injected={"a": 2})
    assert r.start_pdt == s(55) and r.end_pdt == s(85)


def test_manual_delay_is_pushed_past_a_squeeze_it_would_clash_with():
    a = ov("a", 30, 10)
    other = ov("b", 70, 20)           # manual, right where a would land
    run([a, other], [brk(25, 60)], ctx())
    assert a.start_pdt == s(90)


def test_logo_delay_ignores_squeeze_overlays():
    logo = ov("l", 30, 10, typ=OverlayType.LOGO)
    band = ov("b", 70, 20)
    run([logo, band], [brk(25, 60)], ctx())
    assert logo.start_pdt == s(70)


def test_rule_occurrence_is_dropped_rather_than_pushed_into_the_next():
    a = ov("a", 30, 10, rule_id="r", occurrence=1)
    nxt = ov("n", 75, 10, rule_id="r", occurrence=2)
    changes = run([a, nxt], [brk(25, 60)], ctx())
    assert ("dropped", a) in changes
    assert a.enabled is False and a.outcome == "dropped"
    assert nxt.start_pdt == s(75)


def test_open_break_never_drops_rule_occurrences():
    a = ov("a", 30, 10, rule_id="r", occurrence=1)
    b_ = ov("b", 90, 10, rule_id="r", occurrence=2)
    brk_ = brk(25)                                   # open
    changes = run([a, b_], [brk_], ctx())
    assert not [x for act, x in changes if act == "dropped"]
    assert a.enabled and b_.enabled
    brk_.end = s(43)                                 # CUE-IN: both come back
    run([a, b_], [brk_], ctx(edge=40, earliest=50))
    assert a.start_pdt == s(53) and b_.start_pdt == s(90)
    assert a.enabled and b_.enabled


def test_segment_in_break_ignores_touching_edges():
    b = [brk(20, 40)]
    assert not adpolicy.segment_in_break(b, s(14), s(20))
    assert adpolicy.segment_in_break(b, s(18), s(24))
    assert not adpolicy.segment_in_break(b, s(40), s(46))


def test_disabled_overlay_untouched():
    o = ov("a", 30, 10, enabled=False)
    assert run([o], [brk(25, 60)], ctx()) == []


# --- automation -------------------------------------------------------------

def rule(**kw):
    base = dict(id="r", channel_id="c", every_s=300, duration_s=10, anchor=T0)
    base.update(kw)
    return OverlayRule(**base)


def test_occurrences_every_five_minutes_from_anchor():
    occ = automation.occurrences(rule(), s(1), s(1200))
    assert [n for n, _ in occ] == [1, 2, 3]
    assert occ[0][1] == s(300)


def test_occurrence_numbers_are_stable():
    a = automation.occurrences(rule(), s(0), s(1000))
    b = automation.occurrences(rule(), s(299), s(1000))
    assert a[1:] == b


def test_daily_window_in_rule_time_zone():
    # 12:00 UTC is 17:30 in Kolkata; allow only 18:00–19:00 there.
    r = rule(tz="Asia/Kolkata", window_start="18:00", window_end="19:00")
    occ = automation.occurrences(r, s(0), s(7200), limit=50)
    starts = [t for _, t in occ]
    assert starts[0] == s(1800) and starts[-1] == s(1800 + 11 * 300)


def test_overnight_window_and_days():
    r = rule(window_start="22:00", window_end="02:00")
    assert automation.in_window(r, datetime(2026, 12, 21, 23, 0, tzinfo=timezone.utc))
    assert automation.in_window(r, datetime(2026, 12, 22, 1, 30, tzinfo=timezone.utc))
    assert not automation.in_window(r, datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc))
    monday_only = rule(days=[0])      # 2026-12-21 is a Monday
    assert automation.in_window(monday_only, T0)
    assert not automation.in_window(monday_only, T0 + timedelta(days=1))


def test_active_range():
    r = rule(active_from=s(600), active_until=s(1200))
    occ = automation.occurrences(r, s(0), s(3000), limit=50)
    assert [t for _, t in occ] == [s(600), s(900)]
