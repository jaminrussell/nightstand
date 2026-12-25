import { useSyncExternalStore } from 'react'
import { useQuery } from '@tanstack/react-query'
import { isNetworkError } from '@/api/client'
import { keys } from '@/api/keys'

const subscribe = (l: () => void) => {
  window.addEventListener('online', l)
  window.addEventListener('offline', l)
  return () => {
    window.removeEventListener('online', l)
    window.removeEventListener('offline', l)
  }
}

export type Connection = 'ok' | 'offline' | 'unreachable'
/** Reads the activity poll without starting one. */
export function useConnection(): Connection {
  const online = useSyncExternalStore(subscribe, () => navigator.onLine, () => true)
  const { error } = useQuery({ queryKey: keys.activity, enabled: false, queryFn: () => null })
  if (!online) return 'offline'
  return isNetworkError(error) ? 'unreachable' : 'ok'
}
export const WHY_DISABLED = { offline: "You're offline.", unreachable: "Can't reach Nightstand." }
