import { registerSW } from 'virtual:pwa-register'
import { isUploading } from './uploads'

let waiting = false
let apply: ((reload?: boolean) => Promise<void>) | null = null

export function startServiceWorker() {
  apply = registerSW({
    onNeedRefresh: () => {
      waiting = true
    },
    onRegisteredSW: (_url, registration) => {
      if (registration) setInterval(() => void registration.update().catch(() => {}), 60 * 60 * 1000)
    },
  })
}

/** Called on a tab change only. A reload must never interrupt an upload or an open drawer. */
export function applyWaitingUpdate() {
  if (!waiting || isUploading() || new URLSearchParams(location.search).has('drawer')) return
  waiting = false
  void apply?.(true)
}
