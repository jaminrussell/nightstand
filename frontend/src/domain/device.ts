import { atTime, calendarDaysBetween, clockTime, parseTime, plural, timeAgo } from './dates'
import type { KoboDevice } from './types'

export type DeviceLine = { kind: 'none' | 'waiting' | 'ok' | 'stale' | 'failed'; text: string }

/** The honest Kobo line. It says when the Kobo last called, never "connected". First match wins. */
export function deviceLine(device: KoboDevice | null, startedSetup: boolean, now: number): DeviceLine {
  if (!device && !startedSetup) return { kind: 'none', text: 'Set up your Kobo' }
  if (!device || (!device.lastSyncAt && device.lastSyncOk !== false)) {
    return { kind: 'waiting', text: "Waiting for your Kobo's first sync" }
  }
  if (device.lastSyncOk === false) {
    const when = parseTime(device.lastContactAt ?? device.lastSyncAt)
    const at = when === null ? '' : calendarDaysBetween(when, now) === 0 ? ` at ${clockTime(when)}` : ` ${atTime(new Date(when).toISOString(), now)}`
    return { kind: 'failed', text: `Your Kobo tried to sync${at} but it didn't finish. Tap Sync again.` }
  }
  const days = calendarDaysBetween(parseTime(device.lastSyncAt)!, now)
  return days <= 14
    ? { kind: 'ok', text: `Last synced ${atTime(device.lastSyncAt, now)}` }
    : { kind: 'stale', text: `Last synced ${plural(days, 'day')} ago. Tap Sync on your Kobo to catch up.` }
}

/** Short form for the sidebar: "last synced 2 hours ago". */
export function deviceSummary(device: KoboDevice | null, startedSetup: boolean, now: number): string {
  const line = deviceLine(device, startedSetup, now)
  switch (line.kind) {
    case 'none': return 'Not set up yet'
    case 'waiting': return 'Waiting for the first sync'
    case 'failed': return "Last sync didn't finish"
    default: return `Last synced ${timeAgo(device!.lastSyncAt, now)}`
  }
}
