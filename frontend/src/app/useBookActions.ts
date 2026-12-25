import { useCallback } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { isNetworkError, messageOf } from '@/api/client'
import { changeJob, findCopies, libraryAction, sendBook, setOnKobo } from '@/api/mutations'
import type { BookAction } from '@/domain/bookState'
import { isWorkingJob } from '@/domain/bookState'
import { isWorkId } from '@/domain/overlay'
import type { Book } from '@/domain/types'
import { createStore } from '@/lib/store'
import { toast } from '@/lib/toast'
import { useDrawer } from './useDrawer'

/** Books with a request in flight, and the last thing that went wrong for each book. */
const busy = createStore<ReadonlySet<string>>(new Set())
const problems = createStore<ReadonlyMap<string, string>>(new Map())
export const useIsBusy = (bookId: string) => busy.use().has(bookId)
export const useProblem = (bookId: string) => problems.use().get(bookId) ?? null

const setProblem = (id: string, message: string | null) =>
  problems.set((old) => {
    if (message === null && !old.has(id)) return old
    const next = new Map(old)
    if (message === null) next.delete(id)
    else next.set(id, message)
    return next
  })

export type ExtraAction = 'resend' | 'restoreProgress'

export function useBookActions() {
  const client = useQueryClient()
  const drawer = useDrawer()

  return useCallback(
    async (action: BookAction | ExtraAction, book: Book) => {
      const { job, library } = book
      const jobId = job?.id
      const itemId = library?.id ?? job?.libraryItemId ?? null
      const item = itemId === null ? undefined : String(itemId)
      const work = isWorkId(book.id) ? book.id : undefined

      /** One request at a time for each book. Failure is shown beside the button. */
      const run = async (work: () => Promise<unknown>) => {
        if (busy.get().has(book.id)) return
        busy.set((s) => new Set(s).add(book.id))
        setProblem(book.id, null)
        try {
          await work()
        } catch (error) {
          setProblem(
            book.id,
            isNetworkError(error) ? "Can't reach Nightstand, so nothing changed. Please try again." : messageOf(error),
          )
        } finally {
          busy.set((s) => {
            const next = new Set(s)
            next.delete(book.id)
            return next
          })
        }
      }
      const send = () =>
        run(async () => {
          const sent = await sendBook(client, book)
          if (sent) {
            toast(`Finding a copy of ${book.title}.`, {
              label: 'Cancel',
              run: () => void run(() => changeJob(client, sent.id, 'cancel')),
            })
          }
        })

      switch (action) {
        case 'send':
          return send()
        case 'sendStored':
          return run(async () => {
            if (itemId === null) return
            await setOnKobo(client, itemId, true)
            toast(`${book.title} is ready. Tap Sync on your Kobo.`)
          })
        case 'keep':
          return run(async () => {
            if (itemId === null) return
            await setOnKobo(client, itemId, true)
            toast(`${book.title} stays on your Kobo.`)
          })
        case 'remove':
          return drawer.open('remove', { item, work })
        case 'howToSync':
          return drawer.open('sync', { item, work })
        case 'pick':
          return jobId ? drawer.open('pick', { job: jobId }) : drawer.open('pick', { item, work })
        case 'changeFile':
          // An open job already has its copies. Otherwise the drawer explains first, then looks.
          return job && (isWorkingJob(job.state) || job.state === 'NEEDS_PICK')
            ? drawer.open('pick', { job: job.id })
            : drawer.open('pick', { item, work })
        case 'upload':
          return drawer.open('upload', { item: library ? item : undefined, work })
        case 'cancel':
          return run(async () => {
            if (!jobId) return
            await changeJob(client, jobId, 'cancel')
            toast(`Stopped looking for ${book.title}.`)
          })
        case 'retry':
          return run(async () => {
            if (!job || !jobId) return
            if (isWorkingJob(job.state)) {
              // Our own watchdog gave up, but the server still calls it working. Start again cleanly.
              await changeJob(client, jobId, 'cancel')
              if (library) return void (await findCopies(client, { itemId: library.id }))
              if (work) return void (await sendBook(client, book))
            }
            await changeJob(client, jobId, 'retry')
          })
        case 'useAnyway':
          return run(async () => jobId && changeJob(client, jobId, 'use-anyway'))
        case 'resend':
          return run(async () => {
            if (itemId === null) return
            await libraryAction(client, itemId, 'resend')
            toast(`${book.title} goes to your Kobo again at the next sync.`)
          })
        case 'restoreProgress':
          return run(async () => {
            if (itemId === null) return
            await libraryAction(client, itemId, 'restore-progress')
            toast(`Your place in ${book.title} comes back at the next sync.`)
          })
      }
    },
    [client, drawer.open],
  )
}
