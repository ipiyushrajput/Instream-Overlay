"""The overlay library: the images an operator can schedule, grouped by overlay type.

Every type has a **built-in** image (shipped in ``app/art/defaults``), which can never
be deleted, so there is always something to schedule. Operators upload their own
images per type; any one of them (or the built-in) can be the type's **default**, the
one pre-selected when scheduling.

Uploads are checked for what the transcoder needs — an image of the right shape, and
for band layouts a transparent "pocket" where the video shows through — and are always
re-encoded to a clean PNG, so nothing but pixels reaches ffmpeg later.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import shutil
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from . import config, db, storage
from .codecs import POCKETS, SQUEEZE_TYPES

log = logging.getLogger("overlay.library")

ART_DIR = Path(__file__).resolve().parent / "art" / "defaults"
MAX_UPLOAD_BYTES = 10 * 1024 * 1024        # still images
MAX_MOTION_BYTES = 80 * 1024 * 1024        # animated images and video clips
MAX_MOTION_SECONDS = 60.0
STILL_CODECS = {"png", "mjpeg", "webp", "bmp", "tiff"}
MOTION_CODECS = {"gif", "apng", "vp8", "vp9", "h264", "hevc", "prores", "qtrle", "png",
                 "mpeg4", "av1", "mjpeg"}


@dataclass(frozen=True)
class TypeSpec:
    key: str
    label: str
    layer: str              # "squeeze" | "graphic"
    description: str
    full_frame: bool        # art must be a 16:9 frame (bands, PIP)
    pocket_transparent: bool  # the video pocket must be see-through
    builtin_file: str       # in ART_DIR
    builtin_name: str
    legacy_filename: Optional[str] = None  # name older overlays reference


# Order is the order the console shows them in.
TYPES: dict[str, TypeSpec] = {t.key: t for t in (
    TypeSpec("lband", "L-band", "squeeze",
             "Video squeezes to the top right; your art fills the left and bottom.",
             True, True, "lband.png", "Samsung TV Plus L-band", "default_lband.png"),
    TypeSpec("top_band", "Top band", "squeeze",
             "Video is pushed down; your art runs across the top.",
             True, True, "top_band.png", "Samsung TV Plus top band", "default_top_band.png"),
    TypeSpec("bottom_band", "Bottom band", "squeeze",
             "Video is pushed up; your art runs across the bottom.",
             True, True, "bottom_band.png", "Samsung TV Plus bottom band",
             "default_bottom_band.png"),
    TypeSpec("pip", "PIP", "squeeze",
             "Video shrinks into a window; your art fills the frame behind it.",
             True, False, "pip.png", "Samsung TV Plus PIP ad", "default_pip.png"),
    TypeSpec("rband", "Right L", "squeeze",
             "Video squeezes to the top left; your art fills the right and bottom.",
             True, True, "rband.png", "Samsung TV Plus right-hand L"),
    TypeSpec("double_box", "Double box", "squeeze",
             "Video plays in a large box on the left; your art fills the frame around it.",
             True, False, "double_box.png", "Samsung TV Plus double box"),
    TypeSpec("logo", "Logo", "graphic",
             "A logo in a corner of the full-size video (top right by default).",
             False, False, "logo.png", "Samsung TV Plus logo"),
    TypeSpec("lower_third", "Lower third", "graphic",
             "A headline strap at the bottom left; you type the text, the image is its plate.",
             False, False, "lower_third.png", "Samsung TV Plus lower-third plate"),
    TypeSpec("ticker", "Ticker", "graphic",
             "Text crawling right to left along a bar at the bottom; the image is the bar.",
             False, False, "ticker.png", "Samsung TV Plus ticker bar"),
    TypeSpec("clock", "Clock", "graphic",
             "Stream time or a countdown in a corner; the image is the plate behind it.",
             False, False, "clock.png", "Samsung TV Plus clock plate"),
    TypeSpec("qr", "QR code", "graphic",
             "A QR code in a corner. Give a link when scheduling and the code is made for it.",
             False, False, "qr.png", "Samsung TV Plus QR (samsungtvplus.com)"),
)}


def builtin_id(overlay_type: str) -> str:
    return f"builtin-{overlay_type}"


class LibraryError(ValueError):
    """An upload the library refuses, with a message fit for the operator."""


# --- the store ---------------------------------------------------------------

class Library:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._assets: dict[str, dict] = {}

    def load(self) -> None:
        """Install the built-ins (copied into the upload dir, where the transcoder
        reads art) and load the operator's assets from the database."""
        config.ensure_dirs()
        rows = {r["id"]: r for r in db.load_assets()}
        for spec in TYPES.values():
            src = ART_DIR / spec.builtin_file
            if not src.exists():
                log.error("built-in art missing: %s", src)
                continue
            filename = spec.legacy_filename or f"default_{spec.key}.png"
            dest = config.UPLOAD_DIR / filename
            if not dest.exists() or _sha256(dest.read_bytes()) != _sha256(src.read_bytes()):
                shutil.copyfile(src, dest)
            w, h = _probe_size(dest)
            aid = builtin_id(spec.key)
            prior = rows.pop(aid, {})
            self._assets[aid] = {
                "id": aid, "overlay_type": spec.key, "name": spec.builtin_name,
                "filename": filename, "width": w, "height": h,
                "sha256": _sha256(dest.read_bytes()), "builtin": True,
                "is_default": bool(prior.get("is_default", False)),
                "created_at": None, "motion": False, "duration": None,
                "has_audio": False, "poster": None,
            }
        for aid, row in rows.items():
            # With S3 on the local file is only a cache, fetched when it is needed.
            if storage.enabled() or (config.UPLOAD_DIR / row["filename"]).exists():
                self._assets[aid] = row
            else:
                log.warning("library asset %s lost its file %s", aid, row["filename"])
        # Exactly one default per type: the built-in unless an operator chose another.
        for spec in TYPES.values():
            self._settle_default(spec.key)
        log.info("overlay library: %d asset(s) across %d type(s)",
                 len(self._assets), len(TYPES))

    def _settle_default(self, overlay_type: str) -> None:
        of_type = [a for a in self._assets.values() if a["overlay_type"] == overlay_type]
        chosen = [a for a in of_type if a["is_default"] and not a["builtin"]]
        keep = chosen[-1]["id"] if chosen else builtin_id(overlay_type)
        for a in of_type:
            a["is_default"] = a["id"] == keep

    def list(self, overlay_type: Optional[str] = None) -> list[dict]:
        out = [a for a in self._assets.values()
               if overlay_type is None or a["overlay_type"] == overlay_type]
        # Built-in first, then newest uploads first.
        return sorted(out, key=lambda a: (not a["builtin"], _neg_ts(a.get("created_at"))))

    def get(self, asset_id: str) -> Optional[dict]:
        return self._assets.get(asset_id)

    def default_for(self, overlay_type: str) -> Optional[dict]:
        return next((a for a in self._assets.values()
                     if a["overlay_type"] == overlay_type and a["is_default"]), None)

    def by_filename(self, filename: str) -> Optional[dict]:
        return next((a for a in self._assets.values() if a["filename"] == filename), None)

    def add(self, overlay_type: str, name: str, data: bytes) -> dict:
        spec = TYPES.get(overlay_type)
        if spec is None:
            raise LibraryError(f"unknown overlay type '{overlay_type}'")
        if not data:
            raise LibraryError("the file is empty")
        if len(data) > MAX_MOTION_BYTES:
            raise LibraryError(f"the file is larger than {MAX_MOTION_BYTES // (1024 * 1024)} MB")
        digest = _sha256(data)
        dup = next((a for a in self._assets.values()
                    if a["overlay_type"] == overlay_type and a["sha256"] == digest), None)
        if dup:
            raise LibraryError(f"this image is already in the library as “{dup['name']}”")
        from .store import new_id
        aid = new_id()
        motion = probe_motion(data)
        extra = {"motion": False, "duration": None, "has_audio": False, "poster": None}
        if motion is None:
            if len(data) > MAX_UPLOAD_BYTES:
                raise LibraryError(f"images can be at most {MAX_UPLOAD_BYTES // (1024 * 1024)} MB")
            filename = f"asset_{aid}.png"
            width, height = validate_and_store(spec, data, config.UPLOAD_DIR / filename)
        else:
            filename, width, height, extra = store_motion(spec, motion, aid)
        row = {
            "id": aid, "overlay_type": overlay_type,
            "name": (name or "").strip()[:200] or f"{spec.label} image",
            "filename": filename, "width": width, "height": height,
            "sha256": digest, "builtin": False, "is_default": False,
            "created_at": datetime.now(timezone.utc).isoformat(), **extra,
        }
        if storage.enabled():
            names = [n for n in (filename, extra.get("poster")) if n]
            try:
                for n in names:
                    storage.put_art(n)
            except storage.StorageError as exc:
                for n in names:
                    (config.UPLOAD_DIR / n).unlink(missing_ok=True)
                log.warning("%s", exc)
                raise LibraryError("the file could not be saved to S3, try again") from None
        with self._lock:
            self._assets[aid] = row
        db.upsert_asset(row)
        log.info("library: added %s %s (%dx%d) as %s", overlay_type, row["name"],
                 width, height, filename)
        return row

    def update(self, asset_id: str, name: Optional[str] = None,
               is_default: Optional[bool] = None) -> dict:
        a = self._assets.get(asset_id)
        if a is None:
            raise KeyError(asset_id)
        with self._lock:
            if name is not None and not a["builtin"]:
                a["name"] = name.strip()[:200] or a["name"]
            if is_default:
                for other in self._assets.values():
                    if other["overlay_type"] == a["overlay_type"]:
                        other["is_default"] = other["id"] == asset_id
            elif is_default is False and a["is_default"]:
                a["is_default"] = False
                self._settle_default(a["overlay_type"])
        for row in self._assets.values():
            if row["overlay_type"] == a["overlay_type"]:
                db.upsert_asset(row)
        return a

    def fetch_missing(self) -> None:
        """Bring the local art cache up to date from S3 (after a move to a new server)."""
        for a in list(self._assets.values()):
            for name in (a["filename"], a.get("poster")):
                if name and not storage.ensure_art(name):
                    log.warning("library asset %s: %s is not in S3", a["id"], name)

    def delete(self, asset_id: str) -> dict:
        a = self._assets.get(asset_id)
        if a is None:
            raise KeyError(asset_id)
        if a["builtin"]:
            raise LibraryError("the built-in image can't be deleted; upload another and "
                               "make it the default instead")
        with self._lock:
            self._assets.pop(asset_id, None)
            self._settle_default(a["overlay_type"])
        db.delete_asset(asset_id)
        for row in self._assets.values():
            if row["overlay_type"] == a["overlay_type"]:
                db.upsert_asset(row)
        (config.UPLOAD_DIR / a["filename"]).unlink(missing_ok=True)
        if a.get("poster"):
            (config.UPLOAD_DIR / a["poster"]).unlink(missing_ok=True)
        if storage.enabled():
            for n in (a["filename"], a.get("poster")):
                if n:
                    storage.submit(storage.delete_art, n)
        return a


def _neg_ts(value) -> float:
    try:
        return -datetime.fromisoformat(str(value)).timestamp()
    except (TypeError, ValueError):
        return 0.0


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# --- validation ----------------------------------------------------------------

def _run(cmd: list[str], data: Optional[bytes] = None, timeout: int = 30) -> tuple[int, bytes, str]:
    import subprocess
    proc = subprocess.run(cmd, input=data, capture_output=True, timeout=timeout)
    return proc.returncode, proc.stdout, proc.stderr.decode("utf-8", "replace")


def _probe_size(path: Path) -> tuple[int, int]:
    rc, out, _ = _run([config.FFPROBE, "-v", "error", "-select_streams", "v:0",
                       "-show_entries", "stream=width,height", "-of", "json", str(path)])
    try:
        st = json.loads(out)["streams"][0]
        return int(st["width"]), int(st["height"])
    except (KeyError, IndexError, ValueError):
        return 0, 0


def _probe(data: bytes) -> dict:
    rc, out, err = _run([config.FFPROBE, "-v", "error", "-select_streams", "v:0",
                         "-show_entries", "stream=codec_name,width,height,pix_fmt,nb_frames",
                         "-of", "json", "-i", "pipe:0"], data)
    try:
        return json.loads(out)["streams"][0]
    except (KeyError, IndexError, ValueError):
        raise LibraryError("that file is not an image the encoder can read "
                           "(use PNG, WebP or JPEG)") from None


def _alpha_mean(path: Path, crop: Optional[tuple]) -> float:
    """Mean alpha (0–255) of the image, or of ``crop=(w, h, x, y)`` inside it."""
    chain = "format=rgba,"
    if crop:
        w, h, x, y = crop
        chain += f"crop={w}:{h}:{x}:{y},"
    chain += "alphaextract,scale=32:18"
    rc, out, _ = _run([config.FFMPEG, "-v", "error", "-i", str(path), "-vf", chain,
                       "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "gray", "pipe:1"])
    if rc != 0 or not out:
        return 255.0
    return sum(out) / len(out)


def validate_and_store(spec: TypeSpec, data: bytes, dest: Path) -> tuple[int, int]:
    """Check an upload against its type and write it to ``dest`` as a clean PNG."""
    st = _probe(data)
    codec = st.get("codec_name")
    if codec not in ("png", "mjpeg", "webp", "bmp", "tiff"):
        raise LibraryError(f"unsupported image format '{codec}' (use PNG, WebP or JPEG)")
    if str(st.get("nb_frames", "1")) not in ("1", "N/A", ""):
        raise LibraryError("animated images are not supported for this overlay type")
    w, h = int(st.get("width", 0)), int(st.get("height", 0))
    if w < 32 or h < 32:
        raise LibraryError("the image is too small (at least 32×32)")
    if spec.full_frame:
        if abs(w / h - 16 / 9) > 0.02:
            raise LibraryError(f"{spec.label} art must be a 16:9 frame "
                               f"(1920×1080 recommended); this one is {w}×{h}")
        if w < 1280:
            raise LibraryError(f"{spec.label} art must be at least 1280×720 "
                               f"(1920×1080 recommended); this one is {w}×{h}")
    elif max(w, h) > 4096:
        raise LibraryError("the image is larger than 4096 px on a side")

    tmp = dest.with_suffix(".upload")
    tmp.write_bytes(data)
    try:
        # Re-encode: strips metadata and anything that is not pixels.
        rc, _, err = _run([config.FFMPEG, "-v", "error", "-y", "-i", str(tmp),
                           "-frames:v", "1", "-pix_fmt", "rgba", "-c:v", "png",
                           str(dest)])
        if rc != 0 or not dest.exists():
            raise LibraryError("the image could not be decoded") from None
        if spec.pocket_transparent:
            fw, fh, fx, fy = POCKETS[spec.key]
            # The pocket's inner 80 %, so a soft or bevelled edge does not count.
            cw, ch = int(w * fw * 0.8), int(h * fh * 0.8)
            cx, cy = int(w * fx + w * fw * 0.1), int(h * fy + h * fh * 0.1)
            if _alpha_mean(dest, (cw, ch, cx, cy)) > 40:
                dest.unlink(missing_ok=True)
                raise LibraryError(
                    f"{spec.label} art needs a transparent video area")
        if spec.key == "logo" and _alpha_mean(dest, None) > 250:
            log.info("logo upload has no transparency; it will show as a solid box")
    finally:
        tmp.unlink(missing_ok=True)
    return w, h


# --- motion art --------------------------------------------------------------------

def _probe_path(path: Path) -> dict:
    rc, out, _ = _run([config.FFPROBE, "-v", "error", "-show_entries",
                       "stream=codec_type,codec_name,width,height,pix_fmt,nb_frames,"
                       "avg_frame_rate:stream_tags=alpha_mode:format=duration",
                       "-of", "json", str(path)])
    try:
        return json.loads(out)
    except ValueError:
        return {}


def _count_duration(path: Path, v: dict) -> float:
    """Length of an animation whose container states none (APNG): frames / rate."""
    rc, out, _ = _run([config.FFPROBE, "-v", "error", "-select_streams", "v:0", "-count_frames",
                       "-show_entries", "stream=nb_read_frames,avg_frame_rate,r_frame_rate",
                       "-of", "json", str(path)], timeout=60)
    try:
        st = json.loads(out)["streams"][0]
        n = int(st.get("nb_read_frames") or 0)
        num, _, den = (st.get("avg_frame_rate") or st.get("r_frame_rate") or "0/1").partition("/")
        fps = float(num) / float(den or 1) if float(num) else 0.0
        if not fps:
            num, _, den = (st.get("r_frame_rate") or "0/1").partition("/")
            fps = float(num) / float(den or 1)
        return n / fps if n > 1 and fps > 0 else 0.0
    except (KeyError, IndexError, ValueError, ZeroDivisionError):
        return 0.0


def probe_motion(data: bytes) -> Optional[dict]:
    """None for a still image; otherwise what is needed to normalise the upload. The
    bytes go to a temporary file because MP4/MOV cannot be probed from a pipe."""
    import tempfile
    tmp = Path(tempfile.mkstemp(prefix="tvps-up-", dir=config.UPLOAD_DIR)[1])
    tmp.write_bytes(data)
    info = _probe_path(tmp)
    streams = info.get("streams") or []
    v = next((s for s in streams if s.get("codec_type") == "video"), None)
    if v is None:
        tmp.unlink(missing_ok=True)
        raise LibraryError("unsupported file: no picture in it (use PNG, GIF, APNG, WebM, MOV or MP4)")
    codec = v.get("codec_name")
    try:
        duration = float((info.get("format") or {}).get("duration") or 0)
    except ValueError:
        duration = 0.0
    if duration <= 0 and codec in ("apng", "gif", "png", "webp"):
        duration = _count_duration(tmp, v)
    frames = str(v.get("nb_frames", ""))
    still = codec in STILL_CODECS and (frames in ("", "1", "N/A") or duration < 0.2)
    if codec == "gif" and duration < 0.2:
        still = True
    if still:
        tmp.unlink(missing_ok=True)
        return None
    if codec not in MOTION_CODECS:
        tmp.unlink(missing_ok=True)
        raise LibraryError(f"unsupported format '{codec}' (use GIF, APNG, WebM, MOV or MP4)")
    if duration < 0.2:
        tmp.unlink(missing_ok=True)
        raise LibraryError("the clip is too short")
    if duration > MAX_MOTION_SECONDS + 0.5:
        tmp.unlink(missing_ok=True)
        raise LibraryError(f"clips can be at most {int(MAX_MOTION_SECONDS)} seconds (it loops)")
    pix = v.get("pix_fmt") or ""
    alpha = (pix.startswith(("yuva", "rgba", "argb", "bgra", "abgr", "ya", "gbrap"))
             or pix == "pal8"                       # GIF: palette with a transparent index
             or str((v.get("tags") or {}).get("alpha_mode", "")) == "1")   # VP8/VP9 alpha
    return {"path": tmp, "codec": codec, "width": int(v.get("width") or 0),
            "height": int(v.get("height") or 0), "duration": duration, "alpha": alpha,
            "audio": any(s.get("codec_type") == "audio" for s in streams)}


def store_motion(spec: TypeSpec, m: dict, aid: str) -> tuple:
    """Normalise motion art for the transcoder: at most 1920x1080 and 30 fps. With
    transparency it becomes lossless PNG frames in a MOV (decoded with its alpha by
    any ffmpeg); without, H.264 in an MP4 with a keyframe every second so any point
    in the loop can be reached quickly. Sound is kept (a PIP clip can play its own)."""
    src: Path = m["path"]
    try:
        w, h = m["width"], m["height"]
        if w < 32 or h < 32:
            raise LibraryError("the clip is too small (at least 32x32)")
        if spec.full_frame and abs(w / h - 16 / 9) > 0.02:
            raise LibraryError(f"{spec.label} art must be 16:9 (1920x1080 recommended); this is {w}x{h}")
        if spec.key == "qr":
            raise LibraryError("QR codes are made from a link; they can't be animated")
        dec = {"vp9": ["-c:v", "libvpx-vp9"], "vp8": ["-c:v", "libvpx"]}.get(m["codec"], [])
        vf = ("scale='min(1920,iw)':'min(1080,ih)':force_original_aspect_ratio=decrease:"
              "force_divisible_by=2,fps='min(30,source_fps)'")
        alpha = m["alpha"]
        ext = "mov" if alpha else "mp4"
        filename = f"asset_{aid}.{ext}"
        dest = config.UPLOAD_DIR / filename
        cmd = [config.FFMPEG, "-v", "error", "-y", *dec, "-i", str(src), "-t", f"{MAX_MOTION_SECONDS:g}",
               "-map", "0:v:0", "-vf", vf + (",format=rgba" if alpha else ",format=yuv420p")]
        if alpha:
            cmd += ["-c:v", "png"]
        else:
            cmd += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-g", "30",
                    "-keyint_min", "30", "-sc_threshold", "0"]
        if m["audio"]:
            cmd += ["-map", "0:a:0", "-c:a", "aac", "-b:a", "128k", "-ar", "48000", "-ac", "2"]
        cmd += ["-movflags", "+faststart", str(dest)]
        rc, _, err = _run(cmd, timeout=300)
        if rc != 0 or not dest.exists():
            dest.unlink(missing_ok=True)
            raise LibraryError("the clip could not be decoded: " + err[-200:])
        info = _probe_path(dest)
        v = next((s for s in info.get("streams") or [] if s.get("codec_type") == "video"), {})
        try:
            duration = round(float((info.get("format") or {}).get("duration") or m["duration"]), 3)
        except ValueError:
            duration = m["duration"]
        poster = f"asset_{aid}.poster.png"
        rc, _, _ = _run([config.FFMPEG, "-v", "error", "-y", "-i", str(dest), "-ss",
                         f"{min(1.0, duration / 2):.2f}", "-frames:v", "1", "-pix_fmt", "rgba",
                         str(config.UPLOAD_DIR / poster)])
        if rc != 0:
            poster = None
        if spec.pocket_transparent and poster:
            fw, fh, fx, fy = POCKETS[spec.key]
            W, H = int(v.get("width") or w), int(v.get("height") or h)
            cw, ch = int(W * fw * 0.8), int(H * fh * 0.8)
            cx, cy = int(W * fx + W * fw * 0.1), int(H * fy + H * fh * 0.1)
            if not alpha or _alpha_mean(config.UPLOAD_DIR / poster, (cw, ch, cx, cy)) > 40:
                dest.unlink(missing_ok=True)
                (config.UPLOAD_DIR / poster).unlink(missing_ok=True)
                raise LibraryError(f"{spec.label} art needs a transparent video area (WebM/MOV with alpha or APNG)")
        return filename, int(v.get("width") or w), int(v.get("height") or h), {
            "motion": True, "duration": duration, "has_audio": bool(m["audio"]), "poster": poster}
    finally:
        src.unlink(missing_ok=True)


# --- preview -------------------------------------------------------------------

async def render_preview(asset: dict, frame_source: Optional[str], width: int, height: int,
                         options: Optional[dict] = None) -> bytes:
    """A JPEG of ``asset`` composited onto a real frame, through the same filter graph
    the live transcode uses, so what the operator sees is what goes on air.
    ``frame_source`` is an origin segment URL; without one, a test pattern is used."""
    from .codecs import Layer, VideoParams, build_composite_filter
    vp = VideoParams(width=width, height=height, fps=25, has_audio=False)
    # Mid-event, fully squeezed in, no fades in play.
    layer = Layer(asset["overlay_type"], event_offset=5.0, duration=10.0,
                  options=options or {})
    graph = build_composite_filter(vp, [layer], seg_duration=1.0)
    if frame_source:
        src = ["-ss", "1", "-i", frame_source]
    else:
        src = ["-f", "lavfi", "-i", f"testsrc2=s={width}x{height}:r=25"]
    cmd = [config.FFMPEG, "-v", "error", "-y", *src,
           "-loop", "1", "-i", str(config.UPLOAD_DIR / (asset.get("poster") or asset["filename"])),
           "-filter_complex", graph + ";[outv]scale=960:-2[o]", "-map", "[o]",
           "-frames:v", "1", "-q:v", "4", "-f", "image2", "-c:v", "mjpeg", "pipe:1"]
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=30)
    except asyncio.TimeoutError:
        proc.kill()
        raise LibraryError("the preview took too long to render") from None
    if proc.returncode != 0 or not out:
        raise LibraryError("the preview could not be rendered: "
                           + err.decode("utf-8", "replace")[-300:])
    return out


library = Library()

# Re-exported so callers can tell graphic types from squeeze types.
__all__ = ["library", "TYPES", "LibraryError", "SQUEEZE_TYPES", "builtin_id",
           "render_preview"]
