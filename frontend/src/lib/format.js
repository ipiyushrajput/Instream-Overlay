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
