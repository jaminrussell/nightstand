import { atTime } from './dates'
import type { ActivityEvent } from './types'

export type HistoryRow = { jobId: string; title: string; at: string; sentence: [before: string, after: string]; events: ActivityEvent[] }

/** Words around the title. The title goes between them. */
function sentence(state: string): [string, string] {
  switch (state) {
    case 'SYNCED_TO_KOBO': return ['', ' arrived on your Kobo']
    case 'READY_TO_SYNC': return ['', ' was ready to sync']
    case 'CANCELLED': return ['You stopped ', '']
    case 'FAILED': return ['', " didn't work out"]
    case 'NEEDS_PICK': return ['', ' had more than one copy']
    default: return ['You sent for ', '']
  }
}

/** One row for each past book, newest first, with its own events inside. */
export function pastRows(events: ActivityEvent[], openJobs: ReadonlySet<string>, now: number): HistoryRow[] {
  const byJob = new Map<string, ActivityEvent[]>()
  for (const e of events) {
    if (!e.jobId || openJobs.has(e.jobId)) continue
    byJob.set(e.jobId, [...(byJob.get(e.jobId) ?? []), e])
  }
  return [...byJob]
    .map(([jobId, list]) => {
      const sorted = [...list].sort((a, b) => a.at.localeCompare(b.at))
      const last = sorted.at(-1)!
      const [before, after] = sentence(last.state)
      return { jobId, title: last.title, at: last.at, sentence: [before, `${after}, ${atTime(last.at, now) ?? ''}.`] as [string, string], events: sorted }
    })
    .sort((a, b) => b.at.localeCompare(a.at))
}

const EVENT_WORDS: Record<string, string> = {
  QUEUED: 'You sent for it', SEARCHING: 'Looked for a copy', DOWNLOADING: 'Started the download', CONVERTING: 'Got it ready for your Kobo',
  READY_TO_SYNC: 'Ready to sync', SYNCED_TO_KOBO: 'Arrived on your Kobo', NEEDS_PICK: 'Asked you to pick a copy',
  FAILED: 'Stopped, because it needed your help', CANCELLED: 'You stopped it',
}
export const eventWords = (e: ActivityEvent) => EVENT_WORDS[e.state] ?? (e.message || 'Something changed')
