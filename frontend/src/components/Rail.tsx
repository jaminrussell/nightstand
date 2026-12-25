import { ChevronLeft, ChevronRight } from 'lucide-react'
import { Component, useCallback, useId, useLayoutEffect, useRef, useState, type ReactNode } from 'react'
import { Link, useLocation } from 'react-router'
import { useBooks } from '@/app/live'
import type { Book } from '@/domain/types'
import { BookCard } from './BookCard'

/** Scroll places for each rail and history entry, so that Back returns her to the same book. */
const places = new Map<string, number>()

type Props = { id: string; title: string; note?: string; books: Book[]; seeAll?: string; priority?: boolean; children?: ReactNode }

export function Rail(props: Props) {
  if (props.books.length === 0) return null
  return <RailBoundary><RailView {...props} /></RailBoundary>
}

function RailView({ id, title, note, books, seeAll, priority }: Props) {
  const headingId = useId()
  const scroller = useRef<HTMLUListElement>(null)
  const place = `${useLocation().key}:${id}`
  const [ends, setEnds] = useState({ start: true, end: false })
  const items = useBooks(books)

  const measure = useCallback(() => {
    const el = scroller.current
    if (!el) return
    places.set(place, el.scrollLeft)
    const next = { start: el.scrollLeft < 8, end: el.scrollLeft + el.clientWidth > el.scrollWidth - 8 }
    setEnds((old) => (old.start === next.start && old.end === next.end ? old : next))
  }, [place])

  useLayoutEffect(() => {
    const el = scroller.current
    const left = places.get(place)
    if (el && left) el.scrollLeft = left
    measure()
  }, [place, measure])

  const move = (direction: 1 | -1) => {
    const el = scroller.current
    const calm = window.matchMedia('(prefers-reduced-motion: reduce)').matches
    el?.scrollBy({ left: direction * el.clientWidth * 0.8, behavior: calm ? 'auto' : 'smooth' })
  }
  const arrow = 'press hidden size-11 items-center justify-center rounded-full text-ink-2 hover:bg-sunken hover:text-ink disabled:opacity-30 lg:inline-flex'

  return (
    <section aria-labelledby={headingId} className="mt-8 lg:mt-11">
      <div className="flex min-h-11 items-center gap-2">
        <div className="min-w-0 flex-1">
          <h2 id={headingId} className="type-section">{title}</h2>
          {note && <p className="type-meta text-ink-3">{note}</p>}
        </div>
        {seeAll && (
          <Link to={seeAll} aria-label={`See all: ${title}`} className="type-label -mr-2 inline-flex min-h-11 shrink-0 items-center rounded-control px-2 text-accent hover:text-accent-press">
            See all
          </Link>
        )}
        <button type="button" className={arrow} disabled={ends.start} onClick={() => move(-1)} aria-label={`Earlier books in ${title}`}><ChevronLeft size={20} /></button>
        <button type="button" className={arrow} disabled={ends.end} onClick={() => move(1)} aria-label={`More books in ${title}`}><ChevronRight size={20} /></button>
      </div>
      <ul
        ref={scroller} onScroll={measure} aria-labelledby={headingId}
        className="no-scrollbar bleed mt-1.5 flex snap-x snap-proximity gap-3.5 overflow-x-auto overscroll-x-contain pt-1.5 pb-4 lg:gap-5"
      >
        {items.map(({ book, view }, i) => (
          <li key={book.id} className="w-31 shrink-0 snap-start lg:w-38">
            <BookCard book={book} view={view} priority={priority && i < 3} />
          </li>
        ))}
      </ul>
    </section>
  )
}

/** One broken rail disappears. The others stay. */
class RailBoundary extends Component<{ children: ReactNode }, { failed: boolean }> {
  override state = { failed: false }
  static getDerivedStateFromError() {
    return { failed: true }
  }
  override componentDidCatch(error: unknown) {
    console.error('A rail could not be shown', error)
  }
  override render() {
    return this.state.failed ? null : this.props.children
  }
}
