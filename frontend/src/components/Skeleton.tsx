const Line = ({ className }: { className: string }) => <span className={`skeleton block rounded-full ${className}`} />

export const CoverSkeleton = () => <span className="skeleton block aspect-[2/3] rounded-cover" />

export function RailSkeleton() {
  return (
    <div className="mt-9" aria-hidden="true">
      <Line className="h-5 w-40" />
      <div className="mt-4 flex gap-3.5 overflow-hidden lg:gap-5">
        {Array.from({ length: 9 }, (_, i) => (
          <div key={i} className="w-31 shrink-0 lg:w-38">
            <CoverSkeleton />
            <Line className="mt-3 h-3 w-4/5" />
            <Line className="mt-2 h-3 w-3/5" />
          </div>
        ))}
      </div>
    </div>
  )
}
export function GridSkeleton({ count = 12 }: { count?: number }) {
  return Array.from({ length: count }, (_, i) => (
    <li key={i} aria-hidden="true">
      <CoverSkeleton />
      <Line className="mt-3 h-3 w-4/5" />
      <Line className="mt-2 h-3 w-3/5" />
    </li>
  ))
}
export function RowsSkeleton({ count = 6 }: { count?: number }) {
  return (
    <div aria-hidden="true">
      {Array.from({ length: count }, (_, i) => (
        <div key={i} className="flex min-h-26 items-center gap-3.5 border-b border-line py-2">
          <span className="skeleton block aspect-[2/3] w-15 rounded-cover" />
          <div className="flex-1">
            <Line className="h-3.5 w-3/5" />
            <Line className="mt-2.5 h-3 w-2/5" />
          </div>
        </div>
      ))}
    </div>
  )
}
export function DetailSkeleton() {
  return (
    <div aria-hidden="true" className="mx-auto max-w-[1080px] lg:grid lg:grid-cols-[280px_1fr] lg:gap-12">
      <div className="mx-auto w-45 lg:w-full"><CoverSkeleton /></div>
      <div className="mt-5 flex flex-col items-center gap-3 lg:items-start">
        <Line className="h-6 w-56" />
        <Line className="h-4 w-36" />
        <span className="skeleton mt-2 block h-[50px] w-full rounded-control lg:max-w-xs" />
      </div>
    </div>
  )
}
export const Loading = ({ label = 'Loading' }: { label?: string }) => <span role="status" className="sr-only">{label}</span>
