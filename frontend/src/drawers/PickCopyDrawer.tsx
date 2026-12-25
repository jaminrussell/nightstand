import { useState } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import type { CandidateList } from '@/api/adapters'
import { ApiError, messageOf } from '@/api/client'
import { keys } from '@/api/keys'
import { changeJob, findCopies, pickCandidate } from '@/api/mutations'
import { useCandidates } from '@/api/queries'
import { useDrawer } from '@/app/useDrawer'
import { useLive } from '@/app/live'
import { Button } from '@/components/Button'
import { Drawer } from '@/components/Drawer'
import { Loading, RowsSkeleton } from '@/components/Skeleton'
import { bookState, isWorkingJob } from '@/domain/bookState'
import { plural } from '@/domain/dates'
import { isWorkId } from '@/domain/overlay'
import type { Candidate, CandidateWarning } from '@/domain/types'
import { useServerNow } from '@/lib/clock'
import { authorNames, fileSize, languageName } from '@/lib/format'
import { toast } from '@/lib/toast'
import type { DrawerProps } from './DrawerHost'
import { useDrawerBook } from './useDrawerBook'

function warningText(warning: CandidateWarning, candidate: Candidate): string {
  switch (warning) {
    case 'box_set': return 'Looks like several books'
    case 'graphic': return 'Looks like a graphic novel'
    case 'sample': return 'Looks like a sample, not the whole book'
    case 'language': {
      const name = languageName(candidate.language)
      return name ? `In ${name}` : 'In another language'
    }
    case 'author_mismatch': return "Author doesn't match"
    case 'tiny_file': return 'Very small file'
  }
}

export function PickCopyDrawer({ open, onClose, jobId: urlJobId, workId, itemId }: DrawerProps) {
  const client = useQueryClient()
  const drawer = useDrawer()
  const live = useLive()
  const [startedJobId, setStartedJobId] = useState<string | null>(null)
  const jobId = startedJobId ?? urlJobId
  const { job, item, book } = useDrawerBook({ jobId, workId, itemId })
  const [busy, setBusy] = useState<number | 'start' | 'retry' | 'cancel' | null>(null)
  const [problem, setProblem] = useState<string | null>(null)

  const searching = job !== null && isWorkingJob(job.state)
  const candidates = useCandidates(jobId, open && searching)
  const now = useServerNow(searching ? 5000 : null)
  const view = job && bookState({ job, library: null }, { ...live, now })
  const slow = Boolean(view?.slow || view?.state === 'help')

  const act = async (name: NonNullable<typeof busy>, task: () => Promise<unknown>) => {
    setBusy(name)
    setProblem(null)
    try {
      await task()
    } catch (error) {
      setProblem(messageOf(error))
    } finally {
      setBusy(null)
    }
  }

  const start = () =>
    act('start', async () => {
      const target = item ? { itemId: item.id } : workId ? { workId } : null
      if (!target) return
      const started = await findCopies(client, target)
      setStartedJobId(started.id)
    })

  const use = (candidate: Candidate) =>
    act(candidate.id, async () => {
      if (!jobId) return
      try {
        await pickCandidate(client, jobId, candidate.id)
        onClose()
        toast(`Getting your copy of ${book?.title ?? candidate.title}.`)
      } catch (error) {
        if (!isGone(error)) throw error
        client.setQueryData<CandidateList>(keys.candidates(jobId), (old) =>
          old && { ...old, items: old.items.filter((c) => c.id !== candidate.id) })
        setProblem('That copy is no longer available.')
      }
    })

  const upload = () =>
    drawer.open('upload', {
      item: item ? String(item.id) : undefined,
      work: !item && book && isWorkId(book.id) ? book.id : undefined,
    })

  const list = candidates.data?.items ?? []
  const hidden = candidates.data?.hidden.length ?? 0
  const replaces = item !== null
  const uploadFirst = Boolean(candidates.data) && !searching && list.length === 0
  const description = book ? [book.title, authorNames(book.authors)].filter(Boolean).join(', ') : undefined

  let body
  if (!jobId) {
    body = (
      <p className="type-body text-ink-2">
        {replaces
          ? 'This replaces the copy on your Kobo at the next sync. Your place in the book may change.'
          : "We'll look for copies and let you choose which one to send."}
      </p>
    )
  } else if (candidates.isError && !candidates.data) {
    body = <p className="type-body text-ink-2">The list of copies didn't load. {messageOf(candidates.error)}</p>
  } else if (!candidates.data || (searching && list.length === 0)) {
    body = (
      <>
        <p role="status" className="type-body text-ink-2">
          {slow ? 'Taking longer than usual. You can wait, or upload the file if you have it.' : 'Looking for copies. This usually takes under a minute.'}
        </p>
        <RowsSkeleton count={3} />
        <Loading label="Looking for copies" />
      </>
    )
  } else if (list.length === 0) {
    body = <p className="type-body text-ink-2">We couldn't find a copy that works on a Kobo. If you have the file, you can upload it.</p>
  } else {
    body = (
      <ul aria-label="Copies" className="-mt-2">
        {list.map((c) => (
          <CandidateRow key={c.id} candidate={c} busy={busy === c.id} disabled={busy !== null} onUse={() => void use(c)} />
        ))}
      </ul>
    )
  }

  return (
    <Drawer
      open={open} onClose={onClose}
      title={jobId || !replaces ? 'Pick a copy' : 'Choose a different file'}
      description={description}
      footer={
        <>
          {!jobId && <Button onClick={() => void start()} disabled={busy !== null} aria-busy={busy === 'start'}>See other copies</Button>}
          <Button variant={uploadFirst ? 'primary' : 'outline'} onClick={upload}>Upload EPUB</Button>
          {candidates.isError && !candidates.data && <Button variant="quiet" onClick={() => void candidates.refetch()}>Try again</Button>}
          {jobId && !searching && candidates.data && (
            <Button variant="quiet" disabled={busy !== null} onClick={() => void act('retry', () => changeJob(client, jobId, 'retry'))}>
              Search again
            </Button>
          )}
          {jobId && replaces && (
            <Button
              variant="quiet" disabled={busy !== null}
              onClick={() => void act('cancel', async () => {
                await changeJob(client, jobId, 'cancel')
                onClose()
              })}
            >
              Keep the copy I have
            </Button>
          )}
        </>
      }
    >
      {body}
      {hidden > 0 && (
        <p className="type-meta mt-3 text-ink-3">{plural(hidden, 'file')} hidden: audiobooks or wrong format</p>
      )}
      {problem && <p role="alert" className="type-label mt-3 text-help">{problem}</p>}
    </Drawer>
  )
}

const isGone = (error: unknown) =>
  error instanceof ApiError &&
  (error.status === 404 || error.status === 410 || /candidate|gone|unavailable/i.test(error.code ?? ''))

function CandidateRow({ candidate: c, busy, disabled, onUse }: { candidate: Candidate; busy: boolean; disabled: boolean; onUse: () => void }) {
  const facts = [c.format.toUpperCase(), fileSize(c.sizeBytes), languageName(c.language)].filter(Boolean).join(', ')
  return (
    <li className="flex items-center gap-4 border-b border-line py-4 last:border-0">
      <div className="min-w-0 flex-1">
        {c.best && <p className="type-meta mb-1 font-bold text-accent">Best match</p>}
        <p className="type-book text-ink">{c.title}</p>
        {c.author && <p className="type-meta mt-0.5 text-ink-2">{c.author}</p>}
        <p className="type-meta mt-1 text-ink-2 tabular-nums">{facts}</p>
        {c.warnings.map((w) => (
          <p key={w} className="type-meta mt-1 font-semibold text-help">{warningText(w, c)}</p>
        ))}
        <p className="type-meta mt-1 text-ink-3">From {c.source}</p>
      </div>
      <Button variant={c.best ? 'primary' : 'outline'} className="shrink-0" disabled={disabled} aria-busy={busy} aria-label={`Use this: ${c.title}, ${facts}, from ${c.source}`} onClick={onUse}>
        Use this
      </Button>
    </li>
  )
}
