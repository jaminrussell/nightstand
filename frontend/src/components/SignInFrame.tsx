import type { ReactNode } from 'react'
import { usePageTitle } from './Page'

export function SignInFrame({ title, intro, children }: { title: string; intro?: string; children: ReactNode }) {
  usePageTitle(title)
  return (
    <main className="mx-auto flex min-h-dvh max-w-sm flex-col justify-center px-5 pt-[calc(2rem+env(safe-area-inset-top))] pb-[calc(2rem+env(safe-area-inset-bottom))]">
      <img src="/icons/icon.svg" alt="" width={64} height={64} />
      <h1 className="type-display mt-6">{title}</h1>
      {intro && <p className="type-body mt-2 text-ink-2">{intro}</p>}
      <div className="mt-7">{children}</div>
    </main>
  )
}

export function Field({ label, hint, ...input }: { label: string; hint?: string } & React.ComponentProps<'input'>) {
  return (
    <label className="block">
      <span className="type-label block">{label}</span>
      {hint && <span className="type-meta block text-ink-3">{hint}</span>}
      <input className="mt-1.5 h-13 w-full rounded-control border border-control bg-card px-4 text-base text-ink placeholder:text-ink-3" {...input} />
    </label>
  )
}
