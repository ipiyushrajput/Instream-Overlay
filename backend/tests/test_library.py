"""The overlay library: what an operator may upload for each overlay type, and the
built-in image every type always keeps."""
import subprocess

import pytest

from app import config
from app.library import Library, LibraryError, builtin_id


def image(tmp_path, name, w, h, chain="", pix="rgba", fmt="png"):
    """An image made by ffmpeg: transparent by default, ``chain`` draws on it."""
    out = tmp_path / f"{name}.{fmt}"
    vf = f"format={pix}" + (f",{chain}" if chain else "")
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                    f"color=c=black@0.0:s={w}x{h},format=rgba", "-vf", vf,
                    "-frames:v", "1", str(out)], check=True)
    return out.read_bytes()


@pytest.fixture()
def lib():
    lb = Library()
    lb.load()
    return lb


def band_art(tmp_path, name="band"):
    # An L-band: opaque left column and bottom strip, transparent pocket. (geq sets
    # alpha itself; drawbox would only paint colour into a transparent image.)
    return image(tmp_path, name, 1920, 1080,
                 "geq=r=17:g=34:b=51:a='if(lt(X\\,460)+gt(Y\\,780)\\,255\\,0)'")


def test_every_type_has_a_builtin_default(lib):
    for t in ("lband", "top_band", "bottom_band", "pip", "logo"):
        d = lib.default_for(t)
        assert d is not None and d["builtin"] and d["id"] == builtin_id(t)
        assert (config.UPLOAD_DIR / d["filename"]).exists()


def test_builtins_keep_the_names_older_overlays_reference(lib):
    assert lib.get(builtin_id("lband"))["filename"] == "default_lband.png"


def test_a_good_band_is_accepted_and_reencoded(lib, tmp_path):
    row = lib.add("lband", "Holiday", band_art(tmp_path))
    assert (row["width"], row["height"]) == (1920, 1080)
    assert (config.UPLOAD_DIR / row["filename"]).read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"
    assert row in lib.list("lband") and not row["is_default"]


def test_a_band_that_covers_the_video_is_refused(lib, tmp_path):
    opaque = image(tmp_path, "opaque", 1920, 1080, "geq=r=17:g=34:b=51:a=255")
    with pytest.raises(LibraryError, match="transparent area"):
        lib.add("top_band", "Wall", opaque)


def test_band_art_must_be_16_9(lib, tmp_path):
    with pytest.raises(LibraryError, match="16:9"):
        lib.add("lband", "Square", image(tmp_path, "sq", 1080, 1080))


def test_pip_art_may_be_opaque(lib, tmp_path):
    """PIP art sits behind the shrunken video, so it needs no transparency."""
    opaque = image(tmp_path, "pip", 1920, 1080,
                   "drawbox=x=0:y=0:w=1920:h=1080:color=0x334455@1:t=fill", pix="rgb24")
    assert lib.add("pip", "Promo", opaque)["overlay_type"] == "pip"


def test_any_logo_shape_is_fine(lib, tmp_path):
    assert lib.add("logo", "Wide", image(tmp_path, "logo", 600, 200,
                                         "drawbox=x=10:y=10:w=100:h=100:color=red@1:t=fill"))


def test_non_images_and_duplicates_are_refused(lib, tmp_path):
    with pytest.raises(LibraryError, match="not an image|unsupported image format"):
        lib.add("logo", "Text", b"<svg>not really</svg>")
    data = band_art(tmp_path, "dup")
    lib.add("lband", "One", data)
    with pytest.raises(LibraryError, match="already in the library"):
        lib.add("lband", "Two", data)


def test_default_moves_and_the_builtin_comes_back(lib, tmp_path):
    row = lib.add("lband", "Mine", band_art(tmp_path, "mine"))
    lib.update(row["id"], is_default=True)
    assert lib.default_for("lband")["id"] == row["id"]
    assert not lib.get(builtin_id("lband"))["is_default"]
    lib.delete(row["id"])
    assert lib.default_for("lband")["id"] == builtin_id("lband")


def test_the_builtin_cannot_be_deleted(lib):
    with pytest.raises(LibraryError, match="can't be deleted"):
        lib.delete(builtin_id("logo"))
