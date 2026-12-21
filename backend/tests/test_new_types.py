"""Every overlay type's filter graph runs in ffmpeg, alone and stacked."""
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import pytest

from app.codecs import (GRAPHIC_TYPES, SQUEEZE_TYPES, Layer, VideoParams,
                        build_composite_filter, text_file)

ART = Path(__file__).resolve().parent.parent / "app" / "art" / "defaults"
pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")
EPOCH = datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc).timestamp()
OPTS = {
    "lower_third": {"title": "Breaking: it's 50% off, today: only", "subtitle": "Samsung TV Plus"},
    "ticker": {"text": "Headlines, with commas; colons: and 'quotes'", "speed": 200},
    "clock": {"mode": "clock", "tz_offset_minutes": 330},
    "qr": {"corner": "bottom_right"},
    "logo": {"animation": "slide"},
}


def _run(layers, images, tmp_path, name):
    vp = VideoParams(width=640, height=360, fps=25)
    graph = build_composite_filter(vp, layers, seg_duration=2.0)
    out = tmp_path / f"{name}.png"
    cmd = ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=s=640x360:r=25:d=2"]
    for img in images:
        cmd += ["-loop", "1", "-i", str(img)]
    cmd += ["-filter_complex", graph, "-map", "[outv]", "-frames:v", "40", "-update", "1", str(out)]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr[-800:]
    assert out.exists() and out.stat().st_size > 0


@pytest.mark.parametrize("typ", sorted(SQUEEZE_TYPES | GRAPHIC_TYPES))
def test_each_type_renders(typ, tmp_path):
    ly = Layer(typ, event_offset=0.0, duration=10.0, options=OPTS.get(typ, {}), seg_epoch=EPOCH)
    _run([ly], [ART / f"{typ}.png"], tmp_path, typ)


def test_stack_squeeze_and_every_graphic(tmp_path):
    types = ["rband", "logo", "lower_third", "ticker", "clock", "qr"]
    layers = [Layer(t, 0.0, 10.0, OPTS.get(t, {}), EPOCH) for t in types]
    _run(layers, [ART / f"{t}.png" for t in types], tmp_path, "stack")


def test_countdown_and_hard_cut(tmp_path):
    ly = Layer("clock", -1.0, 10.0, {"mode": "countdown", "target_epoch": EPOCH + 95,
                                     "animation": "none"}, EPOCH)
    _run([ly], [ART / "clock.png"], tmp_path, "countdown")


def test_text_file_is_verbatim():
    t = "50%: 'quoted', [brackets]; \\\\ back"
    assert text_file(t).read_text(encoding="utf-8") == t
