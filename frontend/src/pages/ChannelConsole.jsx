import React, { useEffect, useRef, useState } from "react";
import { useParams, useNavigate } from "react-router-dom";
import { API_BASE, api, wsUrl } from "../api.js";
import Player from "../Player.jsx";
import OverlayControls from "../OverlayControls.jsx";
import ApiExplorer from "../ApiExplorer.jsx";
import Timeline from "../Timeline.jsx";
import { PageBody, PageHeader } from "../components/layout/PageHeader";
import { Card, CardHeader, CopyButton, EmptyState, LiveChip, MetricTile, Spinner } from "../components/ui";
import { IconClose, IconEdit } from "../components/ui/icons";
import EditOverlay from "../EditOverlay.jsx";

// scheduled → blue (orienting), active → clean (on air), finished → neutral,
// expired without delivering a segment → pink (it never reached viewers).
const STATUS_CHIP = { scheduled: "chip-blue", active: "chip-clean", completed: "chip-neutral", expired: "chip-pink" };

export default function ChannelConsole() {
  const { id } = useParams();
  const nav = useNavigate();
  const [channel, setChannel] = useState(null);
  const [status, setStatus] = useState(null);
  const [overlays, setOverlays] = useState([]);
  const [playheadPdt, setPlayheadPdt] = useState(null);
  const [log, setLog] = useState([]);
  const [editing, setEditing] = useState(null);
  const wsRef = useRef(null);

  const outputUrl = api.masterUrl(id);

  function pushLog(line) {
    setLog((l) => [`${new Date().toLocaleTimeString()}  ${line}`, ...l].slice(0, 150));
  }
  async function refreshOverlays() {
    try { setOverlays(await api.listOverlays(id)); } catch { /* ignore */ }
  }

  useEffect(() => {
    let alive = true;
    api.getChannel(id).then((c) => alive && setChannel(c)).catch(() => nav("/"));
    const tick = async () => {
      try { const s = await api.channelStatus(id); if (alive) setStatus(s); } catch { /* */ }
    };
    tick(); refreshOverlays();
    const i1 = setInterval(tick, 5000);
    const i2 = setInterval(refreshOverlays, 6000);
    return () => { alive = false; clearInterval(i1); clearInterval(i2); };
  }, [id]);

  useEffect(() => {
    const ws = new WebSocket(wsUrl("/ws"));
    wsRef.current = ws;
    ws.onmessage = (ev) => {
      try {
        const m = JSON.parse(ev.data);
        if (m.channel_id && m.channel_id !== id) return;
        if (m.type === "segment_status" && m.status !== "processing")
          pushLog(`seg v${m.variant_index} #${m.seq} → ${m.status}`);
        else if (m.type === "overlay_created") { pushLog("overlay scheduled"); refreshOverlays(); }
        else if (m.type === "overlay_deleted" || m.type === "overlay_updated") refreshOverlays();
      } catch { /* */ }
    };
    return () => ws.close();
  }, [id]);

  async function stop() {
    const ch = await api.stopChannel(id).catch(() => null);
    if (ch) setChannel(ch);
  }
  async function start() {
    const ch = await api.startChannel(id).catch(() => null);
    if (ch) setChannel(ch);
  }
  async function del() {
    await api.deleteChannel(id).catch(() => {});
    nav("/");
  }

  if (!channel) {
    return <div className="flex justify-center py-16"><Spinner label="Loading channel" /></div>;
  }
  const stopped = channel.status === "stopped";
  const liveOn = !stopped && !!status?.live_edge_pdt;

  return (
    <div>
      <PageHeader
        title={channel.name}
        subtitle={<span className="font-mono text-micro" title={channel.master_url}>{channel.master_url}</span>}
        onBack={() => nav("/channels")}
        backLabel="Channels"
        status={<LiveChip label={stopped ? "Stopped" : (liveOn ? "Live" : "Idle")} live={liveOn} />}
        actions={<>
          {stopped
            ? <button className="btn-primary btn-sm" onClick={start}>Start ingestion</button>
            : <button className="btn-ghost btn-sm" onClick={stop}>Stop ingestion</button>}
          <button className="btn-ghost btn-sm text-pink-600" onClick={del}>Delete</button>
        </>}
      />

      <PageBody>
        {/* Dual preview: input origin (left) vs our overlaid output (right) */}
        <div className="grid gap-4 lg:grid-cols-2">
          <Card>
            <CardHeader title="Input" subtitle="The origin, untouched" />
            <div className="space-y-3 px-5 pb-4">
              <Player src={channel.master_url} />
              <p className="evidence truncate" title={channel.master_url}>{channel.master_url}</p>
            </div>
          </Card>
          <Card>
            <CardHeader title="Output" subtitle="Overlays burned in"
                        actions={<a className="btn-quiet" href={outputUrl} target="_blank" rel="noreferrer">Open ↗</a>} />
            <div className="space-y-3 px-5 pb-4">
              <Player src={outputUrl} onError={() => {}} onClock={setPlayheadPdt} />
              <div className="flex items-center gap-2">
                <p className="evidence min-w-0 flex-1 truncate" title={outputUrl}>{outputUrl}</p>
                <CopyButton text={outputUrl} />
              </div>
            </div>
          </Card>
        </div>

        <Timeline
          playheadPdt={playheadPdt}
          liveEdgePdt={status?.live_edge_pdt}
          bufferSeconds={(status?.buffer_segments || 0) * (status?.target_duration || 6)}
          overlays={overlays}
        />

        {status && (
          <div className="grid grid-cols-2 gap-3 md:grid-cols-3 xl:grid-cols-5">
            <MetricTile label="Live edge" value={fmt(status.live_edge_pdt)} />
            <MetricTile label="Buffer" value={status.buffer_segments} suffix="seg" />
            <MetricTile label="Min lead" value={status.min_lead_seconds} suffix="s" />
            <MetricTile label="Window" value={status.segment_count} suffix="seg" />
            <MetricTile label="Active overlays" value={status.active_overlays}
                        tone={status.active_overlays ? "clean" : "default"} />
          </div>
        )}

        <div className="grid gap-4 xl:grid-cols-[3fr_2fr]">
          <div className="min-w-0 space-y-4">
            <Card>
              <CardHeader title="Scheduled overlays"
                          subtitle={`${overlays.length} on this channel`} />
              {overlays.length === 0 ? (
                <><div className="card-divider" />
                  <EmptyState title="None yet" detail="Add one with the panel on the right." /></>
              ) : (
                <div className="overflow-x-auto">
                  <table className="table">
                    <thead><tr><th>Status</th><th>Type</th><th>Window</th><th>Delivered</th><th /></tr></thead>
                    <tbody>
                      {overlays.map((o) => (
                        <tr key={o.id}>
                          <td><span className={STATUS_CHIP[o.status] || "chip-neutral"}>{o.status}</span></td>
                          <td>
                            <div className="flex items-center gap-2">
                              <img className="h-7 w-12 rounded-[3px] bg-ink object-contain"
                                   src={`${API_BASE}/uploads/${encodeURIComponent(o.image_filename)}`} alt="" />
                              <span className="font-semibold capitalize">{o.overlay_type.replace("_", " ")}</span>
                            </div>
                          </td>
                          <td className="mono whitespace-nowrap text-ink-muted">{fmt(o.start_pdt)} → {fmt(o.end_pdt)}</td>
                          <td className="mono text-ink-muted">{o.injected_count > 0 ? `${o.injected_count} seg` : "—"}</td>
                          <td className="whitespace-nowrap text-right">
                            {o.status === "scheduled" && (
                              <button className="btn-quiet" aria-label="Move or retime overlay" title="Move or retime"
                                      onClick={() => setEditing(o)}>
                                <IconEdit size={14} />
                              </button>
                            )}
                            <button className="btn-quiet text-pink-600 hover:bg-pink-50" aria-label="Delete overlay"
                                    onClick={async () => { await api.deleteOverlay(o.id); refreshOverlays(); }}>
                              <IconClose size={14} />
                            </button>
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              )}
            </Card>
            <ApiExplorer mode="channel" channelId={id} />
          </div>
          <div className="min-w-0 space-y-4">
            <OverlayControls channelId={id} playheadPdt={playheadPdt}
                             onChange={refreshOverlays} onLog={pushLog} />
            <Card>
              <CardHeader title="Activity" subtitle="Transcode and overlay events from the WebSocket" />
              <div className="px-5 pb-4">
                <pre className="evidence manifest-pane max-h-[320px] whitespace-pre-wrap">{log.join("\n") || "—"}</pre>
              </div>
            </Card>
          </div>
        </div>
      </PageBody>
      {editing && (
        <EditOverlay overlay={editing} onClose={() => setEditing(null)}
                     onSaved={(o) => { setEditing(null); pushLog(`moved ${o.overlay_type} to ${fmt(o.start_pdt)}`); refreshOverlays(); }} />
      )}
    </div>
  );
}

function fmt(iso) { if (!iso) return "—"; try { return new Date(iso).toLocaleTimeString(); } catch { return iso; } }
