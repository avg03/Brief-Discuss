import { defineConfig, loadEnv } from "vite";
import react from "@vitejs/plugin-react";
import tailwindcss from "@tailwindcss/vite";

export default defineConfig(({ mode, command }) => {
  const env = loadEnv(mode, ".", ["VITE_", "VERCEL"]);
  const base = env.VITE_API_BASE_URL?.trim();
  if (base && !/^https?:\/\/[^/?#@\s]+\/?$/i.test(base)) {
    throw new Error("VITE_API_BASE_URL must be an HTTP or HTTPS origin without an API path.");
  }
  if (command === "build" && env.VERCEL === "1" && !base?.startsWith("https://")) {
    throw new Error("Set VITE_API_BASE_URL to the HTTPS Render API origin in Vercel.");
  }
  return {
    plugins: [react(), tailwindcss()],
    server: { proxy: { "/api": "http://127.0.0.1:8000" } },
  };
});

