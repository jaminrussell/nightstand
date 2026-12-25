import {
  keepPreviousData, QueryClient, useInfiniteQuery, useQuery, useQueryClient,
} from '@tanstack/react-query'
import { isWorkingJob } from '@/domain/bookState'
import type { LibraryBook } from '@/domain/types'
import { syncClock } from '@/lib/clock'
import * as adapt from './adapters'
import { ApiError, isNetworkError, query, request } from './client'
import { keys } from './keys'

const SECOND = 1000
const MINUTE = 60 * SECOND
const HOUR = 60 * MINUTE
const DAY = 24 * HOUR
export const KEEP_OFFLINE = 7 * DAY

/** "always" makes a request fail at once when offline, so nothing waits in silence. */
export const createQueryClient = () =>
  new QueryClient({
    defaultOptions: {
      queries: {
        networkMode: 'always',
        refetchOnReconnect: true,
        staleTime: 30 * SECOND,
        gcTime: HOUR,
        retry: (count, error) => count < 1 && error instanceof ApiError && error.retryable && !isNetworkError(error),
        retryDelay: SECOND,
      },
      mutations: { networkMode: 'always', retry: false },
    },
  })

export const useSession = () =>
  useQuery({
    queryKey: keys.session,
    queryFn: ({ signal }) => request('/api/session', adapt.parseSession, { signal, ignoreUnauthorized: true }),
    staleTime: 5 * MINUTE,
  })

/** Waits between tries when the server does not answer. */
const BACKOFF = [2, 5, 10, 30]
let failures = 0

async function fetchActivity(signal: AbortSignal) {
  try {
    const activity = await request('/api/activity', adapt.parseActivity, { signal })
    failures = 0
    syncClock(activity.now)
    return activity
  } catch (error) {
    if (!signal.aborted) failures++
    throw error
  }
}

/** One poll feeds every pill in the app. */
export function useActivity() {
  const client = useQueryClient()
  return useQuery({
    queryKey: keys.activity,
    queryFn: ({ signal }) => fetchActivity(signal),
    staleTime: 0,
    retry: false,
    refetchOnWindowFocus: 'always',
    refetchInterval: (q) => {
      if (failures > 0) return BACKOFF[Math.min(failures, BACKOFF.length) - 1]! * SECOND
      const library = client.getQueryData<LibraryBook[]>(keys.library)
      return pollEvery(q.state.data, library)
    },
  })
}

export function pollEvery(activity: adapt.Activity | undefined, library: LibraryBook[] | undefined): number | false {
  if (activity?.active.some((j) => isWorkingJob(j.state))) return 2 * SECOND
  const ready =
    activity?.active.some((j) => j.state === 'READY_TO_SYNC') ||
    library?.some((b) => b.koboStatus === 'waiting' || b.koboStatus === 'removing')
  return ready ? 15 * SECOND : false
}

async function fetchLibrary(signal: AbortSignal): Promise<LibraryBook[]> {
  const items: LibraryBook[] = []
  let cursor: string | null = null
  for (let page = 0; page < 100; page++) {
    const next: adapt.LibraryPage = await request(
      `/api/library${query({ filter: 'all', sort: 'added', cursor })}`, adapt.parseLibraryPage, { signal },
    )
    items.push(...next.items)
    if (!next.nextCursor || next.nextCursor === cursor) break
    cursor = next.nextCursor
  }
  return items
}
export const useLibrary = () =>
  useQuery({ queryKey: keys.library, queryFn: ({ signal }) => fetchLibrary(signal), gcTime: KEEP_OFFLINE })

export const useKobo = (pollMs?: number) =>
  useQuery({
    queryKey: keys.kobo,
    queryFn: ({ signal }) => request('/api/kobo', adapt.parseKobo, { signal }),
    refetchInterval: pollMs ?? false,
  })

export const useHome = () =>
  useQuery({
    queryKey: keys.home,
    queryFn: ({ signal }) => request('/api/home', adapt.parseHome, { signal }),
    staleTime: HOUR,
    gcTime: KEEP_OFFLINE,
  })

export const useShelf = (key: string) =>
  useInfiniteQuery({
    queryKey: keys.shelf(key),
    queryFn: ({ signal, pageParam }) =>
      request(`/api/shelves/${encodeURIComponent(key)}${query({ cursor: pageParam })}`, adapt.parseWorksPage, { signal }),
    initialPageParam: null as string | null,
    getNextPageParam: (last) => last.nextCursor,
    staleTime: HOUR,
  })

export type SearchType = 'all' | 'title' | 'author' | 'series'

/** The server may still be waiting for one provider. Ask again, but only a few times. */
const PARTIAL_TRIES = 4

export const useSearch = (q: string, type: SearchType, exact: boolean) =>
  useInfiniteQuery({
    queryKey: keys.search(q, type, exact),
    queryFn: ({ signal, pageParam }) =>
      request(
        `/api/search${query({ q, type: type === 'all' ? null : type, exact: exact || null, cursor: pageParam })}`,
        adapt.parseSearch, { signal },
      ),
    initialPageParam: null as string | null,
    getNextPageParam: (last) => last.nextCursor,
    enabled: q.length >= 2,
    placeholderData: keepPreviousData,
    staleTime: 5 * MINUTE,
    refetchInterval: (s) =>
      s.state.data?.pages.length === 1 && s.state.data.pages[0]?.partial && s.state.dataUpdateCount < PARTIAL_TRIES
        ? SECOND : false,
  })

export const useWork = (id: string, enabled = true) =>
  useQuery({
    queryKey: keys.work(id),
    queryFn: ({ signal }) => request(`/api/works/${encodeURIComponent(id)}`, adapt.parseWorkDetail, { signal }),
    staleTime: DAY,
    enabled,
  })
export const useSeries = (id: string) =>
  useQuery({
    queryKey: keys.series(id),
    queryFn: ({ signal }) => request(`/api/series/${encodeURIComponent(id)}`, adapt.parseSeries, { signal }),
    staleTime: DAY,
  })
export const useAuthor = (id: string) =>
  useQuery({
    queryKey: keys.author(id),
    queryFn: ({ signal }) => request(`/api/authors/${encodeURIComponent(id)}`, adapt.parseAuthor, { signal }),
    staleTime: DAY,
  })

/** While the search runs, candidates arrive one source at a time. */
export const useCandidates = (jobId: string | null, searching: boolean) =>
  useQuery({
    queryKey: keys.candidates(jobId ?? ''),
    queryFn: ({ signal }) =>
      request(`/api/jobs/${encodeURIComponent(jobId!)}/candidates`, adapt.parseCandidates, { signal }),
    enabled: jobId !== null,
    staleTime: 0,
    refetchInterval: searching ? 2 * SECOND : false,
  })

export const useSystem = (enabled: boolean) =>
  useQuery({
    queryKey: keys.system,
    queryFn: ({ signal }) => request('/api/system', adapt.parseSystem, { signal }),
    staleTime: MINUTE,
    enabled,
  })
