import { createContext, useContext, useEffect, useMemo, useRef, type ReactNode } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { keys } from '@/api/keys'
import { pendingSends } from '@/api/mutations'
import { useActivity, useKobo, useLibrary } from '@/api/queries'
import { bookState, isWorkingJob, type BookView } from '@/domain/bookState'
import { libraryKey, newestByBook, overlay, type Live } from '@/domain/overlay'
import type { ActivityJob, Book, KoboDevice, LibraryBook } from '@/domain/types'
import { serverNow, useServerNow } from '@/lib/clock'
import { announce } from '@/lib/toast'

type LiveContext = Live & {
  lastSyncAt: string | null
  koboSetUp: boolean | null
  model: string | null
}
const EMPTY: LiveContext = {
  jobs: null, library: null, pending: new Map(), lastSyncAt: null, koboSetUp: null, model: null,
}
const Context = createContext<LiveContext>(EMPTY)

/** The Kobo that synced last. One reader can have an old and a new device. */
export function latestDevice(devices: KoboDevice[] | undefined): KoboDevice | null {
  const time = (d: KoboDevice) => d.lastSyncAt ?? d.lastContactAt ?? ''
  return devices?.length ? devices.reduce((a, b) => (time(b) > time(a) ? b : a)) : null
}

/** Joins activity, library and device into the one source for every pill and ribbon. */
export function LiveProvider({ children }: { children: ReactNode }) {
  const active = useActivity().data?.active
  const library = useLibrary().data
  const kobo = useKobo().data
  const pending = pendingSends.use()
  useStateChanges(active)

  const value = useMemo<LiveContext>(() => {
    const device = latestDevice(kobo?.devices)
    return {
      jobs: active ? newestByBook(active) : null,
      library: library ? new Map(library.map((b): [string, LibraryBook] => [libraryKey(b), b])) : null,
      pending,
      lastSyncAt: device?.lastSyncAt ?? null,
      koboSetUp: kobo ? kobo.devices.length > 0 : null,
      model: device?.model ?? null,
    }
  }, [active, library, kobo, pending])
  return <Context value={value}>{children}</Context>
}

/** When a book moves on, the library and the device summary are out of date. Say it once, politely. */
function useStateChanges(active: ActivityJob[] | undefined) {
  const client = useQueryClient()
  const previous = useRef<Map<string, string> | null>(null)
  useEffect(() => {
    if (!active) return
    const next = new Map(active.map((j) => [j.id, j.state]))
    const before = previous.current
    previous.current = next
    if (!before) return
    const moved = active.filter((j) => before.get(j.id) !== j.state)
    const gone = [...before.keys()].some((id) => !next.has(id))
    if (moved.length === 0 && !gone) return
    void client.invalidateQueries({ queryKey: keys.library })
    void client.invalidateQueries({ queryKey: keys.kobo })
    const job = moved[0]
    if (job) {
      const { spoken } = bookState({ job, library: null }, { now: serverNow(), lastSyncAt: null, koboSetUp: null })
      if (spoken) announce(`${job.title}: ${spoken}`)
    }
  }, [active, client])
}

export const useLive = () => useContext(Context)

const CLOCK_TICK = 5000

/** The newest facts for one book, and what to show for them. */
export function useBook<T extends Book>(cached: T): { book: T; view: BookView } {
  const live = useLive()
  const book = overlay(cached, live)
  const now = useServerNow(book.job && isWorkingJob(book.job.state) ? CLOCK_TICK : null)
  return { book, view: bookState(book, { ...live, now }) }
}

/** The same for a list, without a hook for each row. */
export function useBooks(cached: Book[]): { book: Book; view: BookView }[] {
  const live = useLive()
  const books = cached.map((b) => overlay(b, live))
  const now = useServerNow(books.some((b) => b.job && isWorkingJob(b.job.state)) ? CLOCK_TICK : null)
  return books.map((book) => ({ book, view: bookState(book, { ...live, now }) }))
}
