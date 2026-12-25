import type { BookView } from './bookState'
import { positionValue } from './nextInSeries'
import type { Book } from './types'

export type SortKey = 'added' | 'title' | 'author' | 'read'
export const SORTS: { key: SortKey; label: string }[] = [
  { key: 'added', label: 'Recently added' }, { key: 'title', label: 'Title' },
  { key: 'author', label: 'Author' }, { key: 'read', label: 'Recently read' },
]
type Item = { book: Book; view: BookView }

const titleKey = (s: string) => s.replace(/^(the|an?)\s+/i, '')
/** Authors sort by last name, as on a real shelf. */
const lastName = (b: Book) => {
  const name = b.authors[0]?.name ?? ''
  return `${name.split(' ').at(-1)} ${name}`
}
const newest = (a: string | null | undefined, b: string | null | undefined) => (b ?? '').localeCompare(a ?? '')

export function sortShelf(items: Item[], sort: SortKey): Item[] {
  const byTitle = (a: Item, b: Item) => titleKey(a.book.title).localeCompare(titleKey(b.book.title), 'en', { sensitivity: 'base' })
  const compare: Record<SortKey, (a: Item, b: Item) => number> = {
    added: (a, b) => newest(a.book.library?.addedAt, b.book.library?.addedAt),
    title: byTitle,
    author: (a, b) =>
      lastName(a.book).localeCompare(lastName(b.book), 'en', { sensitivity: 'base' }) ||
      (a.book.series?.name ?? '').localeCompare(b.book.series?.name ?? '') ||
      (positionValue(a.book.series?.position) ?? 0) - (positionValue(b.book.series?.position) ?? 0) ||
      byTitle(a, b),
    read: (a, b) => newest(a.book.library?.reading?.updatedAt, b.book.library?.reading?.updatedAt),
  }
  return [...items].sort(compare[sort])
}
