import { FileUp, X } from 'lucide-react'
import { useEffect, useId, useRef, useState, type DragEvent } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { jobToBook } from '@/api/adapters'
import { useBook, useLive } from '@/app/live'
import { MAX_UPLOAD_MB } from '@/app/config'
import { useBookActions } from '@/app/useBookActions'
import { BookCover } from '@/components/BookCover'
import { Button } from '@/components/Button'
import { Drawer } from '@/components/Drawer'
import { ProgressBar } from '@/components/ProgressBar'
import { StatusPill } from '@/components/StatusPill'
import { ACTION_LABELS } from '@/domain/bookState'
import { jobKey } from '@/domain/overlay'
import type { ActivityJob, Book } from '@/domain/types'
import { useActivity } from '@/api/queries'
import { useConnection, WHY_DISABLED } from '@/lib/connection'
import { authorNames, fileSize } from '@/lib/format'
import {
  addUploads, canRetryUpload, clearFinishedUploads, removeUpload, retryUpload, useUploads, type Upload,
} from '@/lib/uploads'
import type { DrawerProps } from './DrawerHost'
import { useDrawerBook } from './useDrawerBook'

export function UploadDrawer({ open, onClose, workId, itemId }: DrawerProps) {
  const client = useQueryClient()
  const { book } = useDrawerBook({ workId, itemId })
  const uploads = useUploads()
  const connection = useConnection()
  const input = useRef<HTMLInputElement>(null)
  const inputId = useId()
  const [over, setOver] = useState(false)
  const target = itemId !== null ? { itemId } : workId ? { workId } : {}
  const single = itemId !== null || workId !== null

  // Finished files belong to the last visit. Files still on their way stay.
  useEffect(() => clearFinishedUploads, [])

  const choose = (list: FileList | null) => {
    const files = Array.from(list ?? [])
    if (files.length) addUploads(client, single ? files.slice(0, 1) : files, target)
    if (input.current) input.current.value = ''
  }
  const drop = (e: DragEvent) => {
    e.preventDefault()
    setOver(false)
    if (connection === 'ok') choose(e.dataTransfer.files)
  }

  const started = uploads.length > 0
  return (
    <Drawer
      open={open} onClose={onClose} title="Upload EPUB"
      description={book ? `For ${[book.title, authorNames(book.authors)].filter(Boolean).join(', ')}` : 'From your phone or computer to your Kobo'}
      footer={started ? <Button variant="outline" onClick={onClose}>Done</Button> : undefined}
    >
      {itemId !== null && (
        <p className="type-body mb-4 text-ink-2">
          This replaces the copy on your Kobo at the next sync. Your place in the book may change.
        </p>
      )}
      <div
        onDragOver={(e) => { e.preventDefault(); setOver(true) }}
        onDragLeave={() => setOver(false)}
        onDrop={drop}
        className={`rounded-card border border-dashed px-5 py-6 text-center ${over ? 'border-accent bg-working-tint' : 'border-control'}`}
      >
        <input
          ref={input} id={inputId} type="file" accept=".epub,application/epub+zip" multiple={!single}
          className="sr-only" tabIndex={-1} aria-hidden="true" onChange={(e) => choose(e.target.files)}
        />
        <Button icon={<FileUp size={18} aria-hidden="true" />} disabled={connection !== 'ok'} onClick={() => input.current?.click()}>
          {started ? 'Choose another file' : single ? 'Choose a file' : 'Choose files'}
        </Button>
        <p className="type-meta mt-3 text-ink-3">
          {connection !== 'ok' ? WHY_DISABLED[connection] : (
            <><span className="hidden lg:inline">Or drop {single ? 'it' : 'them'} here. </span>EPUB only, up to {MAX_UPLOAD_MB} MB{single ? '' : ' each'}</>
          )}
        </p>
      </div>
      {started && (
        <ul aria-label="Files" className="mt-3">
          {uploads.map((u) => <UploadRow key={u.id} upload={u} expected={book} />)}
        </ul>
      )}
    </Drawer>
  )
}

function UploadRow({ upload: u, expected }: { upload: Upload; expected: Book | null }) {
  const client = useQueryClient()
  const live = useLive()
  // The upload answers with a job. From then on this row is a normal live book.
  const active = useActivity().data?.active
  const [lastJob, setLastJob] = useState<ActivityJob | null>(null)
  const job = active?.find((j) => j.id === u.jobId) ?? null
  useEffect(() => { if (job) setLastJob(job) }, [job])
  const known = job ?? lastJob
  if (known && u.status === 'done') {
    return <ResultRow book={jobToBook(known, live.library?.get(jobKey(known)) ?? null)} expected={expected} fileName={u.name} />
  }

  const percent = u.size ? Math.min(100, Math.round((u.sent / u.size) * 100)) : 0
  const line = {
    waiting: 'Waiting', sending: `${percent}% of ${fileSize(u.size)}`, checking: 'Checking the file…', done: 'Uploaded', failed: '',
  }[u.status]
  return (
    <li className="border-b border-line py-3.5 last:border-0">
      <div className="flex items-center gap-3">
        <div className="min-w-0 flex-1">
          <p className="type-label truncate">{u.name}</p>
          {line && <p className="type-meta mt-0.5 text-ink-2 tabular-nums">{line}</p>}
        </div>
        <button
          type="button" onClick={() => removeUpload(u.id)}
          aria-label={u.status === 'failed' || u.status === 'done' ? `Clear ${u.name}` : `Cancel ${u.name}`}
          className="press flex size-11 items-center justify-center rounded-full text-ink-2 hover:bg-sunken"
        >
          <X size={20} aria-hidden="true" />
        </button>
      </div>
      {(u.status === 'sending' || u.status === 'checking') && <div className="mt-2"><ProgressBar percent={percent} label={`Uploading ${u.name}`} tone="working" /></div>}
      {u.error && (
        <div className="mt-1 flex flex-wrap items-center gap-x-3">
          <p role="alert" className="type-meta text-help">{u.error}</p>
          {canRetryUpload(u.id) && <Button variant="quiet" onClick={() => retryUpload(client, u.id)}>Try again</Button>}
        </div>
      )}
    </li>
  )
}

function ResultRow({ book: cached, expected, fileName }: { book: Book; expected: Book | null; fileName: string }) {
  const { book, view } = useBook(cached)
  const run = useBookActions()
  const helping = view.state === 'help' || view.state === 'pick'
  // Uploading again happens right here, so that button would only repeat the one above.
  const actions = helping
    ? [view.primary.kind === 'action' ? view.primary.action : null, ...view.secondary].filter((a) => a !== null && a !== 'upload')
    : []
  return (
    <li className="border-b border-line py-3.5 last:border-0">
      <div className="flex items-center gap-3.5">
        <BookCover title={book.title} author={authorNames(book.authors)} url={book.coverUrl} sizes="60px" view={view} className="w-15 shrink-0" />
        <div className="min-w-0 flex-1">
          <p className="type-book">{book.title}</p>
          <p className="type-meta mt-0.5 text-ink-2">{authorNames(book.authors) || fileName}</p>
          <StatusPill view={view} className="mt-2" />
        </div>
      </div>
      {helping && (
        <>
          <p className="type-body mt-2.5">{view.helper}</p>
          <div className="mt-2 flex flex-wrap gap-2">
            {actions.map((a) => a && (
              <Button key={a} variant="outline" onClick={() => void run(a, book)}>{ACTION_LABELS[a]}</Button>
            ))}
          </div>
        </>
      )}
      {!helping && !expected && (
        <p className="type-meta mt-2.5 flex flex-wrap items-center text-ink-2">
          Not the right book?
          {view.state === 'preparing' || view.state === 'finding'
            ? <Button variant="quiet" onClick={() => void run('cancel', book)}>Cancel</Button>
            : view.state === 'ready' && book.library
              ? <Button variant="quiet" onClick={() => void run('remove', book)}>Remove from Kobo</Button>
              : null}
        </p>
      )}
    </li>
  )
}
