import React, { useState } from "react";
import { api, API_BASE } from "./api.js";
import { Card, CardHeader, CopyButton } from "./components/ui";

// mode="common" -> common APIs (main page); mode="channel" -> channel-specific.
// Each button names the real path, so an operator can repeat the call with curl.
export default function ApiExplorer({ mode = "common", channelId }) {
  const [out, setOut] = useState(null);
  const [title, setTitle] = useState("");
  const [busy, setBusy] = useState(false);

  async function call(label, fn) {
    setBusy(true); setTitle(label);
    try { setOut(await fn()); }
    catch (e) { setOut({ error: String(e) }); }
    finally { setBusy(false); }
  }

  const common = [
    ["All Channel Status", "/api/health", () => api.health()],
    ["All Channel Details", "/api/channels", () => api.listChannels()],
    ["Defaults", "/api/defaults", () => api.defaults()],
  ];
  const channel = channelId ? [
    ["Channel data", `/api/channels/${channelId}`, () => api.getChannel(channelId)],
    ["Channel Status", `/api/channels/${channelId}/status`, () => api.channelStatus(channelId)],
    ["Overlays", `/api/channels/${channelId}/overlays`, () => api.listOverlays(channelId)],
    ["Debug", `/api/channels/${channelId}/debug?variant_index=0`, () => api.channelDebug(channelId, 0)],
  ] : [];
  const buttons = mode === "channel" ? channel : common;
  const current = buttons.find(([l]) => l === title);
  const text = out ? JSON.stringify(out, null, 2) : "";

  return (
    <Card>
      <CardHeader title="API explorer"
                  subtitle={mode === "channel" ? "This channel's endpoints" : `Every path is under ${API_BASE || "/"}`} />
      <div className="card-divider" />
      <div className="card-pad space-y-3">
        <div className="flex flex-wrap gap-2">
          {buttons.map(([l, path, fn]) => (
            <button key={l} className={title === l ? "btn-primary btn-sm" : "btn-ghost btn-sm"}
                    title={`GET ${API_BASE}${path}`} onClick={() => call(l, fn)}>{l}</button>
          ))}
        </div>
        <div className="flex items-center justify-between gap-2">
          <p className="label truncate">
            {busy ? "Loading…" : current ? `GET ${API_BASE}${current[1]}` : "Pick an endpoint above"}
          </p>
          {text && <CopyButton text={text} label="Copy JSON" />}
        </div>
        <pre className="evidence manifest-pane max-h-[420px] whitespace-pre-wrap break-all">{text || "—"}</pre>
      </div>
    </Card>
  );
}
