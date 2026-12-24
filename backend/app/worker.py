"""Async transcode worker pool + overlay-segment cache + discontinuity tracking.

The manifest builder asks the pool whether the overlaid version of a given
segment is ready. If it is, the manifest points at our copy; if not, the job is
queued and the manifest falls back to the origin segment for that beat so
playback never stalls.
"""
from __future__ import annotations

import asyncio
import itertools
import logging
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Awaitable, Callable, Optional

from . import config, storage
from .codecs import VideoParams
from .transcode import transcode_segment

log = logging.getLogger("overlay.worker")


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%H:%M:%S.%f")[:-3]


class JobStatus(str, Enum):
    PENDING = "pending"
    PROCESSING = "processing"
    READY = "ready"
    FAILED = "failed"


@dataclass
class Job:
    """One segment of one variant, rendered with every overlay that covers it.

    ``overlay_id`` is the *composition* id: the overlay's own id when a single
    overlay covers the segment (so paths and keys are unchanged from before
    stacking), or a stable id for the set when several do."""
    channel_id: str
    variant_index: int
    overlay_id: str
    seq: int
    origin_url: str
    vp: VideoParams
    images: list          # art per layer, same order as ``layers``
    layers: list          # codecs.Layer per covering overlay
    seg_duration: float   # this segment's own length (for the art fade sync)
    mux_offset: float     # >=0 output_ts_offset so the composition stays continuous
    # When the segment's turn in the output playlist comes (time.monotonic()); it has
    # to be ready by then or viewers get the origin segment.
    due: Optional[float] = None
    seg: Optional[object] = None   # the origin's manifest.MediaSegment
    retried: bool = False
    source: Optional[Path] = None  # the origin segment once downloaded

    @property
    def key(self) -> tuple:
        return (self.channel_id, self.variant_index, self.overlay_id, self.seq)

    @property
    def overlay_type(self) -> str:
        return "+".join(ly.overlay_type for ly in self.layers)


def _out_path(channel_id: str, variant_index: int, overlay_id: str, seq: int) -> Path:
    return config.SEGMENT_DIR / channel_id / str(variant_index) / overlay_id / f"{seq}.ts"


# The stages a segment goes through, in order.
STAGES = ("fetch", "wait", "encode", "upload")

# Origin segments downloaded at once. Waiting on the network costs no CPU, so this is
# separate from the encoders: a slow origin does not keep one idle.
FETCHERS = 12
FETCH_TIMEOUT = 10.0


class TranscodePool:
    def __init__(self, workers: int = config.MAX_TRANSCODE_WORKERS) -> None:
        self._workers = workers
        # Most urgent first: (already due, due time, arrival, job).
        self._queue: asyncio.PriorityQueue[tuple] = asyncio.PriorityQueue()
        self._arrival = itertools.count()
        self._to_fetch: asyncio.PriorityQueue[tuple] = asyncio.PriorityQueue()
        self._fetch: Optional[Callable[[str, Path], Awaitable[None]]] = None
        self._obsolete: Callable[[Job], bool] = lambda job: False
        self._status: dict[tuple, JobStatus] = {}
        self._errors: dict[tuple, str] = {}
        # Where a segment uploaded to S3 is fetched from (empty on local disk).
        self._urls: dict[tuple, str] = {}
        # When each key was last touched, so finished work can be forgotten.
        self._seen: dict[tuple, float] = {}
        self._tasks: list[asyncio.Task] = []
        # Recent wall-clock transcode times per channel (seconds, queueing
        # included), so the scheduler can say how soon an overlay can start.
        self._durations: dict[str, deque] = {}
        self._queued_at: dict[tuple, float] = {}
        # Seconds each stage took, per job; and recent ones, for the health report.
        self._timings: dict[tuple, dict] = {}
        self._recent: deque = deque(maxlen=300)
        self._status_cb: Optional[Callable[[dict], Awaitable[None]]] = None

    def set_status_callback(self, cb: Callable[[dict], Awaitable[None]]) -> None:
        self._status_cb = cb

    def set_obsolete_check(self, check: Callable[[Job], bool]) -> None:
        """``check(job)`` is True when no viewer can be given the segment any more, so a
        job still waiting is dropped instead of taking an encoder from one that matters."""
        self._obsolete = check

    def set_fetcher(self, fetch: Callable[[str, Path], Awaitable[None]]) -> None:
        """``await fetch(url, path)`` downloads an origin segment. Without one, or when it
        fails, ffmpeg downloads the segment itself."""
        self._fetch = fetch

    def _is_obsolete(self, job: Job) -> bool:
        try:
            return self._obsolete(job)
        except Exception as exc:  # noqa: BLE001 - never lose a segment over the check
            log.warning("could not tell whether seq=%s is still needed: %s", job.seq, exc)
            return False

    def _put(self, job: Job, queue: Optional[asyncio.PriorityQueue] = None) -> None:
        # What is already due comes last: viewers have most likely been given the origin
        # segment, so it must not hold up segments that can still make it.
        due = job.due if job.due is not None else 0.0
        overdue = job.due is not None and job.due <= time.monotonic() + 0.1
        (queue or self._queue).put_nowait((overdue, due, next(self._arrival), job))

    def _forget(self, key: tuple) -> None:
        for d in (self._status, self._errors, self._urls, self._timings, self._seen,
                  self._queued_at):
            d.pop(key, None)

    def prune(self, max_age: float) -> int:
        """Forget jobs finished longer than ``max_age`` ago.

        One key is kept per (channel, variant, overlay, segment), so without
        this the map grows for the life of the process — on a channel running
        continuously that is unbounded. Only settled work is dropped: a key
        still PENDING or PROCESSING is what the manifest gate reads, and
        removing it would make a segment look un-queued and be transcoded
        twice. The segments themselves are already gone by then (the retention
        sweep uses the same window), so a later request re-queues rather than
        trusting a stale READY."""
        cutoff = time.monotonic() - max_age
        done = (JobStatus.READY, JobStatus.FAILED)
        stale = [k for k, seen in self._seen.items()
                 if seen < cutoff and self._status.get(k) in done]
        for key in stale:
            self._forget(key)
        if stale:
            log.info("pruned %d settled transcode record(s); %d tracked",
                     len(stale), len(self._status))
        return len(stale)

    def transcode_seconds(self, channel_id: str, pct: float = 0.9) -> Optional[float]:
        """The ``pct`` percentile of this channel's recent transcode times, from
        queueing to done, or None with no history yet."""
        d = self._durations.get(channel_id)
        if not d:
            return None
        ordered = sorted(d)
        return ordered[min(len(ordered) - 1, int(pct * len(ordered)))]

    def timing_of(self, channel_id: str, variant_index: int, overlay_id: str,
                  seq: int) -> Optional[dict]:
        """Seconds spent per stage, and ``spare``: how long before its turn on air the
        segment was ready (negative when it was late)."""
        return self._timings.get((channel_id, variant_index, overlay_id, seq))

    def timing_summary(self) -> dict:
        """The 90th percentile of each stage over recent segments. For ``spare`` it is
        the 10th: nine segments in ten had at least that much time left."""
        out: dict = {"segments": len(self._recent)}
        for name in STAGES + ("spare",):
            vals = sorted(t[name] for t in self._recent if t.get(name) is not None)
            if vals:
                pct = 0.1 if name == "spare" else 0.9
                out[name] = vals[min(len(vals) - 1, int(pct * len(vals)))]
        return out

    def late_stage(self, channel_id: str, variants: int, overlay_id: str, seq: int) -> str:
        """Why a segment is not ready on every variant, in a few words for an alert."""
        states = [self._status.get((channel_id, vi, overlay_id, seq)) for vi in range(variants)]
        if JobStatus.FAILED in states:
            return "transcode failed"
        if self._fetch and any(st == JobStatus.PENDING and "fetch" not in
                               self._timings.get((channel_id, vi, overlay_id, seq), {})
                               for vi, st in enumerate(states)):
            return "slow origin"
        if JobStatus.PENDING in states or None in states:
            return "waiting for a free encoder"
        return "transcode late"

    def tracked(self) -> int:
        """How many transcode records are held, so health can show the prune
        is keeping up rather than leaving it to be discovered as memory growth."""
        return len(self._status)

    def _set(self, key: tuple, status: JobStatus) -> None:
        """Record a job's status and when it was touched, so prune() can tell
        settled work from work the manifest gate is still waiting on."""
        self._status[key] = status
        self._seen[key] = time.monotonic()

    def start(self) -> None:
        for _ in range(self._workers):
            self._tasks.append(asyncio.create_task(self._run()))
        if self._fetch:
            for _ in range(FETCHERS):
                self._tasks.append(asyncio.create_task(self._run_fetch()))

    async def stop(self) -> None:
        for t in self._tasks:
            t.cancel()

    def status_of(self, channel_id: str, variant_index: int, overlay_id: str,
                  seq: int) -> Optional[JobStatus]:
        return self._status.get((channel_id, variant_index, overlay_id, seq))

    def error_of(self, channel_id: str, variant_index: int, overlay_id: str,
                 seq: int) -> Optional[str]:
        return self._errors.get((channel_id, variant_index, overlay_id, seq))

    def url_of(self, channel_id: str, variant_index: int, overlay_id: str,
               seq: int) -> Optional[str]:
        """The CDN address of a READY segment, or None when S3 is off."""
        return self._urls.get((channel_id, variant_index, overlay_id, seq))

    def segment_path(self, channel_id: str, variant_index: int, overlay_id: str,
                     seq: int) -> Path:
        return _out_path(channel_id, variant_index, overlay_id, seq)

    def ensure(self, job: Job) -> JobStatus:
        """Return the current status, queuing the job the first time it's seen.

        Reuses an already-rendered file across restarts when present on disk.
        """
        st = self._status.get(job.key)
        if st is not None:
            return st
        out = _out_path(*job.key)
        # (With S3 on, a file here is one still waiting to be uploaded, never a result.)
        if not storage.enabled() and out.exists() and out.stat().st_size > 0:
            self._set(job.key, JobStatus.READY)
            return JobStatus.READY
        self._set(job.key, JobStatus.PENDING)
        self._queued_at[job.key] = time.monotonic()
        self._put(job, self._to_fetch if self._fetch else self._queue)
        log.info("transcode QUEUED  ch=%s v%s seq=%s overlay=%s qdepth=%d origin=%s",
                 job.channel_id, job.variant_index, job.seq, job.overlay_id,
                 self._queue.qsize(), job.origin_url)
        return JobStatus.PENDING

    async def _emit(self, job: Job, status: JobStatus, error: str = "") -> None:
        if self._status_cb is None:
            return
        await self._status_cb({
            "type": "segment_status",
            "channel_id": job.channel_id,
            "variant_index": job.variant_index,
            "overlay_id": job.overlay_id,
            "seq": job.seq,
            "status": status.value,
            "error": error[:300],
        })

    async def _store(self, job: Job, out: Path) -> tuple[bool, str]:
        """Upload a finished segment and drop the local file, whatever happens. The
        segment is only READY after this, so no playlist can name a missing object."""
        try:
            self._urls[job.key] = await asyncio.to_thread(storage.put_segment, out, *job.key)
            return True, ""
        except storage.StorageError as exc:
            log.warning("seq=%s overlay=%s: %s", job.seq, job.overlay_id, exc)
            return False, str(exc)
        finally:
            out.unlink(missing_ok=True)

    @staticmethod
    def _time_to_retry(job: Job, took: float) -> bool:
        return job.due is not None and time.monotonic() + max(took, 1.0) < job.due

    def _drop_if_obsolete(self, job: Job) -> bool:
        if not self._is_obsolete(job):
            return False
        log.info("transcode SKIPPED ch=%s v%s seq=%s overlay=%s: no longer needed",
                 job.channel_id, job.variant_index, job.seq, job.overlay_id)
        self._drop_source(job)
        self._forget(job.key)
        return True

    @staticmethod
    def _drop_source(job: Job) -> None:
        if job.source is not None:
            job.source.unlink(missing_ok=True)
            job.source = None

    async def _run_fetch(self) -> None:
        while True:
            job = (await self._to_fetch.get())[-1]
            if self._drop_if_obsolete(job):
                continue
            # A .ts under SEGMENT_DIR, so the retention sweep collects any left by a crash.
            path = config.SEGMENT_DIR / "_src" / f"{uuid.uuid4().hex}.ts"
            started = time.monotonic()
            for attempt in (1, 2):
                try:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    await asyncio.wait_for(self._fetch(job.origin_url, path), FETCH_TIMEOUT)
                    job.source = path
                    break
                except Exception as exc:  # noqa: BLE001 - ffmpeg gets a go at it next
                    path.unlink(missing_ok=True)
                    log.warning("download of seq=%s v%s failed (try %d): %s", job.seq,
                                job.variant_index, attempt, str(exc) or type(exc).__name__)
            self._timings[job.key] = {"fetch": round(time.monotonic() - started, 2)}
            self._put(job)

    async def _run(self) -> None:
        while True:
            job = (await self._queue.get())[-1]
            if self._drop_if_obsolete(job):
                self._queue.task_done()
                continue
            self._set(job.key, JobStatus.PROCESSING)
            await self._emit(job, JobStatus.PROCESSING)
            started = time.monotonic()
            took = self._timings.setdefault(job.key, {})
            took["wait"] = round(max(0.0, started - self._queued_at.get(job.key, started)
                                     - took.get("fetch", 0.0)), 2)
            log.info("transcode STARTED ch=%s v%s seq=%s overlay=%s type=%s at=%s",
                     job.channel_id, job.variant_index, job.seq, job.overlay_id,
                     job.overlay_type, _now_iso())
            try:
                out = _out_path(*job.key)
                if storage.enabled():
                    for image in job.images:
                        if not Path(image).exists():
                            await asyncio.to_thread(storage.ensure_art, image)
                ok, err = await transcode_segment(
                    str(job.source or job.origin_url), job.images, job.vp, job.layers,
                    job.seg_duration, job.mux_offset, out,
                    # A second try draws with the original graph, in case the fast one
                    # is what this segment does not get on with.
                    **({"fast": False} if job.retried else {}))
                encoded = time.monotonic()
                ms = int((encoded - started) * 1000)
                took["encode"] = round(encoded - started, 2)
                if not ok and not job.retried and self._time_to_retry(job, encoded - started):
                    log.warning("transcode RETRY   ch=%s v%s seq=%s: %s", job.channel_id,
                                job.variant_index, job.seq, err[-300:])
                    job.retried = True
                    self._drop_source(job)   # it may be damaged: ffmpeg downloads it anew
                    self._set(job.key, JobStatus.PENDING)
                    self._put(job)
                    continue
                size = out.stat().st_size if ok and out.exists() else 0
                if ok and storage.enabled():
                    ok, err = await self._store(job, out)
                    took["upload"] = round(time.monotonic() - encoded, 2)
                queued = self._queued_at.pop(job.key, started)
                if ok:
                    self._durations.setdefault(job.channel_id, deque(maxlen=60)).append(
                        time.monotonic() - queued)
                    self._set(job.key, JobStatus.READY)
                    if job.due is not None:
                        took["spare"] = round(job.due - time.monotonic(), 2)
                    self._recent.append(took)
                    log.info("transcode DONE    ch=%s v%s seq=%s overlay=%s in %dms "
                             "(%d bytes) at=%s %s", job.channel_id, job.variant_index,
                             job.seq, job.overlay_id, ms, size, _now_iso(),
                             " ".join(f"{k}={v}s" for k, v in took.items()))
                    await self._emit(job, JobStatus.READY)
                else:
                    self._set(job.key, JobStatus.FAILED)
                    self._errors[job.key] = err
                    log.warning("transcode FAILED ch=%s v%s seq=%s after %dms",
                                job.channel_id, job.variant_index, job.seq, ms)
                    await self._emit(job, JobStatus.FAILED, err)
            except Exception as exc:  # noqa: BLE001 - keep the worker alive
                self._set(job.key, JobStatus.FAILED)
                self._errors[job.key] = str(exc)
                log.exception("transcode EXCEPTION ch=%s v%s seq=%s: %s",
                              job.channel_id, job.variant_index, job.seq, exc)
                await self._emit(job, JobStatus.FAILED, str(exc))
            finally:
                self._drop_source(job)
                if self._status.get(job.key) != JobStatus.PENDING:   # not being retried
                    self._queued_at.pop(job.key, None)
                self._queue.task_done()


pool = TranscodePool()
