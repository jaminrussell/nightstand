import { QueryClientProvider } from '@tanstack/react-query'
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { createMemoryRouter, RouterProvider, useLocation } from 'react-router'
import { before, book, item, job } from '../../tests/fixtures/builders'
import { createQueryClient } from '@/api/queries'
import { LiveProvider, useBook } from '@/app/live'
import type { Book } from '@/domain/types'
import { PrimaryAction } from './PrimaryAction'

const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })
const apiJob = { id: 'j9', title: 'Fourth Wing', state: 'QUEUED', actions: ['cancel'], work: null, state_changed_at: before(0) }

/** A tiny server. `post` answers POST /api/jobs. */
function serve(post: () => Promise<Response> | Response = () => json(apiJob, 201)) {
  const calls: { method: string; path: string; body: unknown }[] = []
  let sent = false
  vi.stubGlobal('fetch', vi.fn(async (path: string, init: RequestInit = {}) => {
    calls.push({ method: init.method ?? 'GET', path, body: init.body ? JSON.parse(init.body as string) : null })
    if (path === '/api/jobs') {
      const answer = await post()
      sent = answer.ok
      return answer
    }
    if (path === '/api/activity') return json({ now: new Date().toISOString(), active: sent ? [{ ...apiJob, work: { id: 'w1', title: 'Fourth Wing' }, state_changed_at: new Date().toISOString() }] : [], events: [] })
    if (path.startsWith('/api/library')) return json({ items: [], next_cursor: null })
    return json({ api_endpoint: 'x', conf_line: 'x', devices: [{ model: 'Kobo Libra Colour' }] })
  }))
  return calls
}
function Live({ cached }: { cached: Book }) {
  const { book: b, view } = useBook(cached)
  return <><PrimaryAction book={b} view={view} /><output>{useLocation().search}</output></>
}
function show(cached: Book) {
  const router = createMemoryRouter([{ path: '*', element: <LiveProvider><Live cached={cached} /></LiveProvider> }])
  render(<QueryClientProvider client={createQueryClient()}><RouterProvider router={router} /></QueryClientProvider>)
}
afterEach(() => vi.unstubAllGlobals())

describe('PrimaryAction', () => {
  it('sends once for a double tap, and says so at once', async () => {
    let answer = (_: Response) => {}
    const calls = serve(() => new Promise((resolve) => (answer = resolve)))
    show(book())
    const button = screen.getByRole('button', { name: 'Send to Kobo' })
    act(() => {
      button.click()
      button.click()
    })
    expect(await screen.findByRole('button', { name: 'Finding copy…' })).toBeDisabled()
    await act(async () => answer(json(apiJob, 201)))
    const posts = calls.filter((c) => c.method === 'POST')
    expect(posts).toEqual([{ method: 'POST', path: '/api/jobs', body: { work_id: 'w1', mode: 'auto' } }])
    expect(screen.getByRole('button', { name: 'Finding copy…' })).toBeInTheDocument()
  })
  it('goes back and says why when the send fails', async () => {
    serve(() => json({ error: { code: 'X', message: 'The disk is full.', retryable: false, details: {} } }, 507))
    show(book())
    fireEvent.click(screen.getByRole('button', { name: 'Send to Kobo' }))
    expect(await screen.findByRole('alert')).toHaveTextContent('The disk is full.')
    expect(screen.getByRole('button', { name: 'Send to Kobo' })).toBeEnabled()
  })
  it('opens how to sync from Ready to sync', async () => {
    serve()
    show(book({ library: item() }))
    await userEvent.click(screen.getByRole('button', { name: 'Ready to sync' }))
    expect(screen.getByRole('status')).toHaveTextContent('?drawer=sync&item=7&work=w1')
  })
  it('shows On your Kobo as a status, not a button', () => {
    serve()
    show(book({ library: item({ koboStatus: 'sent', deliveredAt: before(60) }) }))
    expect(screen.getByText('On your Kobo')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /On your Kobo/ })).toBeNull()
    expect(screen.getByRole('button', { name: 'Remove from Kobo' })).toBeInTheDocument()
  })
  it('puts the best way forward first when a book needs her', () => {
    serve()
    show(book({ job: job({ state: 'FAILED', reasonCode: 'NO_COPIES', actions: ['retry', 'upload'] }) }))
    expect(screen.getByText("We couldn't find a copy of this book.")).toBeInTheDocument()
    expect(screen.getAllByRole('button').map((b) => b.textContent)).toEqual(['Upload EPUB', 'Try again'])
  })
  it('does not send while offline, and says why', async () => {
    const online = vi.spyOn(navigator, 'onLine', 'get').mockReturnValue(false)
    const calls = serve()
    show(book())
    await waitFor(() => expect(screen.getByRole('button', { name: 'Send to Kobo' })).toBeDisabled())
    expect(screen.getByText("You're offline.")).toBeInTheDocument()
    expect(calls.some((c) => c.method === 'POST')).toBe(false)
    online.mockRestore()
  })
})
