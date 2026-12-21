import React, { useEffect, useRef, useState } from "react";
import { Link } from "react-router-dom";
import { API_BASE, api } from "./api.js";
import { Card, CardHeader, EmptyState, Field, InlineAlert, MetricTile, SegmentedControl, Spinner, cx } from "./components/ui";
import { humanize } from "./lib/format.js";

export const RANGES = [
  { value: 1, label: "1 h" }, { value: 6, label: "6 h" },
  { value: 24, label: "24 h" }, { value: 168, label: "7 days" },
];

export const OUTCOME = {
  aired: { label: "Aired", chip: "chip-clean" },
  partial: { label: "Partly aired", chip: "chip-violet" },
  not_aired: { label: "Not aired", chip: "chip-pink" },
  dropped: { label: "Dropped", chip: "chip-pink" },
  scheduled: { label: "Scheduled", chip: "chip-blue" },
  on_air: { label: "On air", chip: "chip-clean" },
};
// The as-run log is what went out; upcoming overlays are one click away.
export const AS_RUN_FILTERS = [
  { value: "ran", label: "Ran", test: (r) => ["aired", "partial", "on_air"].includes(r.outcome) },
  { value: "problems", label: "Problems", test: (r) => ["partial", "not_aired", "dropped"].includes(r.outcome) },
  { value: "upcoming", label: "Upcoming", test: (r) => r.outcome === "scheduled" },
  { value: "all", label: "All", test: () => true },
];
const SEVERITY = { error: "chip-pink", warning: "chip-violet", info: "chip-neutral" };
const KIND = { skip: "Missed segment", not_aired: "Never aired", dropped: "Dropped", cut_short: "Cut short",
               transcode_failed: "Transcode failed" };

export function fmtDuration(s) {
  if (s == null) return "—";
  s = Math.round(s);
  if (s < 60) return `${s}s`;
  const m = Math.floor(s / 60);
  if (m < 60) return `${m}m ${String(s % 60).padStart(2, "0")}s`;
  return `${Math.floor(m / 60)}h ${String(m % 60).padStart(2, "0")}m`;
}
export function fmtWhen(iso) {
  if (!iso) return "—";
  const d = new Date(iso);
  return new Date().toDateString() === d.toDateString() ? d.toLocaleTimeString() : d.toLocaleString();
}
const pct = (x) => (x == null ? "—" : `${(x * 100).toFixed(x >= 0.995 ? 0 : 1)}`);
const typeName = (t) => String(t || "").replace(/_/g, " ");

export function useDashboard(channelId, hours, live = true) {
  const [data, setData] = useState(null);
  const [err, setErr] = useState(null);
  useEffect(() => {
    let alive = true;
    const tick = () => api.dashboard(channelId, hours)
      .then((d) => { if (alive) { setData(d); setErr(null); } })
      .catch((e) => alive && setErr(e.message));
    setData(null);
    tick();
    const t = live ? setInterval(tick, 15000) : null;
    return () => { alive = false; if (t) clearInterval(t); };
  }, [channelId, hours, live]);
  return [data, err];
}

/** Per-channel tracking: what aired, who received it, what went wrong. */
export default function Dashboard({ channel, onChannel }) {
  const [hours, setHours] = useState(24);
  const [data, err] = useDashboard(channel.id, hours);
  const [proof, setProof] = useState(null);
  const [filter, setFilter] = useState("ran");
  useEffect(() => {
    if (!proof) return undefined;
    const onKey = (e) => { if (e.key === "Escape") setProof(null); };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [proof]);

  if (err && !data) return <InlineAlert tone="error">{err}</InlineAlert>;
  if (!data) return <div className="flex justify-center py-16"><Spinner label="Loading dashboard" /></div>;
  const t = data.totals;
  const daily = hours > 48;

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center gap-3">
        <SegmentedControl options={RANGES} value={hours} onChange={setHours} ariaLabel="Period" />
        <span className="text-small text-ink-muted">since {fmtWhen(data.since)}</span>
        <div className="ml-auto flex gap-2">
          <a className="btn-ghost btn-sm" href={api.asRunCsvUrl(channel.id, hours)}>Export as-run CSV</a>
          <Link className="btn-ghost btn-sm" to={`/channel/${channel.id}/report?hours=${hours}`} target="_blank">Printable report ↗</Link>
        </div>
      </div>

      <div className="grid grid-cols-2 gap-3 md:grid-cols-4 xl:grid-cols-8">
        <MetricTile label="Overlays aired" value={t.aired} note={t.partial ? `${t.partial} partly` : null} tone="clean" />
        <MetricTile label="On air" value={fmtDuration(t.on_air_seconds)} />
        <MetricTile label="Impressions" value={t.impressions} note="viewer × overlay" />
        <MetricTile label="Unique viewers" value={t.unique_viewers} />
        <MetricTile label="Delivered" value={pct(t.delivery_rate)} suffix={t.delivery_rate == null ? null : "%"}
                    note={`${t.segments_aired} of ${t.segments_aired + t.segments_skipped} segments`}
                    tone={t.delivery_rate != null && t.delivery_rate < 0.95 ? "pink" : "default"} />
        <MetricTile label="Not aired" value={t.not_aired} tone={t.not_aired ? "pink" : "default"}
                    note={t.dropped ? `${t.dropped} dropped` : null} />
        <MetricTile label="Delayed by ads" value={t.delayed_by_ads} />
        <MetricTile label="Ad breaks" value={t.ad_breaks} note={t.ad_seconds ? fmtDuration(t.ad_seconds) : null} />
      </div>

      <div className="grid gap-4 lg:grid-cols-2">
        <Card>
          <CardHeader title={`Overlays aired per ${daily ? "day" : "hour"}`} subtitle="Counted when an overlay first reaches viewers" />
          <div className="px-5 pb-4"><BarChart points={data.series} field="aired" daily={daily} unit="overlays" /></div>
        </Card>
        <Card>
          <CardHeader title={`Overlay segments delivered per ${daily ? "day" : "hour"}`} subtitle="Overlaid segment files fetched by players" />
          <div className="px-5 pb-4"><BarChart points={data.series} field="requests" daily={daily} unit="segments" /></div>
        </Card>
      </div>

      <div className="space-y-4">
        <Card className="min-w-0">
          <CardHeader title="As-run log" subtitle="What actually went out, against what was scheduled"
                      actions={<SegmentedControl options={AS_RUN_FILTERS.map((f) => ({ value: f.value, label: `${f.label} · ${data.as_run.filter(f.test).length}` }))}
                                                 value={filter} onChange={setFilter} ariaLabel="Show" />} />
          <AsRunTable rows={data.as_run.filter(AS_RUN_FILTERS.find((f) => f.value === filter).test)} onProof={setProof} />
        </Card>
        <div className="grid min-w-0 gap-4 lg:grid-cols-2">
          <Card className="min-w-0 self-start">
            <CardHeader title="By overlay type" />
            {Object.keys(data.by_type).length === 0 ? (
              <><div className="card-divider" /><EmptyState title="Nothing aired in this period" /></>
            ) : (
              <table className="table">
                <thead><tr><th>Type</th><th className="text-right">Aired</th><th className="text-right">On air</th><th className="text-right">Impressions</th></tr></thead>
                <tbody>
                  {Object.entries(data.by_type).sort((a, b) => b[1].aired - a[1].aired).map(([k, v]) => (
                    <tr key={k}>
                      <td className="font-semibold capitalize">{typeName(k)}</td>
                      <td className="mono text-right">{v.aired}</td>
                      <td className="mono text-right">{fmtDuration(v.on_air_seconds)}</td>
                      <td className="mono text-right">{v.impressions}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
          </Card>
          <Card className="min-w-0">
            <CardHeader title="Alerts" subtitle={`${data.alerts.length}${data.alerts.length >= 200 ? "+" : ""} in this period`} />
            <AlertList alerts={data.alerts} />
            <div className="card-divider" />
            <WebhookSetting channel={channel} onChannel={onChannel} />
          </Card>
        </div>
      </div>

      {proof && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-ink/60 p-6" role="dialog" aria-label="Proof of air"
             onClick={() => setProof(null)}>
          <figure className="relative max-w-4xl rounded-card bg-white p-3 shadow-lg" onClick={(e) => e.stopPropagation()}>
            <button type="button" className="btn-ghost btn-sm absolute right-4 top-4" onClick={() => setProof(null)}>Close</button>
            <img className="w-full rounded-[6px]" src={api.proofUrl(proof.overlay_id)} alt="Frame from the aired segment" />
            <figcaption className="mt-2 text-small text-ink-muted">
              <span className="capitalize">{typeName(proof.overlay_type)}</span> · aired {fmtWhen(proof.aired_from)} · frame from the transcoded segment viewers received
            </figcaption>
          </figure>
        </div>
      )}
    </div>
  );
}

export function AsRunTable({ rows, onProof, print = false }) {
  if (!rows.length) return <><div className="card-divider" /><EmptyState title="Nothing in this period" /></>;
  return (
    <div className={cx("overflow-x-auto", !print && "max-h-[560px] overflow-y-auto")}>
      <table className="table">
        <thead>
          <tr><th>Outcome</th><th>Overlay</th><th>Scheduled</th><th>Aired</th>
            <th className="text-right">On air</th><th className="text-right">Viewers</th><th>Proof</th></tr>
        </thead>
        <tbody>
          {rows.map((r) => {
            const o = OUTCOME[r.outcome] || { label: r.outcome, chip: "chip-neutral" };
            return (
              <tr key={r.overlay_id}>
                <td><span className={o.chip}>{o.label}</span></td>
                <td className="min-w-[15rem]">
                  <div className="font-semibold capitalize">{typeName(r.overlay_type)}</div>
                  <div className="text-micro text-ink-muted">
                    {[r.asset_name, r.rule_name && `rule: ${r.rule_name}`, r.replay_of && "replay", r.deleted && "deleted"].filter(Boolean).join(" · ")}
                  </div>
                  {r.note && (() => {
                    const text = humanize(`${r.note.event.replace("_", " ")}: ${r.note.reason}`);
                    return <div className={cx("max-w-[24rem] text-micro text-ink-muted", !print && "line-clamp-2")} title={text}>{text}</div>;
                  })()}
                </td>
                <td className="mono whitespace-nowrap text-small text-ink-muted">{r.scheduled_start ? fmtWhen(r.scheduled_start) : "—"}</td>
                <td className="mono whitespace-nowrap text-small">
                  {r.aired_from ? `${fmtWhen(r.aired_from)} → ${new Date(r.aired_to).toLocaleTimeString()}` : "—"}
                  {r.segments_skipped > 0 && <div className="text-micro text-pink-600">{r.segments_skipped} segment{r.segments_skipped > 1 ? "s" : ""} missed</div>}
                </td>
                <td className="mono text-right">{r.on_air_seconds ? fmtDuration(r.on_air_seconds) : "—"}</td>
                <td className="mono text-right">{r.viewers || "—"}</td>
                <td>
                  {r.proof ? (
                    print
                      ? <img className="h-12 w-20 rounded-[3px] object-cover" src={api.proofUrl(r.overlay_id)} alt="Proof frame" />
                      : <button type="button" className="block" onClick={() => onProof?.(r)} aria-label="Show proof frame">
                          <img className="h-9 w-16 rounded-[3px] object-cover ring-1 ring-surface-line hover:ring-brand-600" src={api.proofUrl(r.overlay_id)} alt="" loading="lazy" />
                        </button>
                  ) : <span className="text-ink-faint">—</span>}
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}

export function AlertList({ alerts }) {
  if (!alerts.length) return <><div className="card-divider" /><EmptyState title="No alerts" detail="Missed segments, overlays that never aired and failed transcodes show up here." /></>;
  return (
    <ul className="max-h-[360px] divide-y divide-surface-line overflow-auto">
      {alerts.map((a, i) => (
        <li key={i} className="px-5 py-2.5 text-small">
          <div className="flex items-center gap-2">
            <span className={SEVERITY[a.severity] || "chip-neutral"}>{KIND[a.kind] || a.kind}</span>
            <span className="mono text-micro text-ink-muted">{fmtWhen(a.at)}</span>
          </div>
          <p className="mt-1 text-ink-soft">{humanize(a.message)}</p>
        </li>
      ))}
    </ul>
  );
}

function WebhookSetting({ channel, onChannel }) {
  const [url, setUrl] = useState(channel.alert_webhook_url || "");
  const [msg, setMsg] = useState(null);
  async function save() {
    try {
      onChannel(await api.updateChannel(channel.id, { alert_webhook_url: url }));
      setMsg({ tone: "clean", text: url ? "Alerts will be posted to this URL." : "Webhook removed." });
    } catch (e) { setMsg({ tone: "error", text: e.message }); }
  }
  return (
    <div className="space-y-2 px-5 py-4">
      <Field label="Alert webhook" htmlFor="wh-url" hint="Each alert is POSTed here as JSON (e.g. a Slack or Teams incoming webhook relay).">
        <div className="flex gap-2">
          <input id="wh-url" className="input" type="url" placeholder="https://…" value={url} onChange={(e) => setUrl(e.target.value)} />
          <button className="btn-ghost btn-sm" disabled={url === (channel.alert_webhook_url || "")} onClick={save}>Save</button>
        </div>
      </Field>
      {msg && <InlineAlert tone={msg.tone}>{msg.text}</InlineAlert>}
    </div>
  );
}

/** One series, one hue, bars anchored to a zero baseline; hover shows the value. */
export function BarChart({ points, field, daily, unit, height = 150, print = false }) {
  const wrap = useRef(null);
  const [w, setW] = useState(520);
  const [hover, setHover] = useState(null);
  useEffect(() => {
    if (!wrap.current) return undefined;
    const ro = new ResizeObserver(([e]) => setW(Math.max(240, e.contentRect.width)));
    ro.observe(wrap.current);
    return () => ro.disconnect();
  }, []);
  const max = Math.max(1, ...points.map((p) => p[field]));
  const nice = niceMax(max);
  const left = 34, bottom = 20, top = 8;
  const plotW = w - left - 4, plotH = height - bottom - top;
  const slot = plotW / Math.max(1, points.length);
  const barW = Math.max(2, Math.min(28, slot - 2));
  const label = (p) => {
    const d = new Date(p.t);
    return daily ? d.toLocaleDateString([], { month: "short", day: "numeric" })
                 : d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  };
  const every = Math.ceil(points.length / Math.max(1, Math.floor(plotW / 56)));
  const y = (v) => top + plotH - (v / nice) * plotH;

  if (points.every((p) => !p[field])) {
    return <div ref={wrap} className="flex h-[150px] items-center justify-center text-small text-ink-muted">No {unit} in this period</div>;
  }
  return (
    <div ref={wrap} className="relative">
      <svg width={w} height={height} role="img" aria-label={`${unit} per ${daily ? "day" : "hour"}`}>
        {[0, 0.5, 1].map((f) => (
          <g key={f}>
            <line x1={left} x2={w - 4} y1={y(nice * f)} y2={y(nice * f)} stroke="currentColor" className="text-surface-line" strokeWidth="1" />
            <text x={left - 6} y={y(nice * f) + 3} textAnchor="end" className="fill-ink-muted text-[10px]">{Math.round(nice * f)}</text>
          </g>
        ))}
        {points.map((p, i) => {
          const v = p[field];
          const x = left + i * slot + (slot - barW) / 2;
          const h = Math.max(0, (v / nice) * plotH);
          const r = Math.min(4, barW / 2, h);
          return (
            <g key={p.t} onMouseEnter={() => setHover({ i, x: x + barW / 2 })} onMouseLeave={() => setHover(null)}>
              <rect x={left + i * slot} y={top} width={slot} height={plotH} fill="transparent" />
              {v > 0 && (
                <path className={hover?.i === i ? "fill-brand-500" : "fill-brand-600"}
                      d={`M${x},${y(0)} V${y(v) + r} Q${x},${y(v)} ${x + r},${y(v)} H${x + barW - r} Q${x + barW},${y(v)} ${x + barW},${y(v) + r} V${y(0)} Z`} />
              )}
              {i % every === 0 && (
                <text x={left + i * slot + slot / 2} y={height - 5} textAnchor="middle" className="fill-ink-muted text-[10px]">{label(p)}</text>
              )}
            </g>
          );
        })}
      </svg>
      {hover && !print && (
        <div className="pointer-events-none absolute top-0 z-10 -translate-x-1/2 whitespace-nowrap rounded-[6px] bg-ink px-2 py-1 text-micro text-white shadow"
             style={{ left: hover.x }}>
          {label(points[hover.i])} · <b>{points[hover.i][field]}</b> {unit}
        </div>
      )}
    </div>
  );
}

function niceMax(v) {
  const p = 10 ** Math.floor(Math.log10(v));
  for (const m of [1, 2, 5, 10]) if (m * p >= v) return m * p;
  return 10 * p;
}

export { API_BASE };
