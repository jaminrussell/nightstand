import { useState } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { Navigate, useNavigate, useSearchParams } from 'react-router'
import { ApiError, isNetworkError, messageOf } from '@/api/client'
import { keys } from '@/api/keys'
import { signIn } from '@/api/mutations'
import { useSession } from '@/api/queries'
import { APP_NAME } from '@/app/config'
import { safeNext } from '@/app/session'
import { Button } from '@/components/Button'
import { LoadError } from '@/components/EmptyState'
import { Loading } from '@/components/Skeleton'
import { Field, SignInFrame } from '@/components/SignInFrame'

const MIN_PIN = 6

function explainSignIn(error: unknown): string {
  if (isNetworkError(error)) return "Can't reach Nightstand. Please try again."
  if (error instanceof ApiError) {
    if (error.code === 'BAD_ORIGIN') {
      return 'Open Nightstand at its configured web address, not a local IP or different hostname.'
    }
    if (error.status === 429 || error.status === 423 || /lock|rate/i.test(error.code ?? '')) return 'Too many tries. Wait a minute, then try again.'
    if (error.status === 401 || error.status === 403) return "That PIN isn't right. Please try again."
  }
  return messageOf(error)
}

export default function LoginPage() {
  const session = useSession()
  const client = useQueryClient()
  const navigate = useNavigate()
  const next = safeNext(useSearchParams()[0].get('next'))
  const [chosen, setChosen] = useState<string | null>(null)
  const [pin, setPin] = useState('')
  const [busy, setBusy] = useState(false)
  const [problem, setProblem] = useState<string | null>(null)

  if (session.isPending) return <div className="min-h-dvh"><Loading /></div>
  if (session.isError) {
    return <SignInFrame title={APP_NAME}><LoadError title={`${APP_NAME} isn't responding.`} error={session.error} onRetry={() => void session.refetch()} retrying={session.isFetching} /></SignInFrame>
  }
  const { user, people, needsSetup, authMode } = session.data
  if (user) return <Navigate to={next} replace />
  if (needsSetup) return <Navigate to="/setup" replace />
  if (authMode !== 'pin') {
    return (
      <SignInFrame title="Please sign in" intro={`${APP_NAME} uses your home sign-in page. Load this page again to open it.`}>
        <Button full onClick={() => window.location.reload()}>Load again</Button>
      </SignInFrame>
    )
  }

  const person = people.length === 1 ? people[0]! : people.find((p) => p.id === chosen)
  const submit = async () => {
    if (!person || busy) return
    setBusy(true)
    setProblem(null)
    try {
      client.setQueryData(keys.session, await signIn(person.id, pin))
      await navigate(next, { replace: true })
    } catch (error) {
      setPin('')
      setProblem(explainSignIn(error))
    } finally {
      setBusy(false)
    }
  }

  if (!person) {
    return (
      <SignInFrame title="Who's reading?">
        <ul className="space-y-2.5">
          {people.map((p) => (
            <li key={p.id}><Button variant="outline" full className="min-h-14 text-base" onClick={() => setChosen(p.id)}>{p.name}</Button></li>
          ))}
        </ul>
      </SignInFrame>
    )
  }
  return (
    <SignInFrame title={`Hello, ${person.name}`} intro="Enter your PIN. This phone remembers you after that.">
      <form className="space-y-4" onSubmit={(e) => { e.preventDefault(); void submit() }}>
        <input type="text" name="username" autoComplete="username" value={person.name} readOnly hidden />
        <Field
          label="PIN" type="password" inputMode="numeric" autoComplete="current-password" autoFocus required
          value={pin} onChange={(e) => setPin(e.target.value)} aria-invalid={problem !== null}
        />
        {problem && <p role="alert" className="type-label text-help">{problem}</p>}
        <Button type="submit" full className="min-h-[50px]" disabled={busy || pin.length < MIN_PIN} aria-busy={busy}>Sign in</Button>
        {people.length > 1 && <Button variant="quiet" full onClick={() => { setChosen(null); setPin(''); setProblem(null) }}>Not {person.name}?</Button>}
      </form>
    </SignInFrame>
  )
}
