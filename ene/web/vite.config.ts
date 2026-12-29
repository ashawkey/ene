import react from '@vitejs/plugin-react'
import type { Plugin } from 'vite'
import { defineConfig } from 'vitest/config'

// Keep only woff2 KaTeX fonts in the production bundle; all supported browsers read woff2.
function katexWoff2Only(): Plugin {
  return {
    name: 'katex-woff2-only',
    enforce: 'pre',
    transform(code, id) {
      if (!/\/katex\/dist\/katex\.min\.css(?:\?.*)?$/.test(id)) return null
      return {
        code: code.replace(/,url\(fonts\/[^)]+\.(?:woff|ttf)\)\s*format\("(?:woff|truetype)"\)/g, ''),
        map: null,
      }
    },
  }
}

export default defineConfig({
  plugins: [react(), katexWoff2Only()],
  publicDir: '../../docs/public',
  build: {
    chunkSizeWarningLimit: 1200,
    // Keep fonts as `/assets/` files so they satisfy the hub's `default-src 'self'` CSP.
    assetsInlineLimit: 0,
  },
  server: {
    proxy: {
      // Keep guest documents in Vite. Forward only API requests, with the
      // original Host and Origin headers so the hub can check them.
      '^(?:/s/[^/?]+)?/api(?:/|\\?|$)': {
        target: 'http://127.0.0.1:8765',
        ws: true,
      },
    },
  },
  test: {
    environment: 'jsdom',
    globals: true,
    setupFiles: './src/test-setup.ts',
  },
})
