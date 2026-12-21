import React, { useEffect, useState } from "react";
import { Routes, Route, Navigate, useLocation } from "react-router-dom";
import { Sidebar, useRailCollapsed } from "./components/layout/Sidebar";
import { api } from "./api.js";
import Register from "./pages/Register.jsx";
import ChannelList from "./pages/ChannelList.jsx";
import ApiPage from "./pages/ApiPage.jsx";
import Insights from "./pages/Insights.jsx";
import ChannelConsole from "./pages/ChannelConsole.jsx";
import Library from "./pages/Library.jsx";
import Report from "./pages/Report.jsx";

// What the rail's health chip says about each degraded dependency.
const DEGRADED = {
  database: "The database cannot be reached; channels and overlays are not being saved.",
  ffmpeg: "ffmpeg is missing, so overlays cannot be transcoded.",
  ffprobe: "ffprobe is missing, so channels cannot be probed.",
  disk: "Disk space is low; transcoded segments may stop being written.",
};

/** The backend's health, polled for the rail — the same chip StreamLens shows. */
function useRailHealth() {
  const [health, setHealth] = useState(null);
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    let alive = true;
    const tick = async () => {
      try {
        const h = await api.health();
        if (alive) { setHealth(h); setFailed(false); }
      } catch (e) {
        // /api/health answers 503 with a JSON body when degraded; req() throws on !ok,
        // so fetch the body directly to keep the detail.
        try {
          const res = await fetch(`${api.healthUrl}`);
          const body = await res.json();
          if (alive) { setHealth(body); setFailed(false); }
        } catch { if (alive) setFailed(true); }
      }
    };
    tick();
    const timer = setInterval(tick, 15000);
    return () => { alive = false; clearInterval(timer); };
  }, []);

  if (failed) return { ok: false, label: "Backend offline", detail: "The backend is not answering." };
  if (!health) return { ok: true, label: "Checking", detail: "Asking the backend for its status…" };
  const degraded = health.degraded || [];
  if (degraded.length) {
    return {
      ok: false,
      label: "Degraded",
      detail: degraded.map((d) => DEGRADED[d] || `${d} is failing.`).join(" "),
    };
  }
  const env = (health.env || "local").toUpperCase();
  return { ok: true, label: `Healthy · ${env}`, detail: `${health.channels ?? 0} channel(s) · database, ffmpeg and disk OK.` };
}

export default function App() {
  const [collapsed, setCollapsed] = useRailCollapsed();
  const health = useRailHealth();
  // The printable report stands alone: no rail, nothing but the page.
  if (/^\/channel\/[^/]+\/report\/?$/.test(useLocation().pathname)) {
    return <Routes><Route path="/channel/:id/report" element={<Report />} /></Routes>;
  }

  return (
    <div className="min-h-full">
      <Sidebar collapsed={collapsed} onToggle={() => setCollapsed(!collapsed)} health={health} />
      <main
        className="min-h-screen transition-[margin] duration-150"
        style={{ marginLeft: collapsed ? 72 : 232 }}
      >
        <Routes>
          <Route path="/" element={<Register />} />
          <Route path="/channels" element={<ChannelList />} />
          <Route path="/insights" element={<Insights />} />
          <Route path="/overlays" element={<Library />} />
          <Route path="/api-docs" element={<ApiPage />} />
          {/* The page used to live at /api, which nginx now owns for the REST API. */}
          <Route path="/api" element={<Navigate to="/api-docs" replace />} />
          <Route path="/channel/:id" element={<ChannelConsole />} />
          <Route path="*" element={<Navigate to="/" replace />} />
        </Routes>
      </main>
    </div>
  );
}
