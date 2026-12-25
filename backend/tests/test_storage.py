"""S3 mode: segments go live from the CDN only once uploaded, nothing stays on disk,
art and proof stills live in S3. An in-memory client stands in for S3."""
import asyncio
import io
import subprocess
from datetime import datetime, timedelta, timezone

import pytest

from app import config, library as lib_mod, main, manifest, s3_backfill, storage, tracking as trk, worker
from app.codecs import Layer, VideoParams
from app.models import Channel, OverlayEvent, OverlayType, VariantInfo
from app.store import store
from app.transcode import _video_encoder
from app.worker import Job, JobStatus, TranscodePool

CDN = "https://cdn.example.com"
T = datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc)


class Missing(Exception):
    response = {"Error": {"Code": "NoSuchKey"}}


class FakeS3:
    def __init__(self):
        self.objects, self.meta, self.down = {}, {}, False

    def _check(self, key=None):
        if self.down:
            raise ConnectionError("s3 is down")
        if key is not None and key not in self.objects:
            raise Missing()

    def put_object(self, Bucket, Key, Body, **meta):
        self._check()
        self.objects[Key], self.meta[Key] = Body.read(), meta

    def get_object(self, Bucket, Key):
        self._check(Key)
        return {"Body": io.BytesIO(self.objects[Key])}

    def head_object(self, Bucket, Key):
        self._check(Key)

    def delete_object(self, Bucket, Key):
        self._check()
        self.objects.pop(Key, None)

    def head_bucket(self, Bucket):
        self._check()


@pytest.fixture
def s3(monkeypatch, tmp_path):
    fake = FakeS3()
    monkeypatch.setattr(config, "S3_BUCKET", "bucket")
    monkeypatch.setattr(config, "S3_PREFIX", "tvpstudio/test")
    monkeypatch.setattr(config, "CDN_BASE_URL", CDN)
    monkeypatch.setattr(config, "UPLOAD_DIR", tmp_path / "uploads")
    monkeypatch.setattr(config, "SEGMENT_DIR", tmp_path / "segments")
    monkeypatch.setattr(trk, "PROOF_DIR", tmp_path / "proof")
    monkeypatch.setattr(s3_backfill, "PROOF_DIR", tmp_path / "proof")
    monkeypatch.setattr(storage, "_client", fake)
    monkeypatch.setattr(storage, "_health", (0.0, False, ""))
    for d in ("uploads", "segments", "proof"):
        (tmp_path / d).mkdir()
    return fake


def job(**kw):
    a = dict(channel_id="ch", variant_index=0, overlay_id="ov", seq=7, origin_url="x",
             vp=VideoParams(), images=[], layers=[Layer("logo", 0.0, 6.0)], seg_duration=6.0,
             mux_offset=0.0)
    return Job(**{**a, **kw})


def run_job(monkeypatch, j, transcode):
    async def go():
        monkeypatch.setattr(worker, "transcode_segment", transcode)
        pool = TranscodePool()
        pool.start()
        pool.ensure(j)
        await asyncio.wait_for(pool._queue.join(), 10)
        await pool.stop()
        return pool
    return asyncio.run(go())


async def encode(url, images, vp, layers, dur, off, out):
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(b"segment")
    return True, ""


# --- segments ----------------------------------------------------------------

def test_a_segment_is_ready_only_after_its_upload(s3, monkeypatch):
    seen = {}
    real = storage.put_segment

    def put(path, *key):
        seen["status"] = pools[0]._status[key]
        return real(path, *key)

    pools = []
    init = TranscodePool.__init__
    monkeypatch.setattr(TranscodePool, "__init__", lambda self: (init(self), pools.append(self))[0])
    monkeypatch.setattr(storage, "put_segment", put)
    j = job()
    pool = run_job(monkeypatch, j, encode)
    assert seen["status"] == JobStatus.PROCESSING
    assert pool.status_of(*j.key) == JobStatus.READY
    url = pool.url_of(*j.key)
    assert url.startswith(f"{CDN}/tvpstudio/test/segments/ch/0/ov/7-") and url.endswith(".ts")
    key = url[len(CDN) + 1:]
    assert s3.objects[key] == b"segment"
    assert s3.meta[key]["ContentType"] == "video/mp2t"
    assert "immutable" in s3.meta[key]["CacheControl"]
    assert not pool.segment_path(*j.key).exists()      # nothing left on the server


def test_a_failed_upload_fails_the_segment(s3, monkeypatch):
    s3.down = True
    j = job()
    pool = run_job(monkeypatch, j, encode)
    assert pool.status_of(*j.key) == JobStatus.FAILED
    assert "s3 is down" in pool.error_of(*j.key)
    assert pool.url_of(*j.key) is None and not pool.segment_path(*j.key).exists()


def test_a_leftover_local_file_is_not_a_finished_segment(s3):
    async def go():
        pool, j = TranscodePool(), job()
        p = pool.segment_path(*j.key)
        p.parent.mkdir(parents=True)
        p.write_bytes(b"crashed before upload")
        return pool.ensure(j)
    assert asyncio.run(go()) == JobStatus.PENDING


def test_missing_art_is_fetched_before_the_transcode(s3, monkeypatch):
    s3.objects["tvpstudio/test/art/a.png"] = b"png"
    art = config.UPLOAD_DIR / "a.png"

    async def check(url, images, *rest):
        assert art.read_bytes() == b"png"
        return await encode(url, images, *rest)

    j = job(images=[str(art)])
    assert run_job(monkeypatch, j, check).status_of(*j.key) == JobStatus.READY


# --- the playlist --------------------------------------------------------------

def playlist(first=100, n=12):
    lines = ["#EXTM3U", "#EXT-X-VERSION:3", "#EXT-X-TARGETDURATION:6",
             f"#EXT-X-MEDIA-SEQUENCE:{first}"]
    for i in range(first, first + n):
        pdt = T + timedelta(seconds=6 * (i - 100))
        lines += [f"#EXT-X-PROGRAM-DATE-TIME:{pdt.isoformat()}", "#EXTINF:6.0,", f"s{i}.ts"]
    return manifest.parse_media("\n".join(lines), "https://origin.example.com/v.m3u8")


@pytest.fixture
def channel(monkeypatch):
    """A two-variant channel with an overlay over segments 103-105, all transcoded."""
    pool = TranscodePool()
    ch = Channel(id="chs3", name="c", master_url="m", variants=[
        VariantInfo(index=i, bandwidth=3_000_000, inf_line="", origin_uri=f"https://origin.example.com/{i}.m3u8")
        for i in range(2)])
    o = OverlayEvent(id="ovs3", channel_id=ch.id, overlay_type=OverlayType.LOGO,
                     image_filename="x.png", start_pdt=T + timedelta(seconds=18),
                     end_pdt=T + timedelta(seconds=36))
    store.add_channel(ch)
    store.add_overlay(o)
    main._drop_timelines(ch.id)
    store._seq_overlay.pop(ch.id, None)
    media = {"pl": playlist()}

    async def channel_media(*a):
        return media["pl"]

    def ready(vi, url):
        for sq in range(103, 106):
            k = (ch.id, vi, _comp(o), sq)
            pool._status[k] = JobStatus.READY
            if url:
                pool._urls[k] = f"{CDN}/seg/{vi}/{sq}.ts"

    monkeypatch.setattr(main, "_channel_media", channel_media)
    monkeypatch.setattr(main, "pool", pool)
    monkeypatch.setattr(main, "_effective_buffer", lambda c: 2)
    yield ch, ready, media
    main._drop_timelines(ch.id)
    store._seq_overlay.pop(ch.id, None)
    store.delete_overlay(o.id)
    store.delete_channel(ch.id)


def _comp(o):
    seg = next(s for s in playlist().segments if s.seq == 103)
    return main._composition([o], seg)[0]


def child(ch, vi=0, session="s1"):
    r = asyncio.run(main.serve_child(ch.id, session, vi))
    return r.body.decode()


def test_the_playlist_names_the_cdn_and_is_otherwise_unchanged(channel, s3, monkeypatch):
    ch, ready, _ = channel
    ready(0, True), ready(1, True)
    cdn = child(ch)
    assert [ln for ln in cdn.splitlines() if ln.startswith(CDN)] == [
        f"{CDN}/seg/0/{s}.ts" for s in (103, 104, 105)]
    assert "/segment/" not in cdn and "?s=" not in cdn
    main._drop_timelines(ch.id)
    store._seq_overlay.pop(ch.id, None)
    monkeypatch.setattr(config, "S3_BUCKET", "")
    local = child(ch).splitlines()
    assert sum("/segment/" in ln and ln.endswith("?s=s1") for ln in local) == 3
    same = [(a, b) for a, b in zip(cdn.splitlines(), local) if a != b]
    assert len(cdn.splitlines()) == len(local) and len(same) == 3   # only the three URLs


def test_one_variant_failing_keeps_every_variant_on_the_origin(channel, s3):
    ch, ready, _ = channel
    ready(0, True)                       # variant 1's upload failed
    for vi in (0, 1):
        text = child(ch, vi)
        assert CDN not in text and "https://origin.example.com/s104.ts" in text


def test_impressions_are_counted_from_the_playlist(channel, s3, monkeypatch):
    ch, ready, media = channel
    ready(0, True), ready(1, True)
    t = trk.Tracking()
    monkeypatch.setattr(main, "tracking", t)
    media["pl"] = playlist(n=7)          # output edge 104: this viewer starts at 102
    child(ch)
    assert t.get("ovs3").requests == 2   # 103, 104
    child(ch), child(ch, vi=1)           # reload, then a quality switch: nothing new
    assert t.get("ovs3").requests == 2
    media["pl"] = playlist(n=8)
    child(ch)
    assert t.get("ovs3").requests == 3
    media["pl"] = playlist(n=12)
    child(ch, session="late")            # starts at 107, after the overlay
    assert t.get("ovs3").sessions == {"s1"}


def test_offered_is_bounded(monkeypatch):
    monkeypatch.setattr(trk, "MAX_OFFERED", 3)
    t = trk.Tracking()
    for i in range(10):
        t.offered("c", f"s{i}", 100, [])
    assert len(t._offered) == 3


@pytest.fixture
def logo(tmp_path):
    out = tmp_path / "logo.png"
    subprocess.run([config.FFMPEG, "-v", "error", "-f", "lavfi", "-i", "color=red:s=200x100",
                    "-frames:v", "1", str(out)], check=True)
    return out.read_bytes()


# --- art, proof stills, backfill, health -----------------------------------------

def test_library_art_is_saved_to_and_deleted_from_s3(s3, logo, monkeypatch):
    lib = lib_mod.Library()
    lib.load()
    a = lib.add("logo", "mine", logo)
    key = f"tvpstudio/test/art/{a['filename']}"
    assert key in s3.objects
    local = config.UPLOAD_DIR / a["filename"]
    local.unlink()
    lib.fetch_missing()
    assert local.exists()
    monkeypatch.setattr(storage, "submit", lambda fn, *args: fn(*args))
    lib.delete(a["id"])
    assert key not in s3.objects and not local.exists()


def test_an_upload_that_cannot_be_saved_is_refused(s3, logo):
    lib = lib_mod.Library()
    lib.load()
    before = set(config.UPLOAD_DIR.iterdir())
    s3.down = True
    with pytest.raises(lib_mod.LibraryError, match="could not be saved"):
        lib.add("logo", "mine", logo)
    assert set(config.UPLOAD_DIR.iterdir()) == before


def test_proof_still_comes_from_s3(s3):
    s3.objects["tvpstudio/test/proof/ov1.jpg"] = b"jpeg"
    assert asyncio.run(main.overlay_proof("ov1")).body == b"jpeg"
    with pytest.raises(main.HTTPException) as e:
        asyncio.run(main.overlay_proof("nope"))
    assert e.value.status_code == 404
    assert main._as_run_row("ov1", "logo", {"proof": True}, "ran", {})["proof"] is True


def test_backfill_copies_once(s3, capsys):
    (config.UPLOAD_DIR / "a.png").write_bytes(b"1")
    (config.UPLOAD_DIR / "default_logo.png").write_bytes(b"built in")
    (trk.PROOF_DIR / "ov.jpg").write_bytes(b"2")
    assert s3_backfill.main() == 0
    assert set(s3.objects) == {"tvpstudio/test/art/a.png", "tvpstudio/test/proof/ov.jpg"}
    assert s3_backfill.main() == 0
    assert "0 copied, 2 already there" in capsys.readouterr().out
    s3.down = True
    assert s3_backfill.main() == 1


def test_health_check_is_cached(s3):
    assert storage.ping()[0] is True
    s3.down = True
    assert storage.ping()[0] is True
    assert storage.ping(max_age=0)[0] is False


# --- settings and the bitrate cap ----------------------------------------------

@pytest.mark.parametrize("bucket,cdn,missing", [
    ("b", "", "CDN_BASE_URL"), ("b", "dxxx.cloudfront.net", "CDN_BASE_URL"), ("", CDN, "S3_BUCKET")])
def test_half_configured_s3_does_not_start(monkeypatch, bucket, cdn, missing):
    monkeypatch.setattr(config, "S3_BUCKET", bucket)
    monkeypatch.setattr(config, "CDN_BASE_URL", cdn)
    with pytest.raises(config.ConfigError, match=f"  {missing} "):
        config.require_settings()


@pytest.mark.parametrize("codec", ["h264", "hevc"])
def test_bitrate_cap(monkeypatch, codec):
    vp = VideoParams(codec=codec, bitrate_kbps=2700)
    args = _video_encoder(vp)
    assert args[args.index("-maxrate") + 1] == "2572k"    # less the 128k audio
    vp.has_audio = False
    args = _video_encoder(vp)
    assert args[args.index("-maxrate") + 1] == "2700k"
    assert "-maxrate" not in _video_encoder(VideoParams(codec=codec))   # nothing declared
    monkeypatch.setattr(config, "BITRATE_CAP", False)
    assert "-maxrate" not in _video_encoder(vp)
