// Renders the PWA icons from assets/icon.svg. Run: npm run icons
import { copyFileSync, readFileSync, writeFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { Resvg } from '@resvg/resvg-js'

const root = (path) => fileURLToPath(new URL(path, import.meta.url))
const source = root('../../assets/icon.svg')
const out = (name) => root(`../public/icons/${name}`)
const svg = readFileSync(source, 'utf8')

// iOS and maskable icons are cropped by the system, so they need a full-bleed square.
const square = svg.replace('rx="14"', 'rx="0"')
// Maskable art must stay inside the central 80% circle.
const maskable = square.replace('<g id="book">', '<g id="book" transform="translate(32 32) scale(.84) translate(-32 -32)">')

const render = (markup, size, name) => {
  const png = new Resvg(markup, { fitTo: { mode: 'width', value: size } }).render().asPng()
  writeFileSync(out(name), png)
  console.log(`${name} ${size}px ${png.length} bytes`)
}

render(svg, 192, 'icon-192.png')
render(svg, 512, 'icon-512.png')
render(maskable, 512, 'icon-maskable-512.png')
render(square, 180, 'apple-touch-icon-180.png')
render(svg, 32, 'favicon-32.png')
copyFileSync(source, out('icon.svg'))
