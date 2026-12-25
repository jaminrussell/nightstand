import { readStored, writeStored } from './storage'
import { createStore } from './store'

const KEY = 'nightstand-recent-searches'
const MAX = 8
const store = createStore<string[]>(readStored<string[]>(KEY, []))
export const useRecentSearches = store.use
const save = (list: string[]) => {
  store.set(list)
  writeStored(KEY, list)
}
export function rememberSearch(q: string) {
  const text = q.trim()
  if (text.length < 2) return
  save([text, ...store.get().filter((r) => r.toLowerCase() !== text.toLowerCase())].slice(0, MAX))
}
export const forgetSearch = (q: string) => save(store.get().filter((r) => r !== q))
export const forgetSearches = () => save([])
