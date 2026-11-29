import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// /api is proxied to the FraudLens API (uv run fraudlens serve). The ledger gateway's SSE stream is
// read directly from the URL the API reports in /api/config.
export default defineConfig({
  plugins: [react()],
  server: {
    port: 5173,
    proxy: { "/api": "http://127.0.0.1:8000" },
    fs: { allow: [".."] },
  },
});
