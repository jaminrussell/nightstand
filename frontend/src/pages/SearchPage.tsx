import { ChevronRight, Clock, Library, Search, UserRound, X } from 'lucide-react'
import { useCallback, useEffect, useRef, useState, type ReactNode } from 'react'
import { Link, useLocation, useNavigationType, useSearchParams } from 'react-router'
import type { TopRef } from '@/api/adapters'
import { useHome, useSearch, type SearchType } from '@/api/queries'
import { useBooks } from '@/app/live'
import { SEARCH_FIELD_ID } from '@/app/nav'
import { useDrawer } from '@/app/useDrawer'
import { BookRow } from '@/components/BookRow'
import { Button } from '@/components/Button'
import { ChipLink, ChipRow, ChipToggle } from '@/components/Chip'
import { EmptyState, LoadError } from '@/components/EmptyState'
import { PageHeader } from '@/components/Page'
import { ShowMore } from '@/components/ShowMore'
import { Loading, RowsSkeleton } from '@/components/Skeleton'
import { plural } from '@/domain/dates'
import { chipsFrom } from '@/domain/discover'
import { arrangeSearch } from '@/domain/search'
import { forgetSearch, forgetSearches, rememberSearch, useRecentSearches } from '@/lib/recent'

const TYPES: { type: SearchType; label: string }[] = [
  { type: 'all', label: 'All' }, { type: 'title', label: 'Title' }, { type: 'author', label: 'Author' }, { type: 'series', label: 'Series' },
]
const DEBOUNCE = 250
const MIN_LENGTH = 2

export default function SearchPage() {
  const [params, setParams] = useSearchParams()
  const q = (params.get('q') ?? '').trim()
  const type = TYPES.find((t) => t.type === params.get('type'))?.type ?? 'all'
  const exact = params.get('exact') === '1'
  const [text, setText] = useState(q)
  const field = useRef<HTMLInputElement>(null)
  const lastSent = useRef(q)

  // A tab tap focuses the field. Back does not, or the keyboard would cover her results.
  const location = useLocation()
  const pushed = useNavigationType() === 'PUSH'
  const wantsFocus = useRef(pushed && location.state?.focus === true)
  useEffect(() => {
    if (wantsFocus.current) field.current?.focus()
  }, [])

  const commit = useCallback(
    (next: string, options: { exact?: boolean; type?: SearchType } = {}) => {
      const value = next.trim()
      lastSent.current = value
      setParams(
        (old) => {
          const p = new URLSearchParams(old)
          if (value) p.set('q', value)
          else p.delete('q')
          if (options.exact) p.set('exact', '1')
          else p.delete('exact')
          if (options.type) options.type === 'all' ? p.delete('type') : p.set('type', options.type)
          return p
        },
        { replace: true, preventScrollReset: true },
      )
    },
    [setParams],
  )

  useEffect(() => {
    if (text.trim() === lastSent.current) return
    const id = setTimeout(() => commit(text), DEBOUNCE)
    return () => clearTimeout(id)
  }, [text, commit])
  useEffect(() => {
    if (q !== lastSent.current) {
      lastSent.current = q
      setText(q)
    }
  }, [q])

  const searchFor = (value: string, options = {}) => {
    setText(value)
    commit(value, options)
    rememberSearch(value)
  }

  return (
    <div className="mx-auto max-w-[860px]">
      <PageHeader title="Search" />
      <div className="sticky top-0 z-20 -mx-5 bg-paper px-5 pt-1 pb-2 md:-mx-3 md:px-3">
        <form
          role="search"
          onSubmit={(e) => {
            e.preventDefault()
            searchFor(text, { exact })
            field.current?.blur()
          }}
          className="relative"
        >
          <Search size={20} aria-hidden="true" className="pointer-events-none absolute top-1/2 left-3.5 -translate-y-1/2 text-ink-3" />
          <input
            ref={field} id={SEARCH_FIELD_ID} type="search" enterKeyHint="search" value={text} onChange={(e) => setText(e.target.value)}
            aria-label="Search by title, author, series or ISBN" placeholder="Title, author, series or ISBN"
            autoCapitalize="none" autoComplete="off" autoCorrect="off" spellCheck={false}
            className="h-13 w-full rounded-control border border-control bg-card pr-12 pl-11 text-base text-ink placeholder:text-ink-3 focus-visible:outline-offset-0"
          />
          {text && (
            <button
              type="button" aria-label="Clear search"
              onClick={() => { setText(''); commit(''); field.current?.focus() }}
              className="press absolute top-1 right-1 flex size-11 items-center justify-center rounded-lg text-ink-2 hover:text-ink"
            >
              <X size={20} aria-hidden="true" />
            </button>
          )}
        </form>
      </div>
      {q.length >= MIN_LENGTH ? (
        <>
          <ChipRow label="Search in">
            {TYPES.map((t) => <ChipToggle key={t.type} selected={t.type === type} onSelect={() => commit(text, { type: t.type, exact })}>{t.label}</ChipToggle>)}
          </ChipRow>
          <Results q={q} type={type} exact={exact} onSearch={searchFor} />
        </>
      ) : (
        <BeforeTyping onSearch={searchFor} />
      )}
    </div>
  )
}

function Results({ q, type, exact, onSearch }: { q: string; type: SearchType; exact: boolean; onSearch: (q: string, options?: { exact?: boolean }) => void }) {
  const search = useSearch(q, type, exact)
  const drawer = useDrawer()
  const { fetchNextPage } = search
  const more = useCallback(() => void fetchNextPage(), [fetchNextPage])
  const pages = search.data?.pages ?? []
  const first = pages[0]
  const unique = new Map(pages.flatMap((p) => p.books).map((b) => [b.id, b]))
  const found = arrangeSearch({ authors: first?.authors ?? [], series: first?.series ?? [], books: [...unique.values()] }, type, first?.correctedQuery ?? q)
  const items = useBooks(found.books)
  const remember = () => rememberSearch(q)
  const old = search.isPlaceholderData

  if (search.isPending) return <><Loading label="Searching" /><RowsSkeleton /></>
  // An old answer on screen must not hide the failure of the new one.
  if (search.isError && (old || !first)) {
    return <LoadError title="Search isn't responding." error={search.error} onRetry={() => void search.refetch()} retrying={search.isFetching} />
  }
  if (!first) return null
  const empty = items.length === 0 && found.authors.length === 0 && found.series.length === 0
  if (empty && (first.partial || old) && search.isFetching) return <><Loading label="Searching" /><RowsSkeleton /></>

  return (
    <div aria-busy={old} className={old ? 'opacity-60' : ''}>
      <p role="status" className="sr-only">{old ? 'Searching' : empty ? 'No books found' : plural(items.length, 'book')}</p>
      {first.correctedQuery && first.correctedQuery.toLowerCase() !== q.toLowerCase() && !old && (
        <p className="type-body mt-2 text-ink-2">
          Showing results for <b className="font-semibold text-ink">{first.correctedQuery}</b>.{' '}
          <button type="button" className="min-h-11 text-left font-semibold text-accent underline underline-offset-2" onClick={() => onSearch(q, { exact: true })}>
            Search for “{q}” instead
          </button>
        </p>
      )}
      {empty ? (
        <EmptyState
          title={`No books match “${q}”.`}
          actions={<Button variant="outline" onClick={() => drawer.open('upload')}>Upload EPUB</Button>}
        >
          Try just the author's last name, or upload the file if you have it.
        </EmptyState>
      ) : (
        <>
          <ul aria-label="Results" className="mt-1">
            {found.authors.map((a) => <TopRow key={`a${a.id}`} to={`/author/${encodeURIComponent(a.id)}`} item={a} kind="author" icon={<UserRound size={22} aria-hidden="true" />} onOpen={remember} />)}
            {found.series.map((s) => <TopRow key={`s${s.id}`} to={`/series/${encodeURIComponent(s.id)}`} item={s} kind="series" icon={<Library size={22} aria-hidden="true" />} onOpen={remember} />)}
            {items.map(({ book, view }) => <BookRow key={book.id} book={book} view={view} onAct={remember} />)}
          </ul>
          {search.hasNextPage && !old && <ShowMore onMore={more} loading={search.isFetchingNextPage} failed={search.isFetchNextPageError} />}
        </>
      )}
    </div>
  )
}

function TopRow({ to, item, kind, icon, onOpen }: { to: string; item: TopRef; kind: string; icon: ReactNode; onOpen: () => void }) {
  return (
    <li className="border-b border-line">
      <Link to={to} onClick={onOpen} className="press flex min-h-18 items-center gap-3.5 py-2 hover:text-accent">
        <span className="flex size-11 w-15 shrink-0 items-center justify-center rounded-control bg-sunken text-ink-2">{icon}</span>
        <span className="min-w-0 flex-1">
          <span className="type-book block">{item.name}</span>
          <span className="type-meta block text-ink-2">{kind === 'author' ? 'Author' : 'Series'}{item.count ? `, ${plural(item.count, 'book')}` : ''}</span>
        </span>
        <ChevronRight size={20} aria-hidden="true" className="text-ink-3" />
      </Link>
    </li>
  )
}

function BeforeTyping({ onSearch }: { onSearch: (q: string) => void }) {
  const recent = useRecentSearches()
  const home = useHome().data
  const chips = home ? chipsFrom(home) : []
  return (
    <>
      {recent.length > 0 && (
        <section aria-labelledby="recent" className="mt-4">
          <div className="flex items-center justify-between">
            <h2 id="recent" className="type-section">Recent searches</h2>
            <Button variant="quiet" className="-mr-4" onClick={forgetSearches}>Clear all</Button>
          </div>
          <ul>
            {recent.map((r) => (
              <li key={r} className="flex items-center border-b border-line last:border-0">
                <button type="button" onClick={() => onSearch(r)} className="press type-body flex min-h-12 min-w-0 flex-1 items-center gap-3 text-left hover:text-accent">
                  <Clock size={18} aria-hidden="true" className="shrink-0 text-ink-3" />
                  <span className="truncate">{r}</span>
                </button>
                <button type="button" aria-label={`Remove ${r}`} onClick={() => forgetSearch(r)} className="press -mr-3 flex size-11 items-center justify-center rounded-full text-ink-3 hover:text-ink">
                  <X size={18} aria-hidden="true" />
                </button>
              </li>
            ))}
          </ul>
        </section>
      )}
      {chips.length > 0 && (
        <section aria-labelledby="browse" className="mt-6">
          <h2 id="browse" className="type-section mb-3">Browse</h2>
          <div className="flex flex-wrap gap-2">
            {chips.map((c) => <ChipLink key={c.key} to={`/browse/${encodeURIComponent(c.key)}`}>{c.title}</ChipLink>)}
          </div>
        </section>
      )}
    </>
  )
}
