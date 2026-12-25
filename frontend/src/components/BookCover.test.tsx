import { fireEvent, render, screen } from '@testing-library/react'
import { NOW } from '../../tests/fixtures/builders'
import { bookState } from '@/domain/bookState'
import { BookCover, coverSource, fitFor } from './BookCover'

const props = { title: 'Fourth Wing', author: 'Rebecca Yarros', sizes: '124px' }

describe('BookCover', () => {
  it('asks our server for three widths and keeps the version', () => {
    const { container } = render(<BookCover {...props} url="/api/covers/w1?v=3" />)
    const img = container.querySelector('img')!
    expect(img).toHaveAttribute('src', '/api/covers/w1?v=3&w=320')
    expect(img.srcset).toBe('/api/covers/w1?v=3&w=160 160w, /api/covers/w1?v=3&w=320 320w, /api/covers/w1?v=3&w=640 640w')
    expect(img).toHaveAttribute('loading', 'lazy')
    expect(img).toHaveAttribute('alt', '')
  })
  it('sets the title in type when there is no cover', () => {
    render(<BookCover {...props} url={null} />)
    expect(screen.getByTestId('typeset-cover')).toHaveTextContent('Fourth WingRebecca Yarros')
  })
  it('sets the title in type when the image fails, and tries again for a new address', () => {
    const { container, rerender } = render(<BookCover {...props} url="/api/covers/w1?v=3" />)
    fireEvent.error(container.querySelector('img')!)
    expect(screen.getByTestId('typeset-cover')).toBeInTheDocument()
    expect(container.querySelector('img')).toBeNull()
    rerender(<BookCover {...props} url="/api/covers/w1?v=4" />)
    expect(container.querySelector('img')).not.toBeNull()
  })
  it('loads nothing from another site', () => {
    expect(coverSource('https://elsewhere.example/a.jpg', 320)).toBeNull()
    expect(coverSource('//elsewhere.example/a.jpg', 320)).toBeNull()
  })
  it('shows square art whole and fills the box with book art', () => {
    expect(fitFor(600, 600)).toBe('contain')
    expect(fitFor(400, 600)).toBe('cover')
    expect(fitFor(433, 600)).toBe('cover')
    const { container } = render(<BookCover {...props} url="/c" />)
    const img = container.querySelector('img')!
    Object.defineProperties(img, { naturalWidth: { value: 500 }, naturalHeight: { value: 500 } })
    fireEvent.load(img)
    expect(img.style.objectFit).toBe('contain')
  })
  it('hangs a ribbon only on a book that is hers', () => {
    const ctx = { now: NOW, lastSyncAt: null, koboSetUp: true }
    const { container, rerender } = render(<BookCover {...props} url={null} view={bookState({ job: null, library: null }, ctx)} />)
    expect(container.querySelector('[data-ribbon]')).toBeNull()
    const pick = { state: 'NEEDS_PICK', actions: [], candidateCount: 2, reasonCode: null } as never
    rerender(<BookCover {...props} url={null} view={bookState({ job: pick, library: null }, ctx)} />)
    expect(container.querySelector('[data-ribbon="pick"]')).toBeInTheDocument()
  })
})
