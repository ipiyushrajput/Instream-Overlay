"""Ad-break detection from HLS ad markers.

Every marker style becomes one model — a break with a start and either a known end or
"open until CUE-IN" — so the rest of the service asks one question: is this stretch of
stream inside an ad break?

Supported markers (see MediaTailor's HLS ad-marker guide and the HLS spec):

  EXT-X-CUE-OUT[:<seconds>|:DURATION=<seconds>]   start, with or without a duration
  EXT-X-CUE-OUT-CONT:ElapsedTime=e,Duration=d     continuation (also "e/d"); lets a
                                                  break whose start has scrolled out of
                                                  the playlist still be known
  EXT-X-CUE-IN                                    end
  EXT-X-DATERANGE  SCTE35-OUT / SCTE35-IN / SCTE35-CMD (hex), DURATION, PLANNED-DURATION,
                   END-DATE; OUT and IN pair by ID; HLS interstitials
                   (CLASS="com.apple.hls.interstitial") count as breaks
  EXT-X-SPLICEPOINT-SCTE35:<base64>               SCTE-35 start/end, duration inside
  EXT-X-SCTE35:CUE="<base64>",CUE-OUT=YES|CONT,CUE-IN=YES,DURATION,ELAPSED   (Adobe)
  EXT-OATCLS-SCTE35:<base64>                      SCTE-35, usually with CUE-OUT-CONT
  EXT-X-ASSET                                     metadata only, never a break

When several sources describe one break, the earliest end wins. An IN closes the break
it names (DATERANGE ID) or else the most recent open one — SCTE-35 IN and OUT often
carry different ids. Discontinuities are deliberately NOT treated as ad markers.

A break with no duration and no CUE-IN yet is "open"; for scheduling it is assumed to
last ``max_open`` seconds (10 minutes) and is flagged, so a lost CUE-IN cannot block
overlays forever.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Optional

from . import scte35

log = logging.getLogger("overlay.adbreaks")

# Attribute lists in ad markers are not upper-case only (CUE-OUT-CONT uses
# ElapsedTime=…,Duration=…), so this reader accepts any case; the playlist parser's
# reader is upper-case only, per the HLS spec for its own tags.
_ATTR_RE = re.compile(r'([A-Za-z0-9\-]+)=("[^"]*"|[^,]*)')


def parse_attributes(line: str) -> dict:
    body = line.split(":", 1)[1] if ":" in line else ""
    return {m.group(1): m.group(2).strip().strip('"') for m in _ATTR_RE.finditer(body)}

MAX_OPEN_S = 600.0


@dataclass
class Marker:
    kind: str                         # "out" | "cont" | "in"
    source: str                       # the tag that said so
    duration: Optional[float] = None  # break length, when known
    elapsed: Optional[float] = None   # seconds since the break started (cont)
    marker_id: Optional[str] = None   # DATERANGE ID / SCTE35 ID, for pairing
    at: Optional[datetime] = None     # explicit time (DATERANGE START-DATE)
    end_at: Optional[datetime] = None  # explicit end (DATERANGE END-DATE)


@dataclass
class AdBreak:
    id: str
    start: datetime
    end: Optional[datetime] = None
    source: str = ""
    marker_id: Optional[str] = None
    planned_duration: Optional[float] = None
    closed_by: Optional[str] = None
    first_seq: Optional[int] = None
    # How long an open break (no duration, no CUE-IN yet) is assumed to last.
    max_open: float = MAX_OPEN_S

    @property
    def open(self) -> bool:
        return self.end is None

    def effective_end(self) -> datetime:
        return self.end or self.start + timedelta(seconds=self.max_open)

    def to_dict(self) -> dict:
        return {
            "id": self.id, "start": self.start.isoformat(),
            "end": self.end.isoformat() if self.end else None,
            "effective_end": self.effective_end().isoformat(),
            "open": self.open, "source": self.source, "marker_id": self.marker_id,
            "planned_duration": self.planned_duration, "closed_by": self.closed_by,
            "duration": ((self.end - self.start).total_seconds() if self.end else None),
        }


def _float(value) -> Optional[float]:
    try:
        f = float(str(value).strip().strip('"'))
        return f if f >= 0 else None
    except (TypeError, ValueError):
        return None


def _date(value) -> Optional[datetime]:
    if not value:
        return None
    try:
        d = datetime.fromisoformat(str(value).strip().strip('"').replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _from_scte(payload: str, source: str, marker_id: Optional[str] = None) -> Optional[Marker]:
    kind, duration = scte35.cue_of(payload)
    if kind is None:
        return None
    return Marker(kind=kind, source=source, duration=duration, marker_id=marker_id)


def parse_marker(line: str) -> Optional[Marker]:
    """One playlist tag line -> a Marker, or None if it is not an ad marker."""
    line = line.strip()
    name, _, value = line.partition(":")
    name = name.upper()
    if name == "#EXT-X-CUE-OUT":
        if not value:
            return Marker("out", "CUE-OUT")
        attrs = parse_attributes(line)
        dur = _float(attrs.get("DURATION")) if "DURATION" in attrs else _float(value.split(",")[0])
        return Marker("out", "CUE-OUT", duration=dur)
    if name == "#EXT-X-CUE-OUT-CONT":
        attrs = parse_attributes(line)
        if "ElapsedTime" in attrs or "Duration" in attrs:
            m = Marker("cont", "CUE-OUT-CONT", duration=_float(attrs.get("Duration")),
                       elapsed=_float(attrs.get("ElapsedTime")))
        else:
            parts = value.split("/")
            m = Marker("cont", "CUE-OUT-CONT", elapsed=_float(parts[0]) if parts else None,
                       duration=_float(parts[1]) if len(parts) > 1 else None)
        if m.duration is None and attrs.get("SCTE35"):
            _, m.duration = scte35.cue_of(attrs["SCTE35"])
        return m
    if name == "#EXT-X-CUE-IN":
        return Marker("in", "CUE-IN")
    if name == "#EXT-X-DATERANGE":
        attrs = parse_attributes(line)
        did = attrs.get("ID")
        start = _date(attrs.get("START-DATE"))
        end = _date(attrs.get("END-DATE"))
        dur = _float(attrs.get("DURATION"))
        planned = _float(attrs.get("PLANNED-DURATION"))
        if "SCTE35-IN" in attrs:
            end_at = end or (start + timedelta(seconds=dur) if start and dur is not None else None)
            return Marker("in", "DATERANGE SCTE35-IN", marker_id=did, end_at=end_at)
        if "SCTE35-OUT" in attrs:
            length = dur if dur is not None else planned
            if length is None and start and end:
                length = (end - start).total_seconds()
            if length is None:
                _, length = scte35.cue_of(attrs["SCTE35-OUT"])
            return Marker("out", "DATERANGE SCTE35-OUT", duration=length, marker_id=did, at=start)
        if "SCTE35-CMD" in attrs:
            m = _from_scte(attrs["SCTE35-CMD"], "DATERANGE SCTE35-CMD", did)
            if m is not None:
                m.at = start
            return m
        if (attrs.get("CLASS") or "") == "com.apple.hls.interstitial":
            length = dur if dur is not None else planned
            return Marker("out", "DATERANGE interstitial", duration=length, marker_id=did, at=start)
        return None
    if name == "#EXT-X-SPLICEPOINT-SCTE35":
        return _from_scte(value, "SPLICEPOINT-SCTE35")
    if name == "#EXT-X-SCTE35":
        attrs = parse_attributes(line)
        sid = attrs.get("ID")
        cue_in = (attrs.get("CUE-IN") or "").upper()
        cue_out = (attrs.get("CUE-OUT") or "").upper()
        dur = _float(attrs.get("DURATION"))
        if cue_in == "YES":
            return Marker("in", "SCTE35 CUE-IN", marker_id=sid)
        if cue_out == "CONT":
            return Marker("cont", "SCTE35 CUE-OUT=CONT", duration=dur,
                          elapsed=_float(attrs.get("ELAPSED")), marker_id=sid)
        if cue_out == "YES":
            if dur is None and attrs.get("CUE"):
                _, dur = scte35.cue_of(attrs["CUE"])
            return Marker("out", "SCTE35 CUE-OUT", duration=dur, marker_id=sid)
        return _from_scte(attrs.get("CUE", ""), "SCTE35 CUE", sid) if attrs.get("CUE") else None
    if name == "#EXT-OATCLS-SCTE35":
        return _from_scte(value, "OATCLS-SCTE35")
    return None


def _seg_start(seg) -> Optional[datetime]:
    return _date(seg.pdt)


class BreakTracker:
    """Ad breaks seen on one channel, kept across playlist reloads so a break whose
    OUT has scrolled out of the window is still known."""

    def __init__(self, channel_id: str, max_open: float = MAX_OPEN_S) -> None:
        self.channel_id = channel_id
        self.max_open = max_open
        self.breaks: list[AdBreak] = []
        self._seen: set = set()
        self._n = 0

    # -- ingest -------------------------------------------------------------
    def ingest(self, playlist) -> list:
        """Read a media playlist's markers. Returns the breaks created or changed."""
        changed: list[AdBreak] = []
        for seg in playlist.segments:
            t = _seg_start(seg)
            if t is None:
                continue
            for tag in seg.tags:
                key = (seg.seq, tag)
                if key in self._seen:
                    continue
                m = parse_marker(tag)
                if m is None:
                    continue
                self._seen.add(key)
                b = self._apply(m, t, seg.seq)
                if b is not None and b not in changed:
                    changed.append(b)
        self._prune(playlist)
        return changed

    def _new(self, start: datetime, m: Marker, seq: int) -> AdBreak:
        self._n += 1
        b = AdBreak(id=f"{self.channel_id}-{int(start.timestamp())}-{self._n}", start=start,
                    source=m.source, marker_id=m.marker_id, first_seq=seq,
                    max_open=self.max_open)
        if m.duration:
            b.end = start + timedelta(seconds=m.duration)
            b.planned_duration = m.duration
        self.breaks.append(b)
        log.info("ad break detected ch=%s start=%s end=%s via %s", self.channel_id,
                 start.isoformat(), b.end.isoformat() if b.end else "open", m.source)
        return b

    def _set_end(self, b: AdBreak, end: datetime, by: str) -> bool:
        """Earliest end wins: a later source can only shorten a break, never extend it."""
        if end <= b.start:
            end = b.start
        if b.end is None or end < b.end:
            b.end = end
            b.closed_by = by
            return True
        return False

    def _apply(self, m: Marker, t: datetime, seq: int) -> Optional[AdBreak]:
        at = m.at or t
        if m.kind == "out":
            b = self.covering(at, tolerance=1.0)
            if b is None:
                return self._new(at, m, seq)
            if m.duration:
                self._set_end(b, b.start + timedelta(seconds=m.duration), m.source)
                b.planned_duration = b.planned_duration or m.duration
            if m.marker_id and not b.marker_id:
                b.marker_id = m.marker_id
            return b
        if m.kind == "cont":
            start = at - timedelta(seconds=m.elapsed or 0.0)
            b = self.covering(at, tolerance=1.0) or self.covering(start, tolerance=1.0)
            if b is None:
                return self._new(start, Marker("out", m.source, duration=m.duration,
                                               marker_id=m.marker_id), seq)
            if m.duration and m.elapsed is not None:
                self._set_end(b, start + timedelta(seconds=m.duration), m.source)
            return b
        # "in"
        end = m.end_at or at
        target = None
        if m.marker_id:
            target = next((b for b in reversed(self.breaks) if b.marker_id == m.marker_id), None)
        if target is None:
            target = next((b for b in reversed(self.breaks)
                           if b.start <= end and (b.end is None or b.end > end - timedelta(seconds=1))),
                          None)
        if target is not None and self._set_end(target, end, m.source):
            log.info("ad break ended ch=%s start=%s end=%s via %s", self.channel_id,
                     target.start.isoformat(), end.isoformat(), m.source)
            return target
        return None

    def _prune(self, playlist) -> None:
        if not playlist.segments:
            return
        oldest = _seg_start(playlist.segments[0])
        if oldest is None:
            return
        horizon = oldest - timedelta(hours=2)
        self.breaks = [b for b in self.breaks if b.effective_end() > horizon]
        low = playlist.segments[0].seq - 200
        self._seen = {k for k in self._seen if k[0] >= low}

    # -- queries -------------------------------------------------------------
    def covering(self, t: datetime, tolerance: float = 0.0) -> Optional[AdBreak]:
        tol = timedelta(seconds=tolerance)
        for b in reversed(self.breaks):
            if b.start - tol <= t < b.effective_end() + tol:
                return b
        return None

    def overlapping(self, t0: datetime, t1: datetime) -> list:
        return [b for b in self.breaks
                if b.start < t1 and b.effective_end() > t0]

    def first_overlapping(self, t0: datetime, t1: datetime) -> Optional[AdBreak]:
        hits = sorted(self.overlapping(t0, t1), key=lambda b: b.start)
        return hits[0] if hits else None
