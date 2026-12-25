"""The cheap filter graph has to draw the same picture as the original one: every overlay
type is composited both ways, with no lossy encoder in between, and compared."""
import re
import subprocess
from pathlib import Path

import pytest

from app import config
from app.codecs import Layer, VideoParams
from app.library import ART_DIR, TYPES
from app.transcode import build_command

SEG = 1.0
# (event offset, overlay duration): the overlay eases in, holds, eases out.
EASE_IN, HOLD, EASE_OUT = (-0.3, 20.0), (8.0, 20.0), (19.1, 20.0)


@pytest.fixture(scope="module")
def clips(tmp_path_factory):
    d = tmp_path_factory.mktemp("clips")

    def make(w, h, fps, pix="yuv420p", audio=True):
        out = d / f"{w}x{h}-{fps.replace('/', '_')}-{pix}-{audio}.ts"
        if not out.exists():
            snd = ["-f", "lavfi", "-i", "sine=r=48000"] if audio else []
            codec = ["libx265", "-x265-params", "log-level=none"] if "10" in pix else ["libx264"]
            subprocess.run([config.FFMPEG, "-y", "-v", "error", "-f", "lavfi", "-i",
                            f"testsrc2=s={w}x{h}:r={fps}", *snd, "-t", str(SEG), "-pix_fmt", pix,
                            "-c:v", *codec, "-preset", "ultrafast", "-crf", "12", str(out)], check=True)
        return out
    return make


def compare(clip, layers, vp, tmp_path, arts=None):
    """(SSIM, frame times of each) for the original and the fast graph."""
    arts = arts or [str(ART_DIR / TYPES[ly.overlay_type].builtin_file) for ly in layers]
    outs = []
    for fast in (False, True):
        out = tmp_path / f"{fast}.mkv"
        cmd = build_command(str(clip), arts, vp, layers, SEG, 0.0, Path(out), use_hw=False, fast=fast)
        cmd = [c for i, c in enumerate(cmd) if c != "-rw_timeout" and cmd[i - 1] != "-rw_timeout"]
        if not fast:
            # The original opens stills at 25 fps, so its fades step at that rate; read
            # them at the video's rate to compare like with like.
            cmd = [x for c in cmd for x in (("-framerate", f"{vp.fps or 30:g}", c) if c == "-loop" else (c,))]
        i = cmd.index("-force_key_frames")
        rate = ["-r", f"{vp.fps:g}"] if vp.fps else []
        cmd = cmd[:i] + ["-c:v", "ffv1", "-pix_fmt", "yuv420p", *rate, "-c:a", "aac",
                         str(out)]
        r = subprocess.run(cmd, capture_output=True, text=True)
        assert r.returncode == 0, r.stderr[-800:]
        outs.append(out)
    r = subprocess.run([config.FFMPEG, "-i", str(outs[0]), "-i", str(outs[1]), "-lavfi",
                        "[0:v][1:v]ssim=stats_file=-", "-f", "null", "-"], capture_output=True, text=True)
    worst = min(float(v) for v in re.findall(r"All:([\d.]+)", r.stdout))
    times = [subprocess.run([config.FFPROBE, "-v", "error", "-select_streams", "v", "-show_entries",
                             "packet=pts_time", "-of", "csv=p=0", str(o)],
                            capture_output=True, text=True).stdout.split() for o in outs]
    return worst, times


def check(clip, layers, vp, tmp_path, arts=None, floor=0.995):
    worst, (old, new) = compare(clip, layers, vp, tmp_path, arts)
    assert old == new and len(old) > 1        # same frames at the same times
    assert worst >= floor                     # on the worst single frame


OPTIONS = {"clock": {"mode": "clock"}, "ticker": {"text": "Breaking news"},
           "lower_third": {"title": "A title", "subtitle": "And a line"}}


@pytest.mark.parametrize("phase", [EASE_IN, HOLD, EASE_OUT], ids=["in", "hold", "out"])
@pytest.mark.parametrize("kind", sorted(TYPES))
def test_every_type_looks_the_same(kind, phase, clips, tmp_path):
    ly = Layer(kind, *phase, options=OPTIONS.get(kind, {}), seg_epoch=1.7e9)
    check(clips(640, 360, "30"), [ly], VideoParams(width=640, height=360, fps=30), tmp_path)


@pytest.mark.parametrize("kind", ["lband", "top_band", "pip", "double_box"])
@pytest.mark.parametrize("w,h", [(1280, 720), (854, 480)])   # odd pocket positions
def test_other_sizes(kind, w, h, clips, tmp_path):
    check(clips(w, h, "30"), [Layer(kind, *HOLD)], VideoParams(width=w, height=h, fps=30), tmp_path)


@pytest.mark.parametrize("rate,fps", [("25", 25), ("50", 50)])
def test_frame_rates(rate, fps, clips, tmp_path):
    for phase in (EASE_IN, HOLD):
        check(clips(640, 360, rate), [Layer("bottom_band", *phase)],
              VideoParams(width=640, height=360, fps=fps), tmp_path)


def _frames(src, chain):
    out = subprocess.run([config.FFMPEG, "-v", "error", "-i", str(src), "-vf", chain, "-an",
                          "-f", "framemd5", "-"], capture_output=True, text=True, check=True).stdout
    return [ln.split(",")[-1].strip() for ln in out.splitlines() if not ln.startswith("#")]


def test_every_source_frame_is_kept_at_29_97(clips, tmp_path):
    """The original graph loses one frame per segment here, so compare with the source."""
    clip = clips(640, 360, "30000/1001")
    compare(clip, [Layer("bottom_band", *HOLD)], VideoParams(width=640, height=360, fps=29.97), tmp_path)
    shown = _frames(tmp_path / "True.mkv", "crop=640:200:0:0")
    assert shown == _frames(clip, "scale=640:280:flags=fast_bilinear,crop=640:200:0:0")


@pytest.mark.parametrize("kind", ["pip", "lband"])
def test_moving_art(kind, clips, tmp_path):
    ly = Layer(kind, *HOLD, motion=True, media_duration=SEG)
    check(clips(640, 360, "30"), [ly], VideoParams(width=640, height=360, fps=30), tmp_path,
          arts=[str(clips(320, 180, "30"))])


def test_ten_bit_hevc_without_audio(clips, tmp_path):
    vp = VideoParams(codec="hevc", width=640, height=360, fps=30, has_audio=False)
    check(clips(640, 360, "30", "yuv420p10le", False), [Layer("lband", *HOLD)], vp, tmp_path)


def test_stacked_layers_and_options(clips, tmp_path):
    vp = VideoParams(width=640, height=360, fps=30)
    check(clips(640, 360, "30"), [Layer("lband", *HOLD), Layer("logo", *EASE_IN, options={"opacity": 0.6})],
          vp, tmp_path)
    for phase in (EASE_IN, HOLD):
        for anim in ("slide", "none"):
            check(clips(640, 360, "30"), [Layer("logo", *phase, options={"animation": anim})], vp, tmp_path)


def test_switching_it_off_gives_the_original_command(monkeypatch):
    vp, ly = VideoParams(width=640, height=360, fps=30), Layer("lband", *HOLD)
    args = ("in.ts", ["a.png"], vp, [ly], SEG, 0.0, Path("o.ts"))
    monkeypatch.setattr(config, "FAST_GRAPH", False)
    cmd = " ".join(build_command(*args))
    assert "-loop 1 -i a.png" in cmd and "loop=loop" not in cmd and "eval=frame" in cmd
    monkeypatch.setattr(config, "FAST_GRAPH", True)
    cmd = " ".join(build_command(*args))
    assert "-loop 1" not in cmd and "eval=frame" not in cmd
