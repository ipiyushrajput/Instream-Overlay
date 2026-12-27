"""FastAPI application: manifest mirror + overlay injection + operator API."""
from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import shutil
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

import httpx
from fastapi import (FastAPI, File, Form, HTTPException, Request, UploadFile, WebSocket,
                     WebSocketDisconnect)
from fastapi.middleware.cors import CORSMiddleware
from fastapi import Response
from fastapi.responses import FileResponse, PlainTextResponse

from . import adpolicy, automation, config, db, epg, manifest, retention, storage
from .adbreaks import AdBreak, BreakTracker, is_ad_like
from . import codecs as _codecs
from .codecs import (ANIMATIONS, LOGO_CORNERS, Layer, SQUEEZE_TYPES, layer_order,
                     video_params_from_variant)
from .library import (MAX_MOTION_BYTES, MAX_UPLOAD_BYTES, TYPES, LibraryError, TypeSpec, library,
                      render_preview, validate_and_store)
from .models import (Channel, CreateOverlayRelativeRequest, CreateOverlayRequest,
                     IngestRequest, OverlayEvent, OverlayRule, RuleRequest,
                     UpdateChannelRequest, UpdateOverlayRequest, VariantInfo)
from .store import new_id, store
from .timeline import VariantTimeline
from .tracking import capture_proof, proof_path, sweep_proof, tracking
from .transcode import variant_video_params
from .worker import Job, JobStatus, pool

# Per-(channel, variant) frozen-decision timelines.
_timelines: dict[tuple, VariantTimeline] = {}
# Per-(channel, rendition idx) fallback timelines, used only before any video
# variant has been polled (so a rendition still holds back by the buffer).
_rendition_timelines: dict[tuple, VariantTimeline] = {}
# Remembered rendition segment URLs/tags by seq (keyed by (channel, idx)) so a
# rendition can supply a URL for any seq in the mirrored video window, even after
# the origin rendition playlist scrolls that seq off.
_rendition_segs: dict[tuple, dict[int, tuple]] = {}


def _timeline(channel_id: str, variant_index: int) -> VariantTimeline:
    key = (channel_id, variant_index)
    if key not in _timelines:
        _timelines[key] = VariantTimeline()
    return _timelines[key]


def _rendition_timeline(channel_id: str, idx: int) -> VariantTimeline:
    key = (channel_id, idx)
    if key not in _rendition_timelines:
        _rendition_timelines[key] = VariantTimeline()
    return _rendition_timelines[key]


def _most_advanced_video_timeline(channel_id: str) -> Optional[VariantTimeline]:
    """The video variant timeline that has frozen the furthest — i.e. the one the
    player is actively polling. Renditions mirror THIS timeline's exact frozen
    structure (discontinuities, DISCONTINUITY-SEQUENCE, MEDIA-SEQUENCE), so they
    can never disagree with the video, and they follow whichever ABR level is
    playing instead of freezing on a fixed variant that isn't being requested."""
    best = None
    for (cid, _vi), tl in _timelines.items():
        if cid == channel_id and tl.frozen:
            if best is None or tl.max_frozen_seq > best.max_frozen_seq:
                best = tl
    return best


def _reconstruct_seg_url(template: str, seq: int) -> Optional[str]:
    """Build a rendition segment URL for ``seq`` from a sibling URL template by
    replacing its trailing numeric run (e.g. seg_0115651.vtt -> seg_0115660.vtt),
    preserving zero-padding. Used when a needed seq is no longer in the origin
    rendition window but is still inside the mirrored video window."""
    m = re.search(r"(\d+)(\.\w+)$", template)
    if not m:
        return None
    width = len(m.group(1))
    return template[:m.start(1)] + str(seq).zfill(width) + m.group(2)


# Per-channel ad breaks, read from one variant's playlist markers: the first, unless only
# another one carries them.
_trackers: dict[str, BreakTracker] = {}
_ad_variant: dict[str, int] = {}
_ad_searched: dict[str, float] = {}
AD_SEARCH_INTERVAL = 30.0


def _tracker(channel_id: str) -> BreakTracker:
    t = _trackers.get(channel_id)
    if t is None:
        t = _trackers[channel_id] = BreakTracker(channel_id)
        # Breaks seen before a restart, so one in progress is still known.
        since = datetime.now(timezone.utc) - timedelta(hours=2)
        for row in db.load_ad_breaks(channel_id, since=since):
            start = _parse_pdt(row["start"])
            if start is None:
                continue
            t.breaks.append(AdBreak(id=row["id"], start=start, end=_parse_pdt(row["end"]),
                                    source=row["source"] or "",
                                    planned_duration=row["planned_duration"],
                                    closed_by=row["closed_by"], max_open=t.max_open))
        t.breaks.sort(key=lambda b: b.start)
        t._n = len(t.breaks)
    return t


# When each channel's ad markers were last read, and since when it has been watched.
_ad_read: dict[str, datetime] = {}
_ad_watched: dict[str, datetime] = {}
_ad_unread: set = set()                 # channels already reported as not being read
AD_READ_LIMIT = timedelta(seconds=30)


def _forget_ads(channel_id: str) -> None:
    for d in (_trackers, _ad_variant, _ad_searched, _ad_read, _ad_watched):
        d.pop(channel_id, None)
    _ad_unread.discard(channel_id)


def _ads_unread(ch: Channel) -> bool:
    """Whether an active channel's ad markers have gone unread for too long, so breaks may
    be missed. (A stopped channel is not read at all, and says so by its status.)"""
    since = max(filter(None, (_ad_read.get(ch.id), _ad_watched.get(ch.id))), default=None)
    return ch.status == "active" and since is not None \
        and datetime.now(timezone.utc) - since > AD_READ_LIMIT


# The playlist last served for each variant and rendition: (when, text). Once a channel
# is stopped its viewers get this one, marked as ended.
_last_served: dict[tuple, tuple] = {}


def _ended(channel_id: str, name) -> PlainTextResponse:
    """A stopped channel's playlist: what was listed when it stopped, and the end. A player
    plays that out and finishes; one that was not watching is told the channel is gone."""
    at, text = _last_served.get((channel_id, name), (0.0, None))
    if text is None:
        raise HTTPException(410, "channel is stopped")
    return PlainTextResponse(text.rstrip("\n") + "\n#EXT-X-ENDLIST\n",
                             media_type="application/vnd.apple.mpegurl")


def _require_active(ch: Channel) -> None:
    if ch.status == "stopped":
        raise HTTPException(409, {"code": "stopped", "message": "Start the channel first"})


def _drop_timelines(channel_id: str) -> None:
    for key in [k for k in _timelines if k[0] == channel_id]:
        _timelines.pop(key, None)
    for key in [k for k in _rendition_timelines if k[0] == channel_id]:
        _rendition_timelines.pop(key, None)
    for key in [k for k in _rendition_segs if k[0] == channel_id]:
        _rendition_segs.pop(key, None)
    _synth_pdt.pop(channel_id, None)


# Per-channel synthesized PROGRAM-DATE-TIME (seq -> ISO) for origins that ship
# no PDT at all. Assigned once per segment from the wall clock and reused so the
# value is stable across reloads (required for playlist immutability).
_synth_pdt: dict[str, dict[int, str]] = {}


def _ensure_pdt(channel_id: str, pl) -> bool:
    """Ensure every segment has a PDT. If the origin already provides one
    (top-of-playlist or per-segment), the parser's forward-fill has it covered
    and we do nothing. If there is none at all, synthesize from UTC wall clock,
    anchored once per segment so it stays stable. Returns True if PDT is present
    (native or synthesized)."""
    if any(s.pdt for s in pl.segments):
        return True
    if not pl.segments:
        return False
    pl.synthetic_pdt = True
    synth = _synth_pdt.setdefault(channel_id, {})
    running = None
    for seg in pl.segments:
        if seg.seq in synth:
            seg.pdt = synth[seg.seq]
            running = _parse_pdt(seg.pdt)
        else:
            if running is None:
                running = datetime.now(timezone.utc)
            seg.pdt = running.isoformat()
            synth[seg.seq] = seg.pdt
        running = running + timedelta(seconds=seg.duration or 0.0)
    # Prune entries below the current window.
    window_min = pl.segments[0].seq
    for s in [s for s in synth if s < window_min - 50]:
        synth.pop(s, None)
    return True


async def _download(url: str, path: Path) -> None:
    """Save an origin segment to ``path``, over the connections kept open to the origin."""
    async with app.state.http.stream("GET", url) as resp:
        resp.raise_for_status()
        size = 0
        with path.open("wb") as f:
            async for chunk in resp.aiter_bytes(256 * 1024):
                f.write(chunk)
                size += len(chunk)
    if not size:
        raise ValueError("empty segment")


async def _channel_media(channel_id: str, origin_uri: str, fresh: bool = False):
    """Fetch + parse a channel's origin media playlist, with PDT ensured. ``fresh`` skips
    the cache, so a new segment is seen at once."""
    text = await _fetch_origin_cached(app.state.http, origin_uri, 0.0 if fresh else None)
    pl = manifest.parse_media(text, origin_uri)
    _ensure_pdt(channel_id, pl)
    return pl


# Short-TTL cache of origin manifests, shared across player + status requests so
# we don't hammer the origin (one fetch per variant per ~1.5s instead of one per
# caller). Keyed by origin child URL.
_origin_cache: dict[str, tuple[float, str]] = {}
_origin_locks: dict[str, asyncio.Lock] = {}
ORIGIN_CACHE_TTL = 1.5


async def _fetch_origin_cached(http: httpx.AsyncClient, url: str,
                               max_age: Optional[float] = None) -> str:
    max_age = ORIGIN_CACHE_TTL if max_age is None else max_age
    now = time.monotonic()
    hit = _origin_cache.get(url)
    if hit and now - hit[0] < max_age:
        return hit[1]
    lock = _origin_locks.setdefault(url, asyncio.Lock())
    async with lock:
        hit = _origin_cache.get(url)
        # (Fetched by someone else while this call waited for the lock: new enough.)
        if hit and (hit[0] >= now or time.monotonic() - hit[0] < max_age):
            return hit[1]
        resp = await http.get(url)
        resp.raise_for_status()
        _origin_cache[url] = (time.monotonic(), resp.text)
        return resp.text


def _parse_pdt(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _live_edge_pdt(pl: manifest.MediaPlaylist) -> Optional[datetime]:
    """Wall-clock at the live edge = last segment's PDT + its duration."""
    if not pl.segments:
        return None
    pdt = _parse_pdt(pl.segments[-1].pdt)
    if pdt is None:
        return None
    return pdt + timedelta(seconds=pl.segments[-1].duration or 0.0)


def _output_edge(ch: Channel, origin_edge: Optional[datetime],
                 target_duration: Optional[int]) -> Optional[datetime]:
    """Where viewers are: the origin's live edge less the hold-back.

    Overlay status has to be judged here, not at the origin edge. The output is held
    `buffer x segment` seconds behind, so at the origin edge an overlay reads as over
    (and, before injection, as "expired") while viewers have yet to see it."""
    if origin_edge is None:
        return None
    return origin_edge - timedelta(seconds=_effective_buffer(ch) * (target_duration or 6))


def _overlay_status(overlay: OverlayEvent, edge: Optional[datetime]) -> str:
    """scheduled -> active -> completed, derived from the live edge."""
    injected = store.injected_count(overlay.id)
    if edge is None:
        return "scheduled"
    if overlay.outcome == "dropped":
        return "dropped"
    if edge < overlay.start_pdt:
        return "scheduled"
    if edge < overlay.end_pdt:
        return "active"
    # Window has fully passed the live edge.
    return "completed" if injected else "expired"


def _is_hevc(ch: Channel) -> bool:
    return any((v.codecs or "").lower().startswith(("hvc1", "hev1")) for v in ch.variants)


def _effective_buffer(ch: Channel) -> int:
    """Segments to hold behind the live edge. HEVC software encoding is much
    heavier than H.264, so we hold back more to give the transcoder headroom and
    avoid the buffering/freezing seen during HEVC overlay transitions."""
    base = config.BUFFER_SEGMENTS
    return base + config.HEVC_EXTRA_BUFFER if _is_hevc(ch) else base


log = logging.getLogger("overlay.api")

# Images uploaded outside the library (older clients): checked only for being an
# image, then re-encoded to PNG.
_ADHOC_SPEC = TypeSpec("custom", "Image", "graphic", "", False, False, "", "")


@asynccontextmanager
async def lifespan(app: FastAPI):
    config.ensure_dirs()
    config.setup_logging()
    _codecs.TEXT_DIR = config.DATA_DIR / "text"   # operator text for drawtext
    # Refuse to start on missing configuration, naming what is absent, rather
    # than failing later inside a driver with an error that does not say why.
    config.require_settings()
    log.info("starting up: env=%s public=%s buffer=%d segs, workers=%d, hwaccel=%s, "
             "verify_tls=%s, data=%s", config.ENV_NAME, config.PUBLIC_BASE_URL,
             config.BUFFER_SEGMENTS, config.MAX_TRANSCODE_WORKERS, config.HWACCEL,
             config.VERIFY_TLS, config.DATA_DIR)
    db.init()
    store.load_from_db()
    library.load()
    if storage.enabled():
        storage.submit(library.fetch_missing)
    tracking.load()
    tracking.notify = _notify_alert
    app.state.http = httpx.AsyncClient(timeout=config.ORIGIN_TIMEOUT,
                                       follow_redirects=True,
                                       verify=config.VERIFY_TLS)
    pool.set_status_callback(_on_segment_status)
    pool.set_obsolete_check(_job_obsolete)
    pool.set_fetcher(_download)
    pool.start()
    # Background pre-warm: transcode overlays across all variants the moment their
    # segments appear at the origin, well ahead of the held-back output edge.
    app.state.prewarm = asyncio.create_task(_prewarm_loop())
    # Background sweep: transcoded segments are only needed while inside the
    # output window, and without this they accumulate until the disk fills.
    app.state.retention = asyncio.create_task(_retention_loop())
    yield
    app.state.prewarm.cancel()
    app.state.retention.cancel()
    await pool.stop()
    tracking.flush(force=True)
    await app.state.http.aclose()


app = FastAPI(title="Instream Overlay", lifespan=lifespan)
# Behind nginx the UI and API share one origin, so the browser makes no
# cross-origin calls; this list only matters for the Vite dev server and for
# calling the backend directly. It comes from the TVPS_ENV row (config.py).
app.add_middleware(
    CORSMiddleware, allow_origins=config.CORS_ORIGINS, allow_methods=["*"],
    allow_headers=["*"], expose_headers=["*"],
)


# --- websocket status ------------------------------------------------------

_ws_clients: set[WebSocket] = set()


WS_SEND_LIMIT = 2.0


async def _broadcast(message: dict) -> None:
    """Tell every open console. One that has stalled is dropped (it reconnects by itself):
    waiting for it would hold up whoever is telling, ad-break detection included."""
    async def send(ws: WebSocket) -> None:
        try:
            await asyncio.wait_for(ws.send_json(message), WS_SEND_LIMIT)
        except Exception:  # noqa: BLE001
            _ws_clients.discard(ws)

    if _ws_clients:
        await asyncio.gather(*(send(ws) for ws in list(_ws_clients)))


@app.websocket("/ws")
async def ws_endpoint(ws: WebSocket):
    await ws.accept()
    _ws_clients.add(ws)
    try:
        while True:
            await ws.receive_text()
    except WebSocketDisconnect:
        pass
    finally:
        _ws_clients.discard(ws)


async def _on_segment_status(message: dict) -> None:
    await _broadcast(message)
    if message.get("status") == "failed":
        cid, comp = message.get("channel_id"), message.get("overlay_id")
        await tracking.alert(cid, "transcode_failed", "error",
                             f"Transcoding failed for segment {message.get('seq')} "
                             f"(variant {message.get('variant_index')}): {message.get('error') or 'unknown error'}",
                             overlay_id=(store.comp_members(comp) or (comp,))[0],
                             key=f"{cid}:transcode_failed:{comp}")


async def _notify_alert(channel_id: str, alert: dict) -> None:
    """Show an alert in open consoles and POST it to the channel's webhook."""
    await _broadcast({"type": "alert", "channel_id": channel_id, "alert": alert})
    ch = store.get_channel(channel_id)
    url = ch.alert_webhook_url if ch else None
    if not url:
        return
    async def post():
        try:
            await app.state.http.post(url, json={"source": "tvpstudio", "channel": ch.name, **alert},
                                      timeout=5.0)
        except Exception as exc:  # noqa: BLE001
            log.warning("alert webhook failed ch=%s: %s", channel_id, exc)
    asyncio.create_task(post())


# --- helpers ---------------------------------------------------------------

async def _fetch_text(url: str) -> str:
    resp = await app.state.http.get(url)
    resp.raise_for_status()
    return resp.text


# --- ingest ----------------------------------------------------------------

def _probe_master(text: str, master_url: str) -> tuple[list[VariantInfo], list[str], list[dict]]:
    """Parse a master playlist into VariantInfos + preserved header lines +
    audio/subtitle renditions."""
    if not manifest.is_master(text):
        return ([VariantInfo(index=0, origin_uri=master_url,
                             inf_line="#EXT-X-STREAM-INF:BANDWIDTH=2000000")], [], [])
    master = manifest.parse_master(text, master_url)
    if not master.variants:
        raise HTTPException(400, "No variants found in master playlist")
    variants = []
    for idx, mv in enumerate(master.variants):
        vp = video_params_from_variant(mv.codecs, mv.resolution,
                                       mv.frame_rate, mv.bandwidth)
        variants.append(VariantInfo(
            index=idx, origin_uri=mv.uri, inf_line=mv.inf_line,
            codecs=mv.codecs, resolution=mv.resolution,
            frame_rate=mv.frame_rate, bandwidth=mv.bandwidth,
            width=vp.width, height=vp.height, fps=vp.fps,
            profile=vp.profile, level=vp.level, pix_fmt=vp.pix_fmt,
            bitrate_kbps=vp.bitrate_kbps, has_audio=vp.has_audio))
    renditions = [{"idx": r.idx, "line": r.line, "origin_uri": r.origin_uri,
                   "name": r.name} for r in master.renditions]
    return (variants, master.other_lines, renditions)


@app.post("/api/ingest", response_model=Channel)
async def ingest(req: IngestRequest):
    try:
        text = await _fetch_text(req.master_url)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, f"Failed to fetch master: {exc}")

    variants, master_other_lines, renditions = _probe_master(text, req.master_url)
    channel = Channel(id=new_id(), name=req.name or "channel",
                      master_url=req.master_url, variants=variants,
                      master_other_lines=master_other_lines, renditions=renditions)
    store.add_channel(channel)
    log.info("ingested channel=%s master=%s variants=%d", channel.id,
             req.master_url, len(variants))
    for v in variants:
        log.info("  variant v%s: %s codecs=%s profile=%s level=%s fps=%s "
                 "bitrate=%skbps origin=%s", v.index, v.resolution, v.codecs,
                 v.profile, v.level, v.fps, v.bitrate_kbps, v.origin_uri)
    return channel


@app.get("/api/channels")
async def list_channels():
    return store.list_channels()


@app.get("/api/channels/{channel_id}", response_model=Channel)
async def get_channel(channel_id: str):
    ch = store.get_channel(channel_id)
    if not ch:
        raise HTTPException(404, "channel not found")
    return ch


@app.put("/api/channels/{channel_id}", response_model=Channel)
async def update_channel(channel_id: str, req: UpdateChannelRequest):
    ch = store.get_channel(channel_id)
    if not ch:
        raise HTTPException(404, "channel not found")
    if req.name is not None:
        ch.name = req.name
    if req.protect_ad_breaks is not None:
        ch.protect_ad_breaks = req.protect_ad_breaks
    if req.ad_guard_seconds is not None:
        ch.ad_guard_seconds = float(req.ad_guard_seconds)
    if req.alert_webhook_url is not None:
        url = req.alert_webhook_url.strip()
        if url and not re.match(r"^https?://", url):
            raise HTTPException(422, "the webhook must be an http(s) URL")
        ch.alert_webhook_url = url or None
    if req.master_url is not None and req.master_url != ch.master_url:
        # Re-probe the variants from the new origin and reset timelines.
        try:
            text = await _fetch_text(req.master_url)
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(502, f"Failed to fetch master: {exc}")
        variants, other, renditions = _probe_master(text, req.master_url)
        ch.master_url = req.master_url
        ch.variants = variants
        ch.master_other_lines = other
        ch.renditions = renditions
        _drop_timelines(channel_id)
        _forget_ads(channel_id)
    store.update_channel(ch)
    log.info("updated channel=%s name=%s", channel_id, ch.name)
    return ch


@app.get("/api/channels/{channel_id}/status")
async def channel_status(channel_id: str):
    """Live-edge + buffer info for the operator console."""
    ch = store.get_channel(channel_id)
    if not ch or not ch.variants:
        raise HTTPException(404, "channel not found")
    try:
        pl = await _channel_media(channel_id, ch.variants[0].origin_uri)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, f"the origin can't be read: {exc}")
    edge = _live_edge_pdt(pl)
    overlays = store.overlays_for_channel(channel_id)
    window = await _schedule_window(ch)
    lead = (datetime.fromisoformat(window["earliest_start_pdt"])
            - datetime.fromisoformat(window["output_edge_pdt"])).total_seconds()
    tracker = _tracker(channel_id)
    out_edge = datetime.fromisoformat(window["output_edge_pdt"])
    on_air_break = tracker.covering(out_edge)
    upcoming = sorted((b for b in tracker.breaks if b.start > out_edge), key=lambda b: b.start)
    read = _ad_read.get(channel_id)
    return {
        "ad_breaks_read": ch.status == "active" and not _ads_unread(ch),
        "ad_breaks_read_at": read.isoformat() if read else None,
        "protect_ad_breaks": ch.protect_ad_breaks,
        "ad_guard_seconds": ch.ad_guard_seconds,
        "in_ad_break": on_air_break is not None,
        "ad_break": on_air_break.to_dict() if on_air_break else None,
        "next_ad_break": upcoming[0].to_dict() if upcoming else None,
        "channel_id": channel_id,
        "name": ch.name,
        "status": ch.status,
        "codec": "hevc" if _is_hevc(ch) else "h264",
        "live_edge_pdt": edge.isoformat() if edge else None,
        "output_edge_pdt": window["output_edge_pdt"],
        "earliest_start_pdt": window["earliest_start_pdt"],
        "stream_clock_lag_s": window["stream_clock_lag_s"],
        "origin_has_pdt": edge is not None,
        "buffer_segments": _effective_buffer(ch),
        "target_duration": pl.target_duration,
        # Seconds after what viewers see now that an overlay can start.
        "min_lead_seconds": int(lead + 0.999),
        "segment_count": len(pl.segments),
        "overlay_count": len(overlays),
        "active_overlays": sum(1 for o in overlays
                               if _overlay_status(o, _output_edge(ch, edge, pl.target_duration))
                               == "active"),
    }


# --- overlays --------------------------------------------------------------

# --- overlay library --------------------------------------------------------

def _asset_out(a: dict) -> dict:
    base = f"{config.PUBLIC_BASE_URL}/uploads/"
    return {**a, "url": base + a["filename"],
            "poster_url": base + (a.get("poster") or a["filename"])}


@app.get("/api/overlay-types")
async def overlay_types():
    """The overlay types an operator can schedule, with each type's rules and its
    current default library image."""
    out = []
    for spec in TYPES.values():
        d = library.default_for(spec.key)
        out.append({"key": spec.key, "label": spec.label, "layer": spec.layer,
                    "description": spec.description, "full_frame": spec.full_frame,
                    "pocket_transparent": spec.pocket_transparent,
                    "default_asset_id": d["id"] if d else None,
                    "count": len(library.list(spec.key))})
    return out


@app.get("/api/assets")
async def list_assets(overlay_type: Optional[str] = None):
    if overlay_type is not None and overlay_type not in TYPES:
        raise HTTPException(404, f"unknown overlay type '{overlay_type}'")
    return [_asset_out(a) for a in library.list(overlay_type)]


@app.post("/api/assets")
async def upload_asset(overlay_type: str = Form(...), name: str = Form(""),
                       file: UploadFile = File(...)):
    data = await file.read(MAX_MOTION_BYTES + 1)
    try:
        row = await asyncio.to_thread(library.add, overlay_type, name or
                                      Path(file.filename or "").stem, data)
    except LibraryError as exc:
        raise HTTPException(422, str(exc))
    await _broadcast({"type": "asset_added", "asset": _asset_out(row)})
    return _asset_out(row)


@app.patch("/api/assets/{asset_id}")
async def update_asset(asset_id: str, payload: dict):
    try:
        row = library.update(asset_id, name=payload.get("name"),
                             is_default=payload.get("is_default"))
    except KeyError:
        raise HTTPException(404, "asset not found")
    return _asset_out(row)


@app.delete("/api/assets/{asset_id}")
async def delete_asset(asset_id: str):
    a = library.get(asset_id)
    if a is None:
        raise HTTPException(404, "asset not found")
    now = datetime.now(timezone.utc)
    using = [o for o in store.all_overlays()
             if o.image_filename == a["filename"] and o.end_pdt > now]
    if using:
        raise HTTPException(409, f"{len(using)} scheduled overlay(s) still use this image; "
                                 "delete or change them first")
    rules = [r for ch in store.list_channels() for r in store.rules_for_channel(ch.id)
             if r.asset_id == asset_id]
    if rules:
        raise HTTPException(409, f"automation rule \"{rules[0].name}\" uses this image; "
                                 "change or delete the rule first")
    try:
        library.delete(asset_id)
    except LibraryError as exc:
        raise HTTPException(409, str(exc))
    return {"ok": True}


@app.get("/api/assets/{asset_id}/preview.jpg")
async def preview_asset(asset_id: str, channel_id: Optional[str] = None,
                        corner: Optional[str] = None, size: Optional[float] = None,
                        opacity: Optional[float] = None):
    """The image composited onto a real frame of ``channel_id`` (or a test pattern),
    through the exact filter graph the live transcode uses."""
    a = library.get(asset_id)
    if a is None:
        raise HTTPException(404, "asset not found")
    options = {k: v for k, v in (("corner", corner), ("size", size), ("opacity", opacity))
               if v is not None}
    source, width, height = None, 1920, 1080
    if channel_id:
        ch = store.get_channel(channel_id)
        if ch and ch.variants:
            v = max(ch.variants, key=lambda v: (v.width or 0))
            width, height = v.width or 1920, v.height or 1080
            try:
                pl = await _channel_media(ch.id, v.origin_uri)
                if pl.segments:
                    source = pl.segments[-1].uri
            except Exception as exc:  # noqa: BLE001 — fall back to the test pattern
                log.info("preview: origin unavailable for %s: %s", channel_id, exc)
    await _fetch_art(a["filename"])
    await _fetch_art(a.get("poster"))
    try:
        jpg = await render_preview(a, source, width, height, options)
    except LibraryError as exc:
        raise HTTPException(422, str(exc))
    return Response(jpg, media_type="image/jpeg", headers={"Cache-Control": "no-store"})


@app.get("/api/defaults")
async def list_default_overlays():
    """Each type's current default image (kept for older clients; the console
    reads /api/overlay-types and /api/assets)."""
    out = []
    for spec in TYPES.values():
        d = library.default_for(spec.key)
        if d:
            out.append({"overlay_type": spec.key, "label": spec.label,
                        "image_filename": d["filename"], "asset_id": d["id"],
                        "url": f"{config.PUBLIC_BASE_URL}/uploads/{d['filename']}"})
    return out


async def _fetch_art(filename: Optional[str]) -> None:
    """With S3 on, bring back overlay art that this server's local cache has lost."""
    if not filename or not storage.enabled() or (config.UPLOAD_DIR / Path(filename).name).exists():
        return
    try:
        await asyncio.to_thread(storage.ensure_art, filename)
    except storage.StorageError as exc:
        log.warning("%s", exc)
        raise HTTPException(503, "The image store can't be reached, try again")


async def _keep_art(filename: str) -> None:
    """With S3 on, save newly uploaded art there; the local copy is only a cache."""
    if not storage.enabled():
        return
    try:
        await asyncio.to_thread(storage.put_art, filename)
    except storage.StorageError as exc:
        (config.UPLOAD_DIR / filename).unlink(missing_ok=True)
        log.warning("%s", exc)
        raise HTTPException(503, "The image store can't be reached, try again")


@app.post("/api/overlays/upload")
async def upload_overlay(file: UploadFile = File(...)):
    """A one-off image outside the library (older clients). It is still decoded and
    re-encoded to PNG, so only pixels reach the transcoder."""
    config.ensure_dirs()
    data = await file.read(MAX_UPLOAD_BYTES + 1)
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(413, "the file is larger than 10 MB")
    name = f"{new_id()}.png"
    try:
        await asyncio.to_thread(validate_and_store, _ADHOC_SPEC, data, config.UPLOAD_DIR / name)
    except LibraryError as exc:
        raise HTTPException(422, str(exc))
    await _keep_art(name)
    return {"image_filename": name, "url": f"{config.PUBLIC_BASE_URL}/uploads/{name}"}


@app.post("/api/overlays/from-url")
async def overlay_from_url(payload: dict):
    """Import an overlay image from a URL the user provides (item 7)."""
    url = (payload or {}).get("url", "").strip()
    if not url:
        raise HTTPException(400, "url required")
    try:
        resp = await app.state.http.get(url)
        resp.raise_for_status()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, f"failed to fetch image: {exc}")
    config.ensure_dirs()
    name = f"{new_id()}.png"
    try:
        await asyncio.to_thread(validate_and_store, _ADHOC_SPEC, resp.content[:MAX_UPLOAD_BYTES + 1],
                                config.UPLOAD_DIR / name)
    except LibraryError as exc:
        raise HTTPException(422, str(exc))
    await _keep_art(name)
    return {"image_filename": name, "url": f"{config.PUBLIC_BASE_URL}/uploads/{name}"}


@app.get("/uploads/{filename}")
async def serve_upload(filename: str):
    await _fetch_art(filename)
    path = config.UPLOAD_DIR / Path(filename).name
    if not path.exists():
        raise HTTPException(404, "not found")
    return FileResponse(path)


# --- scheduling ------------------------------------------------------------

# Transcode time assumed before a channel has any history (queueing included).
DEFAULT_TRANSCODE_S = {"h264": 8.0, "hevc": 20.0}
START_MARGIN_S = 2.0
MAX_OVERLAY_SECONDS = 6 * 3600


_TEXT_LIMITS = {"title": 80, "subtitle": 100, "text": 400, "label": 40, "url": 500}


def _clean_options(overlay_type: str, options: Optional[dict]) -> dict:
    """Type options as stored: known keys only, text trimmed, numbers bounded, a
    countdown's target turned into a Unix time for the transcoder."""
    o = dict(options or {})
    out: dict = {}
    for k, limit in _TEXT_LIMITS.items():
        if isinstance(o.get(k), str) and o[k].strip():
            out[k] = o[k].strip()[:limit]
    for k, lo, hi in (("size", 0.02, 0.5), ("opacity", 0.05, 1.0), ("width", 0.25, 0.8),
                      ("speed", 20.0, 600.0), ("tz_offset_minutes", -900.0, 900.0)):
        if o.get(k) is not None:
            try:
                out[k] = min(hi, max(lo, float(o[k])))
            except (TypeError, ValueError):
                raise HTTPException(422, f"option {k} must be a number")
    if o.get("corner") in LOGO_CORNERS:
        out["corner"] = o["corner"]
    if o.get("animation") in ANIMATIONS:
        out["animation"] = o["animation"]
    if o.get("audio") in ("program", "clip"):
        out["audio"] = o["audio"]
    if overlay_type == "clock":
        out["mode"] = "countdown" if o.get("mode") == "countdown" else "clock"
        if out["mode"] == "countdown":
            target = o.get("target") or o.get("target_pdt")
            if target:
                t = _parse_pdt(str(target))
                if t is None:
                    raise HTTPException(422, "the countdown target must be a date and time")
                out["target"] = t.isoformat()
                out["target_epoch"] = t.timestamp()
            elif o.get("target_epoch"):
                out["target_epoch"] = float(o["target_epoch"])
            else:
                raise HTTPException(422, "a countdown needs a target time")
    if overlay_type == "qr" and out.get("url") and not re.match(r"^(https?://|[\w.-]+\.[a-z]{2,})", out["url"], re.I):
        raise HTTPException(422, "the QR code link should be a web address")
    return out


def _type_options(overlay_type: str, options: Optional[dict], filename: str,
                  asset_id: Optional[str]) -> tuple:
    """(options, image_filename, asset_id) after type-specific handling. A QR overlay
    with a link gets a code generated for that link instead of the library image."""
    opts = _clean_options(overlay_type, options)
    if overlay_type == "qr" and opts.get("url"):
        import segno
        digest = hashlib.sha1(opts["url"].encode()).hexdigest()[:16]
        name = f"qr_{digest}.png"
        path = config.UPLOAD_DIR / name
        if not path.exists():
            segno.make(opts["url"], error="m").save(str(path), scale=20, border=2,
                                                    dark="#000", light="#fff")
            if storage.enabled():
                storage.submit(storage.put_art, name)
        return opts, name, None
    return opts, filename, asset_id


def _resolve_art(overlay_type: str, asset_id: Optional[str],
                 image_filename: Optional[str]) -> tuple:
    """(image_filename, asset_id) for a new or edited overlay: a library image by
    id, a file by name, or the type's default library image."""
    if asset_id:
        a = library.get(asset_id)
        if a is None:
            raise HTTPException(404, "asset not found")
        if a["overlay_type"] != overlay_type:
            raise HTTPException(422, f"that image belongs to {TYPES[a['overlay_type']].label}, "
                                     f"not {TYPES[overlay_type].label}")
        return a["filename"], a["id"]
    if image_filename:
        name = Path(image_filename).name
        if not (config.UPLOAD_DIR / name).exists():
            raise HTTPException(400, "image_filename not uploaded")
        a = library.by_filename(name)
        return name, (a["id"] if a else None)
    d = library.default_for(overlay_type)
    if d is None:
        raise HTTPException(422, f"no image in the library for {overlay_type}")
    return d["filename"], d["id"]


async def _schedule_window(ch: Channel) -> dict:
    """Where the stream is, and the earliest an overlay can start.

    Segments up to the output edge are published and frozen; anything after it can
    still be overlaid, provided its transcode (every variant, in parallel) finishes
    before the segment is published. So the earliest start is the output edge plus
    this channel's recent 90th-percentile transcode time plus a small margin."""
    pl = await _channel_media(ch.id, ch.variants[0].origin_uri)
    origin_edge = _live_edge_pdt(pl)
    td = pl.target_duration or 6
    codec = "hevc" if _is_hevc(ch) else "h264"
    measured = pool.transcode_seconds(ch.id)
    transcode_s = max(measured or 0.0, DEFAULT_TRANSCODE_S[codec] if measured is None else 2.0)
    now = datetime.now(timezone.utc)
    if origin_edge is None:
        origin_edge = now
    output_edge = _output_edge(ch, origin_edge, td)
    earliest = output_edge + timedelta(seconds=transcode_s + START_MARGIN_S)
    segments = []
    for seg in pl.segments:
        iv = _seg_interval(seg)
        if iv is None or iv[1] <= output_edge:
            continue
        segments.append({"seq": seg.seq, "pdt": iv[0].isoformat(),
                         "duration": seg.duration, "selectable": iv[0] >= earliest})
    return {
        "channel_id": ch.id,
        "now": now.isoformat(),
        "origin_edge_pdt": origin_edge.isoformat(),
        "output_edge_pdt": output_edge.isoformat(),
        "earliest_start_pdt": earliest.isoformat(),
        "transcode_seconds": round(transcode_s, 2),
        "transcode_measured": measured is not None,
        "target_duration": td,
        "buffer_segments": _effective_buffer(ch),
        # Seconds the stream clock (PDT at the origin edge) runs behind wall clock.
        # A normal packager is a few seconds behind; negative or very large means the
        # encoder's clock is off and exact times will land off by that much.
        "stream_clock_lag_s": round((now - origin_edge).total_seconds(), 2),
        "upcoming_segments": segments,
    }


def _clash(channel_id: str, overlay_type: str, start: datetime, end: datetime,
           exclude_id: Optional[str] = None) -> Optional[OverlayEvent]:
    """Squeeze layouts rescale the video, so two can never overlap; graphics can."""
    if overlay_type not in SQUEEZE_TYPES:
        return None
    for o in store.overlays_for_channel(channel_id):
        if (o.id != exclude_id and o.enabled and o.overlay_type.value in SQUEEZE_TYPES
                and o.start_pdt < end and o.end_pdt > start):
            return o
    return None


def _validate_window(ch: Channel, overlay_type: str, start: datetime, end: datetime,
                     window: dict, exclude_id: Optional[str] = None) -> None:
    if end <= start:
        raise HTTPException(422, "the overlay must end after it starts")
    if (end - start).total_seconds() > MAX_OVERLAY_SECONDS:
        raise HTTPException(422, "an overlay can last at most 6 hours")
    earliest = datetime.fromisoformat(window["earliest_start_pdt"])
    if start < earliest:
        raise HTTPException(409, {
            "code": "too_early",
            "message": f"Too soon. Earliest start: {earliest.isoformat(timespec='seconds')}",
            "earliest_start_pdt": window["earliest_start_pdt"],
        })
    other = _clash(ch.id, overlay_type, start, end, exclude_id)
    if other is not None:
        raise HTTPException(409, {
            "code": "clash",
            "message": (f"Clashes with {other.overlay_type.value.replace('_', ' ')} "
                        f"{other.start_pdt.isoformat(timespec='seconds')} - "
                        f"{other.end_pdt.isoformat(timespec='seconds')}"),
            "overlay_id": other.id,
        })


@app.get("/api/channels/{channel_id}/schedule-window")
async def schedule_window(channel_id: str):
    ch = store.get_channel(channel_id)
    if not ch or not ch.variants:
        raise HTTPException(404, "channel not found")
    try:
        return await _schedule_window(ch)
    except httpx.HTTPError as exc:
        raise HTTPException(502, f"origin fetch failed: {exc}")


@app.get("/api/channels/{channel_id}/segments/{seq}/thumb.jpg")
async def segment_thumb(channel_id: str, seq: int):
    """A small still of an upcoming origin segment, for picking an exact start."""
    ch = store.get_channel(channel_id)
    if not ch or not ch.variants:
        raise HTTPException(404, "channel not found")
    out = config.SEGMENT_DIR / "_thumbs" / channel_id / f"{seq}.jpg"
    if not out.exists():
        v = min(ch.variants, key=lambda v: (v.bandwidth or 0))  # cheapest to decode
        pl = await _channel_media(ch.id, v.origin_uri)
        seg = next((s for s in pl.segments if s.seq == seq), None)
        if seg is None:
            raise HTTPException(404, "segment no longer in the origin window")
        out.parent.mkdir(parents=True, exist_ok=True)
        tmp = out.with_suffix(".tmp.jpg")
        proc = await asyncio.create_subprocess_exec(
            config.FFMPEG, "-v", "error", "-y", "-i", seg.uri, "-frames:v", "1",
            "-vf", "scale=320:-2", "-q:v", "5", str(tmp),
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
        await proc.communicate()
        if proc.returncode != 0 or not tmp.exists():
            raise HTTPException(502, "could not grab a frame from that segment")
        tmp.replace(out)
    return FileResponse(out, media_type="image/jpeg")


@app.post("/api/overlays", response_model=OverlayEvent)
async def create_overlay(req: CreateOverlayRequest):
    """Schedule an overlay at an exact stream time (PROGRAM-DATE-TIME)."""
    ch = store.get_channel(req.channel_id)
    if not ch or not ch.variants:
        raise HTTPException(404, "channel not found")
    _require_active(ch)
    await _fetch_art(req.image_filename)
    filename, asset_id = _resolve_art(req.overlay_type.value, req.asset_id, req.image_filename)
    options, filename, asset_id = _type_options(req.overlay_type.value, req.options, filename, asset_id)
    start, end = _aware(req.start_pdt), _aware(req.end_pdt)
    window = await _schedule_window(ch)
    _validate_window(ch, req.overlay_type.value, start, end, window)
    overlay = OverlayEvent(
        id=new_id(), channel_id=req.channel_id, overlay_type=req.overlay_type,
        image_filename=filename, asset_id=asset_id, start_pdt=start, end_pdt=end,
        x_frac=req.x_frac, y_frac=req.y_frac, scale_frac=req.scale_frac,
        options=options)
    store.add_overlay(overlay)
    log.info("overlay created (exact) id=%s ch=%s type=%s window=%s..%s art=%s",
             overlay.id, overlay.channel_id, overlay.overlay_type.value,
             overlay.start_pdt.isoformat(), overlay.end_pdt.isoformat(), filename)
    await _broadcast({"type": "overlay_created", "overlay": overlay.model_dump(mode="json")})
    await _run_ad_policy(ch, window)   # a known break delays it right away
    return overlay


@app.post("/api/overlays/relative", response_model=OverlayEvent)
async def create_overlay_relative(req: CreateOverlayRelativeRequest):
    """Start an overlay N seconds after what viewers are seeing now (the output
    edge). With ``clamp`` (the default) a start that is too soon moves to the
    earliest possible one; without it, it is refused with that time."""
    ch = store.get_channel(req.channel_id)
    if not ch or not ch.variants:
        raise HTTPException(404, "channel not found")
    _require_active(ch)
    await _fetch_art(req.image_filename)
    filename, asset_id = _resolve_art(req.overlay_type.value, req.asset_id, req.image_filename)
    options, filename, asset_id = _type_options(req.overlay_type.value, req.options, filename, asset_id)
    window = await _schedule_window(ch)
    output_edge = datetime.fromisoformat(window["output_edge_pdt"])
    earliest = datetime.fromisoformat(window["earliest_start_pdt"])
    start = output_edge + timedelta(seconds=float(req.start_in_seconds))
    if start < earliest and req.clamp:
        start = earliest
    end = start + timedelta(seconds=req.duration_seconds)
    _validate_window(ch, req.overlay_type.value, start, end, window)
    overlay = OverlayEvent(
        id=new_id(), channel_id=req.channel_id, overlay_type=req.overlay_type,
        image_filename=filename, asset_id=asset_id, start_pdt=start, end_pdt=end,
        x_frac=req.x_frac, y_frac=req.y_frac, scale_frac=req.scale_frac,
        options=options)
    store.add_overlay(overlay)
    log.info("overlay created (relative) id=%s ch=%s type=%s output_edge=%s "
             "window=%s..%s", overlay.id, overlay.channel_id, overlay.overlay_type.value,
             output_edge.isoformat(), overlay.start_pdt.isoformat(),
             overlay.end_pdt.isoformat())
    await _broadcast({"type": "overlay_created", "overlay": overlay.model_dump(mode="json")})
    await _run_ad_policy(ch, window)
    return overlay


@app.put("/api/overlays/{overlay_id}", response_model=OverlayEvent)
async def update_overlay(overlay_id: str, req: UpdateOverlayRequest):
    """Move, retime or change the art of an overlay that has not started yet. Its
    revision is bumped, so segments already rendered for the old version are never
    reused."""
    o = store.get_overlay(overlay_id)
    if o is None:
        raise HTTPException(404, "overlay not found")
    ch = store.get_channel(o.channel_id)
    if not ch or not ch.variants:
        raise HTTPException(404, "channel not found")
    _require_active(ch)
    window = await _schedule_window(ch)
    if o.start_pdt < datetime.fromisoformat(window["earliest_start_pdt"]):
        raise HTTPException(409, {"code": "started",
                                  "message": "Already started"})
    start = _aware(req.start_pdt) if req.start_pdt else o.start_pdt
    end = _aware(req.end_pdt) if req.end_pdt else o.end_pdt
    if req.start_pdt and not req.end_pdt:
        end = start + (o.end_pdt - o.start_pdt)   # moving keeps the duration
    _validate_window(ch, o.overlay_type.value, start, end, window, exclude_id=o.id)
    if req.asset_id or req.image_filename:
        await _fetch_art(req.image_filename)
        o.image_filename, o.asset_id = _resolve_art(o.overlay_type.value, req.asset_id,
                                                    req.image_filename)
    if req.options is not None:
        o.options, fn, aid = _type_options(o.overlay_type.value, req.options, o.image_filename,
                                           o.asset_id)
        if (fn, aid) != (o.image_filename, o.asset_id):
            o.image_filename, o.asset_id = fn, aid
    if req.enabled is not None:
        o.enabled = req.enabled
    if (start, end) != (o.start_pdt, o.end_pdt):
        o.history.append({"at": datetime.now(timezone.utc).isoformat(), "event": "edited",
                          "reason": "changed by an operator",
                          "from": o.start_pdt.isoformat(timespec="seconds"),
                          "to": start.isoformat(timespec="seconds")})
        # The operator's new time is what any ad-break delay now counts from.
        o.requested_start = None
        o.requested_seconds = None
    o.start_pdt, o.end_pdt = start, end
    o.rev += 1
    store.add_overlay(o)
    log.info("overlay updated id=%s rev=%d window=%s..%s", o.id, o.rev,
             start.isoformat(), end.isoformat())
    await _broadcast({"type": "overlay_updated", "overlay": o.model_dump(mode="json")})
    await _run_ad_policy(ch, window)
    return o


@app.get("/api/channels/{channel_id}/overlays")
async def list_overlays(channel_id: str):
    ch = store.get_channel(channel_id)
    if not ch:
        raise HTTPException(404, "channel not found")
    edge = None
    if ch.variants:
        try:
            pl = await _channel_media(channel_id, ch.variants[0].origin_uri)
            edge = _output_edge(ch, _live_edge_pdt(pl), pl.target_duration)
        except Exception:  # noqa: BLE001
            edge = None
    out = []
    for o in store.overlays_for_channel(channel_id):
        d = o.model_dump(mode="json")
        status = _overlay_status(o, edge)
        injected = store.injected_count(o.id)
        d["status"] = status
        d["injected_count"] = injected
        # Record a delivery once an overlay has actually put segments on air.
        if injected > 0:
            store.record_delivery(o.id, channel_id, o.overlay_type.value, injected, status)
        out.append(d)
    out.sort(key=lambda d: d["start_pdt"])
    return out


@app.delete("/api/overlays/{overlay_id}")
async def delete_overlay(overlay_id: str):
    if not store.delete_overlay(overlay_id):
        raise HTTPException(404, "not found")
    await _broadcast({"type": "overlay_deleted", "overlay_id": overlay_id})
    return {"ok": True}


# --- automation rules and ad breaks -----------------------------------------

_HHMM = re.compile(r"^([01]?\d|2[0-3]):[0-5]\d$")


TRIGGERS = ("cadence", "after_break", "epg", "manual")


def _check_rule(rule: OverlayRule) -> None:
    if not automation.valid_zone(rule.tz):
        raise HTTPException(422, f"unknown time zone {rule.tz!r}")
    for v in (rule.window_start, rule.window_end):
        if v and not _HHMM.match(v):
            raise HTTPException(422, f"times must be HH:MM, got {v!r}")
    if any((not isinstance(d, int)) or d < 0 or d > 6 for d in rule.days):
        raise HTTPException(422, "days are 0 (Monday) to 6 (Sunday)")
    if rule.trigger not in TRIGGERS:
        raise HTTPException(422, f"trigger must be one of {', '.join(TRIGGERS)}")
    if rule.trigger == "cadence" and rule.duration_s >= rule.every_s:
        raise HTTPException(422, "the overlay must be shorter than the interval between "
                                 "occurrences")
    if rule.trigger == "epg":
        if not (rule.epg_url and re.match(r"^https?://", rule.epg_url) and rule.epg_channel):
            raise HTTPException(422, "an EPG rule needs the guide's URL (http/https) and a "
                                     "channel id from it")
    if rule.duration_s > MAX_OVERLAY_SECONDS:
        raise HTTPException(422, "an overlay can last at most 6 hours")
    _resolve_art(rule.overlay_type.value, rule.asset_id, None)
    rule.options = _clean_options(rule.overlay_type.value, rule.options)
    rule.anchor = _aware(rule.anchor)
    if rule.active_from:
        rule.active_from = _aware(rule.active_from)
    if rule.active_until:
        rule.active_until = _aware(rule.active_until)


async def _clear_future_occurrences(ch: Channel, rule_id: str) -> int:
    """Delete a rule's occurrences that have not gone on air; aired (and dropped,
    past) ones stay for the report."""
    window = await _schedule_window(ch)
    out_edge = datetime.fromisoformat(window["output_edge_pdt"])
    n = 0
    for o in store.overlays_for_channel(ch.id):
        if o.rule_id == rule_id and store.injected_count(o.id) == 0 and o.start_pdt > out_edge:
            store.delete_overlay(o.id)
            await _broadcast({"type": "overlay_deleted", "overlay_id": o.id})
            n += 1
    return n


def _rule_out(rule: OverlayRule) -> dict:
    d = rule.model_dump(mode="json")
    occ = [o for o in store.overlays_for_channel(rule.channel_id) if o.rule_id == rule.id]
    now = datetime.now(timezone.utc)
    upcoming = sorted((o for o in occ if o.enabled and o.end_pdt > now), key=lambda o: o.start_pdt)
    d["next_start_pdt"] = upcoming[0].start_pdt.isoformat() if upcoming else None
    d["counts"] = {
        "aired": sum(1 for o in occ if store.injected_count(o.id) > 0),
        "dropped": sum(1 for o in occ if o.outcome == "dropped"),
        "delayed": sum(1 for o in occ if any(h.get("event") == "delayed" for h in o.history)),
        "upcoming": len(upcoming),
    }
    return d


@app.get("/api/channels/{channel_id}/rules")
async def list_rules(channel_id: str):
    if not store.get_channel(channel_id):
        raise HTTPException(404, "channel not found")
    rules = sorted(store.rules_for_channel(channel_id), key=lambda r: r.created_at)
    return [_rule_out(r) for r in rules]


@app.post("/api/channels/{channel_id}/rules")
async def create_rule(channel_id: str, req: RuleRequest):
    ch = store.get_channel(channel_id)
    if not ch or not ch.variants:
        raise HTTPException(404, "channel not found")
    fields = req.model_dump(exclude_none=True, exclude={"channel_id"})
    if "anchor" not in fields:
        window = await _schedule_window(ch)
        fields["anchor"] = datetime.fromisoformat(window["earliest_start_pdt"]) + timedelta(seconds=5)
    try:
        rule = OverlayRule(id=new_id(), channel_id=channel_id, **fields)
    except ValueError as exc:
        raise HTTPException(422, str(exc))
    _check_rule(rule)
    store.add_rule(rule)
    log.info("rule created id=%s ch=%s type=%s every=%ss duration=%ss", rule.id,
             channel_id, rule.overlay_type.value, rule.every_s, rule.duration_s)
    window = await _schedule_window(ch)
    for o in _materialize_rules(ch, datetime.fromisoformat(window["earliest_start_pdt"]),
                                force=True):
        await _broadcast({"type": "overlay_dropped" if o.outcome else "overlay_created",
                          "overlay": o.model_dump(mode="json")})
    await _run_ad_policy(ch, window)
    await _broadcast({"type": "rule_changed", "channel_id": channel_id, "rule_id": rule.id})
    return _rule_out(rule)


@app.put("/api/rules/{rule_id}")
async def update_rule(rule_id: str, req: RuleRequest):
    """Change a rule. Occurrences that have not aired are rebuilt from the new
    settings; aired ones are kept as they were."""
    rule = store.get_rule(rule_id)
    if rule is None:
        raise HTTPException(404, "rule not found")
    ch = store.get_channel(rule.channel_id)
    if not ch or not ch.variants:
        raise HTTPException(404, "channel not found")
    data = rule.model_dump()
    data.update(req.model_dump(exclude_unset=True, exclude={"channel_id"}))
    try:
        updated = OverlayRule(**data)
    except ValueError as exc:
        raise HTTPException(422, str(exc))
    _check_rule(updated)
    store.add_rule(updated)
    await _clear_future_occurrences(ch, rule_id)
    window = await _schedule_window(ch)
    if updated.enabled:
        for o in _materialize_rules(ch, datetime.fromisoformat(window["earliest_start_pdt"]),
                                    force=True):
            await _broadcast({"type": "overlay_dropped" if o.outcome else "overlay_created",
                              "overlay": o.model_dump(mode="json")})
        await _run_ad_policy(ch, window)
    await _broadcast({"type": "rule_changed", "channel_id": ch.id, "rule_id": rule_id})
    return _rule_out(updated)


@app.delete("/api/rules/{rule_id}")
async def delete_rule(rule_id: str):
    rule = store.get_rule(rule_id)
    if rule is None:
        raise HTTPException(404, "rule not found")
    ch = store.get_channel(rule.channel_id)
    removed = await _clear_future_occurrences(ch, rule_id) if ch and ch.variants else 0
    store.delete_rule(rule_id)
    log.info("rule deleted id=%s (%d upcoming occurrence(s) removed)", rule_id, removed)
    await _broadcast({"type": "rule_changed", "channel_id": rule.channel_id, "rule_id": rule_id})
    return {"ok": True, "removed_occurrences": removed}


@app.post("/api/rules/{rule_id}/fire")
async def fire_rule(rule_id: str, payload: Optional[dict] = None):
    """Put a rule's overlay on air now (as soon as it can be transcoded) — the API /
    webhook trigger. Works for any rule, paused or not. The body may override the
    text for this one airing, e.g. ``{"options": {"title": "GOAL!"}}``, and set
    ``start_in_seconds`` and ``duration_s``. Ad-break protection still applies."""
    rule = store.get_rule(rule_id)
    if rule is None:
        raise HTTPException(404, "rule not found")
    ch = store.get_channel(rule.channel_id)
    if not ch or not ch.variants:
        raise HTTPException(404, "channel not found")
    _require_active(ch)
    body = payload or {}
    window = await _schedule_window(ch)
    earliest = datetime.fromisoformat(window["earliest_start_pdt"])
    try:
        start = earliest + timedelta(seconds=max(0.0, float(body.get("start_in_seconds") or 0)))
        dur = timedelta(seconds=min(MAX_OVERLAY_SECONDS, max(1.0, float(body.get("duration_s") or rule.duration_s))))
    except (TypeError, ValueError):
        raise HTTPException(422, "start_in_seconds and duration_s must be numbers")
    art = _rule_art(rule)
    if art is None:
        raise HTTPException(422, "the rule's image is no longer in the library")
    options, filename, asset_id = _type_options(rule.overlay_type.value,
                                                {**(rule.options or {}), **(body.get("options") or {})},
                                                art[0], art[1])
    other = _clash(ch.id, rule.overlay_type.value, start, start + dur)
    if other is not None:
        raise HTTPException(409, {"code": "clash", "overlay_id": other.id,
                                  "message": f"another squeeze overlay is on air until "
                                             f"{other.end_pdt.isoformat(timespec='seconds')}"})
    now = datetime.now(timezone.utc)
    o = OverlayEvent(id=new_id(), channel_id=ch.id, overlay_type=rule.overlay_type,
                     image_filename=filename, asset_id=asset_id, start_pdt=start, end_pdt=start + dur,
                     options=options, rule_id=rule.id, occurrence=-int(now.timestamp() * 1000),
                     requested_start=start,
                     history=[{"at": now.isoformat(), "event": "scheduled",
                               "reason": f"fired through the API (rule \"{rule.name}\")"}])
    store.add_overlay(o)
    log.info("rule fired id=%s overlay=%s window=%s..%s", rule.id, o.id, o.start_pdt.isoformat(),
             o.end_pdt.isoformat())
    await _broadcast({"type": "overlay_created", "overlay": o.model_dump(mode="json")})
    await _run_ad_policy(ch, window)
    return store.get_overlay(o.id) or o


@app.get("/api/epg/channels")
async def epg_channels(url: str):
    """The channels in an XMLTV guide, with each one's next programmes — for picking
    the channel when setting up an EPG rule."""
    if not re.match(r"^https?://", url):
        raise HTTPException(422, "the guide URL must be http(s)")
    try:
        g = await epg.load(app.state.http, url)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, f"could not load the guide: {exc}")
    now = datetime.now(timezone.utc)
    out = []
    for cid, name in sorted(g.channels.items(), key=lambda kv: kv[1].lower()):
        nxt = [p for p in g.programmes if p.channel == cid and p.start >= now][:3]
        out.append({"id": cid, "name": name,
                    "next": [{"start": p.start.isoformat(), "title": p.title} for p in nxt]})
    return {"channels": out, "programmes": len(g.programmes)}


@app.get("/api/rules/{rule_id}/occurrences")
async def rule_occurrences(rule_id: str, limit: int = 50):
    rule = store.get_rule(rule_id)
    if rule is None:
        raise HTTPException(404, "rule not found")
    ch = store.get_channel(rule.channel_id)
    edge = None
    if ch and ch.variants:
        try:
            pl = await _channel_media(ch.id, ch.variants[0].origin_uri)
            edge = _output_edge(ch, _live_edge_pdt(pl), pl.target_duration)
        except Exception:  # noqa: BLE001
            edge = None
    occ = sorted((o for o in store.overlays_for_channel(rule.channel_id) if o.rule_id == rule_id),
                 key=lambda o: o.start_pdt, reverse=True)[:max(1, min(limit, 500))]
    out = []
    for o in occ:
        d = o.model_dump(mode="json")
        d["status"] = _overlay_status(o, edge)
        d["injected_count"] = store.injected_count(o.id)
        out.append(d)
    return out


@app.get("/api/channels/{channel_id}/ad-breaks")
async def list_ad_breaks(channel_id: str, hours: float = 24.0):
    """Ad breaks seen on this channel: the live ones the tracker holds, then older
    ones from the database."""
    if not store.get_channel(channel_id):
        raise HTTPException(404, "channel not found")
    tracker = _tracker(channel_id)
    live = {b.id: b.to_dict() for b in tracker.breaks}
    known_from = tracker.since
    since = datetime.now(timezone.utc) - timedelta(hours=max(0.1, min(hours, 24 * 31)))
    for row in db.load_ad_breaks(channel_id, since=since):
        start = _parse_pdt(row["start"])
        if row["id"] in live or start is None or (known_from and start >= known_from):
            continue   # the tracker's own picture is the current one
        end = row["end"] or (start + timedelta(seconds=tracker.max_open)).isoformat()
        live[row["id"]] = {**row, "open": row["end"] is None, "effective_end": end}
    return sorted(live.values(), key=lambda b: b["start"], reverse=True)


@app.get("/api/channels/{channel_id}/ad-markers")
async def list_ad_markers(channel_id: str):
    """Every ad-like tag the origin sent in the last two hours, how it was read and the
    break its segment is in: the place to look when a break seems to be missing."""
    if not store.get_channel(channel_id):
        raise HTTPException(404, "channel not found")
    tracker = _tracker(channel_id)
    ch = store.get_channel(channel_id)
    read = _ad_read.get(channel_id)
    return {"channel_id": channel_id, "channel_status": ch.status,
            "note": ("the channel is stopped, so its ad markers are not read"
                     if ch.status == "stopped" else
                     "the origin has not been read lately, so breaks may be missing; see the log"
                     if _ads_unread(ch) else None),
            "last_read": read.isoformat() if read else None,
            "segments_read": len(tracker.evidence),
            "variant_index": _ad_variant.get(channel_id, 0),
            "ad_breaks": [b.to_dict() for b in tracker.breaks],
            "markers": tracker.markers()}


# --- tracking dashboard -------------------------------------------------------

def _outcome(o: Optional[OverlayEvent], rec: Optional[dict], status: str) -> str:
    """aired | partial | not_aired | dropped | scheduled | on_air."""
    if o is not None and o.outcome == "dropped":
        return "dropped"
    aired = len((rec or {}).get("aired") or {})
    if status == "scheduled":
        return "scheduled"
    if status == "active":
        return "on_air"
    if aired == 0:
        return "not_aired"
    if (rec or {}).get("skipped") or (rec or {}).get("cut_short"):
        return "partial"
    return "aired"


def _as_run(ch: Channel, since: datetime, edge: Optional[datetime]) -> list[dict]:
    recs = tracking.records_since(ch.id, since)
    rules = {r.id: r.name for r in store.rules_for_channel(ch.id)}
    rows = []
    seen = set()
    overlays = [o for o in store.overlays_for_channel(ch.id)
                if o.end_pdt >= since or o.id in recs]
    for o in overlays:
        seen.add(o.id)
        rec = recs.get(o.id)
        status = _overlay_status(o, edge)
        notes = [h for h in o.history if h.get("event") not in ("scheduled", "edited")]
        sched_start = o.requested_start or o.start_pdt
        sched_end = sched_start + timedelta(seconds=o.requested_seconds) if o.requested_seconds \
            else sched_start + (o.end_pdt - o.start_pdt)
        asset = library.get(o.asset_id) if o.asset_id else None
        rows.append(_as_run_row(o.id, o.overlay_type.value, rec, _outcome(o, rec, status), {
            "image_filename": o.image_filename, "asset_name": asset["name"] if asset else None,
            "rule_id": o.rule_id, "rule_name": rules.get(o.rule_id) if o.rule_id else None,
            "replay_of": o.replay_of, "scheduled_start": sched_start.isoformat(),
            "scheduled_end": sched_end.isoformat(), "start_pdt": o.start_pdt.isoformat(),
            "end_pdt": o.end_pdt.isoformat(), "note": notes[-1] if notes else None,
        }))
    for oid, rec in recs.items():   # overlays deleted since they aired
        if oid not in seen and rec.get("aired"):
            rows.append(_as_run_row(oid, rec.get("overlay_type") or "", rec,
                                    "partial" if rec.get("skipped") else "aired",
                                    {"deleted": True}))
    rows.sort(key=lambda r: r.get("aired_from") or r.get("start_pdt") or "", reverse=True)
    return rows


def _as_run_row(oid: str, typ: str, rec: Optional[dict], outcome: str, extra: dict) -> dict:
    rec = rec or {}
    aired = rec.get("aired") or {}
    return {
        "overlay_id": oid, "overlay_type": typ, "outcome": outcome,
        "aired_from": rec.get("aired_from"), "aired_to": rec.get("aired_to"),
        "on_air_seconds": round(sum((v[1] or 0) for v in aired.values()), 2),
        "segments_aired": len(aired), "segments_skipped": len(rec.get("skipped") or []),
        "requests": rec.get("requests") or 0, "viewers": len(rec.get("sessions") or []),
        "proof": bool(rec.get("proof")) and (storage.enabled() or proof_path(oid).exists()),
        **extra,
    }


async def _output_edge_now(ch: Channel) -> Optional[datetime]:
    if not ch.variants:
        return None
    try:
        pl = await _channel_media(ch.id, ch.variants[0].origin_uri)
        return _output_edge(ch, _live_edge_pdt(pl), pl.target_duration)
    except Exception:  # noqa: BLE001
        return None


@app.get("/api/channels/{channel_id}/dashboard")
async def channel_dashboard(channel_id: str, hours: float = 24.0):
    """Everything the tracking dashboard shows for one channel over the last
    ``hours``: headline numbers, hourly series, per-type breakdown, the as-run log
    and alerts."""
    ch = store.get_channel(channel_id)
    if not ch:
        raise HTTPException(404, "channel not found")
    hours = max(0.25, min(hours, 24 * 31))
    now = datetime.now(timezone.utc)
    since = now - timedelta(hours=hours)
    edge = await _output_edge_now(ch)
    tracking.flush(force=True)
    rows = _as_run(ch, since, edge)
    recs = tracking.records_since(channel_id, since)

    count = lambda k: sum(1 for r in rows if r["outcome"] == k)  # noqa: E731
    viewers = set()
    for rec in recs.values():
        viewers.update(rec.get("sessions") or [])
    seg_aired = sum(r["segments_aired"] for r in rows)
    seg_skipped = sum(r["segments_skipped"] for r in rows)
    breaks = db.load_ad_breaks(channel_id, since=since) or [b.to_dict() for b in _tracker(channel_id).breaks]
    delayed = sum(1 for o in store.overlays_for_channel(channel_id)
                  if o.end_pdt >= since and any(h.get("event") == "delayed" for h in o.history))

    # Hourly (or daily, over two days) buckets of airings and segment requests.
    step = timedelta(hours=1) if hours <= 48 else timedelta(days=1)
    fmt = "%Y-%m-%dT%H" if hours <= 48 else "%Y-%m-%d"
    start = since.replace(minute=0, second=0, microsecond=0)
    if step.days:
        start = start.replace(hour=0)
    buckets = {}
    t = start
    while t <= now:
        buckets[t.strftime(fmt)] = {"t": t.isoformat(), "aired": 0, "requests": 0, "on_air_seconds": 0.0}
        t += step
    for r in rows:
        if r["aired_from"] and r["outcome"] in ("aired", "partial", "on_air"):
            k = datetime.fromisoformat(r["aired_from"]).astimezone(timezone.utc).strftime(fmt)
            if k in buckets:
                buckets[k]["aired"] += 1
                buckets[k]["on_air_seconds"] += r["on_air_seconds"]
    for rec in recs.values():
        for hk, n in (rec.get("hourly") or {}).items():
            k = hk if step.days == 0 else hk[:10]
            if k in buckets:
                buckets[k]["requests"] += n

    by_type: dict = {}
    for r in rows:
        if r["outcome"] in ("aired", "partial", "on_air"):
            d = by_type.setdefault(r["overlay_type"], {"aired": 0, "on_air_seconds": 0.0,
                                                       "impressions": 0, "requests": 0})
            d["aired"] += 1
            d["on_air_seconds"] += r["on_air_seconds"]
            d["impressions"] += r["viewers"]
            d["requests"] += r["requests"]

    return {
        "channel_id": channel_id, "name": ch.name, "hours": hours,
        "since": since.isoformat(), "now": now.isoformat(),
        "totals": {
            "aired": count("aired") + count("partial"), "partial": count("partial"),
            "not_aired": count("not_aired"), "dropped": count("dropped"),
            "scheduled": count("scheduled"), "on_air": count("on_air"),
            "on_air_seconds": round(sum(r["on_air_seconds"] for r in rows), 1),
            "impressions": sum(r["viewers"] for r in rows), "unique_viewers": len(viewers),
            "segment_requests": sum(r["requests"] for r in rows),
            "segments_aired": seg_aired, "segments_skipped": seg_skipped,
            "delivery_rate": round(seg_aired / (seg_aired + seg_skipped), 4) if seg_aired + seg_skipped else None,
            "delayed_by_ads": delayed, "ad_breaks": len(breaks),
            "ad_seconds": round(sum(b.get("duration") or 0 for b in breaks), 1),
        },
        "series": list(buckets.values()),
        "by_type": by_type,
        "as_run": rows,
        "alerts": tracking.alerts(channel_id, since),
    }


@app.get("/api/channels/{channel_id}/as-run.csv")
async def as_run_csv(channel_id: str, hours: float = 24.0):
    import csv
    import io
    ch = store.get_channel(channel_id)
    if not ch:
        raise HTTPException(404, "channel not found")
    since = datetime.now(timezone.utc) - timedelta(hours=max(0.25, min(hours, 24 * 31)))
    tracking.flush(force=True)
    rows = _as_run(ch, since, await _output_edge_now(ch))
    cols = ["overlay_id", "overlay_type", "asset_name", "rule_name", "outcome", "scheduled_start",
            "scheduled_end", "aired_from", "aired_to", "on_air_seconds", "segments_aired",
            "segments_skipped", "viewers", "requests", "replay_of", "note"]
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(cols)
    for r in rows:
        note = r.get("note")
        w.writerow([(f"{note.get('event')}: {note.get('reason')}" if note else "") if c == "note"
                    else (r.get(c) if r.get(c) is not None else "") for c in cols])
    name = re.sub(r"[^A-Za-z0-9_-]+", "-", ch.name).strip("-") or "channel"
    return Response(buf.getvalue(), media_type="text/csv", headers={
        "Content-Disposition": f'attachment; filename="as-run-{name}-{datetime.now(timezone.utc):%Y%m%d-%H%M}.csv"'})


@app.get("/api/overlays/{overlay_id}/proof.jpg")
async def overlay_proof(overlay_id: str):
    path = proof_path(overlay_id)
    if path.exists():
        return FileResponse(path, media_type="image/jpeg")
    if storage.enabled():
        try:
            still = await asyncio.to_thread(storage.get_proof, overlay_id)
        except storage.StorageError as exc:
            log.warning("%s", exc)
            raise HTTPException(503, "The image store can't be reached, try again")
        if still:
            return Response(still, media_type="image/jpeg")
    raise HTTPException(404, "no proof captured for this overlay")


@app.get("/api/channels/{channel_id}/alerts")
async def channel_alerts(channel_id: str, hours: float = 24.0, limit: int = 200):
    if not store.get_channel(channel_id):
        raise HTTPException(404, "channel not found")
    since = datetime.now(timezone.utc) - timedelta(hours=max(0.25, min(hours, 24 * 31)))
    return tracking.alerts(channel_id, since, max(1, min(limit, 1000)))


# --- insights --------------------------------------------------------------

def _channel_insights(ch: Channel) -> dict:
    sess = store.sessions_for_channel(ch.id)
    deliveries = store.deliveries_for_channel(ch.id)
    overlays = store.overlays_for_channel(ch.id)
    by_type: dict[str, dict] = {}
    total_segments = 0
    completed = 0
    for d in deliveries:
        t = d.get("overlay_type", "?")
        e = by_type.setdefault(t, {"delivered": 0, "completed": 0, "segments": 0})
        e["delivered"] += 1
        e["segments"] += d.get("segments", 0) or 0
        total_segments += d.get("segments", 0) or 0
        if d.get("status") in ("completed", "expired"):
            e["completed"] += 1
            completed += 1
    starts = sorted(s.get("session_start") for s in sess if s.get("session_start"))
    recent = sorted(sess, key=lambda s: s.get("session_start") or "", reverse=True)[:10]
    return {
        "channel_id": ch.id, "name": ch.name, "status": ch.status,
        "codec": "hevc" if _is_hevc(ch) else "h264",
        "sessions": {
            "total": len(sess),
            "first": starts[0] if starts else None,
            "last": starts[-1] if starts else None,
            "recent": [{"uid": s.get("id"), "session_start": s.get("session_start"),
                        "user_agent": s.get("user_agent"), "remote_ip": s.get("remote_ip")}
                       for s in recent],
        },
        "overlays": {
            "scheduled": len(overlays),
            "delivered": len(deliveries),
            "completed": completed,
            "total_segments": total_segments,
            "by_type": by_type,
        },
    }


@app.get("/api/insights")
async def all_insights():
    """Insights across all channels (for the Insights tab)."""
    return [_channel_insights(ch) for ch in store.list_channels()]


@app.get("/api/channels/{channel_id}/insights")
async def channel_insights(channel_id: str):
    ch = store.get_channel(channel_id)
    if not ch:
        raise HTTPException(404, "channel not found")
    return _channel_insights(ch)


def _forget_served(channel_id: str) -> None:
    for k in [k for k in _last_served if k[0] == channel_id]:
        _last_served.pop(k, None)


def _teardown_processing(ch: Channel) -> None:
    """Drop the live processing state (timelines + cached manifests) for a
    channel without removing the channel itself."""
    for v in ch.variants:
        _origin_cache.pop(v.origin_uri, None)
        _origin_locks.pop(v.origin_uri, None)
    _drop_timelines(ch.id)
    _forget_ads(ch.id)


async def _note_switch(ch: Channel, what: str, request: Optional[Request]) -> None:
    """Record who stopped or started a channel, as far as is known without a login."""
    who = ""
    if request is not None:
        who = (request.headers.get("x-forwarded-for", "").split(",")[0].strip()
               or (request.client.host if request.client else ""))[:64]
    log.info("%s channel=%s by=%s", what, ch.id, who or "unknown")
    await tracking.alert(ch.id, f"channel_{what}", "info",
                         f"Channel {what}" + (f" from {who}" if who else ""),
                         key=f"{ch.id}:{what}:{time.time()}")


@app.post("/api/channels/{channel_id}/stop", response_model=Channel)
async def stop_channel(channel_id: str, request: Request = None):
    """Stop a channel: its output ends for every viewer, and nothing is read, scheduled or
    transcoded until it is started. The channel itself (name, origin, overlays) is kept."""
    ch = store.get_channel(channel_id)
    if not ch:
        raise HTTPException(404, "channel not found")
    if ch.status == "stopped":
        return ch
    ch.status = "stopped"
    store.update_channel(ch)
    _teardown_processing(ch)
    # Only playlists still being watched can be ended: an old one would send a player back.
    for k in [k for k, (at, _) in _last_served.items()
              if k[0] == channel_id and time.monotonic() - at > 30]:
        _last_served.pop(k, None)
    await _note_switch(ch, "stopped", request)
    await _broadcast({"type": "channel_stopped", "channel_id": channel_id})
    return ch


@app.post("/api/channels/{channel_id}/start", response_model=Channel)
async def start_channel(channel_id: str, request: Request = None):
    """Start a stopped channel. Its output begins afresh, so players load it again."""
    ch = store.get_channel(channel_id)
    if not ch:
        raise HTTPException(404, "channel not found")
    if ch.status == "active":
        return ch
    _teardown_processing(ch)
    _forget_served(channel_id)
    ch.status = "active"
    store.update_channel(ch)
    await _note_switch(ch, "started", request)
    await _broadcast({"type": "channel_started", "channel_id": channel_id})
    return ch


@app.delete("/api/channels/{channel_id}")
async def delete_channel_ep(channel_id: str):
    """Permanently delete a channel and its overlays from the DB."""
    ch = store.get_channel(channel_id)
    if not ch:
        raise HTTPException(404, "channel not found")
    _teardown_processing(ch)
    _forget_served(channel_id)
    store.delete_channel(channel_id)
    tracking.forget_channel(channel_id)
    log.info("deleted channel=%s", channel_id)
    await _broadcast({"type": "channel_deleted", "channel_id": channel_id})
    return {"ok": True}


# --- rendition (audio / subtitle) mirroring --------------------------------

def _rendition_name(r: dict) -> str:
    """Stable slug for a rendition URL. Older channels (persisted before the
    name field existed) get one derived from their EXT-X-MEDIA line."""
    if r.get("name"):
        return r["name"]
    attrs = manifest.parse_attributes(r.get("line", ""))
    typ = (attrs.get("TYPE", "media") or "media").lower()
    lang = (attrs.get("LANGUAGE", "") or "").lower()
    return "-".join(p for p in (typ, lang, str(r.get("idx", 0))) if p)


def _find_rendition(ch, rname: str) -> Optional[dict]:
    """Resolve a rendition by its slug, its ``rendition-{idx}`` fallback, or a
    trailing integer index — robust to old/renamed data."""
    for r in ch.renditions:
        if _rendition_name(r) == rname or r.get("name") == rname:
            return r
        if rname == f"rendition-{r.get('idx')}":
            return r
    m = re.search(r"(\d+)$", rname)
    if m:
        idx = int(m.group(1))
        return next((r for r in ch.renditions if r.get("idx") == idx), None)
    return None


async def _render_rendition(channel_id: str, rname: str):
    """Serve an audio/subtitle rendition perfectly aligned with the video.

    The rendition is rendered THROUGH the video's own frozen timeline (whichever
    variant is most advanced — i.e. the one the player is polling), substituting
    the rendition's own origin segment URLs by sequence number. So its
    MEDIA-SEQUENCE, every #EXT-X-DISCONTINUITY position and the
    EXT-X-DISCONTINUITY-SEQUENCE are, by construction, identical to the video's —
    there is no independent decision that could drift by a segment. Rendition
    segments are never transcoded; only the matching discontinuity tags are added.

    Before any video variant has been polled we fall back to the rendition's own
    buffer-held timeline (plain passthrough) so it still plays."""
    ch = store.get_channel(channel_id)
    if not ch:
        raise HTTPException(404, "channel not found")
    rend = _find_rendition(ch, rname)
    if not rend:
        raise HTTPException(404, "rendition not found")
    if ch.status == "stopped":
        return _ended(channel_id, rname)
    idx = rend["idx"]
    try:
        text = await _fetch_origin_cached(app.state.http, rend["origin_uri"])
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, f"rendition fetch failed: {exc}")
    sub_pl = manifest.parse_media(text, rend["origin_uri"])  # absolute seg URIs
    _ensure_pdt(f"{channel_id}#r{idx}", sub_pl)  # namespaced so it can't clash with video

    # Remember every rendition seq we see (url, tags, its OWN pdt + duration) so we
    # can supply them for any seq in the mirrored video window, even after the
    # origin rendition scrolls it off.
    mem = _rendition_segs.setdefault((channel_id, idx), {})
    template = sub_pl.segments[0].uri if sub_pl.segments else None
    for s in sub_pl.segments:
        mem[s.seq] = (s.uri, s.tags, s.pdt, s.duration)

    vid_tl = _most_advanced_video_timeline(channel_id)
    if vid_tl is None:
        # No video frozen yet — serve the rendition buffer-held on its own timeline.
        tl = _rendition_timeline(channel_id, idx)
        tl.advance(sub_pl.segments, _effective_buffer(ch),
                   lambda seg: ("origin", seg.uri, None), len(sub_pl.segments) or 1)
        out = tl.render(sub_pl.discontinuity_sequence, sub_pl.target_duration,
                        version=sub_pl.version, header_extra=sub_pl.header_extra)
        for s in [s for s in mem if s < out.media_sequence - 200]:
            mem.pop(s, None)
        _last_served[(channel_id, rname)] = (time.monotonic(), manifest.render_media(out))
        return PlainTextResponse(manifest.render_media(out),
                                 media_type="application/vnd.apple.mpegurl")

    def uri_for(seq: int) -> Optional[str]:
        e = mem.get(seq)
        if e:
            return e[0]
        return _reconstruct_seg_url(template, seq) if template else None

    def tags_for(seq: int):
        e = mem.get(seq)
        return e[1] if e else []

    def pdt_for(seq: int):
        e = mem.get(seq)
        return e[2] if e else None

    def dur_for(seq: int):
        e = mem.get(seq)
        return e[3] if e else None

    # Render the VIDEO's frozen structure with this rendition's own URLs, PDTs and
    # durations — identical MSN, discontinuity positions and disc-sequence, by
    # construction, while keeping the rendition's own timing.
    out = vid_tl.render(sub_pl.discontinuity_sequence, sub_pl.target_duration,
                        version=sub_pl.version, header_extra=sub_pl.header_extra,
                        uri_for=uri_for, tags_for=tags_for,
                        pdt_for=pdt_for, dur_for=dur_for)
    for s in [s for s in mem if s < out.media_sequence - 200]:
        mem.pop(s, None)
    _last_served[(channel_id, rname)] = (time.monotonic(), manifest.render_media(out))
    return PlainTextResponse(manifest.render_media(out),
                             media_type="application/vnd.apple.mpegurl")


@app.get("/rendition/{channel_id}/{rname}.m3u8")
async def serve_rendition(channel_id: str, rname: str):
    return await _render_rendition(channel_id, rname)


# Compatibility route: some players resolve the EXT-X-MEDIA subtitle/audio URI
# relative to the video child manifest (/manifest/…) rather than the master, so
# accept renditions under /manifest/{cid}/{rname}.m3u8 too. (This has 2 path
# parts, so it never collides with the 3-part video child route below.)
@app.get("/manifest/{channel_id}/{rname}.m3u8")
async def serve_rendition_compat(channel_id: str, rname: str):
    return await _render_rendition(channel_id, rname)


# --- manifest serving ------------------------------------------------------

@app.get("/hls/{channel_id}/master.m3u8")
async def serve_master(channel_id: str, request: Request):
    ch = store.get_channel(channel_id)
    if not ch:
        raise HTTPException(404, "channel not found")
    if ch.status == "stopped":
        raise HTTPException(410, "channel is stopped")
    # A master hit == a viewer session. Mint a session id + start time, carry
    # them (plus uid) on the variant + rendition URLs, and record it for
    # Insights — unless this is our own console preview (?preview=1).
    session = new_id()
    uid = new_id()
    now = datetime.now(timezone.utc)
    started = int(now.timestamp() * 1000)
    is_preview = request.query_params.get("preview") in ("1", "true")
    if not is_preview:
        store.add_session({
            "id": uid, "channel_id": channel_id, "session_start": now.isoformat(),
            "user_agent": request.headers.get("user-agent", "")[:500],
            "remote_ip": (request.client.host if request.client else "") or "",
        })

    qp = (f"sessionStart={started}&uid={uid}&sessionId={session}&tlSessionVer=2")
    out = list(ch.master_other_lines) if ch.master_other_lines else \
        ["#EXTM3U", "#EXT-X-VERSION:3"]
    if not out or out[0] != "#EXTM3U":
        out.insert(0, "#EXTM3U")
    for r in ch.renditions:
        rname = _rendition_name(r)
        rurl = f"{config.PUBLIC_BASE_URL}/rendition/{channel_id}/{rname}.m3u8?{qp}"
        out.append(manifest.rewrite_media_uri(r["line"], rurl))
    for v in ch.variants:
        w = v.width or ""
        h = v.height or ""
        url = (f"{config.PUBLIC_BASE_URL}/manifest/{channel_id}/{session}/{v.index}.m3u8"
               f"?h={h}&w={w}&codecs={v.codecs}&{qp}")
        out.append(v.inf_line)
        out.append(url)
    return PlainTextResponse("\n".join(out) + "\n",
                             media_type="application/vnd.apple.mpegurl")


# --- overlay coverage, jobs and the all-variants readiness gate ------------

def _seg_interval(seg) -> Optional[tuple]:
    sp = _parse_pdt(seg.pdt)
    if sp is None:
        return None
    return sp, sp + timedelta(seconds=seg.duration or 0.0)


def _overlays_covering(overlays, seg) -> list:
    """Every overlay whose window overlaps this segment, in compositing order:
    the squeeze layout first (it rebuilds the frame), then graphics by start time.

    Overlap-based, so the FULL requested duration is overlaid — the leading partial
    segment and the trailing segment included — not only segments whose start
    happens to fall inside the window."""
    iv = _seg_interval(seg)
    if iv is None:
        return []
    sp, se = iv
    hits = [o for o in overlays if o.enabled and sp < o.end_pdt and se > o.start_pdt]
    hits.sort(key=lambda o: (layer_order(o.overlay_type.value), o.start_pdt, o.id))
    # Scheduling refuses overlapping squeezes; if one slipped through (an older
    # row, a clock edit), keep only the first so the graph stays valid.
    squeezes = [o for o in hits if o.overlay_type.value in SQUEEZE_TYPES]
    return [o for o in hits if o.overlay_type.value not in SQUEEZE_TYPES or o is squeezes[0]]


def _overlay_covering(overlays, seg) -> Optional[OverlayEvent]:
    """The first covering overlay (kept for callers that need just one)."""
    hits = _overlays_covering(overlays, seg)
    return hits[0] if hits else None


def comp_id(members: list) -> str:
    """Stable id for the set of overlays composited onto a segment. A single
    overlay at its first revision keeps its own id, so segment paths and keys are
    exactly as before stacking existed; anything else hashes the set."""
    if len(members) == 1 and members[0].rev == 0:
        return members[0].id
    key = "|".join(f"{o.id}@{o.rev}" for o in members)
    return "c" + hashlib.sha1(key.encode()).hexdigest()[:23]


def _composition(overlays, seg) -> tuple:
    """(comp_id, members) for a segment, or (None, []) when nothing covers it."""
    members = _overlays_covering(overlays, seg)
    if not members:
        return None, []
    cid = comp_id(members)
    store.register_comp(cid, [o.id for o in members])
    return cid, members


# Segments are at most this long in practice (HLS target durations are 2–10 s).
_MAX_SEG_S = 30.0


def comp_mux_anchor(members: list) -> datetime:
    """The PTS origin for a composition: a fixed point just before its earliest
    member starts. Every segment's output offset is measured from it, so
    consecutive segments are continuous and the offset never depends on which
    segments happen to be in the origin's playlist window.

    (Measuring from the earliest covered segment still in the window, as before,
    moved the anchor once an overlay outlived the window, and timestamps then
    jumped backwards mid-overlay.) Any segment overlapping a member starts no
    earlier than ``start - segment length``, so the offset is never negative."""
    return min(o.start_pdt for o in members) - timedelta(seconds=_MAX_SEG_S)


def _art_path(o: OverlayEvent) -> str:
    return str(config.UPLOAD_DIR / Path(o.image_filename).name)


def _due(ch: Channel, pl, seq: int) -> float:
    """When ``seq`` is published to viewers (time.monotonic()): once the origin is a full
    hold-back ahead of it, one segment length for each segment still to come."""
    to_come = seq + _effective_buffer(ch) - pl.segments[-1].seq
    return time.monotonic() + max(0, to_come) * (pl.target_duration or 6)


def _make_overlay_job(channel_id: str, variant_index: int, vp, seg,
                      members: list, cid: str, due: Optional[float] = None) -> Job:
    sp = _parse_pdt(seg.pdt)
    anchor_pdt = comp_mux_anchor(members)
    layers = []
    for o in members:
        art = library.by_filename(Path(o.image_filename).name) or {}
        layers.append(Layer(
            overlay_type=o.overlay_type.value,
            event_offset=(sp - o.start_pdt).total_seconds() if sp else 0.0,
            duration=(o.end_pdt - o.start_pdt).total_seconds(),
            options=dict(o.options or {}), seg_epoch=sp.timestamp() if sp else None,
            motion=bool(art.get("motion")), media_duration=art.get("duration"),
            has_audio=bool(art.get("has_audio"))))
    mux_offset = 0.0
    if sp is not None and anchor_pdt is not None:
        mux_offset = max(0.0, (sp - anchor_pdt).total_seconds())
    return Job(
        channel_id=channel_id, variant_index=variant_index,
        overlay_id=cid, seq=seg.seq, origin_url=seg.uri, vp=vp,
        images=[_art_path(o) for o in members], layers=layers,
        seg_duration=(seg.duration or 0.0), mux_offset=mux_offset, due=due, seg=seg)


def _queue_overlay(ch: Channel, variant_index: int, vp, pl, seg, members: list, cid: str) -> None:
    """Queue a segment's transcode, unless viewers already have it as something else."""
    if not store.decided_otherwise(ch.id, seg.seq, cid):
        pool.ensure(_make_overlay_job(ch.id, variant_index, vp, seg, members, cid,
                                      _due(ch, pl, seg.seq)))


def _job_obsolete(job: Job) -> bool:
    """A queued transcode nobody will see: its segment has gone out without it, or its
    overlay was deleted, switched off, moved, or stacked with another since."""
    ch = store.get_channel(job.channel_id)
    if ch is None or ch.status == "stopped":
        return True
    if store.decided_otherwise(job.channel_id, job.seq, job.overlay_id):
        return True
    overlays = [o for o in store.overlays_for_channel(job.channel_id) if o.enabled]
    return _composition(overlays, job.seg)[0] != job.overlay_id


def _all_variants_ready(ch: Channel, overlay_id: str, seq: int) -> tuple:
    """(all_ready, ready_count). An overlaid segment is only published once EVERY
    variant has its copy transcoded, so an ABR switch never lands on a
    not-yet-ready variant (the root of cross-variant desync/buffering)."""
    ready = sum(1 for vi in range(len(ch.variants))
                if pool.status_of(ch.id, vi, overlay_id, seq) == JobStatus.READY)
    return ready == len(ch.variants) and ready > 0, ready


# One skip-log per (overlay, seq) so a not-ready gate is visible but not spammy.
_skip_logged: set = set()


def _log_skip(channel_id: str, overlay_id: str, seq: int, ready: int, total: int) -> None:
    k = (channel_id, overlay_id, seq)
    if k in _skip_logged:
        return
    _skip_logged.add(k)
    log.warning("skipping overlay %s seq=%s: transcoding in progress "
                "(%d/%d variants ready) — playing origin segment",
                overlay_id, seq, ready, total)
    if len(_skip_logged) > 5000:
        _skip_logged.clear()


# --- background pre-warm: transcode overlays the moment they're schedulable --

def _earliest_from(ch: Channel, output_edge: datetime) -> datetime:
    codec = "hevc" if _is_hevc(ch) else "h264"
    measured = pool.transcode_seconds(ch.id)
    transcode_s = max(measured or 0.0, DEFAULT_TRANSCODE_S[codec] if measured is None else 2.0)
    return output_edge + timedelta(seconds=transcode_s + START_MARGIN_S)


def _policy_context(ch: Channel, output_edge: datetime) -> adpolicy.Context:
    return adpolicy.Context(output_edge=output_edge,
                            earliest=_earliest_from(ch, output_edge),
                            guard=ch.ad_guard_seconds, now=datetime.now(timezone.utc))


async def _publish_changes(changes: list) -> None:
    for action, o in changes:
        store.add_overlay(o)
        kind = {"created": "overlay_created", "dropped": "overlay_dropped"}.get(
            action, "overlay_updated")
        last = o.history[-1] if o.history else {}
        log.info("ad policy: %s overlay=%s ch=%s window=%s..%s (%s)", action, o.id,
                 o.channel_id, o.start_pdt.isoformat(), o.end_pdt.isoformat(),
                 last.get("reason", ""))
        await _broadcast({"type": kind, "overlay": o.model_dump(mode="json")})
        typ = o.overlay_type.value.replace("_", " ")
        if action == "dropped":
            await tracking.alert(o.channel_id, "dropped", "warning",
                                 f"{typ} dropped: {last.get('reason', '')}", overlay_id=o.id)
        elif last.get("event") == "ended_early":
            tracking.mark(o.id, cut_short=True)
            reason = last.get("reason", "ad break")
            again = "replay, not repeated" not in reason
            reason = reason.replace(" (replay, not repeated)", "")
            await tracking.alert(o.channel_id, "cut_short", "info",
                                 f"{typ} cut short by {reason}" +
                                 ("; replaying after the break" if again else ""),
                                 overlay_id=o.id)


async def _apply_policy(ch: Channel, output_edge: datetime) -> None:
    if not ch.protect_ad_breaks:
        return
    tracker = _tracker(ch.id)
    if not tracker.breaks:
        return
    changes = adpolicy.apply(store.overlays_for_channel(ch.id), tracker.breaks,
                             _policy_context(ch, output_edge), store.injected_count, new_id)
    await _publish_changes(changes)


async def _run_ad_policy(ch: Channel, window: dict) -> None:
    await _apply_policy(ch, datetime.fromisoformat(window["output_edge_pdt"]))


# Rules are materialized every few seconds, not every pre-warm tick.
_last_materialize: dict[str, float] = {}
MATERIALIZE_INTERVAL = 5.0


def _rule_art(rule: OverlayRule) -> Optional[tuple]:
    try:
        return _resolve_art(rule.overlay_type.value, rule.asset_id, None)
    except HTTPException as exc:
        log.warning("rule %s has no usable image: %s", rule.id, exc.detail)
        return None


def _rule_candidates(rule: OverlayRule, ch: Channel, earliest: datetime) -> list:
    """[(occurrence number, start)] coming up for a rule, by its trigger. Numbers
    are stable (the break's or programme's start time), so nothing is made twice."""
    delay = timedelta(seconds=rule.delay_s or 0.0)
    if rule.trigger == "cadence":
        return automation.occurrences(rule, earliest, earliest + automation.horizon(rule))
    if rule.trigger == "after_break":
        guard = timedelta(seconds=ch.ad_guard_seconds if ch.protect_ad_breaks else 0.0)
        out = []
        for b in _tracker(ch.id).breaks:
            if b.end is None:
                continue
            t = b.end + guard + delay
            if t >= earliest - timedelta(seconds=30) and automation.in_window(rule, t):
                out.append((int(b.start.timestamp()), max(t, earliest)))
        return out[-automation.MAX_AHEAD:]
    if rule.trigger == "epg" and rule.epg_url:
        g = epg.cached(rule.epg_url)
        if g is None:
            return []
        until = earliest + timedelta(hours=2)
        return [(int(p.start.timestamp()), p.start + delay) for p in g.programmes
                if epg.matches(p, rule.epg_channel or "", rule.epg_match)
                and earliest <= p.start + delay < until
                and automation.in_window(rule, p.start + delay)][:automation.MAX_AHEAD]
    return []   # manual: only fired through the API


async def _refresh_guides(ch: Channel) -> None:
    for rule in store.rules_for_channel(ch.id):
        if rule.enabled and rule.trigger == "epg" and rule.epg_url:
            try:
                await epg.load(app.state.http, rule.epg_url)
            except Exception as exc:  # noqa: BLE001
                await tracking.alert(ch.id, "epg_failed", "warning",
                                     f"Could not load the programme guide for rule "
                                     f"\"{rule.name}\": {exc}", key=f"{ch.id}:epg:{rule.id}")


def _materialize_rules(ch: Channel, earliest: datetime, force: bool = False) -> list:
    """Create each enabled rule's next occurrences (up to automation.MAX_AHEAD
    ahead). An occurrence that would clash is still recorded, as dropped, so the
    dashboard can show why it never aired."""
    now_m = time.monotonic()
    if not force and now_m - _last_materialize.get(ch.id, 0.0) < MATERIALIZE_INTERVAL:
        return []
    _last_materialize[ch.id] = now_m
    created = []
    overlays = store.overlays_for_channel(ch.id)
    now = datetime.now(timezone.utc)
    for rule in store.rules_for_channel(ch.id):
        if not rule.enabled or rule.trigger == "manual":
            continue
        mine = [o for o in overlays if o.rule_id == rule.id]
        have = {o.occurrence for o in mine}
        pending = sum(1 for o in mine if o.enabled and o.start_pdt >= earliest)
        room = automation.MAX_AHEAD - pending
        if room <= 0:
            continue
        art = None
        dur = timedelta(seconds=rule.duration_s)
        for n, t in _rule_candidates(rule, ch, earliest):
            if room <= 0:
                break
            if n in have:
                continue
            if rule.max_per_hour:
                hk = automation.hour_key(rule, t)
                aired = sum(1 for o in mine if o.outcome != "dropped"
                            and automation.hour_key(rule, o.requested_start or o.start_pdt) == hk)
                if aired >= rule.max_per_hour:
                    continue
            art = art or _rule_art(rule)
            if art is not None and rule.overlay_type.value == "qr" and (rule.options or {}).get("url"):
                _, qf, _ = _type_options("qr", rule.options, art[0], art[1])
                art = (qf, None)
            if art is None:
                break
            o = OverlayEvent(
                id=new_id(), channel_id=ch.id, overlay_type=rule.overlay_type,
                image_filename=art[0], asset_id=art[1], start_pdt=t, end_pdt=t + dur,
                options=_clean_options(rule.overlay_type.value, rule.options), rule_id=rule.id,
                occurrence=n,
                requested_start=t,
                history=[{"at": now.isoformat(), "event": "scheduled",
                          "reason": f"automation rule \"{rule.name}\""}])
            other = _clash(ch.id, rule.overlay_type.value, t, t + dur) or next(
                (x for x in mine if x.enabled and x.start_pdt < t + dur and x.end_pdt > t), None)
            if other is not None:
                o.enabled = False
                o.outcome = "dropped"
                o.history.append({"at": now.isoformat(), "event": "dropped",
                                  "reason": (f"overlaps the {other.overlay_type.value.replace('_', ' ')} "
                                             f"overlay at {other.start_pdt.isoformat(timespec='seconds')}")})
            store.add_overlay(o)
            mine.append(o)
            overlays.append(o)
            have.add(n)
            created.append(o)
            room -= 1
    return created


_proof_tried: set = set()
_proof_tasks: dict[str, asyncio.Task] = {}


async def _check_delivery(ch: Channel, output_edge: datetime) -> None:
    """Alert on overlays whose window has passed without airing, and start taking a proof
    still for overlays that have aired."""
    grace = timedelta(seconds=10)
    for o in store.overlays_for_channel(ch.id):
        if (o.enabled and o.outcome is None and o.end_pdt + grace < output_edge
                and store.injected_count(o.id) == 0
                and o.end_pdt > output_edge - timedelta(hours=1)):
            await tracking.alert(ch.id, "not_aired", "error",
                                 f"{o.overlay_type.value.replace('_', ' ')} "
                                 f"{o.start_pdt.isoformat(timespec='seconds')} - "
                                 f"{o.end_pdt.isoformat(timespec='seconds')} never aired",
                                 overlay_id=o.id)
    # In the background: it runs ffmpeg and may wait on S3, and new segments must not.
    task = _proof_tasks.get(ch.id)
    if task is None or task.done():
        _proof_tasks[ch.id] = asyncio.create_task(_take_proof(ch, output_edge))


async def _take_proof(ch: Channel, output_edge: datetime) -> None:
    """A proof still for one overlay that has aired without one, from the aired segment."""
    for r in tracking.for_channel(ch.id):
        if r.proof or not r.aired or r.overlay_id in _proof_tried:
            continue
        # Take the frame 1 s after the overlay is fully in (past its fade or slide),
        # in whichever aired segment contains that moment.
        o = store.get_overlay(r.overlay_id)
        want = (o.start_pdt + timedelta(seconds=1.0)) if o else None
        seq, off = None, 1.0
        for sq in sorted(r.aired):
            pdt, dur, _ = r.aired[sq]
            sp = _parse_pdt(pdt)
            if sp is None:
                continue
            if want is None or sp + timedelta(seconds=dur or 0) > want:
                seq = sq
                off = max(0.1, min((dur or 2.0) - 0.1, (want - sp).total_seconds() if want else 1.0))
                break
        if seq is None:
            continue   # the right segment has not aired yet
        _, dur, comp = r.aired[seq]
        url = pool.url_of(ch.id, 0, comp, seq)   # set when the segment went to S3
        f = (config.SEGMENT_DIR / f"proof-{r.overlay_id}.ts" if storage.enabled()
             else pool.segment_path(ch.id, 0, comp, seq))
        if not (url if storage.enabled() else f.exists()):
            # Not written yet for the newest seq, or already swept: try once more later.
            if output_edge - (r.air_window()[1] or output_edge) > timedelta(minutes=5):
                _proof_tried.add(r.overlay_id)
            continue
        _proof_tried.add(r.overlay_id)
        try:
            if url and not await asyncio.to_thread(storage.fetch_segment, url, f):
                break
            if await capture_proof(f, r.overlay_id, offset_s=off):
                tracking.mark(r.overlay_id, proof=True)
        except storage.StorageError as exc:
            log.warning("proof still for %s: %s", r.overlay_id, exc)
        finally:
            if url:
                f.unlink(missing_ok=True)
        break


async def _ad_playlist(ch: Channel, tracker: BreakTracker, pl0):
    """The media playlist to read ad markers from. While the first variant has none, the
    others are looked at now and then, and the one that has them is used from then on."""
    vi = _ad_variant.get(ch.id, 0)
    if vi and vi < len(ch.variants):
        try:
            return await _channel_media(ch.id, ch.variants[vi].origin_uri, fresh=True)
        except Exception as exc:  # noqa: BLE001
            log.debug("ad markers: v%s of ch=%s unavailable: %s", vi, ch.id, exc)
            return pl0
    has = lambda pl: any(is_ad_like(t) for s in pl.segments for t in s.tags)  # noqa: E731
    now = time.monotonic()
    if (len(ch.variants) < 2 or tracker.has_markers or has(pl0)
            or now - _ad_searched.get(ch.id, -AD_SEARCH_INTERVAL) < AD_SEARCH_INTERVAL):
        return pl0
    _ad_searched[ch.id] = now
    others = await asyncio.gather(
        *(_channel_media(ch.id, v.origin_uri) for v in ch.variants[1:]), return_exceptions=True)
    for i, pl in enumerate(others, start=1):
        if not isinstance(pl, BaseException) and has(pl):
            log.info("ad markers of ch=%s are read from variant %d; the first has none", ch.id, i)
            _ad_variant[ch.id] = i
            return pl
    return pl0


_origin_warned: dict[str, float] = {}
PREWARM_LIMIT = 30.0


async def _watch_ad_reading(ch: Channel) -> None:
    """Say so, once per outage, when an active channel's ad markers are not being read."""
    _ad_watched.setdefault(ch.id, datetime.now(timezone.utc))
    if not _ads_unread(ch):
        _ad_unread.discard(ch.id)
    elif ch.id not in _ad_unread:
        _ad_unread.add(ch.id)
        await tracking.alert(ch.id, "ads_unread", "error",
                             "Ad breaks are not being read from the origin",
                             key=f"{ch.id}:ads_unread:{time.time()}")


async def _prewarm_channel(ch: Channel) -> None:
    """Per channel, every tick:

    1. read ad markers;
    2. create automation occurrences that are coming up;
    3. move overlays out of ad breaks (delay / end early + replay);
    4. queue overlay transcodes for EVERY variant as soon as a covered origin
       segment appears — long before it reaches our held-back live edge, fanned out
       across all variants in parallel so segments are ready before any player asks.
    """
    tracker = _tracker(ch.id)
    try:
        pl0 = await _channel_media(ch.id, ch.variants[0].origin_uri, fresh=True)
    except Exception as exc:  # noqa: BLE001
        if time.monotonic() - _origin_warned.get(ch.id, -60.0) >= 60:
            _origin_warned[ch.id] = time.monotonic()
            log.warning("ch=%s: the origin can't be read, so no ad breaks or overlays: %s",
                        ch.id, str(exc) or type(exc).__name__)
        return
    changed = tracker.ingest(await _ad_playlist(ch, tracker, pl0))
    _ad_read[ch.id] = datetime.now(timezone.utc)
    for b in changed:
        db.upsert_ad_break(ch.id, b)
        await _broadcast({"type": "ad_break", "channel_id": ch.id, "ad_break": b.to_dict()})
    origin_edge = _live_edge_pdt(pl0)
    if origin_edge is not None:
        output_edge = _output_edge(ch, origin_edge, pl0.target_duration)
        if time.monotonic() - _last_materialize.get(ch.id, 0.0) >= MATERIALIZE_INTERVAL:
            await _refresh_guides(ch)
        for o in _materialize_rules(ch, _earliest_from(ch, output_edge)):
            await _broadcast({"type": "overlay_dropped" if o.outcome else "overlay_created",
                              "overlay": o.model_dump(mode="json")})
            if o.outcome == "dropped":
                await tracking.alert(ch.id, "dropped", "warning",
                                     f"{o.overlay_type.value.replace('_', ' ')} dropped: {o.history[-1]['reason']}",
                                     overlay_id=o.id)
        await _apply_policy(ch, output_edge)
        await _check_delivery(ch, output_edge)
    tracking.flush()

    overlays = [o for o in store.overlays_for_channel(ch.id) if o.enabled]
    if not overlays:
        return
    breaks = tracker.breaks if ch.protect_ad_breaks else []
    rest = await asyncio.gather(
        *(_channel_media(ch.id, v.origin_uri, fresh=True) for v in ch.variants[1:]),
        return_exceptions=True)
    for vi, (variant, pl) in enumerate(zip(ch.variants, [pl0, *rest])):
        if isinstance(pl, BaseException):
            log.debug("prewarm origin fetch failed ch=%s v%s: %s", ch.id, vi, pl)
            continue
        vp = variant_video_params(variant)
        for seg in pl.segments:
            iv = _seg_interval(seg)
            if iv is not None and breaks and adpolicy.segment_in_break(breaks, *iv):
                continue
            cid, members = _composition(overlays, seg)
            if cid is not None:
                _queue_overlay(ch, vi, vp, pl, seg, members, cid)


async def _prewarm_loop() -> None:
    """Look at every active channel each tick, each in a task of its own: one slow origin
    must not hold up the others. A channel still busy from the last tick is left alone."""
    running: dict[str, asyncio.Task] = {}

    async def one(ch: Channel) -> None:
        try:
            # Never for ever: a check that hangs would stop detection on this channel.
            await asyncio.wait_for(_prewarm_channel(ch), PREWARM_LIMIT)
        except Exception as exc:  # noqa: BLE001
            log.warning("prewarm failed ch=%s: %s", ch.id, str(exc) or type(exc).__name__)

    try:
        while True:
            running = {cid: t for cid, t in running.items() if not t.done()}
            for ch in store.list_channels():
                if ch.status != "active" or not ch.variants:
                    continue
                if ch.id not in running:
                    running[ch.id] = asyncio.create_task(one(ch))
                try:
                    await _watch_ad_reading(ch)
                except Exception as exc:  # noqa: BLE001
                    log.warning("ch=%s: %s", ch.id, exc)
            await asyncio.sleep(config.PREWARM_INTERVAL)
    finally:
        for t in running.values():
            t.cancel()


async def _retention_loop() -> None:
    """Sweep aged-out transcoded segments and the bookkeeping that tracks them.

    Run in a worker thread: it walks the segment tree, which on a busy channel
    is thousands of files, and the event loop is also serving live manifests."""
    while True:
        try:
            await asyncio.to_thread(retention.sweep_segments)
            pool.prune(config.SEGMENT_RETENTION_SECONDS)
            await asyncio.to_thread(sweep_proof)
            _prune_origin_cache()
        except Exception as exc:  # noqa: BLE001
            log.warning("retention sweep failed: %s", exc)
        await asyncio.sleep(config.RETENTION_INTERVAL)


def _prune_origin_cache() -> None:
    """Drop cached origin playlists and their locks once they go unused. The
    lock map in particular is keyed by URL and would otherwise keep an entry per
    variant of every channel ever ingested."""
    now = time.monotonic()
    stale = [u for u, (ts, _) in _origin_cache.items() if now - ts > 600]
    for url in stale:
        _origin_cache.pop(url, None)
    for url in [u for u in _origin_locks if u not in _origin_cache]:
        lock = _origin_locks.get(url)
        if lock is not None and not lock.locked():
            _origin_locks.pop(url, None)


def segment_path(channel_id: str, variant_index: int, overlay_id: str, seq: int) -> str:
    """Where a player fetches an overlaid segment.

    A path rather than an absolute URL, so the player stays on whichever origin
    served it the playlist. It carries PUBLIC_BASE_URL's path ("/tvpstudio"
    behind nginx): a bare "/segment/..." would resolve to the host root, outside
    the prefix the load balancer routes here, and 404."""
    return f"{config.PUBLIC_PATH}/segment/{channel_id}/{variant_index}/{overlay_id}/{seq}.ts"


@app.get("/manifest/{channel_id}/{session_id}/{variant_index}.m3u8")
async def serve_child(channel_id: str, session_id: str, variant_index: int):
    ch = store.get_channel(channel_id)
    if not ch or variant_index >= len(ch.variants):
        raise HTTPException(404, "variant not found")
    if ch.status == "stopped":
        return _ended(channel_id, variant_index)
    variant = ch.variants[variant_index]

    try:
        pl = await _channel_media(channel_id, variant.origin_uri)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, f"origin fetch failed: {exc}")

    overlays = [o for o in store.overlays_for_channel(channel_id) if o.enabled]
    vp = variant_video_params(variant)
    tl = _timeline(channel_id, variant_index)
    # Look-ahead safety net: make sure THIS variant's covered segments are queued
    # (the background pre-warm loop already queues every variant continuously).
    breaks = _tracker(channel_id).breaks if ch.protect_ad_breaks else []
    for seg in pl.segments:
        cid, members = _composition(overlays, seg)
        if cid is not None and seg.seq > tl.max_frozen_seq:
            _queue_overlay(ch, variant_index, vp, pl, seg, members, cid)

    def decide(seg):
        """origin / overlay(all-variants READY). Never returns None: we never
        stall the live edge waiting for a transcode. If the overlaid segment
        isn't ready on every variant yet, we publish the plain origin segment and
        log a skip — so playback never buffers on an overlay transition."""
        cid, members = _composition(overlays, seg)
        if cid is None:
            return ("origin", seg.uri, None)
        # Safety net: never put an overlay on a segment inside a known ad break,
        # even if the break was detected too late for the policy to move it.
        # (If another variant already committed this seq, its decision still wins.)
        iv = _seg_interval(seg)
        in_break = bool(breaks) and iv is not None and adpolicy.segment_in_break(breaks, *iv)
        if not in_break:
            _queue_overlay(ch, variant_index, vp, pl, seg, members, cid)
        ready, nready = _all_variants_ready(ch, cid, seg.seq)
        ready = ready and not in_break
        # The first variant to freeze this seq commits the decision (composition id
        # when all variants are ready, else origin); every other variant AND the
        # audio/subtitle renditions follow that same committed decision, so the
        # #EXT-X-DISCONTINUITY lands on the same segment everywhere.
        decided = store.record_seq_decision(channel_id, seg.seq,
                                            cid if ready else None)
        uri = segment_path(channel_id, variant_index, decided, seg.seq) if decided else None
        if decided is not None and storage.enabled():
            uri = pool.url_of(channel_id, variant_index, decided, seg.seq)
        if uri is not None:
            for oid in store.comp_members(decided):
                store.mark_injected(oid, seg.seq)
                o = store.get_overlay(oid)
                if o is not None:
                    tracking.aired(o, seg.seq, seg.pdt, seg.duration or 0.0, decided)
            return ("overlay", uri, decided)
        if not in_break:
            _log_skip(channel_id, cid, seg.seq, nready, len(ch.variants))
            why = pool.late_stage(channel_id, len(ch.variants), cid, seg.seq)
            for o in members:
                first_miss = tracking.skipped(o, seg.seq)
                if _stop_after_miss(o, seg, why):
                    _pending_alerts.append((channel_id, "cut_short", "warning",
                        f"{o.overlay_type.value.replace('_', ' ')} stopped after missing segment "
                        f"{seg.seq} ({why})", o.id))
                elif first_miss:
                    _pending_alerts.append((channel_id, "skip", "warning",
                        f"{o.overlay_type.value.replace('_', ' ')} missed segment {seg.seq} ({why})", o.id))
        return ("origin", seg.uri, None)

    before_max = tl.max_frozen_seq
    # Mirror the origin's window length so the output isn't shorter than origin.
    window_size = len(pl.segments) or 1
    tl.advance(pl.segments, _effective_buffer(ch), decide, window_size)
    out = tl.render(pl.discontinuity_sequence, pl.target_duration,
                    version=pl.version, header_extra=pl.header_extra)

    if overlays and tl.max_frozen_seq != before_max:
        n_overlay = sum(1 for d in tl.frozen.values() if d.kind == "overlay")
        log.info("child v%s: origin=%d exposed=%d overlays=%d overlaid=%d "
                 "disc_seq=%d edge_seq=%d", variant_index, len(pl.segments),
                 len(out.segments), len(overlays), n_overlay,
                 out.discontinuity_sequence, tl.max_frozen_seq)

    await _drain_alerts()
    text = manifest.render_media(out)
    if ch.status == "active":     # (it may have been stopped while this was being made)
        _last_served[(channel_id, variant_index)] = (time.monotonic(), text)
    # Overlaid segment URLs carry the viewer's session so each delivery can be
    # counted per viewer (impressions); origin segments are untouched.
    prefix = f"{config.PUBLIC_PATH}/segment/"
    sid = re.sub(r"[^A-Za-z0-9_-]", "", session_id)[:64]
    text = "\n".join(f"{ln}?s={sid}" if ln.startswith(prefix) else ln for ln in text.split("\n"))
    if storage.enabled():
        # The CDN delivers the segments, so count them as they are offered instead.
        listed = [(d.seq, d.overlay_id) for d in tl.frozen.values() if d.kind == "overlay"]
        for _, comp in tracking.offered(channel_id, sid, tl.max_frozen_seq, listed):
            tracking.hit(store.comp_members(comp), variant_index, sid)
    return PlainTextResponse(text, media_type="application/vnd.apple.mpegurl")


def _stop_after_miss(o: OverlayEvent, seg, why: str) -> bool:
    """End a short overlay at a segment it missed after going on air, so it does not
    vanish and come back. A long one (an all-day logo) carries on after the gap: the rest
    of its time is worth more. True if it was stopped."""
    limit = config.STOP_AFTER_MISS_SECONDS
    length = o.requested_seconds or (o.end_pdt - o.start_pdt).total_seconds()
    if limit <= 0 or length > limit:
        return False
    # On air before this segment, and not since: a variant running behind passes old
    # misses again, which must not stop an overlay that started late or came back.
    rec = tracking.get(o.id)
    aired = rec.aired if rec else {}
    if not any(s < seg.seq for s in aired) or any(s >= seg.seq for s in aired):
        return False
    iv = _seg_interval(seg)
    if iv is None or not o.start_pdt < iv[0] < o.end_pdt:
        return False
    old_end, o.end_pdt = o.end_pdt, iv[0]
    # No new revision, as when an ad break cuts it short: what has aired is unchanged.
    o.requested_seconds = length
    o.history.append({"at": datetime.now(timezone.utc).isoformat(), "event": "ended_early",
                      "reason": f"missed segment {seg.seq} ({why})",
                      "from": old_end.isoformat(timespec="seconds"),
                      "to": o.end_pdt.isoformat(timespec="seconds")})
    store.add_overlay(o)
    _pending_updates.append(o)
    log.warning("overlay %s stopped at seq=%s: %s", o.id, seg.seq, why)
    return True


# Alerts and overlay changes raised inside decide() (sync), sent once the playlist is
# rendered.
_pending_alerts: list = []
_pending_updates: list = []


async def _drain_alerts() -> None:
    while _pending_updates:
        await _broadcast({"type": "overlay_updated",
                          "overlay": _pending_updates.pop(0).model_dump(mode="json")})
    while _pending_alerts:
        cid, kind, sev, msg, oid = _pending_alerts.pop(0)
        await tracking.alert(cid, kind, sev, msg, overlay_id=oid)


@app.get("/segment/{channel_id}/{variant_index}/{overlay_id}/{seq}.ts")
async def serve_segment(channel_id: str, variant_index: int, overlay_id: str, seq: int,
                        s: Optional[str] = None):
    path = pool.segment_path(channel_id, variant_index, overlay_id, seq)
    if not path.exists():
        log.warning("segment requested but not on disk: ch=%s v%s overlay=%s seq=%s",
                    channel_id, variant_index, overlay_id, seq)
        raise HTTPException(404, "segment not ready")
    tracking.hit(store.comp_members(overlay_id), variant_index, s)
    return FileResponse(path, media_type="video/mp2t")


@app.get("/api/channels/{channel_id}/debug")
async def debug_channel(channel_id: str, variant_index: int = 0):
    """Per-segment view of why overlays are/aren't being applied: each origin
    segment's PDT, which overlay (if any) covers it, and its transcode status
    plus any ffmpeg error. The single best place to diagnose 'no overlay'."""
    ch = store.get_channel(channel_id)
    if not ch or variant_index >= len(ch.variants):
        raise HTTPException(404, "channel/variant not found")
    variant = ch.variants[variant_index]
    text = await _fetch_text(variant.origin_uri)
    pl = manifest.parse_media(text, variant.origin_uri)
    overlays = [o for o in store.overlays_for_channel(channel_id) if o.enabled]

    rows = []
    for seg in pl.segments:
        seg_pdt = _parse_pdt(seg.pdt)
        cid, members = _composition(overlays, seg)  # overlap-based, matches serving
        status = err = timing = None
        if cid is not None:
            st = pool.status_of(channel_id, variant_index, cid, seg.seq)
            status = st.value if st else None
            err = pool.error_of(channel_id, variant_index, cid, seg.seq)
            timing = pool.timing_of(channel_id, variant_index, cid, seg.seq)
        rows.append({
            "seq": seg.seq, "pdt": seg.pdt, "pdt_parsed": bool(seg_pdt),
            "covered_by": members[0].id if members else None,
            "composition": cid,
            "layers": [o.overlay_type.value for o in members],
            "transcode_status": status,
            "error": (err[:400] if err else None),
            "timing": timing,
        })

    return {
        "channel_id": channel_id,
        "variant_index": variant_index,
        "origin_uri": variant.origin_uri,
        "buffer_segments": config.BUFFER_SEGMENTS,
        "origin_segment_count": len(pl.segments),
        "any_segment_has_pdt": any(r["pdt_parsed"] for r in rows),
        "active_overlays": [
            {"id": o.id, "type": o.overlay_type.value,
             "start_pdt": o.start_pdt.isoformat(), "end_pdt": o.end_pdt.isoformat(),
             "image_exists": (config.UPLOAD_DIR / o.image_filename).exists()}
            for o in overlays],
        "segments": rows,
    }


@app.get("/api/health")
async def health(response: Response):
    """What is actually working, not merely that the process is up.

    Each dependency is reported separately and the ones that stop overlays from
    being delivered mark the service degraded, so monitoring sees trouble
    coming — a full disk or a missing ffmpeg is invisible until a transcode
    fails, by which point viewers have already seen it. Degraded answers 503 so
    a load balancer or an alert can act on the status code alone."""
    checks: dict[str, dict] = {}

    db_ok, db_detail = await asyncio.to_thread(db.ping)
    checks["database"] = {
        "ok": db_ok or not config.DB_ENABLED,
        "required": config.DB_ENABLED,
        "detail": db_detail,
    }

    for binary, attr in (("ffmpeg", "FFMPEG"), ("ffprobe", "FFPROBE")):
        found = shutil.which(getattr(config, attr))
        checks[binary] = {
            "ok": bool(found),
            "required": True,
            "detail": found or f"{getattr(config, attr)} not found on PATH",
        }

    if storage.enabled():
        s3_ok, s3_detail = await asyncio.to_thread(storage.ping)
        checks["s3"] = {"ok": s3_ok, "required": True, "detail": s3_detail}

    free_mb = retention.disk_free_mb()
    checks["disk"] = {
        "ok": free_mb is None or free_mb >= config.MIN_FREE_DISK_MB,
        "required": True,
        "detail": ("unknown" if free_mb is None
                   else f"{free_mb:.0f} MB free (floor {config.MIN_FREE_DISK_MB} MB)"),
    }

    # Not required: an origin that is down is not a fault of this service.
    unread = [c.name for c in store.list_channels() if _ads_unread(c)]
    checks["ad_breaks"] = {"ok": not unread, "required": False,
                           "detail": "not read for: " + ", ".join(unread) if unread
                           else "read on every active channel"}

    degraded = sorted(k for k, c in checks.items() if c["required"] and not c["ok"])
    if degraded:
        response.status_code = 503
        log.warning("health degraded: %s", ", ".join(degraded))

    return {
        "ok": not degraded,
        "degraded": degraded,
        "checks": checks,
        "channels": len(store.list_channels()),
        "transcodes_tracked": pool.tracked(),
        "transcode_timing": pool.timing_summary(),
        "env": config.ENV_NAME,
        "public_base_url": config.PUBLIC_BASE_URL,
    }
