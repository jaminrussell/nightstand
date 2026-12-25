import { ChevronDown } from 'lucide-react'
import { CopyButton } from './CopyButton'

export type Fact = [label: string, value: string | number | null | undefined]

/** Closed by default. This is the one place where raw codes may appear, so readers can share them with the server admin. */
export function TechnicalDetails({ facts }: { facts: Fact[] }) {
  const known = facts.filter(([, v]) => v !== null && v !== undefined && v !== '')
  if (known.length === 0) return null
  return (
    <details className="group">
      <summary className="type-meta flex min-h-11 list-none items-center gap-1.5 text-ink-2 hover:text-ink [&::-webkit-details-marker]:hidden">
        <ChevronDown size={16} aria-hidden="true" className="transition-transform group-open:rotate-180" />
        Technical details
      </summary>
      <div className="rounded-control bg-sunken p-3.5">
        <dl className="type-meta grid grid-cols-[auto_1fr] gap-x-4 gap-y-1.5">
          {known.map(([label, value]) => (
            <div key={label} className="contents">
              <dt className="text-ink-3">{label}</dt>
              <dd className="min-w-0 text-ink [overflow-wrap:anywhere]">{value}</dd>
            </div>
          ))}
        </dl>
        <div className="mt-3"><CopyButton text={known.map(([l, v]) => `${l}: ${v}`).join('\n')} label="Copy details" /></div>
      </div>
    </details>
  )
}
