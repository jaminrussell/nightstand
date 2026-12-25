import { inSeries, NOW } from '../../tests/fixtures/builders'
import { formatPosition, isNovella, nextInSeries, orderSeries, positionValue, seriesBadge, seriesPhrase } from './nextInSeries'
import type { Book } from './types'

const has = (...positions: string[]) => (b: Book) => positions.includes(b.series!.position!)
const next = (books: Book[], ...hers: string[]) => {
  const result = nextInSeries(books, has(...hers), NOW)
  return result.kind === 'book' ? result.book.series!.position : result.kind
}
const five = ['1', '1.5', '2', '3', '10'].map((p) => inSeries(p))

describe('order', () => {
  it('sorts string positions as numbers', () => {
    const { numbered } = orderSeries([...five].reverse())
    expect(numbered.map((b) => b.series!.position)).toEqual(['1', '1.5', '2', '3', '10'])
  })
  it('keeps books without a place apart and by year, and invents no numbers', () => {
    const order = orderSeries([inSeries(null, { title: 'Late', year: 2020 }), inSeries(null, { title: 'Early', year: 2010 }), inSeries('x', { title: 'Odd', year: null })])
    expect(order.orderKnown).toBe(false)
    expect(order.unnumbered.map((b) => b.title)).toEqual(['Early', 'Late', 'Odd'])
  })
  it('reads positions with care', () => {
    expect(positionValue('0')).toBe(0)
    expect(positionValue('')).toBeNull()
    expect(positionValue('one')).toBeNull()
    expect(formatPosition('2.0')).toBe('2')
    expect(isNovella(inSeries('1.5'))).toBe(true)
    expect(isNovella(inSeries('2'))).toBe(false)
  })
})

describe('next book', () => {
  it('starts with book 1, not a prequel or novella', () => {
    expect(next([inSeries('0.5'), inSeries('1'), inSeries('2')])).toBe('1')
  })
  it('follows the last one she has, novellas in their place', () => {
    expect(next(five, '1')).toBe('1.5')
    expect(next(five, '1', '2')).toBe('3')
  })
  it('goes back to a gap when nothing comes after', () => {
    expect(next([inSeries('1'), inSeries('2'), inSeries('3')], '1', '3')).toBe('2')
  })
  it('never offers a book that is not out', () => {
    const books = [inSeries('1'), inSeries('2', { releaseDate: '2027-05-12', year: 2027 })]
    const result = nextInSeries(books, has('1'), NOW)
    expect(result).toMatchObject({ kind: 'complete', upcoming: { title: 'Book 2' } })
  })
  it('says complete, or unknown', () => {
    expect(next([inSeries('1')], '1')).toBe('complete')
    expect(next([inSeries(null, { title: 'A' })])).toBe('unknown')
    expect(next([])).toBe('unknown')
  })
  it('leaves out box sets', () => {
    expect(next([inSeries('1'), inSeries('2', { kind: 'collection' })], '1')).toBe('complete')
  })
  it('names the button', () => {
    expect(nextInSeries(five, has('1', '1.5', '2'), NOW)).toMatchObject({ label: 'Send book 3 to Kobo' })
  })
})

it('writes series lines', () => {
  const series = { id: 's', name: 'The Empyrean', position: '2', total: 5 }
  expect(seriesBadge(series)).toBe('Book 2 of 5 · The Empyrean')
  expect(seriesBadge({ ...series, total: null })).toBe('Book 2 · The Empyrean')
  expect(seriesBadge({ ...series, position: null })).toBe('The Empyrean')
  expect(seriesPhrase(series)).toBe('Book 2 of The Empyrean')
})
