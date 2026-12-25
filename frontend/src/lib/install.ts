import { createStore } from './store'

type InstallEvent = Event & { prompt: () => Promise<unknown> }
const store = createStore<InstallEvent | null>(null)
export const useInstallPrompt = store.use

/** Chrome fires this once, early. Keep it until Settings asks for it. */
export function watchInstallPrompt() {
  window.addEventListener('beforeinstallprompt', (e) => {
    e.preventDefault()
    store.set(e as InstallEvent)
  })
  window.addEventListener('appinstalled', () => store.set(null))
}
export async function promptInstall() {
  const event = store.get()
  if (!event) return
  await event.prompt()
  store.set(null)
}
export const isInstalled = () =>
  window.matchMedia('(display-mode: standalone)').matches || (navigator as { standalone?: boolean }).standalone === true
export const isAppleMobile = () =>
  /iPhone|iPad|iPod/.test(navigator.userAgent) || (navigator.platform === 'MacIntel' && navigator.maxTouchPoints > 1)
