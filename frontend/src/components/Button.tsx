import type { ComponentProps, ReactNode } from 'react'
import { Link, type LinkProps } from 'react-router'

type Variant = 'primary' | 'outline' | 'quiet' | 'ready' | 'danger'
const VARIANTS: Record<Variant, string> = {
  primary: 'bg-accent text-on-accent hover:bg-accent-press disabled:opacity-50',
  outline: 'border border-control text-ink hover:bg-sunken disabled:opacity-50',
  quiet: 'text-accent hover:text-accent-press hover:bg-sunken disabled:opacity-50',
  ready: 'bg-ready-tint text-ready',
  danger: 'bg-help-tint text-help disabled:opacity-50',
}
type Look = { variant?: Variant; full?: boolean; icon?: ReactNode }

const look = (variant: Variant, full: boolean, className = '') =>
  `press type-label inline-flex min-h-11 items-center justify-center gap-2 rounded-control px-4 py-2.5 text-center ${VARIANTS[variant]} ${full ? 'w-full' : ''} ${className}`

export function Button({ variant = 'primary', full = false, icon, className, children, ...rest }: Look & ComponentProps<'button'>) {
  return (
    <button type="button" className={look(variant, full, className)} {...rest}>
      {icon}
      {children}
    </button>
  )
}

export function ButtonLink({ variant = 'primary', full = false, icon, className, children, ...rest }: Look & LinkProps & { className?: string }) {
  return (
    <Link className={look(variant, full, className)} {...rest}>
      {icon}
      {children}
    </Link>
  )
}
