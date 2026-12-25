import {
  libraryToBook, parseActivity, parseCandidates, parseHome, parseJob, parseKobo, parseLibraryItem, parseSearch, parseSession, parseSystem, parseWorkDetail,
} from './adapters'
import { pollEvery } from './queries'

const library = {
  id: 7, work_id: 'w_1', title: 'Fourth Wing', author: 'Rebecca Yarros', cover_url: '/api/covers/w_1?v=2', series_name: 'The Empyrean', series_position: '1',
  format: 'kepub', size_bytes: 2_400_000, on_kobo: true, kobo_status: 'confirmed', warning: null, ready_at: '2026-12-20T10:00:00Z',
  downloaded_by_kobo_at: '2026-12-20T11:00:00Z', confirmed_at: '2026-12-20T11:01:00Z',
  reading: { status: 'Reading', progress: 42, minutes_left: 300, updated_at: '2026-12-21T10:00:00Z', restore_to: null }, collections: [], added_at: '2026-12-20T10:00:00Z',
}
const jobCore = {
  id: 'j_1', origin: 'request', title: 'Fourth Wing', state: 'DOWNLOADING', progress: 0.42, bytes_done: 42, bytes_total: 100, state_changed_at: '2026-12-25T10:00:00Z',
  progress_at: '2026-12-25T10:00:05Z', status_text: 'Downloading', reason_code: null, reason: null, actions: ['cancel', 'dance'], candidate_count: 2, replaces_item_id: null,
  library_item_id: null, providers: [{ name: 'shelfmark', result: 'ok', message: null }], keep_looking_until: null, created_at: '2026-12-25T10:00:00Z', updated_at: '2026-12-25T10:00:05Z',
}
const card = {
  id: 'w_1', title: 'Fourth Wing', subtitle: null, authors: [{ id: 'a_1', name: 'Rebecca Yarros' }], cover_url: '/api/covers/w_1?v=2', year: 2023, release_date: '2023-05-02',
  series: { id: 's_1', name: 'The Empyrean', position: '1', total: 5, confidence: 'provider' }, genres: ['Fantasy'], kind: 'book', rating: { value: 4.6, count: 2100, source: 'Apple Books' },
  instant: false, library, job: jobCore, reason: 'Next after Fourth Wing',
}

describe('adapters turn the contract into UI types', () => {
  it('WorkDetail', () => {
    const book = parseWorkDetail({ ...card, description_html: '<p>Hi</p>', subjects: [], language: 'en', isbn13: [], series_books: [card], more_by_author: [], feedback: null })
    expect(book).toMatchObject({
      id: 'w_1', coverUrl: '/api/covers/w_1?v=2', releaseDate: '2023-05-02', why: 'Next after Fourth Wing', descriptionHtml: '<p>Hi</p>', series: { position: '1', total: 5 },
      library: { id: 7, koboStatus: 'confirmed', deliveredAt: '2026-12-20T11:00:00Z', reading: { status: 'reading', percent: 42 } },
      job: { id: 'j_1', workId: 'w_1', progress: 0.42, bytesTotal: 100, actions: ['cancel'] },
    })
    expect(book.seriesBooks).toHaveLength(1)
  })
  it('leaves out an empty rating and keeps a missing cover as null', () => {
    const book = parseWorkDetail({ ...card, rating: { value: 0, count: 0, source: null }, cover_url: '', library: null, job: null })
    expect(book).toMatchObject({ rating: null, coverUrl: null, descriptionHtml: null, seriesBooks: [] })
  })
  it('Job, with and without a work', () => {
    expect(parseJob({ ...jobCore, work: card, now: 'x' })).toMatchObject({ workId: 'w_1', book: { title: 'Fourth Wing' } })
    expect(parseJob({ ...jobCore, work: null })).toMatchObject({ workId: null, book: null, title: 'Fourth Wing' })
  })
  it('fails loudly when an identity field is gone', () => {
    expect(() => parseJob({ ...jobCore, state: undefined })).toThrow()
    expect(() => parseWorkDetail({ ...card, id: undefined })).toThrow()
  })
  it('Home: one broken shelf does not take the others down', () => {
    vi.spyOn(console, 'error').mockImplementation(() => {})
    const home = parseHome({
      shelves: [{ key: 'trending', title: 'Trending now', items: [card] }, { key: 'romance', title: 'Romance', items: [{ nope: 1 }] }],
      chips: [{ key: 'cozy', title: 'Cozy', kind: 'mood', count: 40 }], hero: { kind: 'continue_series', title: 'Continue your series', work: card, blurb: null },
    })
    expect(home.shelves.map((s) => s.key)).toEqual(['trending'])
    expect(home.chips).toEqual([{ key: 'cozy', title: 'Cozy', kind: 'mood' }])
    expect(home.hero).toMatchObject({ kind: 'series', book: { id: 'w_1' } })
    expect(parseHome({ shelves: [] })).toEqual({ shelves: [], chips: [], hero: null })
  })
  it('Search', () => {
    expect(parseSearch({ items: [card], authors: [{ id: 'a_1', name: 'R', book_count: 16 }], series: [], corrected_query: 'x', partial: true, next_cursor: null })).toMatchObject({
      authors: [{ id: 'a_1', count: 16 }], correctedQuery: 'x', partial: true, nextCursor: null,
    })
  })
  it('Candidates: a warning is never a best match, and unknown warnings are dropped', () => {
    const c = { id: 1, provider: 'p', source_label: 'Shelfmark', title: 'T', author: null, format: 'epub', size_bytes: 1, language: 'en', score: 90, recommended: true, warnings: [] }
    const list = parseCandidates({ items: [c, { ...c, id: 2, warnings: ['box_set', 'cursed'] }], hidden: [{ title: 'Audio', reason: 'audiobook' }] })
    expect(list.items.map((i) => [i.best, i.warnings])).toEqual([[true, []], [false, ['box_set']]])
    expect(list.hidden).toHaveLength(1)
  })
  it('Kobo and activity', () => {
    const kobo = parseKobo({ api_endpoint: 'https://x/kobo/t', conf_line: 'api_endpoint=https://x/kobo/t', store_proxy: true, waiting_count: 1, now: 'n', devices: [{ id: 1, model: 'M', firmware: null, last_contact_at: 'c', last_sync_at: null, last_sync_ok: null }] })
    expect(kobo).toMatchObject({ confLine: 'api_endpoint=https://x/kobo/t', devices: [{ model: 'M', lastContactAt: 'c', lastSyncAt: null }] })
    expect(parseActivity({ now: 'n', active: [], events: [{ at: 't', job_id: 'j', title: 'T', state: 'QUEUED', message: 'm' }] }).events[0]).toMatchObject({ jobId: 'j' })
  })
  it('Session: needs setup only when the server says so or sends an empty list', () => {
    expect(parseSession({ user: null, auth_mode: 'pin', people: [] }).needsSetup).toBe(true)
    expect(parseSession({ user: null, auth_mode: 'pin' }).needsSetup).toBe(false)
    expect(parseSession({ user: null, auth_mode: 'pin', people: [{ id: 1, name: 'S' }] })).toMatchObject({ needsSetup: false, people: [{ id: '1' }] })
    expect(parseSession({ user: null, auth_mode: 'proxy', people: null, needs_setup: true }).needsSetup).toBe(true)
  })
  it('System accepts a list or a map', () => {
    const states = (providers: unknown) => parseSystem({ providers }).sources.map((s) => s.state)
    expect(states([{ name: 'a', ok: true }, { name: 'b', status: 'down' }, { name: 'c', enabled: false }])).toEqual(['working', 'trouble', 'off'])
    expect(states({ shelfmark: { ok: false } })).toEqual(['trouble'])
  })
  it('gives an unmatched upload its own page id', () => {
    expect(libraryToBook(parseLibraryItem({ ...library, work_id: null })).id).toBe('lib-7')
  })
})

it('polls fast while working, slowly while ready, and rests otherwise', () => {
  const activity = (state?: string) => parseActivity({ now: 'n', active: state ? [{ ...jobCore, state }] : [], events: [] })
  expect(pollEvery(activity('SEARCHING'), [])).toBe(2000)
  expect(pollEvery(activity('READY_TO_SYNC'), [])).toBe(15_000)
  expect(pollEvery(activity(), [parseLibraryItem({ ...library, kobo_status: 'waiting' })])).toBe(15_000)
  expect(pollEvery(activity('FAILED'), [])).toBe(false)
  expect(pollEvery(undefined, undefined)).toBe(false)
})
