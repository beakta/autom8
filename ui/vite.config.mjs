import { defineConfig } from "vite";

export default defineConfig({
  server: {
    proxy: { "/api": process.env.AUTOM8_API_URL || "http://127.0.0.1:8000" },
  },
});
