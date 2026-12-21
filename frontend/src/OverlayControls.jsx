import React, { useEffect, useMemo, useState } from "react";
import { Link } from "react-router-dom";
import { api } from "./api.js";
import { Card, CardHeader, Field, InlineAlert, SegmentedControl, cx } from "./components/ui";
import { LOGO_CORNERS } from "./lib/overlayTypes.js";
import { TypeDiagram } from "./pages/Library.jsx";

// Times are entered and shown in the browser's own time zone; the server works in
// stream time (PROGRAM-DATE-TIME), which is an absolute instant, so the two meet in UTC.
export const TZ = Intl.DateTimeFormat().resolvedOptions().timeZone;
const pad = (n) => String(n).padStart(2, "0");
export const toLocalInput = (d) =>
  `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
export const fmtTime = (d) => (d ? d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" }) : "—");

const MODES = [
  { value: "after", label: "After N seconds" },
  { value: "exact", label: "At exact time" },
  { value: "pick", label: "Pick from stream" },
];

export default function OverlayControls({ channelId, playheadPdt, onChange, onLog }) {
  const [types, setTypes] = useState([]);
  const [type, setType] = useState("lband");
  const [assets, setAssets] = useState([]);
  const [assetId, setAssetId] = useState(null);
  const [corner, setCorner] = useState("top_right");
  const [size, setSize] = useState(0.08);
  const [opacity, setOpacity] = useState(1);
  const [mode, setMode] = useState("after");
  const [afterS, setAfterS] = useState(20);
  const [exact, setExact] = useState("");
  const [picked, setPicked] = useState(null);      // {seq, pdt}
  const [pickOffset, setPickOffset] = useState(0);
  const [duration, setDuration] = useState(10);
  const [win, setWin] = useState(null);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState(null);             // {message, earliest?}
  const [ok, setOk] = useState("");

  useEffect(() => { api.overlayTypes().then(setTypes).catch(() => {}); }, []);
  useEffect(() => {
    let alive = true;
    api.listAssets(type).then((list) => {
      if (!alive) return;
      setAssets(list);
      setAssetId((list.find((a) => a.is_default) || list[0] || {}).id || null);
    }).catch(() => {});
    return () => { alive = false; };
  }, [type]);
  useEffect(() => {
    if (!channelId) return undefined;
    let alive = true;
    const tick = () => api.scheduleWindow(channelId).then((w) => alive && setWin(w)).catch(() => {});
    tick();
    const t = setInterval(tick, 4000);
    return () => { alive = false; clearInterval(t); };
  }, [channelId]);

  const earliest = win ? new Date(win.earliest_start_pdt) : null;
  // "Now" for the operator is the frame on screen; before the player has a clock,
  // the newest frame any viewer can be shown (the output edge).
  const anchor = playheadPdt || (win ? new Date(win.output_edge_pdt) : null);

  const start = useMemo(() => {
    if (mode === "after") return anchor ? new Date(anchor.getTime() + Number(afterS) * 1000) : null;
    if (mode === "exact") return exact ? new Date(exact) : null;
    if (picked) return new Date(new Date(picked.pdt).getTime() + Number(pickOffset) * 1000);
    return null;
  }, [mode, anchor, afterS, exact, picked, pickOffset]);
  const end = start ? new Date(start.getTime() + Number(duration) * 1000) : null;
  const tooEarly = start && earliest && start < earliest;

  function useEarliest(iso) {
    const d = new Date(iso || win?.earliest_start_pdt);
    d.setMilliseconds(0);
    d.setSeconds(d.getSeconds() + 1);
    setMode("exact");
    setExact(toLocalInput(d));
    setErr(null);
  }

  async function schedule() {
    setErr(null); setOk("");
    if (!start || Number.isNaN(start.getTime())) { setErr({ message: "Choose when the overlay should start." }); return; }
    if (!(Number(duration) > 0)) { setErr({ message: "The duration must be more than 0 seconds." }); return; }
    const options = type === "logo" ? { corner, size, opacity } : {};
    try {
      setBusy(true);
      const o = await api.createAbsolute({
        channel_id: channelId, overlay_type: type, asset_id: assetId,
        start_pdt: start.toISOString(), end_pdt: end.toISOString(), options,
      });
      onLog?.(`scheduled ${type} at ${fmtTime(new Date(o.start_pdt))}`);
      setOk(`Scheduled for ${fmtTime(new Date(o.start_pdt))} – ${fmtTime(new Date(o.end_pdt))}.`);
      onChange?.();
    } catch (e) {
      setErr({ message: e.message, earliest: e.detail?.earliest_start_pdt });
    } finally { setBusy(false); }
  }

  const tile = (active) => cx(
    "flex flex-col items-center gap-1.5 rounded-tile border p-2 text-micro font-semibold transition-colors duration-150",
    active ? "border-brand-600 bg-brand-50 text-brand-600"
           : "border-surface-line bg-white text-ink-soft hover:border-surface-lineStrong hover:bg-surface-sunken",
  );
  const upcoming = win?.upcoming_segments || [];

  return (
    <Card>
      <CardHeader title="Add overlay" subtitle="Burned into the output; only the covered segments are transcoded" />
      <div className="card-divider" />
      <div className="card-pad space-y-4">
        <div>
          <p className="field-label">Type</p>
          <div className="grid grid-cols-5 gap-2">
            {types.map((t) => (
              <button type="button" key={t.key} className={tile(type === t.key)} onClick={() => setType(t.key)}
                      aria-pressed={type === t.key} title={t.description}>
                <TypeDiagram type={t.key} className="w-full" />
                {t.label}
              </button>
            ))}
          </div>
        </div>

        <div>
          <p className="field-label">Image · from the overlay library</p>
          <div className="grid grid-cols-4 gap-2">
            {assets.map((a) => (
              <button type="button" key={a.id} title={a.name} className={tile(assetId === a.id)}
                      onClick={() => setAssetId(a.id)} aria-pressed={assetId === a.id}>
                <img className="aspect-video w-full rounded-[4px] bg-ink object-contain" src={api.assetUrl(a)} alt={a.name} loading="lazy" />
                <span className="w-full truncate">{a.name}</span>
              </button>
            ))}
          </div>
          <p className="mt-1 text-micro text-ink-muted">Add or change images on the <Link className="text-brand-600 hover:underline" to="/overlays">Overlays</Link> page.</p>
        </div>

        {type === "logo" && (
          <div className="space-y-2 rounded-tile border border-surface-line bg-surface-raised p-3">
            <p className="field-label">Logo position</p>
            <SegmentedControl options={LOGO_CORNERS} value={corner} onChange={setCorner} ariaLabel="Logo corner" />
            <div className="grid grid-cols-2 gap-3">
              <Field label={`Size · ${Math.round(size * 100)} %`} htmlFor="lg-size">
                <input id="lg-size" type="range" min="0.04" max="0.25" step="0.01" value={size} onChange={(e) => setSize(Number(e.target.value))} className="w-full" />
              </Field>
              <Field label={`Opacity · ${Math.round(opacity * 100)} %`} htmlFor="lg-op">
                <input id="lg-op" type="range" min="0.2" max="1" step="0.05" value={opacity} onChange={(e) => setOpacity(Number(e.target.value))} className="w-full" />
              </Field>
            </div>
          </div>
        )}

        <div className="space-y-2">
          <p className="field-label">When</p>
          <SegmentedControl options={MODES} value={mode} onChange={(m) => { setMode(m); setErr(null); }} ariaLabel="Timing" />
          {mode === "after" && (
            <Field label="Seconds after the frame on screen" htmlFor="ov-after"
                   hint={playheadPdt ? "Counted from the output player's current frame." : "The player has not started; counted from the newest frame viewers can be shown."}>
              <input id="ov-after" className="input" type="number" min="0" step="1" value={afterS} onChange={(e) => setAfterS(e.target.value)} />
            </Field>
          )}
          {mode === "exact" && (
            <Field label={`Start · ${TZ}`} htmlFor="ov-exact" hint="Stream time, to the second, in your browser's time zone.">
              <input id="ov-exact" className="input" type="datetime-local" step="1" value={exact}
                     onChange={(e) => setExact(e.target.value)} />
            </Field>
          )}
          {mode === "pick" && (
            <div className="space-y-2">
              <p className="text-micro text-ink-muted">Upcoming segments viewers have not seen yet. Pick one, then the offset into it.</p>
              <div className="flex gap-2 overflow-x-auto pb-1">
                {upcoming.length === 0 && <span className="text-small text-ink-muted">Waiting for the stream…</span>}
                {upcoming.map((s) => (
                  <button type="button" key={s.seq} disabled={!s.selectable}
                          onClick={() => { setPicked(s); setPickOffset(0); }}
                          title={s.selectable ? "" : "Too soon to transcode"}
                          className={cx(tile(picked?.seq === s.seq), "w-28 shrink-0 disabled:cursor-not-allowed disabled:opacity-40")}>
                    <img className="aspect-video w-full rounded-[4px] bg-ink object-cover" src={api.segmentThumbUrl(channelId, s.seq)} alt="" loading="lazy" />
                    <span className="font-mono">{fmtTime(new Date(s.pdt))}</span>
                  </button>
                ))}
              </div>
              {picked && (
                <Field label={`Offset into segment #${picked.seq} · ${Number(pickOffset).toFixed(1)} s`} htmlFor="ov-off">
                  <input id="ov-off" type="range" min="0" max={picked.duration || 6} step="0.1" value={pickOffset}
                         onChange={(e) => setPickOffset(e.target.value)} className="w-full" />
                </Field>
              )}
            </div>
          )}
          <Field label="Duration (s)" htmlFor="ov-dur">
            <input id="ov-dur" className="input" type="number" min="1" step="1" value={duration} onChange={(e) => setDuration(e.target.value)} />
          </Field>
          <div className="rounded-tile border border-surface-line bg-surface-raised px-3 py-2 text-small">
            <span className="text-ink-muted">On air </span>
            <b className="font-mono tabular-nums text-ink">{fmtTime(start)} → {fmtTime(end)}</b>
            {earliest && <span className="ml-2 text-micro text-ink-faint">earliest possible {fmtTime(earliest)}</span>}
          </div>
          {tooEarly && (
            <InlineAlert tone="warn">
              That is sooner than the stream can be transcoded. <button className="font-semibold underline" onClick={() => useEarliest()}>Use the earliest ({fmtTime(earliest)})</button>
            </InlineAlert>
          )}
          {win && (win.stream_clock_lag_s < -2 || win.stream_clock_lag_s > 120) && (
            <InlineAlert tone="warn">
              This stream's clock is {Math.abs(Math.round(win.stream_clock_lag_s))} s {win.stream_clock_lag_s < 0 ? "ahead of" : "behind"} real time, so exact times land off by about that much.
            </InlineAlert>
          )}
        </div>

        <button className="btn-primary w-full" disabled={busy || !channelId || !assetId} onClick={schedule}>
          {busy ? "Scheduling…" : "Schedule overlay"}
        </button>
        {err && (
          <InlineAlert tone="error">
            {err.message}
            {err.earliest && <> <button className="font-semibold underline" onClick={() => useEarliest(err.earliest)}>Use the earliest</button></>}
          </InlineAlert>
        )}
        {ok && <InlineAlert tone="clean">{ok}</InlineAlert>}
      </div>
    </Card>
  );
}

