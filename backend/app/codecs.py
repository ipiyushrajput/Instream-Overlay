"""Codec-string parsing and ffmpeg overlay-filter construction.

The whole point of transcoding *only* the overlay segments is that the result
must splice cleanly back into a stream we are otherwise passing through
untouched. That means the overlaid segment has to match the original variant's
codec, profile, level, pixel format, frame rate and resolution as closely as
possible. We derive those from the HLS master's `CODECS`, `RESOLUTION` and
`FRAME-RATE` attributes so no extra network probing is needed at ingest.
"""
from __future__ import annotations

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
OVERLAY_TYPES = {"lband", "top_band", "bottom_band", "pip"}

POCKETS = {
    # video squeezes to top-right; band art fills the freed left/bottom area.
    "lband":       (1460 / 1920, 780 / 1080, 460 / 1920, 0.0),
    # video pushed down; band art across the top.
    "top_band":    (1.0,         930 / 1080, 0.0,         150 / 1080),
    # video pushed up; band art across the bottom.
    "bottom_band": (1.0,         840 / 1080, 0.0,         0.0),
    # video shrinks into a PIP window; ad art fills the rest (behind).
    "pip":         (820 / 1920,  460 / 1080, 1010 / 1920, 310 / 1080),
}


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


def build_squeeze_filter(vp: VideoParams, overlay_type: str, event_offset: float,
                         duration: float, seg_duration: float,
                         t_in: float = 0.6, t_out: float = 0.6,
                         video_in: str = "[0:v]", art_in: str = "[1:v]",
                         out: str = "[outv]", p: str = "") -> str:
    """ffmpeg ``-filter_complex`` that squeezes the main video into the overlay
    pocket and composites the overlay/ad art, animated by the eased factor e(t).
    ``event_offset`` is this segment's start relative to the overlay window start
    (may be negative); ``seg_duration`` is this segment's own length, used to fade
    the art in/out in sync with the squeeze.

    Pads default to ``[0:v]`` video, ``[1:v]`` overlay image, ``[outv]`` output;
    ``build_composite_filter`` passes others (and a label prefix ``p``) to stack
    further layers on top.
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
    art = f"{art_in}scale={W}:{H}:flags=fast_bilinear,format=rgba{alpha}[{p}art]"

    if overlay_type == "pip":
        # Ad art behind, shrunken video on top. The art sits at a fixed 0:0, so it
        # needs no per-frame expression eval; only the moving video does.
        return (f"{v};{bg};{art};[{p}bg][{p}art]overlay=0:0:shortest=1[{p}base];"
                f"[{p}base][{p}v]overlay=x='{xexpr}':y='{yexpr}':eval=frame:shortest=1{out}")
    # Bands: video on black, band art on top (its transparent center reveals video).
    # The band art overlay is static at 0:0 (its time-varying alpha is baked into
    # [art] via fade), so it does not need eval=frame — only the pocket does.
    return (f"{v};{bg};[{p}bg][{p}v]overlay=x='{xexpr}':y='{yexpr}':eval=frame:shortest=1[{p}m];"
            f"{art};[{p}m][{p}art]overlay=0:0:shortest=1{out}")


# --- Graphic layers (drawn over the frame, no squeeze) ----------------------

# Squeeze layouts rescale the main video, so only one can apply at a time. Graphic
# layers sit on top of whatever is below them and can be stacked.
SQUEEZE_TYPES = {"lband", "top_band", "bottom_band", "pip"}
GRAPHIC_TYPES = {"logo"}

LOGO_CORNERS = ("top_right", "top_left", "bottom_right", "bottom_left")
# Title-safe margins as fractions of the frame (EBU R95 action-safe is ~3.5 %/5 %).
LOGO_MARGIN_X = 0.04
LOGO_MARGIN_Y = 0.05


def logo_geometry(vp: VideoParams, options: Optional[dict]) -> dict:
    """Where a logo lands: its height in pixels and the overlay x/y expressions.
    ``size`` is the logo height as a fraction of the frame height (default 8 %)."""
    o = options or {}
    W = vp.width or 1280
    H = vp.height or 720
    size = min(0.5, max(0.02, float(o.get("size", 0.08))))
    h = max(2, int(round(H * size / 2)) * 2)
    corner = o.get("corner", "top_right")
    if corner not in LOGO_CORNERS:
        corner = "top_right"
    mx = round(W * LOGO_MARGIN_X)
    my = round(H * LOGO_MARGIN_Y)
    x = f"main_w-overlay_w-{mx}" if corner.endswith("right") else str(mx)
    y = str(my) if corner.startswith("top") else f"main_h-overlay_h-{my}"
    return {"h": h, "x": x, "y": y, "corner": corner}


def build_logo_layer(vp: VideoParams, base_in: str, art_in: str, out: str,
                     event_offset: float, duration: float, seg_duration: float,
                     options: Optional[dict], p: str = "",
                     fade: float = 0.5) -> str:
    """A logo/bug: the frame stays full size and the image sits in a corner,
    fading in and out with the event. Much cheaper than a squeeze: no per-frame
    expression, only a static overlay with a baked alpha fade."""
    o = options or {}
    g = logo_geometry(vp, o)
    opacity = min(1.0, max(0.05, float(o.get("opacity", 1.0))))
    alpha = _art_alpha_chain(event_offset, duration, seg_duration, fade, fade)
    mix = f",colorchannelmixer=aa={opacity:.3f}" if opacity < 0.999 else ""
    art = f"{art_in}scale=-2:{g['h']}:flags=lanczos,format=rgba{mix}{alpha}[{p}logo]"
    return f"{art};{base_in}[{p}logo]overlay=x={g['x']}:y={g['y']}:shortest=1{out}"


@dataclass
class Layer:
    """One overlay's contribution to a segment: which type, where this segment
    sits inside the overlay's own window, and its type-specific options."""
    overlay_type: str
    event_offset: float
    duration: float
    options: dict = field(default_factory=dict)


def layer_order(overlay_type: str) -> int:
    """Squeeze layouts go first (they rebuild the frame), graphics on top."""
    return 0 if overlay_type in SQUEEZE_TYPES else 1


def build_composite_filter(vp: VideoParams, layers: list, seg_duration: float,
                           t_in: float = 0.6, t_out: float = 0.6) -> str:
    """Chain every layer covering a segment into one graph: input ``[0:v]`` is the
    origin video, input ``i+1`` is layer ``i``'s art; the result is ``[outv]``.

    A single layer produces exactly the graph its own builder does, so a segment
    with one overlay is encoded as before."""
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
        art_in = f"[{idx + 1}:v]"
        p = f"l{pos}" if len(ordered) > 1 else ""
        if ly.overlay_type in SQUEEZE_TYPES:
            parts.append(build_squeeze_filter(
                vp, ly.overlay_type, ly.event_offset, ly.duration, seg_duration,
                t_in, t_out, video_in=current, art_in=art_in, out=out, p=p))
        else:
            base = current
            if current == "[0:v]":
                # Graphics straight on the origin frame: reset PTS like a squeeze does.
                parts.append(f"[0:v]setpts=PTS-STARTPTS,setsar=1[{p}b0]")
                base = f"[{p}b0]"
            parts.append(build_logo_layer(
                vp, base, art_in, out, ly.event_offset, ly.duration, seg_duration,
                ly.options, p=p))
        current = out
    return ";".join(parts)
