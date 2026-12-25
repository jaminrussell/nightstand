import { useEffect } from 'react'
import { dismissToast, useAnnouncement, useToast } from '@/lib/toast'

export function ToastRegion() {
  const toast = useToast()
  const spoken = useAnnouncement()
  useEffect(() => {
    if (!toast) return
    const id = setTimeout(() => dismissToast(toast.id), 5000)
    return () => clearTimeout(id)
  }, [toast])
  return (
    <>
      <div role="status" className="pointer-events-none fixed inset-x-0 bottom-[calc(4.75rem+env(safe-area-inset-bottom))] z-60 flex justify-center px-4 md:bottom-6">
        {toast && (
          <div key={toast.id} className="toast-in pointer-events-auto flex min-h-13 max-w-md items-center gap-2 rounded-control bg-ink py-1.5 pr-1.5 pl-4 text-paper">
            <p className="type-label flex-1 py-2 pr-2 font-medium">{toast.message}</p>
            {toast.action && (
              <button
                type="button"
                className="press type-label min-h-11 shrink-0 rounded-lg px-3 font-bold underline underline-offset-3"
                onClick={() => {
                  toast.action?.run()
                  dismissToast(toast.id)
                }}
              >
                {toast.action.label}
              </button>
            )}
          </div>
        )}
      </div>
      <div aria-live="polite" className="sr-only">{spoken}</div>
    </>
  )
}
