import React, { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { api } from "./api.js";
import { Card, CardHeader, CopyButton, EmptyState, Field, InlineAlert, SegmentedControl, cx } from "./components/ui";
import { IconClose, IconEdit } from "./components/ui/icons";
import { typeLabel } from "./lib/overlayTypes.js";
import { TZ, fmtTime, toLocalInput } from "./lib/format.js";
import TypeOptions, { defaultOptions, optionsError, serializeOptions } from "./TypeOptions.jsx";
import { humanize } from "./lib/format.js";

const DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];
const EVERY = [
  { value: 120, label: "2 min" }, { value: 300, label: "5 min" }, { value: 600, label: "10 min" },
  { value: 900, label: "15 min" }, { value: 1800, label: "30 min" }, { value: 3600, label: "1 hour" },
];

const blank = () => ({
  name: "", overlay_type: "logo", asset_id: null, duration_s: 10, every_s: 300,
  window_start: "", window_end: "", days: [0, 1, 2, 3, 4, 5, 6], max_per_hour: "",
  options: defaultOptions("logo"), enabled: true,
  trigger: "cadence", delay_s: 0, epg_url: "", epg_channel: "", epg_match: "",
});

const TRIGGERS = [
  { value: "cadence", label: "On a cadence" }, { value: "after_break", label: "After each ad break" },
  { value: "epg", label: "At programme starts" }, { value: "manual", label: "When fired (API)" },
];
const TRIGGER_NAME = { after_break: "after each ad break", epg: "at programme starts", manual: "when fired" };
const TRIGGER_HINT = {
  cadence: "Repeats at a fixed interval, inside the days and hours below.",
  after_break: "Goes on air when each ad break ends, after the channel's wait time.",
  epg: "Goes on air when matching programmes start, from an XMLTV programme guide.",
  manual: "Only goes on air when an outside system (or you) calls its fire URL.",
};

function fmtWhen(iso) {
  if (!iso) return "—";
  const d = new Date(iso);
  const today = new Date().toDateString() === d.toDateString();
  return today ? fmtTime(d) : d.toLocaleString();
}
function fmtDur(s) {
  if (s == null) return "—";
  s = Math.round(s);
  return s >= 60 ? `${Math.floor(s / 60)}m ${String(s % 60).padStart(2, "0")}s` : `${s}s`;
}
function everyLabel(s) {
  if (s % 3600 === 0) return `${s / 3600} h`;
  if (s % 60 === 0) return `${s / 60} min`;
  return `${s} s`;
}

/** Channel automation: overlays on a cadence, and the ad-break protection that
 *  keeps every overlay (automatic or manual) out of ad breaks. */
export default function Automation({ channel, onChannel, breaks, onLog }) {
  const cid = channel.id;
  const [types, setTypes] = useState([]);
  const [rules, setRules] = useState([]);
  const [form, setForm] = useState(null);       // null = closed; {…, id?} = editing
  const [assets, setAssets] = useState([]);
  const [err, setErr] = useState(null);
  const [busy, setBusy] = useState(false);
  const [openRule, setOpenRule] = useState(null);
  const [occ, setOcc] = useState([]);
  const [guard, setGuard] = useState(channel.ad_guard_seconds ?? 10);

  async function refresh() {
    try { setRules(await api.listRules(cid)); } catch { /* */ }
    if (openRule) api.ruleOccurrences(openRule).then(setOcc).catch(() => {});
  }
  useEffect(() => { api.overlayTypes().then(setTypes).catch(() => {}); }, []);
  useEffect(() => {
    refresh();
    const t = setInterval(refresh, 5000);
    return () => clearInterval(t);
  }, [cid, openRule]);
  useEffect(() => { setGuard(channel.ad_guard_seconds ?? 10); }, [channel.ad_guard_seconds]);
  useEffect(() => {
    if (!form) return;
    let alive = true;
    api.listAssets(form.overlay_type).then((list) => {
      if (!alive) return;
      setAssets(list);
      if (!form.asset_id || !list.some((a) => a.id === form.asset_id))
        setForm((f) => ({ ...f, asset_id: (list.find((a) => a.is_default) || list[0] || {}).id || null }));
    }).catch(() => {});
    return () => { alive = false; };
  }, [form?.overlay_type]);

  const set = (k, v) => setForm((f) => ({ ...f, [k]: v }));
  useEffect(() => {
    if (form && !form.id) setForm((f) => ({ ...f, options: defaultOptions(f.overlay_type) }));
  }, [form?.overlay_type]);

  async function save() {
    const oerr = optionsError(form.overlay_type, form.options);
    if (oerr) { setErr(oerr); return; }
    setBusy(true); setErr(null);
    const body = {
      name: form.name || `${typeLabel(types, form.overlay_type)} ${form.trigger === "cadence" ? `every ${everyLabel(Number(form.every_s))}` : TRIGGER_NAME[form.trigger]}`,
      overlay_type: form.overlay_type, asset_id: form.asset_id,
      duration_s: Number(form.duration_s), every_s: Number(form.every_s), tz: TZ,
      window_start: form.window_start || null, window_end: form.window_end || null,
      days: form.days, max_per_hour: form.max_per_hour ? Number(form.max_per_hour) : null,
      options: serializeOptions(form.overlay_type, form.options), enabled: form.enabled,
      trigger: form.trigger, delay_s: Number(form.delay_s) || 0,
      epg_url: form.trigger === "epg" ? form.epg_url : null,
      epg_channel: form.trigger === "epg" ? form.epg_channel : null,
      epg_match: form.trigger === "epg" ? (form.epg_match || null) : null,
    };
    try {
      const r = form.id ? await api.updateRule(form.id, body) : await api.createRule(cid, body);
      onLog?.(`${form.id ? "updated" : "created"} rule “${r.name}”`);
      setForm(null);
      refresh();
    } catch (e) {
      setErr(e.message);
    } finally {
      setBusy(false);
    }
  }
  async function toggle(r) {
    await api.updateRule(r.id, { enabled: !r.enabled }).catch((e) => setErr(e.message));
    refresh();
  }
  async function remove(r) {
    const res = await api.deleteRule(r.id).catch((e) => { setErr(e.message); return null; });
    if (res) onLog?.(`deleted rule “${r.name}” (${res.removed_occurrences} upcoming removed)`);
    if (openRule === r.id) setOpenRule(null);
    refresh();
  }
  async function saveSettings(patch) {
    try { onChannel(await api.updateChannel(cid, patch)); } catch (e) { setErr(e.message); }
  }

  const tile = (active) => cx(
    "flex flex-col items-center gap-1.5 rounded-tile border p-2 text-micro font-semibold transition-colors duration-150",
    active ? "border-brand-600 bg-brand-50 text-brand-600"
           : "border-surface-line bg-white text-ink-soft hover:border-surface-lineStrong hover:bg-surface-sunken",
  );

  return (
    <div className="grid gap-4 xl:grid-cols-[3fr_2fr]">
      <div className="min-w-0 space-y-4">
        <Card>
          <CardHeader title="Automation rules"
                      subtitle="Overlays that go on air by themselves on a cadence. Each upcoming occurrence is a normal overlay in the schedule."
                      actions={!form && <button className="btn-primary btn-sm" onClick={() => { setErr(null); setForm(blank()); }}>New rule</button>} />
          {err && !form && <div className="px-5 pb-3"><InlineAlert tone="error">{err}</InlineAlert></div>}
          {form && (
            <div className="space-y-4 border-t border-surface-line px-5 py-4">
              <div className="grid gap-3 sm:grid-cols-2">
                <Field label="Name" htmlFor="ru-name" hint="Optional; a name is made from the settings.">
                  <input id="ru-name" className="input" value={form.name} onChange={(e) => set("name", e.target.value)}
                         placeholder="e.g. Channel logo" />
                </Field>
                <Field label="Overlay type" htmlFor="ru-type">
                  <select id="ru-type" className="input" value={form.overlay_type} onChange={(e) => set("overlay_type", e.target.value)}>
                    {types.map((t) => <option key={t.key} value={t.key}>{t.label}</option>)}
                  </select>
                </Field>
              </div>
              <div>
                <p className="field-label">Image · from the overlay library</p>
                <div className="grid grid-cols-4 gap-2 sm:grid-cols-6">
                  {assets.map((a) => (
                    <button type="button" key={a.id} title={a.name} className={tile(form.asset_id === a.id)}
                            onClick={() => set("asset_id", a.id)} aria-pressed={form.asset_id === a.id}>
                      <img className="aspect-video w-full rounded-[4px] bg-ink object-contain" src={api.assetUrl(a)} alt={a.name} loading="lazy" />
                      <span className="w-full truncate">{a.name}</span>
                    </button>
                  ))}
                </div>
                <p className="mt-1 text-micro text-ink-muted">Manage images on the <Link className="text-brand-600 hover:underline" to="/overlays">Overlays</Link> page.</p>
              </div>
              <TypeOptions type={form.overlay_type} value={form.options} idPrefix="ru"
                           onChange={(o) => set("options", o)} />
              <div className="space-y-2">
                <p className="field-label">Goes on air</p>
                <SegmentedControl options={TRIGGERS} value={form.trigger} onChange={(v) => set("trigger", v)} ariaLabel="Trigger" />
                <p className="text-micro text-ink-muted">{TRIGGER_HINT[form.trigger]}</p>
              </div>
              {form.trigger === "epg" && <EpgPicker form={form} set={set} />}
              {(form.trigger === "after_break" || form.trigger === "epg") && (
                <Field label={form.trigger === "epg" ? "Seconds after the programme starts" : "Extra seconds after the break (on top of the wait)"} htmlFor="ru-delay">
                  <input id="ru-delay" className="input w-32" type="number" min="0" max="3600" value={form.delay_s}
                         onChange={(e) => set("delay_s", e.target.value)} />
                </Field>
              )}
              {form.trigger === "cadence" && (
                <div className="space-y-2">
                  <p className="field-label">Every</p>
                  <SegmentedControl options={EVERY} value={Number(form.every_s)} onChange={(v) => set("every_s", v)} ariaLabel="Interval" />
                </div>
              )}
              <div className="grid gap-3 sm:grid-cols-3">
                <Field label="On air for (seconds)" htmlFor="ru-dur">
                  <input id="ru-dur" className="input" type="number" min="1" step="1" value={form.duration_s} onChange={(e) => set("duration_s", e.target.value)} />
                </Field>
                <Field label={`From · ${TZ}`} htmlFor="ru-ws" hint="Leave both empty for all day.">
                  <input id="ru-ws" className="input" type="time" value={form.window_start} onChange={(e) => set("window_start", e.target.value)} />
                </Field>
                <Field label="Until" htmlFor="ru-we">
                  <input id="ru-we" className="input" type="time" value={form.window_end} onChange={(e) => set("window_end", e.target.value)} />
                </Field>
              </div>
              <div className="flex flex-wrap items-end gap-4">
                <div>
                  <p className="field-label">Days</p>
                  <div className="flex gap-1">
                    {DAYS.map((d, i) => {
                      const on = form.days.includes(i);
                      return (
                        <button key={d} type="button" aria-pressed={on}
                                className={cx("rounded-tile border px-2 py-1 text-micro font-semibold",
                                  on ? "border-brand-600 bg-brand-50 text-brand-600" : "border-surface-line text-ink-muted")}
                                onClick={() => set("days", on ? form.days.filter((x) => x !== i) : [...form.days, i].sort())}>
                          {d}
                        </button>
                      );
                    })}
                  </div>
                </div>
                <Field label="At most per hour" htmlFor="ru-max" hint="Optional cap.">
                  <input id="ru-max" className="input w-28" type="number" min="1" max="120" value={form.max_per_hour}
                         onChange={(e) => set("max_per_hour", e.target.value)} />
                </Field>
              </div>
              {err && <InlineAlert tone="error">{err}</InlineAlert>}
              <div className="flex gap-2">
                <button className="btn-primary" disabled={busy || !form.asset_id || !form.days.length} onClick={save}>
                  {busy ? "Saving…" : form.id ? "Save rule" : "Create rule"}
                </button>
                <button className="btn-ghost" onClick={() => { setForm(null); setErr(null); }}>Cancel</button>
              </div>
            </div>
          )}
          {!form && rules.length === 0 && (
            <><div className="card-divider" />
              <EmptyState title="No rules yet" detail="For example: the channel logo for 10 seconds every 5 minutes." /></>
          )}
          {!form && rules.length > 0 && (
            <div className="overflow-x-auto">
              <table className="table">
                <thead><tr><th>Rule</th><th>Cadence</th><th>Next</th><th>Aired · delayed · dropped</th><th /></tr></thead>
                <tbody>
                  {rules.map((r) => (
                    <React.Fragment key={r.id}>
                      <tr className={cx(!r.enabled && "opacity-60")}>
                        <td>
                          <button className="min-w-[10rem] text-left font-semibold text-ink hover:text-brand-600" onClick={() => setOpenRule(openRule === r.id ? null : r.id)}>
                            {r.name}
                          </button>
                          <div className="text-micro capitalize text-ink-muted">{typeLabel(types, r.overlay_type)}</div>
                        </td>
                        <td className="whitespace-nowrap text-small text-ink-muted">
                          {fmtDur(r.duration_s)} {r.trigger === "cadence" || !r.trigger ? `every ${everyLabel(r.every_s)}` : TRIGGER_NAME[r.trigger]}
                          {(r.window_start || r.window_end) && <div className="text-micro">{r.window_start || "00:00"}–{r.window_end || "24:00"} {r.tz}</div>}
                        </td>
                        <td className="mono whitespace-nowrap text-ink-muted">{r.enabled ? fmtWhen(r.next_start_pdt) : "paused"}</td>
                        <td className="mono text-ink-muted">{r.counts.aired} · {r.counts.delayed} · {r.counts.dropped}</td>
                        <td className="whitespace-nowrap text-right">
                          <button className="btn-quiet" onClick={() => toggle(r)}>{r.enabled ? "Pause" : "Resume"}</button>
                          <button className="btn-quiet" aria-label="Edit rule" title="Edit"
                                  onClick={() => { setErr(null); setForm({ ...blank(), ...r, window_start: r.window_start || "", window_end: r.window_end || "", max_per_hour: r.max_per_hour || "", epg_url: r.epg_url || "", epg_channel: r.epg_channel || "", epg_match: r.epg_match || "", options: { ...defaultOptions(r.overlay_type), ...(r.options || {}), ...(r.options?.target ? { target: toLocalInput(new Date(r.options.target)) } : {}) } }); }}>
                            <IconEdit size={14} />
                          </button>
                          <button className="btn-quiet text-pink-600 hover:bg-pink-50" aria-label="Delete rule" onClick={() => remove(r)}>
                            <IconClose size={14} />
                          </button>
                        </td>
                      </tr>
                      {openRule === r.id && (
                        <tr><td colSpan={5} className="bg-surface-raised">
                          <FireLink rule={r} onLog={onLog} />
                          <OccurrenceList items={occ} />
                        </td></tr>
                      )}
                    </React.Fragment>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </Card>
      </div>

      <div className="min-w-0 space-y-4">
        <Card>
          <CardHeader title="Ad breaks" subtitle="Read from the stream's ad markers (CUE-OUT/IN, DATERANGE, SCTE-35)." />
          <div className="space-y-3 px-5 pb-4">
            <label className="flex items-start gap-3">
              <input type="checkbox" className="mt-1" checked={!!channel.protect_ad_breaks}
                     onChange={(e) => saveSettings({ protect_ad_breaks: e.target.checked })} />
              <span>
                <span className="font-semibold text-ink">Keep overlays out of ad breaks</span>
                <span className="block text-small text-ink-muted">
                  An overlay due during a break waits until it ends. One already on air stops at the break and plays again in full afterwards.
                </span>
              </span>
            </label>
            <div className="flex items-end gap-2">
              <Field label="Wait after a break (seconds)" htmlFor="ad-guard">
                <input id="ad-guard" className="input w-28" type="number" min="0" max="300" step="1" value={guard}
                       onChange={(e) => setGuard(e.target.value)} />
              </Field>
              <button className="btn-ghost btn-sm" disabled={Number(guard) === channel.ad_guard_seconds}
                      onClick={() => saveSettings({ ad_guard_seconds: Number(guard) })}>Save</button>
            </div>
          </div>
          <div className="card-divider" />
          {breaks.length === 0 ? (
            <EmptyState title="No ad breaks seen yet" detail="They appear here as soon as the stream signals one." />
          ) : (
            <div className="max-h-[360px] overflow-auto">
              <table className="table">
                <thead><tr><th>Start</th><th>Length</th><th>Signalled by</th></tr></thead>
                <tbody>
                  {breaks.slice(0, 50).map((b) => (
                    <tr key={b.id}>
                      <td className="mono whitespace-nowrap">{fmtWhen(b.start)}</td>
                      <td className="mono whitespace-nowrap">
                        {b.open ? <span className="chip-pink">open</span> : fmtDur(b.duration)}
                      </td>
                      <td className="text-small text-ink-muted">
                        {b.source}{b.closed_by && b.closed_by !== b.source ? ` · ended by ${b.closed_by}` : ""}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </Card>
      </div>
    </div>
  );
}

const OUTCOME_CHIP = { scheduled: "chip-blue", active: "chip-clean", completed: "chip-neutral",
                       expired: "chip-pink", dropped: "chip-pink" };

function OccurrenceList({ items }) {
  if (!items.length) return <p className="py-2 text-small text-ink-muted">No occurrences yet.</p>;
  return (
    <ul className="divide-y divide-surface-line">
      {items.slice(0, 20).map((o) => {
        const last = [...(o.history || [])].reverse().find((h) => h.event !== "scheduled");
        return (
          <li key={o.id} className="flex flex-wrap items-center gap-2 py-1.5 text-small">
            <span className={OUTCOME_CHIP[o.status] || "chip-neutral"}>{o.status}</span>
            <span className="mono">{fmtWhen(o.start_pdt)}</span>
            {o.replay_of && <span className="chip-violet">replay</span>}
            {last && <span className="text-ink-muted">{last.event.replace("_", " ")}: {humanize(last.reason)}</span>}
          </li>
        );
      })}
    </ul>
  );
}

/** Pick the guide and channel for an EPG rule, showing what is on next. */
function EpgPicker({ form, set }) {
  const [state, setState] = useState({ busy: false, err: null, channels: null });
  async function load() {
    setState({ busy: true, err: null, channels: null });
    try {
      const g = await api.epgChannels(form.epg_url);
      setState({ busy: false, err: null, channels: g.channels });
    } catch (e) { setState({ busy: false, err: e.message, channels: null }); }
  }
  const ch = state.channels?.find((c) => c.id === form.epg_channel);
  return (
    <div className="space-y-2 rounded-tile border border-surface-line bg-surface-raised p-3">
      <Field label="XMLTV guide URL" htmlFor="ru-epg">
        <div className="flex gap-2">
          <input id="ru-epg" className="input" type="url" placeholder="https://…/guide.xml" value={form.epg_url}
                 onChange={(e) => set("epg_url", e.target.value)} />
          <button type="button" className="btn-ghost btn-sm" disabled={!form.epg_url || state.busy} onClick={load}>
            {state.busy ? "Loading…" : "Load"}
          </button>
        </div>
      </Field>
      {state.err && <InlineAlert tone="error">{state.err}</InlineAlert>}
      {(state.channels || form.epg_channel) && (
        <Field label="Channel in the guide" htmlFor="ru-epgch">
          {state.channels ? (
            <select id="ru-epgch" className="input" value={form.epg_channel} onChange={(e) => set("epg_channel", e.target.value)}>
              <option value="">Choose…</option>
              {state.channels.map((c) => <option key={c.id} value={c.id}>{c.name} ({c.id})</option>)}
            </select>
          ) : (
            <input id="ru-epgch" className="input" value={form.epg_channel} onChange={(e) => set("epg_channel", e.target.value)} />
          )}
        </Field>
      )}
      <Field label="Only programmes whose title contains" htmlFor="ru-epgm" hint="Optional, e.g. News.">
        <input id="ru-epgm" className="input" value={form.epg_match} onChange={(e) => set("epg_match", e.target.value)} />
      </Field>
      {ch?.next?.length > 0 && (
        <p className="text-micro text-ink-muted">Next: {ch.next.map((p) => `${new Date(p.start).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })} ${p.title}`).join(" · ")}</p>
      )}
    </div>
  );
}

/** The rule's fire URL (API / webhook trigger) with a button to fire it now. */
function FireLink({ rule, onLog }) {
  const url = api.fireRuleUrl(rule.id);
  const [msg, setMsg] = useState(null);
  async function fire() {
    try {
      const o = await api.fireRule(rule.id);
      setMsg({ tone: "clean", text: `On air at ${new Date(o.start_pdt).toLocaleTimeString()}.` });
      onLog?.(`fired rule “${rule.name}”`);
    } catch (e) { setMsg({ tone: "error", text: e.message }); }
  }
  return (
    <div className="mb-2 space-y-1.5 border-b border-surface-line pb-3 pt-1">
      <p className="field-label">Fire URL · POST, optional JSON body {"{"}"options": {"{"}"title": "…"{"}"}{"}"}</p>
      <div className="flex items-center gap-2">
        <code className="evidence min-w-0 flex-1 truncate" title={url}>{url}</code>
        <CopyButton text={url} />
        <button type="button" className="btn-ghost btn-sm" onClick={fire}>Fire now</button>
      </div>
      {msg && <InlineAlert tone={msg.tone}>{msg.text}</InlineAlert>}
    </div>
  );
}
