"""ffmpeg overlay transcode for a single segment (squeeze-back and/or graphics).

Only the segments inside an overlay window pass through here; everything else is
served straight from the origin. The main video is squeezed into the overlay
"pocket" (animated by an eased factor) and the overlay/ad art is composited on
top. The encode matches the origin codec family (HEVC->libx265, H.264->libx264)
so the overlaid segment splices cleanly after an ``#EXT-X-DISCONTINUITY``.

Timestamps: each segment's PTS is reset to 0 and shifted by ``offset`` (its
position within the overlay event) for both video and audio, so segments inside
one event stay continuous while the easing ``t`` is event-global. Audio is
re-encoded (cheap AAC) to keep it aligned with the shifted video.
"""
from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Optional

from . import config
from .codecs import VideoParams, build_audio_filter, build_composite_filter
from .models import VariantInfo

log = logging.getLogger("overlay.transcode")

AUDIO_KBPS = 128


def variant_video_params(v: VariantInfo) -> VideoParams:
    return VideoParams(
        codec=(v.codecs.split(",")[0].strip().lower().startswith(("hvc1", "hev1"))
               and "hevc" or "h264"),
        profile=v.profile,
        level=v.level,
        width=v.width,
        height=v.height,
        fps=v.fps,
        pix_fmt=v.pix_fmt or "yuv420p",
        bitrate_kbps=v.bitrate_kbps,
        has_audio=v.has_audio,
    )


def _bitrate_cap(vp: VideoParams) -> list[str]:
    """Hold the video to what the variant declares (``bitrate_kbps`` is 90 % of the
    playlist's BANDWIDTH) less the audio. Quality-based encoding alone has no upper
    limit, and a segment larger than its variant promises stalls the player. Empty when
    the origin declares no bandwidth. (Quick Sync has no cap.)"""
    if not config.BITRATE_CAP or not vp.bitrate_kbps:
        return []
    kbps = max(150, vp.bitrate_kbps - (AUDIO_KBPS if vp.has_audio else 0))
    # Every segment starts with a full buffer, which it may spend on top of the rate:
    # half a second keeps a 6 s segment at or under the declared figure.
    return ["-maxrate", f"{kbps}k", "-bufsize", f"{kbps // 2}k"]


def _hw_video_encoder(vp: VideoParams) -> Optional[list[str]]:
    """Optional hardware encoder args (NVIDIA NVENC / Intel QSV), selected by
    OVERLAY_HWACCEL. Returns None for the default software path. These accept the
    CPU-filtered frames directly (no hwupload needed) and are tagged hvc1 for
    HEVC so the segment still splices cleanly. Low-latency presets keep each
    short segment self-contained (single IDR, no B-frames/lookahead)."""
    hw = config.HWACCEL
    q = str(config.ENCODER_CRF)
    pix = vp.pix_fmt or "yuv420p"
    if hw == "nvenc":
        if vp.codec == "hevc":
            return ["-c:v", "hevc_nvenc", "-tag:v", "hvc1", "-preset", "p1",
                    "-tune", "ll", "-rc", "vbr", "-cq", q, "-bf", "0",
                    "-g", "300", "-pix_fmt", pix, *_bitrate_cap(vp)]
        return ["-c:v", "h264_nvenc", "-preset", "p1", "-tune", "ll",
                "-rc", "vbr", "-cq", q, "-bf", "0", "-g", "300", "-pix_fmt", pix,
                *_bitrate_cap(vp)]
    if hw == "qsv":   # no cap: a max rate would switch it out of quality mode
        if vp.codec == "hevc":
            return ["-c:v", "hevc_qsv", "-tag:v", "hvc1", "-preset", "veryfast",
                    "-global_quality", q, "-bf", "0", "-look_ahead", "0"]
        return ["-c:v", "h264_qsv", "-preset", "veryfast",
                "-global_quality", q, "-bf", "0", "-look_ahead", "0"]
    return None


def _video_encoder(vp: VideoParams, use_hw: bool = True) -> list[str]:
    """Codec-matched encoder args, tuned for fast single-segment encodes. HEVC is
    tagged hvc1 to match origin. Each segment is a self-contained closed-GOP with
    an IDR at the start, no B-frames and no lookahead, so it encodes quickly and
    splices cleanly after an ``#EXT-X-DISCONTINUITY``. ``use_hw=False`` forces the
    software path (used to retry when a hardware encode fails)."""
    if use_hw:
        hw = _hw_video_encoder(vp)
        if hw is not None:
            return hw
    threads = str(config.ENCODER_THREADS)
    if vp.codec == "hevc":
        args = ["-c:v", "libx265", "-tag:v", "hvc1",
                "-preset", config.ENCODER_PRESET, "-crf", str(config.ENCODER_CRF),
                "-pix_fmt", vp.pix_fmt or "yuv420p"]
        # Fast, self-contained segments: closed GOP, no scenecut/open-GOP, no
        # B-frames, no lookahead; quiet the per-run x265 banner.
        x265p = ("no-open-gop=1:no-scenecut=1:bframes=0:rc-lookahead=0:"
                 "b-adapt=0:no-info=1:log-level=none")
        if config.ENCODER_THREADS:
            # Two frames at a time: sooner done when cores are free, for the same CPU.
            x265p += f":frame-threads={max(2, config.ENCODER_THREADS)}"
        args += ["-x265-params", x265p, *_bitrate_cap(vp)]
        return args
    args = ["-c:v", "libx264", "-preset", config.ENCODER_PRESET,
            "-tune", "zerolatency",
            "-crf", str(config.ENCODER_CRF), "-pix_fmt", vp.pix_fmt or "yuv420p",
            "-sc_threshold", "0", "-bf", "0",
            "-x264-params", "rc-lookahead=0:sync-lookahead=0:sliced-threads=0",
            "-threads", threads]
    if vp.profile:
        args += ["-profile:v", vp.profile]
    if vp.x264_level:
        args += ["-level", vp.x264_level]
    return args + _bitrate_cap(vp)


def _layer_inputs(images: list, layers: list, seg_duration: float, fast: bool = False) -> tuple:
    """ffmpeg inputs for each layer's art, and the pads its video (and sound) arrive on.

    A still image is looped (with ``fast``, the filter graph repeats it). Motion art loops too, entered where this segment falls in
    the loop. When the segment runs past the end of the loop, the clip is opened twice
    (the rest of this loop, then from the start, looping) and joined with concat:
    ffmpeg's own -stream_loop does not wrap correctly after an -ss seek."""
    inputs: list = []
    art: list = []
    aud: list = []
    pre: list = []
    k = 1
    for i, (image, ly) in enumerate(zip(images, layers)):
        if not getattr(ly, "motion", False):
            inputs += ["-i", image] if fast else ["-loop", "1", "-i", image]
            art.append(f"[{k}:v]")
            aud.append(None)
            k += 1
            continue
        pos = ly.media_start()
        dur = ly.media_duration or 0.0
        sound = ly.clip_audio()
        if dur and pos > 0 and pos + seg_duration > dur - 0.02:
            inputs += ["-ss", f"{pos:.4f}", "-i", image, "-stream_loop", "-1", "-i", image]
            if sound:
                pre.append(f"[{k}:v][{k}:a][{k + 1}:v][{k + 1}:a]concat=n=2:v=1:a=1[cv{i}][ca{i}]")
                aud.append(f"[ca{i}]")
            else:
                pre.append(f"[{k}:v][{k + 1}:v]concat=n=2:v=1:a=0[cv{i}]")
                aud.append(None)
            art.append(f"[cv{i}]")
            k += 2
        else:
            inputs += ["-stream_loop", "-1"] + (["-ss", f"{pos:.4f}"] if pos > 0 else []) + ["-i", image]
            art.append(f"[{k}:v]")
            aud.append(f"[{k}:a]" if sound else None)
            k += 1
    return inputs, art, aud, pre


def build_command(origin_url: str, images: list, vp: VideoParams, layers: list,
                  seg_duration: float, mux_offset: float,
                  out_path: Path, use_hw: bool = True,
                  fast: Optional[bool] = None) -> list[str]:
    """One ffmpeg run for one segment of one variant, compositing every layer
    that covers it (``images[i]`` is ``layers[i]``'s art). Each layer's own
    event_offset drives its easing/fade (may be negative); ``mux_offset`` (>=0)
    keeps consecutive segments of the same composition continuous in output PTS."""
    fast = config.FAST_GRAPH if fast is None else fast
    inputs, art, aud, pre = _layer_inputs(images, layers, seg_duration, fast)
    graphs = build_composite_filter(vp, layers, seg_duration,
                                    t_in=config.SQUEEZE_IN, t_out=config.SQUEEZE_OUT,
                                    art_inputs=art, fast=fast)
    if pre:
        graphs = ";".join(pre) + ";" + graphs
    maps = ["-map", "[outv]"]
    # Audio reset to 0-based to stay aligned with the 0-based video graph; both get
    # the same -output_ts_offset below for cross-segment continuity. A PIP clip may
    # bring its own sound (build_audio_filter).
    audio = build_audio_filter(layers, vp.has_audio, audio_inputs=aud)
    if audio:
        graphs += ";" + audio
        maps += ["-map", "[outa]"]
    cmd = [
        config.FFMPEG, "-y", "-hide_banner", "-loglevel", "error",
        *(["-rw_timeout", "15000000"] if "://" in origin_url else []),
        "-i", origin_url,
        *inputs,
        "-filter_complex", graphs,
        *maps,
        "-force_key_frames", "expr:eq(n,0)",  # IDR at segment start
        *_video_encoder(vp, use_hw=use_hw),
    ]
    if vp.fps:
        cmd += ["-r", f"{vp.fps:g}"]
    if audio:
        cmd += ["-c:a", "aac", "-b:a", f"{AUDIO_KBPS}k", "-ar", "48000"]
    # Shift output timestamps so segments inside one event are continuous.
    cmd += ["-output_ts_offset", f"{mux_offset:.4f}",
            "-muxdelay", "0", "-muxpreload", "0", "-f", "mpegts", str(out_path)]
    return cmd


async def _run_ffmpeg(cmd: list[str], tmp: Path, out_path: Path) -> tuple[bool, str]:
    log.debug("ffmpeg cmd: %s", " ".join(cmd))
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    _, stderr = await proc.communicate()
    if proc.returncode != 0 or not tmp.exists() or tmp.stat().st_size == 0:
        tmp.unlink(missing_ok=True)
        err = stderr.decode("utf-8", "replace")
        return False, err[-2000:]
    tmp.replace(out_path)
    return True, ""


async def transcode_segment(origin_url: str, images: list, vp: VideoParams,
                            layers: list, seg_duration: float, mux_offset: float,
                            out_path: Path, fast: Optional[bool] = None) -> tuple[bool, str]:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_path.with_suffix(".tmp.ts")
    use_hw = config.HWACCEL in ("nvenc", "qsv")
    cmd = build_command(origin_url, images, vp, layers, seg_duration, mux_offset, tmp,
                        use_hw=use_hw, fast=fast)
    ok, err = await _run_ffmpeg(cmd, tmp, out_path)
    if not ok and use_hw:
        # Hardware encode failed (missing/misconfigured GPU, unsupported params) —
        # retry this segment in software so overlays still appear.
        log.warning("HW encode (%s) failed for %s, retrying in software: %s",
                    config.HWACCEL, origin_url, err[-400:])
        cmd = build_command(origin_url, images, vp, layers, seg_duration, mux_offset,
                            tmp, use_hw=False, fast=fast)
        ok, err = await _run_ffmpeg(cmd, tmp, out_path)
    if not ok:
        log.warning("ffmpeg FAILED origin=%s\n  cmd: %s\n  stderr: %s",
                    origin_url, " ".join(cmd), err[-1500:])
    return ok, err
