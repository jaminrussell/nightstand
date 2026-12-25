import * as Dialog from '@radix-ui/react-dialog'
import { X } from 'lucide-react'
import type { ReactNode } from 'react'
import { takeReturnFocus } from '@/app/useDrawer'

type Props = { open: boolean; onClose: () => void; title: string; description?: ReactNode; children: ReactNode; footer?: ReactNode }

/** A bottom sheet on a phone, a centred dialog from 768 px. Back, Escape and Close all close it. */
export function Drawer({ open, onClose, title, description, children, footer }: Props) {
  return (
    <Dialog.Root open={open} onOpenChange={(next) => !next && onClose()}>
      <Dialog.Portal>
        <Dialog.Overlay className="drawer-scrim fixed inset-0 z-50 bg-scrim" />
        <Dialog.Content
          {...(description ? {} : { 'aria-describedby': undefined })}
          onCloseAutoFocus={(e) => {
            e.preventDefault()
            takeReturnFocus()?.focus({ preventScroll: true })
          }}
          onOpenAutoFocus={(e) => {
            // Focus the panel, not Close, so a screen reader starts at the title.
            e.preventDefault()
            ;(e.currentTarget as HTMLElement).focus()
          }}
          style={{ boxShadow: 'var(--drawer-shadow)' }}
          className="drawer-panel fixed inset-x-0 bottom-0 z-50 flex max-h-[92dvh] flex-col rounded-t-card bg-card outline-none md:inset-x-auto md:bottom-auto md:left-1/2 md:top-1/2 md:max-h-[85dvh] md:w-[520px] md:-translate-x-1/2 md:-translate-y-1/2 md:rounded-card"
        >
          <div className="flex items-start gap-3 px-5 pt-4 md:px-7 md:pt-6">
            <div className="min-w-0 flex-1 pt-1.5">
              <Dialog.Title className="type-title">{title}</Dialog.Title>
              {description && <Dialog.Description className="type-meta mt-1 text-ink-2">{description}</Dialog.Description>}
            </div>
            <Dialog.Close aria-label="Close" className="press -mr-2 flex size-11 shrink-0 items-center justify-center rounded-full text-ink-2 hover:bg-sunken hover:text-ink">
              <X size={22} aria-hidden="true" />
            </Dialog.Close>
          </div>
          <div className="min-h-0 flex-1 overflow-y-auto overscroll-contain px-5 pt-4 pb-5 md:px-7">{children}</div>
          {footer && <div className="flex flex-wrap gap-2.5 border-t border-line px-5 pt-3.5 pb-[calc(.875rem+env(safe-area-inset-bottom))] md:px-7 md:pb-5">{footer}</div>}
          {!footer && <div className="h-[env(safe-area-inset-bottom)] shrink-0" />}
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  )
}
