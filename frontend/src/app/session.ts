
/** Only our own paths, so a crafted link cannot send her to another site after sign-in. */
export function safeNext(next: string | null): string {
  if (!next || !next.startsWith('/') || next.startsWith('//') || next.includes('\\')) return '/'
  return /^\/(login|setup)(\/|\?|$)/.test(next) ? '/' : next
}
export function loginPath(from: { pathname: string; search: string }): string {
  const here = `${from.pathname}${from.search}`
  return here === '/' ? '/login' : `/login?next=${encodeURIComponent(here)}`
}
