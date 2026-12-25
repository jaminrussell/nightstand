import * as z from 'zod'
import type {
  ActivityEvent, ActivityJob, Book, BookDetail, Candidate, CandidateWarning, ChipLink, HomeHero, Job, JobAction,
  KoboStatus, LibraryBook, Reading, Ref, Shelf,
} from '@/domain/types'
import { jobKey, libraryKey } from '@/domain/overlay'
import * as s from './schemas'

/** API to UI types. This is the only file that knows backend field names. */

const JOB_ACTIONS = new Set<string>(['retry', 'pick', 'upload', 'use_anyway', 'cancel'])
const WARNINGS = new Set<string>(['box_set', 'graphic', 'sample', 'language', 'author_mismatch', 'tiny_file'])

export function toJob(api: s.ApiJobCore, workId: string | null): Job {
  return {
    id: api.id,
    workId,
    title: api.title ?? 'This book',
    state: api.state,
    origin: api.origin,
    progress: api.progress,
    bytesDone: api.bytes_done,
    bytesTotal: api.bytes_total,
    stateChangedAt: api.state_changed_at,
    progressAt: api.progress_at,
    statusText: api.status_text,
    reasonCode: api.reason_code,
    reason: api.reason,
    actions: api.actions.filter((a): a is JobAction => JOB_ACTIONS.has(a)),
    candidateCount: api.candidate_count,
    replacesItemId: api.replaces_item_id,
    libraryItemId: api.library_item_id,
    providers: api.providers,
    createdAt: api.created_at,
    updatedAt: api.updated_at,
  }
}

const READING_STATUS: Record<string, Reading['status']> = {
  ReadyToRead: 'unread', Reading: 'reading', Finished: 'finished',
}

export function toLibraryBook(api: s.ApiLibraryItem): LibraryBook {
  const r = api.reading
  return {
    id: api.id,
    workId: api.work_id,
    title: api.title,
    author: api.author,
    coverUrl: api.cover_url,
    seriesName: api.series_name,
    seriesPosition: api.series_position,
    format: api.format,
    sizeBytes: api.size_bytes,
    onKobo: api.on_kobo,
    koboStatus: api.kobo_status,
    warning: api.warning,
    readyAt: api.ready_at,
    deliveredAt: api.downloaded_by_kobo_at,
    confirmedAt: api.confirmed_at,
    reading: r && {
      status: READING_STATUS[r.status] ?? 'unread',
      percent: r.progress,
      minutesLeft: r.minutes_left,
      updatedAt: r.updated_at,
      restoreTo: r.restore_to,
    },
    addedAt: api.added_at,
  }
}

export function toBook(api: s.ApiWorkCard): Book {
  return {
    id: api.id,
    title: api.title,
    subtitle: api.subtitle,
    authors: api.authors,
    coverUrl: api.cover_url,
    year: api.year || null,
    releaseDate: api.release_date,
    series: api.series,
    genres: api.genres,
    kind: api.kind,
    rating: api.rating && api.rating.value > 0 && api.rating.count
      ? { value: api.rating.value, count: api.rating.count, source: api.rating.source }
      : null,
    instant: api.instant,
    library: api.library && toLibraryBook(api.library),
    job: api.job && toJob(api.job, api.id),
    why: api.reason,
  }
}

/** A library item can have no work, for example an uploaded file that nothing matched. */
export function libraryToBook(item: LibraryBook): Book {
  return {
    id: libraryKey(item),
    title: item.title,
    subtitle: null,
    authors: item.author ? [{ id: '', name: item.author }] : [],
    coverUrl: item.coverUrl,
    year: null,
    releaseDate: null,
    series: item.seriesName ? { id: null, name: item.seriesName, position: item.seriesPosition, total: null } : null,
    genres: [],
    kind: 'book',
    rating: null,
    instant: false,
    library: item,
    job: null,
    why: null,
  }
}

/** Every job can be shown as a book, even while an upload has no match yet. */
export function jobToBook(job: ActivityJob, library: LibraryBook | null): Book {
  const base = job.book ?? (library ? libraryToBook(library) : null)
  if (base) return { ...base, library: library ?? base.library, job }
  return {
    id: jobKey(job), title: job.title, subtitle: null, authors: [], coverUrl: null, year: null, releaseDate: null,
    series: null, genres: [], kind: 'book', rating: null, instant: false, library: null, job, why: null,
  }
}

export const parseWorkDetail = (body: unknown): BookDetail => {
  const api = s.workDetailSchema.parse(body)
  return {
    ...toBook(api),
    descriptionHtml: api.description_html,
    seriesBooks: api.series_books.map(toBook),
    moreByAuthor: api.more_by_author.map(toBook),
  }
}

export const toActivityJob = (api: s.ApiJob): ActivityJob => ({
  ...toJob(api, api.work?.id ?? null),
  title: api.title ?? api.work?.title ?? 'This book',
  book: api.work && toBook(api.work),
})
export const parseJob = (body: unknown): ActivityJob => toActivityJob(s.jobSchema.parse(body))
export const parseLibraryItem = (body: unknown): LibraryBook => toLibraryBook(s.libraryItemSchema.parse(body))

/** One broken shelf is left out. The others still show. */
export type Home = { shelves: Shelf[]; chips: ChipLink[]; hero: HomeHero | null }
export function parseHome(body: unknown): Home {
  const api = s.homeSchema.parse(body)
  const shelves = api.shelves.flatMap((shelf) => {
    const items = z.array(s.workCardSchema).safeParse(shelf.items)
    if (!items.success) {
      console.error(`Shelf "${shelf.key}" could not be read`, items.error)
      return []
    }
    return [{ key: shelf.key, title: shelf.title ?? shelf.key, books: items.data.map(toBook) }]
  })
  const chips = api.chips.map((c) => ({ key: c.key, title: c.title, kind: c.kind === 'mood' ? 'mood' : 'genre' }) as const)
  const top = s.heroSchema.safeParse(api.hero)
  const hero: HomeHero | null = top.success
    ? {
        kind: top.data.kind === 'spotlight' ? 'spotlight' : 'series',
        heading: top.data.title ?? 'Next in your series',
        book: toBook(top.data.work),
        blurb: top.data.blurb,
      }
    : null
  return { shelves, chips, hero }
}

export type BooksPage = { title: string | null; books: Book[]; nextCursor: string | null }
export const parseWorksPage = (body: unknown): BooksPage => {
  const api = s.worksPageSchema.parse(body)
  return { title: api.title, books: api.items.map(toBook), nextCursor: api.next_cursor }
}

export type TopRef = Ref & { count: number | null }
export type SearchPageData = {
  books: Book[]; authors: TopRef[]; series: TopRef[]
  correctedQuery: string | null; partial: boolean; nextCursor: string | null
}
export const parseSearch = (body: unknown): SearchPageData => {
  const api = s.searchSchema.parse(body)
  const top = (r: { id: string; name: string; book_count: number | null }) => ({ id: r.id, name: r.name, count: r.book_count })
  return {
    books: api.items.map(toBook),
    authors: api.authors.map(top),
    series: api.series.map(top),
    correctedQuery: api.corrected_query,
    partial: api.partial,
    nextCursor: api.next_cursor,
  }
}

export type AuthorDetail = {
  id: string; name: string; bio: string | null; photoUrl: string | null
  series: { series: Ref; books: Book[] }[]; standalone: Book[]; collections: Book[]
}
export const parseAuthor = (body: unknown): AuthorDetail => {
  const api = s.authorSchema.parse(body)
  return {
    id: api.id, name: api.name, bio: api.bio, photoUrl: api.photo_url,
    series: api.series.map((g) => ({ series: g.series, books: g.items.map(toBook) })),
    standalone: api.standalone.map(toBook),
    collections: api.collections.map(toBook),
  }
}

export type SeriesDetail = { id: string; name: string; description: string | null; books: Book[] }
export const parseSeries = (body: unknown): SeriesDetail => {
  const api = s.seriesSchema.parse(body)
  return { id: api.id, name: api.name, description: api.description, books: api.items.map(toBook) }
}

export type CandidateList = { items: Candidate[]; hidden: { title: string | null; reason: string | null }[] }
export const parseCandidates = (body: unknown): CandidateList => {
  const api = s.candidatesSchema.parse(body)
  return {
    items: api.items.map((c) => {
      const warnings = c.warnings.filter((w): w is CandidateWarning => WARNINGS.has(w))
      return {
        id: c.id, title: c.title, author: c.author, format: c.format, sizeBytes: c.size_bytes, language: c.language,
        source: c.source_label ?? c.provider ?? 'a book source', best: c.recommended && warnings.length === 0, warnings,
      }
    }),
    hidden: api.hidden,
  }
}

export type Activity = { now: string; active: ActivityJob[]; events: ActivityEvent[] }
export const parseActivity = (body: unknown): Activity => {
  const api = s.activitySchema.parse(body)
  return {
    now: api.now,
    active: api.active.map(toActivityJob),
    events: api.events.map((e) => ({
      at: e.at, jobId: e.job_id, title: e.title ?? 'A book', state: e.state, message: e.message ?? '',
    })),
  }
}

export type LibraryPage = { items: LibraryBook[]; nextCursor: string | null }
export const parseLibraryPage = (body: unknown): LibraryPage => {
  const api = s.libraryPageSchema.parse(body)
  return { items: api.items.map(toLibraryBook), nextCursor: api.next_cursor }
}

export const parseKobo = (body: unknown): KoboStatus => {
  const api = s.koboSchema.parse(body)
  return {
    now: api.now,
    confLine: api.conf_line,
    waitingCount: api.waiting_count ?? 0,
    devices: api.devices.map((d) => ({
      model: d.model, firmware: d.firmware, lastContactAt: d.last_contact_at,
      lastSyncAt: d.last_sync_at, lastSyncOk: d.last_sync_ok,
    })),
  }
}

export type Session = {
  user: { id: number; name: string; isAdmin: boolean } | null
  authMode: string
  people: Ref[]
  needsSetup: boolean
}
export const parseSession = (body: unknown): Session => {
  const api = s.sessionSchema.parse(body)
  return {
    user: api.user && { id: api.user.id, name: api.user.name, isAdmin: api.user.is_admin },
    authMode: api.auth_mode,
    people: api.people ?? [],
    // Only trust "no people" when the server really sent the list.
    needsSetup: api.needs_setup ?? (!api.user && api.auth_mode === 'pin' && api.people !== null && api.people.length === 0),
  }
}

export type SourceState = 'working' | 'trouble' | 'off'
export type SourceHealth = { name: string; label: string | null; state: SourceState; message: string | null; checkedAt: string | null }
export const parseSystem = (body: unknown): { sources: SourceHealth[] } => {
  const api = s.systemSchema.parse(body)
  return {
    sources: api.providers.map((p) => {
      const word = (p.status ?? '').toLowerCase()
      const off = p.enabled === false || p.configured === false || /^(disabled|off|not_configured|not_set_up|unconfigured)$/.test(word)
      const ok = p.ok ?? p.healthy ?? (word === '' ? true : /^(ok|up|healthy|working|online|enabled)$/.test(word))
      return {
        name: p.name, label: p.label, state: off ? 'off' : ok ? 'working' : 'trouble',
        message: p.message, checkedAt: p.checked_at ?? p.last_checked_at,
      }
    }),
  }
}
