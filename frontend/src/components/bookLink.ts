import type { BookView } from '@/domain/bookState'
import { hasPage } from '@/domain/overlay'
import type { Book } from '@/domain/types'
import { authorNames } from '@/lib/format'

export const bookHref = (book: Pick<Book, 'id'>) => (hasPage(book.id) ? `/book/${encodeURIComponent(book.id)}` : null)

/** "Fourth Wing by Rebecca Yarros, on your Kobo, 42% read" */
export function bookLabel(book: Book, view: BookView): string {
  const by = book.authors.length ? ` by ${authorNames(book.authors)}` : ''
  return `${book.title}${by}${view.spoken ? `, ${view.spoken}` : ''}`
}
