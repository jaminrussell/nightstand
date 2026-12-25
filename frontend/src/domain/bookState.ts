import { atTime, dayMonth, parseTime, plural } from './dates'
import { explain, type HelpAction } from './reasons'
import type { Job, LibraryBook } from './types'
import { watchdog, type WorkingState } from './watchdog'

/**
 * The one place that turns API data into what she sees. Every pill, ribbon, button and filter
 * uses it. No component reads a raw status.
 */
export type BookStateName =
  | 'none' | 'finding' | 'downloading' | 'preparing' | 'ready' | 'onKobo'
  | 'reading' | 'finished' | 'pick' | 'help' | 'leaving' | 'library'

export type Family = 'working' | 'ready' | 'onkobo' | 'help' | 'neutral'
export type StateIcon = 'search' | 'download' | 'book' | 'sync' | 'check' | 'openBook' | 'stack' | 'alert' | 'minus' | 'bookmark'

export type BookAction =
  | HelpAction | 'send' | 'sendStored' | 'cancel' | 'howToSync' | 'remove' | 'keep' | 'changeFile'

export type Primary =
  | { kind: 'action'; action: BookAction; label: string }
  | { kind: 'progress'; label: string }
  | { kind: 'status'; label: string }

export type BookView = {
  state: BookStateName
  /** Pill text. Null only for `none`. */
  label: string | null
  /** The same state, said inside a sentence: "on your Kobo, 42% read". */
  spoken: string | null
  family: Family
  icon: StateIcon | null
  helper: string | null
  /** Set when the helper should link to the Kobo wizard. */
  helperLinksToSetup: boolean
  /** Whole percent: download progress while downloading, reading progress when reading. */
  percent: number | null
  primary: Primary
  secondary: BookAction[]
  /** Working for longer than the soft limit. */
  slow: boolean
}

export type BookContext = {
  /** Server time in ms. */
  now: number
  lastSyncAt: string | null
  /** False until a Kobo has contacted the server. Null while unknown. */
  koboSetUp: boolean | null
  model?: string | null
}

export type BookInput = { job: Job | null; library: LibraryBook | null }

export const ACTION_LABELS: Record<BookAction, string> = {
  send: 'Send to Kobo',
  sendStored: 'Send to Kobo',
  cancel: 'Cancel',
  howToSync: 'Ready to sync',
  remove: 'Remove from Kobo',
  keep: 'Keep on Kobo',
  pick: 'Pick a copy',
  changeFile: 'Choose a different file',
  upload: 'Upload EPUB',
  retry: 'Try again',
  useAnyway: 'Use this file anyway',
}

const action = (name: BookAction): Primary => ({ kind: 'action', action: name, label: ACTION_LABELS[name] })

type Look = { family: Family; icon: StateIcon | null }
export const LOOKS: Record<BookStateName, Look> = {
  none: { family: 'neutral', icon: null },
  finding: { family: 'working', icon: 'search' },
  downloading: { family: 'working', icon: 'download' },
  preparing: { family: 'working', icon: 'book' },
  ready: { family: 'ready', icon: 'sync' },
  onKobo: { family: 'onkobo', icon: 'check' },
  reading: { family: 'onkobo', icon: 'openBook' },
  finished: { family: 'onkobo', icon: 'check' },
  pick: { family: 'help', icon: 'stack' },
  help: { family: 'help', icon: 'alert' },
  leaving: { family: 'neutral', icon: 'minus' },
  library: { family: 'neutral', icon: 'bookmark' },
}

type Draft = Omit<BookView, 'family' | 'icon' | 'helperLinksToSetup' | 'percent' | 'slow'> &
  Partial<Pick<BookView, 'helperLinksToSetup' | 'percent' | 'slow'>>

const view = (d: Draft): BookView => ({ helperLinksToSetup: false, percent: null, slow: false, ...LOOKS[d.state], ...d })

const WORKING: Record<string, WorkingState> = {
  QUEUED: 'finding', SEARCHING: 'finding', DOWNLOADING: 'downloading', CONVERTING: 'preparing',
}

export function isWorkingJob(state: string): boolean {
  return state in WORKING
}

/** The job is still open: it is working, or it waits for her. */
export function isOpenJob(state: string): boolean {
  return isWorkingJob(state) || state === 'NEEDS_PICK'
}

export function jobPercent(job: Pick<Job, 'progress' | 'bytesDone' | 'bytesTotal'>): number | null {
  const ratio =
    job.progress ?? (job.bytesDone !== null && job.bytesTotal ? job.bytesDone / job.bytesTotal : null)
  if (ratio === null || !Number.isFinite(ratio)) return null
  return Math.min(100, Math.max(0, Math.round(ratio * 100)))
}

export function bookState({ job, library }: BookInput, ctx: BookContext): BookView {
  switch (job?.state) {
    case undefined:
    case null:
      return library ? fromLibrary(library, ctx) : none()
    case 'QUEUED':
    case 'SEARCHING':
    case 'DOWNLOADING':
    case 'CONVERTING':
      return working(job, WORKING[job.state]!, ctx)
    case 'NEEDS_PICK':
      return pick(job)
    case 'FAILED':
      return help(job.reasonCode, job)
    case 'CANCELLED':
      return library ? fromLibrary(library, ctx) : none()
    case 'READY_TO_SYNC':
      return library ? fromLibrary(library, ctx) : ready(job.stateChangedAt, ctx)
    case 'SYNCED_TO_KOBO':
      return library ? fromLibrary(library, ctx) : onKobo(job.stateChangedAt, ctx)
    default:
      return help(null, null) // a state we do not know must never look blank or healthy
  }
}

const none = (): BookView =>
  view({ state: 'none', label: null, spoken: null, helper: null, primary: action('send'), secondary: ['upload'] })

function working(job: Job, state: WorkingState, ctx: BookContext): BookView {
  const level = watchdog(state, job, ctx.now)
  if (level === 'hard') return help('timed_out', null)

  const percent = state === 'downloading' ? jobPercent(job) : null
  const label =
    state === 'finding' ? 'Finding copy…'
    : state === 'preparing' ? 'Preparing for Kobo…'
    : percent === null ? 'Downloading…' : `Downloading… ${percent}%`
  const helper =
    state === 'finding' ? 'Usually takes under a minute' : state === 'preparing' ? 'Almost there' : null
  const spoken = { finding: 'finding a copy', downloading: 'downloading', preparing: 'preparing for your Kobo' }[state]
  const slow = level === 'soft'
  return view({
    state, label, spoken, percent, slow,
    helper: slow ? 'Taking longer than usual' : helper,
    primary: { kind: 'progress', label },
    secondary: slow ? ['pick', 'upload', 'cancel'] : ['cancel'],
  })
}

function pick(job: Job): BookView {
  const n = job.candidateCount
  return view({
    state: 'pick', label: 'Pick a copy', spoken: 'waiting for you to pick a copy',
    helper: n ? `We found ${plural(n, 'possible copy', 'possible copies')}` : explain(job.reasonCode ?? 'low_confidence').message,
    primary: action('pick'),
    secondary: job.actions.includes('cancel') || job.actions.length === 0 ? ['upload', 'cancel'] : ['upload'],
  })
}

function help(code: string | null, job: Job | null): BookView {
  const { message, actions } = explain(code, job)
  return view({
    state: 'help', label: 'Needs your help', spoken: 'needs your help', helper: message,
    primary: action(actions[0]!), secondary: actions.slice(1),
  })
}

/** The Kobo synced after the book was ready, but it did not fetch the file. */
export function missedSync(readyAt: string | null, lastSyncAt: string | null): boolean {
  const synced = parseTime(lastSyncAt)
  const since = parseTime(readyAt)
  return synced !== null && since !== null && synced > since
}

function ready(readyAt: string | null, ctx: BookContext): BookView {
  const missed = missedSync(readyAt, ctx.lastSyncAt)
  const needsSetup = ctx.koboSetUp === false
  return view({
    state: 'ready', label: 'Ready to sync', spoken: 'ready to sync',
    helper: needsSetup ? 'Set up your Kobo to receive this'
      : missed ? "Your Kobo synced but hasn't downloaded this yet. Tap its cover on the Kobo, or tap Sync again."
      : `Tap Sync on your ${ctx.model || 'Kobo'}`,
    helperLinksToSetup: needsSetup,
    primary: action('howToSync'), secondary: ['remove'],
  })
}

const ON_KOBO: Primary = { kind: 'status', label: 'On your Kobo ✓' }

function onKobo(at: string | null, ctx: BookContext): BookView {
  const when = atTime(at, ctx.now)
  return view({
    state: 'onKobo', label: 'On your Kobo ✓', spoken: 'on your Kobo',
    helper: when ? `Sent ${when}` : null, primary: ON_KOBO, secondary: ['remove'],
  })
}

function fromLibrary(item: LibraryBook, ctx: BookContext): BookView {
  if (item.koboStatus === 'removing') {
    return view({
      state: 'leaving', label: 'Leaves at next sync', spoken: 'leaves your Kobo at the next sync',
      helper: 'Still in your library', primary: action('keep'), secondary: [],
    })
  }
  if (!item.onKobo || item.koboStatus === 'off') {
    return view({
      state: 'library', label: 'In your library', spoken: 'in your library, not on your Kobo',
      helper: null, primary: action('sendStored'), secondary: ['changeFile'],
    })
  }
  // The Kobo must have fetched the whole file before we say that the book is there.
  const delivered = item.koboStatus === 'sent' || item.koboStatus === 'confirmed'
  if (!delivered) return ready(item.readyAt, ctx)

  const { reading } = item
  if (reading?.status === 'finished') {
    const at = parseTime(reading.updatedAt)
    return view({
      state: 'finished', label: 'Finished', spoken: 'finished',
      helper: at === null ? null : `Finished ${dayMonth(at, ctx.now)}`,
      primary: ON_KOBO, secondary: ['remove'],
    })
  }
  const percent = reading?.status === 'reading' && reading.percent !== null ? Math.round(reading.percent) : 0
  if (percent >= 1) {
    const shown = Math.min(99, percent) // 100% is not "Finished" until the Kobo says so
    return view({
      state: 'reading', label: `${shown}% read`, spoken: `on your Kobo, ${shown}% read`, percent: shown,
      helper: 'As of your last sync', primary: ON_KOBO, secondary: ['remove'],
    })
  }
  return onKobo(item.deliveredAt ?? item.confirmedAt, ctx)
}

/** Which My Kobo filter a state belongs to. */
export type ShelfFilter = 'all' | 'ready' | 'on-kobo' | 'reading' | 'finished'
export function matchesFilter(state: BookStateName, filter: ShelfFilter): boolean {
  switch (filter) {
    case 'all': return true
    case 'ready': return state === 'ready'
    case 'on-kobo': return state === 'onKobo' || state === 'reading' || state === 'finished' || state === 'leaving'
    case 'reading': return state === 'reading'
    case 'finished': return state === 'finished'
  }
}
