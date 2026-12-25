import { readStored, writeStored } from './storage'
import { createStore } from './store'

const KEY = 'nightstand-not-now'
const DAYS_30 = 30 * 24 * 60 * 60 * 1000
const store = createStore<Record<string, number>>(readStored(KEY, {}))
export const useNotNow = store.use

export function hideSuggestion(bookId: string) {
  const now = Date.now()
  const kept = Object.fromEntries(Object.entries(store.get()).filter(([, until]) => until > now))
  store.set({ ...kept, [bookId]: now + DAYS_30 })
  writeStored(KEY, store.get())
}
