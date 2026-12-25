import { createStore } from './store'

export type Toast = { id: number; message: string; action?: { label: string; run: () => void } }
const store = createStore<Toast | null>(null)
let nextId = 1

/** One at a time. A toast confirms; it is never the only place a problem shows. */
export function toast(message: string, action?: Toast['action']) {
  store.set({ id: nextId++, message, action })
}
export const dismissToast = (id: number) => store.set((t) => (t?.id === id ? null : t))
export const useToast = store.use

/** Spoken state changes, for a polite live region. */
const spoken = createStore('')
export const announce = (message: string) => spoken.set(message)
export const useAnnouncement = spoken.use
