"""Delivery tracking: what each overlay actually put on air, and who received it.

Per overlay, kept in memory and flushed to the database every few seconds:

* **aired**: the segments that went out overlaid, with the stream time (PDT) they
  cover. This is the as-run record: when the overlay was really on air, which can
  differ from when it was scheduled (ad-break delays, transcode skips, cut short).
* **skipped**: covered segments that went out without the overlay because the
  transcode was not ready on every variant in time.
* **requests**: overlaid segment files fetched by players (one per segment per
  viewer), by variant and by hour.
* **viewers**: distinct viewer sessions that fetched at least one overlaid segment.
  One viewer receiving an overlay counts as one impression.
* **proof**: a still grabbed from an aired segment, kept for 30 days.

Alerts (skips, overlays that never aired, drops, failed transcodes) are recorded per
channel and, when the channel has a webhook URL, posted to it.
"""
from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from . import config, db, storage

log = logging.getLogger("overlay.tracking")

MAX_SESSIONS = 5000           # distinct viewers kept per overlay
FLUSH_INTERVAL = 10.0
START_SEGMENTS = 3            # how far behind the live edge players start
MAX_OFFERED = 20000           # viewer sessions remembered for counting
PROOF_RETENTION_S = 30 * 24 * 3600
PROOF_DIR = config.DATA_DIR / "proof"


def _iso(dt: Optional[datetime]) -> Optional[str]:
    return dt.isoformat() if dt else None


def _dt(v) -> Optional[datetime]:
    if not v:
        return None
    try:
        d = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


class Record:
    __slots__ = ("overlay_id", "channel_id", "overlay_type", "aired", "skipped", "requests",
                 "by_variant", "hourly", "sessions", "first_served", "last_served", "proof",
                 "cut_short")

    def __init__(self, overlay_id: str, channel_id: str, overlay_type: str) -> None:
        self.overlay_id = overlay_id
        self.channel_id = channel_id
        self.overlay_type = overlay_type
        self.aired: dict[int, tuple] = {}     # seq -> (pdt iso, duration, comp id)
        self.skipped: set[int] = set()
        self.requests = 0
        self.by_variant: dict[str, int] = {}
        self.hourly: dict[str, int] = {}      # "YYYY-MM-DDTHH" (UTC) -> requests
        self.sessions: set[str] = set()
        self.first_served: Optional[str] = None
        self.last_served: Optional[str] = None
        self.proof = False
        self.cut_short = False

    # -- derived ----------------------------------------------------------------
    def air_window(self) -> tuple:
        if not self.aired:
            return None, None
        seqs = sorted(self.aired)
        first = _dt(self.aired[seqs[0]][0])
        last = _dt(self.aired[seqs[-1]][0])
        end = last + timedelta(seconds=self.aired[seqs[-1]][1] or 0.0) if last else None
        return first, end

    def on_air_seconds(self) -> float:
        return round(sum(v[1] or 0.0 for v in self.aired.values()), 3)

    def to_dict(self) -> dict:
        first, end = self.air_window()
        return {
            "overlay_id": self.overlay_id, "channel_id": self.channel_id,
            "overlay_type": self.overlay_type,
            "aired": {str(k): list(v) for k, v in self.aired.items()},
            "skipped": sorted(self.skipped), "requests": self.requests,
            "by_variant": self.by_variant, "hourly": self.hourly,
            "sessions": sorted(self.sessions)[:MAX_SESSIONS],
            "first_served": self.first_served, "last_served": self.last_served,
            "proof": self.proof, "cut_short": self.cut_short,
            "aired_from": _iso(first), "aired_to": _iso(end),
        }

    @classmethod
    def from_dict(cls, d: dict) -> "Record":
        r = cls(d["overlay_id"], d.get("channel_id", ""), d.get("overlay_type", ""))
        r.aired = {int(k): tuple(v) for k, v in (d.get("aired") or {}).items()}
        r.skipped = set(d.get("skipped") or [])
        r.requests = int(d.get("requests") or 0)
        r.by_variant = dict(d.get("by_variant") or {})
        r.hourly = dict(d.get("hourly") or {})
        r.sessions = set(d.get("sessions") or [])
        r.first_served = d.get("first_served")
        r.last_served = d.get("last_served")
        r.proof = bool(d.get("proof"))
        r.cut_short = bool(d.get("cut_short"))
        return r


class Tracking:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._records: dict[str, Record] = {}
        self._dirty: set[str] = set()
        self._last_flush = time.monotonic()
        self._alert_keys: set = set()
        # (channel, viewer session) -> newest segment already offered; oldest first.
        self._offered: dict[tuple, int] = {}
        self._alerts: dict[str, deque] = {}
        self.notify = None   # async callable(channel_id, alert) set by main

    # -- records ----------------------------------------------------------------
    def load(self) -> None:
        """Pick up recent records so counts continue across a restart."""
        since = datetime.now(timezone.utc) - timedelta(days=2)
        for d in db.load_tracking(None, since):
            try:
                r = Record.from_dict(d)
                self._records[r.overlay_id] = r
            except Exception as exc:  # noqa: BLE001
                log.warning("skip bad tracking row: %s", exc)

    def _rec(self, overlay_id: str, channel_id: str = "", overlay_type: str = "") -> Record:
        r = self._records.get(overlay_id)
        if r is None:
            r = self._records[overlay_id] = Record(overlay_id, channel_id, overlay_type)
        if channel_id and not r.channel_id:
            r.channel_id = channel_id
        if overlay_type and not r.overlay_type:
            r.overlay_type = overlay_type
        return r

    def get(self, overlay_id: str) -> Optional[Record]:
        return self._records.get(overlay_id)

    def for_channel(self, channel_id: str) -> list[Record]:
        return [r for r in self._records.values() if r.channel_id == channel_id]

    def aired(self, overlay, seq: int, pdt: Optional[str], duration: float, comp: str) -> None:
        with self._lock:
            r = self._rec(overlay.id, overlay.channel_id, overlay.overlay_type.value)
            if seq in r.aired:
                return
            r.aired[seq] = (pdt, duration, comp)
            r.skipped.discard(seq)
            self._dirty.add(overlay.id)

    def skipped(self, overlay, seq: int) -> bool:
        """Record a covered segment that went out without the overlay. Returns True
        the first time this overlay skips (the caller raises one alert per overlay)."""
        with self._lock:
            r = self._rec(overlay.id, overlay.channel_id, overlay.overlay_type.value)
            if seq in r.skipped or seq in r.aired:
                return False
            first = not r.skipped
            r.skipped.add(seq)
            self._dirty.add(overlay.id)
            return first

    def hit(self, overlay_ids, variant_index: int, session: Optional[str]) -> None:
        now = datetime.now(timezone.utc)
        hour = now.strftime("%Y-%m-%dT%H")
        stamp = now.isoformat()
        with self._lock:
            for oid in overlay_ids:
                r = self._records.get(oid)
                if r is None:
                    continue
                r.requests += 1
                k = str(variant_index)
                r.by_variant[k] = r.by_variant.get(k, 0) + 1
                r.hourly[hour] = r.hourly.get(hour, 0) + 1
                if session and len(r.sessions) < MAX_SESSIONS:
                    r.sessions.add(session[:64])
                r.first_served = r.first_served or stamp
                r.last_served = stamp
                self._dirty.add(oid)

    def offered(self, channel_id: str, session: str, edge: int, segments: list) -> list:
        """Which of a playlist's overlaid ``segments`` [(seq, comp id)] are new to this
        viewer. Counts deliveries when players fetch the segments from a CDN, where this
        server never sees the request. A viewer's first playlist counts only its last
        ``START_SEGMENTS``: a player starts near the live edge and never fetches the rest."""
        key = (channel_id, session)
        with self._lock:
            last = self._offered.pop(key, None)
            if last is None or edge < last - 100:   # new viewer, or the origin renumbered
                last = edge - START_SEGMENTS
            self._offered[key] = max(last, edge)
            while len(self._offered) > MAX_OFFERED:
                self._offered.pop(next(iter(self._offered)))
        return [(s, c) for s, c in segments if s > last]

    def mark(self, overlay_id: str, **fields) -> None:
        with self._lock:
            r = self._records.get(overlay_id)
            if r is None:
                return
            for k, v in fields.items():
                setattr(r, k, v)
            self._dirty.add(overlay_id)

    def forget_channel(self, channel_id: str) -> None:
        with self._lock:
            for oid in [k for k, r in self._records.items() if r.channel_id == channel_id]:
                self._records.pop(oid, None)
                self._dirty.discard(oid)
            self._alerts.pop(channel_id, None)
        db.delete_tracking(channel_id)

    def flush(self, force: bool = False) -> int:
        if not force and time.monotonic() - self._last_flush < FLUSH_INTERVAL:
            return 0
        self._last_flush = time.monotonic()
        with self._lock:
            rows = [self._records[oid].to_dict() for oid in self._dirty if oid in self._records]
            self._dirty.clear()
            # Keep memory bounded: records that stopped changing over two days ago
            # live on in the database only.
            cutoff = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
            for oid in [k for k, r in self._records.items()
                        if (r.last_served or "") < cutoff and r.aired
                        and (r.air_window()[1] or datetime.min.replace(tzinfo=timezone.utc)).isoformat() < cutoff]:
                self._records.pop(oid, None)
        for row in rows:
            db.upsert_tracking(row)
        return len(rows)

    def records_since(self, channel_id: str, since: datetime) -> dict[str, dict]:
        """Saved and live records for a channel, keyed by overlay id (live wins)."""
        out = {d["overlay_id"]: d for d in db.load_tracking(channel_id, since)}
        with self._lock:
            for r in self.for_channel(channel_id):
                out[r.overlay_id] = r.to_dict()
        return out

    # -- alerts -----------------------------------------------------------------
    async def alert(self, channel_id: str, kind: str, severity: str, message: str,
                    overlay_id: Optional[str] = None, key: Optional[str] = None) -> None:
        """Record an alert once per ``key`` (default: kind + overlay)."""
        k = key or f"{channel_id}:{kind}:{overlay_id}"
        if k in self._alert_keys:
            return
        self._alert_keys.add(k)
        if len(self._alert_keys) > 50000:
            self._alert_keys.clear()
        a = {"at": datetime.now(timezone.utc).isoformat(), "channel_id": channel_id,
             "kind": kind, "severity": severity, "overlay_id": overlay_id, "message": message}
        self._alerts.setdefault(channel_id, deque(maxlen=500)).appendleft(a)
        db.add_alert(a)
        log.log(logging.WARNING if severity != "info" else logging.INFO,
                "alert ch=%s %s/%s overlay=%s: %s", channel_id, severity, kind, overlay_id, message)
        if self.notify is not None:
            try:
                await self.notify(channel_id, a)
            except Exception as exc:  # noqa: BLE001
                log.debug("alert notify failed: %s", exc)

    def alerts(self, channel_id: str, since: datetime, limit: int = 200) -> list[dict]:
        rows = db.load_alerts(channel_id, since, limit)
        if rows:
            return rows
        return [a for a in self._alerts.get(channel_id, ()) if a["at"] >= since.isoformat()][:limit]


# --- proof stills ---------------------------------------------------------------

def proof_path(overlay_id: str) -> Path:
    return PROOF_DIR / f"{Path(overlay_id).name}.jpg"


async def capture_proof(segment_file: Path, overlay_id: str, offset_s: float = 2.0) -> bool:
    """Grab one frame, ``offset_s`` into an aired segment, as proof the overlay was
    burned in. Output-side seek: these segments have a single keyframe."""
    PROOF_DIR.mkdir(parents=True, exist_ok=True)
    out = proof_path(overlay_id)
    tmp = out.with_suffix(".tmp.jpg")
    proc = await asyncio.create_subprocess_exec(
        config.FFMPEG, "-v", "error", "-y", "-i", str(segment_file), "-ss", f"{offset_s:.2f}",
        "-frames:v", "1", "-vf", "scale=640:-2", "-q:v", "4", str(tmp),
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
    _, err = await proc.communicate()
    if proc.returncode != 0 or not tmp.exists() or tmp.stat().st_size == 0:
        log.debug("proof capture failed for %s: %s", overlay_id, err.decode(errors="ignore")[:200])
        tmp.unlink(missing_ok=True)
        return False
    tmp.replace(out)
    if storage.enabled():
        try:
            await asyncio.to_thread(storage.put_proof, out)
        except storage.StorageError as exc:
            log.warning("proof still for %s: %s", overlay_id, exc)
            return False
        finally:
            out.unlink(missing_ok=True)
    return True


def sweep_proof(max_age: int = PROOF_RETENTION_S) -> int:
    if not PROOF_DIR.exists():
        return 0
    cutoff = time.time() - max_age
    n = 0
    for p in PROOF_DIR.glob("*.jpg"):
        try:
            if p.stat().st_mtime < cutoff:
                p.unlink()
                n += 1
        except OSError:
            continue
    return n


tracking = Tracking()
