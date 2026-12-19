import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'
import { copyFileSync } from 'node:fs'

// Build only the verified walkthrough, with no Atlas shell, public directory,
// local guest sign-in, service worker, .env files or backend proxy.
export default defineConfig({
  envDir: false,
  publicDir: false,
  plugins: [react(), {
    name: 'demo-logo',
    writeBundle() { copyFileSync('public/atlas-logo.png', '../demo/dist/atlas-logo.png') },
  }],
  build: {
    outDir: '../demo/dist',
    emptyOutDir: true,
    cssCodeSplit: false,
    rollupOptions: {
      input: 'src/playground/VerifiedDemo.tsx',
      output: { entryFileNames: 'walkthrough.js', assetFileNames: '[name][extname]' },
    },
  },
})
