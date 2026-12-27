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

Breaks are worked out from everything the playlists have said (``derive``), by these rules:

* CONT is proof: its segment is inside a break, whatever was thought before.
* An OUT inside a running break is one ad of it and can only make the break longer. After
  an IN it starts a new break. Without an IN between, ads in a row are one break.
* An IN ends the break, earlier or later than was declared. The end of a single ad
  (SCTE-35 0x31, or a DATERANGE nested in another) does not end the break around it.
* Discontinuities are deliberately NOT treated as ad markers.

A break with no duration and no IN yet is "open". For scheduling it is assumed to last
``max_open`` seconds (10 minutes) after it was last confirmed, so a lost CUE-IN cannot
block overlays for ever. If CONT was on every segment and stops, the break ended there.
"""
from __future__ import annotations

import copy
import logging
import re
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from typing import Optional

from . import scte35

log = logging.getLogger("overlay.adbreaks")

# Attribute lists in ad markers are not upper-case only (CUE-OUT-CONT uses
# ElapsedTime=…,Duration=…), so this reader accepts any case; the playlist parser's
# reader is upper-case only, per the HLS spec for its own tags.
_ATTR_RE = re.compile(r'([A-Za-z0-9\-]+)=("[^"]*"|[^,]*)')


def parse_attributes(line: str) -> dict:
    """Attributes by upper-case name: packagers write DURATION, Duration and duration."""
    body = line.split(":", 1)[1] if ":" in line else ""
    return {m.group(1).upper(): m.group(2).strip().strip('"') for m in _ATTR_RE.finditer(body)}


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
    level: int = scte35.WHOLE         # what it starts or ends: a single ad ... a whole break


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
    # End of the last segment a CUE-OUT-CONT confirmed as inside an open break.
    confirmed: Optional[datetime] = None

    @property
    def open(self) -> bool:
        return self.end is None

    def effective_end(self) -> datetime:
        return self.end or (self.confirmed or self.start) + timedelta(seconds=self.max_open)

    def to_dict(self) -> dict:
        return {
            "id": self.id, "start": self.start.isoformat(),
            "end": self.end.isoformat() if self.end else None,
            "effective_end": self.effective_end().isoformat(),
            "open": self.open, "source": self.source, "marker_id": self.marker_id,
            "planned_duration": self.planned_duration, "closed_by": self.closed_by,
            "duration": ((self.end - self.start).total_seconds() if self.end else None),
        }


_ISO_LEN = re.compile(r"PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+(?:\.\d+)?)S)?$", re.I)


def _float(value) -> Optional[float]:
    """Seconds, from "30", "30.0", "30s", "00:00:30" or "PT30S"; None if it is none of them."""
    v = str(value if value is not None else "").strip().strip('"').strip()
    iso = _ISO_LEN.match(v)
    try:
        if iso and any(iso.groups()):
            h, m, sec = (float(x or 0) for x in iso.groups())
            return h * 3600 + m * 60 + sec
        if v.count(":") in (1, 2):
            total = 0.0
            for part in v.split(":"):
                total = total * 60 + float(part)
            return total if total >= 0 else None
        f = float(v[:-1] if v[-1:] in "sS" else v)
        return f if 0 <= f < float("inf") else None
    except ValueError:
        return None


def _date(value) -> Optional[datetime]:
    if not value:
        return None
    try:
        d = datetime.fromisoformat(str(value).strip().strip('"').replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _from_scte(payload: str, source: str, marker_id: Optional[str] = None) -> list:
    return [Marker(kind, source, duration=duration, marker_id=marker_id, level=level)
            for kind, duration, level in scte35.cues_of(payload)]


def _scte_out(payload: Optional[str]) -> tuple:
    """(duration, level) of the break start in a payload; (None, WHOLE) without one."""
    outs = [(d, lv) for k, d, lv in scte35.cues_of(payload or "") if k == "out"]
    return max(outs, key=lambda o: o[1]) if outs else (None, scte35.WHOLE)


def parse_markers(line: str) -> list:
    """One playlist tag line -> its markers, in order. Empty if it is not an ad marker.
    More than one when a single SCTE-35 message ends one break and starts the next."""
    line = line.strip()
    name, _, value = line.partition(":")
    name = name.strip().upper()
    attrs = parse_attributes(line)
    if name == "#EXT-X-CUE-OUT":
        dur = _float(attrs["DURATION"]) if "DURATION" in attrs else _float(value.split(",")[0])
        return [Marker("out", "CUE-OUT", duration=dur)]
    if name == "#EXT-X-CUE-OUT-CONT":
        first = value.split(",")[0]
        if "=" in first or not first:
            elapsed = _float(attrs.get("ELAPSEDTIME") or attrs.get("ELAPSED"))
            dur = _float(attrs.get("DURATION"))
        else:
            e, _, d = first.partition("/")
            elapsed, dur = _float(e), _float(d)
        if dur is None:
            dur, _ = _scte_out(attrs.get("SCTE35"))
        return [Marker("cont", "CUE-OUT-CONT", duration=dur, elapsed=elapsed)]
    if name == "#EXT-X-CUE-IN":
        return [Marker("in", "CUE-IN")]
    if name == "#EXT-X-DATERANGE":
        did = attrs.get("ID")
        start = _date(attrs.get("START-DATE"))
        end = _date(attrs.get("END-DATE"))
        dur = _float(attrs.get("DURATION"))
        planned = _float(attrs.get("PLANNED-DURATION"))
        length = dur if dur is not None else planned
        if length is None and start and end:
            length = (end - start).total_seconds()
        if "SCTE35-IN" in attrs:
            end_at = end or (start + timedelta(seconds=dur) if start and dur is not None else None)
            levels = [lv for k, _, lv in scte35.cues_of(attrs["SCTE35-IN"]) if k == "in"]
            return [Marker("in", "DATERANGE SCTE35-IN", marker_id=did, end_at=end_at,
                           level=max(levels, default=scte35.WHOLE))]
        if "SCTE35-OUT" in attrs:
            inside, level = _scte_out(attrs["SCTE35-OUT"])
            return [Marker("out", "DATERANGE SCTE35-OUT", marker_id=did, at=start, level=level,
                           duration=length if length is not None else inside)]
        if "SCTE35-CMD" in attrs:
            ms = _from_scte(attrs["SCTE35-CMD"], "DATERANGE SCTE35-CMD", did)
            for m in ms:
                if m.kind == "out":
                    m.at = start
                    m.duration = m.duration if m.duration is not None else length
                else:
                    m.end_at = start
            return ms
        if (attrs.get("CLASS") or "") == "com.apple.hls.interstitial":
            return [Marker("out", "DATERANGE interstitial", duration=length, marker_id=did, at=start)]
        return []
    if name == "#EXT-X-SPLICEPOINT-SCTE35":
        return _from_scte(value, "SPLICEPOINT-SCTE35")
    if name == "#EXT-X-SCTE35":
        sid = attrs.get("ID")
        cue_out = (attrs.get("CUE-OUT") or "").upper()
        dur = _float(attrs.get("DURATION"))
        if (attrs.get("CUE-IN") or "").upper() == "YES":
            return [Marker("in", "SCTE35 CUE-IN", marker_id=sid)]
        if cue_out == "CONT":
            return [Marker("cont", "SCTE35 CUE-OUT=CONT", duration=dur,
                           elapsed=_float(attrs.get("ELAPSED")), marker_id=sid)]
        if cue_out == "YES":
            if dur is None:
                dur, _ = _scte_out(attrs.get("CUE"))
            return [Marker("out", "SCTE35 CUE-OUT", duration=dur, marker_id=sid)]
        return _from_scte(attrs.get("CUE", ""), "SCTE35 CUE", sid)
    if name == "#EXT-OATCLS-SCTE35":
        return _from_scte(value, "OATCLS-SCTE35")
    return []


def parse_marker(line: str) -> Optional[Marker]:
    """The first marker of a tag line, or None."""
    return next(iter(parse_markers(line)), None)


# Tag names that look like ad signalling. One of these that yields no marker is reported,
# so a format this module does not know is noticed instead of silently missed.
_KNOWN = {"#EXT-X-CUE-OUT", "#EXT-X-CUE-OUT-CONT", "#EXT-X-CUE-IN", "#EXT-X-DATERANGE",
          "#EXT-X-SPLICEPOINT-SCTE35", "#EXT-X-SCTE35", "#EXT-OATCLS-SCTE35", "#EXT-X-ASSET"}
_AD_LIKE = re.compile(r"CUE|SCTE|SPLICE|OATCLS|AVAIL|PLACEMENT|INTERSTITIAL|(?:^|[-_#])ADS?(?:[-_]|$)")


def tag_name(line: str) -> str:
    return line.strip().partition(":")[0].strip().upper()


def is_ad_like(line: str) -> bool:
    name = tag_name(line)
    return name in _KNOWN - {"#EXT-X-ASSET"} or (name not in _KNOWN and bool(_AD_LIKE.search(name)))


def is_unknown(line: str) -> bool:
    return is_ad_like(line) and tag_name(line) not in _KNOWN


# --- from markers to breaks ----------------------------------------------------------

# Two times this close are the same moment (rounded durations, clocks a little apart).
_NEAR = timedelta(seconds=2.0)
_LATE_IN = 120.0        # how long after its declared end an IN may still end a break
_JOINED = 180.0         # longest break assumed before an IN that is the first marker seen
_CONT_GONE = 3          # segments without CONT after which an open break has ended


@dataclass
class Segment:
    """What one playlist segment said."""
    start: datetime
    duration: float
    seq: int
    tags: list = field(default_factory=list)      # raw ad-like tag lines
    markers: list = field(default_factory=list)

    @property
    def end(self) -> datetime:
        return self.start + timedelta(seconds=self.duration)


class _Run:
    """The break being followed while going through the evidence."""

    def __init__(self, start: datetime, m: Marker, seq: Optional[int]) -> None:
        self.start, self.source, self.seq = start, m.source, seq
        self.level, self.main_id = m.level, m.marker_id
        self.ids = {m.marker_id} if m.marker_id else set()
        self.planned = m.duration or None
        self.declared: Optional[datetime] = (
            start + timedelta(seconds=m.duration) if m.duration else None)
        self.end_source: Optional[str] = None
        self.ended: Optional[datetime] = None      # by an IN, or by CONT stopping
        self.closed_by: Optional[str] = None
        self.confirmed: Optional[datetime] = None  # end of the last CONT segment
        self.loaded = False                        # from the database, after a restart
        self.marked = start                        # end of the last segment with an OUT or CONT
        self.conts = 0
        self.missing = 0

    def until(self, max_open: float) -> datetime:
        """The end as far as is known now."""
        return self.ended or self.declared or (
            (self.confirmed or self.start) + timedelta(seconds=max_open))

    def follows(self, at: datetime, max_open: float) -> bool:
        """Whether ``at`` is inside the break or directly after it. The next segment counts,
        even when the declared length ran out part-way through the last one."""
        return at <= max(self.until(max_open), self.marked) + _NEAR

    def declare(self, end: Optional[datetime], source: str) -> None:
        if end != self.declared:
            self.end_source = source
        self.declared = end


def derive(segments: list, max_open: float = MAX_OPEN_S, running: Optional[_Run] = None,
           joined_at: Optional[datetime] = None) -> list:
    """The breaks described by ``segments`` (in time order). ``running`` is a break already
    under way at the first one. ``joined_at`` is when watching began, if that is still the
    first segment here: an IN with nothing before it then means a break was under way."""
    # DATERANGE tags are repeated on whichever segment comes first, and carry their own
    # time: take each once, at its own time (or, without one, where it was first seen).
    events: list = []
    ranges: dict = {}
    for i, seg in enumerate(segments):
        for m in seg.markers:
            if m.source.startswith("DATERANGE") and m.marker_id:
                key = (m.kind, m.marker_id, m.at)
                if key in ranges:
                    kept = ranges[key]
                    if m.duration is not None:
                        kept.duration = m.duration
                    continue
                m = ranges[key] = replace(m)
            at = (m.at if m.kind == "out" else m.end_at if m.kind == "in" else None) or seg.start
            events.append((at, 0, i, len(events), m, seg))
        events.append((seg.start, 1, i, len(events), None, seg))   # the segment itself
    events.sort(key=lambda e: e[:4])

    runs: list = [running] if running else []
    cur = running
    heard = running is not None

    def begin(start: datetime, m: Marker, seq: int) -> _Run:
        nonlocal cur
        if cur is not None and cur.ended is None and cur.declared is None:
            cur.ended, cur.closed_by = min(cur.until(max_open), start), "time limit"
        if cur is not None:
            start = max(start, min(cur.until(max_open), start + _NEAR))
        cur = _Run(start, m, seq)
        runs.append(cur)
        return cur

    for at, _, _, _, m, seg in events:
        if m is None:
            # A break that CONT was confirming on every segment, and then no more.
            if (cur and cur.ended is None and cur.declared is None and cur.conts >= 2
                    and seg.start >= cur.confirmed - _NEAR
                    and not any(x.kind in ("out", "cont") for x in seg.markers)):
                cur.missing += 1
                if cur.missing >= _CONT_GONE:
                    cur.ended, cur.closed_by = cur.confirmed, "CUE-OUT-CONT stopped"
            continue
        length = timedelta(seconds=m.duration) if m.duration else None
        if cur and cur.ended and cur.start < at < cur.ended - timedelta(seconds=1):
            continue        # inside a break from the database that is known to end later

        if m.kind == "out":
            heard = True
            if cur and abs(at - cur.start) <= timedelta(seconds=1) and not (
                    cur.ended and cur.ended <= at):
                # The same break from another source. The wider of the two describes it.
                if m.level > cur.level:
                    cur.level, cur.main_id = m.level, m.marker_id or cur.main_id
                    if length or cur.declared is not None:
                        cur.declare(cur.start + length if length else None, m.source)
                elif length and m.level == cur.level:
                    cur.declare(max(cur.declared or cur.start, cur.start + length), m.source)
                cur.planned = cur.planned or m.duration or None
                cur.main_id = cur.main_id or m.marker_id
            elif cur and cur.ended is None and cur.follows(at, max_open):
                # An ad inside it, or straight after it with no IN between.
                again = (cur.planned and m.duration and abs(cur.planned - m.duration) < 0.1
                         and cur.declared and at < cur.declared - _NEAR)   # repeated tag
                if cur.declared is not None and not again:
                    if length:
                        cur.declare(max(cur.declared, at + length), m.source)
                    elif at >= cur.declared - _NEAR:
                        cur.declare(None, m.source)
            else:
                begin(at, m, seg.seq)
            if m.marker_id:
                cur.ids.add(m.marker_id)
            if m.at is None or abs(m.at - seg.start) <= _NEAR:
                cur.marked = max(cur.marked, seg.end)
            continue

        if m.kind == "cont":
            heard = True
            began = at - timedelta(seconds=m.elapsed) if m.elapsed is not None else None
            same_start = cur is not None and began is not None and abs(began - cur.start) <= _NEAR
            if cur and cur.ended is not None and at >= cur.ended - timedelta(seconds=1):
                # Ended, but this says otherwise: the same break if its count goes on.
                if at <= cur.ended + _NEAR and (same_start or (
                        began is None and cur.closed_by != "CUE-IN")):
                    cur.ended = cur.closed_by = None
                else:
                    begin(max(began or at, cur.ended), m, seg.seq)
                    same_start = True
            elif cur is None or not (cur.follows(at, max_open) or same_start):
                floor = cur.until(max_open) if cur else None
                start = began or at
                begin(max(start, floor) if floor else start, m, seg.seq)
                same_start = True
            cur.conts += 1
            cur.missing = 0
            cur.confirmed = cur.marked = max(cur.confirmed or seg.end, seg.end)
            cur.planned = cur.planned or m.duration or None
            if began is not None and length:
                end = began + length
                if same_start and end > at:
                    cur.declare(end, m.source)              # it counts this very break
                elif cur.declared is not None:
                    cur.declare(max(cur.declared, end), m.source)
            if cur.declared is not None and at >= cur.declared - timedelta(seconds=0.5):
                cur.declare(None, m.source)                 # running over: open until an IN
            continue

        # "in"
        if cur is None:
            if (not heard and joined_at is not None
                    and timedelta(0) < at - joined_at <= timedelta(seconds=_JOINED)):
                begin(joined_at, m, seg.seq)
                cur.ended, cur.closed_by = at, m.source
            heard = True
            continue
        heard = True
        if cur.ended is not None or at < cur.start:
            continue
        if m.level < cur.level and (m.level == scte35.AD or cur.level != scte35.WHOLE):
            continue                                        # one ad of it ended
        if cur.loaded and m.marker_id and cur.declared and at < cur.declared - _NEAR:
            continue        # the ids were not saved, so it may be one ad: keep to the duration
        if m.marker_id and m.marker_id in cur.ids and cur.main_id and m.marker_id != cur.main_id:
            continue
        if cur.declared is not None and at > max(cur.declared, cur.confirmed or cur.declared) \
                + timedelta(seconds=max(_LATE_IN, cur.planned or 0)):
            continue                                        # too late to be about this break
        cur.ended, cur.closed_by = at, m.source
    return [x for x in runs if x.ended is None or x.ended > x.start]


def replace_run(run: Optional[_Run]) -> Optional[_Run]:
    """A copy to work on: ``derive`` changes the run it is given."""
    if run is None:
        return None
    c = copy.copy(run)
    c.ids = set(run.ids)
    return c


class BreakTracker:
    """Ad breaks seen on one channel. What each segment said is kept for a while, so a
    break whose OUT has scrolled out of the playlist is still known, and the breaks are
    worked out from all of it whenever something new appears."""

    KEEP = timedelta(hours=2)

    def __init__(self, channel_id: str, max_open: float = MAX_OPEN_S) -> None:
        self.channel_id = channel_id
        self.max_open = max_open
        self.breaks: list[AdBreak] = []     # may be filled from the database before use
        self.evidence: dict[tuple, Segment] = {}
        self._joined_at: Optional[datetime] = None
        self._running: Optional[_Run] = None
        self._epoch = 0
        self._n = 0
        self._reported: set = set()

    # -- ingest -------------------------------------------------------------
    def ingest(self, playlist) -> list:
        """Read a media playlist's markers. Returns the breaks created or changed."""
        if not self._collect(playlist):
            return []
        segments = sorted(self.evidence.values(), key=lambda s: (s.start, s.seq))
        joined = self._joined_at if self._joined_at == segments[0].start else None
        runs = derive(segments, self.max_open, replace_run(self._running), joined)
        # A DATERANGE can stay in the playlist long after its break: that is history.
        horizon = segments[-1].start - self.KEEP
        runs = [x for x in runs if x.until(self.max_open) > horizon]
        changed = self._reconcile(runs, segments[0].start)
        self._prune(segments)
        return changed

    def _collect(self, playlist) -> bool:
        """Add a playlist to the evidence. True if it said anything new."""
        new = False
        own_clock = not getattr(playlist, "synthetic_pdt", False)
        for seg in playlist.segments:
            t = _date(seg.pdt)
            if t is None:
                continue
            key = (self._epoch, seg.seq)
            known = self.evidence.get(key)
            if known is not None and abs(known.start - t) > timedelta(seconds=60):
                self._epoch += 1            # the origin started its numbering again
                key, known = (self._epoch, seg.seq), None
            if known is None:
                if not self.evidence:
                    self._start(t, seg)
                known = self.evidence[key] = Segment(t, seg.duration or 0.0, seg.seq)
                new = True
            for tag in seg.tags:
                if tag in known.tags or not is_ad_like(tag):
                    continue
                known.tags.append(tag)
                new = True
                if is_unknown(tag) and tag_name(tag) not in self._reported:
                    self._reported.add(tag_name(tag))
                    log.warning("ch=%s has an ad-like tag this service does not know: %s",
                                self.channel_id, tag[:300])
                for m in parse_markers(tag):
                    if not own_clock:
                        m.at = m.end_at = None   # its dates are on another clock
                    known.markers.append(m)
        return new

    def _start(self, t: datetime, seg) -> None:
        """First segment ever: pick up a break the database says was under way."""
        self._joined_at = t
        conts = [m for tag in seg.tags for m in parse_markers(tag) if m.kind == "cont"]
        cont = bool(conts)

        def goes_on(b: AdBreak) -> bool:
            """Whether the CONT here can be about ``b``, an open break past its limit. It is
            another one when its count says so, or when much time went by unwatched."""
            began = [t - timedelta(seconds=m.elapsed) for m in conts if m.elapsed is not None]
            if began:
                return any(abs(x - b.start) <= _NEAR for x in began)
            return cont and t - b.start <= timedelta(minutes=30)

        for b in reversed(self.breaks):
            if b.start < t - timedelta(seconds=1) and (b.effective_end() > t or (b.open and goes_on(b))):
                run = _Run(b.start, Marker("out", b.source, marker_id=b.marker_id), b.first_seq)
                run.loaded = True
                run.planned, run.closed_by = b.planned_duration, b.closed_by
                if b.closed_by and "IN" in b.closed_by.split("-")[-1].split():
                    run.ended = b.end
                else:
                    run.declared = b.end
                if cont:
                    run.confirmed = t
                self._running = run
                return
            if b.start < t and b.effective_end() >= t - _NEAR:
                self._joined_at = None      # a break ended just here: nothing to assume
                return

    def _reconcile(self, runs: list, since: datetime) -> list:
        """Bring ``self.breaks`` in line with ``runs``, keeping the ids of known breaks."""
        old = [b for b in self.breaks if b.effective_end() > since]
        out = [b for b in self.breaks if b.effective_end() <= since]
        changed: list = []
        for x in runs:
            end = x.ended or x.declared
            b = next((b for b in old if abs(b.start - x.start) <= _NEAR), None) or next(
                (b for b in old if b.start < x.until(self.max_open) and b.effective_end() > x.start
                 and not any(abs(b.start - y.start) <= _NEAR for y in runs)), None)
            if b is None:
                b = next((b for b in out if abs(b.start - x.start) <= _NEAR), None)
                if b is not None:
                    out.remove(b)
            else:
                old.remove(b)
            fresh = b is None
            if fresh:
                self._n += 1
                b = AdBreak(id=f"{self.channel_id}-{int(x.start.timestamp())}-{self._n}",
                            start=x.start, source=x.source, max_open=self.max_open)
            elif abs(b.start - x.start) < timedelta(seconds=1):
                x.start = b.start           # the database keeps whole seconds
            closed_by = x.closed_by or (x.end_source if end is not None else None)
            before = (b.start, b.end, b.closed_by)
            b.start, b.end, b.closed_by = x.start, end, closed_by
            b.marker_id, b.first_seq = b.marker_id or x.main_id, b.first_seq or x.seq
            b.planned_duration, b.confirmed = b.planned_duration or x.planned, x.confirmed
            out.append(b)
            if fresh or before != (b.start, b.end, b.closed_by):
                changed.append(b)
                log.info("ad break %s ch=%s start=%s end=%s via %s%s",
                         "detected" if fresh else "updated", self.channel_id, b.start.isoformat(),
                         b.end.isoformat() if b.end else "open", b.source,
                         f", ended by {closed_by}" if closed_by else "")
        self.breaks = sorted(out, key=lambda b: b.start)
        return changed

    def _prune(self, segments: list) -> None:
        horizon = segments[-1].start - self.KEEP
        self.breaks = [b for b in self.breaks if b.effective_end() > horizon]
        if self._running and not any(abs(b.start - self._running.start) <= _NEAR for b in self.breaks):
            self._running = None
        # Whole breaks only: half of one would read as a break of its own.
        if self.breaks:
            horizon = min(horizon, self.breaks[0].start - timedelta(seconds=30))
        self.evidence = {k: v for k, v in self.evidence.items() if v.start >= horizon}

    # -- queries -------------------------------------------------------------
    @property
    def since(self) -> Optional[datetime]:
        """How far back ``breaks`` is worked out from the playlists themselves."""
        return min((s.start for s in self.evidence.values()), default=None)

    @property
    def has_markers(self) -> bool:
        return any(s.tags for s in self.evidence.values())

    def markers(self) -> list:
        """Every ad-like tag seen, how it was read, and the break its segment is in."""
        out = []
        for s in sorted(self.evidence.values(), key=lambda s: s.start):
            for tag in s.tags:
                b = self.covering(s.start)
                read = [{"kind": m.kind, "duration": m.duration, "elapsed": m.elapsed}
                        for m in parse_markers(tag)]
                out.append({"seq": s.seq, "pdt": s.start.isoformat(), "tag": tag[:1000],
                            "read_as": read or ("not recognised" if is_unknown(tag)
                                                else "not an ad break"),
                            "ad_break": b.id if b else None})
        return out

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
