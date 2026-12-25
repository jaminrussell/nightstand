import { Check, LoaderCircle, RefreshCw } from 'lucide-react'
import { Link } from 'react-router'
import { useBookActions, useIsBusy, useProblem } from '@/app/useBookActions'
import { ACTION_LABELS, type BookAction, type BookView } from '@/domain/bookState'
import type { Book } from '@/domain/types'
import { useConnection, WHY_DISABLED } from '@/lib/connection'
import { Button } from './Button'
import { FAMILY_TEXT } from './StatusPill'

/** Reading what we have still works without the server. Everything else needs it. */
const WORKS_OFFLINE = new Set<BookAction>(['howToSync', 'remove', 'pick', 'changeFile'])

/** The main button of table 4.2. `compact` leaves out the helper and the other choices. */
export function PrimaryAction({ book, view, compact = false }: { book: Book; view: BookView; compact?: boolean }) {
  const run = useBookActions()
  const busy = useIsBusy(book.id)
  const problem = useProblem(book.id)
  const connection = useConnection()
  const blocked = (action: BookAction) => connection !== 'ok' && !WORKS_OFFLINE.has(action)
  const { primary } = view

  let main
  if (primary.kind === 'action') {
    const ready = primary.action === 'howToSync'
    main = (
      <Button
        full={!compact}
        variant={ready ? 'ready' : 'primary'}
        className={compact ? 'shrink-0' : 'min-h-[50px]'}
        icon={busy ? <LoaderCircle size={18} className="animate-spin" aria-hidden="true" /> : ready ? <RefreshCw size={17} strokeWidth={2.5} aria-hidden="true" /> : null}
        disabled={busy || blocked(primary.action)}
        aria-busy={busy}
        onClick={() => void run(primary.action, book)}
      >
        {primary.label}
      </Button>
    )
  } else if (primary.kind === 'progress') {
    main = (
      <button
        type="button" disabled
        className={`type-label relative inline-flex items-center justify-center overflow-hidden rounded-control bg-working-tint px-4 text-working tabular-nums ${compact ? 'min-h-11 shrink-0' : 'min-h-[50px] w-full'}`}
      >
        {view.percent !== null && (
          <span aria-hidden="true" className="absolute inset-y-0 left-0 bg-working/15 transition-[width] duration-500" style={{ width: `${view.percent}%` }} />
        )}
        <span className="relative">{primary.label}</span>
      </button>
    )
  } else {
    main = (
      <p className={`type-label flex items-center justify-center gap-2 rounded-control bg-onkobo-tint px-4 text-onkobo ${compact ? 'min-h-11 shrink-0' : 'min-h-[50px] w-full'}`}>
        <span>{primary.label.replace(' ✓', '')}</span>
        <Check size={18} strokeWidth={2.75} aria-hidden="true" />
      </p>
    )
  }
  if (compact) return main

  const reason = primary.kind === 'action' && blocked(primary.action) && connection !== 'ok' ? WHY_DISABLED[connection] : null
  const emphasised = view.state === 'help' || view.state === 'pick' || view.slow
  return (
    <div className="w-full">
      {emphasised && view.helper && <p className={`type-body mb-3 text-balance ${view.slow ? 'text-ink-2' : 'text-ink'}`}>{view.helper}</p>}
      {main}
      {problem && <p role="alert" className="type-meta mt-2 text-help">{problem}</p>}
      {reason && <p className="type-meta mt-2 text-ink-3">{reason}</p>}
      {!emphasised && view.helper && (
        <p className={`type-meta mt-2 text-pretty ${view.state === 'ready' ? FAMILY_TEXT.ready : 'text-ink-2'}`}>
          {view.helperLinksToSetup ? <Link to="/settings/kobo" className="inline-flex min-h-6 items-center font-semibold underline underline-offset-2">{view.helper}</Link> : view.helper}
        </p>
      )}
      {view.secondary.length > 0 && (
        <div className="mt-1.5 flex flex-wrap justify-center gap-x-1">
          {view.secondary.map((action) => (
            <Button key={action} variant="quiet" disabled={busy || blocked(action)} onClick={() => void run(action, book)}>
              {ACTION_LABELS[action]}
            </Button>
          ))}
        </div>
      )}
    </div>
  )
}
