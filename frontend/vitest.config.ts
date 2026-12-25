import { fileURLToPath } from 'node:url'
import react from '@vitejs/plugin-react'
import { defineConfig } from 'vitest/config'

export default defineConfig({
  plugins: [react()],
  resolve: { alias: { '@': fileURLToPath(new URL('./src', import.meta.url)) } },
  test: {
    globals: true,
    environment: 'jsdom',
    setupFiles: ['./tests/setup.ts'],
    include: ['src/**/*.test.{ts,tsx}', 'tests/unit/**/*.test.{ts,tsx}'],
    // A fixed offset, 8 hours behind UTC. The rules of a real place can change: British Columbia
    // stopped changing its clocks in 2026, so a test in America/Vancouver depends on the age of tzdata.
    env: { TZ: 'Etc/GMT+8' },
    restoreMocks: true,
  },
})
