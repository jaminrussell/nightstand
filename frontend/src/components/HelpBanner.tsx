import { ChevronRight } from 'lucide-react'
import { Link } from 'react-router'

/** Leads from Discover and My Kobo to the books that wait for her. */
export function HelpBanner({ badge }: { badge?: { count: number } }) {
  if (!badge) return null
  return (
    <Link to="/activity" className="press type-label mb-4 flex min-h-12 items-center gap-2 rounded-control bg-help-tint px-4 py-2 text-help">
      <span className="flex-1">{badge.count === 1 ? '1 book needs your help' : `${badge.count} books need your help`}</span>
      <ChevronRight size={20} aria-hidden="true" />
    </Link>
  )
}
