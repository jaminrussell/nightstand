import { before, NOW } from '../../tests/fixtures/builders'
import { watchdog } from '@/domain/watchdog'
import { serverNow, syncClock } from './clock'

it('follows the server, so a wrong phone clock cannot trigger the watchdog', () => {
  vi.useFakeTimers({ now: NOW + 5 * 3600_000 }) // the phone is five hours ahead
  syncClock(new Date(NOW).toISOString())
  expect(serverNow()).toBe(NOW)
  const times = { stateChangedAt: before(10), progressAt: null }
  expect(watchdog('finding', times, serverNow())).toBe('ok')
  vi.advanceTimersByTime(40_000)
  expect(watchdog('finding', times, serverNow())).toBe('soft')
  syncClock('not a date')
  expect(serverNow()).toBe(NOW + 40_000)
  vi.useRealTimers()
})
