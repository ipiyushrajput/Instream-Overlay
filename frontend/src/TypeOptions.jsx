import React from "react";
import { Field, SegmentedControl } from "./components/ui";
import { LOGO_CORNERS } from "./lib/overlayTypes.js";
import { TZ, toLocalInput } from "./lib/format.js";

const ANIMATIONS = [
  { value: "fade", label: "Fade" }, { value: "slide", label: "Slide" }, { value: "none", label: "Cut" },
];
const CLOCK_MODES = [{ value: "clock", label: "Clock" }, { value: "countdown", label: "Countdown" }];

/** Options each overlay type starts with. */
export function defaultOptions(type) {
  switch (type) {
    case "logo": return { corner: "top_right", size: 0.08, opacity: 1, animation: "fade" };
    case "qr": return { corner: "bottom_right", size: 0.24, url: "", animation: "fade" };
    case "lower_third": return { title: "", subtitle: "", animation: "slide" };
    case "ticker": return { text: "", speed: 140 };
    case "clock": {
      const t = new Date(Date.now() + 10 * 60000); t.setSeconds(0, 0);
      return { mode: "clock", corner: "top_left", size: 0.075, target: toLocalInput(t) };
    }
    default: return {};
  }
}

/** What is sent to the server: datetimes as instants, the browser's UTC offset for clocks. */
export function serializeOptions(type, o) {
  if (type === "clock") {
    const out = { mode: o.mode, corner: o.corner, size: o.size,
                  tz_offset_minutes: -new Date().getTimezoneOffset() };
    if (o.mode === "countdown" && o.target) out.target = new Date(o.target).toISOString();
    return out;
  }
  return { ...o };
}

/** Whether the options are complete enough to schedule. */
export function optionsError(type, o) {
  if (type === "lower_third" && !o.title?.trim()) return "Add a headline.";
  if (type === "ticker" && !o.text?.trim()) return "Add ticker text.";
  if (type === "clock" && o.mode === "countdown" && !o.target) return "Choose a countdown target.";
  return null;
}

/** The per-type options panel. */
const SOUND = [{ value: "program", label: "Programme" }, { value: "clip", label: "Clip" }];

export default function TypeOptions({ type, value: raw, onChange, idPrefix = "to", asset }) {
  // Fill gaps with the type's defaults, so every input is controlled from the start
  // (options from the previously chosen type can still be in hand for one render).
  const value = { ...defaultOptions(type), ...(raw || {}) };
  const set = (k, v) => onChange({ ...value, [k]: v });
  const id = (k) => `${idPrefix}-${k}`;
  const corner = (
    <SegmentedControl options={LOGO_CORNERS} value={value.corner} onChange={(v) => set("corner", v)} ariaLabel="Corner" />
  );
  const anim = (
    <div>
      <p className="field-label">Animation</p>
      <SegmentedControl options={ANIMATIONS} value={value.animation || "fade"} onChange={(v) => set("animation", v)} ariaLabel="Animation" />
    </div>
  );
  const size = (label, min, max) => (
    <Field label={`${label} · ${Math.round((value.size || 0) * 100)} %`} htmlFor={id("size")}>
      <input id={id("size")} type="range" min={min} max={max} step="0.01" value={value.size}
             onChange={(e) => set("size", Number(e.target.value))} className="w-full" />
    </Field>
  );
  let body = null;
  if ((type === "pip" || type === "double_box") && asset?.motion && asset?.has_audio) {
    body = (
      <div>
        <p className="field-label">Sound</p>
        <SegmentedControl options={SOUND} value={value.audio || "program"} onChange={(v) => set("audio", v)} ariaLabel="Sound" />
      </div>
    );
  } else if (type === "logo") {
    body = <>
      {corner}
      <div className="grid grid-cols-2 gap-3">
        {size("Size", 0.04, 0.25)}
        <Field label={`Opacity · ${Math.round(value.opacity * 100)} %`} htmlFor={id("op")}>
          <input id={id("op")} type="range" min="0.2" max="1" step="0.05" value={value.opacity}
                 onChange={(e) => set("opacity", Number(e.target.value))} className="w-full" />
        </Field>
      </div>
      {anim}
    </>;
  } else if (type === "qr") {
    body = <>
      <Field label="Link" htmlFor={id("url")}>
        <input id={id("url")} className="input" type="url" placeholder="https://…" value={value.url || ""}
               onChange={(e) => set("url", e.target.value)} />
      </Field>
      {corner}
      {size("Size", 0.1, 0.4)}
      {anim}
    </>;
  } else if (type === "lower_third") {
    body = <>
      <Field label="Headline" htmlFor={id("title")}>
        <input id={id("title")} className="input" maxLength={80} value={value.title || ""}
               placeholder="e.g. Live: City Marathon" onChange={(e) => set("title", e.target.value)} />
      </Field>
      <Field label="Second line (optional)" htmlFor={id("sub")}>
        <input id={id("sub")} className="input" maxLength={100} value={value.subtitle || ""}
               onChange={(e) => set("subtitle", e.target.value)} />
      </Field>
      {anim}
    </>;
  } else if (type === "ticker") {
    body = <>
      <Field label="Ticker text" htmlFor={id("text")}>
        <textarea id={id("text")} className="input min-h-[72px]" maxLength={400} value={value.text || ""}
                  onChange={(e) => set("text", e.target.value)} />
      </Field>
      <Field label={`Speed · ${value.speed} px/s`} htmlFor={id("speed")}>
        <input id={id("speed")} type="range" min="40" max="400" step="10" value={value.speed}
               onChange={(e) => set("speed", Number(e.target.value))} className="w-full" />
      </Field>
    </>;
  } else if (type === "clock") {
    body = <>
      <SegmentedControl options={CLOCK_MODES} value={value.mode} onChange={(v) => set("mode", v)} ariaLabel="Clock mode" />
      {value.mode === "countdown" ? (
        <Field label={`Count down to · ${TZ}`} htmlFor={id("target")}>
          <input id={id("target")} className="input" type="datetime-local" step="1" value={value.target || ""}
                 onChange={(e) => set("target", e.target.value)} />
        </Field>
      ) : (
        <p className="text-micro text-ink-muted">{TZ}</p>
      )}
      {corner}
      {size("Size", 0.05, 0.15)}
    </>;
  }
  if (!body) return null;
  return <div className="space-y-2 rounded-tile border border-surface-line bg-surface-raised p-3">{body}</div>;
}
