"""Codec-string parsing and ffmpeg overlay-filter construction.

The whole point of transcoding *only* the overlay segments is that the result
must splice cleanly back into a stream we are otherwise passing through
untouched. That means the overlaid segment has to match the original variant's
codec, profile, level, pixel format, frame rate and resolution as closely as
possible. We derive those from the HLS master's `CODECS`, `RESOLUTION` and
`FRAME-RATE` attributes so no extra network probing is needed at ingest.
"""
from __future__ import annotations

import hashlib
from pathlib import Path

from dataclasses import dataclass, field
from typing import Optional

# AVC profile_idc -> libx264 profile name.
_AVC_PROFILE = {
    66: "baseline",
    77: "main",
    88: "extended",
    100: "high",
    110: "high10",
    122: "high422",
    244: "high444",
}


@dataclass
class VideoParams:
    """Everything we need to reproduce a variant's video encode."""
    codec: str = "h264"          # 'h264' | 'hevc'
    profile: Optional[str] = None  # e.g. "high"
    level: Optional[float] = None  # e.g. 3.1
    width: Optional[int] = None
    height: Optional[int] = None
    fps: Optional[float] = None
    pix_fmt: str = "yuv420p"
    bitrate_kbps: Optional[int] = None
    has_audio: bool = True        # audio stream present in the segments

    @property
    def x264_level(self) -> Optional[str]:
        # libx264 -level takes "3.1" style strings.
        return None if self.level is None else f"{self.level:g}"


def parse_codecs_attr(codecs: str) -> VideoParams:
    """Parse an HLS CODECS attribute, e.g. ``avc1.64101f,mp4a.40.2``.

    For ``avc1`` the 6 hex digits after the dot are
    AVCProfileIndication(2) + profile_compatibility(2) + AVCLevelIndication(2),
    so ``64101f`` -> profile_idc=0x64=100 (High), level_idc=0x1f=31 -> 3.1.
    """
    params = VideoParams(has_audio=False)
    for token in (codecs or "").split(","):
        token = token.strip().strip('"')
        if token.startswith("avc1") or token.startswith("avc3"):
            params.codec = "h264"
            parts = token.split(".")
            if len(parts) >= 2 and len(parts[1]) >= 6:
                hexcode = parts[1]
                try:
                    profile_idc = int(hexcode[0:2], 16)
                    level_idc = int(hexcode[4:6], 16)
                    params.profile = _AVC_PROFILE.get(profile_idc)
                    params.level = level_idc / 10.0
                except ValueError:
                    pass
        elif token.startswith("hvc1") or token.startswith("hev1"):
            params.codec = "hevc"
            # hvcC form: hvc1.<profile>.<compat>.L<level>.<constraints>
            parts = token.split(".")
            for p in parts:
                if p.startswith("L") and p[1:].isdigit():
                    params.level = int(p[1:]) / 30.0  # HEVC level = general_level_idc/30
        elif token.startswith(("mp4a", "ac-3", "ec-3", "opus", "aac")):
            params.has_audio = True
    return params


def video_params_from_variant(codecs: str, resolution: Optional[str],
                              frame_rate: Optional[str],
                              bandwidth: Optional[int]) -> VideoParams:
    p = parse_codecs_attr(codecs)
    if resolution and "x" in resolution:
        try:
            w, h = resolution.lower().split("x")
            p.width, p.height = int(w), int(h)
        except ValueError:
            pass
    if frame_rate:
        try:
            p.fps = float(frame_rate)
        except ValueError:
            pass
    if bandwidth:
        # Target ~90% of the advertised peak bandwidth for the video bitrate.
        p.bitrate_kbps = max(200, int(bandwidth * 0.9 / 1000))
    return p


# --- Overlay placement -----------------------------------------------------

# The four squeeze-back overlay types. Each defines the "pocket" the main video
# is squeezed into, as fractions of the full frame: (frac_w, frac_h, frac_x,
# frac_y), derived from the user's 1920x1080 spec and applied to any variant
# resolution. ``pip`` layers the ad/full image BEHIND the (shrunken) video.
OVERLAY_TYPES = {"lband", "rband", "top_band", "bottom_band", "pip", "double_box"}

POCKETS = {
    # video squeezes to top-right; band art fills the freed left/bottom area.
    "lband":       (1460 / 1920, 780 / 1080, 460 / 1920, 0.0),
    # video pushed down; band art across the top.
    "top_band":    (1.0,         930 / 1080, 0.0,         150 / 1080),
    # video pushed up; band art across the bottom.
    "bottom_band": (1.0,         840 / 1080, 0.0,         0.0),
    # video shrinks into a PIP window; ad art fills the rest (behind).
    "pip":         (820 / 1920,  460 / 1080, 1010 / 1920, 310 / 1080),
    # right-hand L: video squeezes to the top-left; art fills the right and bottom.
    "rband":       (1460 / 1920, 780 / 1080, 0.0,         0.0),
    # double box: video in a large box on the left, the ad box beside it (art behind).
    "double_box":  (1180 / 1920, 664 / 1080, 60 / 1920,   208 / 1080),
}

# Layouts whose art sits BEHIND the shrunken video (it fills the whole frame);
# the others put the art on top, with the video showing through a transparent pocket.
ART_BEHIND = {"pip", "double_box"}


def _smoothstep_expr(duration: float, event_offset: float,
                     t_in: float, t_out: float) -> str:
    """Eased squeeze factor e(g) in [0,1]: ramps 0->1 over event-global time
    [0,t_in], holds, then 1->0 over [duration-t_out, duration].

    ``g = t + event_offset`` is event-global time, where ``t`` is the
    segment-local frame time and ``event_offset = (segment_start_pdt -
    overlay_start_pdt)`` — which can be **negative** for the first covered
    segment (it began slightly before the overlay window). Because clip() floors
    at 0, a negative g simply yields e=0 until the true overlay start is reached
    inside that segment, so the squeeze-in lands exactly at ``start_pdt`` and the
    squeeze-out lands exactly at ``end_pdt`` regardless of segment alignment."""
    d_off = max(0.0, duration - t_out)
    g = f"(t+{event_offset:.4f})"
    s = (f"(clip({g}/{t_in:.3f},0,1)*"
         f"(1-clip(({g}-{d_off:.3f})/{t_out:.3f},0,1)))")
    return f"({s}*{s}*(3-2*{s}))"  # smoothstep


def _art_alpha_chain(event_offset: float, duration: float, seg_duration: float,
                     t_in: float, t_out: float) -> str:
    """Per-segment ``fade`` alpha ops that make the overlay art appear/disappear
    in lock-step with the squeeze factor E, so the band graphic is gone the
    instant the video returns to full frame (fixes art lingering after the
    squeeze-back). Fades are cheap; E's per-pixel gate would be far slower.

    Event-global ramp regions are [0,t_in] (in) and [duration-t_out,duration]
    (out); translated to this segment's local time via ``g = event_offset + τ``.
    Only the ramp that actually intersects this segment is applied; hold-only
    (middle) segments get full opacity, matching E holding at 1."""
    ops = []
    seg_end_g = event_offset + max(0.0, seg_duration)
    # Ramp-in [0, t_in] intersects [event_offset, seg_end_g]?
    if event_offset < t_in and seg_end_g > 0:
        st = max(0.0, -event_offset)  # local time where g crosses 0
        ops.append(f"fade=t=in:st={st:.4f}:d={t_in:.3f}:alpha=1")
    # Ramp-out [duration-t_out, duration] intersects this segment?
    out_start_g = duration - t_out
    if seg_end_g > out_start_g and event_offset < duration:
        st = max(0.0, out_start_g - event_offset)
        ops.append(f"fade=t=out:st={st:.4f}:d={t_out:.3f}:alpha=1")
    return ("," + ",".join(ops)) if ops else ""


def _repeat(fps: float) -> str:
    """Repeat the one frame for ever at ``fps``. The timebase is exactly one frame: with a
    finer one, rounding can place a repeat just before the video frame it goes with, and
    the previous video frame is shown twice."""
    return f"loop=loop=-1:size=1:start=0,settb=1/{fps:g},setpts=N"


def _art_chain(art_in: str, scale: str, fps: Optional[float], once: bool,
               alpha: str = "", mix: str = "") -> str:
    """The art, scaled and ready to composite. ``once`` is for a still image opened as a
    single frame: it is scaled and converted to the overlay filter's own pixel format one
    time and that frame is repeated, instead of all of it being redone for every frame of
    video. The fade comes after the repeat, since it changes with time."""
    if not once:
        return f"{art_in}scale={scale},format=rgba{mix}{alpha}"
    return (f"{art_in}scale={scale},format=rgba{mix},format=yuva420p,"
            f"{_repeat(fps or 30)}{alpha}")


def _holding(event_offset: float, duration: float, seg_duration: float,
             t_in: float, t_out: float) -> bool:
    """Whether a segment lies wholly between the overlay's ease-in and ease-out, where
    nothing moves. The margin covers a segment slightly longer than declared."""
    return (seg_duration > 0 and event_offset >= t_in
            and event_offset + seg_duration + 0.1 <= duration - t_out)


def build_squeeze_filter(vp: VideoParams, overlay_type: str, event_offset: float,
                         duration: float, seg_duration: float,
                         t_in: float = 0.6, t_out: float = 0.6,
                         video_in: str = "[0:v]", art_in: str = "[1:v]",
                         out: str = "[outv]", p: str = "",
                         fast: bool = False, once: bool = False) -> str:
    """ffmpeg ``-filter_complex`` that squeezes the main video into the overlay
    pocket and composites the overlay/ad art, animated by the eased factor e(t).
    ``event_offset`` is this segment's start relative to the overlay window start
    (may be negative); ``seg_duration`` is this segment's own length, used to fade
    the art in/out in sync with the squeeze.

    Pads default to ``[0:v]`` video, ``[1:v]`` overlay image, ``[outv]`` output;
    ``build_composite_filter`` passes others (and a label prefix ``p``) to stack
    further layers on top.

    ``fast`` draws the middle of an overlay, where nothing moves, with fixed positions
    instead of evaluating the squeeze for every frame; the picture is the same.
    """
    W = vp.width or 1280
    H = vp.height or 720
    fw, fh, fx, fy = POCKETS.get(overlay_type, POCKETS["lband"])
    Wt = max(2, round(W * fw))
    Ht = max(2, round(H * fh))
    Xt = round(W * fx)
    Yt = round(H * fy)
    E = _smoothstep_expr(duration, event_offset, t_in, t_out)
    alpha = _art_alpha_chain(event_offset, duration, seg_duration, t_in, t_out)

    # Keep the segment 0-based and aligned with the bg/art (no compositing gap);
    # cross-segment continuity is handled by -output_ts_offset at mux time.
    pts = "setpts=PTS-STARTPTS"
    wexpr = f"floor(({W}-({E})*({W}-{Wt}))/2)*2"
    hexpr = f"floor(({H}-({E})*({H}-{Ht}))/2)*2"
    xexpr = f"({E})*{Xt}"
    yexpr = f"({E})*{Yt}"
    fps = vp.fps or 30

    # fast_bilinear is markedly cheaper than the default scaler and imperceptible
    # for the moving squeeze; only the animated pocket scale needs per-frame eval.
    v = (f"{video_in}{pts},scale=w='{wexpr}':h='{hexpr}':eval=frame:flags=fast_bilinear,"
         f"setsar=1[{p}v]")
    bg = f"color=c=black:s={W}x{H}:r={fps:g}[{p}bg]"
    # Art faded in/out with the squeeze so it never lingers over full-frame video.
    art = _art_chain(art_in, f"{W}:{H}:flags=fast_bilinear", fps, once, alpha) + f"[{p}art]"

    if fast and _holding(event_offset, duration, seg_duration, t_in, t_out):
        return _hold_filter(vp, overlay_type, (W, H, (Wt // 2) * 2, (Ht // 2) * 2, Xt, Yt),
                            video_in, art, out, p, once)

    if overlay_type in ART_BEHIND:
        # Ad art behind, shrunken video on top. The art sits at a fixed 0:0, so it
        # needs no per-frame expression eval; only the moving video does.
        return (f"{v};{bg};{art};[{p}bg][{p}art]overlay=0:0:shortest=1[{p}base];"
                f"[{p}base][{p}v]overlay=x='{xexpr}':y='{yexpr}':eval=frame:shortest=1{out}")
    # Bands: video on black, band art on top (its transparent center reveals video).
    # The band art overlay is static at 0:0 (its time-varying alpha is baked into
    # [art] via fade), so it does not need eval=frame — only the pocket does.
    return (f"{v};{bg};[{p}bg][{p}v]overlay=x='{xexpr}':y='{yexpr}':eval=frame:shortest=1[{p}m];"
            f"{art};[{p}m][{p}art]overlay=0:0:shortest=1{out}")


def _hold_filter(vp: VideoParams, overlay_type: str, geometry: tuple, video_in: str,
                 art: str, out: str, p: str, once: bool) -> str:
    """The squeeze layout at rest: same sizes and positions as the animated graph has
    once the squeeze is complete."""
    W, H, w, h, x, y = geometry
    fps = vp.fps or 30
    # The animated graph runs at the background's frame rate; keep to it when the
    # variant declares none (otherwise the encoder's -r does).
    rate = "" if vp.fps else f"fps={fps:g},"
    v = f"{video_in}setpts=PTS-STARTPTS,{rate}scale={w}:{h}:flags=fast_bilinear,setsar=1"
    one = f"color=c=black:s={W}x{H}:r={fps:g},trim=end_frame=1"
    repeat = _repeat(fps)
    if overlay_type in ART_BEHIND:
        if once:   # the art on black never changes either: composite it one time
            behind = (f"{art};{one}[{p}bg];[{p}bg][{p}art]overlay=0:0:shortest=1,"
                      f"trim=end_frame=1,{repeat}[{p}base]")
        else:
            behind = (f"{art};color=c=black:s={W}x{H}:r={fps:g}[{p}bg];"
                      f"[{p}bg][{p}art]overlay=0:0:shortest=1[{p}base]")
        return f"{v}[{p}v];{behind};[{p}base][{p}v]overlay={x}:{y}:shortest=1{out}"
    if x % 2 or y % 2:
        # pad rounds to even positions; the animated graph's overlay does not.
        m = f"{v}[{p}v];{one},{repeat}[{p}bg];[{p}bg][{p}v]overlay={x}:{y}:shortest=1[{p}m]"
    else:
        m = f"{v},pad={W}:{H}:{x}:{y}:black[{p}m]"
    return f"{m};{art};[{p}m][{p}art]overlay=0:0:shortest=1{out}"


# --- Graphic layers (drawn over the frame, no squeeze) ----------------------

# Squeeze layouts rescale the main video, so only one can apply at a time. Graphic
# layers sit on top of whatever is below them and can be stacked.
SQUEEZE_TYPES = {"lband", "rband", "top_band", "bottom_band", "pip", "double_box"}
GRAPHIC_TYPES = {"logo", "qr", "lower_third", "ticker", "clock"}
ANIMATIONS = ("fade", "slide", "none")

LOGO_CORNERS = ("top_right", "top_left", "bottom_right", "bottom_left")
# Title-safe margins as fractions of the frame (EBU R95 action-safe is ~3.5 %/5 %).
LOGO_MARGIN_X = 0.04
LOGO_MARGIN_Y = 0.05


def logo_geometry(vp: VideoParams, options: Optional[dict], default_size: float = 0.08,
                  default_corner: str = "top_right") -> dict:
    """Where a logo lands: its height in pixels and the overlay x/y expressions.
    ``size`` is the logo height as a fraction of the frame height (default 8 %)."""
    o = options or {}
    W = vp.width or 1280
    H = vp.height or 720
    size = min(0.5, max(0.02, float(o.get("size", default_size))))
    h = max(2, int(round(H * size / 2)) * 2)
    corner = o.get("corner", default_corner)
    if corner not in LOGO_CORNERS:
        corner = default_corner
    mx = round(W * LOGO_MARGIN_X)
    my = round(H * LOGO_MARGIN_Y)
    x = f"main_w-overlay_w-{mx}" if corner.endswith("right") else str(mx)
    y = str(my) if corner.startswith("top") else f"main_h-overlay_h-{my}"
    return {"h": h, "x": x, "y": y, "corner": corner}


def build_logo_layer(vp: VideoParams, base_in: str, art_in: str, out: str,
                     event_offset: float, duration: float, seg_duration: float,
                     options: Optional[dict], p: str = "",
                     fade: float = 0.5, fast: bool = False, once: bool = False) -> str:
    """A logo/bug: the frame stays full size and the image sits in a corner,
    fading in and out with the event. Much cheaper than a squeeze: no per-frame
    expression, only a static overlay with a baked alpha fade."""
    o = options or {}
    g = logo_geometry(vp, o, *_CORNER_DEFAULTS.get(o.get("_type", "logo"), (0.08, "top_right")))
    opacity = min(1.0, max(0.05, float(o.get("opacity", 1.0))))
    anim = o.get("animation", "fade")
    alpha = _art_alpha_chain(event_offset, duration, seg_duration, fade, fade) if anim == "fade" else ""
    mix = f",colorchannelmixer=aa={opacity:.3f}" if opacity < 0.999 else ""
    art = _art_chain(art_in, f"-2:{g['h']}:flags=lanczos", vp.fps, once, alpha, mix) + f"[{p}logo]"
    if anim == "slide" and not (fast and _holding(event_offset, duration, seg_duration, fade, fade)):
        # Slides in from (and back out to) the nearest side edge.
        E = _smoothstep_expr(duration, event_offset, fade, fade)
        mx = round((vp.width or 1280) * LOGO_MARGIN_X)
        x = (f"'{g['x']}+(1-{E})*(overlay_w+{mx})'" if g["corner"].endswith("right")
             else f"'{g['x']}-(1-{E})*(overlay_w+{mx})'")
        return f"{art};{base_in}[{p}logo]overlay=x={x}:y={g['y']}:eval=frame:shortest=1{out}"
    if anim == "none":
        # A hard cut: visible exactly inside the window.
        enable = _window_enable(event_offset, duration)
        return f"{art};{base_in}[{p}logo]overlay=x={g['x']}:y={g['y']}:enable='{enable}':shortest=1{out}"
    return f"{art};{base_in}[{p}logo]overlay=x={g['x']}:y={g['y']}:shortest=1{out}"


# Corner graphics: (default size as a fraction of frame height, default corner).
_CORNER_DEFAULTS = {"logo": (0.08, "top_right"), "qr": (0.24, "bottom_right")}


def _window_enable(event_offset: float, duration: float) -> str:
    g = f"(t+{event_offset:.4f})"
    return f"between({g},0,{duration:.4f})"


# --- Text graphics (drawtext) ------------------------------------------------

FONT_DIR = Path(__file__).resolve().parent / "art" / "fonts"
FONT_BOLD = FONT_DIR / "Poppins-700.ttf"
FONT_MEDIUM = FONT_DIR / "Poppins-500.ttf"
TEXT_DIR: Optional[Path] = None   # set by config at start-up; a temp dir otherwise


def _fpath(path) -> str:
    """A file path as a filter option value: forward slashes, colons escaped, quoted."""
    return "'" + str(path).replace("\\", "/").replace(":", "\\:").replace("'", "") + "'"


def text_file(text: str) -> Path:
    """Write operator text to a content-addressed file for drawtext's ``textfile``.
    Reading text from a file avoids every level of filtergraph escaping, so quotes,
    colons, commas and percent signs in a headline are drawn as typed."""
    global TEXT_DIR
    if TEXT_DIR is None:
        import tempfile
        TEXT_DIR = Path(tempfile.gettempdir()) / "tvps-text"
    TEXT_DIR.mkdir(parents=True, exist_ok=True)
    clean = "".join(ch for ch in str(text) if ch == " " or ch.isprintable())[:400]
    f = TEXT_DIR / (hashlib.sha1(clean.encode("utf-8")).hexdigest()[:20] + ".txt")
    if not f.exists():
        f.write_text(clean, encoding="utf-8")
    return f


def _drawtext(textfile: Path, font: Path, size: int, color: str, x: str, y: str,
              alpha: str = "1", expansion: str = "none", extra: str = "") -> str:
    return (f"drawtext=fontfile={_fpath(font)}:textfile={_fpath(textfile)}:expansion={expansion}"
            f":fontsize={size}:fontcolor={color}:x={x}:y={y}:alpha='{alpha}'{extra}")


def _text_alpha(event_offset: float, duration: float, anim: str, fade: float) -> str:
    if anim == "none":
        return f"if({_window_enable(event_offset, duration)},1,0)"
    return _smoothstep_expr(duration, event_offset, fade, fade)


def build_lower_third_layer(vp: VideoParams, base_in: str, art_in: str, out: str,
                            event_offset: float, duration: float, seg_duration: float,
                            options: Optional[dict], p: str = "", fade: float = 0.5,
                            once: bool = False) -> str:
    """A name strap / headline: the plate image at the bottom left with a title and
    an optional second line drawn on it. Slides in from the left by default."""
    o = options or {}
    W, H = vp.width or 1280, vp.height or 720
    pw = int(round(W * min(0.8, max(0.25, float(o.get("width", 0.46)))) / 2)) * 2
    ph = int(round(pw / 4 / 2)) * 2          # plates are 4:1
    x0, y0 = round(W * 0.05), H - round(H * 0.09) - ph
    anim = o.get("animation", "slide")
    E = _smoothstep_expr(duration, event_offset, fade, fade)
    shift = f"(1-{E})*{x0 + pw}" if anim == "slide" else "0"
    alpha = _art_alpha_chain(event_offset, duration, seg_duration, fade, fade) if anim == "fade" else ""
    a = _text_alpha(event_offset, duration, anim, fade)
    pad = round(ph * 0.16) + round(ph * 0.06)          # accent bar + gap
    title = str(o.get("title") or "Your headline here")
    sub = str(o.get("subtitle") or "")
    # Fit the text to the plate: drawtext cannot shrink to fit, so size it from the
    # character count (Poppins averages ~0.6 em per character, bold a little more).
    room = pw - pad - round(ph * 0.25)
    ts = min(round(ph * (0.30 if sub else 0.36)), int(room / (0.68 * max(1, len(title)))))
    ss = min(round(ph * 0.20), int(room / (0.60 * max(1, len(sub) or 1))))
    ts, ss = max(10, ts), max(8, ss)
    ty = y0 + round(ph * (0.17 if sub else 0.30))
    parts = [_art_chain(art_in, f"{pw}:{ph}:flags=lanczos", vp.fps, once, alpha) + f"[{p}lt]"]
    if anim == "none":
        ov = f"overlay=x={x0}:y={y0}:enable='{_window_enable(event_offset, duration)}':shortest=1"
    else:
        ov = f"overlay=x='{x0}-{shift}':y={y0}:eval=frame:shortest=1"
    txt = [_drawtext(text_file(title), FONT_BOLD, ts, "white", f"'{x0 + pad}-{shift}'", str(ty), a)]
    if sub:
        txt.append(_drawtext(text_file(sub), FONT_MEDIUM, ss, "0xDDE2F7", f"'{x0 + pad}-{shift}'",
                             str(y0 + round(ph * 0.60)), a))
    parts.append(f"{base_in}[{p}lt]{ov},{','.join(txt)}{out}")
    return ";".join(parts)


def build_ticker_layer(vp: VideoParams, base_in: str, art_in: str, out: str,
                       event_offset: float, duration: float, seg_duration: float,
                       options: Optional[dict], p: str = "", fade: float = 0.5,
                       once: bool = False) -> str:
    """A crawl: a full-width bar at the bottom with text scrolling right to left.
    The position is a function of time since the overlay started, so it continues
    seamlessly from one segment to the next."""
    o = options or {}
    W, H = vp.width or 1280, vp.height or 720
    bh = int(round(H * 0.075 / 2)) * 2
    by = H - bh
    speed = max(20.0, min(600.0, float(o.get("speed", 140)))) * H / 1080   # px/s
    text = str(o.get("text") or "Breaking: add your ticker text in the overlay options")
    sep = "      •      "
    tf = text_file(sep.join([text] * 3) + sep)
    g = f"(t+{event_offset:.4f})"
    alpha = _art_alpha_chain(event_offset, duration, seg_duration, fade, fade)
    a = _smoothstep_expr(duration, event_offset, fade, fade)
    ts = round(bh * 0.46)
    return (_art_chain(art_in, f"{W}:{bh}:flags=lanczos", vp.fps, once, alpha) + f"[{p}tk];"
            f"{base_in}[{p}tk]overlay=x=0:y={by}:shortest=1,"
            + _drawtext(tf, FONT_MEDIUM, ts, "white", f"'{W}-mod({g}*{speed:.2f},{W}+tw)'",
                        f"'{by}+({bh}-th)/2'", a)
            + out)


def build_clock_layer(vp: VideoParams, base_in: str, art_in: str, out: str,
                      event_offset: float, duration: float, seg_duration: float,
                      options: Optional[dict], seg_epoch: Optional[float], p: str = "",
                      fade: float = 0.5, once: bool = False) -> str:
    """A clock (stream time, in the operator's time zone) or a countdown to a
    target time, on a small plate in a corner. Both are computed per frame from the
    segment's PROGRAM-DATE-TIME, so they are exact to the stream, not the server."""
    o = options or {}
    W, H = vp.width or 1280, vp.height or 720
    bh = int(round(H * min(0.2, max(0.04, float(o.get("size", 0.075)))) / 2)) * 2
    bw = int(round(bh * 3.0 / 2)) * 2
    corner = o.get("corner", "top_left") if o.get("corner") in LOGO_CORNERS else "top_left"
    mx, my = round(W * LOGO_MARGIN_X), round(H * LOGO_MARGIN_Y)
    x0 = W - bw - mx if corner.endswith("right") else mx
    y0 = my if corner.startswith("top") else H - bh - my
    epoch = float(seg_epoch or 0.0)
    if o.get("mode") == "countdown":
        target = float(o.get("target_epoch") or 0.0)
        r = f"({target - epoch:.3f}-t)"
        spec = (f"%{{eif:max(0,floor({r}/60)):d:2}}:%{{eif:max(0,mod(floor({r}),60)):d:2}}")
    else:
        off = float(o.get("tz_offset_minutes") or 0.0) * 60.0
        spec = f"%{{pts:gmtime:{epoch + off:.3f}:%H\\:%M}}"
    tf = text_file(spec)
    alpha = _art_alpha_chain(event_offset, duration, seg_duration, fade, fade)
    a = _smoothstep_expr(duration, event_offset, fade, fade)
    return (_art_chain(art_in, f"{bw}:{bh}:flags=lanczos", vp.fps, once, alpha) + f"[{p}ck];"
            f"{base_in}[{p}ck]overlay=x={x0}:y={y0}:shortest=1,"
            + _drawtext(tf, FONT_BOLD, round(bh * 0.56), "white",
                        f"'{x0}+({bw}-tw)/2'", f"'{y0}+({bh}-th)/2'", a, expansion="normal")
            + out)


@dataclass
class Layer:
    """One overlay's contribution to a segment: which type, where this segment
    sits inside the overlay's own window, and its type-specific options."""
    overlay_type: str
    event_offset: float
    duration: float
    options: dict = field(default_factory=dict)
    seg_epoch: Optional[float] = None    # segment start (PDT) as a Unix time; clocks
    # Motion art (animated image or video clip) loops; media_duration is one loop.
    motion: bool = False
    media_duration: Optional[float] = None
    has_audio: bool = False

    def media_start(self) -> float:
        """Where in the loop this segment's art input starts. Positions follow the
        overlay's own clock, so the clip plays on seamlessly from segment to segment."""
        if not self.motion or not self.media_duration or self.event_offset <= 0:
            return 0.0
        return self.event_offset % self.media_duration

    def clip_audio(self) -> bool:
        return (self.motion and self.has_audio and self.overlay_type in ART_BEHIND
                and (self.options or {}).get("audio") == "clip")


def layer_order(overlay_type: str) -> int:
    """Squeeze layouts go first (they rebuild the frame), graphics on top."""
    return 0 if overlay_type in SQUEEZE_TYPES else 1


def build_composite_filter(vp: VideoParams, layers: list, seg_duration: float,
                           t_in: float = 0.6, t_out: float = 0.6,
                           art_inputs: Optional[list] = None, fast: bool = False) -> str:
    """Chain every layer covering a segment into one graph: input ``[0:v]`` is the
    origin video, input ``i+1`` is layer ``i``'s art; the result is ``[outv]``.

    A single layer produces exactly the graph its own builder does, so a segment
    with one overlay is encoded as before.

    ``fast`` gives the same picture for much less CPU. It expects each still image to be
    opened as one frame (no ``-loop 1``)."""
    if not layers:
        raise ValueError("a composite needs at least one layer")
    ordered = sorted(enumerate(layers), key=lambda il: (layer_order(il[1].overlay_type), il[0]))
    if sum(1 for _, ly in ordered if ly.overlay_type in SQUEEZE_TYPES) > 1:
        raise ValueError("only one squeeze layout can apply to a segment")
    parts = []
    current = "[0:v]"
    for pos, (idx, ly) in enumerate(ordered):
        last = pos == len(ordered) - 1
        out = "[outv]" if last else f"[c{pos}]"
        art_in = art_inputs[idx] if art_inputs else f"[{idx + 1}:v]"
        if ly.motion:
            # Motion art: 0-based, at the output frame rate, and (for the segment the
            # overlay starts in) held back until the overlay's start.
            delay = max(0.0, -ly.event_offset)
            shift = f"+{delay:.4f}/TB" if delay else ""
            parts.append(f"{art_in}setpts=PTS-STARTPTS{shift},fps={vp.fps or 30:g}[mv{pos}]")
            art_in = f"[mv{pos}]"
        p = f"l{pos}" if len(ordered) > 1 else ""
        if ly.overlay_type in SQUEEZE_TYPES:
            parts.append(build_squeeze_filter(
                vp, ly.overlay_type, ly.event_offset, ly.duration, seg_duration,
                t_in, t_out, video_in=current, art_in=art_in, out=out, p=p,
                fast=fast, once=fast and not ly.motion))
        else:
            base = current
            if current == "[0:v]":
                # Graphics straight on the origin frame: reset PTS like a squeeze does.
                parts.append(f"[0:v]setpts=PTS-STARTPTS,setsar=1[{p}b0]")
                base = f"[{p}b0]"
            parts.append(_graphic(vp, ly, base, art_in, out, seg_duration, p, fast))
        current = out
    return ";".join(parts)


def _graphic(vp: VideoParams, ly: "Layer", base: str, art_in: str, out: str,
             seg_duration: float, p: str, fast: bool = False) -> str:
    once = fast and not ly.motion
    args = (vp, base, art_in, out, ly.event_offset, ly.duration, seg_duration)
    if ly.overlay_type == "lower_third":
        return build_lower_third_layer(*args, ly.options, p=p, once=once)
    if ly.overlay_type == "ticker":
        return build_ticker_layer(*args, ly.options, p=p, once=once)
    if ly.overlay_type == "clock":
        return build_clock_layer(*args, ly.options, ly.seg_epoch, p=p, once=once)
    # logo and qr are both corner images
    return build_logo_layer(*args, {**(ly.options or {}), "_type": ly.overlay_type}, p=p,
                            fast=fast, once=once)


def build_audio_filter(layers: list, has_program_audio: bool, fade: float = 0.3,
                       audio_inputs: Optional[list] = None) -> Optional[str]:
    """Audio graph ending in ``[outa]``. Normally the programme's sound, reset to 0.
    When a PIP / double-box clip plays its own sound, it replaces the programme's for
    the overlay's window, with short crossfades at either end."""
    clip = next(((i, ly) for i, ly in enumerate(layers) if ly.clip_audio()), None)
    if not has_program_audio and clip is None:
        return None
    prog = "[0:a]asetpts=PTS-STARTPTS,aresample=async=1" if has_program_audio else None
    if clip is None:
        return f"{prog}[outa]"
    i, ly = clip
    g = f"(t+{ly.event_offset:.4f})"
    gain = f"clip({g}/{fade},0,1)*clip(({ly.duration:.4f}-{g})/{fade},0,1)"
    delay_ms = int(round(max(0.0, -ly.event_offset) * 1000))
    a_in = audio_inputs[i] if audio_inputs else f"[{i + 1}:a]"
    c = (f"{a_in}asetpts=PTS-STARTPTS,aresample=48000,aformat=channel_layouts=stereo"
         + (f",adelay={delay_ms}:all=1" if delay_ms else "")
         + f",volume='{gain}':eval=frame")
    if prog is None:
        return f"{c}[outa]"
    return (f"{prog},aformat=channel_layouts=stereo,volume='1-{gain}':eval=frame[pa];"
            f"{c}[ca];[pa][ca]amix=inputs=2:duration=first:normalize=0[outa]")
