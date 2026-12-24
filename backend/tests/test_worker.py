"""The transcode pool: per-stage timing, urgency order, retries, obsolete work."""
import asyncio
import time

from app import config, worker
from app.codecs import Layer, VideoParams
from app.worker import Job, JobStatus, TranscodePool


def job(seq=1, due_in=60.0, **kw):
    a = dict(channel_id="ch", variant_index=0, overlay_id="ov", seq=seq, origin_url="http://o/x.ts",
             vp=VideoParams(), images=[], layers=[Layer("logo", 0.0, 6.0)], seg_duration=6.0,
             mux_offset=0.0, due=time.monotonic() + due_in)
    return Job(**{**a, **kw})


async def encode(url, images, vp, layers, dur, off, out, **kw):
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(b"segment")
    return True, ""


async def settle(pool, jobs):
    for _ in range(500):
        if all(pool.status_of(*j.key) in (JobStatus.READY, JobStatus.FAILED, None) for j in jobs):
            return
        await asyncio.sleep(0.01)
    raise AssertionError("jobs did not settle")


def run(monkeypatch, jobs, transcode=encode, workers=1, setup=lambda p: None):
    async def go():
        monkeypatch.setattr(worker, "transcode_segment", transcode)
        pool = TranscodePool(workers)
        setup(pool)
        for j in jobs:
            pool.segment_path(*j.key).unlink(missing_ok=True)
            pool.ensure(j)
        pool.start()
        await settle(pool, jobs)
        await pool.stop()
        return pool
    return asyncio.run(go())


def test_timing_says_how_much_time_was_left(monkeypatch):
    early, late = job(1, 60.0), job(2, -5.0)
    pool = run(monkeypatch, [early, late])
    assert 58 < pool.timing_of(*early.key)["spare"] <= 60
    assert pool.timing_of(*late.key)["spare"] < 0
    s = pool.timing_summary()
    assert s["segments"] == 2 and s["spare"] < 0 and "encode" in s and "wait" in s


def test_late_stage_names_the_cause():
    pool = TranscodePool()
    pool._status[("ch", 0, "ov", 1)] = JobStatus.READY
    assert pool.late_stage("ch", 2, "ov", 1) == "waiting for a free encoder"
    pool._status[("ch", 1, "ov", 1)] = JobStatus.PROCESSING
    assert pool.late_stage("ch", 2, "ov", 1) == "transcode late"
    pool._status[("ch", 1, "ov", 1)] = JobStatus.FAILED
    assert pool.late_stage("ch", 2, "ov", 1) == "transcode failed"


def test_the_most_urgent_segment_goes_first(monkeypatch):
    order = []

    async def note(url, *a, **kw):
        order.append(url)
        return await encode(url, *a, **kw)

    jobs = [job(1, 40.0, origin_url="far"), job(2, -3.0, origin_url="overdue"),
            job(3, 5.0, origin_url="next"), job(4, 12.0, origin_url="then")]
    run(monkeypatch, jobs, note)
    assert order == ["next", "then", "far", "overdue"]


def test_work_nobody_will_see_is_skipped(monkeypatch):
    done = []

    async def note(url, *a, **kw):
        done.append(url)
        return await encode(url, *a, **kw)

    gone, kept = job(1, origin_url="gone"), job(2, origin_url="kept")
    pool = run(monkeypatch, [gone, kept], note,
               setup=lambda p: p.set_obsolete_check(lambda j: j.seq == 1))
    assert done == ["kept"]
    assert pool.status_of(*gone.key) is None and pool.tracked() == 1


def failing(times, calls):
    async def fn(*a, **kw):
        calls.append(kw)
        return (False, "boom") if len(calls) <= times else await encode(*a, **kw)
    return fn


def test_a_failure_is_retried_once_with_the_original_graph(monkeypatch):
    calls, j = [], job(1, 60.0)
    pool = run(monkeypatch, [j], failing(1, calls))
    assert calls == [{}, {"fast": False}]
    assert pool.status_of(*j.key) == JobStatus.READY

    calls, j = [], job(1, 60.0)
    pool = run(monkeypatch, [j], failing(9, calls))
    assert len(calls) == 2 and pool.status_of(*j.key) == JobStatus.FAILED


def test_no_retry_when_it_would_be_late(monkeypatch):
    calls, j = [], job(1, 0.5)
    pool = run(monkeypatch, [j], failing(9, calls))
    assert len(calls) == 1 and pool.status_of(*j.key) == JobStatus.FAILED


def fetcher(fail=0, calls=None):
    async def fetch(url, path):
        calls.append(url)
        if len(calls) <= fail:
            path.write_bytes(b"half")
            raise OSError("reset")
        path.write_bytes(b"origin")
    return fetch


def test_the_origin_segment_is_downloaded_first_and_deleted_after(monkeypatch):
    got, calls = [], []

    async def note(src, *a, **kw):
        got.append((src, open(src, "rb").read()))
        return await encode(src, *a, **kw)

    j = job(1)
    pool = run(monkeypatch, [j], note, setup=lambda p: p.set_fetcher(fetcher(1, calls)))
    assert calls == [j.origin_url] * 2                    # one retry
    assert got[0][1] == b"origin"
    assert not list((config.SEGMENT_DIR / "_src").iterdir())
    assert "fetch" in pool.timing_of(*j.key)


def test_ffmpeg_downloads_it_when_we_cannot(monkeypatch):
    got = []

    async def note(src, *a, **kw):
        got.append(src)
        return await encode(src, *a, **kw)

    j = job(1)
    pool = run(monkeypatch, [j], note, setup=lambda p: p.set_fetcher(fetcher(9, [])))
    assert got == [j.origin_url] and pool.status_of(*j.key) == JobStatus.READY


def test_a_slow_origin_does_not_hold_an_encoder(monkeypatch):
    async def fetch(url, path):
        if url == "slow":
            await asyncio.sleep(0.5)
        path.write_bytes(b"x")

    order = []

    async def note(src, images, vp, layers, dur, off, out, **kw):
        order.append(out.stem)
        return await encode(src, images, vp, layers, dur, off, out)

    slow, quick = job(1, 5.0, origin_url="slow"), job(2, 60.0, origin_url="quick")
    run(monkeypatch, [slow, quick], note, setup=lambda p: p.set_fetcher(fetch))
    assert order == ["2", "1"]


def test_late_stage_blames_the_origin_while_downloading():
    pool = TranscodePool()
    pool.set_fetcher(fetcher(0, []))
    key = ("ch", 0, "ov", 1)
    pool._status[key] = JobStatus.PENDING
    assert pool.late_stage("ch", 1, "ov", 1) == "slow origin"
    pool._timings[key] = {"fetch": 0.2}
    assert pool.late_stage("ch", 1, "ov", 1) == "waiting for a free encoder"
