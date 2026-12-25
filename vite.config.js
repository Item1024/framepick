import { defineConfig } from "vite"
import vue from "@vitejs/plugin-vue"

export default defineConfig({
  plugins: [vue()],
  build: {
    outDir: "static/build",
    rollupOptions: {
      input: "frontend/main.ts",
      output: { entryFileNames: "app.js" },
    },
  },
})
