import React, { useEffect, useRef, useState } from "react";
import { useParams, useNavigate } from "react-router-dom";
import { API_BASE, api, wsUrl } from "../api.js";
import Player from "../Player.jsx";
import OverlayControls from "../OverlayControls.jsx";
import ApiExplorer from "../ApiExplorer.jsx";
import Timeline from "../Timeline.jsx";
import { PageBody, PageHeader } from "../components/layout/PageHeader";
import { Card, CardHeader, CopyButton, EmptyState, LiveChip, MetricTile, Spinner, Tabs } from "../components/ui";
import { IconClose, IconEdit } from "../components/ui/icons";
import EditOverlay from "../EditOverlay.jsx";
import Automation from "../Automation.jsx";
import Dashboard from "../Dashboard.jsx";
import Schedule from "../Schedule.jsx";
import { humanize } from "../lib/format.js";

// scheduled → blue (orienting), active → clean (on air), finished → neutral,
// expired without delivering a segment → pink (it never reached viewers).
const STATUS_CHIP = { scheduled: "chip-blue", active: "chip-clean", completed: "chip-neutral", expired: "chip-pink", dropped: "chip-pink" };
const EVENT_LABEL = { delayed: "Delayed", rescheduled: "Moved back", ended_early: "Cut short", replay: "Replay",
                      dropped: "Dropped", edited: "Edited", scheduled: "Automation" };

export default function ChannelConsole() {
  const { id } = useParams();
  const nav = useNavigate();
  const [channel, setChannel] = useState(null);
  const [status, setStatus] = useState(null);
  const [overlays, setOverlays] = useState([]);
  const [playheadPdt, setPlayheadPdt] = useState(null);
  const [log, setLog] = useState([]);
  const [editing, setEditing] = useState(null);
  const [showAll, setShowAll] = useState(false);
  const [tab, setTab] = useState("live");
  const [breaks, setBreaks] = useState([]);
  const wsRef = useRef(null);
  const openedAt = useRef(Date.now());

  const outputUrl = api.masterUrl(id);

  function pushLog(line) {
    setLog((l) => [`${new Date().toLocaleTimeString()}  ${line}`, ...l].slice(0, 150));
  }
  async function refreshOverlays() {
    try { setOverlays(await api.listOverlays(id)); } catch { /* ignore */ }
  }
  async function refreshBreaks() {
    try { setBreaks(await api.adBreaks(id)); } catch { /* ignore */ }
  }

  useEffect(() => {
    let alive = true;
    api.getChannel(id).then((c) => alive && setChannel(c)).catch(() => nav("/"));
    const tick = async () => {
      try { const s = await api.channelStatus(id); if (alive) setStatus({ ...s, _at: Date.now() }); } catch { /* */ }
    };
    tick(); refreshOverlays(); refreshBreaks();
    const i1 = setInterval(tick, 5000);
    const i2 = setInterval(refreshOverlays, 6000);
    const i3 = setInterval(refreshBreaks, 5000);
    return () => { alive = false; clearInterval(i1); clearInterval(i2); clearInterval(i3); };
  }, [id]);

  useEffect(() => {
    let closed = false;
    let retry = null;
    const connect = () => {
      const ws = new WebSocket(wsUrl("/ws"));
      wsRef.current = ws;
      ws.onmessage = onMessage;
      ws.onclose = () => { if (!closed) retry = setTimeout(connect, 3000); };
    };
    const onMessage = (ev) => {
      try {
        const m = JSON.parse(ev.data);
        if (m.channel_id && m.channel_id !== id) return;
        if (m.type === "segment_status" && m.status !== "processing")
          pushLog(`seg v${m.variant_index} #${m.seq} → ${m.status}`);
        else if (m.type === "overlay_created") { pushLog("overlay scheduled"); refreshOverlays(); }
        else if (m.type === "overlay_deleted" || m.type === "overlay_updated") {
          const h = m.overlay?.history?.[m.overlay.history.length - 1];
          if (h && ["delayed", "rescheduled", "ended_early"].includes(h.event))
            pushLog(`${m.overlay.overlay_type} ${EVENT_LABEL[h.event].toLowerCase()}: ${humanize(h.reason)}`);
          refreshOverlays();
        }
        else if (m.type === "overlay_dropped") {
          const h = m.overlay?.history?.[m.overlay.history.length - 1];
          pushLog(`${m.overlay?.overlay_type} dropped${h ? `: ${humanize(h.reason)}` : ""}`);
          refreshOverlays();
        }
        else if (m.type === "channel_stopped" || m.type === "channel_started")
          api.getChannel(id).then(setChannel).catch(() => {});
        else if (m.type === "alert") pushLog(`alert: ${humanize(m.alert.message)}`);
        else if (m.type === "ad_break") {
          const b = m.ad_break;
          pushLog(b.end ? `ad break ${fmt(b.start)} → ${fmt(b.end)} (${b.source})` : `ad break started ${fmt(b.start)} (${b.source})`);
          refreshBreaks(); refreshOverlays();
        }
      } catch { /* */ }
    };
    connect();
    return () => { closed = true; clearTimeout(retry); wsRef.current?.close(); };
  }, [id]);

  async function stop() {
    if (!window.confirm("Stop this channel? Its output ends for every viewer.")) return;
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
  // Upcoming and on-air overlays, then the 10 most recent finished ones.
  const live = overlays.filter((o) => o.status === "scheduled" || o.status === "active");
  const done = overlays.filter((o) => o.status !== "scheduled" && o.status !== "active");
  const shown = showAll ? overlays : [...done.slice(-10), ...live];
  const hiddenCount = overlays.length - shown.length;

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
            ? <button className="btn-primary btn-sm" onClick={start}>Start channel</button>
            : <button className="btn-ghost btn-sm" onClick={stop}>Stop channel</button>}
          <button className="btn-ghost btn-sm text-pink-600" onClick={del}>Delete</button>
        </>}
      />

      <PageBody>
        <Tabs tabs={[{ id: "live", label: "Live" }, { id: "schedule", label: "Schedule" },
                     { id: "automation", label: "Automation & ad breaks" }, { id: "dashboard", label: "Tracking" }]}
              value={tab} onChange={setTab} />
        {tab === "dashboard" && <Dashboard channel={channel} onChannel={setChannel} />}
        {tab === "schedule" && (
          <Schedule channelId={id} overlays={overlays} breaks={breaks} status={status}
                    onChange={refreshOverlays} onLog={pushLog} />
        )}
        {tab === "automation" && (
          <Automation channel={channel} onChannel={setChannel} breaks={breaks} onLog={pushLog} />
        )}
        {/* Kept mounted while hidden, so the players keep their place. */}
        <div className={tab === "live" ? "space-y-6" : "panel-hidden"}>
        {/* Dual preview: input origin (left) vs our overlaid output (right) */}
        <div className="grid gap-4 lg:grid-cols-2">
          <Card>
            <CardHeader title="Input" />
            <div className="space-y-3 px-5 pb-4">
              <Player src={channel.master_url} />
              <p className="evidence truncate" title={channel.master_url}>{channel.master_url}</p>
            </div>
          </Card>
          <Card>
            <CardHeader title="Output"
                        actions={<a className="btn-quiet" href={outputUrl} target="_blank" rel="noreferrer">Open ↗</a>} />
            <div className="space-y-3 px-5 pb-4">
              {stopped
                ? <div className="flex aspect-video w-full items-center justify-center rounded-tile bg-night text-small text-white/70">Stopped</div>
                : <Player src={outputUrl} onError={() => {}} onClock={setPlayheadPdt} />}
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
          adBreaks={breaks}
          stopped={stopped}
          adsUnread={!stopped && (status?.ad_breaks_read === false
            || Date.now() - (status?._at || openedAt.current) > 30000)}
        />

        {status && (
          <div className="grid grid-cols-2 gap-3 md:grid-cols-3 xl:grid-cols-6">
            <ClockTile label="Live edge" iso={status.live_edge_pdt} />
            <MetricTile label="Buffer" value={status.buffer_segments} suffix="seg" />
            <MetricTile label="Min lead" value={status.min_lead_seconds} suffix="s" />
            <MetricTile label="Window" value={status.segment_count} suffix="seg" />
            <MetricTile label="Active overlays" value={status.active_overlays}
                        tone={status.active_overlays ? "clean" : "default"} />
<ClockTile label={status.in_ad_break ? (status.ad_break?.end ? "In ad break · until" : "In ad break") : "Next ad break"}
                       iso={status.in_ad_break ? status.ad_break?.end : status.next_ad_break?.start}
                       fallback={status.in_ad_break ? "open" : "-"}
                       tone={status.in_ad_break ? "pink" : "default"} />
          </div>
        )}

        <div className="grid gap-4 xl:grid-cols-[3fr_2fr]">
          <div className="min-w-0 space-y-4">
            <Card>
              <CardHeader title={`Overlays · ${overlays.length}`}
                          actions={hiddenCount > 0 || showAll ? (
                            <button className="btn-quiet" onClick={() => setShowAll(!showAll)}>
                              {showAll ? "Recent" : `All ${overlays.length}`}
                            </button>) : null} />
              {overlays.length === 0 ? (
                <><div className="card-divider" />
                  <EmptyState title="None yet" /></>
              ) : (
                <div className="overflow-x-auto">
                  <table className="table">
                    <thead><tr><th>Status</th><th>Type</th><th>Window</th><th>Delivered</th><th /></tr></thead>
                    <tbody>
                      {shown.map((o) => (
                        <tr key={o.id}>
                          <td><span className={STATUS_CHIP[o.status] || "chip-neutral"}>{o.status}</span></td>
                          <td>
                            <div className="flex items-center gap-2">
                              <img className="h-7 w-12 rounded-[3px] bg-night object-contain"
                                   src={api.artThumbUrl(o.image_filename)} alt="" />
                              <span className="whitespace-nowrap font-semibold capitalize">{o.overlay_type.replace("_", " ")}</span>
                            </div>
                          </td>
                          <td className="whitespace-nowrap text-ink-muted">
                            <span className="mono">{fmt(o.start_pdt)} → {fmt(o.end_pdt)}</span>
                            <OverlayNotes o={o} />
                          </td>
                          <td className="mono text-ink-muted">{o.injected_count > 0 ? `${o.injected_count} seg` : "-"}</td>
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
              <CardHeader title="Activity" />
              <div className="px-5 pb-4">
                <pre className="evidence manifest-pane max-h-[320px] whitespace-pre-wrap">{log.join("\n") || "-"}</pre>
              </div>
            </Card>
          </div>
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

function fmt(iso) { if (!iso) return "-"; try { return new Date(iso).toLocaleTimeString(); } catch { return iso; } }

/** Why an overlay is where it is: automation, ad-break delays, cut short, replays. */
function OverlayNotes({ o }) {
  const notes = (o.history || []).filter((h) => !["scheduled", "edited", "replay"].includes(h.event));
  const last = notes[notes.length - 1];
  if (!o.rule_id && !o.replay_of && !last) return null;
  return (
    <div className="mt-0.5 flex flex-wrap items-center gap-1 text-micro">
      {o.rule_id && <span className="chip-neutral">auto</span>}
      {o.replay_of && <span className="chip-violet">replay</span>}
      {last && (
        <span className="chip-neutral cursor-help"
              title={notes.map((h) => `${EVENT_LABEL[h.event] || h.event}: ${humanize(h.reason)}`).join("\n")}>
          {EVENT_LABEL[last.event] || last.event}
        </span>
      )}
    </div>
  );
}

/** A metric tile for a clock time: the digits at the normal metric size, AM/PM as a
 *  small suffix like the units on the other tiles, so it fits on one line. */
function ClockTile({ label, iso, fallback = "-", tone = "default" }) {
  if (!iso) return <MetricTile label={label} value={fallback} tone={tone} />;
  const parts = new Date(iso).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" })
    .split(" ");
  return <MetricTile label={label} value={parts[0]} suffix={parts.slice(1).join(" ") || undefined} tone={tone} />;
}
