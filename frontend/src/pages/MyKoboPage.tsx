import { ChevronRight, FileUp, RefreshCw } from 'lucide-react'
import { useState } from 'react'
import { Link, useSearchParams } from 'react-router'
import { useKobo, useLibrary } from '@/api/queries'
import { DEFAULT_KOBO_MODEL } from '@/app/config'
import { latestDevice } from '@/app/live'
import { useBadges, useMyBooks } from '@/app/nav'
import { SETUP_STARTED } from '@/app/Sidebar'
import { useDrawer } from '@/app/useDrawer'
import { BookCard } from '@/components/BookCard'
import { BookGrid, GRID_SIZES } from '@/components/BookGrid'
import { BookMenu } from '@/components/BookMenu'
import { Button, ButtonLink } from '@/components/Button'
import { ChipRow, ChipToggle } from '@/components/Chip'
import { EmptyState, LoadError } from '@/components/EmptyState'
import { HelpBanner } from '@/components/HelpBanner'
import { PageHeader } from '@/components/Page'
import { RestoreProgress } from '@/components/RestoreProgress'
import { GridSkeleton, Loading } from '@/components/Skeleton'
import { matchesFilter, type BookView, type ShelfFilter } from '@/domain/bookState'
import { plural } from '@/domain/dates'
import { deviceLine } from '@/domain/device'
import { sortShelf, SORTS, type SortKey } from '@/domain/shelf'
import type { Book } from '@/domain/types'
import { serverNow } from '@/lib/clock'
import { readStored, writeStored } from '@/lib/storage'

const FILTERS: { key: ShelfFilter; label: string; empty: string }[] = [
  { key: 'all', label: 'All', empty: '' },
  { key: 'ready', label: 'Ready to sync', empty: 'Nothing ready to sync.' },
  { key: 'on-kobo', label: 'On Kobo', empty: 'Nothing on your Kobo yet.' },
  { key: 'reading', label: 'Currently reading', empty: 'Nothing in progress right now.' },
  { key: 'finished', label: 'Finished', empty: 'No finished books yet.' },
]
const SORT_KEY = 'nightstand-shelf-sort'
type Item = { book: Book; view: BookView }

export default function MyKoboPage() {
  const [params, setParams] = useSearchParams()
  const drawer = useDrawer()
  const library = useLibrary()
  const badges = useBadges()
  const [sort, setSort] = useState<SortKey>(() => readStored<SortKey>(SORT_KEY, 'added'))
  const mine = useMyBooks()

  const filter = FILTERS.find((f) => f.key === params.get('show')) ?? FILTERS[0]!
  const setFilter = (key: ShelfFilter) =>
    setParams((old) => {
      const p = new URLSearchParams(old)
      if (key === 'all') p.delete('show')
      else p.set('show', key)
      return p
    }, { replace: true, preventScrollReset: true })

  // The shelf holds books that we have a file for. The rest is on its way, in Activity.
  const shelf = sortShelf(mine.filter((b) => b.book.library || b.view.state === 'ready'), sort)
  const onTheWay = mine.filter((b) => ['finding', 'downloading', 'preparing'].includes(b.view.state)).length
  const count = (key: ShelfFilter) => shelf.filter((b) => matchesFilter(b.view.state, key)).length
  const shown = shelf.filter((b) => matchesFilter(b.view.state, filter.key))
  const apart = filter.key === 'all' ? shown.filter((b) => b.view.state === 'library') : []
  const main = apart.length ? shown.filter((b) => b.view.state !== 'library') : shown
  const ready = count('ready')

  return (
    <>
      <PageHeader title="My Kobo" className="pb-1">
        <Button variant="outline" icon={<FileUp size={17} aria-hidden="true" />} onClick={() => drawer.open('upload')}>Upload EPUB</Button>
      </PageHeader>
      <DeviceHeader />
      <div className="mt-4 space-y-3">
        <HelpBanner badge={badges['/activity']} />
        {ready > 0 && (
          <section aria-label="Ready to sync" className="flex flex-wrap items-center gap-x-6 gap-y-3 rounded-card bg-ready-tint p-4 text-ready lg:px-6">
            <div className="min-w-0 flex-1 basis-52">
              <p className="type-section">{ready === 1 ? '1 book is ready' : `${ready} books are ready`}</p>
              <p className="type-meta mt-0.5">Tap Sync on your Kobo</p>
            </div>
            <button type="button" onClick={() => drawer.open('sync')} className="press type-label inline-flex min-h-11 items-center gap-2 rounded-control border border-current px-4">
              <RefreshCw size={16} strokeWidth={2.5} aria-hidden="true" />How to sync
            </button>
          </section>
        )}
        {onTheWay > 0 && (
          <Link to="/activity" className="type-label flex min-h-11 items-center gap-1 text-accent hover:text-accent-press">
            {plural(onTheWay, 'more book')} on the way<ChevronRight size={18} aria-hidden="true" />
          </Link>
        )}
      </div>

      {library.isPending && shelf.length === 0 ? (
        <div className="mt-6"><Loading label="Loading your books" /><BookGrid label="Books"><GridSkeleton count={9} /></BookGrid></div>
      ) : library.isError && !library.data ? (
        <LoadError title="Your books didn't load." error={library.error} onRetry={() => void library.refetch()} retrying={library.isFetching} />
      ) : shelf.length === 0 ? (
        <EmptyState title="No books here yet." actions={<ButtonLink to="/">Go to Discover</ButtonLink>}>Find one you'd like to read.</EmptyState>
      ) : (
        <>
          <div className="mt-4 items-center justify-between gap-6 md:flex">
            <div className="min-w-0">
              <ChipRow label="Show">
                {FILTERS.map((f) => (
                  <ChipToggle key={f.key} selected={f.key === filter.key} onSelect={() => setFilter(f.key)}>
                    {f.label}<span className="ml-1.5 font-medium tabular-nums">{count(f.key)}</span>
                  </ChipToggle>
                ))}
              </ChipRow>
            </div>
            <label className="type-meta mt-1 flex shrink-0 items-center gap-2 text-ink-2 md:mt-0">
              Sort by
              <select
                value={sort}
                onChange={(e) => {
                  setSort(e.target.value as SortKey)
                  writeStored(SORT_KEY, e.target.value)
                }}
                className="min-h-11 rounded-control bg-transparent pr-1 text-base font-semibold text-ink"
              >
                {SORTS.map((s) => <option key={s.key} value={s.key}>{s.label}</option>)}
              </select>
            </label>
          </div>
          {shown.length === 0 && <EmptyState title={filter.empty} actions={<Button variant="outline" onClick={() => setFilter('all')}>Show all</Button>} />}
          {main.length > 0 && <Shelf label={filter.label} items={main} />}
          {apart.length > 0 && (
            <section aria-labelledby="apart" className="mt-10">
              <h2 id="apart" className="type-section mb-1">In your library, not on your Kobo</h2>
              <Shelf label="In your library" items={apart} />
            </section>
          )}
        </>
      )}
    </>
  )
}

function Shelf({ label, items }: { label: string; items: Item[] }) {
  return (
    <div className="mt-3">
      <BookGrid label={label}>
        {items.map(({ book, view }, i) => (
          <li key={book.id} className="flex flex-col">
            <BookCard book={book} view={view} sizes={GRID_SIZES} priority={i < 6} />
            <RestoreProgress book={book} />
            <div className="-ml-3"><BookMenu book={book} view={view} /></div>
          </li>
        ))}
      </BookGrid>
    </div>
  )
}

/** What we truly know: when the Kobo last called us. Never "connected". */
function DeviceHeader() {
  const kobo = useKobo()
  if (!kobo.data) {
    return <p className="type-meta min-h-9 text-ink-2">{kobo.isError ? "We can't check your Kobo's last sync right now." : ''}</p>
  }
  const device = latestDevice(kobo.data.devices)
  const line = deviceLine(device, readStored(SETUP_STARTED, false), serverNow())
  if (line.kind === 'none') {
    return (
      <div className="mt-1 flex flex-wrap items-center justify-between gap-3 rounded-card border border-line bg-card p-4">
        <p className="type-body min-w-0 flex-1 basis-52 text-ink-2">Set it up once with a computer. Books you send now will wait for you.</p>
        <ButtonLink to="/settings/kobo">Set up your Kobo</ButtonLink>
      </div>
    )
  }
  return (
    <div className="type-meta">
      <p className="font-semibold text-ink">{device?.model ?? DEFAULT_KOBO_MODEL}</p>
      <p className="text-ink-2">
        {line.text}{' '}
        {line.kind === 'waiting' && <Link to="/settings/kobo?step=3" className="inline-flex min-h-6 items-center font-semibold text-accent underline underline-offset-2">Setup steps</Link>}
      </p>
    </div>
  )
}
