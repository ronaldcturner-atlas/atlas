import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

const backendProxyTarget = process.env.VITE_BACKEND_PROXY_TARGET || 'http://127.0.0.1:8000'

export default defineConfig({
  plugins: [react()],
  server: {
    port: 5173,
    watch: {
      // Docker Desktop on Windows can miss filesystem events from bind mounts.
      // Polling keeps the local UI synchronized with source edits reliably.
      usePolling: true,
      interval: 300,
    },
    proxy: {
      '/api': {
        target: backendProxyTarget,
        changeOrigin: true,
        configure: (proxy) => {
          proxy.on('proxyReq', (proxyRequest) => {
            proxyRequest.setHeader('host', 'localhost:8000')
          })
        },
      },
    },
  }
})
