import type { ReactNode } from 'react'
import { isNetworkError } from '@/api/client'
import { Button } from './Button'

export function EmptyState({ title, children, actions }: { title: string; children?: ReactNode; actions?: ReactNode }) {
  return (
    <div className="mx-auto max-w-md py-14 text-center">
      <p className="type-section text-balance">{title}</p>
      {children && <div className="type-body mt-2 text-pretty text-ink-2">{children}</div>}
      {actions && <div className="mt-5 flex flex-wrap justify-center gap-2.5">{actions}</div>}
    </div>
  )
}

/** Something did not load. This never looks like "nothing found". */
export function LoadError({ title, error, onRetry, retrying, children }: {
  title: string; error?: unknown; onRetry: () => void; retrying?: boolean; children?: ReactNode
}) {
  return (
    <EmptyState
      title={title}
      actions={<><Button onClick={onRetry} disabled={retrying} aria-busy={retrying}>Try again</Button>{children}</>}
    >
      {isNetworkError(error) ? "Can't reach Nightstand. Check your connection, then try again." : null}
    </EmptyState>
  )
}
