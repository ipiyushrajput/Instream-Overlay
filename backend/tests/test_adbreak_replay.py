"""Ad breaks as origins really signal them, played as a rolling live playlist.

Each case gives the tags per segment and the true breaks. At every step the segment at the
live edge has to be judged right, and so has the finished picture, also when the service is
restarted at any point and picks its breaks up from the database."""
from datetime import datetime, timedelta, timezone

import pytest

from app import scte35 as S
from app.adbreaks import AdBreak, BreakTracker, parse_markers
from app.manifest import parse_media

T = datetime(2026, 12, 24, 12, 0, tzinfo=timezone.utc)
WIN = 10


def text(tags, last, win=WIN, pdt=True):
    out = ["#EXTM3U", "#EXT-X-TARGETDURATION:6", f"#EXT-X-MEDIA-SEQUENCE:{last - win + 1}"]
    for s in range(last - win + 1, last + 1):
        out += tags.get(s, [])
        if pdt:
            out.append(f"#EXT-X-PROGRAM-DATE-TIME:{(T + timedelta(seconds=6 * s)).isoformat()}")
        out += ["#EXTINF:6.0,", f"s{s}.ts"]
    return "\n".join(out)


def mid(s):
    return T + timedelta(seconds=6 * s + 3)


def play(tags, total, restart=None, tr=None):
    """(tracker, {segment: judged in a break when it was the newest})"""
    tr, live = tr or BreakTracker("c"), {}
    for last in range(WIN - 1, total):
        if last == restart:                       # saved in whole seconds, as MySQL does
            fresh = BreakTracker("c")
            fresh.breaks = [AdBreak(id=b.id, start=b.start.replace(microsecond=0),
                                    end=b.end and b.end.replace(microsecond=0), source=b.source,
                                    planned_duration=b.planned_duration, closed_by=b.closed_by)
                            for b in tr.breaks]
            fresh._n = len(fresh.breaks)
            tr = fresh
        pl = parse_media(text(tags, last), "http://o/")
        tr.ingest(pl)
        assert tr.ingest(pl) == []                # reading it again changes nothing
        live[last] = tr.covering(mid(last)) is not None
    return tr, live


def span(b):
    return round((b.start - T).total_seconds()), round((b.effective_end() - T).total_seconds())


def cont(first, last, dur=None, style="e/d"):
    """CUE-OUT-CONT on segments first+1..last-1 of a break that began at ``first``."""
    out = {}
    for s in range(first + 1, last):
        e = (s - first) * 6
        out[s] = [{"bare": "#EXT-X-CUE-OUT-CONT", "e/d": f"#EXT-X-CUE-OUT-CONT:{e}/{dur}",
                   "attrs": f"#EXT-X-CUE-OUT-CONT:ElapsedTime={e}.0,Duration={dur}"}[style]]
    return out


def scte(*cues):
    return ["#EXT-OATCLS-SCTE35:" + S.b64(S.encode_time_signal(ty, d)) for ty, d in cues]


OUT, IN = "#EXT-X-CUE-OUT", "#EXT-X-CUE-IN"
CASES = {
    "plain": ({20: [f"{OUT}:60"], **cont(20, 30, 60), 30: [IN]}, [(120, 180)]),
    "back to back": ({20: [f"{OUT}:30"], 25: [IN, f"{OUT}:60"], 35: [IN]}, [(120, 150), (150, 210)]),
    "back to back, attributes on every segment": (
        {20: [f"{OUT}:90"], **cont(20, 35, 90, "attrs"), 35: [IN, f"{OUT}:90"],
         **cont(35, 50, 90, "attrs"), 50: [IN]}, [(120, 210), (210, 300)]),
    "back to back, second OUT lost": (
        {20: [f"{OUT}:90"], **cont(20, 35, 90, "attrs"), 35: [IN],
         **cont(35, 50, 90, "attrs"), 50: [IN]}, None),
    "one OUT per ad": ({20: [f"{OUT}:30"], 25: [f"{OUT}:30"], 30: [f"{OUT}:30"], 35: [IN]}, [(120, 210)]),
    "longer than declared": ({20: [f"{OUT}:30"], **cont(20, 35, 90), 35: [IN]}, [(120, 210)]),
    "longer than declared, CONT repeats the wrong length": (
        {20: [f"{OUT}:30"], **cont(20, 35, 30), 35: [IN]}, [(120, 210)]),
    "nonsense length, then bare CONT": ({20: [f"{OUT}:0"], **cont(20, 35, style="bare"), 35: [IN]}, [(120, 210)]),
    "length shorter than a segment": ({20: [f"{OUT}:4"], **cont(20, 35, style="bare"), 35: [IN]}, [(120, 210)]),
    "ad inside a break": ({20: [f"{OUT}:90"], 25: [f"{OUT}:30"], 35: [IN]}, [(120, 210)]),
    "OUT repeated on every segment": (
        {**{s: [f"{OUT}:90"] for s in range(20, 35)}, 35: [IN]}, [(120, 210)]),
    "SCTE break with ads inside": (
        {20: scte((0x22, 90), (0x30, 30)), 25: scte((0x31, None), (0x30, 60)),
         35: scte((0x31, None), (0x23, None))}, [(120, 210)]),
    "CUE-OUT with SCTE ad ends inside": (
        {20: [f"{OUT}:90"], 25: scte((0x31, None)), 30: scte((0x33, None)), 35: [IN]}, [(120, 210)]),
    "over ten minutes, no length": ({20: [OUT], **cont(20, 140, style="bare"), 140: [IN]}, [(120, 840)]),
    "ends early": ({20: [f"{OUT}:120"], **cont(20, 28, 120), 28: [IN]}, [(120, 168)]),
    "nested DATERANGE": (
        {20: ['#EXT-X-DATERANGE:ID="brk",SCTE35-OUT=0xF,PLANNED-DURATION=90',
              '#EXT-X-DATERANGE:ID="ad1",SCTE35-OUT=0xF,PLANNED-DURATION=30'],
         25: ['#EXT-X-DATERANGE:ID="ad1",SCTE35-IN=0xF'],
         35: ['#EXT-X-DATERANGE:ID="brk",SCTE35-IN=0xF']}, [(120, 210)]),
}


@pytest.mark.parametrize("name", CASES)
def test_every_segment_is_judged_right(name):
    tags, truth = CASES[name]
    total = max(tags) + 15
    want = truth or [(120, 300)]
    inside = {s: any(a <= 6 * s + 3 < b for a, b in want) for s in range(total)}
    points = [None, *range(WIN, total, 1 if total < 80 else 9)]
    for restart in points:
        tr, live = play(tags, total, restart)
        gone = restart is not None and restart - WIN > 20     # its OUT may have scrolled out
        wrong = [s for s in live if live[s] != inside[s]]
        # A second OUT that is lost cannot be known before the next segment says so.
        assert wrong in ([], [35]) if truth is None else wrong == [], (restart, wrong)
        assert [s for s in range(WIN, total) if (tr.covering(mid(s)) is not None) != inside[s]] == []
        if truth:
            assert [span(b) for b in tr.breaks] == truth, (restart, gone)
        assert len({b.id for b in tr.breaks}) == len(tr.breaks)


def test_late_in_corrects_the_length():
    tr, _ = play({20: [f"{OUT}:30"], 30: [IN]}, 45)
    assert [span(b) for b in tr.breaks] == [(120, 180)]


def test_joining_in_the_middle_of_a_break():
    tr, _ = play(cont(-5, 20, 150, "attrs") | {20: [IN]}, 40)
    assert [span(b) for b in tr.breaks] == [(-30, 120)]
    tr, _ = play({**cont(-5, 20, style="bare"), 20: [IN]}, 40)
    assert [span(b) for b in tr.breaks] == [(0, 120)]
    tr, _ = play({8: [IN]}, 30)                   # nothing but the end is visible
    assert [span(b) for b in tr.breaks] == [(0, 48)]
    tr, _ = play({20: [IN]}, 40)                  # a stray IN long after joining
    assert [span(b) for b in tr.breaks] == [(0, 120)] or tr.breaks == []


def test_lost_in_ends_where_cont_stopped():
    tr, _ = play({20: [OUT], **cont(20, 30, style="bare")}, 50)
    (b,) = tr.breaks
    assert span(b) == (120, 180) and b.closed_by == "CUE-OUT-CONT stopped"


def test_daterange_that_stays_in_the_playlist():
    """Many packagers list a DATERANGE at the top for as long as they like."""
    tag = f'#EXT-X-DATERANGE:ID="a",START-DATE="{(T + timedelta(seconds=120)).isoformat()}",' \
          'PLANNED-DURATION=30,SCTE35-OUT=0xF'
    tr = BreakTracker("c")
    n = 0
    for last in range(21, 1400, 3):
        n += len(tr.ingest(parse_media(text({last - WIN + 1: [tag]}, last), "http://o/")))
        assert len(tr.breaks) <= 1
    assert n == 1 and tr.breaks == []             # reported once, forgotten after two hours


def test_long_run_keeps_history_straight():
    tags = {}
    for base in range(20, 2600, 40):
        tags |= {base: [f"{OUT}:90"], **cont(base, base + 15, 90, "attrs"), base + 15: [IN]}
    tr, seen = BreakTracker("c"), {}
    for last in range(WIN - 1, 2600, 4):
        for b in tr.ingest(parse_media(text(tags, last), "http://o/")):
            seen[b.id] = span(b)
    assert sorted(seen.values()) == [(b * 6, b * 6 + 90) for b in range(20, 2600, 40)]
    assert len(tr.evidence) < 1300


def test_the_origin_restarts_its_numbering():
    tr, _ = play({20: [f"{OUT}:30"], 25: [IN]}, 40)
    later = T + timedelta(hours=1)
    lines = ["#EXT-X-MEDIA-SEQUENCE:20"]
    for i in range(10):
        lines += ([f"{OUT}:30"] if i == 3 else [IN] if i == 8 else []) + [
            f"#EXT-X-PROGRAM-DATE-TIME:{(later + timedelta(seconds=6 * i)).isoformat()}", "#EXTINF:6,", f"{i}.ts"]
    tr.ingest(parse_media("\n".join(lines), "http://o/"))
    assert [span(b) for b in tr.breaks] == [(120, 150), (3618, 3648)]


def test_a_real_manifest():
    """The end of a 92 s break from a live channel; its last segment is 1.5 s long."""
    lines, t = ["#EXT-X-MEDIA-SEQUENCE:89506"], datetime(2026, 12, 23, 10, 56, 41, 996633, timezone.utc)
    e = 30.697323
    cue = "/DBeAAAAAAAAAADAFAUAB4mnf+//JP2wuP4Afoj4AAAAAAA5AjdDVUVJAAAAAX/fAAB+iPgOI1BST0dSQU1fSUQ9IkhFX0x1Y2t5RG9nX1MxMV9FMjBfZW4iIgEB52S/nA=="
    for i in range(11):
        d = 1.468133 if i == 10 else 6.006
        lines += [f"#EXT-X-CUE-OUT-CONT:ElapsedTime={e:.6f},Duration=92.139999,SCTE35={cue}",
                  f"#EXT-X-PROGRAM-DATE-TIME:{t.isoformat()}", f"#EXTINF:{d},", f"{i}.ts"]
        t, e = t + timedelta(seconds=d), e + d
    tr = BreakTracker("c")
    tr.ingest(parse_media("\n".join(lines), "http://o/"))
    (b,) = tr.breaks
    assert b.start.isoformat()[:19] == "2026-12-23T10:56:11" and not b.open
    assert abs((b.end - b.start).total_seconds() - 92.14) < 0.1


# --- reading tags ----------------------------------------------------------------

@pytest.mark.parametrize("line,want", {
    "#EXT-X-CUE-OUT-CONT:8.0/30.0,SCTE35=bad": ("cont", 8, 30),
    "#EXT-X-CUE-OUT-CONT:8/30,CAID=0x1": ("cont", 8, 30),
    "#EXT-X-CUE-OUT-CONT:DURATION=30,ELAPSEDTIME=8": ("cont", 8, 30),
    "#EXT-X-CUE-OUT-CONT:elapsed=8,duration=30": ("cont", 8, 30),
    "#EXT-X-CUE-OUT-CONT: 8 / 30": ("cont", 8, 30),
    "#EXT-X-CUE-OUT-CONT": ("cont", None, None),
    "#EXT-X-CUE-OUT:duration=30": ("out", None, 30),
    "#EXT-X-CUE-OUT:30s": ("out", None, 30),
    "#EXT-X-CUE-OUT:PT1M30.5S": ("out", None, 90.5),
    "#EXT-X-CUE-OUT:00:01:30": ("out", None, 90),
    "#EXT-X-CUE-OUT:nonsense": ("out", None, None),
    "#EXT-X-CUE-OUT:-5": ("out", None, None),
}.items())
def test_spellings(line, want):
    (m,) = parse_markers(line)
    assert (m.kind, m.elapsed, m.duration) == want


def test_one_message_that_ends_one_break_and_starts_the_next():
    info = S.decode(S.encode_time_signal(0x34, 30.0))
    info.segmentations += S.decode(S.encode_time_signal(0x35)).segmentations
    assert [c[0] for c in info.cues()] == ["in", "out"]


def test_unknown_tags_are_reported(caplog):
    tr = BreakTracker("c")
    with caplog.at_level("WARNING"):
        for last in (10, 11):
            tr.ingest(parse_media(text({9: ["#EXT-X-SCTE35-OUT:30"], 8: ["#EXT-X-KEY:METHOD=NONE"],
                                        7: ["#EXT-X-ASSET:CAID=1"], 10: scte((0x10, 60))}, last), "http://o/"))
    assert sum("does not know" in r.message for r in caplog.records) == 1
    assert [(m["tag"][:12], m["read_as"]) for m in tr.markers()] == [
        ("#EXT-X-SCTE3", "not recognised"), ("#EXT-OATCLS-", "not an ad break")]


def test_decimal_playlist_numbers():
    pl = parse_media("#EXTM3U\n#EXT-X-VERSION:3.0\n#EXT-X-TARGETDURATION:6.006\n#EXT-X-MEDIA-SEQUENCE:7\n"
                     "#EXTINF:6,\na.ts", "http://o/")
    assert (pl.version, pl.target_duration, pl.segments[0].seq) == (3, 7, 7)


def test_dates_on_another_clock_are_ignored_when_the_origin_has_none():
    pl = parse_media(text({5: ['#EXT-X-DATERANGE:ID="1",START-DATE="2020-01-01T00:00:00Z",'
                               'DURATION=12,SCTE35-OUT=0xF']}, 9), "http://o/")
    pl.synthetic_pdt = True
    tr = BreakTracker("c")
    tr.ingest(pl)
    assert [span(b) for b in tr.breaks] == [(30, 42)]
