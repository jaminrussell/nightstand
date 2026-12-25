import type { Job, JobAction } from './types'

/** The API sends a stable code. This file owns the words and the order of the buttons. */
export type HelpAction = 'retry' | 'pick' | 'upload' | 'useAnyway'

type Reason = { message: string; actions: [HelpAction, ...HelpAction[]] }

const FALLBACK: Reason = { message: 'Something went wrong with this book.', actions: ['retry', 'upload'] }
const INTERRUPTED: Reason = { message: 'Nightstand was interrupted before it finished this book.', actions: ['retry', 'upload'] }

const REASONS: Record<string, Reason> = {
  no_match: { message: "We couldn't find a copy of this book.", actions: ['upload', 'retry'] },
  only_wrong_format: {
    message: "We only found audiobooks or files that won't work on a Kobo.",
    actions: ['upload', 'pick'],
  },
  low_confidence: { message: "We found copies, but we're not sure they match.", actions: ['pick', 'upload'] },
  source_down: {
    message: "A book source isn't responding. Your other books are fine.",
    actions: ['retry', 'upload'],
  },
  download_failed: { message: 'The download stopped before it finished.', actions: ['retry', 'pick'] },
  bad_file: { message: "That file was damaged, so we didn't send it.", actions: ['pick', 'upload'] },
  locked_file: {
    message: "This file is copy-protected, so your Kobo can't open it from here.",
    actions: ['pick', 'upload'],
  },
  wrong_book: {
    message: 'That file looks like a different book, so we stopped to check with you.',
    actions: ['pick', 'useAnyway', 'upload'],
  },
  prepare_failed: { message: "We couldn't prepare this file for your Kobo.", actions: ['pick', 'upload'] },
  timed_out: { message: 'This took too long, so we stopped.', actions: ['retry', 'pick'] },
  worker_stalled: { message: 'This got stuck in line, so we stopped it.', actions: ['retry', 'upload'] },
  interrupted: INTERRUPTED,
  disk_full: {
    message: 'Nightstand has run out of room for new books. Let your server admin know, then try again.',
    actions: ['retry'],
  },
}

/** Backend codes that mean the same as a UI code. Lookup ignores case. */
const ALIASES: Record<string, string> = {
  no_copies: 'no_match',
  drm: 'locked_file',
  download_stalled: 'download_failed',
  convert_failed: 'prepare_failed',
  conversion_failed: 'prepare_failed',
  timeout: 'timed_out',
}

export const KNOWN_REASONS = [...Object.keys(REASONS), ...Object.keys(ALIASES)]

export function normalizeReason(code: string | null | undefined): string | null {
  if (!code) return null
  const key = code.trim().toLowerCase().replace(/[\s-]+/g, '_')
  const name = ALIASES[key] ?? key
  return name in REASONS ? name : null
}

export type Explanation = { message: string; actions: HelpAction[] }

const fromJob: Partial<Record<JobAction, HelpAction>> = {
  retry: 'retry', pick: 'pick', upload: 'upload', use_anyway: 'useAnyway',
}

/** The message and buttons for a code, limited to what the server says will work for this job. */
export function explain(
  code: string | null | undefined,
  job?: Pick<Job, 'actions' | 'candidateCount' | 'reason'> | null,
): Explanation {
  const name = normalizeReason(code)
  const reason = name ? REASONS[name]! : FALLBACK
  let actions: HelpAction[] = [...reason.actions]
  // The server's text names the book it found inside the file, which is what she needs to decide.
  const message = name === 'wrong_book' && job?.reason ? job.reason : reason.message

  if (job && job.actions.length > 0) {
    const allowed = new Set(job.actions.map((a) => fromJob[a]).filter((a) => a !== undefined))
    allowed.add('upload') // her own file is always a way forward
    actions = actions.filter((a) => allowed.has(a))
    for (const a of allowed) if (!actions.includes(a)) actions.push(a)
  } else if (job && job.candidateCount === 0) {
    actions = actions.filter((a) => a !== 'pick')
  }
  if (actions.length === 0) actions = ['retry', 'upload']
  return { message, actions }
}
