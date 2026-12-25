import { ChevronRight, Star } from 'lucide-react'
import { useEffect, useLayoutEffect, useRef, useState, type ReactNode } from 'react'
import { Link, useLocation, useParams } from 'react-router'
import { libraryToBook } from '@/api/adapters'
import { isNotFound } from '@/api/client'
import { useLibrary, useWork } from '@/api/queries'
import { useBook } from '@/app/live'
import { useBookActions } from '@/app/useBookActions'
import { BookCover } from '@/components/BookCover'
import { Button, ButtonLink } from '@/components/Button'
import { EmptyState, LoadError } from '@/components/EmptyState'
import { BackButton, usePageTitle } from '@/components/Page'
import { PrimaryAction } from '@/components/PrimaryAction'
import { ProgressSteps } from '@/components/ProgressSteps'
import { Rail } from '@/components/Rail'
import { RestoreProgress } from '@/components/RestoreProgress'
import { DetailSkeleton, Loading } from '@/components/Skeleton'
import type { BookView } from '@/domain/bookState'
import { isUnreleased, releaseDay } from '@/domain/dates'
import { orderSeries, seriesBadge } from '@/domain/nextInSeries'
import { isWorkId } from '@/domain/overlay'
import type { Book, BookDetail } from '@/domain/types'
import { useInView } from '@/hooks/useInView'
import { useIsDesktop } from '@/hooks/useMediaQuery'
import { serverNow } from '@/lib/clock'
import { authorNames, safeHtml, shortCount } from '@/lib/format'

export default function BookPage() {
  const { workId = '' } = useParams()
  return <BookById key={workId} id={workId} />
}

function BookById({ id }: { id: string }) {
  const fromServer = isWorkId(id)
  const work = useWork(id, fromServer)
  const library = useLibrary()
  // The card she tapped already knows the cover and title, so the page opens with them.
  const seed = (useLocation().state as { book?: Book } | null)?.book
  const file = library.data?.find((b) => (fromServer ? b.workId === id : `lib-${b.id}` === id))
  const book: Book | undefined = work.data ?? (seed?.id === id ? seed : undefined) ?? (file && libraryToBook(file))

  if (book) return <Detail cached={book} detail={work.data ?? null} loading={fromServer && work.isPending} failed={work.isError && !work.data ? () => void work.refetch() : null} />
  const missing = fromServer ? isNotFound(work.error) : library.isSuccess
  return (
    <>
      <div className="pt-2"><BackButton /></div>
      {missing ? (
        <EmptyState title="We can't find this book." actions={<ButtonLink to="/search">Search for it</ButtonLink>}>The link may be old.</EmptyState>
      ) : work.isError || library.isError ? (
        <LoadError title="This book didn't load." error={work.error ?? library.error} onRetry={() => void (fromServer ? work.refetch() : library.refetch())} retrying={work.isFetching}>
          <ButtonLink to="/shelf" variant="outline">Go to My Kobo</ButtonLink>
        </LoadError>
      ) : (
        <><Loading label="Loading book" /><DetailSkeleton /></>
      )}
    </>
  )
}

function Detail({ cached, detail, loading, failed }: { cached: Book; detail: BookDetail | null; loading: boolean; failed: (() => void) | null }) {
  const { book, view } = useBook(cached)
  const desktop = useIsDesktop()
  const [action, actionInView] = useInView<HTMLDivElement>(true)
  usePageTitle(book.title)

  const cover = (
    <BookCover
      title={book.title} author={authorNames(book.authors)} url={book.coverUrl} view={view} ribbon="detail" priority hero
      sizes={desktop ? '280px' : '180px'} className={desktop ? 'w-full' : 'mx-auto w-[min(180px,27dvh)]'}
    />
  )
  const head = <Head book={book} centred={!desktop} />
  const actions = <div ref={action}><Actions book={book} view={view} /></div>
  const body = <Body book={book} view={view} detail={detail} loading={loading} failed={failed} />

  return (
    <div className="mx-auto max-w-[1080px]">
      <div className="pt-2"><BackButton /></div>
      {desktop ? (
        <div className="mt-4 grid grid-cols-[280px_minmax(0,1fr)] items-start gap-14">
          <div className="sticky top-8 space-y-6 text-center">{cover}{actions}</div>
          <div>{head}{body}</div>
        </div>
      ) : (
        <>
          {cover}
          <div className="mt-4 text-center">{head}</div>
          <div className="mx-auto mt-3 max-w-sm text-center">{actions}</div>
          {body}
        </>
      )}
      {!desktop && !actionInView && (
        <div className="fixed inset-x-0 bottom-[calc(4rem+env(safe-area-inset-bottom))] z-30 flex items-center gap-3 border-t border-line bg-paper px-5 py-2 md:bottom-0 md:left-19 md:px-8 md:py-3">
          <span className="type-book line-clamp-2 min-w-0 flex-1">{book.title}</span>
          <CompactAction book={book} view={view} />
        </div>
      )}
    </div>
  )
}

function Head({ book, centred }: { book: Book; centred: boolean }) {
  const badge = seriesBadge(book.series)
  const badgeLook = 'type-meta inline-flex min-h-11 items-center gap-1 rounded-control bg-sunken px-3.5 py-1.5 font-semibold text-ink-2'
  return (
    <>
      <h1 tabIndex={-1} className={centred ? 'type-title' : 'type-display'}>{book.title}</h1>
      <p className={`type-body flex flex-wrap items-center text-ink-2 ${centred ? 'justify-center' : ''}`}>
        {book.authors.map((a, i) => (
          <span key={a.id || a.name} className="inline-flex items-center">
            {i > 0 && <span className="mr-1">,</span>}
            {a.id ? <Link to={`/author/${encodeURIComponent(a.id)}`} className="inline-flex min-h-11 items-center font-medium text-accent hover:text-accent-press hover:underline">{a.name}</Link> : a.name}
          </span>
        ))}
      </p>
      {badge && (
        book.series?.id
          ? <Link to={`/series/${encodeURIComponent(book.series.id)}`} className={`${badgeLook} hover:text-accent`}>{badge}<ChevronRight size={16} aria-hidden="true" /></Link>
          : <span className={badgeLook}>{badge}</span>
      )}
    </>
  )
}

const notOutYet = (book: Book, view: BookView) => view.state === 'none' && isUnreleased(book, serverNow())
const outOn = (book: Book) => releaseDay(book.releaseDate) ?? String(book.year)

function Actions({ book, view }: { book: Book; view: BookView }) {
  if (notOutYet(book, view)) {
    return <p className="type-label rounded-control bg-neutral-tint px-4 py-3.5 text-neutral">Comes out {outOn(book)}</p>
  }
  return (
    <>
      <PrimaryAction book={book} view={view} />
      <ProgressSteps view={view} />
      <RestoreProgress book={book} />
      {book.library?.warning && <p className="type-meta mt-3 text-ink-2">{book.library.warning}</p>}
    </>
  )
}
function CompactAction({ book, view }: { book: Book; view: BookView }) {
  if (notOutYet(book, view)) return <span className="type-meta text-ink-2">Out {outOn(book)}</span>
  return <PrimaryAction book={book} view={view} compact />
}

function Body({ book, view, detail, loading, failed }: { book: Book; view: BookView; detail: BookDetail | null; loading: boolean; failed: (() => void) | null }) {
  const run = useBookActions()
  const facts: { key: string; node: ReactNode }[] = []
  if (book.rating) {
    facts.push({
      key: 'rating',
      node: (
        <span className="inline-flex items-center gap-1.5">
          <Star size={15} fill="currentColor" aria-hidden="true" className="text-ink-2" />
          <span className="sr-only">Rated </span>{book.rating.value.toFixed(1)}
          <span className="text-ink-3">({shortCount(book.rating.count)}<span className="sr-only"> ratings</span>)</span>
        </span>
      ),
    })
  }
  if (book.year) facts.push({ key: 'year', node: book.year })
  if (book.instant) facts.push({ key: 'free', node: 'Free classic, ready in seconds' })

  const inSeries = orderSeries((detail?.seriesBooks ?? []).filter((b) => b.id !== book.id))
  const seriesBooks = [...inSeries.numbered, ...inSeries.unnumbered]
  const seriesIds = new Set(seriesBooks.map((b) => b.id))
  const byAuthor = (detail?.moreByAuthor ?? []).filter((b) => b.id !== book.id && !seriesIds.has(b.id))
  const open = view.state === 'none' ? isWorkId(book.id) && !notOutYet(book, view) : !['pick', 'finding', 'downloading', 'preparing', 'help'].includes(view.state)

  return (
    <div className="mt-6">
      {facts.length > 0 && (
        <p className="type-body flex flex-wrap gap-x-5 gap-y-1 font-medium text-ink-2 tabular-nums">{facts.map((f) => <span key={f.key}>{f.node}</span>)}</p>
      )}
      {loading && <div aria-hidden="true" className="mt-5 space-y-3">{[1, 2, 3, 4].map((i) => <span key={i} className="skeleton block h-4 rounded-full last:w-3/5" />)}</div>}
      {failed && <p className="type-body mt-5 text-ink-2">The rest of this page didn't load. <button type="button" onClick={failed} className="min-h-11 font-semibold text-accent underline underline-offset-2">Try again</button></p>}
      {detail?.descriptionHtml && <Synopsis html={detail.descriptionHtml} />}
      {book.genres.length > 0 && (
        <ul aria-label="Genres" className="mt-5 flex flex-wrap gap-2">
          {book.genres.slice(0, 6).map((g) => <li key={g} className="type-meta rounded-full bg-sunken px-3 py-1.5 text-ink-2">{g}</li>)}
        </ul>
      )}
      <Rail id="series" title="More in this series" books={seriesBooks} seeAll={book.series?.id ? `/series/${encodeURIComponent(book.series.id)}` : undefined} />
      <Rail id="author" title={`More by ${book.authors[0]?.name ?? 'this author'}`} books={byAuthor} seeAll={book.authors[0]?.id ? `/author/${encodeURIComponent(book.authors[0].id)}` : undefined} />
      {open && (
        <div className="mt-8 border-t border-line pt-3">
          <Button variant="quiet" className="-ml-4" onClick={() => void run('changeFile', book)}>
            {view.state === 'none' ? 'Choose the copy yourself' : 'Choose a different file'}
          </Button>
        </div>
      )}
    </div>
  )
}

/** Five lines, then a real button. The button shows only when there is more to read. */
function Synopsis({ html }: { html: string }) {
  const [open, setOpen] = useState(false)
  const [long, setLong] = useState(false)
  const text = useRef<HTMLDivElement>(null)
  const clean = safeHtml(html)
  const measure = () => {
    const el = text.current
    if (el && !open) setLong(el.scrollHeight > el.clientHeight + 2)
  }
  useLayoutEffect(measure)
  useEffect(() => {
    window.addEventListener('resize', measure)
    return () => window.removeEventListener('resize', measure)
  })
  return (
    <section aria-label="Synopsis" className="mt-5">
      <div
        ref={text} id="synopsis"
        className={`type-synopsis prose-synopsis ${open ? '' : 'line-clamp-5'}`}
        dangerouslySetInnerHTML={{ __html: clean }}
      />
      {long && (
        <button type="button" aria-expanded={open} aria-controls="synopsis" onClick={() => setOpen(!open)} className="type-label min-h-11 text-accent hover:text-accent-press">
          {open ? 'Less' : 'More'}
        </button>
      )}
    </section>
  )
}
