// Opens every page at phone and desktop size. Saves screenshots and checks layout, targets and axe.
//   BASE=http://127.0.0.1:4790 OUT=/tmp/shots node scripts/shots.mjs [filter]
import AxeBuilder from '@axe-core/playwright'
import { chromium } from 'playwright'

const BASE = process.env.BASE ?? 'http://127.0.0.1:4790'
const OUT = process.env.OUT
const filter = process.argv[2] ?? ''
const PAGES = {
  discover: '/', browse: '/browse/romantasy', search: '/search?q=court', searchempty: '/search', searchnone: '/search?q=zzzz', typo: '/search?q=sara%20j%20mass',
  book: '/book/w_os', bookpick: '/book/w_cmf', bookworking: '/book/w_hp', bookready: '/book/w_phm', bookreading: '/book/w_ctr', bookhelp: '/book/w_gg',
  series: '/series/s_emp', author: '/author/a_maas', shelf: '/shelf', activity: '/activity', settings: '/settings',
  setup1: '/settings/kobo', setup2: '/settings/kobo?step=2', setup3: '/settings/kobo?step=3',
  dpick: '/book/w_cmf?drawer=pick&job=j_2', dupload: '/shelf?drawer=upload', dsync: '/shelf?drawer=sync', dremove: '/shelf?drawer=remove&item=5',
}
const VIEWS = {
  m: { viewport: { width: 390, height: 844 }, hasTouch: true, isMobile: true, deviceScaleFactor: 2 },
  t: { viewport: { width: 820, height: 1100 } },
  d: { viewport: { width: 1440, height: 900 } },
  s: { viewport: { width: 320, height: 640 }, hasTouch: true, isMobile: true },
}
const browser = await chromium.launch({ executablePath: process.env.CHROME ?? '/usr/bin/chromium' })
const problems = []

async function visit(viewName, theme) {
  const context = await browser.newContext({ ...VIEWS[viewName], serviceWorkers: 'block', reducedMotion: 'reduce' })
  await context.addInitScript((t) => localStorage.setItem('nightstand-theme', t), theme)
  const open = async ([name, path]) => {
    const id = `${name}-${viewName}-${theme}`
    if (!id.includes(filter)) return
    const page = await context.newPage()
    const fail = (m) => problems.push(`${id}: ${m}`)
    page.on('console', (m) => m.type() === 'error' && !/404/.test(m.text()) && fail(`console: ${m.text().slice(0, 200)}`))
    page.on('pageerror', (e) => fail(`page error: ${e.message}`))
    await page.goto(BASE + path)
    await page.waitForLoadState('networkidle', { timeout: 1500 }).catch(() => {})
    await page.waitForTimeout(250)
    const wide = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth)
    if (wide > 0) fail(`page scrolls sideways by ${wide}px`)
    if (viewName === 'm') {
      const small = await page.evaluate(() =>
        [...document.querySelectorAll('a, button, select, summary, input:not([type=radio]):not([type=file])')].flatMap((el) => {
          const r = el.getBoundingClientRect()
          if (!r.width || el.closest('[aria-hidden="true"]') || el.classList.contains('sr-only') || el.closest('p')) return []
          const after = getComputedStyle(el, '::after').position === 'absolute' // stretched row link
          return r.height < 43.5 && !after ? [`${el.textContent.trim().slice(0, 24) || el.getAttribute('aria-label')} ${Math.round(r.width)}x${Math.round(r.height)}`] : []
        }))
      if (small.length) fail(`small targets: ${[...new Set(small)].join(' | ')}`)
    }
    if (viewName !== 's') {
      const axe = await new AxeBuilder({ page }).analyze()
      for (const v of axe.violations.filter((x) => ['serious', 'critical', 'moderate'].includes(x.impact)))
        fail(`axe ${v.impact} ${v.id}: ${v.nodes.slice(0, 2).map((n) => n.target.join(' ') + ' ' + (n.any[0]?.message ?? '')).join(' || ').slice(0, 400)}`)
    }
    if (OUT) await page.screenshot({ path: `${OUT}/${id}.png` })
    await page.close()
  }
  // Three pages at a time in each window keeps a full run well under a minute.
  const queue = Object.entries(PAGES)
  await Promise.all([1, 2, 3].map(async () => { while (queue.length) await open(queue.shift()) }))
  await context.close()
}
await Promise.all([visit('m', 'day'), visit('m', 'evening'), visit('d', 'day'), visit('d', 'evening'), visit('t', 'day'), visit('s', 'day')])
await browser.close()
console.log(problems.length ? problems.join('\n') : 'No problems found.')
process.exit(problems.length ? 1 : 0)
