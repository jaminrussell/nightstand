import {
  ArrowDown, Book, Bookmark, BookOpen, Check, Layers, Minus, RefreshCw, Search, type LucideProps,
} from 'lucide-react'
import type { ComponentType } from 'react'
import type { StateIcon } from '@/domain/bookState'

/** A plain exclamation mark. It stays clear at ribbon size. */
const Exclamation = ({ size = 24, strokeWidth = 2, ...rest }: LucideProps) => (
  <svg viewBox="0 0 24 24" width={size} height={size} fill="none" stroke="currentColor" strokeWidth={strokeWidth} strokeLinecap="round" {...rest}>
    <path d="M12 4v10M12 19.5v.01" />
  </svg>
)

const ICONS: Record<StateIcon, ComponentType<LucideProps>> = {
  search: Search, download: ArrowDown, book: Book, sync: RefreshCw, check: Check,
  openBook: BookOpen, stack: Layers, alert: Exclamation, minus: Minus, bookmark: Bookmark,
}
export function StateIconView({ name, ...props }: { name: StateIcon } & LucideProps) {
  const Icon = ICONS[name]
  return <Icon aria-hidden="true" {...props} />
}
