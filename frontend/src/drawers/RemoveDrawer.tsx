import { useState } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { messageOf } from '@/api/client'
import { setOnKobo } from '@/api/mutations'
import { Button } from '@/components/Button'
import { Drawer } from '@/components/Drawer'
import { toast } from '@/lib/toast'
import type { DrawerProps } from './DrawerHost'
import { useDrawerBook } from './useDrawerBook'

export function RemoveDrawer({ open, onClose, itemId, workId }: DrawerProps) {
  const client = useQueryClient()
  const { item, book } = useDrawerBook({ itemId, workId })
  const [busy, setBusy] = useState(false)
  const [problem, setProblem] = useState<string | null>(null)
  const id = item?.id ?? itemId
  const title = item?.title ?? book?.title ?? 'This book'

  const remove = async () => {
    if (id === null) return
    setBusy(true)
    setProblem(null)
    try {
      await setOnKobo(client, id, false)
      onClose()
      toast(`${title} leaves your Kobo at the next sync.`, {
        label: 'Undo',
        run: () => void setOnKobo(client, id, true).catch((e) => toast(messageOf(e))),
      })
    } catch (error) {
      setProblem(messageOf(error))
    } finally {
      setBusy(false)
    }
  }
  return (
    <Drawer
      open={open} onClose={onClose} title={`Remove ${title} from your Kobo?`}
      footer={
        <>
          <Button variant="danger" onClick={() => void remove()} disabled={busy || id === null} aria-busy={busy}>Remove from Kobo</Button>
          <Button variant="outline" onClick={onClose}>Keep it</Button>
        </>
      }
    >
      <p className="type-body text-ink-2">It leaves your Kobo at the next sync. It stays in your library, and so does your place in the book.</p>
      {problem && <p role="alert" className="type-label mt-3 text-help">{problem}</p>}
    </Drawer>
  )
}
