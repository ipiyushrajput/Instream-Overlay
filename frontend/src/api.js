// The path the app is served under (/tvpstudio by default, from VITE_BASE_PATH), without
// the trailing slash. The API, WebSocket and HLS playback all live below it on the SAME
// origin that served this page — nginx in production, the Vite proxy in development — so
// nothing here names a host. Same pattern as Rebuffer-Analyzer's api/client.ts.
const BASE_PATH = import.meta.env.BASE_URL.replace(/\/$/, "");

// Set VITE_API_BASE (e.g. http://<ip>:8030, no prefix) only to call a backend directly,
// bypassing nginx and the Vite proxy.
export const API_BASE = (import.meta.env.VITE_API_BASE || BASE_PATH).replace(/\/$/, "");

/** An absolute URL on this page's origin, for links a user copies into another player. */
export function absoluteUrl(path) {
  return new URL(path, window.location.href).toString();
}

/** The WebSocket for `path` ("/ws"), on whatever origin the API is reached through. */
export function wsUrl(path) {
  const configured = import.meta.env.VITE_WS_BASE;
  if (configured) return `${configured.replace(/\/$/, "")}${path}`;
  const httpUrl = new URL(`${API_BASE}${path}`, window.location.href);
  httpUrl.protocol = httpUrl.protocol === "https:" ? "wss:" : "ws:";
  return httpUrl.toString();
}

async function req(method, path, body) {
  const res = await fetch(`${API_BASE}${path}`, {
    method,
    headers: body ? { "Content-Type": "application/json" } : undefined,
    body: body ? JSON.stringify(body) : undefined,
  });
  const text = await res.text();
  let data;
  try { data = text ? JSON.parse(text) : null; } catch { data = text; }
  if (!res.ok) throw new Error(typeof data === "string" ? data : (data?.detail || res.status));
  return data;
}

export const api = {
  // channels (common + channel-specific)
  ingest: (master_url, name) => req("POST", "/api/ingest", { master_url, name }),
  listChannels: () => req("GET", "/api/channels"),
  getChannel: (id) => req("GET", `/api/channels/${id}`),
  updateChannel: (id, patch) => req("PUT", `/api/channels/${id}`, patch),
  stopChannel: (id) => req("POST", `/api/channels/${id}/stop`),
  startChannel: (id) => req("POST", `/api/channels/${id}/start`),
  deleteChannel: (id) => req("DELETE", `/api/channels/${id}`),
  channelStatus: (id) => req("GET", `/api/channels/${id}/status`),
  channelDebug: (id, v = 0) => req("GET", `/api/channels/${id}/debug?variant_index=${v}`),
  insights: () => req("GET", "/api/insights"),
  channelInsights: (id) => req("GET", `/api/channels/${id}/insights`),

  // overlays
  listOverlays: (id) => req("GET", `/api/channels/${id}/overlays`),
  createRelative: (payload) => req("POST", "/api/overlays/relative", payload),
  createAbsolute: (payload) => req("POST", "/api/overlays", payload),
  deleteOverlay: (id) => req("DELETE", `/api/overlays/${id}`),
  defaults: () => req("GET", "/api/defaults"),
  fromUrl: (url) => req("POST", "/api/overlays/from-url", { url }),
  async uploadImage(file) {
    const fd = new FormData();
    fd.append("file", file);
    const res = await fetch(`${API_BASE}/api/overlays/upload`, { method: "POST", body: fd });
    if (!res.ok) throw new Error(`upload failed: ${res.status}`);
    return res.json();
  },

  health: () => req("GET", "/api/health"),
  healthUrl: `${API_BASE}/api/health`,
  // Absolute, because it is shown to be copied into VLC, ffplay or another player.
  masterUrl: (id) => absoluteUrl(`${API_BASE}/hls/${id}/master.m3u8`),
  raw: req,
};
