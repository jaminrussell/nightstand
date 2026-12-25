import type { ReactNode } from 'react'
import { Link } from 'react-router'

const base = 'press type-meta inline-flex min-h-11 shrink-0 items-center rounded-full border px-4 font-semibold whitespace-nowrap'
const off = 'border-line bg-card text-ink-2 hover:border-control hover:text-ink'
const on = 'border-accent bg-accent text-on-accent'

export function ChipRow({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div role="group" aria-label={label} className="no-scrollbar bleed flex gap-2 overflow-x-auto overscroll-x-contain py-1">
      {children}
    </div>
  )
}
export const ChipLink = ({ to, children }: { to: string; children: ReactNode }) => (
  <Link to={to} className={`${base} ${off}`}>{children}</Link>
)
export const ChipToggle = ({ selected, onSelect, children }: { selected: boolean; onSelect: () => void; children: ReactNode }) => (
  <button type="button" aria-pressed={selected} onClick={onSelect} className={`${base} ${selected ? on : off}`}>{children}</button>
)
