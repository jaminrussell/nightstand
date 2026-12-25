// First-load budget from SPEC-UI.md section 8: 180 KB of JS (gzip) and 120 KB of fonts.
import { readdirSync, readFileSync, statSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { gzipSync } from 'node:zlib'

const dist = fileURLToPath(new URL('../dist/', import.meta.url))
const html = readFileSync(`${dist}index.html`, 'utf8')
const first = [...html.matchAll(/(?:src|href)="\/(assets\/[^"]+\.js)"/g)].map((m) => m[1])
const js = first.reduce((sum, f) => sum + gzipSync(readFileSync(dist + f)).length, 0) / 1000
const fonts = readdirSync(`${dist}assets`).filter((f) => f.endsWith('.woff2'))
  .reduce((sum, f) => sum + statSync(`${dist}assets/${f}`).size, 0) / 1000

console.log(`First-load JS ${js.toFixed(1)} KB gzip of 180. Fonts ${fonts.toFixed(1)} KB of 120.`)
if (js > 180 || fonts > 120) process.exit(1)
