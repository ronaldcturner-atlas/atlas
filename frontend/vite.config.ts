import { defineConfig, type Plugin } from 'vite'
import react from '@vitejs/plugin-react'

const backendProxyTarget = process.env.VITE_BACKEND_PROXY_TARGET || 'http://127.0.0.1:8000'

// The local walkthrough never starts an Atlas session or contacts the backend.
const localDemo: Plugin = {
  name: 'atlas-local-demo',
  apply: 'serve',
  configureServer(server) {
    if (server.config.mode === 'test') return
    server.middlewares.use('/playground', (_req, res) => {
      res.writeHead(302, { Location: '/demo', 'Cache-Control': 'no-store' }).end()
    })
    server.middlewares.use('/demo', async (req, res, next) => {
      const host = req.headers.host ?? ''
      res.setHeader('Cache-Control', 'no-store')
      if (!/^(localhost|127\.0\.0\.1)(:\d+)?$/.test(host)) {
        res.writeHead(403).end()
        return
      }
      // Load only the walkthrough. Even an accidental API call from it must
      // be blocked by the browser before reaching the Atlas backend.
      if (req.method === 'GET' && req.url?.split('?')[0] === '/') {
        try {
          const page = await server.transformIndexHtml('/demo', `<!doctype html>
            <html lang="en"><head>
              <meta charset="utf-8">
              <meta name="viewport" content="width=device-width, initial-scale=1">
              <link rel="icon" href="/icons/atlas-192.png">
              <title>Demo | ATLAS Scheduling</title>
            </head><body>
              <div id="root"></div>
              <script type="module" src="/src/playground/main.tsx"></script>
            </body></html>`)
          res.setHeader('Content-Security-Policy',
            `connect-src ws://${host}; form-action 'none'; frame-ancestors 'none'; object-src 'none'; base-uri 'none'`)
          res.writeHead(200, { 'Content-Type': 'text/html; charset=utf-8' }).end(page)
        } catch (error) {
          next(error)
        }
        return
      }
      res.writeHead(404).end()
    })
  },
}

export default defineConfig({
  plugins: [react(), localDemo],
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
