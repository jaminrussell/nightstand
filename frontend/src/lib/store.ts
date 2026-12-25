import { useSyncExternalStore } from 'react'

/** A very small store for view state that several screens share. Server state stays in Query. */
export function createStore<T>(initial: T) {
  let value = initial
  const listeners = new Set<() => void>()
  const get = () => value
  const set = (next: T | ((current: T) => T)) => {
    value = typeof next === 'function' ? (next as (current: T) => T)(value) : next
    listeners.forEach((l) => l())
  }
  const subscribe = (l: () => void) => {
    listeners.add(l)
    return () => void listeners.delete(l)
  }
  return { get, set, subscribe, use: () => useSyncExternalStore(subscribe, get, get) }
}
