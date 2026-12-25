export function fileSize(bytes: number | null): string | null {
  if (!bytes) return null
  if (bytes < 1024 * 1024) return `${Math.max(1, Math.round(bytes / 1024))} KB`
  const mb = bytes / (1024 * 1024)
  return `${mb < 10 ? mb.toFixed(1) : Math.round(mb)} MB`
}
export function shortCount(n: number): string {
  if (n < 1000) return String(n)
  if (n < 1_000_000) return `${trim(n / 1000)}K`
  return `${trim(n / 1_000_000)}M`
}
const trim = (n: number) => (n < 10 ? (Math.floor(n * 10) / 10).toString() : Math.floor(n).toString())

export function languageName(code: string | null): string | null {
  if (!code) return null
  try {
    return new Intl.DisplayNames(['en'], { type: 'language' }).of(code) ?? null
  } catch {
    return code.length > 3 ? code : null
  }
}
export const authorNames = (authors: { name: string }[]) => authors.map((a) => a.name).join(', ')

/** The first sentences of a synopsis as plain text. */
export function firstSentences(html: string | null, count: number): string | null {
  if (!html) return null
  const text = new DOMParser().parseFromString(html.replace(/<(br|\/p)[^>]*>/gi, ' '), 'text/html').body.textContent ?? ''
  const sentences = text.replace(/\s+/g, ' ').trim().match(/[^.!?]+[.!?]+["”’']*(?=\s|$)|[^.!?]+$/g)
  return sentences ? sentences.slice(0, count).join('').trim() : null
}
const SAFE_TAGS = new Set(['P', 'BR', 'B', 'I', 'EM', 'STRONG'])
/** The server already cleans this HTML. A second pass here keeps a mistake there from reaching the page. */
export function safeHtml(html: string): string {
  const doc = new DOMParser().parseFromString(html, 'text/html')
  doc.body.querySelectorAll('script, style, template, iframe, object, noscript').forEach((e) => e.remove())
  for (const el of Array.from(doc.body.querySelectorAll('*'))) {
    if (SAFE_TAGS.has(el.tagName)) for (const a of Array.from(el.attributes)) el.removeAttribute(a.name)
    else el.replaceWith(...Array.from(el.childNodes))
  }
  return doc.body.innerHTML
}
