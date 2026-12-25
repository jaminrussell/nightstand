import { before, book, inSeries, item, NOW } from '../../tests/fixtures/builders'
import { arrangeRails, chipsFrom, suggestionAfter } from './discover'
import { pastRows } from './history'
import { arrangeSearch } from './search'
import { syncProgress } from './setup'
import { sortShelf } from './shelf'
import { bookState } from './bookState'

const shelf = (key: string, ...ids: string[]) => ({ key, title: key, books: ids.map((id) => book({ id })) })

it('puts rails in our order and shows a book once in the first three', () => {
  const rails = arrangeRails([shelf('romance', 'a', 'c'), shelf('literary', 'z'), shelf('trending', 'a', 'b'), shelf('romantasy', 'b', 'd'), shelf('sci-fi', 'a')])
  expect(rails.map((r) => [r.key, r.books.map((b) => b.id).join('')])).toEqual([['trending', 'ab'], ['romantasy', 'd'], ['romance', 'c'], ['sci-fi', 'a'], ['literary', 'z']])
})
it('uses the chips of the server, or only shelves that are not nearly empty', () => {
  const full = shelf('romance', ...Array.from({ length: 12 }, (_, i) => `b${i}`))
  expect(chipsFrom({ shelves: [full, shelf('sci-fi', 'a')], chips: [] }).map((c) => c.key)).toEqual(['romance'])
  expect(chipsFrom({ shelves: [full], chips: [{ key: 'cozy', title: 'Cozy', kind: 'mood' }] }).map((c) => c.key)).toEqual(['cozy'])
})
it('suggests only a book that comes after the one she is reading', () => {
  const [one, two] = [inSeries('1'), inSeries('2')]
  expect(suggestionAfter(one, [one, two], () => false, () => true, NOW)?.book.id).toBe(two.id)
  expect(suggestionAfter(two, [one, two], () => false, () => true, NOW)).toBeNull()
  expect(suggestionAfter(one, [one, two], () => false, () => false, NOW)).toBeNull()
})
it('narrows search by chip, and never hides every answer', () => {
  const maas = book({ id: 'm', title: 'Kingdom of Ash', authors: [{ id: 'x', name: 'Sarah J. Maas' }] })
  const about = book({ id: 't', title: 'All About Maas', authors: [{ id: 'y', name: 'Someone' }] })
  const found = { books: [about, maas], authors: [{ id: 'x', name: 'Sarah J. Maas', count: 16 }], series: [] }
  expect(arrangeSearch(found, 'author', 'maas').books).toEqual([maas])
  expect(arrangeSearch(found, 'title', 'maas')).toMatchObject({ books: [about], authors: [] })
  expect(arrangeSearch(found, 'series', 'maas').books).toHaveLength(2)
  expect(arrangeSearch(found, 'all', 'ash').authors).toEqual([])
})
it('sorts the shelf', () => {
  const entry = (title: string, author: string, added: number) => {
    const b = book({ id: title, title, authors: [{ id: author, name: author }], library: item({ addedAt: before(added) }) })
    return { book: b, view: bookState(b, { now: NOW, lastSyncAt: null, koboSetUp: true }) }
  }
  const all = [entry('The Zoo', 'Amy Adams', 10), entry('Apple', 'Zed Brown', 99)]
  const order = (key: Parameters<typeof sortShelf>[1]) => sortShelf(all, key).map((i) => i.book.title)
  expect(order('added')).toEqual(['The Zoo', 'Apple'])
  expect(order('title')).toEqual(['Apple', 'The Zoo'])
  expect(order('author')).toEqual(['The Zoo', 'Apple'])
})
it('makes one plain sentence for each past book', () => {
  const event = (state: string, ago: number, jobId = 'a') => ({ at: before(ago), jobId, title: 'Fourth Wing', state, message: '' })
  const rows = pastRows([event('SYNCED_TO_KOBO', 3600), event('QUEUED', 7200), event('QUEUED', 1, 'open')], new Set(['open']), NOW)
  expect(rows).toHaveLength(1)
  expect(rows[0]!.sentence.join('Fourth Wing')).toBe('Fourth Wing arrived on your Kobo, today at 11:00 am.')
  expect(rows[0]!.events.map((e) => e.state)).toEqual(['QUEUED', 'SYNCED_TO_KOBO'])
})
it('detects only a sync that is later than the start of the wizard', () => {
  const device = (sync: number | null, contact: number | null) => [{ model: null, firmware: null, lastSyncOk: true, lastSyncAt: sync === null ? null : before(sync), lastContactAt: contact === null ? null : before(contact) }]
  const start = NOW - 60_000
  expect(syncProgress([], start, NOW)).toBe('waiting')
  expect(syncProgress(device(90, 90), start, NOW)).toBe('waiting')
  expect(syncProgress(device(90, 10), start, NOW)).toBe('seen')
  expect(syncProgress(device(5, 5), start, NOW)).toBe('done')
  expect(syncProgress([], start, NOW + 180_000)).toBe('late')
})
