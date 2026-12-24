#!/usr/bin/env python3
"""Local multi-variant LIVE HLS origin simulator.

Stands in for the real CloudFront origin (which is blocked by this environment's
egress policy) so the whole overlay pipeline is testable end-to-end here.

It runs ffmpeg to produce a 3-variant live HLS (720p/480p/360p) with
EXT-X-PROGRAM-DATE-TIME, then serves the output directory over HTTP with CORS.

    python tools/gen_origin.py --port 8100 --dir /tmp/origin
    python tools/gen_origin.py --port 8100 --ads 10:4     # ad break every 10 segments, 4 long

Master playlist: http://107.109.131.68:8100/master.m3u8

With ``--ads EVERY:LENGTH`` the variant playlists are rewritten as they are served to
carry ad-break markers: a break of LENGTH segments every EVERY segments. Each break
uses the next marker style in turn, so one run exercises every style the backend
reads (CUE-OUT with a duration + CONT + CUE-IN, bare CUE-OUT + CUE-IN, DATERANGE
with SCTE-35 hex, SPLICEPOINT-SCTE35 base64, EXT-X-SCTE35, OATCLS + CONT).
"""
from __future__ import annotations

import argparse
import functools
import http.server
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "backend"))
from app import scte35  # noqa: E402

SEG_S = 6.0
STYLES = ["cue_duration", "cue_bare", "daterange", "splicepoint", "scte35", "oatcls",
          # Harder ones: two breaks in a row, ads signalled inside a break, and a break
          # that runs longer than its CUE-OUT said.
          "back_to_back", "nested", "overrun"]


def build_ffmpeg_cmd(out: Path) -> list[str]:
    return [
        "ffmpeg", "-hide_banner", "-loglevel", "warning", "-re",
        # Synthetic video with a moving pattern + timestamp, and a tone.
        "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=30",
        "-f", "lavfi", "-i", "sine=frequency=600:sample_rate=48000",
        "-map", "0:v", "-map", "1:a",
        "-map", "0:v", "-map", "1:a",
        "-map", "0:v", "-map", "1:a",
        "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
        "-profile:v", "high", "-level", "3.1",
        "-g", "30", "-keyint_min", "30", "-sc_threshold", "0",
        "-c:a", "aac", "-ar", "48000", "-b:a", "128k",
        "-s:v:0", "1280x720", "-b:v:0", "3000k", "-maxrate:v:0", "3000k", "-bufsize:v:0", "6000k",
        "-s:v:1", "854x480", "-b:v:1", "1200k", "-maxrate:v:1", "1200k", "-bufsize:v:1", "2400k",
        "-s:v:2", "640x360", "-b:v:2", "700k", "-maxrate:v:2", "700k", "-bufsize:v:2", "1400k",
        "-f", "hls", "-hls_time", "6", "-hls_list_size", "6",
        "-hls_flags", "delete_segments+program_date_time+independent_segments",
        "-hls_segment_filename", str(out / "v%v" / "seg_%05d.ts"),
        "-master_pl_name", "master.m3u8",
        "-var_stream_map", "v:0,a:0 v:1,a:1 v:2,a:2",
        str(out / "v%v" / "index.m3u8"),
    ]


def _break_tags(style: str, k: int, pos: int, length: int, pdt: str | None) -> list[str]:
    """Marker lines for the segment at position ``pos`` (0-based; ``length`` means
    the first segment after the break) of break number ``k``."""
    dur = length * SEG_S
    elapsed = pos * SEG_S
    first, after = pos == 0, pos == length
    if style == "cue_duration":
        if first:
            return [f"#EXT-X-CUE-OUT:{dur:.3f}"]
        if after:
            return ["#EXT-X-CUE-IN"]
        return [f"#EXT-X-CUE-OUT-CONT:ElapsedTime={elapsed:.3f},Duration={dur:.3f}"]
    if style == "cue_bare":
        return ["#EXT-X-CUE-OUT"] if first else (["#EXT-X-CUE-IN"] if after else [])
    if style == "daterange":
        if first:
            cue = scte35.hex0x(scte35.encode_splice_insert(True, dur, event_id=1000 + k))
            return [f'#EXT-X-DATERANGE:ID="ad-{k}",START-DATE="{pdt}",PLANNED-DURATION={dur:.3f},'
                    f"SCTE35-OUT={cue}"]
        if after:
            cue = scte35.hex0x(scte35.encode_splice_insert(False, event_id=1000 + k))
            return [f'#EXT-X-DATERANGE:ID="ad-{k}",START-DATE="{pdt}",SCTE35-IN={cue}']
        return []
    if style == "splicepoint":
        if first:
            return ["#EXT-X-SPLICEPOINT-SCTE35:" + scte35.b64(
                scte35.encode_time_signal(0x34, dur, event_id=2000 + k))]
        if after:
            return ["#EXT-X-SPLICEPOINT-SCTE35:" + scte35.b64(
                scte35.encode_time_signal(0x35, None, event_id=2000 + k))]
        return []
    if style == "scte35":
        cue = scte35.b64(scte35.encode_splice_insert(True, dur, event_id=3000 + k))
        if first:
            return [f'#EXT-X-SCTE35:CUE="{cue}",ID="{3000 + k}",CUE-OUT=YES,DURATION={dur:.3f}']
        if after:
            return [f'#EXT-X-SCTE35:CUE="{scte35.b64(scte35.encode_splice_insert(False, event_id=3000 + k))}",'
                    f'ID="{3000 + k}",CUE-IN=YES']
        return [f'#EXT-X-SCTE35:CUE="{cue}",ID="{3000 + k}",CUE-OUT=CONT,'
                f"DURATION={dur:.3f},ELAPSED={elapsed:.3f}"]
    if style == "back_to_back":
        half = max(1, length // 2)
        n, at = (half, pos) if pos < half else (length - half, pos - half)
        end = ["#EXT-X-CUE-IN"] if pos in (half, length) else []
        if after:
            return end
        return end + ([f"#EXT-X-CUE-OUT:{n * SEG_S:.3f}"] if at == 0 else
                      [f"#EXT-X-CUE-OUT-CONT:ElapsedTime={at * SEG_S:.3f},Duration={n * SEG_S:.3f}"])
    if style == "nested":
        ad = lambda t, d=None: "#EXT-OATCLS-SCTE35:" + scte35.b64(  # noqa: E731
            scte35.encode_time_signal(t, d, event_id=5000 + k))
        if after:
            return [ad(0x31), ad(0x23)]
        return ([ad(0x22, dur)] if first else [ad(0x31)]) + [ad(0x30, SEG_S)]
    if style == "overrun":
        return (["#EXT-X-CUE-OUT:3"] if first else ["#EXT-X-CUE-IN"] if after
                else ["#EXT-X-CUE-OUT-CONT"])
    # oatcls
    cue = scte35.b64(scte35.encode_splice_insert(True, dur, event_id=4000 + k))
    if first:
        return ["#EXT-OATCLS-SCTE35:" + cue, f"#EXT-X-CUE-OUT:{dur:.3f}"]
    if after:
        return ["#EXT-X-CUE-IN"]
    return [f"#EXT-X-CUE-OUT-CONT:{elapsed:.3f}/{dur:.3f},SCTE35={cue}"]


_SEG_RE = re.compile(r"seg_(\d+)\.ts$")


def inject_ads(text: str, every: int, length: int) -> str:
    """Insert ad markers into a live media playlist served from disk."""
    lines = text.splitlines()
    out: list[str] = []
    pending: list[str] = []
    pdt = None
    for line in lines:
        if line.startswith("#EXT-X-PROGRAM-DATE-TIME:"):
            pdt = line.split(":", 1)[1]
        m = _SEG_RE.search(line) if not line.startswith("#") else None
        if m:
            seq = int(m.group(1))
            k, pos = divmod(seq, every)
            # Breaks start a few segments into each cycle, never at seq 0.
            pos -= every - length - 1
            if 0 <= pos <= length:
                style = STYLES[k % len(STYLES)]
                tags = _break_tags(style, k, pos, length, pdt)
                # Markers go before the segment's EXTINF/PDT block.
                at = len(out) - len(pending)
                out[at:at] = tags
            pending = []
            out.append(line)
            continue
        if line.startswith(("#EXTINF", "#EXT-X-PROGRAM-DATE-TIME", "#EXT-X-DISCONTINUITY")):
            pending.append(line)
        out.append(line)
    return "\n".join(out) + "\n"


class CORSHandler(http.server.SimpleHTTPRequestHandler):
    ads: tuple | None = None

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if self.ads and re.fullmatch(r"/v\d+/index\.m3u8", path):
            f = Path(self.directory) / path.lstrip("/")
            try:
                body = inject_ads(f.read_text(), *self.ads).encode()
            except OSError:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/vnd.apple.mpegurl")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        super().do_GET()

    def end_headers(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Cache-Control", "no-cache")
        super().end_headers()

    def log_message(self, *args):  # quieter
        pass


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8100)
    ap.add_argument("--dir", default=str(Path(tempfile.gettempdir()) / "instream-origin"))
    ap.add_argument("--ads", default="", help="EVERY:LENGTH in segments, e.g. 10:4")
    args = ap.parse_args()
    if args.ads:
        every, length = (int(x) for x in args.ads.split(":"))
        if not 0 < length < every - 1:
            print("--ads needs 0 < LENGTH < EVERY - 1", file=sys.stderr)
            return 2
        CORSHandler.ads = (every, length)

    if not shutil.which("ffmpeg"):
        print("ffmpeg not found on PATH", file=sys.stderr)
        return 1

    out = Path(args.dir)
    if out.exists():
        shutil.rmtree(out)
    for v in ("v0", "v1", "v2"):
        (out / v).mkdir(parents=True, exist_ok=True)

    ff = subprocess.Popen(build_ffmpeg_cmd(out))

    handler = functools.partial(CORSHandler, directory=str(out))
    httpd = http.server.ThreadingHTTPServer(("0.0.0.0", args.port), handler)
    print(f"Origin serving http://107.109.131.68:{args.port}/master.m3u8 (dir={out})")

    def shutdown(*_):
        ff.terminate()
        httpd.shutdown()

    signal.signal(signal.SIGINT, shutdown)
    signal.signal(signal.SIGTERM, shutdown)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    ff.wait()
    httpd.shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
