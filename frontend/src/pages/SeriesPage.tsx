import { useParams } from 'react-router'
import { Link } from 'react-router'
import { isNotFound } from '@/api/client'
import { useSeries } from '@/api/queries'
import { useBooks } from '@/app/live'
import { BookRow } from '@/components/BookRow'
import { ButtonLink } from '@/components/Button'
import { EmptyState, LoadError } from '@/components/EmptyState'
import { BackButton, PageHeader } from '@/components/Page'
import { SendNext } from '@/components/SendNext'
import { Loading, RowsSkeleton } from '@/components/Skeleton'
import type { BookView } from '@/domain/bookState'
import { plural, releaseDay } from '@/domain/dates'
import { formatPosition, isNovella, nextInSeries, orderSeries } from '@/domain/nextInSeries'
import type { Book } from '@/domain/types'
import { serverNow } from '@/lib/clock'

const ON_KOBO = ['onKobo', 'reading', 'finished']

export default function SeriesPage() {
  const { seriesId = '' } = useParams()
  const series = useSeries(seriesId)
  const all = useBooks(series.data?.books ?? [])

  if (!series.data) {
    return (
      <>
        <div className="pt-2"><BackButton /></div>
        {!series.isError ? <><Loading label="Loading series" /><div className="mx-auto max-w-[860px]"><RowsSkeleton /></div></>
          : isNotFound(series.error) ? <EmptyState title="We can't find this series." actions={<ButtonLink to="/search">Search for it</ButtonLink>} />
          : <LoadError title="This series didn't load." error={series.error} onRetry={() => void series.refetch()} retrying={series.isFetching} />}
      </>
    )
  }

  const views = new Map(all.map((b) => [b.book.id, b.view]))
  const order = orderSeries(all.map((b) => b.book))
  const isHers = (b: Book) => views.get(b.id)?.state !== 'none'
  const next = nextInSeries(all.map((b) => b.book), isHers, serverNow())
  const onKobo = all.filter((b) => ON_KOBO.includes(b.view.state)).length
  const count = order.orderKnown ? order.numbered.length : all.length
  const author = all[0]?.book.authors[0]

  const row = (book: Book, place?: string) => (
    <BookRow key={book.id} book={book} view={views.get(book.id) as BookView} place={place} meta={<SeriesMeta book={book} />} />
  )

  return (
    <div className="mx-auto max-w-[860px]">
      <div className="pt-2"><BackButton /></div>
      <PageHeader title={series.data.name} className="pt-1 pb-0 lg:pt-2" />
      {author && (
        <p className="type-body text-ink-2">
          {author.id ? <Link to={`/author/${encodeURIComponent(author.id)}`} className="inline-flex min-h-11 items-center font-medium text-accent hover:underline">{author.name}</Link> : author.name}
        </p>
      )}
      <p className="type-meta text-ink-2">{plural(count, 'book')}{onKobo > 0 && `, ${onKobo} on your Kobo`}</p>
      {series.data.description && <p className="type-synopsis mt-4">{series.data.description}</p>}

      <div className="mt-5 max-w-sm">
        {next.kind === 'book' && <SendNext book={next.book} label={next.label} />}
        {next.kind === 'complete' && (
          <>
            <p className="type-label rounded-control bg-onkobo-tint px-4 py-3.5 text-onkobo">You have every book in this series</p>
            {next.upcoming && releaseDay(next.upcoming.releaseDate) && (
              <p className="type-meta mt-2 text-ink-2">
                Book {formatPosition(next.upcoming.series!.position!)} comes out {releaseDay(next.upcoming.releaseDate)}
              </p>
            )}
          </>
        )}
      </div>

      {all.length === 0 ? <EmptyState title="We don't know the books in this series yet." actions={<ButtonLink to="/search">Search for a book</ButtonLink>} />
        : order.orderKnown ? (
          <>
            <ol aria-label="Books in order" className="mt-5">{order.numbered.map((b) => row(b, formatPosition(b.series!.position!)))}</ol>
            {order.unnumbered.length > 0 && (
              <section aria-labelledby="also" className="mt-8">
                <h2 id="also" className="type-section">Also in this series</h2>
                <ul>{order.unnumbered.map((b) => row(b))}</ul>
              </section>
            )}
          </>
        ) : (
          <>
            <p className="type-body mt-5 text-ink-2">We're not sure of the order, so these are listed by year.</p>
            <ul aria-label="Books by year" className="mt-1">{order.unnumbered.map((b) => row(b))}</ul>
          </>
        )}
    </div>
  )
}

function SeriesMeta({ book }: { book: Book }) {
  const text = [book.year, isNovella(book) ? 'Novella' : null].filter(Boolean).join(', ')
  return text ? <span className="type-meta mt-0.5 block text-ink-2 tabular-nums">{text}</span> : null
}
