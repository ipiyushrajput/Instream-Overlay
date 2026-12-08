import React, { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { api } from "../api.js";
import { PageBody, PageHeader } from "../components/layout/PageHeader";
import { Card, CardHeader, EmptyState, LiveChip, MetricTile, Spinner } from "../components/ui";

/* Overlay types take their colour from the system spectrum: blue orients, violet is
   secondary emphasis, pink marks intervention. Chips are the kit's own. */
const TYPE_CHIP = { lband: "chip-blue", top_band: "chip-violet", bottom_band: "chip-clean", pip: "chip-pink" };

function fmt(iso) { if (!iso) return "—"; try { return new Date(iso).toLocaleString(); } catch { return iso; } }

/** A small figure inside a channel card: the MetricTile type scale without its card. */
function Stat({ label, value, small }) {
  return (
    <div className="min-w-0 rounded-tile border border-surface-line bg-surface-raised px-3 py-2.5">
      <p className="label truncate">{label}</p>
      <p className={small ? "mt-1 truncate text-small text-ink" : "mt-1 font-mono text-section tabular-nums text-ink"}
         title={typeof value === "string" ? value : undefined}>{value}</p>
    </div>
  );
}

export default function Insights() {
  const [rows, setRows] = useState([]);
  const [loading, setLoading] = useState(true);

  async function refresh() {
    try { setRows(await api.insights()); } catch { /* */ } finally { setLoading(false); }
  }
  useEffect(() => { refresh(); const i = setInterval(refresh, 6000); return () => clearInterval(i); }, []);

  const totals = rows.reduce((a, r) => ({
    sessions: a.sessions + (r.sessions?.total || 0),
    delivered: a.delivered + (r.overlays?.delivered || 0),
    segments: a.segments + (r.overlays?.total_segments || 0),
  }), { sessions: 0, delivered: 0, segments: 0 });

  return (
    <div>
      <PageHeader title="Insights"
                  subtitle="Viewer sessions and overlay delivery, per channel."
                  actions={<button className="btn-ghost btn-sm" onClick={refresh}>Refresh</button>} />
      <PageBody>
        <div className="grid grid-cols-2 gap-3 xl:grid-cols-4">
          <MetricTile label="Channels" value={rows.length} />
          <MetricTile label="Viewer sessions" value={totals.sessions} tone="blue" />
          <MetricTile label="Overlays delivered" value={totals.delivered} tone="clean" />
          <MetricTile label="Overlay segments on air" value={totals.segments} tone="violet" />
        </div>

        {loading && <div className="flex justify-center py-10"><Spinner label="Loading insights" /></div>}
        {!loading && rows.length === 0 && (
          <Card><EmptyState title="No channels yet" detail="Register one to start collecting insights." /></Card>
        )}

        {rows.map((r) => {
          const types = Object.entries(r.overlays?.by_type || {});
          const stopped = r.status === "stopped";
          return (
            <Card key={r.channel_id}>
              <CardHeader
                title={<Link className="text-brand-600 hover:underline" to={`/channel/${r.channel_id}`}>{r.name}</Link>}
                subtitle={r.codec ? r.codec.toUpperCase() : undefined}
                actions={<LiveChip label={stopped ? "Stopped" : "Active"} live={!stopped} />} />
              <div className="card-divider" />
              <div className="card-pad space-y-4">
                <div className="grid grid-cols-2 gap-2 md:grid-cols-4 xl:grid-cols-7">
                  <Stat label="Sessions" value={r.sessions?.total || 0} />
                  <Stat label="First seen" value={fmt(r.sessions?.first)} small />
                  <Stat label="Last seen" value={fmt(r.sessions?.last)} small />
                  <Stat label="Scheduled" value={r.overlays?.scheduled || 0} />
                  <Stat label="Delivered" value={r.overlays?.delivered || 0} />
                  <Stat label="Completed" value={r.overlays?.completed || 0} />
                  <Stat label="Segments on air" value={r.overlays?.total_segments || 0} />
                </div>

                {types.length > 0 && (
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="label">By overlay type</span>
                    {types.map(([t, e]) => (
                      <span className={TYPE_CHIP[t] || "chip-neutral"} key={t}>
                        {t.replace("_", " ")} · {e.delivered} delivered · {e.segments} seg
                      </span>
                    ))}
                  </div>
                )}

                {r.sessions?.recent?.length > 0 && (
                  <details className="rounded-tile border border-surface-line">
                    <summary className="cursor-pointer px-4 py-2.5 text-small font-semibold text-ink-soft">
                      {r.sessions.recent.length} recent session(s)
                    </summary>
                    <div className="overflow-x-auto border-t border-surface-line">
                      <table className="table">
                        <thead><tr><th>Started</th><th>Session (uid)</th><th>IP</th><th>User agent</th></tr></thead>
                        <tbody>
                          {r.sessions.recent.map((s) => (
                            <tr key={s.uid}>
                              <td className="whitespace-nowrap text-small">{fmt(s.session_start)}</td>
                              <td className="mono">{s.uid?.slice(0, 12)}</td>
                              <td className="mono">{s.remote_ip}</td>
                              <td className="max-w-[360px] truncate text-small text-ink-muted" title={s.user_agent}>{s.user_agent}</td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                  </details>
                )}
              </div>
            </Card>
          );
        })}
      </PageBody>
    </div>
  );
}
