import type { QueryClient } from '@tanstack/react-query'
import { ApiError, isNetworkError } from '@/api/client'
import { uploadFile, type UploadTarget } from '@/api/mutations'
import { MAX_UPLOAD_MB } from '@/app/config'
import { explain, normalizeReason } from '@/domain/reasons'
import { createStore } from './store'
import { toast } from './toast'

export type Upload = {
  id: number; name: string; size: number; sent: number
  status: 'waiting' | 'sending' | 'checking' | 'done' | 'failed'
  error: string | null; jobId: string | null; target: UploadTarget
}

/** Uploads live outside the drawer, so that closing it does not lose a file. */
const store = createStore<Upload[]>([])
export const useUploads = store.use
export const isUploading = () => store.get().some((u) => u.status !== 'done' && u.status !== 'failed')

const files = new Map<number, File>()
const aborters = new Map<number, AbortController>()
let nextId = 1
let running = false

const patch = (id: number, change: Partial<Upload>) =>
  store.set((all) => all.map((u) => (u.id === id ? { ...u, ...change } : u)))

/** What is wrong with this file, before we send a single byte. */
export function rejectFile(file: Pick<File, 'name' | 'size' | 'type'>): string | null {
  const name = file.name.toLowerCase()
  if (name.endsWith('.pdf') || file.type === 'application/pdf') return "That's a PDF. This app sends EPUB books."
  if (!name.endsWith('.epub')) return "That isn't an EPUB. This app sends EPUB books."
  if (file.size === 0) return 'That file is empty.'
  if (file.size > MAX_UPLOAD_MB * 1024 * 1024) return `That file is over ${MAX_UPLOAD_MB} MB.`
  return null
}

function explainFailure(error: unknown): string {
  if (isNetworkError(error)) return 'The upload stopped. Check your connection, then try again.'
  if (error instanceof ApiError) {
    if (error.status === 413) return `That file is over ${MAX_UPLOAD_MB} MB.`
    if (normalizeReason(error.code)) return explain(error.code).message
    return error.message
  }
  return 'The upload stopped before it finished.'
}

export function addUploads(client: QueryClient, chosen: File[], target: UploadTarget) {
  const added = chosen.map((file): Upload => {
    const error = rejectFile(file)
    const id = nextId++
    if (!error) files.set(id, file)
    return { id, name: file.name, size: file.size, sent: 0, status: error ? 'failed' : 'waiting', error, jobId: null, target }
  })
  store.set((all) => [...all, ...added])
  void work(client)
}

/** One file at a time. A phone connection does better that way. */
async function work(client: QueryClient) {
  if (running) return
  running = true
  try {
    for (let next = waiting(); next; next = waiting()) await send(client, next)
  } finally {
    running = false
  }
}
const waiting = () => store.get().find((u) => u.status === 'waiting')

async function send(client: QueryClient, upload: Upload) {
  const { id, target } = upload
  const file = files.get(id)
  if (!file) return patch(id, { status: 'failed', error: 'Choose the file again.' })
  const aborter = new AbortController()
  aborters.set(id, aborter)
  patch(id, { status: 'sending', sent: 0, error: null })
  try {
    const job = await uploadFile(client, file, target, {
      signal: aborter.signal,
      onProgress: (sent, total) => patch(id, { sent: (sent / total) * file.size, status: sent >= total ? 'checking' : 'sending' }),
    })
    files.delete(id)
    patch(id, { status: 'done', jobId: job.id })
    if (!document.querySelector('[role="dialog"]')) toast(`${job.title} uploaded. Getting it ready for your Kobo.`)
  } catch (error) {
    if (aborter.signal.aborted) return
    patch(id, { status: 'failed', error: explainFailure(error) })
  } finally {
    aborters.delete(id)
  }
}

export function removeUpload(id: number) {
  store.set((all) => all.filter((u) => u.id !== id))
  files.delete(id)
  aborters.get(id)?.abort()
}
export function retryUpload(client: QueryClient, id: number) {
  patch(id, { status: 'waiting', error: null })
  void work(client)
}
export const canRetryUpload = (id: number) => files.has(id)
export const clearFinishedUploads = () => store.set((all) => all.filter((u) => u.status !== 'done' && u.status !== 'failed'))
