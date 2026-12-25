import type { QueryClient } from '@tanstack/react-query'
import { serverNow } from '@/lib/clock'
import { createStore } from '@/lib/store'
import type { ActivityJob, Book, Job, LibraryBook } from '@/domain/types'
import * as adapt from './adapters'
import { errorFrom, ignoreBody, networkError, reportStatus, request } from './client'
import { keys } from './keys'

/** Writes. Each one puts the server's answer into the cache at once, then asks for fresh activity. */

const jobPath = (id: string, verb: string) => `/api/jobs/${encodeURIComponent(id)}/${verb}`

function putJob(client: QueryClient, job: ActivityJob) {
  // Stop a poll that started before this change. Its answer would be older than what we know.
  void client.cancelQueries({ queryKey: keys.activity })
  client.setQueryData<adapt.Activity>(keys.activity, (old) => ({
    now: old?.now ?? new Date(serverNow()).toISOString(),
    events: old?.events ?? [],
    active: [job, ...(old?.active ?? []).filter((j) => j.id !== job.id)],
  }))
  void client.invalidateQueries({ queryKey: keys.activity })
}

function putLibrary(client: QueryClient, item: LibraryBook) {
  void client.cancelQueries({ queryKey: keys.library })
  client.setQueryData<LibraryBook[]>(keys.library, (old) => {
    if (!old) return old
    return old.some((b) => b.id === item.id) ? old.map((b) => (b.id === item.id ? item : b)) : [item, ...old]
  })
  void client.invalidateQueries({ queryKey: keys.library })
  void client.invalidateQueries({ queryKey: keys.activity })
}

/** Sends on their way to the server. This is the only optimistic state in the app. */
export const pendingSends = createStore<Map<string, Job>>(new Map())

function setPending(workId: string, job: Job | null) {
  pendingSends.set((old) => {
    const next = new Map(old)
    if (job) next.set(workId, job)
    else next.delete(workId)
    return next
  })
}

function optimisticJob(book: Book): Job {
  const now = new Date(serverNow()).toISOString()
  return {
    id: `pending-${book.id}`, workId: book.id, title: book.title, state: 'QUEUED', origin: 'request',
    progress: null, bytesDone: null, bytesTotal: null, stateChangedAt: now, progressAt: null, statusText: null,
    reasonCode: null, reason: null, actions: [], candidateCount: null, replacesItemId: null, libraryItemId: null,
    providers: [], createdAt: now, updatedAt: now,
  }
}

/** Resolves to null when this book is already on its way, so a double tap sends one request. */
export async function sendBook(client: QueryClient, book: Book): Promise<ActivityJob | null> {
  if (pendingSends.get().has(book.id)) return null
  setPending(book.id, optimisticJob(book))
  try {
    const job = await request('/api/jobs', adapt.parseJob, { method: 'POST', json: { work_id: book.id, mode: 'auto' } })
    putJob(client, job.book ? job : { ...job, workId: job.workId ?? book.id, book })
    return job
  } finally {
    setPending(book.id, null)
  }
}

/** Looks for copies and stops, so that she can choose one. */
export async function findCopies(client: QueryClient, target: { workId: string } | { itemId: number }) {
  const job =
    'itemId' in target
      ? await request(`/api/library/${target.itemId}/replace`, adapt.parseJob, { method: 'POST', json: { mode: 'pick' } })
      : await request('/api/jobs', adapt.parseJob, { method: 'POST', json: { work_id: target.workId, mode: 'pick' } })
  putJob(client, job)
  return job
}

export async function pickCandidate(client: QueryClient, jobId: string, candidateId: number) {
  const job = await request(jobPath(jobId, 'pick'), adapt.parseJob, { method: 'POST', json: { candidate_id: candidateId } })
  putJob(client, job)
  return job
}

export async function changeJob(client: QueryClient, jobId: string, verb: 'retry' | 'use-anyway' | 'cancel') {
  const job = await request(jobPath(jobId, verb), adapt.parseJob, { method: 'POST' })
  putJob(client, job)
  if (verb === 'retry') client.removeQueries({ queryKey: keys.candidates(jobId) })
  return job
}

export async function setOnKobo(client: QueryClient, itemId: number, onKobo: boolean) {
  const item = await request(`/api/library/${itemId}/kobo`, adapt.parseLibraryItem, { method: 'PUT', json: { on_kobo: onKobo } })
  putLibrary(client, item)
  return item
}

export async function libraryAction(client: QueryClient, itemId: number, verb: 'resend' | 'restore-progress') {
  const item = await request(`/api/library/${itemId}/${verb}`, adapt.parseLibraryItem, { method: 'POST' })
  putLibrary(client, item)
  return item
}

/** "Not now" on this phone hides the card at once. The server remembers it for the other devices. */
export async function dismissWork(client: QueryClient, workId: string) {
  await request(`/api/works/${encodeURIComponent(workId)}/feedback`, ignoreBody, { method: 'PUT', json: { value: 'dismiss' } })
  await client.invalidateQueries({ queryKey: keys.home })
}

export async function rotateToken(client: QueryClient) {
  const kobo = await request('/api/kobo/rotate-token', adapt.parseKobo, { method: 'POST' })
  client.setQueryData(keys.kobo, kobo)
  return kobo
}

export async function checkSources(client: QueryClient) {
  await request('/api/system/check', ignoreBody, { method: 'POST' })
  await client.invalidateQueries({ queryKey: keys.system })
}

export const signIn = (userId: string, pin: string) =>
  request('/api/session', adapt.parseSession, {
    method: 'POST', json: { user_id: Number(userId), pin }, ignoreUnauthorized: true,
  })
export const signOut = () => request('/api/session', ignoreBody, { method: 'DELETE', ignoreUnauthorized: true })
export const setUp = (json: { setup_code: string; name: string; pin: string }) =>
  request('/api/setup', adapt.parseSession, { method: 'POST', json, ignoreUnauthorized: true })

export type UploadTarget = { workId?: string; itemId?: number }

/** XMLHttpRequest, because fetch has no reliable upload progress. */
export function uploadFile(
  client: QueryClient, file: File, target: UploadTarget,
  options: { onProgress: (sent: number, total: number) => void; signal: AbortSignal },
): Promise<ActivityJob> {
  return new Promise((resolve, reject) => {
    const form = new FormData()
    // Text fields go first, so the server knows the book before the file arrives.
    if (target.itemId === undefined && target.workId) form.append('work_id', target.workId)
    form.append('file', file, file.name)

    const xhr = new XMLHttpRequest()
    xhr.open('POST', target.itemId === undefined ? '/api/uploads' : `/api/library/${target.itemId}/replace`)
    xhr.setRequestHeader('Accept', 'application/json')
    xhr.upload.onprogress = (e) => e.lengthComputable && options.onProgress(e.loaded, e.total)
    xhr.onerror = () => reject(networkError())
    xhr.onabort = () => reject(new DOMException('Upload cancelled', 'AbortError'))
    xhr.onload = () => {
      let body: unknown = null
      try {
        body = JSON.parse(xhr.responseText)
      } catch {
        /* Handled by the status below. */
      }
      if (xhr.status < 200 || xhr.status >= 300) {
        reportStatus(xhr.status)
        return reject(errorFrom(xhr.status, body))
      }
      try {
        const job = adapt.parseJob(body)
        putJob(client, job)
        resolve(job)
      } catch (error) {
        console.error('API contract mismatch at POST upload', error)
        reject(errorFrom(xhr.status, null))
      }
    }
    if (options.signal.aborted) return reject(new DOMException('Upload cancelled', 'AbortError'))
    options.signal.addEventListener('abort', () => xhr.abort(), { once: true })
    xhr.send(form)
  })
}
