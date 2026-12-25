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
  return parse(res);
}

/** An Error whose message is readable and whose ``detail`` keeps the server's
 *  structured answer (e.g. {code: "too_early", earliest_start_pdt}). */
export class ApiError extends Error {
  constructor(message, status, detail) {
    super(message);
    this.status = status;
    this.detail = detail;
  }
}

async function parse(res) {
  const text = await res.text();
  let data;
  try { data = text ? JSON.parse(text) : null; } catch { data = text; }
  if (!res.ok) {
    const detail = data && typeof data === "object" ? data.detail : data;
    const message = typeof detail === "string" ? detail
      : (detail?.message || (Array.isArray(detail) ? detail.map((d) => d.msg).join("; ") : null)
         || `HTTP ${res.status}`);
    throw new ApiError(message, res.status, detail);
  }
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
  updateOverlay: (id, patch) => req("PUT", `/api/overlays/${id}`, patch),
  deleteOverlay: (id) => req("DELETE", `/api/overlays/${id}`),
  scheduleWindow: (id) => req("GET", `/api/channels/${id}/schedule-window`),
  segmentThumbUrl: (id, seq) => `${API_BASE}/api/channels/${id}/segments/${seq}/thumb.jpg`,

  // automation + ad breaks
  listRules: (id) => req("GET", `/api/channels/${id}/rules`),
  createRule: (id, body) => req("POST", `/api/channels/${id}/rules`, body),
  updateRule: (ruleId, patch) => req("PUT", `/api/rules/${ruleId}`, patch),
  deleteRule: (ruleId) => req("DELETE", `/api/rules/${ruleId}`),
  ruleOccurrences: (ruleId) => req("GET", `/api/rules/${ruleId}/occurrences`),
  fireRule: (ruleId, body = {}) => req("POST", `/api/rules/${ruleId}/fire`, body),
  fireRuleUrl: (ruleId) => absoluteUrl(`${API_BASE}/api/rules/${ruleId}/fire`),
  epgChannels: (url) => req("GET", `/api/epg/channels?url=${encodeURIComponent(url)}`),
  adBreaks: (id, hours = 24) => req("GET", `/api/channels/${id}/ad-breaks?hours=${hours}`),

  // tracking
  dashboard: (id, hours = 24) => req("GET", `/api/channels/${id}/dashboard?hours=${hours}`),
  alerts: (id, hours = 24) => req("GET", `/api/channels/${id}/alerts?hours=${hours}`),
  asRunCsvUrl: (id, hours = 24) => `${API_BASE}/api/channels/${id}/as-run.csv?hours=${hours}`,
  proofUrl: (overlayId) => `${API_BASE}/api/overlays/${overlayId}/proof.jpg`,

  // overlay library
  overlayTypes: () => req("GET", "/api/overlay-types"),
  listAssets: (type) => req("GET", type ? `/api/assets?overlay_type=${encodeURIComponent(type)}` : "/api/assets"),
  updateAsset: (id, patch) => req("PATCH", `/api/assets/${id}`, patch),
  deleteAsset: (id) => req("DELETE", `/api/assets/${id}`),
  async uploadAsset(overlayType, file, name) {
    const fd = new FormData();
    fd.append("overlay_type", overlayType);
    fd.append("name", name || "");
    fd.append("file", file);
    return parse(await fetch(`${API_BASE}/api/assets`, { method: "POST", body: fd }));
  },
  // Motion art shows as its poster still.
  assetUrl: (asset) => `${API_BASE}/uploads/${encodeURIComponent(asset.poster || asset.filename)}`,
  artThumbUrl: (filename) => `${API_BASE}/uploads/${encodeURIComponent(String(filename).replace(/\.(mov|mp4)$/, ".poster.png"))}`,
  previewUrl: (assetId, { channelId, corner, size, opacity, bust } = {}) => {
    const q = new URLSearchParams();
    if (channelId) q.set("channel_id", channelId);
    if (corner) q.set("corner", corner);
    if (size != null) q.set("size", String(size));
    if (opacity != null) q.set("opacity", String(opacity));
    if (bust) q.set("_", String(bust));
    return `${API_BASE}/api/assets/${assetId}/preview.jpg?${q}`;
  },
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
