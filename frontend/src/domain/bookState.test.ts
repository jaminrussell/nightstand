import { before, item, job, NOW } from '../../tests/fixtures/builders'
import { bookState, jobPercent, matchesFilter, type BookContext } from './bookState'
import type { Reading } from './types'

const ctx: BookContext = { now: NOW, lastSyncAt: null, koboSetUp: true, model: 'Kobo Libra Colour' }
const reading = (over: Partial<Reading>): Reading => ({ status: 'reading', percent: 42, minutesLeft: null, updatedAt: before(3600), restoreTo: null, ...over })
const sent = { koboStatus: 'sent', deliveredAt: '2026-12-25T18:12:00Z' }

describe('bookState: one row of table 4.1 for each backend state', () => {
  it.each([
    ['QUEUED', 'finding', 'Finding copy…'],
    ['SEARCHING', 'finding', 'Finding copy…'],
    ['DOWNLOADING', 'downloading', 'Downloading…'],
    ['CONVERTING', 'preparing', 'Preparing for Kobo…'],
    ['READY_TO_SYNC', 'ready', 'Ready to sync'],
    ['SYNCED_TO_KOBO', 'onKobo', 'On your Kobo ✓'],
    ['NEEDS_PICK', 'pick', 'Pick a copy'],
    ['FAILED', 'help', 'Needs your help'],
    ['CANCELLED', 'none', null],
  ])('%s gives %s', (state, expected, label) => {
    const view = bookState({ job: job({ state }), library: null }, ctx)
    expect(view.state).toBe(expected)
    expect(view.label).toBe(label)
  })

  it('shows help, never a blank, for a state it does not know', () => {
    const view = bookState({ job: job({ state: 'TELEPORTING' }), library: null }, ctx)
    expect(view.state).toBe('help')
    expect(view.helper).toBeTruthy()
    expect(view.primary.kind).toBe('action')
  })

  it('has no pill or ribbon for a book that is not hers', () => {
    expect(bookState({ job: null, library: null }, ctx)).toMatchObject({ state: 'none', label: null, icon: null })
  })

  it.each([
    ['waiting', {}, 'ready'],
    ['sent', sent, 'onKobo'],
    ['confirmed', { ...sent, koboStatus: 'confirmed' }, 'onKobo'],
    ['removing', { koboStatus: 'removing', onKobo: false }, 'leaving'],
    ['off', { koboStatus: 'off', onKobo: false }, 'library'],
    ['reading', { ...sent, reading: reading({}) }, 'reading'],
    ['finished', { ...sent, reading: reading({ status: 'finished' }) }, 'finished'],
    ['unread', { ...sent, reading: reading({ status: 'unread', percent: 0 }) }, 'onKobo'],
  ] as const)('library %s gives its own state', (_name, over, expected) => {
    expect(bookState({ job: null, library: item(over) }, ctx).state).toBe(expected)
  })
})

describe('bookState: honest words', () => {
  it('never claims "On your Kobo" before the Kobo fetched the file', () => {
    const view = bookState({ job: job({ state: 'READY_TO_SYNC' }), library: item({ onKobo: true, koboStatus: 'waiting' }) }, ctx)
    expect(view.state).toBe('ready')
    expect(JSON.stringify(view)).not.toContain('On your Kobo')
  })
  it('treats an unknown kobo_status as not delivered', () => {
    expect(bookState({ job: null, library: item({ koboStatus: 'mystery' }) }, ctx).state).toBe('ready')
  })
  it('says when the Kobo synced but did not fetch the book', () => {
    const view = bookState({ job: null, library: item({ readyAt: before(600) }) }, { ...ctx, lastSyncAt: before(60) })
    expect(view.helper).toBe("Your Kobo synced but hasn't downloaded this yet. Tap its cover on the Kobo, or tap Sync again.")
  })
  it('gives the normal hint when the last sync was before the book was ready', () => {
    const view = bookState({ job: null, library: item({ readyAt: before(60) }) }, { ...ctx, lastSyncAt: before(600) })
    expect(view.helper).toBe('Tap Sync on your Kobo Libra Colour')
  })
  it('links to setup when there is no Kobo yet', () => {
    expect(bookState({ job: null, library: item() }, { ...ctx, koboSetUp: false })).toMatchObject({
      helper: 'Set up your Kobo to receive this', helperLinksToSetup: true,
    })
  })
  it('says when the book was sent', () => {
    expect(bookState({ job: null, library: item(sent) }, ctx).helper).toBe('Sent today at 10:12 am')
  })
  it('shows 100% as 99% until the device says finished', () => {
    expect(bookState({ job: null, library: item({ ...sent, reading: reading({ percent: 100 }) }) }, ctx).label).toBe('99% read')
  })
  it('shows a percent only when it is known', () => {
    expect(bookState({ job: job({ state: 'DOWNLOADING', progress: 0.42 }), library: null }, ctx).label).toBe('Downloading… 42%')
    expect(jobPercent({ progress: null, bytesDone: 1, bytesTotal: 4 })).toBe(25)
    expect(jobPercent({ progress: null, bytesDone: 1, bytesTotal: null })).toBeNull()
  })
  it('counts the copies', () => {
    expect(bookState({ job: job({ state: 'NEEDS_PICK', candidateCount: 4 }), library: null }, ctx).helper).toBe('We found 4 possible copies')
    expect(bookState({ job: job({ state: 'NEEDS_PICK', candidateCount: 1 }), library: null }, ctx).helper).toBe('We found 1 possible copy')
  })
})

describe('bookState: time limits', () => {
  const searching = (seconds: number) => bookState({ job: job({ state: 'SEARCHING', stateChangedAt: before(seconds) }), library: null }, ctx)
  it('offers choices after the soft limit', () => {
    expect(searching(44).slow).toBe(false)
    expect(searching(45)).toMatchObject({ state: 'finding', slow: true, helper: 'Taking longer than usual', secondary: ['pick', 'upload', 'cancel'] })
  })
  it('becomes help after the hard limit', () => {
    expect(searching(180)).toMatchObject({ state: 'help', helper: 'This took too long, so we stopped.', primary: { action: 'retry' } })
  })
})

describe('bookState: buttons of table 4.2', () => {
  const act = (input: Parameters<typeof bookState>[0]) => {
    const { primary, secondary } = bookState(input, ctx)
    return [primary.kind === 'action' ? primary.action : primary.kind, ...secondary]
  }
  it.each([
    ['none', { job: null, library: null }, ['send', 'upload']],
    ['finding', { job: job(), library: null }, ['progress', 'cancel']],
    ['ready', { job: null, library: item() }, ['howToSync', 'remove']],
    ['onKobo', { job: null, library: item(sent) }, ['status', 'remove']],
    ['pick', { job: job({ state: 'NEEDS_PICK' }), library: null }, ['pick', 'upload', 'cancel']],
    ['leaving', { job: null, library: item({ koboStatus: 'removing', onKobo: false }) }, ['keep']],
    ['library', { job: null, library: item({ koboStatus: 'off', onKobo: false }) }, ['sendStored', 'changeFile']],
  ])('%s', (_name, input, expected) => expect(act(input)).toEqual(expected))
})

it('filters match the shelf words', () => {
  expect(matchesFilter('ready', 'ready')).toBe(true)
  expect(matchesFilter('ready', 'on-kobo')).toBe(false)
  expect(matchesFilter('reading', 'on-kobo')).toBe(true)
  expect(matchesFilter('library', 'on-kobo')).toBe(false)
  expect(matchesFilter('library', 'all')).toBe(true)
})
