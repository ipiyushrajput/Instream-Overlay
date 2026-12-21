import React, { useEffect, useRef, useState } from "react";
import { api, API_BASE } from "./api.js";
import { Card, CardHeader, Field, InlineAlert, cx } from "./components/ui";
import { IconUpload } from "./components/ui/icons";

const TYPES = [
  ["lband", "L-band", { left: 0, top: 0, width: "24%", height: "100%" }],
  ["top_band", "Top band", { top: 0, left: 0, right: 0, height: "26%" }],
  ["bottom_band", "Bottom band", { bottom: 0, left: 0, right: 0, height: "26%" }],
  ["pip", "PIP", { inset: 0 }],
];

// Overlay art is served by the backend at /uploads/<file>. Built from API_BASE rather than
// the absolute URL the server returns, so it works behind nginx (/tvpstudio/uploads/…), through
// the Vite proxy, and against a backend called directly — whatever host PUBLIC_BASE_URL names.
const artUrl = (filename) => `${API_BASE}/uploads/${encodeURIComponent(filename)}`;

export default function OverlayControls({ channelId, minLead, onChange, onLog }) {
  const [defaults, setDefaults] = useState([]);
  const [image, setImage] = useState(null);      // {image_filename, url}
  const [type, setType] = useState("lband");
  const [startIn, setStartIn] = useState(minLead || 24);
  const [duration, setDuration] = useState(10);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState("");
  const fileRef = useRef(null);

  useEffect(() => { api.defaults().then(setDefaults).catch(() => {}); }, []);
  useEffect(() => { setStartIn((v) => (v < (minLead || 0) ? minLead : v)); }, [minLead]);

  function pickDefault(d) {
    setImage({ image_filename: d.image_filename, url: d.url });
    setType(d.overlay_type);
  }
  async function handleFile(file) {
    if (!file) return;
    setErr("");
    try { setBusy(true); setImage(await api.uploadImage(file)); }
    catch (e) { setErr(String(e)); } finally { setBusy(false); }
  }
  async function schedule() {
    if (!image) { setErr("Pick a default, upload, or import an image first."); return; }
    setErr("");
    try {
      setBusy(true);
      await api.createRelative({
        channel_id: channelId, image_filename: image.image_filename,
        overlay_type: type, start_in_seconds: Number(startIn),
        duration_seconds: Number(duration),
      });
      onLog?.(`scheduled ${type} overlay`);
      onChange?.();
    } catch (e) { setErr(String(e)); } finally { setBusy(false); }
  }

  const tile = (active) => cx(
    "flex flex-col items-center gap-1.5 rounded-tile border p-2 text-micro font-semibold transition-colors duration-150",
    active ? "border-brand-600 bg-brand-50 text-brand-600"
           : "border-surface-line bg-white text-ink-soft hover:border-surface-lineStrong hover:bg-surface-sunken",
  );

  return (
    <Card>
      <CardHeader title="Add overlay" subtitle="Squeeze-back art, burned into the output" />
      <div className="card-divider" />
      <div className="card-pad space-y-4">
        <div>
          <p className="field-label">Type &amp; placement</p>
          <div className="grid grid-cols-4 gap-2">
            {TYPES.map(([v, label, box]) => (
              <button type="button" key={v} className={tile(type === v)} onClick={() => setType(v)}
                      aria-pressed={type === v}>
                {/* A 16:9 frame with the art's area filled, so the choice reads at a glance. */}
                <span className="relative block aspect-video w-full rounded-[4px] border border-surface-lineStrong bg-surface-sunken">
                  <i className="absolute rounded-[2px] bg-current opacity-60" style={box} />
                </span>
                {label}
              </button>
            ))}
          </div>
        </div>

        {defaults.length > 0 && (
          <div>
            <p className="field-label">Default bands (no upload needed)</p>
            <div className="grid grid-cols-4 gap-2">
              {defaults.map((d) => (
                <button type="button" key={d.image_filename} title={d.label}
                        className={tile(image?.image_filename === d.image_filename)}
                        onClick={() => pickDefault(d)}>
                  <img className="aspect-video w-full rounded-[4px] bg-ink object-contain"
                       src={artUrl(d.image_filename)} alt={d.label} />
                  <span className="truncate">{d.label}</span>
                </button>
              ))}
            </div>
          </div>
        )}

        <div>
          <p className="field-label">…or upload your own</p>
          <div role="button" tabIndex={0}
               className="flex cursor-pointer items-center justify-center gap-2 rounded-tile border border-dashed border-surface-lineStrong bg-surface-raised px-4 py-5 text-small text-ink-muted transition-colors duration-150 hover:border-brand-600 hover:text-brand-600"
               onClick={() => fileRef.current?.click()}
               onKeyDown={(e) => { if (e.key === "Enter" || e.key === " ") fileRef.current?.click(); }}
               onDragOver={(e) => e.preventDefault()}
               onDrop={(e) => { e.preventDefault(); handleFile(e.dataTransfer.files?.[0]); }}>
            <IconUpload size={16} />
            {image ? "Replace overlay image…" : "Click or drop a PNG (with transparency)"}
            <input ref={fileRef} type="file" accept="image/*" hidden
                   onChange={(e) => handleFile(e.target.files?.[0])} />
          </div>
          {image && (
            <div className="mt-2 flex items-center gap-3">
              <img className="h-10 w-16 rounded-[4px] border border-surface-line bg-ink object-contain"
                   src={artUrl(image.image_filename)} alt="overlay" />
              <code className="mono truncate text-ink-muted">{image.image_filename}</code>
            </div>
          )}
        </div>

        <div className="grid grid-cols-2 gap-3">
          <Field label="Start in (s)" htmlFor="ov-start">
            <input id="ov-start" className="input" type="number" min="0" value={startIn}
                   onChange={(e) => setStartIn(e.target.value)} />
          </Field>
          <Field label="Duration (s)" htmlFor="ov-dur">
            <input id="ov-dur" className="input" type="number" min="1" value={duration}
                   onChange={(e) => setDuration(e.target.value)} />
          </Field>
        </div>
        {Number(startIn) < (minLead || 0) && (
          <InlineAlert tone="warn">
            Minimum lead is <b>{minLead}s</b> (transcode headroom for the squeeze). It will be clamped up.
          </InlineAlert>
        )}

        <button className="btn-primary w-full" disabled={busy || !channelId} onClick={schedule}>
          {busy ? "Working…" : "Schedule overlay"}
        </button>
        {err && <InlineAlert tone="error">{err}</InlineAlert>}
      </div>
    </Card>
  );
}
