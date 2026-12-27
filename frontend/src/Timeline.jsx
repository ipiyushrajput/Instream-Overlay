import React, { useEffect, useRef, useState } from "react";
import { Card, CardHeader } from "./components/ui";

// "DVR scrubber with live window". Tracks the REAL viewer playhead
// (hls.playingDate from the output player), shows the latency band up to the
// LIVE edge, and places each overlay as a block with a live countdown
// ("appears in 0:08" -> "ON AIR 0:12 left"). Smooth via requestAnimationFrame,
// interpolating between the (sparse) clock/status updates at 1x wall-time.
function parse(d) {
  if (d == null) return null;
  const t = d instanceof Date ? d.getTime() : Date.parse(d);
  return Number.isNaN(t) ? null : t;
}
function fmtClock(ms) { return ms == null ? "-" : new Date(ms).toLocaleTimeString(); }
function fmtDur(s) {
  s = Math.max(0, Math.round(s));
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
}
const clampPos = (p) => Math.max(0, Math.min(100, p));
// Label position on the axis: lane 0 or 1; centred, or pinned to an edge near the ends.
function markStyle(p, lane) {
  const top = lane ? 20 : 0;
  if (p < 15) return { left: `${Math.max(0, p)}%`, top, transform: "none" };
  if (p > 85) return { right: `${Math.max(0, 100 - p)}%`, top, transform: "none" };
  return { left: `${p}%`, top, transform: "translateX(-50%)" };
}

export default function Timeline({ playheadPdt, liveEdgePdt, bufferSeconds = 0, overlays = [], adBreaks = [], stopped = false, adsUnread = false }) {
  const phRef = useRef({ val: null, at: 0 });
  const liveRef = useRef({ val: null, at: 0 });
  const [, setTick] = useState(0);

  useEffect(() => {
    const v = parse(playheadPdt);
    if (v != null) phRef.current = { val: v, at: performance.now() };
  }, [playheadPdt]);
  useEffect(() => {
    const v = parse(liveEdgePdt);
    if (v != null) liveRef.current = { val: v, at: performance.now() };
  }, [liveEdgePdt]);

  useEffect(() => {
    let raf;
    const loop = () => { setTick((t) => (t + 1) % 1e6); raf = requestAnimationFrame(loop); };
    raf = requestAnimationFrame(loop);
    return () => cancelAnimationFrame(raf);
  }, []);

  const perf = performance.now();
  const liveNow = liveRef.current.val != null ? liveRef.current.val + (perf - liveRef.current.at) : null;
  let phNow = phRef.current.val != null ? phRef.current.val + (perf - phRef.current.at) : null;
  let estimated = false;
  if (phNow == null && liveNow != null) { phNow = liveNow - (bufferSeconds + 6) * 1000; estimated = true; }

  if (stopped) {
    return (
      <Card>
        <CardHeader title="Live timeline" subtitle="Stopped" />
      </Card>
    );
  }
  const unread = adsUnread && <span className="chip-pink">Ad breaks not being read</span>;
  if (phNow == null && liveNow == null) {
    return (
      <Card>
        <CardHeader title="Live timeline" subtitle="Waiting for the player…" actions={unread} />
      </Card>
    );
  }

  const ovs = overlays.map((o) => ({ ...o, s: parse(o.start_pdt), e: parse(o.end_pdt) }))
    .filter((o) => o.s != null && o.e != null);
  const upcoming = ovs.filter((o) => o.e > phNow - 4000).sort((a, b) => a.s - b.s);
  const next = upcoming.find((o) => phNow >= o.s && phNow < o.e) || upcoming.find((o) => o.s > phNow) || null;

  // Show at most a few minutes ahead, so one far-off overlay doesn't squeeze the rest.
  const right = Math.min(Math.max(liveNow ?? phNow, ...upcoming.map((o) => o.e), phNow) + 6000,
                         phNow + 180000);
  const left = phNow - 12000;
  const span = Math.max(30000, right - left);
  const pos = (t) => clampPos(((t - left) / span) * 100);
  // Open breaks (no CUE-IN yet) run to the right edge.
  // An open break (no CUE-IN yet) is drawn to its assumed end: at most 10 minutes.
  const ads = adBreaks.map((b) => {
    const s = parse(b.start);
    return { ...b, s, e: parse(b.end) ?? parse(b.effective_end) ?? (s == null ? null : s + 600000) };
  })
    .filter((b) => b.s != null && b.e > left && b.s < right);
  const inAd = ads.find((b) => phNow >= b.s && phNow < b.e);

  // Overlays can stack (a logo over a band), so overlapping blocks get their own
  // row instead of drawing over each other: greedy interval packing, at most 3 rows.
  const laneEnd = [];
  const lanes = new Map();
  for (const o of upcoming) {
    let l = laneEnd.findIndex((e) => e <= o.s);
    if (l < 0) { l = laneEnd.length; laneEnd.push(o.e); } else laneEnd[l] = o.e;
    lanes.set(o.id, Math.min(l, 2));
  }
  const nLanes = Math.max(1, Math.min(3, laneEnd.length));
  const laneH = nLanes === 1 ? 24 : Math.floor(40 / nLanes);
  const laneTop = (l) => (nLanes === 1 ? 26 : 18 + l * (laneH + 2));

  const behindLive = liveNow != null ? Math.max(0, (liveNow - phNow) / 1000) : null;
  let cd = null;
  if (next) {
    if (phNow < next.s) cd = { kind: "upcoming", secs: (next.s - phNow) / 1000 };
    else if (phNow < next.e) cd = { kind: "onair", secs: (next.e - phNow) / 1000 };
  }

  return (
    <Card>
      <CardHeader
        title="Live timeline"
        actions={
          <div className="flex items-center gap-2 text-small text-ink-muted">
            {behindLive != null && (
              <span>behind live <b className="font-mono font-semibold tabular-nums text-ink">{fmtDur(behindLive)}</b></span>
            )}
            {estimated && <span className="text-violet-500">· estimated</span>}
            {unread}
            {inAd && <span className="chip-pink">in ad break</span>}
          </div>
        }
      />
      <div className="px-5 pb-4">
        <div className="tl-track">
          <div className="tl-rail" />
          <div className="tl-played" style={{ left: 0, width: `${pos(phNow)}%` }} />
          {liveNow != null && liveNow > phNow &&
            <div className="tl-latency" style={{ left: `${pos(phNow)}%`, width: `${pos(liveNow) - pos(phNow)}%` }} />}
          {ads.map((b) => (
            <div key={b.id} className="tl-ad" title={`Ad break · ${b.source}`}
                 style={{ left: `${pos(b.s)}%`, width: `${Math.max(1, pos(b.e) - pos(b.s))}%` }}>
              <span>AD</span>
            </div>
          ))}
          {upcoming.map((o) => {
            const active = phNow >= o.s && phNow < o.e;
            return (
              <div key={o.id} className={`tl-ev ${active ? "tl-ev-on" : ""}`}
                   title={`${o.overlay_type.replace("_", " ")} · ${fmtClock(o.s)} - ${fmtClock(o.e)}`}
                   style={{ left: `${pos(o.s)}%`, width: `${Math.max(2, pos(o.e) - pos(o.s))}%`,
                            top: laneTop(lanes.get(o.id) || 0), height: laneH }}>
                {laneH >= 12 && <span>{o.overlay_type.replace("_", " ")}</span>}
              </div>
            );
          })}
          {liveNow != null &&
            <div className="tl-live" style={{ left: `${pos(liveNow)}%` }}>
              <span className="tl-live-lbl">● LIVE</span>
            </div>}
          <div className="tl-play" style={{ left: `${pos(phNow)}%` }} />
        </div>

        {/* Two lanes so labels can never draw over each other: the playhead on top,
            the next overlay below. Near either end a label aligns to that edge
            instead of centring, so it never spills out of the card. */}
        <div className="tl-axis">
          <span className="tl-mark font-mono tabular-nums text-ink" style={markStyle(pos(phNow), 0)}>
            now {fmtClock(phNow)}
            {cd?.kind === "onair" && <span className="text-pink-600"> · ON AIR {fmtDur(cd.secs)} left</span>}
          </span>
          {next && cd?.kind === "upcoming" &&
            <span className="tl-mark text-clean-600" style={markStyle(pos((next.s + next.e) / 2), 1)}>
              {next.overlay_type.replace("_", " ")} appears in {fmtDur(cd.secs)}
            </span>}
        </div>

        {upcoming.length === 0 &&
          <p className="mt-2 text-small text-ink-muted">No overlays scheduled</p>}
      </div>
    </Card>
  );
}
