import type { Book, ChipLink, LibraryBook, Shelf } from './types'
import { bookPosition, nextInSeries } from './nextInSeries'

const RAILS: { key: string; title: string; note?: string }[] = [
  { key: 'trending', title: 'Trending now' },
  { key: 'romantasy', title: 'Romantasy & fantasy' },
  { key: 'romance', title: 'Popular romance' },
  { key: 'mystery-thriller', title: 'Gripping thrillers' },
  { key: 'sci-fi', title: 'Sci-fi' },
  { key: 'new-releases', title: 'New releases' },
  { key: 'free-classics', title: 'Free classics', note: 'Free, and ready in seconds' },
  { key: 'for-you', title: 'Picked for you' },
  { key: 'next-in-series', title: 'Next in your series' },
]
const HERO_SHELF = 'next-in-series'
const UNIQUE_RAILS = 3

export type RailData = { key: string; title: string; note?: string; books: Book[] }

/** Our order first, then anything new from the server. A book appears once in the first three rails. */
export function arrangeRails(shelves: Shelf[]): RailData[] {
  const byKey = new Map(shelves.map((s) => [s.key, s]))
  const known = RAILS.flatMap((r) => {
    const shelf = byKey.get(r.key)
    // The hero already shows the first of these, so a rail needs at least one more.
    return shelf && (r.key !== HERO_SHELF || shelf.books.length > 1) ? [{ ...r, books: shelf.books }] : []
  })
  const names = new Set(RAILS.map((r) => r.key))
  const rest = shelves
    .filter((s) => !names.has(s.key))
    .map(({ key, title, books }) => ({ key, title, books }))
  const seen = new Set<string>()
  return [...known, ...rest].filter((r) => r.books.length > 0).map((rail, i) => {
    if (i >= UNIQUE_RAILS) return rail
    const books = rail.books.filter((b) => !seen.has(b.id))
    books.forEach((b) => seen.add(b.id))
    return { ...rail, books }
  })
}

const GENRES: Record<string, string> = {
  romantasy: 'Romantasy', romance: 'Romance', 'mystery-thriller': 'Thrillers', 'sci-fi': 'Sci-fi',
  fantasy: 'Fantasy', literary: 'Literary',
}
const MIN_BOOKS = 12
export const shelfTitle = (key: string): string | null => RAILS.find((r) => r.key === key)?.title ?? GENRES[key] ?? null

/** The server lists the chips. If it does not, offer only genres that we know are not empty. */
export function chipsFrom(home: { shelves: Shelf[]; chips: ChipLink[] }): ChipLink[] {
  if (home.chips.length > 0) return home.chips
  return Object.entries(GENRES).flatMap(([key, title]) => {
    const shelf = home.shelves.find((s) => s.key === key)
    return shelf && shelf.books.length >= MIN_BOOKS ? [{ key, title, kind: 'genre' as const }] : []
  })
}

export type Suggestion = { heading: string; book: Book }
const NEARLY_DONE = 70

export function serverSuggestion(shelves: Shelf[], library: LibraryBook[], allowed: (book: Book) => boolean): Suggestion | null {
  const book = shelves.find((s) => s.key === HERO_SHELF)?.books.find(allowed)
  if (!book) return null
  const finished = library.some((b) => b.seriesName !== null && b.seriesName === book.series?.name && b.reading?.status === 'finished')
  return { heading: finished ? 'Continue your series' : 'Next in your series', book }
}

/** The book she is nearly through, whose series we should look up. */
export function nearlyDone(library: LibraryBook[]): LibraryBook | null {
  return library
    .filter((b) => b.workId && b.seriesName && b.reading?.status === 'reading' && (b.reading.percent ?? 0) >= NEARLY_DONE)
    .sort((a, b) => (b.reading!.updatedAt ?? '').localeCompare(a.reading!.updatedAt ?? ''))[0] ?? null
}
export function suggestionAfter(current: Book, seriesBooks: Book[], isHers: (b: Book) => boolean, allowed: (b: Book) => boolean, now: number): Suggestion | null {
  const all = seriesBooks.some((b) => b.id === current.id) ? seriesBooks : [current, ...seriesBooks]
  const next = nextInSeries(all, (b) => b.id === current.id || isHers(b), now)
  if (next.kind !== 'book' || !allowed(next.book)) return null
  if ((bookPosition(next.book) ?? 0) <= (bookPosition(current) ?? 0)) return null
  return { heading: 'Next in your series', book: next.book }
}
