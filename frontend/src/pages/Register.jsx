import React, { useState } from "react";
import { useNavigate } from "react-router-dom";
import { api } from "../api.js";
import { PageBody, PageHeader } from "../components/layout/PageHeader";
import { Card, CardHeader, Field, InlineAlert } from "../components/ui";

// Pre-filled on a developer's machine (the local origin simulator); empty on a deployment,
// where an operator always pastes a real origin. VITE_DEFAULT_ORIGIN overrides either.
const DEFAULT_ORIGIN =
  import.meta.env.VITE_DEFAULT_ORIGIN ??
  (import.meta.env.DEV ? "http://107.109.131.68:8100/master.m3u8" : "");

export default function Register() {
  const [name, setName] = useState("");
  const [masterUrl, setMasterUrl] = useState(DEFAULT_ORIGIN);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState("");
  const nav = useNavigate();

  async function register() {
    setErr("");
    try {
      setBusy(true);
      const ch = await api.ingest(masterUrl, name || "channel");
      nav(`/channel/${ch.id}`);
    } catch (e) { setErr(String(e)); } finally { setBusy(false); }
  }

  return (
    <div>
      <PageHeader title="Register a channel"
                  subtitle="Point the console at an HLS origin; its manifests are mirrored and overlays splice in." />
      <PageBody>
        <Card className="max-w-xl">
          <CardHeader title="Origin"
                      subtitle="The channel is saved and stays in your list even after you stop ingestion." />
          <div className="card-divider" />
          <form className="card-pad space-y-4"
                onSubmit={(e) => { e.preventDefault(); register(); }}>
            <Field label="Channel name" htmlFor="ch-name">
              <input id="ch-name" className="input" value={name}
                     onChange={(e) => setName(e.target.value)} placeholder="e.g. Samsung Wildlife" />
            </Field>
            <Field label="HLS master manifest URL (origin)" htmlFor="ch-url">
              <input id="ch-url" className="input-mono" value={masterUrl}
                     onChange={(e) => setMasterUrl(e.target.value)}
                     placeholder="https://cdn…/stream.m3u8" />
            </Field>
            <button type="submit" className="btn-primary w-full" disabled={busy || !masterUrl}>
              {busy ? "Registering…" : "Register & open console"}
            </button>
            {err && <InlineAlert tone="error">{err}</InlineAlert>}
          </form>
        </Card>
      </PageBody>
    </div>
  );
}
