import { useEffect, useState } from 'react'

/** Server time. Each activity answer corrects it, so a wrong phone clock has no effect. */
let skew = 0
export function syncClock(serverIso: string | null) {
  const ms = serverIso ? Date.parse(serverIso) : NaN
  if (!Number.isNaN(ms)) skew = ms - Date.now()
}
export const serverNow = () => Date.now() + skew

/** Server time. Re-renders on a timer, only while something on screen depends on time passing. */
export function useServerNow(everyMs: number | null): number {
  const [, tick] = useState(0)
  useEffect(() => {
    if (everyMs === null) return
    const id = setInterval(() => tick((n) => n + 1), everyMs)
    return () => clearInterval(id)
  }, [everyMs])
  return serverNow()
}
