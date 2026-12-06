import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

// `kite web build` builds into a fresh folder (KITE_WEB_OUT) and swaps it in when the build succeeded.
export default defineConfig({
  plugins: [react()],
  build: {
    outDir: process.env.KITE_WEB_OUT || 'dist',
    emptyOutDir: true,
    chunkSizeWarningLimit: 2000,
    sourcemap: false,
    // Fonts must stay separate files: the web serves a strict CSP with
    // `font-src 'self'`, so a data: font URL inlined by Vite would be blocked
    // (and the E2E console-error gate would fail). 0 disables inlining.
    assetsInlineLimit: 0,
    rollupOptions: {
      output: {
        // React + ReactDOM change only on dependency bumps, while app code
        // changes every deploy: their own chunk keeps the immutable-cache
        // hit across deploys instead of re-downloading ~130KB with every
        // app change (V4-6). Everything else keeps the automatic
        // splitting — forcing Mantine into one vendor chunk would preload
        // page-only components on the first paint.
        manualChunks(id: string) {
          if (/node_modules\/(react|react-dom|scheduler)\//.test(id)) return 'vendor-react'
          return undefined
        },
      },
    },
  },
  // `npm run dev` on a laptop: the API of a `kite web serve --insecure-cookies` on this machine.
  server: { proxy: { '/api': { target: 'http://127.0.0.1:8790', ws: true } } },
})
