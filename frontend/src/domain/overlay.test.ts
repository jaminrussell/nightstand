import { before, book, item, job } from '../../tests/fixtures/builders'
import { jobKey, newestByBook, overlay, type Live } from './overlay'

const live = (over: Partial<Live> = {}): Live => ({ jobs: new Map(), library: new Map(), pending: new Map(), ...over })

describe('overlay: one book never shows two states', () => {
  it('puts the live job over a cached one', () => {
    const now = job({ state: 'DOWNLOADING' })
    expect(overlay(book({ job: job({ state: 'SEARCHING' }) }), live({ jobs: new Map([['w1', now]]) })).job).toBe(now)
  })
  it('drops a cached open job that activity no longer lists', () => {
    expect(overlay(book({ job: job({ state: 'SEARCHING' }) }), live()).job).toBeNull()
    expect(overlay(book({ job: job({ state: 'NEEDS_PICK' }) }), live()).job).toBeNull()
  })
  it('keeps the cached job until activity has loaded', () => {
    expect(overlay(book({ job: job() }), live({ jobs: null })).job?.id).toBe('j1')
  })
  it('puts a send that has no answer yet on top', () => {
    const pending = job({ id: 'pending-w1' })
    expect(overlay(book(), live({ pending: new Map([['w1', pending]]) })).job).toBe(pending)
  })
  it('takes the library item from the live library', () => {
    const fresh = item({ koboStatus: 'sent' })
    expect(overlay(book({ library: item() }), live({ library: new Map([['w1', fresh]]) })).library).toBe(fresh)
  })
  it('returns the same object when nothing changed', () => {
    const b = book()
    expect(overlay(b, live())).toBe(b)
  })
})

it('keeps the newest job for each book, and keys jobs without a work', () => {
  const old = job({ id: 'old', createdAt: before(100) }), fresh = job({ id: 'new', createdAt: before(1) })
  expect(newestByBook([fresh, old]).get('w1')?.id).toBe('new')
  expect(newestByBook([old, fresh]).get('w1')?.id).toBe('new')
  expect(jobKey(job({ workId: null }))).toBe('job-j1')
  expect(jobKey(job({ workId: null, libraryItemId: 7 }))).toBe('lib-7')
})
