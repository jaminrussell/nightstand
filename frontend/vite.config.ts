import { fileURLToPath } from 'node:url'
import tailwindcss from '@tailwindcss/vite'
import react from '@vitejs/plugin-react'
import { defineConfig } from 'vite'
import { VitePWA } from 'vite-plugin-pwa'
import { APP_NAME } from './src/app/config.ts'

const backend = process.env.NIGHTSTAND_BACKEND ?? 'http://127.0.0.1:8787'

export default defineConfig({
  resolve: { alias: { '@': fileURLToPath(new URL('./src', import.meta.url)) } },
  plugins: [
    react(),
    tailwindcss(),
    VitePWA({
      // "prompt" never reloads by itself. AppShell applies a waiting version on a tab change.
      registerType: 'prompt',
      injectRegister: false,
      includeAssets: ['icons/favicon-32.png', 'icons/icon.svg', 'icons/apple-touch-icon-180.png'],
      useCredentials: true,
      manifest: {
        id: '/',
        name: APP_NAME,
        short_name: APP_NAME,
        description: 'Find a book, tap once, read it on your Kobo.',
        lang: 'en',
        start_url: '/',
        scope: '/',
        display: 'standalone',
        background_color: '#FAF7F2',
        theme_color: '#FAF7F2',
        categories: ['books'],
        icons: [
          { src: '/icons/icon-192.png', sizes: '192x192', type: 'image/png', purpose: 'any' },
          { src: '/icons/icon-512.png', sizes: '512x512', type: 'image/png', purpose: 'any' },
          { src: '/icons/icon-maskable-512.png', sizes: '512x512', type: 'image/png', purpose: 'maskable' },
        ],
        shortcuts: [
          { name: 'Search', url: '/search', icons: [{ src: '/icons/icon-192.png', sizes: '192x192' }] },
          { name: 'My Kobo', url: '/shelf', icons: [{ src: '/icons/icon-192.png', sizes: '192x192' }] },
        ],
      },
      workbox: {
        globPatterns: ['**/*.{js,css,html}', 'assets/*-latin-wght-normal-*.woff2'],
        navigateFallback: '/index.html',
        navigateFallbackDenylist: [/^\/api/, /^\/kobo/, /^\/opds/, /^\/assets/],
        cleanupOutdatedCaches: true,
        runtimeCaching: [
          {
            // Cover images are the only thing under /api the worker may touch.
            urlPattern: ({ url, sameOrigin }) => sameOrigin && url.pathname.startsWith('/api/covers/'),
            handler: 'CacheFirst',
            options: {
              cacheName: 'covers',
              cacheableResponse: { statuses: [200], headers: { 'X-Cover-Source': 'upstream' } },
              expiration: { maxEntries: 300, maxAgeSeconds: 30 * 24 * 60 * 60, purgeOnQuotaError: true },
            },
          },
        ],
      },
    }),
  ],
  server: {
    proxy: Object.fromEntries(['/api', '/kobo', '/opds'].map((path) => [path, { target: backend, changeOrigin: false }])),
  },
  build: { target: ['es2022', 'safari16.4'], sourcemap: false, assetsInlineLimit: 0 },
})
