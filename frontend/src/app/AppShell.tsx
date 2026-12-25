import { CloudOff } from 'lucide-react'
import { lazy, Suspense, useEffect, useRef, useState } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { Navigate, Outlet, ScrollRestoration, useLocation, useNavigate } from 'react-router'
import { setUnauthorizedHandler } from '@/api/client'
import { keys } from '@/api/keys'
import { useSession } from '@/api/queries'
import { ToastRegion } from '@/components/Toast'
import { useConnection } from '@/lib/connection'
import { LiveProvider } from './live'
import { focusSearchField } from './nav'
import { loginPath } from './session'
import { Sidebar } from './Sidebar'
import { TabBar } from './TabBar'

const loadDrawers = () => import('@/drawers/DrawerHost')
const DrawerHost = lazy(() => loadDrawers().then((m) => ({ default: m.DrawerHost })))

/** Checks who is here before any page asks for data. */
export function AppShell() {
  const session = useSession()
  const location = useLocation()
  const navigate = useNavigate()
  const client = useQueryClient()

  const here = useRef(location)
  here.current = location
  useEffect(() => {
    setUnauthorizedHandler(() => {
      client.removeQueries({ queryKey: keys.session })
      void navigate(loginPath(here.current), { replace: true })
    })
    return () => setUnauthorizedHandler(() => {})
  }, [client, navigate])

  // Wait only for the first answer. If the server is away, show what the phone has saved.
  if (session.isPending) return <div className="min-h-dvh bg-paper" />
  if (session.data && !session.data.user) {
    return <Navigate to={session.data.needsSetup ? '/setup' : loginPath(location)} replace />
  }
  return (
    <LiveProvider>
      <Frame />
    </LiveProvider>
  )
}

function Frame() {
  const location = useLocation()
  const navigate = useNavigate()
  const main = useRef<HTMLElement>(null)
  const lastPath = useRef(location.pathname)

  // A new page starts at its heading. The search field keeps focus if the page took it.
  useEffect(() => {
    if (lastPath.current === location.pathname) return
    lastPath.current = location.pathname
    if (document.activeElement instanceof HTMLInputElement) return
    const target = main.current?.querySelector<HTMLElement>('h1') ?? main.current
    target?.focus({ preventScroll: true })
  }, [location.pathname])

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== '/' || e.ctrlKey || e.metaKey || e.altKey) return
      const el = e.target as HTMLElement
      if (el.closest('input, textarea, select, [contenteditable], [role="dialog"]')) return
      e.preventDefault()
      if (location.pathname === '/search') focusSearchField()
      else void navigate('/search', { state: { focus: true } })
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [location.pathname, navigate])

  return (
    <>
      <a href="#main" className="type-label sr-only z-60 rounded-control bg-accent px-4 py-3 text-on-accent focus:not-sr-only focus:fixed focus:top-3 focus:left-3">
        Skip to content
      </a>
      <div className="flex min-h-dvh pt-[env(safe-area-inset-top)] pr-[env(safe-area-inset-right)] pl-[env(safe-area-inset-left)]">
        <Sidebar />
        <div className="min-w-0 flex-1">
          <ConnectionBanner />
          <main ref={main} id="main" tabIndex={-1} className="gutter mx-auto max-w-[1440px] pb-[calc(6rem+env(safe-area-inset-bottom))] md:pb-16">
            <Outlet />
          </main>
        </div>
      </div>
      <TabBar />
      <Drawers />
      <ToastRegion />
      <ScrollRestoration />
    </>
  )
}

function ConnectionBanner() {
  const connection = useConnection()
  return (
    <div role="status">
      {connection !== 'ok' && (
        <p className="type-meta gutter flex min-h-11 items-center justify-center gap-2 bg-neutral-tint py-2 text-center text-neutral">
          <CloudOff size={16} aria-hidden="true" className="shrink-0" />
          {connection === 'offline' ? "You're offline. Showing what we saved last time." : "Can't reach Nightstand. Showing what we saved last time."}
        </p>
      )}
    </div>
  )
}

/** Not part of the first load. Comes in when the page is quiet, so the first drawer still opens at once. */
function Drawers() {
  const wanted = new URLSearchParams(useLocation().search).has('drawer')
  const [ready, setReady] = useState(wanted)
  useEffect(() => {
    if (wanted) setReady(true)
    if (ready) return
    const id = setTimeout(() => void loadDrawers().then(() => setReady(true), () => {}), 1500)
    return () => clearTimeout(id)
  }, [wanted, ready])
  return ready ? <Suspense><DrawerHost /></Suspense> : null
}
