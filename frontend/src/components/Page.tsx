import { ChevronLeft } from 'lucide-react'
import { useEffect, type ReactNode } from 'react'
import { useLocation, useNavigate } from 'react-router'
import { APP_NAME } from '@/app/config'

export function usePageTitle(title: string | null | undefined) {
  useEffect(() => {
    document.title = title ? `${title} | ${APP_NAME}` : APP_NAME
  }, [title])
}

/** The h1 takes focus after a route change (AppShell does that). */
export function PageHeader({ title, children, className = '' }: { title: string; children?: ReactNode; className?: string }) {
  usePageTitle(title)
  return (
    <header className={`flex items-center justify-between gap-3 pt-6 pb-3 lg:pt-10 ${className}`}>
      <h1 tabIndex={-1} className="type-display min-w-0">{title}</h1>
      {children}
    </header>
  )
}

/** Goes back when there is somewhere to go, or to a sensible page after a deep link. */
export function BackButton({ fallback = '/', label = 'Back' }: { fallback?: string; label?: string }) {
  const navigate = useNavigate()
  const first = useLocation().key === 'default'
  return (
    <button
      type="button"
      onClick={() => void (first ? navigate(fallback) : navigate(-1))}
      className="press type-label -ml-2.5 inline-flex min-h-11 items-center gap-0.5 rounded-control pr-3 pl-1 text-accent hover:text-accent-press"
    >
      <ChevronLeft size={22} aria-hidden="true" />
      {label}
    </button>
  )
}
