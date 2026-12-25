import { useState } from 'react'
import { useParams } from 'react-router'
import type { AuthorDetail } from '@/api/adapters'
import { isNotFound } from '@/api/client'
import { useAuthor } from '@/api/queries'
import { useBooks } from '@/app/live'
import { BookCard } from '@/components/BookCard'
import { BookGrid, GRID_SIZES } from '@/components/BookGrid'
import { Button, ButtonLink } from '@/components/Button'
import { EmptyState, LoadError } from '@/components/EmptyState'
import { BackButton, PageHeader } from '@/components/Page'
import { Rail } from '@/components/Rail'
import { GridSkeleton, Loading } from '@/components/Skeleton'
import { orderSeries } from '@/domain/nextInSeries'
import type { Book } from '@/domain/types'

export default function AuthorPage() {
  const { authorId = '' } = useParams()
  const author = useAuthor(authorId)
  return (
    <>
      <div className="pt-2"><BackButton /></div>
      {author.data ? <Author key={authorId} author={author.data} />
        : !author.isError ? <><Loading label="Loading author" /><span className="skeleton mt-3 mb-8 block h-9 w-60 rounded-full" aria-hidden="true" /><BookGrid label="Books"><GridSkeleton /></BookGrid></>
        : isNotFound(author.error) ? <EmptyState title="We can't find this author." actions={<ButtonLink to="/search">Search again</ButtonLink>} />
        : <LoadError title="This author didn't load." error={author.error} onRetry={() => void author.refetch()} retrying={author.isFetching} />}
    </>
  )
}

function Author({ author }: { author: AuthorDetail }) {
  const [showOther, setShowOther] = useState(false)
  const [photoFailed, setPhotoFailed] = useState(false)
  const everything = new Map([...author.series.flatMap((s) => s.books), ...author.standalone].map((b) => [b.id, b]))
  const hers = useBooks([...everything.values()]).filter((b) => b.view.state !== 'none').map((b) => b.book)
  const standalone = [...author.standalone].sort((a, b) => (b.year ?? 0) - (a.year ?? 0))
  // The page may use only pictures from our own server.
  const photo = author.photoUrl?.startsWith('/') && !photoFailed ? author.photoUrl : null

  return (
    <>
      <div className="flex items-center gap-5">
        {photo && <img src={photo} alt="" width={88} height={88} onError={() => setPhotoFailed(true)} className="size-22 shrink-0 rounded-full bg-sunken object-cover" />}
        <PageHeader title={author.name} className="pt-1 lg:pt-3" />
      </div>
      {author.bio && <Bio text={author.bio} />}
      <Rail id="hers" title={`Your books by ${author.name}`} books={hers} />
      {author.series.map(({ series, books }) => {
        const { numbered, unnumbered } = orderSeries(books)
        return <Rail key={series.id} id={series.id} title={series.name} books={[...numbered, ...unnumbered]} seeAll={`/series/${encodeURIComponent(series.id)}`} />
      })}
      {standalone.length > 0 && <GridSection id="standalone" title={author.series.length > 0 ? 'Other books' : 'Books'} books={standalone} />}
      {everything.size === 0 && <EmptyState title="We don't know any books by this author yet." actions={<ButtonLink to="/search">Search for a book</ButtonLink>} />}
      {author.collections.length > 0 && (
        <div className="mt-8 border-t border-line pt-3">
          <Button variant="quiet" className="-ml-4" aria-expanded={showOther} onClick={() => setShowOther(!showOther)}>
            {showOther ? 'Hide other editions' : `Show other editions (${author.collections.length})`}
          </Button>
          {showOther && <GridSection id="other" title="Box sets and other editions" books={author.collections} />}
        </div>
      )}
    </>
  )
}

function Bio({ text }: { text: string }) {
  const [open, setOpen] = useState(false)
  const long = text.length > 260
  return (
    <div>
      <p className={`type-synopsis text-ink-2 ${long && !open ? 'line-clamp-4' : ''}`}>{text}</p>
      {long && <button type="button" aria-expanded={open} onClick={() => setOpen(!open)} className="type-label min-h-11 text-accent">{open ? 'Less' : 'More'}</button>}
    </div>
  )
}

function GridSection({ id, title, books }: { id: string; title: string; books: Book[] }) {
  const items = useBooks(books)
  return (
    <section aria-labelledby={id} className="mt-8">
      <h2 id={id} className="type-section mb-3">{title}</h2>
      <BookGrid label={title}>
        {items.map(({ book, view }) => <li key={book.id}><BookCard book={book} view={view} sizes={GRID_SIZES} /></li>)}
      </BookGrid>
    </section>
  )
}
