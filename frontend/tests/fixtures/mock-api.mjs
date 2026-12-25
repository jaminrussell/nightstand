// A small stand-in for the backend, for UI work and browser checks. No request leaves the machine.
//   node tests/fixtures/mock-api.mjs            (port 8899)
//   NIGHTSTAND_BACKEND=http://127.0.0.1:8899 npm run dev
// COVERS_DIR may point to a folder of <work id>.jpg files. Without it, covers are typeset.
import { existsSync, readFileSync } from 'node:fs'
import { createServer } from 'node:http'

const PORT = Number(process.env.PORT ?? 8899)
const SPEED = Number(process.env.SPEED ?? 1)
const now = () => Date.now()
const iso = (ms) => new Date(ms).toISOString()
const ago = (minutes) => iso(now() - minutes * 60_000)

const A = (id, name) => ({ id, name })
const yarros = A('a_yarros', 'Rebecca Yarros'), maas = A('a_maas', 'Sarah J. Maas'), henry = A('a_henry', 'Emily Henry')
const S = (id, name, position, total) => ({ id, name, position, total, confidence: 'provider' })
const emp = (n) => S('s_emp', 'The Empyrean', n, 5), acotar = (n) => S('s_acotar', 'A Court of Thorns and Roses', n, null)
const synopsis =
  '<p>Twenty-year-old Violet Sorrengail was supposed to enter the Scribe Quadrant, living a quiet life among books and history. Now, the commanding general, also known as her tough-as-talons mother, has ordered Violet to join the hundreds of candidates striving to become the elite of Navarre: dragon riders.</p><p>But when you are smaller than everyone else and your body is brittle, death is only a heartbeat away, because dragons do not bond to fragile humans. They incinerate them.</p><p>With fewer dragons willing to bond than cadets, most would kill Violet to better their own chances of success.</p>'
const work = (id, title, author, year, extra = {}) => ({
  id, title, subtitle: null, authors: [author], cover_url: `/api/covers/${id}?v=1`, year, release_date: null, series: null,
  genres: ['Fantasy', 'Romance'], kind: 'book', rating: { value: 4.6, count: 2_143_000, source: 'Apple Books' }, instant: false,
  library: null, job: null, reason: null, ...extra,
})
const works = [
  work('w_fw', 'Fourth Wing', yarros, 2023, { series: emp('1') }),
  work('w_if', 'Iron Flame', yarros, 2023, { series: emp('2') }),
  work('w_os', 'Onyx Storm', yarros, 2025, { series: emp('3'), reason: 'Next after Iron Flame' }),
  work('w_e4', 'Untold Empyrean Four', yarros, 2027, { series: emp('4'), release_date: '2027-05-12', cover_url: null }),
  work('w_ctr', 'A Court of Thorns and Roses', maas, 2015, { series: acotar('1') }),
  work('w_cmf', 'A Court of Mist and Fury', maas, 2016, { series: acotar('2') }),
  work('w_cwr', 'A Court of Wings and Ruin', maas, 2017, { series: acotar('3') }),
  work('w_cfs', 'A Court of Frost and Starlight', maas, 2018, { series: acotar('3.5') }),
  work('w_csf', 'A Court of Silver Flames', maas, 2021, { series: acotar('4') }),
  work('w_br', 'Beach Read', henry, 2020), work('w_bl', 'Book Lovers', henry, 2022),
  work('w_hp', 'Happy Place', henry, 2023), work('w_fs', 'Funny Story', henry, 2024),
  work('w_pwm', 'People We Meet on Vacation', henry, 2021),
  work('w_sp', 'The Silent Patient', A('a_mich', 'Alex Michaelides'), 2019),
  work('w_gg', 'Gone Girl', A('a_flynn', 'Gillian Flynn'), 2012),
  work('w_hm', 'The Housemaid', A('a_mcf', 'Freida McFadden'), 2022),
  work('w_phm', 'Project Hail Mary', A('a_weir', 'Andy Weir'), 2021),
  work('w_du', 'Dune', A('a_herb', 'Frank Herbert'), 1965),
  work('w_cr', 'The Cruel Prince', A('a_black', 'Holly Black'), 2018),
  work('w_pp', 'Pride and Prejudice', A('a_aus', 'Jane Austen'), 1813, { instant: true }),
  work('w_je', 'Jane Eyre', A('a_bronte', 'Charlotte Brontë'), 1847, { instant: true }),
  work('w_dr', 'Dracula', A('a_stoker', 'Bram Stoker'), 1897, { instant: true }),
  work('w_ew', 'The Seven Husbands of Evelyn Hugo', A('a_reid', 'Taylor Jenkins Reid'), 2017),
]
const byId = new Map(works.map((w) => [w.id, w]))

let itemId = 1
const library = new Map()
const own = (id, extra = {}) => {
  const w = byId.get(id)
  const item = {
    id: itemId++, work_id: id, title: w.title, author: w.authors[0].name, cover_url: w.cover_url, series_name: w.series?.name ?? null,
    series_position: w.series?.position ?? null, format: 'kepub', size_bytes: 2_400_000, on_kobo: true, kobo_status: 'confirmed', warning: null,
    ready_at: ago(3000), downloaded_by_kobo_at: ago(2900), confirmed_at: ago(2900), reading: null, collections: [], added_at: ago(3000 - itemId), ...extra,
  }
  library.set(item.id, item)
  return item
}
const reading = (status, progress, minutes, restore_to = null) => ({ status, progress, minutes_left: null, updated_at: ago(minutes), restore_to })
own('w_fw', { reading: reading('Finished', 98, 20_000) })
own('w_if', { reading: reading('Finished', 100, 9_000) })
own('w_ctr', { reading: reading('Reading', 42, 130) })
own('w_bl', { reading: reading('Reading', 1, 200, 43) })
own('w_sp')
own('w_phm', { kobo_status: 'waiting', downloaded_by_kobo_at: null, confirmed_at: null, ready_at: ago(12) })
own('w_hm', { kobo_status: 'removing', on_kobo: false })
own('w_du', { kobo_status: 'off', on_kobo: false })

const jobs = new Map()
const events = []
const log = (job, message) => events.unshift({ at: iso(now()), job_id: job.id, title: job.title, state: job.state, message })
let jobNo = 1
function makeJob(work_id, state, extra = {}) {
  const w = byId.get(work_id)
  const job = {
    id: `j_${jobNo++}`, origin: 'request', work_id, title: w?.title ?? 'A file', state, progress: null, bytes_done: null, bytes_total: null,
    state_changed_at: iso(now()), progress_at: null, status_text: '', reason_code: null, reason: null, actions: ['cancel'], candidate_count: 0,
    replaces_item_id: null, library_item_id: null, providers: [], keep_looking_until: null, created_at: iso(now()), updated_at: iso(now()), mode: 'auto', ...extra,
  }
  jobs.set(job.id, job)
  log(job, state)
  return job
}
const move = (job, state, extra = {}) => {
  Object.assign(job, { state, state_changed_at: iso(now()), updated_at: iso(now()) }, extra)
  log(job, state)
}
makeJob('w_gg', 'FAILED', { reason_code: 'NO_COPIES', reason: 'No EPUB found in 2 sources.', actions: ['retry', 'upload'], providers: [{ name: 'Shelfmark', result: 'empty', message: null }, { name: 'Project Gutenberg', result: 'empty', message: null }] })
makeJob('w_cmf', 'NEEDS_PICK', { reason_code: 'LOW_CONFIDENCE', reason: 'Not sure', actions: ['pick', 'cancel'], candidate_count: 3 })
makeJob('w_hp', 'DOWNLOADING', { progress: 0.42, progress_at: iso(now()), still: true })
{
  const j = makeJob('w_phm', 'READY_TO_SYNC', { library_item_id: 6, actions: [] })
  j.created_at = ago(14)
}
for (const [id, minutes, state] of [['w_sp', 900, 'SYNCED_TO_KOBO'], ['w_ctr', 4000, 'SYNCED_TO_KOBO'], ['w_cr', 6000, 'CANCELLED']]) {
  const job_id = `old_${id}`
  for (const [i, s] of ['QUEUED', 'DOWNLOADING', 'READY_TO_SYNC', state].entries()) events.push({ at: ago(minutes + 6 - i * 2), job_id, title: byId.get(id).title, state: s, message: s })
}

const candidates = [
  { id: 1, provider: 'shelfmark', source_label: 'Shelfmark', title: 'A Court of Mist and Fury', author: 'Sarah J. Maas', format: 'epub', size_bytes: 2_500_000, language: 'en', score: 96, recommended: true, warnings: [] },
  { id: 2, provider: 'prowlarr', source_label: 'Prowlarr', title: 'ACOTAR 1–5 box set', author: 'Sarah J. Maas', format: 'epub', size_bytes: 11_500_000, language: 'en', score: 60, recommended: false, warnings: ['box_set'] },
  { id: 3, provider: 'prowlarr', source_label: 'Prowlarr', title: 'Das Reich der sieben Höfe', author: 'Sarah J. Maas', format: 'epub', size_bytes: 1_900_000, language: 'de', score: 50, recommended: false, warnings: ['language'] },
]

setInterval(() => {
  for (const job of jobs.values()) {
    if (job.still) { job.progress_at = iso(now()); continue }
    const age = (now() - Date.parse(job.state_changed_at)) * SPEED
    if (job.state === 'QUEUED' && age > 800) move(job, 'SEARCHING')
    else if (job.state === 'SEARCHING' && age > 2500) {
      if (job.mode === 'pick') move(job, 'NEEDS_PICK', { reason_code: 'LOW_CONFIDENCE', reason: 'Choose', actions: ['pick', 'cancel'], candidate_count: 3 })
      else move(job, 'DOWNLOADING', { progress: 0, progress_at: iso(now()) })
    } else if (job.state === 'DOWNLOADING') {
      job.progress = Math.min(1, job.progress + 0.12 * SPEED); job.progress_at = iso(now())
      if (job.progress >= 1) move(job, 'CONVERTING', { progress: null })
    } else if (job.state === 'CONVERTING' && age > 2500) {
      const item = own(job.work_id, { kobo_status: 'waiting', downloaded_by_kobo_at: null, confirmed_at: null, ready_at: iso(now()), added_at: iso(now()) })
      move(job, 'READY_TO_SYNC', { library_item_id: item.id, actions: [] })
    }
  }
}, 500)

const publicJob = ({ still: _, mode: _m, work_id, ...job }) => ({ ...job, work: byId.has(work_id) ? card(byId.get(work_id)) : null, now: iso(now()) })
const card = (w) => ({
  ...w,
  library: [...library.values()].find((i) => i.work_id === w.id) ?? null,
  job: (() => {
    const j = [...jobs.values()].filter((x) => x.work_id === w.id).at(-1)
    if (!j) return null
    const { still: _, mode: _m, work_id: _w, ...rest } = j
    return rest
  })(),
})
const cards = (...ids) => ids.map((id) => card(byId.get(id)))
const shelves = () => [
  ['trending', 'Trending now', cards('w_cwr', 'w_fs', 'w_ew', 'w_hp', 'w_phm', 'w_hm', 'w_sp', 'w_gg', 'w_pwm')],
  ['romantasy', 'Romantasy & fantasy', cards('w_fw', 'w_if', 'w_ctr', 'w_cmf', 'w_cr', 'w_csf', 'w_cfs')],
  ['romance', 'Popular romance', cards('w_br', 'w_bl', 'w_hp', 'w_fs', 'w_pwm', 'w_ew')],
  ['mystery-thriller', 'Gripping thrillers', cards('w_sp', 'w_gg', 'w_hm')],
  ['sci-fi', 'Sci-fi', cards('w_phm', 'w_du')],
  ['free-classics', 'Free classics', cards('w_pp', 'w_je', 'w_dr')],
]
const kobo = { last: ago(135), contact: ago(135), set: process.env.NO_KOBO !== '1' }
const koboStatus = () => {
  const endpoint = 'https://books.example.test/kobo/3f9a1c5e7b2d4860a1c3e5f70918273645'
  return {
    now: iso(now()), api_endpoint: endpoint, conf_line: `api_endpoint=${endpoint}`, store_proxy: true, waiting_count: 1,
    devices: kobo.set ? [{ id: 1, model: 'Kobo Libra Colour', firmware: '4.46.23852', last_contact_at: kobo.contact, last_sync_at: kobo.last, last_sync_ok: true }] : [],
  }
}
let user = process.env.SIGNED_OUT === '1' ? null : { id: 1, name: 'Sam', is_admin: true }
const session = () => ({ user, auth_mode: 'pin', people: process.env.NEEDS_SETUP === '1' ? [] : [{ id: 1, name: 'Sam' }, { id: 2, name: 'Alex' }], needs_setup: process.env.NEEDS_SETUP === '1' })

class Fail extends Error { constructor(status, code, message) { super(message); Object.assign(this, { status, code }) } }
const need = (x) => x ?? (() => { throw new Fail(404, 'NOT_FOUND', 'We could not find this.') })()

const routes = [
  ['GET', /^\/api\/session$/, () => session()],
  ['POST', /^\/api\/session$/, (_, b) => { if (b.pin !== '123456') throw new Fail(401, 'BAD_PIN', 'Wrong PIN.'); user = { id: b.user_id, name: 'Sam', is_admin: true }; return session() }],
  ['DELETE', /^\/api\/session$/, () => { user = null; return null }],
  ['POST', /^\/api\/setup$/, (_, b) => { user = { id: 1, name: b.name, is_admin: true }; return session() }],
  ['GET', /^\/api\/home$/, () => ({
    shelves: shelves().map(([key, title, items]) => ({ key, title, items, updated_at: ago(30) })),
    hero: { kind: 'continue_series', title: 'Continue your series', work: cards('w_os')[0], blurb: null },
    chips: [['romantasy', 'Romantasy'], ['romance', 'Romance'], ['thrillers', 'Thrillers'], ['sci-fi', 'Sci-fi'], ['mystery', 'Mystery'], ['slow-burn', 'Slow burn', 'mood'], ['enemies-to-lovers', 'Enemies to lovers', 'mood'], ['cozy', 'Cozy', 'mood']].map(([key, title, kind = 'genre']) => ({ key, title, kind, count: 40 })),
  })],
  ['GET', /^\/api\/shelves\/(.+)$/, () => ({ title: null, items: works.slice(0, 20).map(card), next_cursor: null })],
  ['GET', /^\/api\/search$/, (_, _b, q) => {
    const text = q.get('q').toLowerCase()
    const typo = text === 'sara j mass' && q.get('exact') !== 'true'
    const query = typo ? 'sarah j. maas' : text
    const hits = works.filter((w) => `${w.title} ${w.authors[0].name} ${w.series?.name ?? ''}`.toLowerCase().includes(query))
    const authors = new Map(hits.map((w) => [w.authors[0].id, { ...w.authors[0], book_count: 16 }]))
    const series = new Map(hits.filter((w) => w.series).map((w) => [w.series.id, { id: w.series.id, name: w.series.name, book_count: 5 }]))
    return { items: hits.map(card), authors: [...authors.values()], series: [...series.values()], corrected_query: typo ? 'Sarah J. Maas' : null, partial: false, next_cursor: null }
  }],
  ['GET', /^\/api\/works\/([^/]+)$/, ([id]) => {
    const w = need(byId.get(id))
    return { ...card(w), description_html: synopsis, subjects: [], language: 'en', isbn13: [], feedback: null,
      series_books: w.series ? works.filter((x) => x.series?.id === w.series.id).map(card) : [], more_by_author: works.filter((x) => x.authors[0].id === w.authors[0].id && x.id !== id).map(card) }
  }],
  ['PUT', /^\/api\/works\/([^/]+)\/feedback$/, () => null],
  ['GET', /^\/api\/authors\/(.+)$/, ([id]) => {
    const mine = works.filter((w) => w.authors[0].id === id)
    need(mine[0])
    const groups = new Map()
    for (const w of mine.filter((x) => x.series)) groups.set(w.series.id, [...(groups.get(w.series.id) ?? []), w])
    return { id, name: mine[0].authors[0].name, bio: 'A bestselling author of fantasy and romance.', photo_url: null, series: [...groups].map(([sid, list]) => ({ series: { id: sid, name: list[0].series.name }, items: list.map(card) })), standalone: mine.filter((w) => !w.series).map(card), collections: [card(byId.get('w_cr'))] }
  }],
  ['GET', /^\/api\/series\/(.+)$/, ([id]) => { const list = works.filter((w) => w.series?.id === id); return { id, name: need(list[0]).series.name, items: list.map(card), owned: 1, next_unread_id: null } }],
  ['GET', /^\/api\/activity$/, () => ({ now: iso(now()), active: [...jobs.values()].filter((j) => !['CANCELLED', 'SYNCED_TO_KOBO'].includes(j.state)).map(publicJob), events })],
  ['POST', /^\/api\/jobs$/, (_, b) => { need(byId.get(b.work_id)); const open = [...jobs.values()].find((j) => j.work_id === b.work_id && !['CANCELLED', 'FAILED', 'SYNCED_TO_KOBO'].includes(j.state)); return publicJob(open ?? makeJob(b.work_id, 'QUEUED', { mode: b.mode })) }],
  ['GET', /^\/api\/jobs\/([^/]+)\/candidates$/, ([id]) => ({ items: ['QUEUED', 'SEARCHING'].includes(need(jobs.get(id)).state) ? [] : candidates, hidden: [1, 2, 3].map((n) => ({ title: `Audio ${n}`, reason: 'audiobook' })) })],
  ['POST', /^\/api\/jobs\/([^/]+)\/pick$/, ([id], b) => { const j = need(jobs.get(id)); if (b.candidate_id === 3) throw new Fail(409, 'CANDIDATE_UNAVAILABLE', 'That copy is no longer available.'); move(j, 'DOWNLOADING', { progress: 0, progress_at: iso(now()), actions: ['cancel'], reason_code: null, reason: null }); return publicJob(j) }],
  ['POST', /^\/api\/jobs\/([^/]+)\/retry$/, ([id]) => { const j = need(jobs.get(id)); move(j, 'QUEUED', { reason_code: null, reason: null, actions: ['cancel'] }); return publicJob(j) }],
  ['POST', /^\/api\/jobs\/([^/]+)\/use-anyway$/, ([id]) => { const j = need(jobs.get(id)); move(j, 'CONVERTING'); return publicJob(j) }],
  ['POST', /^\/api\/jobs\/([^/]+)\/cancel$/, ([id]) => { const j = need(jobs.get(id)); move(j, 'CANCELLED', { actions: [] }); return publicJob(j) }],
  ['POST', /^\/api\/uploads$/, () => publicJob(makeJob('w_br', 'CONVERTING', { origin: 'upload' }))],
  ['POST', /^\/api\/library\/(\d+)\/replace$/, ([id]) => { const i = need(library.get(Number(id))); return publicJob(makeJob(i.work_id, 'QUEUED', { mode: 'pick', replaces_item_id: i.id })) }],
  ['GET', /^\/api\/library$/, () => ({ items: [...library.values()].sort((a, b) => b.added_at.localeCompare(a.added_at)), next_cursor: null })],
  ['PUT', /^\/api\/library\/(\d+)\/kobo$/, ([id], b) => { const i = need(library.get(Number(id))); const had = i.downloaded_by_kobo_at; Object.assign(i, { on_kobo: b.on_kobo, kobo_status: b.on_kobo ? (had ? 'confirmed' : 'waiting') : had ? 'removing' : 'off' }); return i }],
  ['POST', /^\/api\/library\/(\d+)\/(resend|restore-progress)$/, ([id]) => { const i = need(library.get(Number(id))); if (i.reading) i.reading = { ...i.reading, progress: i.reading.restore_to ?? i.reading.progress, restore_to: null }; return i }],
  ['GET', /^\/api\/kobo$/, () => koboStatus()],
  ['POST', /^\/api\/kobo\/rotate-token$/, () => koboStatus()],
  ['GET', /^\/api\/system$/, () => ({ now: iso(now()), providers: [
    { name: 'shelfmark', enabled: true, ok: true, message: null, checked_at: ago(3) }, { name: 'prowlarr', enabled: true, ok: false, message: 'Connection refused', checked_at: ago(3) },
    { name: 'gutenberg', enabled: true, ok: true, message: null, checked_at: ago(3) }, { name: 'standardebooks', enabled: false, ok: false, message: null, checked_at: null }] })],
  ['POST', /^\/api\/system\/check$/, () => ({})],
  // Test controls, not part of the contract.
  ['POST', /^\/api\/_test\/kobo-sync$/, () => {
    kobo.set = true; kobo.last = kobo.contact = iso(now())
    for (const i of library.values()) if (i.kobo_status === 'waiting') Object.assign(i, { kobo_status: 'sent', downloaded_by_kobo_at: iso(now()) })
    for (const j of jobs.values()) if (j.state === 'READY_TO_SYNC') move(j, 'SYNCED_TO_KOBO')
    return {}
  }],
]

createServer(async (req, res) => {
  const url = new URL(req.url, 'http://x')
  const chunks = []
  for await (const c of req) chunks.push(c)
  const send = (status, body, type = 'application/json') => { res.writeHead(status, { 'Content-Type': type }); res.end(type === 'application/json' ? (body === null ? undefined : JSON.stringify(body)) : body) }
  const cover = /^\/api\/covers\/([\w-]+)$/.exec(url.pathname)
  if (cover) {
    const file = `${process.env.COVERS_DIR}/${cover[1]}.jpg`
    return existsSync(file) ? send(200, readFileSync(file), 'image/jpeg') : send(404, { error: { code: 'NOT_FOUND', message: 'No cover', retryable: false, details: {} } })
  }
  if (!user && !/^\/api\/(session|setup)$/.test(url.pathname)) return send(401, { error: { code: 'SIGNED_OUT', message: 'Sign in to continue.', retryable: false, details: {} } })
  for (const [method, pattern, run] of routes) {
    const m = pattern.exec(url.pathname)
    if (!m || method !== req.method) continue
    try {
      const raw = Buffer.concat(chunks).toString()
      const body = (req.headers['content-type'] ?? '').includes('json') && raw ? JSON.parse(raw) : {}
      const out = run(m.slice(1).map(decodeURIComponent), body, url.searchParams)
      return send(out === null ? 204 : 200, out)
    } catch (e) {
      return send(e.status ?? 500, { error: { code: e.code ?? 'ERROR', message: e.message, retryable: false, details: {} } })
    }
  }
  send(404, { error: { code: 'NOT_FOUND', message: 'No such address', retryable: false, details: {} } })
}).listen(PORT, '127.0.0.1', () => console.log(`Mock API on http://127.0.0.1:${PORT}`))
