import { useQueryClient } from '@tanstack/react-query'
import type { Activity } from '@/api/adapters'
import { jobToBook, libraryToBook } from '@/api/adapters'
import { keys } from '@/api/keys'
import { useActivity, useLibrary, useWork } from '@/api/queries'
import type { ActivityJob, Book } from '@/domain/types'

/** Finds the book that a drawer is about, from the ids in the URL. Works after a refresh too. */
export function useDrawerBook(ids: { jobId?: string | null; workId?: string | null; itemId?: number | null }) {
  const client = useQueryClient()
  const activity = useActivity().data ?? client.getQueryData<Activity>(keys.activity)
  const library = useLibrary().data
  const job: ActivityJob | null = (ids.jobId && activity?.active.find((j) => j.id === ids.jobId)) || null
  const item =
    library?.find((b) => (ids.itemId ? b.id === ids.itemId : ids.workId ? b.workId === ids.workId : false)) ??
    library?.find((b) => job && (b.id === (job.replacesItemId ?? job.libraryItemId))) ??
    null
  const workId = ids.workId ?? job?.workId ?? item?.workId ?? null
  const work = useWork(workId ?? '', Boolean(workId) && !job?.book)
  const book: Book | null = job ? jobToBook(job, item) : (work.data ?? (item ? libraryToBook(item) : null))
  return { job, item, book, ready: activity !== undefined }
}
