import { atTime, isUnreleased, releaseDay, timeAgo } from './dates'
import { deviceLine } from './device'
import type { KoboDevice } from './types'

// Tests run 8 hours behind UTC (vitest.config.ts). This is 25 December 2026, 5:00 pm there.
const now = Date.parse('2026-12-26T01:00:00Z')

it.each([
  ['2026-12-26T00:12:00Z', 'today at 4:12 pm'],
  ['2026-12-25T05:40:00Z', 'yesterday at 9:40 pm'],
  ['2026-12-12T20:05:00Z', '12 December at 12:05 pm'],
  ['2025-01-02T08:30:00Z', '2 January 2025 at 12:30 am'],
  ['nonsense', null], [null, null],
])('atTime %s', (iso, expected) => expect(atTime(iso, now)).toBe(expected))

it.each([
  ['2026-12-26T00:59:40Z', 'just now'], ['2026-12-26T00:55:00Z', '5 minutes ago'], ['2026-12-26T00:00:00Z', '1 hour ago'],
  ['2026-12-25T23:00:00Z', '2 hours ago'], ['2026-12-25T05:40:00Z', 'yesterday'], ['2026-12-01T20:00:00Z', '24 days ago'],
  ['2026-12-26T01:00:30Z', 'just now'],
])('timeAgo %s', (iso, expected) => expect(timeAgo(iso, now)).toBe(expected))

it('writes release dates of any precision', () => {
  expect(releaseDay('2027-05-12')).toBe('12 May 2027')
  expect(releaseDay('2027-05')).toBe('May 2027')
  expect(releaseDay('2027')).toBe('2027')
  expect(releaseDay(null)).toBeNull()
})
it('knows what is not out yet', () => {
  const out = (releaseDate: string | null, year: number | null = null) => isUnreleased({ releaseDate, year }, now)
  expect(out('2026-12-25')).toBe(false)
  expect(out('2026-12-26')).toBe(true)
  expect(out('2027-01')).toBe(true)
  expect(out('2026')).toBe(false)
  expect(out(null, 2027)).toBe(true)
  expect(out(null, 2026)).toBe(false)
  expect(out(null)).toBe(false)
})

describe('the Kobo line', () => {
  const kobo = (over: Partial<KoboDevice>): KoboDevice => ({ model: null, firmware: null, lastContactAt: null, lastSyncAt: null, lastSyncOk: null, ...over })
  const text = (d: KoboDevice | null, started = false) => deviceLine(d, started, now).text
  it('follows the order of the table and never says connected', () => {
    expect(text(null)).toBe('Set up your Kobo')
    expect(text(null, true)).toBe("Waiting for your Kobo's first sync")
    expect(text(kobo({ lastContactAt: '2026-12-26T00:12:00Z' }))).toBe("Waiting for your Kobo's first sync")
    expect(text(kobo({ lastSyncAt: '2026-12-26T00:12:00Z', lastSyncOk: true }))).toBe('Last synced today at 4:12 pm')
    expect(text(kobo({ lastSyncAt: '2026-12-01T20:00:00Z', lastSyncOk: true }))).toBe('Last synced 24 days ago. Tap Sync on your Kobo to catch up.')
    expect(text(kobo({ lastContactAt: '2026-12-26T00:12:00Z', lastSyncAt: '2026-12-25T00:12:00Z', lastSyncOk: false }))).toBe("Your Kobo tried to sync at 4:12 pm but it didn't finish. Tap Sync again.")
  })
})
