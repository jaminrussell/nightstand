import { ChevronDown, Settings } from 'lucide-react'
import type { ReactNode } from 'react'
import { Link } from 'react-router'
import { jobToBook } from '@/api/adapters'
import { useActivity } from '@/api/queries'
import { useBook, useBooks, useLive } from '@/app/live'
import { BookCover, markCoverForTransition } from '@/components/BookCover'
import { bookHref, bookLabel } from '@/components/bookLink'
import { ButtonLink } from '@/components/Button'
import { EmptyState, LoadError } from '@/components/EmptyState'
import { PageHeader } from '@/components/Page'
import { PrimaryAction } from '@/components/PrimaryAction'
import { ProgressSteps } from '@/components/ProgressSteps'
import { Loading, RowsSkeleton } from '@/components/Skeleton'
import { StatusPill } from '@/components/StatusPill'
import { TechnicalDetails } from '@/components/TechnicalDetails'
import { atTime } from '@/domain/dates'
import { eventWords, pastRows } from '@/domain/history'
import { jobKey, newestByBook } from '@/domain/overlay'
import type { ActivityEvent, Book } from '@/domain/types'
import { serverNow } from '@/lib/clock'
import { authorNames } from '@/lib/format'

const NEEDS_YOU = ['help', 'pick']
const WORKING = ['finding', 'downloading', 'preparing']

export default function ActivityPage() {
  const activity = useActivity()
  const live = useLive()
  const jobs = activity.data ? [...newestByBook(activity.data.active).values()] : []
  const items = useBooks(jobs.map((j) => jobToBook(j, live.library?.get(jobKey(j)) ?? null)))
  const events = activity.data?.events ?? []

  const needs = items.filter((i) => NEEDS_YOU.includes(i.view.state))
  const coming = [
    ...items.filter((i) => WORKING.includes(i.view.state)),
    ...items.filter((i) => i.view.state === 'ready'),
  ]
  const open = new Set([...needs, ...coming].flatMap((i) => (i.book.job ? [i.book.job.id] : [])))
  const past = pastRows(events, open, serverNow())
  const eventsFor = (book: Book) => events.filter((e) => e.jobId === book.job?.id)

  return (
    <div className="mx-auto max-w-[860px]">
      <PageHeader title="Activity">
        <Link to="/settings" className="press type-label -mr-2 inline-flex min-h-11 items-center gap-2 rounded-control px-2 text-ink-2 hover:text-ink md:hidden">
          <Settings size={20} aria-hidden="true" />Settings
        </Link>
      </PageHeader>
      {!activity.data ? (
        activity.isError
          ? <LoadError title="Activity didn't load." error={activity.error} onRetry={() => void activity.refetch()} retrying={activity.isFetching} />
          : <><Loading label="Loading activity" /><RowsSkeleton count={4} /></>
      ) : needs.length + coming.length + past.length === 0 ? (
        <EmptyState title="All quiet." actions={<ButtonLink to="/">Find a book</ButtonLink>}>Books you send will show up here.</EmptyState>
      ) : (
        <>
          <Group title="Needs you" count={needs.length}>{needs.map(({ book }) => <OpenRow key={book.id} book={book} events={eventsFor(book)} />)}</Group>
          <Group title="On its way" count={coming.length}>{coming.map(({ book }) => <OpenRow key={book.id} book={book} events={eventsFor(book)} />)}</Group>
          <Group title="Earlier" count={past.length}>
            {past.map((row) => (
              <li key={row.jobId} className="border-b border-line last:border-0">
                <details className="group">
                  <summary className="type-body flex min-h-14 list-none items-center gap-3 py-2.5 [&::-webkit-details-marker]:hidden">
                    <span className="min-w-0 flex-1 text-ink-2">{row.sentence[0]}<b className="font-semibold text-ink">{row.title}</b>{row.sentence[1]}</span>
                    <ChevronDown size={18} aria-hidden="true" className="shrink-0 text-ink-3 transition-transform group-open:rotate-180" />
                  </summary>
                  <Timeline events={row.events} />
                </details>
              </li>
            ))}
          </Group>
        </>
      )}
    </div>
  )
}

function Group({ title, count, children }: { title: string; count: number; children: ReactNode }) {
  if (count === 0) return null
  const id = title.toLowerCase().replace(/ /g, '-')
  return (
    <section aria-labelledby={id} className="mt-4 mb-9">
      <h2 id={id} className="type-section">{title}</h2>
      <ul>{children}</ul>
    </section>
  )
}

function OpenRow({ book: cached, events }: { book: Book; events: ActivityEvent[] }) {
  const { book, view } = useBook(cached)
  const { job } = book
  const href = bookHref(book)
  const author = authorNames(book.authors)
  const cover = <BookCover title={book.title} author={author} url={book.coverUrl} sizes="72px" view={view} className="w-18" />
  return (
    <li className="border-b border-line py-5 last:border-0">
      <div className="grid grid-cols-[4.5rem_minmax(0,1fr)] gap-x-4 md:grid-cols-[4.5rem_minmax(0,1fr)_17rem] md:gap-x-6">
        {href ? <Link to={href} state={{ book }} viewTransition tabIndex={-1} aria-hidden="true" onClick={(e) => markCoverForTransition(e.currentTarget)}>{cover}</Link> : cover}
        <div className="min-w-0">
          <h3 className="type-book">
            {href ? <Link to={href} state={{ book }} aria-label={bookLabel(book, view)} className="relative inline-block after:absolute after:-inset-x-2 after:-inset-y-3.5 hover:text-accent">{book.title}</Link> : book.title}
          </h3>
          {author && <p className="type-meta mt-0.5 text-ink-2">{author}</p>}
          <StatusPill view={view} className="mt-2" />
        </div>
        <div className="col-span-2 mt-4 text-center md:col-span-1 md:mt-0"><PrimaryAction book={book} view={view} /></div>
      </div>
      <ProgressSteps view={view} />
      <details className="group/time mt-1.5">
        <summary className="type-meta flex min-h-11 list-none items-center gap-1.5 text-ink-2 hover:text-ink [&::-webkit-details-marker]:hidden">
          <ChevronDown size={16} aria-hidden="true" className="transition-transform group-open/time:rotate-180" />What happened
        </summary>
        <Timeline events={events} />
        {job && (
          <TechnicalDetails
            facts={[
              ['State', job.state], ['Code', job.reasonCode], ['Reason', job.reason], ['Status', job.statusText],
              ...job.providers.map((p): [string, string] => [p.name, p.message ? `${p.result}: ${p.message}` : p.result]),
              ['Time', job.stateChangedAt], ['ID', job.id], ['Book', book.title],
            ]}
          />
        )}
      </details>
    </li>
  )
}

function Timeline({ events }: { events: ActivityEvent[] }) {
  const now = serverNow()
  if (events.length === 0) return <p className="type-meta pb-3 text-ink-3">Nothing to show yet.</p>
  const sorted = [...events].sort((a, b) => a.at.localeCompare(b.at))
  return (
    <ol className="mb-3 ml-1.5 border-l border-line">
      {sorted.map((e, i) => (
        <li key={`${e.at}${i}`} className="type-meta relative flex flex-wrap justify-between gap-x-4 py-1.5 pl-4">
          <span aria-hidden="true" className="absolute top-3 -left-[3.5px] size-1.5 rounded-full bg-control" />
          <span className="text-ink">{eventWords(e)}</span>
          <time dateTime={e.at} className="text-ink-3">{atTime(e.at, now)}</time>
        </li>
      ))}
    </ol>
  )
}
