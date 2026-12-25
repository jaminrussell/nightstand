import { useBookActions, useIsBusy, useProblem } from '@/app/useBookActions'
import type { Book } from '@/domain/types'
import { useConnection, WHY_DISABLED } from '@/lib/connection'
import { Button } from './Button'

export function SendNext({ book, label }: { book: Book; label: string }) {
  const run = useBookActions()
  const busy = useIsBusy(book.id)
  const problem = useProblem(book.id)
  const connection = useConnection()
  return (
    <>
      <Button full className="min-h-[50px]" disabled={busy || connection !== 'ok'} aria-busy={busy} onClick={() => void run('send', book)}>{label}</Button>
      <p className="type-meta mt-2 text-ink-2">{connection === 'ok' ? book.title : WHY_DISABLED[connection]}</p>
      {problem && <p role="alert" className="type-meta mt-1 text-help">{problem}</p>}
    </>
  )
}
