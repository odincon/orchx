import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'
import process from 'node:process'

const monitorTarget = process.env.ORCHX_MONITOR_PROXY_TARGET || 'http://127.0.0.1:38765'

export default defineConfig({
  plugins: [react()],
  server: {
    port: 5173,
    proxy: {
      '/api': monitorTarget,
      '/health': monitorTarget,
    },
  },
})
