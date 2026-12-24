"""Ad-break detection: every HLS ad-marker style, and the rules that combine them.

The payloads at the top are AWS MediaTailor's own examples (hls-ad-markers guide), so
the decoder is checked against the real world, not only against our own encoder."""
from datetime import datetime, timedelta, timezone

from app import scte35
from app.adbreaks import BreakTracker, parse_marker
from app.manifest import MediaPlaylist, MediaSegment

AWS_OUT = "/DA9AAAAAAAAAP/wBQb+uYbZqwAnAiVDVUVJAAAKqX//AAEjW4AMEU1EU05CMDAxMTMyMjE5M19ONAAAmXz5JA=="
AWS_IN = "/DA4AAAAAAAAAP/wBQb+tTeaawAiAiBDVUVJAAAKqH+/DBFNRFNOQjAwMTEzMjIxOTJfTjUAAIiGK1s="
T0 = datetime(2026, 12, 21, 12, 0, 0, tzinfo=timezone.utc)


# --- SCTE-35 ---------------------------------------------------------------------

def test_aws_splicepoint_payloads_decode():
    out = scte35.decode(AWS_OUT)
    assert out.command == scte35.TIME_SIGNAL
    seg = out.segmentations[0]
    assert seg.type_id == 0x34 and seg.duration_s == 212.16 and seg.upid.endswith("193_N")
    assert out.cue() == ("out", 212.16)
    assert scte35.decode(AWS_IN).cue() == ("in", None)


def test_encoder_round_trips_in_base64_and_hex():
    for data, want in ((scte35.encode_splice_insert(True, 30.0), ("out", 30.0)),
                       (scte35.encode_splice_insert(False), ("in", None)),
                       (scte35.encode_time_signal(0x30, 15.0, upid="AD"), ("out", 15.0)),
                       (scte35.encode_time_signal(0x31), ("in", None))):
        assert scte35.cue_of(scte35.b64(data)) == want
        assert scte35.cue_of(scte35.hex0x(data)) == want
        assert scte35._crc32_mpeg2(data) == 0  # MPEG-2 CRC over section + CRC is 0


def test_program_boundaries_are_not_ad_breaks():
    assert scte35.cue_of(scte35.b64(scte35.encode_time_signal(0x10, 1800.0))) == (None, None)


def test_garbage_never_raises():
    for junk in ("0xF", "", "not base64 at all!", "/DA="):
        assert scte35.cue_of(junk) == (None, None)


# --- each marker style ------------------------------------------------------------

def test_marker_styles():
    cases = {
        "#EXT-X-CUE-OUT:30.000": ("out", 30.0),
        "#EXT-X-CUE-OUT:DURATION=120": ("out", 120.0),
        "#EXT-X-CUE-OUT": ("out", None),
        "#EXT-X-CUE-OUT-CONT:ElapsedTime=5.005,Duration=30": ("cont", 30.0),
        "#EXT-X-CUE-OUT-CONT:10/30": ("cont", 30.0),
        "#EXT-X-CUE-IN": ("in", None),
        f"#EXT-X-SPLICEPOINT-SCTE35:{AWS_OUT}": ("out", 212.16),
        f"#EXT-X-SPLICEPOINT-SCTE35:{AWS_IN}": ("in", None),
        f'#EXT-X-SCTE35:CUE="{AWS_OUT}",CUE-OUT=YES,ID="9"': ("out", 212.16),
        '#EXT-X-SCTE35:CUE-OUT=CONT,DURATION=60,ELAPSED=12': ("cont", 60.0),
        '#EXT-X-SCTE35:CUE-IN=YES,ID="9"': ("in", None),
        f"#EXT-OATCLS-SCTE35:{scte35.b64(scte35.encode_splice_insert(True, 45.0))}": ("out", 45.0),
        '#EXT-X-DATERANGE:ID="splice-6FFFFFF0",START-DATE="2019-01T00:15:00Z\\",DURATION=60.000,SCTE35-OUT=0xF': ("out", 60.0),
        '#EXT-X-DATERANGE:ID="splice-6FFFFFF0",START-DATE="2019-01T00:15:00Z\\",SCTE35-IN=0xF': ("in", None),
        f'#EXT-X-DATERANGE:ID="x",SCTE35-OUT={scte35.hex0x(scte35.encode_time_signal(0x34, 90.0))}': ("out", 90.0),
        '#EXT-X-DATERANGE:ID="ad1",CLASS="com.apple.hls.interstitial",START-DATE="2026-12-21T12:00:00Z",DURATION=15': ("out", 15.0),
    }
    for line, (kind, duration) in cases.items():
        m = parse_marker(line)
        assert m is not None, line
        assert (m.kind, m.duration) == (kind, duration), line


def test_non_ad_tags_are_ignored():
    for line in ("#EXT-X-ASSET:GENRE=CV,CAID=12345678", "#EXT-X-DISCONTINUITY",
                 '#EXT-X-DATERANGE:ID="chapter",START-DATE="2026-12-21T12:00:00Z"',
                 "#EXT-X-KEY:METHOD=NONE"):
        assert parse_marker(line) is None


# --- the tracker --------------------------------------------------------------------

def playlist(first_seq, tags_by_seq, n=10, dur=6.0, start=T0):
    pl = MediaPlaylist(target_duration=6, media_sequence=first_seq)
    for i in range(n):
        seq = first_seq + i
        pl.segments.append(MediaSegment(
            uri=f"s{seq}.ts", duration=dur, seq=seq,
            pdt=(start + timedelta(seconds=(seq) * dur)).isoformat(),
            tags=list(tags_by_seq.get(seq, []))))
    return pl


def test_cue_out_with_duration_then_cue_in():
    tr = BreakTracker("ch")
    tr.ingest(playlist(0, {3: ["#EXT-X-CUE-OUT:30.000"], 8: ["#EXT-X-CUE-IN"]}))
    (b,) = tr.breaks
    assert b.start == T0 + timedelta(seconds=18)
    assert b.end == T0 + timedelta(seconds=48)  # CUE-IN at 48 s agrees with the duration


def test_an_in_beats_the_duration_and_the_longer_duration_wins():
    tr = BreakTracker("ch")
    tr.ingest(playlist(0, {2: ["#EXT-X-CUE-OUT:60"], 5: ["#EXT-X-CUE-IN"]}))
    assert tr.breaks[0].end == T0 + timedelta(seconds=30)   # IN before the 60 s ran out
    tr2 = BreakTracker("ch")
    tr2.ingest(playlist(0, {2: ["#EXT-X-CUE-OUT:12", "#EXT-X-CUE-OUT:DURATION=30"]}))
    assert tr2.breaks[0].end == T0 + timedelta(seconds=42)  # two sources: the later end


def test_open_break_waits_for_cue_in_and_is_capped_meanwhile():
    tr = BreakTracker("ch", max_open=120)
    tr.ingest(playlist(0, {2: ["#EXT-X-CUE-OUT"]}))
    b = tr.breaks[0]
    assert b.open and b.effective_end() == b.start + timedelta(seconds=120)
    tr.ingest(playlist(3, {9: ["#EXT-X-CUE-IN"]}))
    assert not b.open and b.end == T0 + timedelta(seconds=54)


def test_cont_recovers_a_break_whose_start_scrolled_out():
    """Joining mid-break: only CUE-OUT-CONT lines are in the window."""
    tr = BreakTracker("ch")
    tr.ingest(playlist(10, {10: ["#EXT-X-CUE-OUT-CONT:ElapsedTime=12,Duration=30"],
                            11: ["#EXT-X-CUE-OUT-CONT:ElapsedTime=18,Duration=30"]}))
    (b,) = tr.breaks
    assert b.start == T0 + timedelta(seconds=60 - 12)
    assert b.end == b.start + timedelta(seconds=30)


def test_daterange_pairs_by_id_and_splicepoint_in_closes_the_open_break():
    tr = BreakTracker("ch")
    tr.ingest(playlist(0, {
        1: ['#EXT-X-DATERANGE:ID="a",SCTE35-OUT=0xF'],
        4: ['#EXT-X-DATERANGE:ID="a",SCTE35-IN=0xF'],
        6: [f"#EXT-X-SPLICEPOINT-SCTE35:{scte35.b64(scte35.encode_time_signal(0x34, upid='E1'))}"],
        8: [f"#EXT-X-SPLICEPOINT-SCTE35:{scte35.b64(scte35.encode_time_signal(0x35, upid='E0'))}"],
    }))
    a, b = tr.breaks
    assert (a.start, a.end) == (T0 + timedelta(seconds=6), T0 + timedelta(seconds=24))
    # The IN carries a different UPID than the OUT (as AWS's examples do): it still
    # closes the break that is open.
    assert (b.start, b.end) == (T0 + timedelta(seconds=36), T0 + timedelta(seconds=48))


def test_reloading_the_same_playlist_changes_nothing():
    tr = BreakTracker("ch")
    pl = playlist(0, {2: ["#EXT-X-CUE-OUT:30"], 7: ["#EXT-X-CUE-IN"]})
    assert tr.ingest(pl)
    assert tr.ingest(pl) == []
    assert len(tr.breaks) == 1


def test_overlap_queries():
    tr = BreakTracker("ch")
    tr.ingest(playlist(0, {2: ["#EXT-X-CUE-OUT:30"]}))
    assert tr.first_overlapping(T0, T0 + timedelta(seconds=13)) is not None
    assert tr.first_overlapping(T0, T0 + timedelta(seconds=12)) is None   # touches only
    assert tr.covering(T0 + timedelta(seconds=41)) is not None
    assert tr.covering(T0 + timedelta(seconds=42)) is None
