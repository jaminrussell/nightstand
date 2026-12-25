import { Check, RefreshCw, Wifi } from 'lucide-react'
import { useLive } from '@/app/live'
import { DEFAULT_KOBO_MODEL } from '@/app/config'
import { ButtonLink, Button } from '@/components/Button'
import { Drawer } from '@/components/Drawer'
import { bookState, missedSync } from '@/domain/bookState'
import { serverNow } from '@/lib/clock'
import type { DrawerProps } from './DrawerHost'
import { useDrawerBook } from './useDrawerBook'

/** Stays live: when the Kobo has the whole file, the steps give way to the good news. */
export function HowToSyncDrawer({ open, onClose, itemId, workId }: DrawerProps) {
  const live = useLive()
  const { item, book } = useDrawerBook({ itemId, workId })
  const view = item && bookState({ job: null, library: item }, { ...live, now: serverNow() })
  const arrived = view && ['onKobo', 'reading', 'finished'].includes(view.state)
  const missed = view?.state === 'ready' && missedSync(item?.readyAt ?? null, live.lastSyncAt)
  const title = item?.title ?? book?.title ?? 'Your book'

  if (arrived) {
    return (
      <Drawer open={open} onClose={onClose} title="It's there" footer={<Button onClick={onClose}>Done</Button>}>
        <p role="status" className="type-body flex items-start gap-3 rounded-control bg-onkobo-tint p-4 text-onkobo">
          <Check size={22} strokeWidth={2.5} className="mt-0.5 shrink-0" aria-hidden="true" />
          <span><b className="font-semibold">{title}</b> is on your Kobo.</span>
        </p>
      </Drawer>
    )
  }
  if (live.koboSetUp === false) {
    return (
      <Drawer
        open={open} onClose={onClose} title="Set up your Kobo first"
        footer={<ButtonLink to="/settings/kobo">Set up your Kobo</ButtonLink>}
      >
        <p className="type-body text-ink-2">Your books are ready and safe here. Set up your Kobo once, and they arrive at its first sync.</p>
      </Drawer>
    )
  }
  const steps = [
    { icon: <Wifi size={20} aria-hidden="true" />, text: 'Wake your Kobo and check that Wi‑Fi is on.' },
    { icon: <RefreshCw size={20} aria-hidden="true" />, text: 'On the Home screen, tap the sync icon (two circling arrows) at the top.' },
    { icon: null, text: `${itemId === null ? 'Your books appear' : 'Your book appears'} in My Books.` },
  ]
  return (
    <Drawer
      open={open} onClose={onClose} title="How to sync"
      description={`On your ${live.model ?? DEFAULT_KOBO_MODEL}`}
      footer={<Button variant="outline" onClick={onClose}>Got it</Button>}
    >
      {missed && (
        <p className="type-body mb-4 rounded-control bg-ready-tint p-4 text-ready">{view.helper}</p>
      )}
      <ol className="space-y-4">
        {steps.map((step, i) => (
          <li key={i} className="flex items-start gap-3.5">
            <span className="type-label flex size-8 shrink-0 items-center justify-center rounded-full bg-sunken font-bold text-ink-2">{i + 1}</span>
            <span className="type-body flex flex-1 items-start justify-between gap-3 pt-1">{step.text}<span className="mt-0.5 shrink-0 text-ink-3">{step.icon}</span></span>
          </li>
        ))}
      </ol>
      <p className="type-meta mt-5 text-ink-3">You can leave this open. It changes when {itemId === null ? 'a book' : 'your book'} arrives.</p>
    </Drawer>
  )
}
