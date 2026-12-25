import type { ReactNode } from 'react'

export const GRID_SIZES = '(min-width: 768px) 160px, 30vw'
/** 3 columns at 390 px, 2 below 360 px, then as many as fit. */
export function BookGrid({ label, children }: { label: string; children: ReactNode }) {
  return (
    <ul aria-label={label} className="grid grid-cols-2 gap-x-3.5 gap-y-6 pt-1 xs:grid-cols-3 md:grid-cols-[repeat(auto-fill,minmax(148px,1fr))] md:gap-x-5 md:gap-y-8">
      {children}
    </ul>
  )
}
