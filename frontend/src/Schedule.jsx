import React, { useEffect, useMemo, useRef, useState } from "react";
import { api } from "./api.js";
import { Card, CardHeader, InlineAlert, SegmentedControl, cx } from "./components/ui";
import { humanize } from "./lib/format.js";

const SQUEEZE = new Set(["lband", "rband", "top_band", "bottom_band", "pip", "double_box"]);
const RANGES = [
  { value: 15, label: "15 min" }, { value: 60, label: "1 h" },
  { value: 180, label: "3 h" }, { value: 720, label: "12 h" }, { value: 1440, label: "24 h" },
];
const ROW_H = 34;
const typeName = (t) => String(t || "").replace(/_/g, " ");
const t0 = (iso) => new Date(iso).getTime();

/** Pack overlapping items into rows (greedy by start). */
function pack(items) {
  const ends = [];
  return items.map((it) => {
    let r = ends.findIndex((e) => e <= it.s);
    if (r < 0) { r = ends.length; ends.push(it.e); } else ends[r] = it.e;
    return { ...it, row: r };
  });
}

function tickStep(spanMin) {
  if (spanMin <= 20) return 1;
  if (spanMin <= 70) return 5;
  if (spanMin <= 200) return 15;
  if (spanMin <= 800) return 60;
  return 120;
}

/** A calendar of the channel's overlays: drag an upcoming one to move it. */
export default function Schedule({ channelId, overlays, breaks, status, onChange, onLog }) {
  const [span, setSpan] = useState(60);                 // minutes shown
  const [anchor, setAnchor] = useState(null);           // left edge (ms); null = follow now
  const [now, setNow] = useState(Date.now());
  const [drag, setDrag] = useState(null);               // {id, dx, startX}
  const [msg, setMsg] = useState(null);
  const [width, setWidth] = useState(900);
  const wrap = useRef(null);

  useEffect(() => { const t = setInterval(() => setNow(Date.now()), 1000); return () => clearInterval(t); }, []);
  useEffect(() => {
    if (!wrap.current) return undefined;
    const ro = new ResizeObserver(([e]) => setWidth(Math.max(400, e.contentRect.width)));
    ro.observe(wrap.current);
    return () => ro.disconnect();
  }, []);

  const left = anchor ?? now - span * 60000 * 0.15;
  const right = left + span * 60000;
  const pxPerMs = width / (right - left);
  const x = (ms) => (ms - left) * pxPerMs;
  const outEdge = status?.output_edge_pdt ? t0(status.output_edge_pdt) : null;
  const earliest = status?.earliest_start_pdt ? t0(status.earliest_start_pdt) : null;
  // The output edge is what viewers see; the wall clock runs a little ahead of it.
  const streamNow = outEdge ? outEdge + (now - (status?._at || now)) : now;

  const items = useMemo(() => overlays
    .filter((o) => o.outcome !== "dropped")
    .map((o) => ({ ...o, s: t0(o.start_pdt), e: t0(o.end_pdt) }))
    .filter((o) => o.e > left && o.s < right)
    .sort((a, b) => a.s - b.s), [overlays, left, right]);
  const squeezes = pack(items.filter((o) => SQUEEZE.has(o.overlay_type)));
  const graphics = pack(items.filter((o) => !SQUEEZE.has(o.overlay_type)));
  const gRows = Math.max(1, ...graphics.map((g) => g.row + 1));
  const sRows = Math.max(1, ...squeezes.map((g) => g.row + 1));
  const ads = (breaks || []).map((b) => ({ ...b, s: t0(b.start), e: b.end ? t0(b.end) : now + 60000 }))
    .filter((b) => b.e > left && b.s < right);

  const movable = (o) => o.status === "scheduled" && earliest != null && o.s > earliest;
  const snapMs = span <= 60 ? 1000 : span <= 180 ? 5000 : 15000;
  const shift = (o) => (drag?.id === o.id ? Math.round(drag.dx / pxPerMs / snapMs) * snapMs : 0);

  // Live clash check while dragging: a squeeze may not overlap another squeeze.
  let clash = null;
  if (drag) {
    const o = items.find((i) => i.id === drag.id);
    if (o) {
      const s = o.s + shift(o), e = o.e + shift(o);
      if (SQUEEZE.has(o.overlay_type)) {
        clash = items.find((x2) => x2.id !== o.id && SQUEEZE.has(x2.overlay_type) && x2.s < e && x2.e > s) || null;
      }
      if (!clash && earliest && s < earliest) clash = { tooEarly: true };
      if (!clash) clash = ads.find((b) => b.s < e && b.e > s) ? { inBreak: true } : null;
    }
  }

  function onDown(e, o) {
    if (!movable(o)) return;
    e.currentTarget.setPointerCapture(e.pointerId);
    setDrag({ id: o.id, dx: 0, startX: e.clientX });
    setMsg(null);
  }
  function onMove(e) {
    if (drag) setDrag((d) => ({ ...d, dx: e.clientX - d.startX }));
  }
  async function onUp(o) {
    if (!drag || drag.id !== o.id) return;
    const ms = shift(o);
    setDrag(null);
    if (Math.abs(ms) < 1000) return;
    const start = new Date(o.s + ms);
    try {
      const u = await api.updateOverlay(o.id, { start_pdt: start.toISOString() });
      onLog?.(`moved ${typeName(o.overlay_type)} to ${new Date(u.start_pdt).toLocaleTimeString()}`);
      setMsg({ tone: "clean", text: `Moved to ${new Date(u.start_pdt).toLocaleTimeString()}.` });
      onChange?.();
    } catch (err) {
      setMsg({ tone: "error", text: err.message });
    }
  }

  const step = tickStep(span) * 60000;
  const ticks = [];
  for (let t = Math.ceil(left / step) * step; t < right; t += step) ticks.push(t);
  const fmtTick = (t) => new Date(t).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });

  const block = (o) => {
    const dx = shift(o) * pxPerMs;
    const w = Math.max(6, (o.e - o.s) * pxPerMs);
    const isDrag = drag?.id === o.id;
    const tone = o.status === "active" ? "bg-spectrum text-white"
      : o.status === "scheduled" ? "bg-brand-600 text-white"
      : o.status === "expired" ? "bg-pink-100 text-pink-700"
      : "bg-surface-sunken text-ink-muted";
    return (
      <div key={o.id}
           className={cx("absolute flex items-center overflow-hidden whitespace-nowrap rounded-[6px] px-1.5 text-[11px] font-semibold capitalize",
             tone, movable(o) ? "cursor-grab touch-none" : "cursor-default",
             isDrag && (clash ? "ring-2 ring-pink-500" : "ring-2 ring-brand-300"), isDrag && "z-10 cursor-grabbing opacity-90")}
           style={{ left: x(o.s) + dx, width: w, top: o.row * ROW_H + 4, height: ROW_H - 8 }}
           title={`${typeName(o.overlay_type)} · ${new Date(o.s).toLocaleTimeString()} – ${new Date(o.e).toLocaleTimeString()} · ${o.status}${movable(o) ? " · drag to move" : ""}`}
           onPointerDown={(e) => onDown(e, o)} onPointerMove={onMove} onPointerUp={() => onUp(o)}
           onPointerCancel={() => setDrag(null)}>
        {w > 40 && <span className="truncate">{typeName(o.overlay_type)}{o.rule_id ? " · auto" : ""}</span>}
      </div>
    );
  };

  const lane = (label, rows, children, hint) => (
    <div className="flex border-t border-surface-line">
      <div className="w-28 shrink-0 px-3 py-2 text-micro font-semibold uppercase tracking-[0.06em] text-ink-muted">
        {label}{hint && <div className="mt-0.5 font-normal normal-case tracking-normal">{hint}</div>}
      </div>
      <div className="relative flex-1 overflow-hidden" style={{ height: rows * ROW_H }}>{children}</div>
    </div>
  );

  return (
    <Card>
      <CardHeader title="Schedule" subtitle="Every overlay on this channel by stream time. Drag an upcoming overlay to move it."
                  actions={
                    <div className="flex flex-wrap items-center gap-2">
                      <SegmentedControl options={RANGES} value={span} onChange={setSpan} ariaLabel="Zoom" />
                      <button className="btn-ghost btn-sm" aria-label="Earlier" onClick={() => setAnchor(left - span * 60000 * 0.5)}>←</button>
                      <button className="btn-ghost btn-sm" onClick={() => setAnchor(null)} disabled={anchor == null}>Now</button>
                      <button className="btn-ghost btn-sm" aria-label="Later" onClick={() => setAnchor(left + span * 60000 * 0.5)}>→</button>
                    </div>
                  } />
      <div className="px-5 pb-4">
        {drag && clash && (
          <InlineAlert tone="warn">
            {clash.tooEarly ? "Too soon: that start can no longer be transcoded in time."
              : clash.inBreak ? "That lands in an ad break; it will be delayed until the break ends."
              : `Clashes with the ${typeName(clash.overlay_type)} at ${new Date(clash.s).toLocaleTimeString()}: only one squeeze layout can be on air at a time.`}
          </InlineAlert>
        )}
        {msg && !drag && <InlineAlert tone={msg.tone}>{humanize(msg.text)}</InlineAlert>}
        <div className="mt-3 overflow-hidden rounded-card border border-surface-line">
          <div className="flex">
            <div className="w-28 shrink-0" />
            <div ref={wrap} className="relative h-7 flex-1">
              {ticks.filter((t) => x(t) > 22 && x(t) < width - 26).map((t) => (
                <span key={t} className="absolute top-1.5 -translate-x-1/2 font-mono text-[10px] text-ink-muted" style={{ left: x(t) }}>{fmtTick(t)}</span>
              ))}
            </div>
          </div>
          <div className="relative">
            {lane("Squeeze", sRows, squeezes.map(block), "one at a time")}
            {lane("Graphics", gRows, graphics.map(block), "can stack")}
            {lane("Ad breaks", 1, ads.map((b) => (
              <div key={b.id} className="tl-ad absolute" title={`Ad break · ${b.source}`}
                   style={{ left: x(b.s), width: Math.max(3, (b.e - b.s) * pxPerMs), top: 4, height: ROW_H - 8 }}>
                {(b.e - b.s) * pxPerMs > 24 && <span>AD</span>}
              </div>
            )))}
            {/* Guides: grid lines, what viewers see now, and the earliest movable start. */}
            <div className="pointer-events-none absolute inset-y-0 left-28 right-0">
              {ticks.map((t) => <div key={t} className="absolute inset-y-0 w-px bg-surface-line/70" style={{ left: x(t) }} />)}
              {earliest && <div className="absolute inset-y-0 w-px border-l border-dashed border-violet-500" style={{ left: x(earliest) }} title="Earliest start that can still be transcoded" />}
              <div className="absolute inset-y-0 w-0.5 bg-pink-500" style={{ left: x(streamNow) }} title="On air now" />
            </div>
          </div>
        </div>
        <div className="mt-2 flex flex-wrap gap-4 text-micro text-ink-muted">
          <span><span className="mr-1 inline-block h-2.5 w-2.5 rounded-sm bg-brand-600 align-middle" />Upcoming (drag to move)</span>
          <span><span className="mr-1 inline-block h-2.5 w-2.5 rounded-sm bg-spectrum align-middle" />On air</span>
          <span><span className="mr-1 inline-block h-2.5 w-2.5 rounded-sm bg-surface-sunken align-middle ring-1 ring-surface-line" />Done</span>
          <span><span className="mr-1 inline-block h-0.5 w-3 bg-pink-500 align-middle" />On air now</span>
          <span><span className="mr-1 inline-block h-3 w-0 border-l border-dashed border-violet-500 align-middle" />Earliest movable start</span>
        </div>
      </div>
    </Card>
  );
}
