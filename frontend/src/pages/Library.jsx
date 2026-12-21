import React, { useEffect, useRef, useState } from "react";
import { api } from "../api.js";
import { PageBody, PageHeader } from "../components/layout/PageHeader";
import { Card, CardHeader, EmptyState, Field, InlineAlert, SegmentedControl, Spinner, Tabs, cx } from "../components/ui";
import { IconClose, IconUpload } from "../components/ui/icons";
import { LOGO_CORNERS, TYPE_DIAGRAM, TYPE_POCKET } from "../lib/overlayTypes.js";

// A checkerboard behind each image, so a transparent pocket reads as transparent.
const CHECKER = {
  backgroundColor: "#e9ecf3",
  backgroundImage:
    "linear-gradient(45deg,#d4d8e6 25%,transparent 25%),linear-gradient(-45deg,#d4d8e6 25%,transparent 25%)," +
    "linear-gradient(45deg,transparent 75%,#d4d8e6 75%),linear-gradient(-45deg,transparent 75%,#d4d8e6 75%)",
  backgroundSize: "16px 16px",
  backgroundPosition: "0 0,0 8px,8px -8px,-8px 0",
};

export function TypeDiagram({ type, className }) {
  return (
    <span className={cx("relative block aspect-video overflow-hidden rounded-[4px] border border-surface-lineStrong bg-surface-sunken", className)}>
      <i className="absolute rounded-[2px] bg-ink/70" style={TYPE_POCKET[type] || { inset: 0 }} />
      {(TYPE_DIAGRAM[type] || []).map((box, i) => (
        <i key={i} className="absolute rounded-[2px] bg-brand-600" style={box} />
      ))}
    </span>
  );
}

function Requirements({ type }) {
  if (!type) return null;
  const rules = type.full_frame
    ? [
        "A 16:9 frame — 1920×1080 PNG recommended (at least 1280×720).",
        type.pocket_transparent
          ? "Transparent where the video shows through (the dark area in the diagram)."
          : "May be fully opaque: the video sits on top of it.",
      ]
    : ["A PNG with transparency, any shape, up to 4096 px.", "Scaled to the logo size you choose when scheduling."];
  return (
    <ul className="mt-2 list-disc space-y-0.5 pl-5 text-small text-ink-muted">
      {rules.map((r) => <li key={r}>{r}</li>)}
      <li>PNG, WebP or JPEG up to 10 MB. Every upload is re-encoded to a clean PNG.</li>
    </ul>
  );
}

function PreviewModal({ asset, type, onClose }) {
  const [channels, setChannels] = useState([]);
  const [channelId, setChannelId] = useState("");
  const [corner, setCorner] = useState("top_right");
  const [size, setSize] = useState(0.08);
  const [opacity, setOpacity] = useState(1);
  const [loading, setLoading] = useState(true);
  const [failed, setFailed] = useState("");
  useEffect(() => { api.listChannels().then(setChannels).catch(() => {}); }, []);
  const isLogo = asset.overlay_type === "logo";
  const src = api.previewUrl(asset.id, isLogo ? { channelId, corner, size, opacity } : { channelId });
  useEffect(() => { setLoading(true); setFailed(""); }, [src]);

  return (
    <div className="fixed inset-0 z-40 flex items-center justify-center bg-ink/50 p-4" onClick={onClose}>
      <div className="card w-full max-w-4xl" onClick={(e) => e.stopPropagation()}>
        <CardHeader title={`Preview · ${asset.name}`}
                    subtitle="Rendered by the same filter the live stream uses, on a frame of the channel you pick."
                    actions={<button className="btn-quiet" onClick={onClose} aria-label="Close"><IconClose size={16} /></button>} />
        <div className="card-divider" />
        <div className="card-pad space-y-4">
          <div className="grid gap-3 md:grid-cols-[2fr_1fr]">
            <Field label="Frame from channel" htmlFor="pv-ch">
              <select id="pv-ch" className="input" value={channelId} onChange={(e) => setChannelId(e.target.value)}>
                <option value="">Test pattern</option>
                {channels.map((c) => <option key={c.id} value={c.id}>{c.name}</option>)}
              </select>
            </Field>
            {isLogo && (
              <Field label={`Size · ${Math.round(size * 100)} % of frame height`} htmlFor="pv-size">
                <input id="pv-size" type="range" min="0.04" max="0.25" step="0.01" value={size}
                       onChange={(e) => setSize(Number(e.target.value))} className="w-full" />
              </Field>
            )}
          </div>
          {isLogo && (
            <div className="flex flex-wrap items-end gap-4">
              <div>
                <p className="field-label">Corner</p>
                <SegmentedControl options={LOGO_CORNERS} value={corner} onChange={setCorner} ariaLabel="Logo corner" />
              </div>
              <Field label={`Opacity · ${Math.round(opacity * 100)} %`} htmlFor="pv-op">
                <input id="pv-op" type="range" min="0.2" max="1" step="0.05" value={opacity}
                       onChange={(e) => setOpacity(Number(e.target.value))} />
              </Field>
            </div>
          )}
          <div className="relative overflow-hidden rounded-tile bg-ink" style={{ aspectRatio: "16 / 9" }}>
            {loading && !failed && (
              <div className="absolute inset-0 flex items-center justify-center"><Spinner label="Rendering preview" /></div>
            )}
            {failed && <div className="absolute inset-0 flex items-center justify-center p-6"><InlineAlert tone="error">{failed}</InlineAlert></div>}
            <img key={src} src={src} alt={`Preview of ${asset.name}`} className="h-full w-full object-contain"
                 onLoad={() => setLoading(false)}
                 onError={() => { setLoading(false); setFailed("The preview could not be rendered."); }} />
          </div>
          <p className="text-micro text-ink-muted">{type?.description}</p>
        </div>
      </div>
    </div>
  );
}

function AssetCard({ asset, onChanged, onPreview }) {
  const [renaming, setRenaming] = useState(false);
  const [name, setName] = useState(asset.name);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState("");
  async function act(fn) {
    setErr(""); setBusy(true);
    try { await fn(); onChanged(); } catch (e) { setErr(e.message); } finally { setBusy(false); }
  }
  return (
    <div className={cx("card flex flex-col overflow-hidden", asset.is_default && "ring-2 ring-brand-600")}>
      <button type="button" className="block" onClick={onPreview} title="Preview on a frame">
        <div className="flex aspect-video items-center justify-center p-2" style={CHECKER}>
          <img src={api.assetUrl(asset)} alt={asset.name} className="max-h-full max-w-full object-contain" loading="lazy" />
        </div>
      </button>
      <div className="flex flex-1 flex-col gap-2 px-3.5 py-3">
        {renaming ? (
          <form className="flex gap-1.5" onSubmit={(e) => { e.preventDefault(); act(async () => { await api.updateAsset(asset.id, { name }); setRenaming(false); }); }}>
            <input className="input py-1 text-small" value={name} autoFocus onChange={(e) => setName(e.target.value)} />
            <button className="btn-primary btn-sm" disabled={busy}>Save</button>
          </form>
        ) : (
          <p className="truncate text-small font-semibold text-ink" title={asset.name}>{asset.name}</p>
        )}
        <div className="flex flex-wrap items-center gap-1.5">
          {asset.builtin && <span className="chip-neutral">Built-in</span>}
          {asset.is_default && <span className="chip-blue">Default</span>}
          <span className="mono text-ink-faint">{asset.width}×{asset.height}</span>
        </div>
        {err && <InlineAlert tone="error">{err}</InlineAlert>}
        <div className="mt-auto flex flex-wrap gap-1.5 pt-1">
          {!asset.is_default && (
            <button className="btn-ghost btn-sm" disabled={busy}
                    onClick={() => act(() => api.updateAsset(asset.id, { is_default: true }))}>Make default</button>
          )}
          <button className="btn-ghost btn-sm" onClick={onPreview}>Preview</button>
          {!asset.builtin && !renaming && (
            <button className="btn-quiet" onClick={() => setRenaming(true)}>Rename</button>
          )}
          {!asset.builtin && (
            <button className="btn-quiet text-pink-600 hover:bg-pink-50" disabled={busy}
                    onClick={() => { if (window.confirm(`Delete “${asset.name}”?`)) act(() => api.deleteAsset(asset.id)); }}>
              Delete
            </button>
          )}
        </div>
      </div>
    </div>
  );
}

export default function Library() {
  const [types, setTypes] = useState([]);
  const [type, setType] = useState("lband");
  const [assets, setAssets] = useState(null);
  const [uploads, setUploads] = useState([]);     // [{name, state: 'busy'|'ok'|'error', message}]
  const [preview, setPreview] = useState(null);
  const fileRef = useRef(null);

  async function refreshTypes() { try { setTypes(await api.overlayTypes()); } catch { /* */ } }
  async function refreshAssets(t = type) {
    try { setAssets(await api.listAssets(t)); } catch { setAssets([]); }
  }
  useEffect(() => { refreshTypes(); }, []);
  useEffect(() => { setAssets(null); setUploads([]); refreshAssets(type); }, [type]);

  async function upload(files) {
    const list = [...(files || [])];
    if (!list.length) return;
    setUploads(list.map((f) => ({ name: f.name, state: "busy" })));
    for (let i = 0; i < list.length; i++) {
      const f = list[i];
      try {
        await api.uploadAsset(type, f, f.name.replace(/\.[^.]+$/, ""));
        setUploads((u) => u.map((x, j) => (j === i ? { ...x, state: "ok" } : x)));
      } catch (e) {
        setUploads((u) => u.map((x, j) => (j === i ? { ...x, state: "error", message: e.message } : x)));
      }
    }
    refreshAssets(); refreshTypes();
  }

  const current = types.find((t) => t.key === type);
  return (
    <div>
      <PageHeader title="Overlay library"
                  subtitle="The images each overlay type can use. Every type keeps its built-in Samsung TV Plus image; upload your own and choose the default." />
      <PageBody>
        <Tabs tabs={types.map((t) => ({ id: t.key, label: `${t.label} · ${t.count}` }))} value={type} onChange={setType} />

        <div className="grid gap-4 lg:grid-cols-[1fr_2fr]">
          <Card>
            <CardHeader title={current?.label || "…"} subtitle={current?.layer === "graphic"
              ? "Graphic layer — stacks on top of any squeeze layout" : "Squeeze layout — one at a time"} />
            <div className="card-divider" />
            <div className="card-pad">
              <div className="flex gap-4">
                <TypeDiagram type={type} className="w-40 shrink-0" />
                <p className="text-small text-ink-soft">{current?.description}</p>
              </div>
              <Requirements type={current} />
            </div>
          </Card>

          <Card>
            <CardHeader title="Upload" subtitle={`Add images to ${current?.label || "this type"}. You can choose several at once.`} />
            <div className="card-divider" />
            <div className="card-pad space-y-3">
              <div role="button" tabIndex={0}
                   className="flex cursor-pointer flex-col items-center justify-center gap-1.5 rounded-tile border border-dashed border-surface-lineStrong bg-surface-raised px-4 py-7 text-small text-ink-muted transition-colors duration-150 hover:border-brand-600 hover:text-brand-600"
                   onClick={() => fileRef.current?.click()}
                   onKeyDown={(e) => { if (e.key === "Enter" || e.key === " ") fileRef.current?.click(); }}
                   onDragOver={(e) => e.preventDefault()}
                   onDrop={(e) => { e.preventDefault(); upload(e.dataTransfer.files); }}>
                <IconUpload size={18} />
                <span>Click or drop images for <b>{current?.label}</b></span>
                <input ref={fileRef} type="file" accept="image/png,image/webp,image/jpeg" multiple hidden
                       onChange={(e) => { upload(e.target.files); e.target.value = ""; }} />
              </div>
              {uploads.map((u, i) => (
                <InlineAlert key={i} tone={u.state === "error" ? "error" : u.state === "ok" ? "clean" : "info"}>
                  <b>{u.name}</b> — {u.state === "busy" ? "checking and uploading…" : u.state === "ok" ? "added" : u.message}
                </InlineAlert>
              ))}
            </div>
          </Card>
        </div>

        {assets === null ? (
          <div className="flex justify-center py-10"><Spinner label="Loading images" /></div>
        ) : assets.length === 0 ? (
          <Card><EmptyState title="No images yet" detail="Upload one above." /></Card>
        ) : (
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 xl:grid-cols-4">
            {assets.map((a) => (
              <AssetCard key={a.id} asset={a} onChanged={() => { refreshAssets(); refreshTypes(); }}
                         onPreview={() => setPreview(a)} />
            ))}
          </div>
        )}
      </PageBody>
      {preview && <PreviewModal asset={preview} type={current} onClose={() => setPreview(null)} />}
    </div>
  );
}
