import React, { useEffect, useState } from "react";
import { useParams, useSearchParams } from "react-router-dom";
import { api } from "../api.js";
import { Spinner } from "../components/ui";
import { AlertList, AsRunTable, BarChart, fmtDuration, fmtWhen, useDashboard } from "../Dashboard.jsx";

/** A print-ready delivery report for one channel (opened from the dashboard). */
export default function Report() {
  const { id } = useParams();
  const [params] = useSearchParams();
  const hours = Number(params.get("hours")) || 24;
  const [data, err] = useDashboard(id, hours, false);
  const [printed, setPrinted] = useState(false);
  useEffect(() => { document.title = data ? `Delivery report · ${data.name}` : "Delivery report"; }, [data]);

  if (err) return <p className="p-8 text-pink-600">{err}</p>;
  if (!data) return <div className="flex justify-center py-16"><Spinner label="Building report" /></div>;
  const t = data.totals;
  const daily = hours > 48;
  const facts = [
    ["Overlays aired", `${t.aired}${t.partial ? ` (${t.partial} partly)` : ""}`],
    ["Time on air", fmtDuration(t.on_air_seconds)],
    ["Impressions", t.impressions], ["Unique viewers", t.unique_viewers],
    ["Segments delivered", `${t.segments_aired} of ${t.segments_aired + t.segments_skipped}`],
    ["Not aired / dropped", `${t.not_aired} / ${t.dropped}`],
    ["Delayed by ad breaks", t.delayed_by_ads], ["Ad breaks", `${t.ad_breaks} (${fmtDuration(t.ad_seconds)})`],
  ];
  return (
    <div className="report mx-auto max-w-[1000px] space-y-6 bg-surface p-8 text-ink">
      <header className="flex items-start justify-between gap-4 border-b border-surface-line pb-4">
        <div>
          <p className="label">TV Plus STUDIO · Delivery report</p>
          <h1 className="text-page font-semibold">{data.name}</h1>
          <p className="text-small text-ink-muted">{fmtWhen(data.since)} - {fmtWhen(data.now)} · times in {Intl.DateTimeFormat().resolvedOptions().timeZone}</p>
        </div>
        <button className="btn-primary btn-sm print:hidden" onClick={() => { setPrinted(true); window.print(); }}>
          {printed ? "Print again" : "Print / save as PDF"}
        </button>
      </header>
      <section className="grid grid-cols-2 gap-x-8 gap-y-2 md:grid-cols-4">
        {facts.map(([k, v]) => (
          <div key={k}><p className="label">{k}</p><p className="font-mono text-section">{v}</p></div>
        ))}
      </section>
      <section className="grid gap-6 md:grid-cols-2">
        <div><h2 className="mb-2 font-semibold">Overlays aired per {daily ? "day" : "hour"}</h2>
          <BarChart points={data.series} field="aired" daily={daily} unit="overlays" print /></div>
        <div><h2 className="mb-2 font-semibold">Segments delivered per {daily ? "day" : "hour"}</h2>
          <BarChart points={data.series} field="requests" daily={daily} unit="segments" print /></div>
      </section>
      <section><h2 className="mb-2 font-semibold">As-run log</h2><AsRunTable rows={data.as_run.filter((r) => r.outcome !== "scheduled")} print /></section>
      <section><h2 className="mb-2 font-semibold">Alerts</h2><AlertList alerts={data.alerts} /></section>
      <p className="text-micro text-ink-faint">Impressions count each viewer session that received at least one overlaid segment of an overlay. Generated {new Date().toLocaleString()}.</p>
    </div>
  );
}
