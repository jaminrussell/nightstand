import { before, NOW } from '../../tests/fixtures/builders'
import { watchdog } from './watchdog'

const at = (changed: number | null, progress: number | null = null) => ({
  stateChangedAt: changed === null ? null : before(changed), progressAt: progress === null ? null : before(progress),
})
describe('watchdog', () => {
  it.each([
    ['finding', 44, 'ok'], ['finding', 45, 'soft'], ['finding', 179, 'soft'], ['finding', 180, 'hard'],
    ['downloading', 59, 'ok'], ['downloading', 60, 'soft'], ['downloading', 600, 'hard'],
    ['preparing', 44, 'ok'], ['preparing', 45, 'soft'], ['preparing', 180, 'hard'],
  ] as const)('%s for %d s is %s', (state, seconds, level) => {
    expect(watchdog(state, at(seconds), NOW)).toBe(level)
  })
  it('counts a download from its last new bytes', () => {
    expect(watchdog('downloading', at(3000, 5), NOW)).toBe('ok')
    expect(watchdog('downloading', at(3000, 61), NOW)).toBe('soft')
  })
  it('uses the later time when progress is from an older try', () => {
    expect(watchdog('downloading', at(5, 3000), NOW)).toBe('ok')
  })
  it('ignores progress in the other states', () => {
    expect(watchdog('finding', at(200, 1), NOW)).toBe('hard')
  })
  it('does not raise an alarm without a time, or for a time just ahead', () => {
    expect(watchdog('finding', at(null), NOW)).toBe('ok')
    expect(watchdog('finding', at(-30), NOW)).toBe('ok')
  })
})
