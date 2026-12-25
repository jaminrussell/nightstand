import type { ReactNode } from 'react'
import { Link } from 'react-router'
import type { BookView } from '@/domain/bookState'
import type { Book } from '@/domain/types'
import { authorNames } from '@/lib/format'
import { BookCover, markCoverForTransition } from './BookCover'
import { bookHref } from './bookLink'
import { ProgressBar } from './ProgressBar'
import { StatusText } from './StatusPill'

type Props = { book: Book; view: BookView; sizes?: string; priority?: boolean; children?: ReactNode }

/**
 * Cover, title, author, and the state in words if the book is hers. The whole card is one link.
 * It reads as "Fourth Wing by Rebecca Yarros, on your Kobo, 42% read".
 */
export function BookCard({ book, view, sizes = '(min-width: 1100px) 152px, 124px', priority, children }: Props) {
  const author = authorNames(book.authors)
  const href = bookHref(book)
  const body = (
    <>
      <BookCover title={book.title} author={author} url={book.coverUrl} sizes={sizes} view={view} priority={priority} />
      {view.state === 'reading' && view.percent !== null && (
        <span className="mt-2 block" aria-hidden="true">
          <ProgressBar percent={view.percent} label="Read" />
        </span>
      )}
      <span className="type-book mt-2.5 line-clamp-2 text-ink group-hover:text-accent">{book.title}</span>
      {author && <span className="sr-only"> by </span>}
      <span className="type-meta mt-0.5 line-clamp-1 text-ink-2">{author}</span>
      {view.spoken && <span className="sr-only">, {view.spoken}</span>}
      <span className="mt-0.5 block" aria-hidden="true"><StatusText view={view} /></span>
    </>
  )
  if (!href) return <div>{body}{children}</div>
  return (
    <div className="relative">
      <Link
        to={href} state={{ book }} viewTransition
        onClick={(e) => markCoverForTransition(e.currentTarget)}
        className="group block rounded-cover"
      >
        {body}
      </Link>
      {children}
    </div>
  )
}
