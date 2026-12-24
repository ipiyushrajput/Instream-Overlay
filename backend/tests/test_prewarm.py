"""The background loop: new segments are seen at once and channels do not wait for each other."""
import asyncio
import time

from app import config, main
from app.models import Channel, VariantInfo


def chan(cid):
    return Channel(id=cid, name=cid, master_url="m",
                   variants=[VariantInfo(index=0, inf_line="", origin_uri=f"http://{cid}/0.m3u8")])


def test_a_slow_channel_does_not_hold_up_the_others(monkeypatch):
    seen = []

    async def look(ch):
        seen.append(ch.id)
        if ch.id == "slow":
            await asyncio.sleep(30)
        if ch.id == "broken":
            raise RuntimeError("bad playlist")

    monkeypatch.setattr(main, "_prewarm_channel", look)
    monkeypatch.setattr(main.store, "list_channels", lambda: [chan("slow"), chan("broken"), chan("ok")])
    monkeypatch.setattr(config, "PREWARM_INTERVAL", 0.01)

    async def go():
        t = asyncio.create_task(main._prewarm_loop())
        await asyncio.sleep(0.2)
        t.cancel()
    asyncio.run(go())
    assert seen.count("slow") == 1                       # not started twice
    assert seen.count("ok") > 3 and seen.count("broken") > 3


def test_fresh_skips_the_cache_and_refills_it():
    class Http:
        n = 0

        async def get(self, url):
            Http.n += 1
            await asyncio.sleep(0.01)
            return type("R", (), {"text": str(Http.n), "raise_for_status": lambda self: None})()

    async def go():
        h, url = Http(), "http://cache-test/x"
        a = await main._fetch_origin_cached(h, url)
        b = await main._fetch_origin_cached(h, url)
        c = await main._fetch_origin_cached(h, url, 0.0)
        d = await main._fetch_origin_cached(h, url)
        # Two at once share one request.
        e = await asyncio.gather(*(main._fetch_origin_cached(h, url, 0.0) for _ in range(2)))
        return a, b, c, d, e
    assert asyncio.run(go()) == ("1", "1", "2", "2", ["3", "3"])
    main._origin_cache.pop("http://cache-test/x"), main._origin_locks.pop("http://cache-test/x")
