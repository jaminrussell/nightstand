import { useId, useState, type ReactNode } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { useNavigate } from 'react-router'
import type { SourceHealth } from '@/api/adapters'
import { ApiError, messageOf } from '@/api/client'
import { checkSources, signOut } from '@/api/mutations'
import { useKobo, useSession, useSystem } from '@/api/queries'
import { APP_NAME, APP_VERSION, DEFAULT_KOBO_MODEL } from '@/app/config'
import { latestDevice } from '@/app/live'
import { forgetEverything } from '@/app/providers'
import { SETUP_STARTED } from '@/app/Sidebar'
import { Button, ButtonLink } from '@/components/Button'
import { PageHeader } from '@/components/Page'
import { Loading } from '@/components/Skeleton'
import { TechnicalDetails } from '@/components/TechnicalDetails'
import { timeAgo } from '@/domain/dates'
import { deviceLine } from '@/domain/device'
import { serverNow } from '@/lib/clock'
import { isAppleMobile, isInstalled, promptInstall, useInstallPrompt } from '@/lib/install'
import { readStored } from '@/lib/storage'
import { setTheme, useTheme, type ThemeChoice } from '@/lib/theme'

export default function SettingsPage() {
  return (
    <div className="mx-auto max-w-[720px]">
      <PageHeader title="Settings" />
      <KoboSection />
      <SourcesSection />
      <AppearanceSection />
      <InstallSection />
      <AccountSection />
    </div>
  )
}

function Section({ title, children, action }: { title: string; children: ReactNode; action?: ReactNode }) {
  const id = useId()
  return (
    <section aria-labelledby={id} className="border-t border-line py-6 first-of-type:border-0">
      <div className="mb-2 flex min-h-11 items-center justify-between gap-3">
        <h2 id={id} className="type-section">{title}</h2>
        {action}
      </div>
      {children}
    </section>
  )
}

function KoboSection() {
  const kobo = useKobo()
  const device = latestDevice(kobo.data?.devices)
  const line = kobo.data && deviceLine(device, readStored(SETUP_STARTED, false), serverNow())
  return (
    <Section title="Your Kobo" action={<ButtonLink to="/settings/kobo" variant={device ? 'outline' : 'primary'}>{device ? 'Set up again' : 'Set up'}</ButtonLink>}>
      <p className="type-label">{device?.model ?? DEFAULT_KOBO_MODEL}</p>
      <p className="type-body mt-0.5 text-ink-2">
        {line ? (line.kind === 'none' ? 'Not set up yet' : line.text) : kobo.isError ? messageOf(kobo.error) : ' '}
      </p>
      {device?.firmware && <p className="type-meta mt-0.5 text-ink-3">Software {device.firmware}</p>}
    </Section>
  )
}

/** Her words for each source. A source we do not know keeps its own name. */
const SOURCES: { match: RegExp; name: string; about: string }[] = [
  { match: /shelfmark/i, name: 'Shelfmark', about: 'Main book search' },
  { match: /prowlarr/i, name: 'Prowlarr', about: 'Backup search' },
  { match: /torbox/i, name: 'TorBox', about: 'Backup search' },
  { match: /gutenberg/i, name: 'Project Gutenberg', about: 'Free classics' },
  { match: /standard/i, name: 'Standard Ebooks', about: 'Free classics' },
  { match: /drop/i, name: 'Drop folder', about: 'Files added on the home server' },
]
const SOURCE_STATE = {
  working: { word: 'Working', dot: 'bg-onkobo' },
  trouble: { word: 'Having trouble', dot: 'bg-help' },
  off: { word: 'Not set up', dot: 'bg-control' },
}

function SourcesSection() {
  const client = useQueryClient()
  const admin = useSession().data?.user?.isAdmin ?? false
  const system = useSystem(admin)
  const [checking, setChecking] = useState(false)
  const [problem, setProblem] = useState<string | null>(null)
  if (!admin || (system.error instanceof ApiError && system.error.status === 403)) return null

  const sources = (system.data?.sources ?? []).filter((s) => !/upload/i.test(s.name))
  const down = sources.filter((s) => s.state === 'trouble')
  const check = async () => {
    setChecking(true)
    setProblem(null)
    try {
      await checkSources(client)
    } catch (error) {
      setProblem(messageOf(error))
    } finally {
      setChecking(false)
    }
  }
  return (
    <Section title="Book sources" action={<Button variant="outline" onClick={() => void check()} disabled={checking} aria-busy={checking}>{checking ? 'Checking' : 'Check now'}</Button>}>
      {system.isPending && <><Loading label="Loading sources" /><span className="skeleton block h-24 rounded-control" aria-hidden="true" /></>}
      {system.isError && !system.data && <p className="type-body text-ink-2">The list didn't load. {messageOf(system.error)}</p>}
      {problem && <p role="alert" className="type-meta mb-2 text-help">{problem}</p>}
      {down.length === 1 && sources.some((s) => s.state === 'working') && <p className="type-body mb-2 text-ink-2">Other sources are still working.</p>}
      {system.data && (
        <ul>
          {sources.map((s) => <SourceRow key={s.name} source={s} />)}
          <SourceRow source={{ name: 'Upload', label: null, state: 'working', message: null, checkedAt: null }} about="Always available" />
        </ul>
      )}
      <TechnicalDetails facts={down.map((s): [string, string] => [s.label ?? s.name, s.message ?? 'No reason given'])} />
    </Section>
  )
}

function SourceRow({ source, about }: { source: SourceHealth; about?: string }) {
  const known = SOURCES.find((s) => s.match.test(source.name))
  const state = SOURCE_STATE[source.state]
  const checked = timeAgo(source.checkedAt, serverNow())
  return (
    <li className="flex min-h-14 items-center justify-between gap-4 border-b border-line py-2.5 last:border-0">
      <div className="min-w-0">
        <p className="type-label">{known?.name ?? source.label ?? source.name}</p>
        <p className="type-meta text-ink-2">{about ?? known?.about ?? 'Book search'}</p>
      </div>
      <div className="shrink-0 text-right">
        <p className="type-meta flex items-center justify-end gap-2 font-semibold"><span aria-hidden="true" className={`size-2 rounded-full ${state.dot}`} />{state.word}</p>
        {checked && source.state !== 'off' && <p className="type-meta text-ink-3">Checked {checked}</p>}
      </div>
    </li>
  )
}

const THEMES: { value: ThemeChoice; label: string }[] = [
  { value: 'day', label: 'Day' }, { value: 'evening', label: 'Evening' }, { value: 'system', label: 'Match my phone' },
]
function AppearanceSection() {
  const theme = useTheme()
  return (
    <Section title="Appearance">
      <fieldset>
        <legend className="sr-only">Appearance</legend>
        <div className="grid grid-cols-3 gap-2.5">
          {THEMES.map((t) => (
            <label key={t.value} className={`press flex cursor-pointer flex-col rounded-card border p-2 has-focus-visible:outline-2 has-focus-visible:outline-offset-2 has-focus-visible:outline-accent ${theme === t.value ? 'border-accent ring-1 ring-accent' : 'border-line'}`}>
              <input type="radio" name="theme" value={t.value} checked={theme === t.value} onChange={() => setTheme(t.value)} className="sr-only" />
              <span aria-hidden="true" className="flex h-20 overflow-hidden rounded-control">
                {(t.value === 'system' ? ['day', 'evening'] : [t.value]).map((look) => (
                  <span key={look} data-theme={look} className="theme-sample flex flex-1 items-end gap-1.5 bg-paper p-2.5">
                    <span className="h-11 w-7 rounded-[2px] bg-line" />
                    <span className="flex-1 space-y-1.5 pb-1"><span className="block h-1 rounded-full bg-ink" /><span className="block h-1 w-2/3 rounded-full bg-accent" /></span>
                  </span>
                ))}
              </span>
              <span className={`type-meta flex min-h-9 items-center justify-center pt-1.5 text-center font-semibold ${theme === t.value ? 'text-accent' : 'text-ink-2'}`}>{t.label}</span>
            </label>
          ))}
        </div>
      </fieldset>
    </Section>
  )
}

function InstallSection() {
  const prompt = useInstallPrompt()
  if (isInstalled()) return null
  return (
    <Section title="Install on your phone" action={prompt && <Button onClick={() => void promptInstall()}>Install</Button>}>
      {isAppleMobile() ? (
        <ol className="type-body list-decimal space-y-1.5 pl-5 text-ink-2">
          <li>In Safari, tap the Share button.</li>
          <li>Tap <b className="font-semibold text-ink">Add to Home Screen</b>, then <b className="font-semibold text-ink">Add</b>.</li>
          <li>Open {APP_NAME} from your home screen and sign in once more.</li>
        </ol>
      ) : (
        <p className="type-body text-ink-2">
          {prompt ? `Put ${APP_NAME} on your home screen, like any other app.` : `Open ${APP_NAME} on your phone. In Chrome, open the menu and tap Add to home screen. On an iPhone, use Share in Safari, then Add to Home Screen.`}
        </p>
      )}
    </Section>
  )
}

function AccountSection() {
  const session = useSession().data
  const navigate = useNavigate()
  const [problem, setProblem] = useState<string | null>(null)
  const leave = async () => {
    setProblem(null)
    try {
      await signOut()
      await navigate('/login', { replace: true })
      await forgetEverything()
    } catch (error) {
      setProblem(messageOf(error))
    }
  }
  return (
    <Section title={session?.user ? `Signed in as ${session.user.name}` : 'Account'} action={session?.authMode === 'pin' && <Button variant="outline" onClick={() => void leave()}>Sign out</Button>}>
      {problem && <p role="alert" className="type-meta text-help">{problem}</p>}
      <p className="type-meta text-ink-3">{APP_NAME} {APP_VERSION}</p>
    </Section>
  )
}
