import { RotateCcw } from 'lucide-react'
import { useBookActions, useIsBusy } from '@/app/useBookActions'
import type { Book } from '@/domain/types'
import { Button } from './Button'

/** The Kobo jumped back to the start. Offer her real place again. */
export function RestoreProgress({ book }: { book: Book }) {
  const run = useBookActions()
  const busy = useIsBusy(book.id)
  const place = book.library?.reading?.restoreTo
  if (!place) return null
  return (
    <div className="mt-4 rounded-control bg-sunken p-3.5">
      <p className="type-meta text-ink-2">Your Kobo says you're back at the start.</p>
      <Button variant="outline" full className="mt-2" icon={<RotateCcw size={16} aria-hidden="true" />} disabled={busy} onClick={() => void run('restoreProgress', book)}>
        Restore to {Math.round(place)}%
      </Button>
    </div>
  )
}
