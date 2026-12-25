import type { Book, Job, LibraryBook } from '@/domain/types'

export const NOW = Date.parse('2026-12-25T20:00:00Z')
export const before = (seconds: number) => new Date(NOW - seconds * 1000).toISOString()

export const job = (over: Partial<Job> = {}): Job => ({
  id: 'j1', workId: 'w1', title: 'Fourth Wing', state: 'QUEUED', origin: 'request', progress: null, bytesDone: null,
  bytesTotal: null, stateChangedAt: before(1), progressAt: null, statusText: null, reasonCode: null, reason: null, actions: [],
  candidateCount: null, replacesItemId: null, libraryItemId: null, providers: [], createdAt: before(5), updatedAt: before(1), ...over,
})
export const item = (over: Partial<LibraryBook> = {}): LibraryBook => ({
  id: 7, workId: 'w1', title: 'Fourth Wing', author: 'Rebecca Yarros', coverUrl: null, seriesName: null, seriesPosition: null,
  format: 'kepub', sizeBytes: 1, onKobo: true, koboStatus: 'waiting', warning: null, readyAt: before(600), deliveredAt: null,
  confirmedAt: null, reading: null, addedAt: before(600), ...over,
})
export const book = (over: Partial<Book> = {}): Book => ({
  id: 'w1', title: 'Fourth Wing', subtitle: null, authors: [{ id: 'a1', name: 'Rebecca Yarros' }], coverUrl: '/api/covers/w1?v=3',
  year: 2023, releaseDate: null, series: null, genres: [], kind: 'book', rating: null, instant: false, library: null, job: null, why: null, ...over,
})
export const inSeries = (position: string | null, over: Partial<Book> = {}): Book =>
  book({ id: `w${position ?? over.title}`, title: `Book ${position}`, series: { id: 's1', name: 'The Empyrean', position, total: null }, ...over })
