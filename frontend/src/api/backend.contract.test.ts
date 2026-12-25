import type * as z from 'zod'
import answers from '../../tests/fixtures/backend-answers.json'
import * as adapt from './adapters'
import * as s from './schemas'

/**
 * Real answers of the real server. backend/tests/integration/test_full_app.py saves them:
 *   NIGHTSTAND_CAPTURE=../frontend/tests/fixtures/backend-answers.json pytest tests/integration/test_full_app.py
 */

type Def = { type: string; shape?: Record<string, z.ZodType>; element?: z.ZodType; innerType?: z.ZodType; in?: z.ZodType }

/** Keys that a schema reads and the server never sent. The schemas turn those into null without a word. */
function missing(schema: z.ZodType, value: unknown, path = ''): string[] {
  const def = schema.def as unknown as Def
  if (value === null || value === undefined) return []
  if (def.shape) {
    return Object.entries(def.shape).flatMap(([key, inner]) =>
      key in (value as object) ? missing(inner, (value as Record<string, unknown>)[key], `${path}.${key}`) : [`${path}.${key}`])
  }
  if (def.element) return (value as unknown[]).flatMap((v) => missing(def.element!, v, `${path}[]`))
  const inner = def.innerType ?? def.in
  return inner ? missing(inner, value, path) : []
}

const cases: [keyof typeof answers, z.ZodType, (body: unknown) => unknown][] = [
  ['session_first_run', s.sessionSchema, adapt.parseSession],
  ['session', s.sessionSchema, adapt.parseSession],
  ['home_empty', s.homeSchema, adapt.parseHome],
  ['home', s.homeSchema, adapt.parseHome],
  ['shelf', s.worksPageSchema, adapt.parseWorksPage],
  ['search', s.searchSchema, adapt.parseSearch],
  ['work', s.workDetailSchema, adapt.parseWorkDetail],
  ['author', s.authorSchema, adapt.parseAuthor],
  ['series', s.seriesSchema, adapt.parseSeries],
  ['job_new', s.jobSchema, adapt.parseJob],
  ['job_pick', s.jobSchema, adapt.parseJob],
  ['job_needs_pick', s.jobSchema, adapt.parseJob],
  ['candidates', s.candidatesSchema, adapt.parseCandidates],
  ['activity', s.activitySchema, adapt.parseActivity],
  ['library', s.libraryPageSchema, adapt.parseLibraryPage],
  ['kobo', s.koboSchema, adapt.parseKobo],
]
/** The page works without these, and the server does not have them. */
const OPTIONAL = new Set(['.description'])

it.each(cases)('the server answer "%s" has every field that the web app reads', (name, schema, parse) => {
  expect(new Set(missing(schema, answers[name])).difference(OPTIONAL)).toEqual(new Set())
  expect(() => parse(answers[name])).not.toThrow()
})

it('finds a field that the server left out', () => {
  const { kobo_status: _, ...item } = answers.library.items[0]!
  expect(missing(s.libraryPageSchema, { items: [item], next_cursor: null })).toEqual(['.items[].kobo_status'])
})

it('keeps the meaning, not only the shape', () => {
  expect(adapt.parseSession(answers.session_first_run)).toMatchObject({ user: null, needsSetup: true, people: [] })
  expect(adapt.parseSession(answers.session)).toMatchObject({ user: { id: 1, name: 'Mia', isAdmin: true }, needsSetup: false })
  const home = adapt.parseHome(answers.home)
  expect(home.shelves[0]).toMatchObject({ key: 'trending', title: 'Trending now' })
  expect(home.shelves).toHaveLength(answers.home.shelves.length)
  expect(adapt.parseWorkDetail(answers.work)).toMatchObject({
    title: 'Pride and Prejudice', library: { format: 'kepub', koboStatus: 'waiting' }, job: { state: 'READY_TO_SYNC' },
  })
  expect(adapt.parseJob(answers.job_needs_pick)).toMatchObject({ state: 'NEEDS_PICK', actions: ['pick', 'cancel'] })
  expect(adapt.parseLibraryPage(answers.library).items[0]).toMatchObject({ title: 'Pride and Prejudice', reading: null })
  expect(adapt.parseKobo(answers.kobo).devices[0]).toMatchObject({ model: 'Kobo Libra Colour', lastSyncOk: true })
  const sources = adapt.parseSystem(answers.system).sources
  expect(sources.find((x) => x.name === 'gutenberg')).toMatchObject({ state: 'working', checkedAt: expect.any(String) })
  expect(sources.find((x) => x.name === 'shelfmark')).toMatchObject({ state: 'off', checkedAt: null })
})
