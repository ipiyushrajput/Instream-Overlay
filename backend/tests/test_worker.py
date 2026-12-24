"""The transcode pool: per-stage timing, urgency order, retries, obsolete work."""
import asyncio
import time

from app import worker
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
