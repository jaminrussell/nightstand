import { isUnreleased } from './dates'
import type { Book } from './types'

/** Positions are strings. Compare them as numbers: 1, 1.5, 2, 10. */
export function positionValue(position: string | null | undefined): number | null {
  if (position === null || position === undefined || position.trim() === '') return null
  const n = Number(position)
  return Number.isFinite(n) ? n : null
}

export const bookPosition = (book: Pick<Book, 'series'>) => positionValue(book.series?.position)

export function isNovella(book: Pick<Book, 'series'>): boolean {
  const p = bookPosition(book)
  return p !== null && !Number.isInteger(p)
}

export type SeriesOrder = {
  /** Books with a known place, in reading order. */
  numbered: Book[]
  /** Books in the series with no known place, by year. */
  unnumbered: Book[]
  /** False when no book has a place. Then the list is by year and shows no numbers. */
  orderKnown: boolean
}

export function orderSeries(books: Book[]): SeriesOrder {
  const numbered = books
    .filter((b) => bookPosition(b) !== null)
    .sort((a, b) => bookPosition(a)! - bookPosition(b)! || byYear(a, b))
  const unnumbered = books.filter((b) => bookPosition(b) === null).sort(byYear)
  return { numbered, unnumbered, orderKnown: numbered.length > 0 }
}

const byYear = (a: Book, b: Book) =>
  (a.year ?? Infinity) - (b.year ?? Infinity) || a.title.localeCompare(b.title)

export type NextInSeries =
  | { kind: 'book'; book: Book; label: string }
  /** She has every released book. `upcoming` is the next one with a date in the future. */
  | { kind: 'complete'; upcoming: Book | null }
  /** Nothing can be recommended, because there is no order or no book. */
  | { kind: 'unknown' }

/**
 * The next book to send: the first released book that she does not have after the last one she has.
 * If there is none after it, the first gap before it. Novellas count only when she reaches one in
 * order after a book she has; they are never the way into a series.
 */
export function nextInSeries(books: Book[], isHers: (book: Book) => boolean, nowMs: number): NextInSeries {
  const { numbered } = orderSeries(books.filter((b) => b.kind === 'book'))
  if (numbered.length === 0) return { kind: 'unknown' }

  const lastHers = numbered.findLastIndex(isHers)
  const candidates = numbered
    .map((book, index) => ({ book, index }))
    .filter(({ book }) => !isHers(book) && !isUnreleased(book, nowMs))

  const next =
    lastHers === -1
      ? (candidates.find(({ book }) => bookPosition(book)! >= 1 && !isNovella(book)) ?? candidates[0])
      : (candidates.find(({ index }) => index > lastHers) ?? candidates[0])

  if (next) {
    const position = next.book.series!.position!
    return { kind: 'book', book: next.book, label: `Send book ${formatPosition(position)} to Kobo` }
  }
  const upcoming = numbered.find((b) => !isHers(b) && isUnreleased(b, nowMs)) ?? null
  return { kind: 'complete', upcoming }
}

/** "1.0" is shown as "1". */
export function formatPosition(position: string): string {
  const n = positionValue(position)
  return n === null ? position : String(n)
}

/** For a badge: "Book 2 of 5 · The Empyrean". The total appears only when it is known. */
export function seriesBadge(series: Book['series']): string | null {
  if (!series) return null
  if (positionValue(series.position) === null) return series.name
  const total = series.total ? ` of ${series.total}` : ''
  return `Book ${formatPosition(series.position!)}${total} · ${series.name}`
}

/** For a row or a sentence: "Book 2 of The Empyrean". */
export function seriesPhrase(series: Book['series']): string | null {
  if (!series) return null
  if (positionValue(series.position) === null) return series.name
  return `Book ${formatPosition(series.position!)} of ${series.name}`
}
