import { safeNext, loginPath } from '@/app/session'
import { fileSize, firstSentences, safeHtml, shortCount } from './format'
import { rejectFile } from './uploads'

const file = (name: string, size = 1000, type = '') => ({ name, size, type })

it('checks a file before it sends it', () => {
  expect(rejectFile(file('Book.epub'))).toBeNull()
  expect(rejectFile(file('Book.kepub.epub'))).toBeNull()
  expect(rejectFile(file('Book.PDF'))).toBe("That's a PDF. This app sends EPUB books.")
  expect(rejectFile(file('Book.mobi'))).toMatch(/isn't an EPUB/)
  expect(rejectFile(file('Book.epub', 0))).toBe('That file is empty.')
  expect(rejectFile(file('Book.epub', 96 * 1024 * 1024))).toBe('That file is over 95 MB.')
})
it('returns only to our own pages after sign-in', () => {
  expect(safeNext('/book/w1?drawer=pick')).toBe('/book/w1?drawer=pick')
  for (const bad of [null, '', 'https://x.test', '//x.test', '/\\x.test', '/login?next=/login']) expect(safeNext(bad)).toBe('/')
  expect(loginPath({ pathname: '/shelf', search: '?show=ready' })).toBe('/login?next=%2Fshelf%3Fshow%3Dready')
})
it('cleans synopsis HTML', () => {
  expect(safeHtml('<p onclick="x()">Hi <a href="javascript:x">you</a><script>x()</script></p><img src=x onerror=x()>')).toBe('<p>Hi you</p>')
  expect(firstSentences('<p>One here. Two “there!”</p><p>Three.</p>', 2)).toBe('One here. Two “there!”')
})
it('writes sizes and counts', () => {
  expect([fileSize(2_516_582), fileSize(11_534_336), fileSize(null), fileSize(2000)]).toEqual(['2.4 MB', '11 MB', null, '2 KB'])
  expect([shortCount(980), shortCount(2100), shortCount(2_143_000), shortCount(45_600)]).toEqual(['980', '2.1K', '2.1M', '45K'])
})
