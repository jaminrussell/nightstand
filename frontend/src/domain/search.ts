import type { TopRef } from '@/api/adapters'
import type { SearchType } from '@/api/queries'
import type { Book } from './types'

const words = (s: string) =>
  s.normalize('NFKD').replace(/[\u0300-\u036f]/g, '').toLowerCase().split(/[^a-z0-9]+/).filter(Boolean)

const matches = (text: string, query: string[]) => {
  const have = words(text)
  return query.every((q) => have.some((w) => w.startsWith(q)))
}

export type Arranged = { authors: TopRef[]; series: TopRef[]; books: Book[] }

/**
 * Puts results in the order the chip asks for. The server may ignore `type`, so this narrows the
 * list here too. If nothing fits, it keeps every result; a chip must not hide a good answer.
 */
export function arrangeSearch(found: Arranged, type: SearchType, q: string): Arranged {
  const query = words(q)
  const narrow = (test: (b: Book) => boolean) => {
    const kept = found.books.filter(test)
    return kept.length > 0 ? kept : found.books
  }
  switch (type) {
    case 'all':
      return {
        books: found.books,
        // One strong match only. The first one that really has her words in its name.
        authors: found.authors.filter((a) => matches(a.name, query)).slice(0, 1),
        series: found.series.filter((s) => matches(s.name, query)).slice(0, 1),
      }
    case 'title':
      return { authors: [], series: [], books: narrow((b) => matches(`${b.title} ${b.subtitle ?? ''}`, query)) }
    case 'author':
      return { authors: found.authors, series: [], books: narrow((b) => b.authors.some((a) => matches(a.name, query))) }
    case 'series':
      return { authors: [], series: found.series, books: narrow((b) => b.series !== null && matches(b.series.name, query)) }
  }
}
