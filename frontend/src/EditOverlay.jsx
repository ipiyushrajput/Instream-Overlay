import React, { useState } from "react";
import { api } from "./api.js";
import { CardHeader, Field, InlineAlert } from "./components/ui";
import { IconClose } from "./components/ui/icons";
import { TZ, fmtTime, toLocalInput } from "./OverlayControls.jsx";
import { humanize } from "./lib/format.js";

/** Move or retime an overlay that has not started yet. */
export default function EditOverlay({ overlay, onClose, onSaved }) {
  const s0 = new Date(overlay.start_pdt);
  const dur0 = Math.round((new Date(overlay.end_pdt) - s0) / 1000);
  const [start, setStart] = useState(toLocalInput(s0));
  const [duration, setDuration] = useState(dur0);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState(null);

  async function save() {
    setErr(null);
    const s = new Date(start);
    const e = new Date(s.getTime() + Number(duration) * 1000);
    try {
      setBusy(true);
      onSaved(await api.updateOverlay(overlay.id, { start_pdt: s.toISOString(), end_pdt: e.toISOString() }));
    } catch (ex) {
      setErr({ message: ex.message, earliest: ex.detail?.earliest_start_pdt });
    } finally { setBusy(false); }
  }

  return (
    <div className="fixed inset-0 z-40 flex items-center justify-center bg-night/50 p-4" onClick={onClose}>
      <div className="card w-full max-w-md" onClick={(e) => e.stopPropagation()}>
        <CardHeader title="Move overlay" subtitle={`${overlay.overlay_type.replace("_", " ")} · now ${fmtTime(s0)}`}
                    actions={<button className="btn-quiet" onClick={onClose} aria-label="Close"><IconClose size={16} /></button>} />
        <div className="card-divider" />
        <div className="card-pad space-y-3">
          <Field label={`Start · ${TZ}`} htmlFor="ed-start">
            <input id="ed-start" className="input" type="datetime-local" step="1" value={start} onChange={(e) => setStart(e.target.value)} />
          </Field>
          <Field label="Duration (s)" htmlFor="ed-dur">
            <input id="ed-dur" className="input" type="number" min="1" value={duration} onChange={(e) => setDuration(e.target.value)} />
          </Field>
          {err && (
            <InlineAlert tone="error">
              {humanize(err.message)}
              {err.earliest && <> <button className="font-semibold underline"
                onClick={() => { const d = new Date(err.earliest); d.setSeconds(d.getSeconds() + 1); setStart(toLocalInput(d)); setErr(null); }}>Use earliest</button></>}
            </InlineAlert>
          )}
          <div className="flex justify-end gap-2">
            <button className="btn-ghost btn-sm" onClick={onClose}>Cancel</button>
            <button className="btn-primary btn-sm" disabled={busy} onClick={save}>{busy ? "Saving…" : "Save"}</button>
          </div>
        </div>
      </div>
    </div>
  );
}
