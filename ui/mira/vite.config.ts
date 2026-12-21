import path from "path"
import tailwindcss from "@tailwindcss/vite"
import react from "@vitejs/plugin-react"
import { defineConfig } from "vite"

// https://vite.dev/config/
export default defineConfig({
  experimental: {
    // Script-built URLs (chunks, preloads) resolve against the runtime base
    // path, so one build serves any prefix. HTML and CSS are rewritten by the
    // server when a prefix is set.
    renderBuiltUrl(filename, { hostType }) {
      if (hostType === "js") return { runtime: `window.__withBase(${JSON.stringify("/" + filename)})` }
      return undefined
    },
  },
  plugins: [react(), tailwindcss()],
  resolve: {
    alias: {
      "@": path.resolve(__dirname, "./src"),
    },
  },
})
