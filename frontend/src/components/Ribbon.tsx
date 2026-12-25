import { useEffect, useRef, useState } from 'react'
import type { BookView, Family } from '@/domain/bookState'
import { StateIconView } from './icons'

const FILL: Record<Family, string> = {
  working: 'var(--ribbon-working)', ready: 'var(--ribbon-ready)', onkobo: 'var(--ribbon-onkobo)',
  help: 'var(--ribbon-help)', neutral: 'var(--ribbon-neutral)',
}

/**
 * The ribbon bookmark on each cover that is hers. It is a second signal only:
 * the same state always stands as text beside or under the cover.
 */
export function Ribbon({ view, size = 'rail' }: { view: Pick<BookView, 'state' | 'family' | 'icon'>; size?: 'rail' | 'detail' }) {
  const shown = useRef(view.state)
  const [drop, setDrop] = useState(false)
  useEffect(() => {
    if (shown.current === view.state) return
    shown.current = view.state
    setDrop(true)
  }, [view.state])

  if (!view.icon) return null
  const detail = size === 'detail'
  return (
    <span
      aria-hidden="true"
      data-ribbon={view.state}
      className={`pointer-events-none absolute -top-[3px] right-2.5 overflow-hidden ${detail ? 'h-10 w-6' : 'h-[30px] w-[18px]'}`}
    >
      <span
        key={view.state}
        onAnimationEnd={() => setDrop(false)}
        style={{ background: FILL[view.family] }}
        className={`ribbon-shape flex size-full justify-center text-white ${detail ? 'pt-2' : 'pt-1.5'} ${drop ? 'ribbon-drop' : ''}`}
      >
        <StateIconView name={view.icon} size={detail ? 15 : 11} strokeWidth={3} />
      </span>
    </span>
  )
}
