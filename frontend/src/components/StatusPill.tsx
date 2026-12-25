import type { BookView, Family } from '@/domain/bookState'
import { StateIconView } from './icons'

export const FAMILY_PILL: Record<Family, string> = {
  working: 'bg-working-tint text-working', ready: 'bg-ready-tint text-ready', onkobo: 'bg-onkobo-tint text-onkobo',
  help: 'bg-help-tint text-help', neutral: 'bg-neutral-tint text-neutral',
}
export const FAMILY_TEXT: Record<Family, string> = {
  working: 'text-working', ready: 'text-ready', onkobo: 'text-onkobo', help: 'text-help', neutral: 'text-ink-2',
}

export function StatusPill({ view, className = '' }: { view: BookView; className?: string }) {
  if (!view.label) return null
  return (
    <span className={`type-meta inline-flex min-h-7 items-center gap-1.5 rounded-full px-2.5 py-1 font-semibold tabular-nums ${FAMILY_PILL[view.family]} ${className}`}>
      {view.icon && <StateIconView name={view.icon} size={13} strokeWidth={2.5} className="shrink-0" />}
      {view.icon === 'check' ? view.label.replace(' ✓', '') : view.label}
    </span>
  )
}

/** The same words without the pill, for the tight space under a cover. */
export function StatusText({ view }: { view: BookView }) {
  if (!view.label) return null
  return <span className={`type-meta block font-semibold tabular-nums ${FAMILY_TEXT[view.family]}`}>{view.label}</span>
}
