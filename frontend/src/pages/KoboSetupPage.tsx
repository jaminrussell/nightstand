import { Check, Eye, EyeOff, Laptop } from 'lucide-react'
import { useEffect, useState, type ReactNode } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { useSearchParams } from 'react-router'
import { messageOf } from '@/api/client'
import { rotateToken } from '@/api/mutations'
import { useKobo } from '@/api/queries'
import { APP_NAME } from '@/app/config'
import { latestDevice } from '@/app/live'
import { SETUP_STARTED } from '@/app/Sidebar'
import { Button, ButtonLink } from '@/components/Button'
import { ChipRow, ChipToggle } from '@/components/Chip'
import { CopyButton } from '@/components/CopyButton'
import { LoadError } from '@/components/EmptyState'
import { BackButton, PageHeader } from '@/components/Page'
import { atTime, parseTime } from '@/domain/dates'
import { syncProgress } from '@/domain/setup'
import { serverNow, syncClock, useServerNow } from '@/lib/clock'
import { writeStored } from '@/lib/storage'

const STEPS = ['Plug in', 'Change one line', 'Eject and sync']

export default function KoboSetupPage() {
  const [params, setParams] = useSearchParams()
  const step = Math.min(3, Math.max(1, Number(params.get('step')) || 1))
  const go = (next: number) => setParams({ step: String(next) }, { state: { stepped: true } })
  useEffect(() => {
    if (step >= 2) writeStored(SETUP_STARTED, true)
  }, [step])

  return (
    <div className="mx-auto max-w-[680px]">
      <div className="pt-2"><BackButton fallback="/settings" /></div>
      <PageHeader title="Set up your Kobo" className="pt-1 lg:pt-2" />
      <ComputerNotice />
      <ol aria-label="Steps" className="mt-6 mb-7 grid grid-cols-3 gap-2">
        {STEPS.map((name, i) => {
          const n = i + 1
          return (
            <li key={name}>
              <button type="button" onClick={() => go(n)} aria-current={n === step ? 'step' : undefined} className="press flex min-h-11 w-full flex-col text-left">
                <span className={`block h-1 rounded-full ${n <= step ? 'bg-accent' : 'bg-line'}`} />
                <span className={`type-meta mt-2 block ${n === step ? 'font-bold text-accent' : 'text-ink-2'}`}>{n}. {name}</span>
              </button>
            </li>
          )
        })}
      </ol>
      {step === 1 && <PlugIn onNext={() => go(2)} />}
      {step === 2 && <ChangeLine onNext={() => go(3)} />}
      {step === 3 && <FirstSync onBack={() => go(2)} />}
    </div>
  )
}

/** On a phone, say it first: this needs a computer. She can still read along. */
function ComputerNotice() {
  return (
    <div className="rounded-card bg-sunken p-4 lg:hidden">
      <p className="type-label flex items-start gap-3"><Laptop size={22} aria-hidden="true" className="shrink-0 text-ink-2" />You'll need a computer for about five minutes.</p>
      <p className="type-meta mt-2 text-ink-2">Open this page on the computer, or read along here. You also need the USB cable. You do this only once.</p>
      <div className="mt-3"><CopyButton text={`${window.location.origin}/settings/kobo`} label="Copy link to this page" /></div>
    </div>
  )
}

const Step = ({ title, children }: { title: string; children: ReactNode }) => (
  <section aria-labelledby="step-title"><h2 id="step-title" className="type-title mb-3">{title}</h2>{children}</section>
)
const List = ({ children }: { children: ReactNode }) => <ol className="type-body list-decimal space-y-2.5 pl-5 text-ink marker:font-semibold marker:text-ink-3">{children}</ol>
const Name = ({ children }: { children: ReactNode }) => <b className="font-semibold [overflow-wrap:anywhere]">{children}</b>

function PlugIn({ onNext }: { onNext: () => void }) {
  return (
    <Step title="Plug in your Kobo">
      <List>
        <li>Connect your Kobo to the computer with the USB cable.</li>
        <li>Tap <Name>Connect</Name> on the Kobo.</li>
        <li>A drive called <Name>KOBOeReader</Name> appears on the computer.</li>
      </List>
      <Button className="mt-6" onClick={onNext}>I can see the drive</Button>
    </Step>
  )
}

const onMac = () => /Mac/i.test(navigator.platform)

function ChangeLine({ onNext }: { onNext: () => void }) {
  const [mac, setMac] = useState(onMac)
  return (
    <Step title="Change one line">
      <ChipRow label="Your computer">
        <ChipToggle selected={!mac} onSelect={() => setMac(false)}>Windows</ChipToggle>
        <ChipToggle selected={mac} onSelect={() => setMac(true)}>Mac</ChipToggle>
      </ChipRow>
      <div className="mt-4">
        <List>
          <li>
            Open the drive and show hidden files.{' '}
            {mac ? <>In Finder, press <Name>Cmd + Shift + .</Name> (the full stop key).</> : <>In File Explorer, choose <Name>View</Name>, <Name>Show</Name>, <Name>Hidden items</Name>.</>}
          </li>
          <li>Open the folder <Name>.kobo</Name>, then the folder <Name>Kobo</Name>.</li>
          <li><Name>Make a copy</Name> of the file <Name>Kobo eReader.conf</Name> and keep it safe.</li>
          <li>Open <Name>Kobo eReader.conf</Name> with {mac ? 'TextEdit' : 'Notepad'}.</li>
          <li>Under <Name>[OneStoreServices]</Name>, find the line that starts with <Name>api_endpoint=</Name></li>
          <li>Replace that whole line with this one, even if it already holds another address. Then save.</li>
        </List>
      </div>
      <ConfLine />
      <Button className="mt-6" onClick={onNext}>I changed the line</Button>
      <NewLine />
    </Step>
  )
}

const mask = (line: string) => line.replace(/(\/kobo\/)[^/\s]+/, '$1••••••••••••')

function ConfLine() {
  const kobo = useKobo()
  const [shown, setShown] = useState(false)
  if (!kobo.data) {
    return kobo.isError
      ? <LoadError title="Your line didn't load." error={kobo.error} onRetry={() => void kobo.refetch()} retrying={kobo.isFetching} />
      : <span className="skeleton mt-5 block h-36 rounded-card" aria-hidden="true" />
  }
  const line = kobo.data.confLine
  return (
    <div className="mt-5 rounded-card border border-control bg-card p-4">
      <p className="type-body font-semibold [overflow-wrap:anywhere]" data-testid="conf-line">{shown ? line : mask(line)}</p>
      <div className="mt-3 flex flex-wrap gap-2">
        <CopyButton text={line} label="Copy line" variant="primary" />
        <Button variant="quiet" aria-pressed={shown} icon={shown ? <EyeOff size={17} aria-hidden="true" /> : <Eye size={17} aria-hidden="true" />} onClick={() => setShown(!shown)}>
          {shown ? 'Hide' : 'Show'}
        </Button>
      </div>
      <p className="type-meta mt-2.5 text-ink-3">This line is private to your Kobo.</p>
    </div>
  )
}

function NewLine() {
  const client = useQueryClient()
  const [asking, setAsking] = useState(false)
  const [busy, setBusy] = useState(false)
  const [message, setMessage] = useState<string | null>(null)
  const make = async () => {
    setBusy(true)
    try {
      await rotateToken(client)
      setAsking(false)
      setMessage('Here is your new line. Change the file on your Kobo again.')
    } catch (error) {
      setMessage(messageOf(error))
    } finally {
      setBusy(false)
    }
  }
  return (
    <div className="mt-8 border-t border-line pt-3">
      {asking ? (
        <div role="group" aria-label="Make a new line">
          <p className="type-body">Your Kobo stops syncing until you change the file again.</p>
          <div className="mt-3 flex flex-wrap gap-2">
            <Button variant="danger" onClick={() => void make()} disabled={busy} aria-busy={busy}>Make a new line</Button>
            <Button variant="outline" onClick={() => setAsking(false)}>Keep this line</Button>
          </div>
        </div>
      ) : (
        <Button variant="quiet" className="-ml-4" onClick={() => setAsking(true)}>Make a new line</Button>
      )}
      <p role="status" className="type-meta mt-1 text-ink-2">{message}</p>
    </div>
  )
}

const STARTED = 'nightstand-sync-wait-started'
const POLL = 3000

/** Listens for a sync later than the moment she reached this step, by the server's clock. */
function FirstSync({ onBack }: { onBack: () => void }) {
  const [startedAt, setStartedAt] = useState<number | null>(() => Number(sessionStorage.getItem(STARTED)) || null)
  const kobo = useKobo(POLL)
  const now = useServerNow(POLL)
  const answeredAt = kobo.data?.now ?? null
  const fresh = kobo.isFetchedAfterMount
  useEffect(() => {
    if (startedAt !== null || !fresh) return
    syncClock(answeredAt)
    const start = parseTime(answeredAt) ?? serverNow()
    sessionStorage.setItem(STARTED, String(start))
    setStartedAt(start)
  }, [startedAt, fresh, answeredAt])

  const device = latestDevice(kobo.data?.devices)
  const progress = syncProgress(kobo.data?.devices ?? [], startedAt, now)
  useEffect(() => {
    if (progress === 'done') sessionStorage.removeItem(STARTED)
  }, [progress])
  const syncedAt = progress === 'done' ? device?.lastSyncAt : null
  return (
    <Step title="Eject, restart, then tap Sync">
      <List>
        <li><Name>Eject</Name> the drive on the computer. Then unplug the cable.</li>
        <li><Name>Restart your Kobo once</Name> (hold the power button, choose <Name>Power Off</Name>, then turn it back on) so it refreshes cover settings.</li>
        <li>On the Kobo, check that Wi‑Fi is on.</li>
        <li>On the Home screen, tap the sync icon (two circling arrows) at the top.</li>
      </List>
      <div role="status" className={`mt-6 rounded-card p-5 ${progress === 'done' ? 'bg-onkobo-tint text-onkobo' : 'bg-sunken'}`}>
        {progress === 'done' ? (
          <p className="type-body flex items-start gap-3"><Check size={24} strokeWidth={2.5} aria-hidden="true" className="shrink-0" />
            <span className="font-semibold">Your Kobo is connected to {APP_NAME}. First sync {atTime(syncedAt, now)}.</span>
          </p>
        ) : (
          <p className="type-body flex items-center gap-3 font-semibold">
            <span aria-hidden="true" className="size-2.5 shrink-0 rounded-full bg-accent motion-safe:animate-pulse" />
            {progress === 'seen' ? 'We can see your Kobo. Waiting for the sync to finish.' : 'Waiting for your Kobo…'}
          </p>
        )}
      </div>
      {kobo.isError && <p className="type-meta mt-2 text-help">{messageOf(kobo.error)} We'll keep trying.</p>}
      {progress === 'late' && (
        <div className="mt-5">
          <h3 className="type-label">Nothing yet. Check these:</h3>
          <ul className="type-body mt-2 list-disc space-y-1.5 pl-5 text-ink-2">
            <li>Is Wi‑Fi on?</li>
            <li>Is the line under <Name>[OneStoreServices]</Name>?</li>
            <li>Did you eject before you unplugged?</li>
          </ul>
          <Button variant="outline" className="mt-4" onClick={onBack}>See the line again</Button>
        </div>
      )}
      {progress === 'done' && <ButtonLink to="/" className="mt-6">Find a book</ButtonLink>}
    </Step>
  )
}
