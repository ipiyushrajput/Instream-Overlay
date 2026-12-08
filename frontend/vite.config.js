import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// The backend's port: TVPS_PORT, or 8030.
const backend = `127.0.0.1:${process.env.TVPS_PORT || 8030}`;

// The path the app is served under, e.g. https://tvplus-self-serve-dev.samsungcloud.tv/tvpstudio/.
// The page, the API (/tvpstudio/api), the WebSocket (/tvpstudio/ws) and HLS playback
// (/tvpstudio/hls …) all live below it, so the app shares a host with other sites without
// claiming `/`. VITE_BASE_PATH=/ serves it at the root. Same pattern as Rebuffer-Analyzer.
const trimmed = (process.env.VITE_BASE_PATH || "/tvpstudio/").replace(/^\/+|\/+$/g, "");
const prefix = trimmed ? `/${trimmed}` : "";
const base = `${prefix}/`;

// The backend serves /api, /ws, /hls … with no prefix; nginx strips it in production and
// these proxies strip it here, so the app uses the same paths in development as behind nginx.
const strip = (path) => path.slice(prefix.length);
const http = () => ({ target: `http://${backend}`, changeOrigin: true, rewrite: strip });
// Keys end in "/" (or are anchored) because Vite matches them as prefixes: a bare
// `${prefix}/api` would also capture the UI page `${prefix}/api-docs`.
const proxy = {
  [`${prefix}/api/`]: http(),
  [`${prefix}/hls/`]: http(),
  [`${prefix}/manifest/`]: http(),
  [`${prefix}/rendition/`]: http(),
  [`${prefix}/segment/`]: http(),
  [`${prefix}/uploads/`]: http(),
  [`^${prefix}/ws$`]: { target: `ws://${backend}`, ws: true, rewrite: strip },
};

export default defineConfig({
  base,
  plugins: [react()],
  server: { host: true, port: 5173, proxy },
  // `vite preview` serves the production bundle where nginx is not available (a Windows
  // run, or a local check of the build) and proxies the same paths, so the built app
  // talks to the backend exactly as it does behind nginx.
  preview: { host: true, port: 8070, proxy },
  build: {
    outDir: "dist",
    sourcemap: false,
    // hls.js is ~520 kB on its own and is one library, not something to split further.
    chunkSizeWarningLimit: 600,
    rollupOptions: {
      output: { manualChunks: { hls: ["hls.js"], react: ["react", "react-dom", "react-router-dom"] } },
    },
  },
});
