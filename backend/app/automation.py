"""Automation rules: put an overlay on air on a cadence (e.g. every 5 minutes).

A rule is never evaluated at publish time. Its next few occurrences are created
ahead of time as ordinary overlays (``rule_id`` and ``occurrence`` set), so they get
the same transcode lead, readiness gate and ad-break protection as overlays an
operator schedules by hand, and show up in the schedule like any other.
"""
from __future__ import annotations

import math
from datetime import datetime, time, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .models import OverlayRule

MAX_AHEAD = 5           # occurrences created ahead per rule
MIN_HORIZON_S = 300.0   # always look at least this far ahead


def zone(name: Optional[str]):
    try:
        return ZoneInfo(name or "UTC")
    except (ZoneInfoNotFoundError, ValueError):
        return timezone.utc


def valid_zone(name: str) -> bool:
    try:
        ZoneInfo(name)
        return True
    except (ZoneInfoNotFoundError, ValueError):
        return False


def parse_hhmm(value: Optional[str]) -> Optional[time]:
    if not value:
        return None
    h, _, m = value.strip().partition(":")
    t = time(int(h), int(m or 0))
    return t


def in_window(rule: OverlayRule, t: datetime) -> bool:
    """Whether an occurrence starting at ``t`` is allowed by the rule's dates, days
    and daily time window (the last two in the rule's time zone)."""
    if rule.active_from and t < rule.active_from:
        return False
    if rule.active_until and t >= rule.active_until:
        return False
    local = t.astimezone(zone(rule.tz))
    if rule.days and local.weekday() not in rule.days:
        return False
    ws, we = parse_hhmm(rule.window_start), parse_hhmm(rule.window_end)
    if ws is None and we is None:
        return True
    lt = local.time().replace(tzinfo=None)
    ws = ws or time(0, 0)
    if we is None or we == ws:
        return lt >= ws
    if ws < we:
        return ws <= lt < we
    return lt >= ws or lt < we   # overnight window, e.g. 22:00–02:00


def horizon(rule: OverlayRule) -> timedelta:
    return timedelta(seconds=max(2 * rule.every_s, MIN_HORIZON_S))


def occurrences(rule: OverlayRule, after: datetime, until: datetime,
                limit: int = MAX_AHEAD) -> list:
    """[(n, start)] for the rule's occurrences starting in [after, until) that its
    windows allow. ``n`` counts from the anchor, so it is stable across restarts."""
    if rule.every_s <= 0:
        return []
    out = []
    n = max(0, math.ceil((after - rule.anchor).total_seconds() / rule.every_s - 1e-9))
    # Bounded scan: a narrow daily window can skip many slots.
    for _ in range(2000):
        t = rule.anchor + timedelta(seconds=n * rule.every_s)
        if t >= until or len(out) >= limit:
            break
        if in_window(rule, t):
            out.append((n, t))
        n += 1
    return out


def hour_key(rule: OverlayRule, t: datetime) -> tuple:
    local = t.astimezone(zone(rule.tz))
    return (local.year, local.month, local.day, local.hour)
