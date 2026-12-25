import { useEffect, useRef, useState } from 'react'

/** Whether an element is on screen. Starts as `initial` until the browser reports. */
export function useInView<T extends HTMLElement>(initial: boolean, rootMargin = '0px') {
  const ref = useRef<T>(null)
  const [inView, setInView] = useState(initial)
  useEffect(() => {
    const el = ref.current
    if (!el || !('IntersectionObserver' in window)) return
    const observer = new IntersectionObserver(([entry]) => entry && setInView(entry.isIntersecting), { rootMargin })
    observer.observe(el)
    return () => observer.disconnect()
  }, [rootMargin])
  return [ref, inView] as const
}
