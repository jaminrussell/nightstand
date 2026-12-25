import { useEffect } from 'react'
import { useRouteError } from 'react-router'
import { Button, ButtonLink } from '@/components/Button'
import { EmptyState } from '@/components/EmptyState'
import { usePageTitle } from '@/components/Page'
import { TechnicalDetails } from '@/components/TechnicalDetails'

const RELOADED = 'nightstand-reloaded-at'
/** After a new version is deployed, an old page can ask for a file that is gone. One reload fixes that. */
const isMissingChunk = (error: unknown) =>
  error instanceof Error && /dynamically imported module|importing a module script|module script failed/i.test(error.message)

export function ErrorPage() {
  const error = useRouteError()
  usePageTitle('Something went wrong')
  useEffect(() => {
    if (!isMissingChunk(error) || !navigator.onLine) return
    const last = Number(sessionStorage.getItem(RELOADED) ?? 0)
    if (Date.now() - last < 60_000) return
    sessionStorage.setItem(RELOADED, String(Date.now()))
    window.location.reload()
  }, [error])
  return (
    <div className="gutter mx-auto max-w-xl pt-10">
      <h1 className="sr-only">Something went wrong</h1>
      <EmptyState
        title="This page didn't open."
        actions={<><Button onClick={() => window.location.reload()}>Try again</Button><ButtonLink to="/" reloadDocument variant="outline">Go to Discover</ButtonLink></>}
      >
        Your books are safe.
      </EmptyState>
      <TechnicalDetails facts={[['Error', error instanceof Error ? error.message : String(error)], ['Page', window.location.pathname]]} />
    </div>
  )
}
export function NotFoundPage() {
  usePageTitle('Page not found')
  return (
    <>
      <h1 className="sr-only">Page not found</h1>
      <EmptyState title="There's no page here." actions={<ButtonLink to="/">Go to Discover</ButtonLink>}>The link may be old.</EmptyState>
    </>
  )
}
