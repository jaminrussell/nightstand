import { useCallback, useSyncExternalStore } from 'react'

export function useMediaQuery(query: string): boolean {
  const subscribe = useCallback(
    (l: () => void) => {
      const list = window.matchMedia(query)
      list.addEventListener('change', l)
      return () => list.removeEventListener('change', l)
    },
    [query],
  )
  return useSyncExternalStore(subscribe, () => window.matchMedia(query).matches, () => false)
}
export const useIsDesktop = () => useMediaQuery('(min-width: 1100px)')
