import { job } from '../../tests/fixtures/builders'
import { explain, KNOWN_REASONS, normalizeReason } from './reasons'

const BACKEND = ['NO_COPIES', 'LOW_CONFIDENCE', 'SOURCE_DOWN', 'BAD_FILE', 'DRM', 'WRONG_BOOK', 'DOWNLOAD_STALLED', 'DISK_FULL', 'WORKER_STALLED', 'INTERRUPTED']
const UI = ['no_match', 'only_wrong_format', 'source_down', 'download_failed', 'bad_file', 'locked_file', 'prepare_failed', 'timed_out']
const FALLBACK = 'Something went wrong with this book.'

describe('reasons', () => {
  it.each([...BACKEND, ...UI])('%s has its own words and an action', (code) => {
    const { message, actions } = explain(code)
    expect(message).not.toBe(FALLBACK)
    expect(actions.length).toBeGreaterThan(0)
  })
  it('keeps our jargon and codes out of every message', () => {
    for (const code of KNOWN_REASONS) expect(explain(code).message).not.toMatch(/\b(job|queue|request|indexer|kepub|ingest|drm)\b|[A-Z]_[A-Z]/i)
  })
  it('gives a backend code and its alias the same answer', () => {
    expect(explain('NO_COPIES')).toEqual(explain('no_match'))
    expect(explain('DRM')).toEqual(explain('locked_file'))
    expect(normalizeReason('download-stalled')).toBe('download_failed')
  })
  it.each([null, undefined, '', 'SOLAR_FLARE', 'constructor'])('falls back for %s', (code) => {
    expect(explain(code)).toEqual({ message: FALLBACK, actions: ['retry', 'upload'] })
  })
  it('offers only what the server allows, and always her own file', () => {
    expect(explain('BAD_FILE', job({ actions: ['retry', 'upload'] })).actions).toEqual(['upload', 'retry'])
    expect(explain('WORKER_STALLED', job({ actions: ['retry'] })).actions).toEqual(['retry', 'upload'])
  })
  it('does not offer an empty picker', () => {
    expect(explain('DOWNLOAD_STALLED', job({ candidateCount: 0 })).actions).toEqual(['retry'])
  })
  it('names the book that was in the wrong file', () => {
    const reason = 'The file is "Iron Flame" by Rebecca Yarros.'
    const answer = explain('WRONG_BOOK', job({ reason, actions: ['use_anyway', 'pick'] }))
    expect(answer.message).toBe(reason)
    expect(answer.actions).toEqual(['pick', 'useAnyway', 'upload'])
  })
})
