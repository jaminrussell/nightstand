// Drives the main flows in a real browser against the mock API. Each flow has its own mock and port.
//   npm run build && node scripts/flows.mjs [filter]
import { spawn } from 'node:child_process'
import { fileURLToPath } from 'node:url'
import { chromium } from 'playwright'

const root = fileURLToPath(new URL('..', import.meta.url))
const filter = process.argv[2] ?? ''
const browser = await chromium.launch({ executablePath: process.env.CHROME ?? '/usr/bin/chromium' })
const ok = (value, message) => { if (!value) throw new Error(message) }
const phone = { viewport: { width: 390, height: 844 }, hasTouch: true, isMobile: true }

const flows = {
  async 'send from search, then sync'(page, { sync }) {
    await page.goto('/search')
    await page.getByRole('searchbox').fill('beach')
    await page.getByRole('button', { name: 'Send Beach Read to Kobo' }).click()
    await page.getByText('Finding a copy of Beach Read.').waitFor()
    const row = page.getByRole('listitem').filter({ hasText: 'Beach Read' })
    await row.getByText(/Downloading/).waitFor({ timeout: 15000 })
    await row.getByText('Ready to sync').waitFor({ timeout: 25000 })
    ok(!(await page.getByText('On your Kobo').count()), 'claimed "On your Kobo" too early')
    await sync()
    await row.getByText('On your Kobo').waitFor({ timeout: 20000 })
  },
  async 'pick a copy: gone copy, pick, Back closes'(page) {
    await page.goto('/book/w_cmf')
    const pick = page.getByRole('button', { name: 'Pick a copy' })
    await pick.click()
    const drawer = page.getByRole('dialog', { name: 'Pick a copy' })
    await drawer.getByText('Best match').waitFor()
    await page.goBack()
    await drawer.waitFor({ state: 'hidden' })
    ok(page.url().endsWith('/book/w_cmf'), 'Back left the page')
    await pick.click()
    await page.keyboard.press('Escape')
    await drawer.waitFor({ state: 'hidden' })
    ok(await pick.evaluate((el) => el === document.activeElement), 'focus did not return to the button')
    await pick.click()
    await drawer.getByRole('button', { name: /Das Reich/ }).click()
    await drawer.getByText('That copy is no longer available.').waitFor()
    ok(!(await drawer.getByText('Das Reich').count()), 'the gone copy is still listed')
    ok(await drawer.getByRole('button', { name: 'Upload EPUB' }).isVisible(), 'no upload in the picker')
    await drawer.getByRole('button', { name: /box set/ }).click()
    await drawer.waitFor({ state: 'hidden' })
    await page.getByRole('button', { name: /Downloading/ }).waitFor()
    await page.goBack().catch(() => {})
    ok(!page.url().includes('drawer'), 'Back opened the drawer again')
  },
  async 'remove and undo'(page) {
    await page.goto('/shelf')
    await page.getByRole('button', { name: 'More choices for The Silent Patient' }).click()
    await page.getByRole('menuitem', { name: 'Remove from Kobo' }).click()
    const drawer = page.getByRole('dialog')
    ok(!/delete/i.test(await drawer.innerText()), 'the word delete appears')
    await drawer.getByRole('button', { name: 'Remove from Kobo' }).click()
    const card = page.getByRole('listitem').filter({ hasText: 'The Silent Patient' })
    await card.getByText('Leaves at next sync').waitFor()
    await page.getByRole('button', { name: 'Undo' }).click()
    await card.getByText('On your Kobo').waitFor()
  },
  async 'upload shows progress and a live result'(page) {
    await page.goto('/shelf')
    await page.getByRole('button', { name: 'Upload EPUB' }).click()
    const files = page.locator('input[type=file]')
    await files.setInputFiles({ name: 'paper.pdf', mimeType: 'application/pdf', buffer: Buffer.from('%PDF') })
    await page.getByText("That's a PDF. This app sends EPUB books.").waitFor()
    await files.setInputFiles({ name: 'beach.epub', mimeType: 'application/epub+zip', buffer: Buffer.alloc(200000, 1) })
    const drawer = page.getByRole('dialog')
    await drawer.getByText('Beach Read').waitFor()
    await drawer.getByText('Ready to sync').waitFor({ timeout: 15000 })
  },
  async 'rail and page places return after Back'(page) {
    await page.goto('/')
    const rail = page.getByRole('list', { name: 'Romantasy & fantasy' })
    await rail.scrollIntoViewIfNeeded()
    await rail.evaluate((el) => { el.scrollLeft = 260 })
    await page.waitForTimeout(150)
    const before = await page.evaluate(() => window.scrollY)
    await rail.getByRole('link', { name: /Cruel Prince/ }).click()
    await page.getByRole('heading', { level: 1, name: 'The Cruel Prince' }).waitFor()
    await page.waitForTimeout(400)
    ok((await page.evaluate(() => window.scrollY)) === 0, 'the book page did not start at the top')
    ok(await page.evaluate(() => document.activeElement?.tagName === 'H1'), 'focus is not on the heading')
    await page.getByRole('button', { name: 'Back' }).click()
    await rail.waitFor()
    await page.waitForTimeout(400)
    const [y, x] = [await page.evaluate(() => window.scrollY), await rail.evaluate((el) => el.scrollLeft)]
    ok(Math.abs(y - before) < 5 && Math.abs(x - 260) < 60, `places lost: page ${before} to ${y}, rail 260 to ${x}`)
  },
  async 'a slow old search never wins'(page) {
    await page.route(/\/api\/search\?q=co(&|$)/, async (route) => { await new Promise((r) => setTimeout(r, 1500)); await route.continue().catch(() => {}) })
    await page.goto('/search')
    const field = page.getByRole('searchbox')
    await field.pressSequentially('co')
    await page.waitForTimeout(400)
    await field.fill('dune')
    await page.getByRole('listitem').filter({ hasText: 'Frank Herbert' }).waitFor()
    await page.waitForTimeout(1600)
    ok(!(await page.getByText('A Court of').count()), 'old results replaced the new ones')
    await page.route(/\/api\/search/, (route) => route.fulfill({ status: 503, contentType: 'application/json', body: '{"error":{"code":"SEARCH_UNAVAILABLE","message":"x","retryable":false,"details":{}}}' }))
    await field.fill('gone')
    await page.getByText("Search isn't responding.").waitFor()
    ok(!(await page.getByText('No books match').count()), 'an error looks like "no results"')
  },
  async 'offline: banner, saved shelf, no sending'(page, { context }) {
    await page.goto('/shelf')
    await page.getByText('Iron Flame').first().waitFor()
    await page.waitForTimeout(2300) // the cache writes every 2 s
    await page.evaluate(() => navigator.serviceWorker.ready)
    await context.setOffline(true)
    await page.reload()
    await page.getByText("You're offline. Showing what we saved last time.").waitFor()
    await page.getByText('Iron Flame').first().waitFor()
    await page.getByRole('link', { name: 'Discover' }).click()
    await page.getByRole('link', { name: 'Onyx Storm', exact: true }).waitFor()
    ok(await page.getByRole('button', { name: 'Send to Kobo' }).isDisabled(), 'sending is possible offline')
    await context.setOffline(false)
    await page.getByText("You're offline").waitFor({ state: 'hidden' })
  },
  async 'setup wizard hears the first sync'(page, { sync }) {
    await page.goto('/settings/kobo?step=2')
    const line = page.getByTestId('conf-line')
    await line.waitFor()
    ok(!(await line.innerText()).includes('3f9a1c5e'), 'the private line is not masked')
    await page.getByRole('button', { name: 'Show', exact: true }).click()
    ok((await line.innerText()) === 'api_endpoint=https://books.example.test/kobo/3f9a1c5e7b2d4860a1c3e5f70918273645', 'the line is wrong')
    await page.getByRole('button', { name: 'I changed the line' }).click()
    await page.getByText('Waiting for your Kobo…').waitFor()
    await page.waitForTimeout(500)
    await sync()
    await page.getByText(/Your Kobo is connected to Nightstand\. First sync today at/).waitFor({ timeout: 8000 })
  },
  async 'signed out: sign in and return'(page) {
    await page.goto('/series/s_emp')
    await page.waitForURL(/\/login\?next=%2Fseries%2Fs_emp/)
    await page.getByRole('button', { name: 'Sam' }).click()
    await page.getByLabel('PIN').fill('000000')
    await page.getByRole('button', { name: 'Sign in' }).click()
    await page.getByText("That PIN isn't right.").waitFor()
    await page.getByLabel('PIN').fill('123456')
    await page.getByRole('button', { name: 'Sign in' }).click()
    await page.getByRole('heading', { level: 1, name: 'The Empyrean' }).waitFor()
    await page.getByRole('link', { name: 'Activity' }).click()
    await page.getByRole('link', { name: 'Settings' }).click()
    await page.getByRole('button', { name: 'Sign out' }).click()
    await page.waitForURL(/\/login/)
  },
  async 'first run goes to setup'(page) {
    await page.goto('/')
    await page.waitForURL(/\/setup/)
    await page.getByLabel('Setup code').fill('abc')
    await page.getByLabel('Your name').fill('Sam')
    await page.getByLabel(/Choose a PIN/).fill('123456')
    await page.getByLabel('PIN again').fill('123457')
    await page.getByRole('button', { name: 'Finish setup' }).click()
    await page.getByText("The two PINs don't match.").waitFor()
    await page.getByLabel('PIN again').fill('123456')
    await page.getByRole('button', { name: 'Finish setup' }).click()
    await page.getByRole('heading', { level: 1, name: 'Set up your Kobo' }).waitFor()
  },
  async 'evening theme survives a reload, main button is above the fold'(page) {
    await page.goto('/settings')
    await page.getByText('Evening', { exact: true }).click()
    await page.reload()
    ok((await page.evaluate(() => document.documentElement.dataset.theme)) === 'evening', 'the theme was lost')
    ok((await page.locator('meta[name=theme-color]').getAttribute('content')) === '#1B1613', 'theme-color was not updated')
    for (const size of [{ width: 390, height: 844 }, { width: 375, height: 667 }]) {
      await page.setViewportSize(size)
      for (const id of ['w_cwr', 'w_ew', 'w_os']) {
        await page.goto(`/book/${id}`)
        const box = await page.getByRole('button', { name: 'Send to Kobo' }).boundingBox()
        ok(box && box.y + box.height <= size.height - 64, `button is below the fold for ${id} at ${size.width}x${size.height}: ${box?.y}`)
      }
    }
    await page.mouse.wheel(0, 900)
    await page.waitForTimeout(400)
    ok((await page.getByRole('button', { name: 'Send to Kobo' }).last().boundingBox()).y > 500, 'no compact bar after scrolling')
  },
}
const env = { 'signed out: sign in and return': { SIGNED_OUT: '1' }, 'first run goes to setup': { SIGNED_OUT: '1', NEEDS_SETUP: '1' } }

async function run([name, flow], index) {
  const mockPort = 8910 + index, port = 4810 + index
  const base = `http://127.0.0.1:${port}`
  const kids = [
    spawn('node', ['tests/fixtures/mock-api.mjs'], { cwd: root, env: { ...process.env, ...env[name], PORT: mockPort, SPEED: 3 }, stdio: 'ignore' }),
    spawn('node', ['node_modules/vite/bin/vite.js', 'preview', '--port', port, '--strictPort', '--host', '127.0.0.1'], { cwd: root, env: { ...process.env, NIGHTSTAND_BACKEND: `http://127.0.0.1:${mockPort}` }, stdio: 'ignore' }),
  ]
  const context = await browser.newContext({ ...phone, baseURL: base, serviceWorkers: name.startsWith('offline') ? 'allow' : 'block' })
  context.setDefaultTimeout(8000)
  const page = await context.newPage()
  const errors = []
  page.on('pageerror', (e) => errors.push(e.message))
  try {
    for (let i = 0; i < 60; i++) {
      if (await fetch(`${base}/api/session`).then((r) => r.ok, () => false)) break
      await new Promise((r) => setTimeout(r, 200))
    }
    await flow(page, { context, sync: () => fetch(`http://127.0.0.1:${mockPort}/api/_test/kobo-sync`, { method: 'POST' }) })
    ok(errors.length === 0, `page errors: ${errors.join('; ')}`)
    console.log(`PASS  ${name}`)
    return true
  } catch (e) {
    console.log(`FAIL  ${name}\n      ${String(e.message).split('\n').slice(0, 6).join('\n      ')}\n      at ${page.url()}`)
    if (process.env.OUT) await page.screenshot({ path: `${process.env.OUT}/fail-${index}.png` })
    return false
  } finally {
    await context.close()
    kids.forEach((k) => k.kill())
  }
}
// Four at a time: quick, and light on the machine.
const queue = Object.entries(flows).map((f, i) => [f, i]).filter(([[name]]) => name.includes(filter))
const results = []
await Promise.all([1, 2, 3, 4].map(async () => { while (queue.length) results.push(await run(...queue.shift())) }))
await browser.close()
console.log(`${results.filter(Boolean).length} of ${results.length} flows passed`)
process.exit(results.every(Boolean) ? 0 : 1)
