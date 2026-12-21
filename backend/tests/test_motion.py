"""Motion art: animated images and video clips through the library and the transcoder."""
import asyncio
import json
import shutil
import subprocess

import pytest

from app import config
from app.codecs import Layer, VideoParams
from app.library import Library, LibraryError
from app.transcode import build_command, transcode_segment

pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")


def _make(tmp_path, name, args):
    out = tmp_path / name
    subprocess.run(["ffmpeg", "-v", "error", "-y", *args, str(out)], check=True)
    return out.read_bytes()


@pytest.fixture()
def lib(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "UPLOAD_DIR", tmp_path / "uploads")
    config.UPLOAD_DIR.mkdir()
    return Library()


def test_animated_gif_logo_becomes_motion_with_alpha(lib, tmp_path):
    gif = _make(tmp_path, "a.gif", ["-f", "lavfi", "-i", "testsrc2=s=200x100:r=10:d=2"])
    row = lib.add("logo", "spinner", gif)
    assert row["motion"] and row["filename"].endswith(".mov")
    assert 1.5 < row["duration"] <= 2.1 and row["poster"]
    assert (config.UPLOAD_DIR / row["poster"]).exists()


def test_mp4_clip_for_pip_keeps_sound(lib, tmp_path):
    mp4 = _make(tmp_path, "c.mp4", ["-f", "lavfi", "-i", "testsrc2=s=1280x720:r=25:d=3",
                                    "-f", "lavfi", "-i", "sine=f=440:d=3", "-shortest",
                                    "-c:v", "libx264", "-pix_fmt", "yuv420p"])
    row = lib.add("pip", "promo clip", mp4)
    assert row["motion"] and row["has_audio"] and row["filename"].endswith(".mp4")


def test_opaque_clip_refused_for_band_layouts(lib, tmp_path):
    mp4 = _make(tmp_path, "b.mp4", ["-f", "lavfi", "-i", "testsrc2=s=1280x720:r=25:d=2",
                                    "-c:v", "libx264", "-pix_fmt", "yuv420p"])
    with pytest.raises(LibraryError, match="transparent"):
        lib.add("lband", "opaque", mp4)


def test_media_start_follows_the_overlay_clock():
    from pathlib import Path
    vp = VideoParams(width=640, height=360, fps=25)
    ly = Layer("pip", event_offset=7.5, duration=30, motion=True, media_duration=6.0)
    assert ly.media_start() == pytest.approx(1.5)
    assert Layer("pip", -0.4, 30, motion=True, media_duration=6.0).media_start() == 0.0
    # Inside one loop: a single looping input entered at the right point.
    cmd = build_command("in.ts", ["c.mp4"], vp, [ly], 2.0, 0.0, Path("o.ts"), use_hw=False)
    i = cmd.index("c.mp4")
    assert cmd[i - 5:i] == ["-stream_loop", "-1", "-ss", "1.5000", "-i"]
    # Crossing the loop end: rest of this loop + the clip from the start, joined.
    late = Layer("pip", event_offset=11.0, duration=30, motion=True, media_duration=6.0)
    cmd = build_command("in.ts", ["c.mp4"], vp, [late], 2.0, 0.0, Path("o.ts"), use_hw=False)
    assert cmd.count("c.mp4") == 2
    assert "concat=n=2:v=1:a=0" in cmd[cmd.index("-filter_complex") + 1]


@pytest.mark.parametrize("offset", [1.0, -0.5])
def test_pip_clip_with_its_own_sound_transcodes(lib, tmp_path, offset):
    mp4 = _make(tmp_path, "c.mp4", ["-f", "lavfi", "-i", "testsrc2=s=1280x720:r=25:d=3",
                                    "-f", "lavfi", "-i", "sine=f=440:d=3", "-shortest",
                                    "-c:v", "libx264", "-pix_fmt", "yuv420p"])
    row = lib.add("pip", "promo", mp4)
    origin = tmp_path / "seg.ts"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=s=640x360:r=25:d=2",
                    "-f", "lavfi", "-i", "sine=f=1000:d=2", "-c:v", "libx264", "-c:a", "aac",
                    "-f", "mpegts", str(origin)], check=True)
    vp = VideoParams(width=640, height=360, fps=25, has_audio=True, profile="high",
                     level=3.1, pix_fmt="yuv420p", bitrate_kbps=800)
    ly = Layer("pip", offset, 20.0, {"audio": "clip"}, motion=True,
               media_duration=row["duration"], has_audio=True)
    out = tmp_path / "out.ts"
    ok, err = asyncio.run(transcode_segment(str(origin), [str(config.UPLOAD_DIR / row["filename"])],
                                            vp, [ly], 2.0, 0.0, out))
    assert ok, err
    probe = json.loads(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_type",
                                       "-of", "json", str(out)], capture_output=True, text=True).stdout)
    assert {s["codec_type"] for s in probe["streams"]} == {"video", "audio"}


def test_webm_with_alpha_works_as_animated_band(lib, tmp_path):
    # Transparent frame with a moving bar where an L-band's art goes.
    webm = _make(tmp_path, "band.webm", [
        "-f", "lavfi", "-i", "color=c=black@0.0:s=1280x720:r=25:d=2,format=yuva420p,"
        "drawbox=x=0:y=520:w=1280:h=200:color=blue@1:t=fill,"
        "drawbox=x=0:y=0:w=300:h=720:color=red@1:t=fill",
        "-c:v", "libvpx-vp9", "-pix_fmt", "yuva420p", "-auto-alt-ref", "0"])
    row = lib.add("lband", "animated band", webm)
    assert row["motion"] and row["filename"].endswith(".mov")


def test_apng_without_container_duration(lib, tmp_path):
    apng = _make(tmp_path, "a.apng", [
        "-f", "lavfi", "-i", "color=c=black@0.0:s=300x100:r=15:d=2,format=rgba",
        "-f", "lavfi", "-i", "color=c=blue:s=60x60:r=15:d=2,format=rgba",
        "-filter_complex", "[0][1]overlay=x='t*100':y=20:format=auto,format=rgba",
        "-plays", "0", "-f", "apng"])
    row = lib.add("logo", "apng", apng)
    assert row["motion"] and 1.5 < row["duration"] <= 2.2
