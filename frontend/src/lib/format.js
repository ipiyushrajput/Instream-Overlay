// Times are entered and shown in the browser's own time zone; the server works in
// stream time (PROGRAM-DATE-TIME), which is an absolute instant, so the two meet in UTC.
export const TZ = Intl.DateTimeFormat().resolvedOptions().timeZone;
const pad = (n) => String(n).padStart(2, "0");
export const toLocalInput = (d) =>
  `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
export const fmtTime = (d) => (d ? d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" }) : "-");


// Server-side reasons carry ISO instants ("ad break 2026-12-21T10:54:30+00:00 – …");
// show them as local clock times.
const ISO = /\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?/g;
export function humanize(text) {
  if (!text) return "";
  return String(text).replace(ISO, (m) => {
    const d = new Date(m);
    return Number.isNaN(d.getTime()) ? m : d.toLocaleTimeString();
  });
}
