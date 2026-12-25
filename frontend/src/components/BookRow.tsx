import type { ReactNode } from 'react'
import { Link } from 'react-router'
import { useBookActions, useIsBusy, useProblem } from '@/app/useBookActions'
import type { BookView } from '@/domain/bookState'
import { isUnreleased, releaseDay } from '@/domain/dates'
import { seriesPhrase } from '@/domain/nextInSeries'
import type { Book } from '@/domain/types'
import { serverNow } from '@/lib/clock'
import { useConnection } from '@/lib/connection'
import { authorNames } from '@/lib/format'
import { BookCover, markCoverForTransition } from './BookCover'
import { bookHref, bookLabel } from './bookLink'
import { Button } from './Button'
import { StatusPill } from './StatusPill'

type Props = {
  book: Book
  view: BookView
  /** The place in a series, shown as a column because the order is the information. */
  place?: string | null
  /** The second and third lines. Default: author, then series and year. */
  meta?: ReactNode
  onAct?: () => void
}

/** The row opens the book. `Send` is a separate target. */
export function BookRow({ book, view, place, meta, onAct }: Props) {
  const problem = useProblem(book.id)
  const href = bookHref(book)
  const title = <span className="type-book line-clamp-2 text-ink">{book.title}</span>
  return (
    <li className="border-b border-line last:border-0">
      <div className="relative flex min-h-26 items-center gap-3.5 py-2">
        {place !== undefined && (
          <span className="w-7 shrink-0 text-center font-display text-xl font-medium text-ink-2 tabular-nums">{place}</span>
        )}
        <BookCoverCell book={book} view={view} />
        <div className="min-w-0 flex-1">
          {href ? (
            <Link
              to={href} state={{ book }} viewTransition aria-label={bookLabel(book, view)}
              onClick={(e) => {
                const row = e.currentTarget.closest('li')
                if (row) markCoverForTransition(row)
                onAct?.()
              }}
              className="after:absolute after:inset-0 hover:[&>span]:text-accent"
            >
              {title}
            </Link>
          ) : title}
          {meta ?? <DefaultMeta book={book} />}
          <div className="mt-1.5 xs:hidden empty:hidden"><RowPill view={view} /></div>
          {problem && <p role="alert" className="type-meta mt-1 text-help">{problem}</p>}
        </div>
        <RowAction book={book} view={view} onAct={onAct} />
      </div>
    </li>
  )
}

const BookCoverCell = ({ book, view }: { book: Book; view: BookView }) => (
  <BookCover title={book.title} author={authorNames(book.authors)} url={book.coverUrl} sizes="60px" view={view} className="w-15 shrink-0" />
)

function DefaultMeta({ book }: { book: Book }) {
  const detail = [seriesPhrase(book.series), book.year].filter(Boolean).join(', ')
  return (
    <>
      <span className="type-meta mt-0.5 line-clamp-1 text-ink-2">{authorNames(book.authors)}</span>
      {detail && <span className="type-meta mt-0.5 line-clamp-1 text-ink-3">{detail}</span>}
    </>
  )
}

const RowPill = ({ view }: { view: BookView }) => (view.state === 'none' ? null : <StatusPill view={view} />)

function RowAction({ book, view, onAct }: { book: Book; view: BookView; onAct?: () => void }) {
  const run = useBookActions()
  const busy = useIsBusy(book.id)
  const connection = useConnection()
  if (view.state === 'none' || view.state === 'library') {
    if (view.state === 'none' && isUnreleased(book, serverNow())) {
      const day = releaseDay(book.releaseDate) ?? (book.year ? String(book.year) : null)
      return <span className="type-meta relative max-w-24 shrink-0 text-right text-ink-2">{day ? `Out ${day}` : 'Not out yet'}</span>
    }
    return (
      <Button
        className="relative z-10 shrink-0"
        disabled={busy || connection !== 'ok'}
        aria-label={`Send ${book.title} to Kobo`}
        onClick={() => {
          onAct?.()
          void run(view.state === 'none' ? 'send' : 'sendStored', book)
        }}
      >
        Send
      </Button>
    )
  }
  return <span className="hidden max-w-[42%] shrink-0 xs:block"><RowPill view={view} /></span>
}
