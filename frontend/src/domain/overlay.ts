import { isOpenJob } from './bookState'
import type { Book, Job, LibraryBook } from './types'

/** The newest facts, from activity and the library. Null means "not loaded yet". */
export type Live = {
  jobs: Map<string, Job> | null
  library: Map<string, LibraryBook> | null
  /** Sends that the server has not answered yet. */
  pending: Map<string, Job>
}

/** Puts the newest state on a cached book, so that one book never shows two states. */
export function overlay<T extends Book>(book: T, live: Live): T {
  const library = live.library?.get(book.id) ?? book.library
  const job = live.pending.get(book.id) ?? live.jobs?.get(book.id) ?? settle(book.job, live, library)
  return library === book.library && job === book.job ? book : { ...book, library, job }
}

/** Activity lists every open job. A cached job that is open but not listed has moved on. */
function settle(job: Job | null, live: Live, library: LibraryBook | null): Job | null {
  if (!job || !live.jobs) return job
  if (isOpenJob(job.state)) return null
  return job.state === 'FAILED' && library ? null : job
}

/** Uploads that nothing matched have no work. They still need one stable key. */
export const libraryKey = (item: Pick<LibraryBook, 'id' | 'workId'>) => item.workId ?? `lib-${item.id}`
export const jobKey = (job: Pick<Job, 'id' | 'workId' | 'replacesItemId' | 'libraryItemId'>) => {
  const item = job.replacesItemId ?? job.libraryItemId
  return job.workId ?? (item === null ? `job-${job.id}` : `lib-${item}`)
}
/** Only real works and library files have a page. */
export const hasPage = (bookId: string) => !bookId.startsWith('job-')
export const isWorkId = (bookId: string) => hasPage(bookId) && !bookId.startsWith('lib-')

/** One job per book: the newest. */
export function newestByBook<T extends Job>(jobs: T[]): Map<string, T> {
  const map = new Map<string, T>()
  for (const job of jobs) {
    const key = jobKey(job)
    const seen = map.get(key)
    if (!seen || (job.createdAt ?? '') > (seen.createdAt ?? '')) map.set(key, job)
  }
  return map
}
