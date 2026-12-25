import { parseTime } from './dates'
import type { KoboDevice } from './types'

export type SyncProgress = 'waiting' | 'seen' | 'late' | 'done'
const LATE_AFTER = 3 * 60 * 1000

export function syncProgress(devices: KoboDevice[], startedAt: number | null, now: number): SyncProgress {
  if (startedAt === null) return 'waiting'
  const after = (iso: string | null) => (parseTime(iso) ?? 0) > startedAt
  if (devices.some((d) => after(d.lastSyncAt) && d.lastSyncOk !== false)) return 'done'
  if (devices.some((d) => after(d.lastContactAt))) return 'seen'
  return now - startedAt >= LATE_AFTER ? 'late' : 'waiting'
}
