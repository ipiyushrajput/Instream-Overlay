"""Keep overlays out of ad breaks.

Run every tick against a channel's overlays and the breaks its BreakTracker knows:

* An overlay that has not gone on air and overlaps a break (or the guard time after
  it) is delayed to the break's end plus the guard. Delays are always recomputed
  from the start it was scheduled for, so a break that ends early (CUE-IN arrives
  before the planned duration) pulls the overlay back, and an open break (no
  duration yet) keeps pushing it until the CUE-IN.
* An overlay already on air when a break starts ends at the break, and a full-length
  replay is scheduled for after the break (plus the guard). A replay that is cut
  short in turn is not replayed again.
* A delay must not create a squeeze clash: a manual overlay is pushed after the
  overlay it would clash with; an automation occurrence (or its replay) is dropped
  instead, so the rule's cadence is kept — but only once the break's end is known.

Pure functions over the models: main.py persists and broadcasts what changes.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Callable, Optional

from .codecs import SQUEEZE_TYPES
from .models import OverlayEvent

# Changes smaller than this are not worth a new revision (and re-transcode).
_EPS = timedelta(seconds=0.5)
_MAX_STEPS = 32


@dataclass
class Context:
    output_edge: datetime        # what viewers see now; earlier segments are frozen
    earliest: datetime           # the earliest start that can still be transcoded
    guard: float                 # seconds kept clear after each break
    now: datetime                # wall clock, for history entries


def _blocking(breaks, t0: datetime, t1: datetime, guard: timedelta):
    """The earliest break overlapping [t0, t1), counting the guard after its end."""
    hits = [b for b in breaks if b.start < t1 and b.effective_end() + guard > t0]
    return min(hits, key=lambda b: b.start) if hits else None


def _overlaps(o: OverlayEvent, t0: datetime, t1: datetime) -> bool:
    return o.start_pdt < t1 and o.end_pdt > t0


def _conflict(o: OverlayEvent, t0: datetime, t1: datetime, others) -> Optional[OverlayEvent]:
    """Another enabled overlay this one may not overlap: any squeeze if this is a
    squeeze, and any occurrence of the same automation rule."""
    sq = o.overlay_type.value in SQUEEZE_TYPES
    best = None
    for x in others:
        if x.id == o.id or not x.enabled or not _overlaps(x, t0, t1):
            continue
        if (sq and x.overlay_type.value in SQUEEZE_TYPES) or (o.rule_id and x.rule_id == o.rule_id):
            if best is None or x.start_pdt < best.start_pdt:
                best = x
    return best


def _iso(t: datetime) -> str:
    return t.isoformat(timespec="seconds")


def _break_label(b) -> str:
    end = _iso(b.end) if b.end else "open"
    return f"ad break {_iso(b.start)} – {end}"


def place(o: OverlayEvent, base: datetime, dur: timedelta, breaks, others,
          guard: timedelta, earliest: datetime) -> tuple:
    """Where an overlay that has not started should go: the first start at or after
    ``base`` that is clear of breaks and of overlays it may not overlap.

    Returns (start, reason_break, drop_reason). ``drop_reason`` is set when an
    automation occurrence would have to be pushed past another overlay."""
    t = base
    cause = None
    for _ in range(_MAX_STEPS):
        b = _blocking(breaks, t, t + dur, guard)
        if b is not None:
            cause = b
            t = max(b.effective_end() + guard, earliest)
            continue
        x = _conflict(o, t, t + dur, others)
        if x is not None:
            if cause is None and t == base:
                # Already clashing before any delay: not this policy's doing.
                return t, None, None
            # Only drop once the break's end is known: while it is open, every
            # waiting occurrence sits at the provisional end and would collide.
            if o.rule_id and not (cause is not None and cause.open):
                return t, cause, (f"the delay would overlap another overlay at "
                                  f"{_iso(x.start_pdt)}")
            t = max(x.end_pdt, earliest)
            continue
        return t, cause, None
    return t, cause, "could not find a clear slot"


def apply(overlays: list, breaks: list, ctx: Context,
          injected: Callable[[str], int], new_id: Callable[[], str]) -> list:
    """Bring a channel's overlays in line with its ad breaks.

    Mutates overlays in place and returns [(action, overlay)], action being
    "updated", "created" or "dropped"."""
    guard = timedelta(seconds=max(0.0, ctx.guard))
    changes: list = []
    live = [o for o in overlays if o.enabled]
    for o in sorted(live, key=lambda o: o.start_pdt):
        if not o.enabled or o.end_pdt <= ctx.output_edge:
            continue
        on_air = injected(o.id) > 0 or o.start_pdt <= ctx.output_edge
        if on_air:
            b = next((b for b in sorted(breaks, key=lambda b: b.start)
                      if o.start_pdt < b.start < o.end_pdt), None)
            if b is None:
                continue
            full = timedelta(seconds=o.requested_seconds) if o.requested_seconds else (
                o.end_pdt - o.start_pdt)
            old_end = o.end_pdt
            # No new revision: segments before the break are unchanged, and the
            # ones inside it simply stop being covered.
            o.end_pdt = b.start
            o.requested_seconds = full.total_seconds()
            o.history.append({"at": ctx.now.isoformat(), "event": "ended_early",
                              "reason": _break_label(b), "from": _iso(old_end),
                              "to": _iso(b.start)})
            changes.append(("updated", o))
            if old_end - b.start <= _EPS:
                continue
            if o.replay_of:
                # One replay per overlay: on a stream with frequent breaks a replay
                # cut short again would otherwise be replayed forever.
                o.history[-1]["reason"] += " (already a replay, not replayed again)"
                continue
            r = o.model_copy(deep=True)
            r.id = new_id()
            r.rev = 0
            r.created_at = ctx.now
            r.replay_of = o.id
            r.outcome = None
            r.requested_start = b.start
            r.requested_seconds = full.total_seconds()
            r.start_pdt = max(b.effective_end() + guard, ctx.earliest)
            r.end_pdt = r.start_pdt + full
            r.history = [{"at": ctx.now.isoformat(), "event": "replay",
                          "reason": f"{_break_label(b)} cut {o.id} short", "of": o.id}]
            start, _, drop = place(r, r.start_pdt, full, breaks, live, guard, ctx.earliest)
            r.start_pdt, r.end_pdt = start, start + full
            if drop:
                r.enabled = False
                r.outcome = "dropped"
                r.history.append({"at": ctx.now.isoformat(), "event": "dropped",
                                  "reason": drop})
                changes.append(("dropped", r))
            else:
                live.append(r)
                changes.append(("created", r))
            continue

        # Not on air yet: work out where it belongs now.
        dur = o.end_pdt - o.start_pdt
        base = o.requested_start or o.start_pdt
        if base < o.start_pdt:
            # Delayed earlier: it may come back, but not into what is already
            # being published.
            base = min(o.start_pdt, max(base, ctx.earliest))
        start, cause, drop = place(o, base, dur, breaks, live, guard, ctx.earliest)
        if drop:
            o.enabled = False
            o.outcome = "dropped"
            o.history.append({"at": ctx.now.isoformat(), "event": "dropped",
                              "reason": (f"{_break_label(cause)}: {drop}" if cause else drop)})
            changes.append(("dropped", o))
            continue
        if abs(start - o.start_pdt) <= _EPS:
            continue
        old = o.start_pdt
        if o.requested_start is None:
            o.requested_start = old
        o.start_pdt, o.end_pdt = start, start + dur
        o.rev += 1
        o.history.append({
            "at": ctx.now.isoformat(),
            "event": "delayed" if start > old else "rescheduled",
            "reason": _break_label(cause) if cause else "ad break ended earlier than planned",
            "from": _iso(old), "to": _iso(start)})
        changes.append(("updated", o))
    return changes


def segment_in_break(breaks, sp: datetime, se: datetime) -> bool:
    """Whether a segment [sp, se) lies (even partly) inside a known break. Segments
    that merely touch a break's edge do not count."""
    tol = timedelta(seconds=0.05)
    return any(b.start < se - tol and b.effective_end() > sp + tol for b in breaks)
