/** Friendly times. All input is ISO 8601 UTC. Output uses the reader's time zone. */

const MONTHS = [
  'January', 'February', 'March', 'April', 'May', 'June',
  'July', 'August', 'September', 'October', 'November', 'December',
]
const MINUTE = 60_000
const HOUR = 60 * MINUTE
const DAY = 24 * HOUR

export function parseTime(iso: string | null | undefined): number | null {
  if (!iso) return null
  const ms = Date.parse(iso)
  return Number.isNaN(ms) ? null : ms
}

/** "4:12 pm" */
export function clockTime(ms: number): string {
  const d = new Date(ms)
  const h = d.getHours()
  return `${h % 12 || 12}:${String(d.getMinutes()).padStart(2, '0')} ${h < 12 ? 'am' : 'pm'}`
}

/** Whole calendar days between two moments, in local time. */
export function calendarDaysBetween(fromMs: number, toMs: number): number {
  const midnight = (ms: number) => {
    const d = new Date(ms)
    return Date.UTC(d.getFullYear(), d.getMonth(), d.getDate())
  }
  return Math.round((midnight(toMs) - midnight(fromMs)) / DAY)
}

/** "12 December", or "12 December 2025" when it is another year. */
export function dayMonth(ms: number, nowMs: number): string {
  const d = new Date(ms)
  const base = `${d.getDate()} ${MONTHS[d.getMonth()]}`
  return d.getFullYear() === new Date(nowMs).getFullYear() ? base : `${base} ${d.getFullYear()}`
}

/** "today at 4:12 pm", "yesterday at 9:40 pm", "12 December at 9:40 pm" */
export function atTime(iso: string | null | undefined, nowMs: number): string | null {
  const ms = parseTime(iso)
  if (ms === null) return null
  const days = calendarDaysBetween(ms, nowMs)
  const day = days <= 0 ? 'today' : days === 1 ? 'yesterday' : dayMonth(ms, nowMs)
  return `${day} at ${clockTime(ms)}`
}

/** "just now", "5 minutes ago", "2 hours ago", "yesterday", "24 days ago" */
export function timeAgo(iso: string | null | undefined, nowMs: number): string | null {
  const ms = parseTime(iso)
  if (ms === null) return null
  const diff = nowMs - ms
  if (diff < MINUTE) return 'just now'
  if (diff < HOUR) return plural(Math.floor(diff / MINUTE), 'minute') + ' ago'
  const days = calendarDaysBetween(ms, nowMs)
  if (diff < 12 * HOUR || days === 0) return plural(Math.floor(diff / HOUR), 'hour') + ' ago'
  return days === 1 ? 'yesterday' : `${plural(days, 'day')} ago`
}

/** A release date can be "2027", "2027-05" or "2027-05-12". Returns "12 May 2027", "May 2027" or "2027". */
export function releaseDay(date: string | null): string | null {
  const m = /^(\d{4})(?:-(\d{2}))?(?:-(\d{2}))?/.exec(date ?? '')
  if (!m) return null
  const month = m[2] ? MONTHS[Number(m[2]) - 1] : undefined
  if (!month) return m[1]!
  return m[3] ? `${Number(m[3])} ${month} ${m[1]}` : `${month} ${m[1]}`
}

/** True only when we know that the book is not out yet. */
export function isUnreleased(book: { releaseDate: string | null; year: number | null }, nowMs: number): boolean {
  const now = new Date(nowMs)
  const m = /^(\d{4})(?:-(\d{2}))?(?:-(\d{2}))?/.exec(book.releaseDate ?? '')
  if (m) {
    const today = [now.getFullYear(), now.getMonth() + 1, now.getDate()]
    const parts = [m[1], m[2], m[3]]
    for (let i = 0; i < 3; i++) {
      if (!parts[i]) return false
      const difference = Number(parts[i]) - today[i]!
      if (difference !== 0) return difference > 0
    }
    return false
  }
  return book.year !== null && book.year > now.getFullYear()
}

export function plural(n: number, one: string, many = `${one}s`): string {
  return `${n.toLocaleString('en')} ${n === 1 ? one : many}`
}
