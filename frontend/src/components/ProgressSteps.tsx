import { Check } from 'lucide-react'
import type { BookView } from '@/domain/bookState'

const STEPS = [
  { state: 'finding', label: 'Finding' }, { state: 'downloading', label: 'Downloading' },
  { state: 'preparing', label: 'Preparing' }, { state: 'ready', label: 'Ready' },
] as const

/** A true sequence, so a stepper is right here. */
export function ProgressSteps({ view }: { view: BookView }) {
  const current = STEPS.findIndex((s) => s.state === view.state)
  if (current === -1 || view.state === 'ready') return null
  return (
    <ol aria-label="Progress" className="mt-4 grid grid-cols-4 gap-1.5">
      {STEPS.map((step, i) => (
        <li key={step.state} aria-current={i === current ? 'step' : undefined}>
          <span className={`block h-1 rounded-full ${i < current ? 'bg-working' : i === current ? 'bg-working motion-safe:animate-pulse' : 'bg-line'}`} />
          <span className={`type-meta mt-1.5 flex items-center justify-center gap-1 ${i === current ? 'font-bold text-working' : i < current ? 'text-ink-2' : 'text-ink-3'}`}>
            {i < current && <Check size={12} strokeWidth={3} aria-label="Done:" />}
            {step.label}
          </span>
        </li>
      ))}
    </ol>
  )
}
