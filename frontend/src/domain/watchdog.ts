import { parseTime } from './dates'

/**
 * Second line of defence. The server owns the real time limits; this makes sure that
 * no working state can look healthy for ever if the server fails to move it.
 * `nowMs` is always server time, so a wrong phone clock cannot trigger it.
 */
export type WorkingState = 'finding' | 'downloading' | 'preparing'
export type WatchdogLevel = 'ok' | 'soft' | 'hard'

const SECOND = 1000
const MINUTE = 60 * SECOND

export const LIMITS: Record<WorkingState, { soft: number; hard: number }> = {
  finding: { soft: 45 * SECOND, hard: 3 * MINUTE },
  downloading: { soft: 60 * SECOND, hard: 10 * MINUTE },
  preparing: { soft: 45 * SECOND, hard: 3 * MINUTE },
}

export function watchdog(
  state: WorkingState,
  times: { stateChangedAt: string | null; progressAt: string | null },
  nowMs: number,
): WatchdogLevel {
  const changed = parseTime(times.stateChangedAt)
  const progress = state === 'downloading' ? parseTime(times.progressAt) : null
  const since = Math.max(changed ?? -Infinity, progress ?? -Infinity)
  if (!Number.isFinite(since)) return 'ok'
  const quiet = nowMs - since
  const { soft, hard } = LIMITS[state]
  return quiet >= hard ? 'hard' : quiet >= soft ? 'soft' : 'ok'
}
