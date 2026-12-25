import { createStore } from './store'

export type ThemeChoice = 'day' | 'evening' | 'system'
const KEY = 'nightstand-theme' // index.html reads this before first paint
const BAR = { day: '#FAF7F2', evening: '#1B1613' }

const read = (): ThemeChoice => {
  try {
    const v = localStorage.getItem(KEY)
    return v === 'evening' || v === 'system' ? v : 'day'
  } catch {
    return 'day'
  }
}
const store = createStore<ThemeChoice>(read())
const prefersDark = () => window.matchMedia?.('(prefers-color-scheme: dark)')

function apply() {
  const choice = store.get()
  const theme = choice === 'evening' || (choice === 'system' && prefersDark()?.matches) ? 'evening' : 'day'
  document.documentElement.dataset.theme = theme
  document.querySelector<HTMLMetaElement>('meta[name="theme-color"]')?.setAttribute('content', BAR[theme])
}

export function setTheme(choice: ThemeChoice) {
  try {
    localStorage.setItem(KEY, choice) // a plain string, because index.html reads it without JSON
  } catch {
    /* The choice then lasts until the page closes. */
  }
  store.set(choice)
  apply()
}
export function watchSystemTheme() {
  apply()
  prefersDark()?.addEventListener('change', apply)
}
export const useTheme = store.use
