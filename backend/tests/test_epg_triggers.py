"""XMLTV parsing and the non-cadence rule triggers."""
from datetime import datetime, timezone

from app import epg

XML = """<?xml version="1.0"?>
<tv>
  <channel id="news.tvplus"><display-name>TV Plus News</display-name></channel>
  <channel id="kids.tvplus"><display-name>Kids</display-name></channel>
  <programme start="20261221120000 +0000" stop="20261221123000 +0000" channel="news.tvplus"><title>Noon News</title></programme>
  <programme start="20261221180000 +0530" stop="20261221183000 +0530" channel="news.tvplus"><title>Evening News</title></programme>
  <programme start="20261221123000 +0000" channel="kids.tvplus"><title>Cartoons</title></programme>
  <programme start="bad" channel="kids.tvplus"><title>Broken</title></programme>
</tv>"""


def test_parse_guide_and_offsets():
    g = epg.parse(XML)
    assert g.channels == {"news.tvplus": "TV Plus News", "kids.tvplus": "Kids"}
    assert [p.title for p in g.programmes] == ["Noon News", "Evening News", "Cartoons"]
    # 18:00 +0530 is 12:30 UTC
    assert g.programmes[1].start == datetime(2026, 12, 21, 12, 30, tzinfo=timezone.utc)


def test_title_match_is_case_insensitive_substring():
    g = epg.parse(XML)
    news = [p for p in g.programmes if epg.matches(p, "news.tvplus", "news")]
    assert len(news) == 2
    assert not [p for p in g.programmes if epg.matches(p, "news.tvplus", "cartoon")]
    assert len([p for p in g.programmes if epg.matches(p, "kids.tvplus", None)]) == 1


def test_parse_time_formats():
    assert epg.parse_time("20261221120000") == datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc)
    assert epg.parse_time("202612211200 -0100") == datetime(2026, 12, 21, 13, 0, tzinfo=timezone.utc)
    assert epg.parse_time("nope") is None
