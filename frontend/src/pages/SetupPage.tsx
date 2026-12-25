import { useState } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { Navigate, useNavigate } from 'react-router'
import { ApiError, isNetworkError, messageOf } from '@/api/client'
import { keys } from '@/api/keys'
import { setUp } from '@/api/mutations'
import { useSession } from '@/api/queries'
import { APP_NAME } from '@/app/config'
import { Button } from '@/components/Button'
import { Field, SignInFrame } from '@/components/SignInFrame'

export default function SetupPage() {
  const session = useSession()
  const client = useQueryClient()
  const navigate = useNavigate()
  const [form, setForm] = useState({ code: '', name: '', pin: '', again: '' })
  const [busy, setBusy] = useState(false)
  const [problem, setProblem] = useState<string | null>(null)
  const field = (name: keyof typeof form) => ({
    value: form[name], required: true,
    onChange: (e: React.ChangeEvent<HTMLInputElement>) => setForm({ ...form, [name]: e.target.value }),
  })

  if (session.data?.user && !busy) return <Navigate to="/" replace />
  if (session.data && !session.data.user && !session.data.needsSetup) return <Navigate to="/login" replace />

  const submit = async () => {
    if (!/^\d{6,}$/.test(form.pin)) return setProblem('Use 6 or more digits for the PIN.')
    if (form.pin !== form.again) return setProblem("The two PINs don't match.")
    setBusy(true)
    setProblem(null)
    try {
      const next = await setUp({ setup_code: form.code.trim(), name: form.name.trim(), pin: form.pin })
      client.setQueryData(keys.session, next)
      await navigate(next.user ? '/settings/kobo' : '/login', { replace: true })
    } catch (error) {
      setProblem(
        isNetworkError(error) ? "Can't reach Nightstand. Please try again."
          : error instanceof ApiError && error.code === 'BAD_ORIGIN'
            ? 'Open Nightstand at its configured web address, not a local IP or different hostname.'
          : error instanceof ApiError && (error.status === 401 || error.status === 403) ? "That setup code isn't right."
          : messageOf(error),
      )
    } finally {
      setBusy(false)
    }
  }
  return (
    <SignInFrame title={`Welcome to ${APP_NAME}`} intro="Set it up once for your home. You need the setup code from the server log.">
      <form className="space-y-4" onSubmit={(e) => { e.preventDefault(); void submit() }}>
        <Field label="Setup code" autoComplete="one-time-code" autoCapitalize="none" autoCorrect="off" spellCheck={false} {...field('code')} />
        <Field label="Your name" autoComplete="given-name" {...field('name')} />
        <Field label="Choose a PIN" hint="6 or more digits" type="password" inputMode="numeric" autoComplete="new-password" {...field('pin')} />
        <Field label="PIN again" type="password" inputMode="numeric" autoComplete="new-password" {...field('again')} />
        {problem && <p role="alert" className="type-label text-help">{problem}</p>}
        <Button type="submit" full className="min-h-[50px]" disabled={busy} aria-busy={busy}>Finish setup</Button>
      </form>
    </SignInFrame>
  )
}
