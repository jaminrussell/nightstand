import { useQueryClient } from '@tanstack/react-query'
import { Link } from 'react-router'
import type { Home } from '@/api/adapters'
import { dismissWork } from '@/api/mutations'
import { useHome, useLibrary, useWork } from '@/api/queries'
import { useBook, useLive } from '@/app/live'
import { useBadges } from '@/app/nav'
import { BookCover, markCoverForTransition } from '@/components/BookCover'
import { bookHref } from '@/components/bookLink'
import { Button, ButtonLink } from '@/components/Button'
import { ChipLink, ChipRow } from '@/components/Chip'
import { LoadError } from '@/components/EmptyState'
import { HelpBanner } from '@/components/HelpBanner'
import { PageHeader } from '@/components/Page'
import { PrimaryAction } from '@/components/PrimaryAction'
import { Rail } from '@/components/Rail'
import { Loading, RailSkeleton } from '@/components/Skeleton'
import { StatusText } from '@/components/StatusPill'
import { bookState } from '@/domain/bookState'
import { isUnreleased } from '@/domain/dates'
import { arrangeRails, chipsFrom, nearlyDone, serverSuggestion, suggestionAfter, type Suggestion } from '@/domain/discover'
import { seriesPhrase } from '@/domain/nextInSeries'
import { overlay } from '@/domain/overlay'
import type { Book } from '@/domain/types'
import { serverNow } from '@/lib/clock'
import { authorNames, firstSentences } from '@/lib/format'
import { hideSuggestion, useNotNow } from '@/lib/notNow'
import { isNetworkError } from '@/api/client'

export function DiscoverPage() {
  const home = useHome()
  const badges = useBadges()

  if (!home.data) {
    return (
      <>
        <PageHeader title="Discover" />
        <HelpBanner badge={badges['/activity']} />
        {home.isError ? (
          <LoadError
            title="Discover isn't loading right now." error={isNetworkError(home.error) ? home.error : undefined}
            onRetry={() => void home.refetch()} retrying={home.isFetching}
          >
            <ButtonLink to="/shelf" variant="outline">Go to My Kobo</ButtonLink>
          </LoadError>
        ) : (
          <>
            <Loading label="Loading Discover" />
            <span className="skeleton block h-60 rounded-card lg:h-80" aria-hidden="true" />
            <RailSkeleton /><RailSkeleton />
          </>
        )}
      </>
    )
  }
  const rails = arrangeRails(home.data.shelves)
  const chips = chipsFrom(home.data)
  return (
    <>
      <PageHeader title="Discover" />
      <HelpBanner badge={badges['/activity']} />
      <Hero home={home.data} />
      {chips.length > 0 && (
        <div className="mt-5">
          <ChipRow label="Genres and moods">
            {chips.map((c) => <ChipLink key={c.key} to={`/browse/${encodeURIComponent(c.key)}`}>{c.title}</ChipLink>)}
          </ChipRow>
        </div>
      )}
      {rails.map((rail, i) => (
        <Rail key={rail.key} id={rail.key} title={rail.title} note={rail.note} books={rail.books} seeAll={`/browse/${encodeURIComponent(rail.key)}`} priority={i === 0} />
      ))}
      {rails.length === 0 && (
        <LoadError title="Discover isn't loading right now." onRetry={() => void home.refetch()} retrying={home.isFetching}>
          <ButtonLink to="/search" variant="outline">Search for a book</ButtonLink>
        </LoadError>
      )}
    </>
  )
}

/** One card. No carousel. Her own series comes first, then one book worth a look. */
function Hero({ home }: { home: Home }) {
  const { shelves, hero } = home
  const live = useLive()
  const library = useLibrary().data
  const hidden = useNotNow()
  const now = serverNow()

  const stateOf = (b: Book) => bookState(overlay(b, live), { ...live, now }).state
  // A book that is on its way stays in the card, so that she sees her tap work.
  const allowed = (b: Book) =>
    (hidden[b.id] ?? 0) < Date.now() && !isUnreleased(b, now) &&
    ['none', 'finding', 'downloading', 'preparing', 'pick', 'help'].includes(stateOf(b))

  const fromServer: Suggestion | null =
    hero?.kind === 'series' && allowed(hero.book) ? hero : serverSuggestion(shelves, library ?? [], allowed)
  const current = fromServer ? null : nearlyDone(library ?? [])
  const work = useWork(current?.workId ?? '', current !== null)
  const suggestion =
    fromServer ??
    (work.data && current ? suggestionAfter(work.data, work.data.seriesBooks, (b) => stateOf(b) !== 'none', allowed, now) : null)
  if (suggestion) return <SeriesHero suggestion={suggestion} />

  const spotlight = hero?.kind === 'spotlight' ? hero : null
  const trending = [...(shelves.find((s) => s.key === 'trending')?.books ?? []), ...shelves.flatMap((s) => s.books.slice(0, 1))]
  const book = spotlight?.book ?? trending.find((b) => stateOf(b) === 'none') ?? trending[0]
  return book ? <Spotlight book={book} blurb={spotlight?.blurb ?? null} /> : null
}

const heroCard = 'grid grid-cols-[auto_1fr] gap-x-4 rounded-card border border-line bg-card p-4 lg:gap-x-9 lg:p-8'
const heroCover = 'w-27 lg:w-46'
const heroSizes = '(min-width: 1100px) 184px, 108px'

function SeriesHero({ suggestion }: { suggestion: Suggestion }) {
  const { book, view } = useBook(suggestion.book)
  return (
    <section aria-labelledby="hero-title" className={heroCard}>
      <HeroCover book={book} view={view} />
      <div className="min-w-0 lg:self-center">
        <p className="type-meta font-semibold text-accent">{suggestion.heading}</p>
        <HeroTitle book={book} />
        <p className="type-body mt-1.5 text-ink-2">{seriesPhrase(book.series) ?? authorNames(book.authors)}</p>
        {book.why && <p className="type-meta mt-1 text-ink-3">{book.why}</p>}
        <div className="mt-6 hidden lg:block"><HeroButtons book={book} view={view} /></div>
      </div>
      <div className="col-span-2 mt-4 lg:hidden"><HeroButtons book={book} view={view} /></div>
    </section>
  )
}
function HeroButtons({ book, view }: ReturnType<typeof useBook<Book>>) {
  const client = useQueryClient()
  const notNow = () => {
    hideSuggestion(book.id)
    void dismissWork(client, book.id).catch(() => {}) // the phone already remembers it
  }
  return (
    <div className="flex flex-wrap items-center gap-2 *:grow lg:*:grow-0">
      <PrimaryAction book={book} view={view} compact />
      {view.state === 'none' && <Button variant="quiet" onClick={notNow}>Not now</Button>}
    </div>
  )
}

function Spotlight({ book: cached, blurb }: { book: Book; blurb: string | null }) {
  const { book, view } = useBook(cached)
  const work = useWork(book.id, blurb === null)
  const synopsis = blurb ?? firstSentences(work.data?.descriptionHtml ?? null, 2)
  return (
    <section aria-labelledby="hero-title" className={heroCard}>
      <HeroCover book={book} view={view} />
      <div className="flex min-w-0 flex-col lg:self-center">
        <HeroTitle book={book} />
        <p className="type-body mt-1 text-ink-2">{authorNames(book.authors)}</p>
        <StatusText view={view} />
        {/* The space is reserved, so the text cannot push the page down when it arrives. */}
        <p className="type-synopsis mt-4 hidden min-h-[5.5rem] text-ink-2 lg:line-clamp-3">{synopsis}</p>
        <ButtonLink to={bookHref(book)!} state={{ book }} viewTransition variant="outline" className="mt-auto self-start lg:mt-6">See the book</ButtonLink>
      </div>
      <p className="col-span-2 mt-4 line-clamp-3 min-h-[4.6875rem] font-display text-[1.0625rem] leading-[1.5625rem] text-ink-2 lg:hidden">{synopsis}</p>
    </section>
  )
}

function HeroCover({ book, view }: ReturnType<typeof useBook<Book>>) {
  return (
    <Link
      to={bookHref(book)!} state={{ book }} viewTransition tabIndex={-1} aria-hidden="true"
      onClick={(e) => markCoverForTransition(e.currentTarget)}
    >
      <BookCover title={book.title} author={authorNames(book.authors)} url={book.coverUrl} sizes={heroSizes} view={view} ribbon="detail" priority className={heroCover} />
    </Link>
  )
}
const HeroTitle = ({ book }: { book: Book }) => (
  <h2 id="hero-title" className="type-title mt-1 line-clamp-3 lg:text-[2.25rem] lg:leading-[2.5rem]">
    <Link to={bookHref(book)!} state={{ book }} viewTransition className="relative after:absolute after:-inset-x-2 after:-inset-y-2.5 hover:text-accent">{book.title}</Link>
  </h2>
)
