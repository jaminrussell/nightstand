import { useEffect, useState } from 'react'
import { useDrawer, type DrawerName } from '@/app/useDrawer'
import { HowToSyncDrawer } from './HowToSyncDrawer'
import { PickCopyDrawer } from './PickCopyDrawer'
import { RemoveDrawer } from './RemoveDrawer'
import { UploadDrawer } from './UploadDrawer'

export type DrawerProps = {
  open: boolean; onClose: () => void
  jobId: string | null; workId: string | null; itemId: number | null
}
const DRAWERS = { pick: PickCopyDrawer, upload: UploadDrawer, sync: HowToSyncDrawer, remove: RemoveDrawer }
const isDrawer = (name: string | null): name is DrawerName => name !== null && name in DRAWERS

/** Shows the drawer that the URL names. Keeps the last one while it slides away. */
export function DrawerHost() {
  const { name, job, work, item, close } = useDrawer()
  const open = isDrawer(name)
  const [shown, setShown] = useState<{ name: DrawerName; job: string | null; work: string | null; item: number | null } | null>(null)
  useEffect(() => {
    if (isDrawer(name)) setShown({ name, job, work, item })
  }, [name, job, work, item])

  if (!shown) return null
  const Content = DRAWERS[shown.name]
  return (
    <Content
      key={`${shown.name}:${shown.work}:${shown.item}`}
      open={open} onClose={close} jobId={shown.job} workId={shown.work} itemId={shown.item}
    />
  )
}
