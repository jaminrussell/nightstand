/** UI types. `api/adapters.ts` builds them from API data. Nothing else knows a backend field name. */

export type Ref = { id: string; name: string }

export type SeriesRef = {
  id: string | null
  name: string
  /** A string such as "1.5". Null means unknown. Never invent one. */
  position: string | null
  total: number | null
}

export type JobAction = 'retry' | 'pick' | 'upload' | 'use_anyway' | 'cancel'

export type ProviderResult = { name: string; result: string; message: string | null }

export type Job = {
  id: string
  workId: string | null
  title: string
  /** Raw backend state. Only `bookState` reads it. */
  state: string
  origin: string
  progress: number | null
  bytesDone: number | null
  bytesTotal: number | null
  stateChangedAt: string | null
  progressAt: string | null
  statusText: string | null
  reasonCode: string | null
  reason: string | null
  actions: JobAction[]
  candidateCount: number | null
  replacesItemId: number | null
  libraryItemId: number | null
  providers: ProviderResult[]
  createdAt: string | null
  updatedAt: string | null
}

export type ActivityJob = Job & { book: Book | null }

export type Reading = {
  status: 'unread' | 'reading' | 'finished'
  /** 0 to 100, as last reported by the Kobo. */
  percent: number | null
  minutesLeft: number | null
  updatedAt: string | null
  restoreTo: number | null
}

export type LibraryBook = {
  id: number
  workId: string | null
  title: string
  author: string
  coverUrl: string | null
  seriesName: string | null
  seriesPosition: string | null
  format: string | null
  sizeBytes: number | null
  onKobo: boolean
  koboStatus: string
  warning: string | null
  readyAt: string | null
  deliveredAt: string | null
  confirmedAt: string | null
  reading: Reading | null
  addedAt: string | null
}

export type BookKind = 'book' | 'collection' | 'graphic' | 'companion'

export type Book = {
  id: string
  title: string
  subtitle: string | null
  authors: Ref[]
  coverUrl: string | null
  year: number | null
  releaseDate: string | null
  series: SeriesRef | null
  genres: string[]
  kind: BookKind
  rating: { value: number; count: number; source: string | null } | null
  instant: boolean
  library: LibraryBook | null
  job: Job | null
  /** Why the server suggests it: "Next after Fourth Wing". */
  why: string | null
}

export type BookDetail = Book & {
  descriptionHtml: string | null
  seriesBooks: Book[]
  moreByAuthor: Book[]
}

export type Shelf = { key: string; title: string; books: Book[] }
/** The one card at the top of Discover, as the server chose it. */
export type HomeHero = { kind: 'series' | 'spotlight'; heading: string; book: Book; blurb: string | null }
export type ChipLink = { key: string; title: string; kind: 'genre' | 'mood' }

export type CandidateWarning = 'box_set' | 'graphic' | 'sample' | 'language' | 'author_mismatch' | 'tiny_file'

export type Candidate = {
  id: number
  title: string
  author: string | null
  format: string
  sizeBytes: number | null
  language: string | null
  source: string
  best: boolean
  warnings: CandidateWarning[]
}

export type KoboDevice = {
  model: string | null
  firmware: string | null
  lastContactAt: string | null
  lastSyncAt: string | null
  lastSyncOk: boolean | null
}

export type KoboStatus = { confLine: string; waitingCount: number; devices: KoboDevice[]; now: string | null }

export type ActivityEvent = { at: string; jobId: string | null; title: string; state: string; message: string }
