import { useState } from 'react'
import type { BookView } from '@/domain/bookState'
import { Ribbon } from './Ribbon'

const WIDTHS = [160, 320, 640]
const TARGET = 2 / 3
const TOLERANCE = 0.12

/** Covers come from our own server only. Any other address counts as missing. */
export function coverSource(url: string | null, width: number): string | null {
  if (!url || !url.startsWith('/') || url.startsWith('//')) return null
  const [path, search = ''] = url.split('?')
  const params = new URLSearchParams(search)
  params.set('w', String(width))
  return `${path}?${params}`
}

/** Near 2:3 art fills the box. Square audiobook-style art is shown whole. */
export const fitFor = (width: number, height: number): 'cover' | 'contain' =>
  width > 0 && height > 0 && Math.abs(width / height / TARGET - 1) > TOLERANCE ? 'contain' : 'cover'

type Props = {
  title: string
  author: string
  url: string | null
  /** The CSS width, for `sizes`: "124px". */
  sizes: string
  view?: BookView
  ribbon?: 'rail' | 'detail'
  priority?: boolean
  /** Only when no text beside the cover names the book. */
  alt?: string
  className?: string
  /** Marks the target of the cover-to-detail transition. */
  hero?: boolean
}

export function BookCover({ title, author, url, sizes, view, ribbon = 'rail', priority, alt = '', className = '', hero }: Props) {
  const [failedUrl, setFailedUrl] = useState<string | null>(null)
  const [fit, setFit] = useState<'cover' | 'contain'>('cover')
  const src = coverSource(url, 320)
  const missing = src === null || failedUrl === url

  return (
    <span className={`relative block aspect-[2/3] ${className}`} data-cover={hero ? 'hero' : ''} style={hero ? { viewTransitionName: 'book-cover' } : undefined}>
      <span className="block size-full overflow-hidden rounded-cover bg-sunken" style={{ boxShadow: 'var(--cover-shadow)' }}>
        {missing ? (
          <TypesetCover title={title} author={author} label={alt} />
        ) : (
          <img
            src={src}
            srcSet={WIDTHS.map((w) => `${coverSource(url, w)} ${w}w`).join(', ')}
            sizes={sizes}
            alt={alt}
            width={320}
            height={480}
            decoding="async"
            loading={priority ? 'eager' : 'lazy'}
            fetchPriority={priority ? 'high' : 'auto'}
            draggable={false}
            onLoad={(e) => setFit(fitFor(e.currentTarget.naturalWidth, e.currentTarget.naturalHeight))}
            onError={() => setFailedUrl(url)}
            className="size-full"
            style={{ objectFit: fit }}
          />
        )}
        <span className="pointer-events-none absolute inset-0 rounded-cover" style={{ boxShadow: 'var(--cover-edge)' }} />
      </span>
      {view && <Ribbon view={view} size={ribbon} />}
    </span>
  )
}

function TypesetCover({ title, author, label }: { title: string; author: string; label: string }) {
  return (
    <span
      {...(label ? { role: 'img', 'aria-label': label } : { 'aria-hidden': true })}
      data-testid="typeset-cover"
      className="@container flex size-full flex-col justify-between bg-sunken p-[9%] pt-[24%] text-left text-ink"
    >
      <span className="line-clamp-5 font-display text-[13cqw] leading-[1.12] font-medium">{title}</span>
      <span className="line-clamp-2 text-[8.5cqw] leading-tight font-medium text-ink-2">{author}</span>
    </span>
  )
}

/** Only one element may hold the transition name, so the tapped cover takes it from the page cover. */
export function markCoverForTransition(link: HTMLElement) {
  document.querySelectorAll<HTMLElement>('[data-cover]').forEach((el) => (el.style.viewTransitionName = 'none'))
  const cover = link.querySelector<HTMLElement>('[data-cover]')
  if (cover) cover.style.viewTransitionName = 'book-cover'
}
