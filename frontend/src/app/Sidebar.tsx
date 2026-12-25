import { PanelLeftClose, PanelLeftOpen } from 'lucide-react'
import { useState } from 'react'
import { Link, useLocation } from 'react-router'
import { useKobo } from '@/api/queries'
import { deviceSummary } from '@/domain/device'
import { serverNow } from '@/lib/clock'
import { readStored, writeStored } from '@/lib/storage'
import { APP_NAME, DEFAULT_KOBO_MODEL } from './config'
import { latestDevice } from './live'
import { isCurrent, SETTINGS, TABS, useBadges, useTabTap, type NavItem } from './nav'
import { Badge } from './TabBar'

export const SETUP_STARTED = 'nightstand-kobo-setup-started'

/** A 76 px rail on tablets. From 1100 px a 232 px sidebar that she can collapse. */
export function Sidebar() {
  const { pathname } = useLocation()
  const badges = useBadges()
  const tap = useTabTap()
  const kobo = useKobo()
  const device = latestDevice(kobo.data?.devices)
  const [collapsed, setCollapsed] = useState(() => readStored('nightstand-sidebar-collapsed', false))
  const toggle = () => {
    writeStored('nightstand-sidebar-collapsed', !collapsed)
    setCollapsed(!collapsed)
  }
  // `wide` classes apply only on a desktop with the sidebar open.
  const wide = (classes: string) => (collapsed ? '' : classes)

  const row = (item: NavItem) => {
    const current = isCurrent(item.to, pathname)
    const badge = badges[item.to]
    return (
      <li key={item.to}>
        <Link
          to={item.to} state={item.to === '/search' ? { focus: true } : undefined}
          aria-current={current ? 'page' : undefined} onClick={tap(item)}
          className={`press flex min-h-14 flex-col items-center justify-center gap-1 rounded-control px-1 text-[12px] leading-4 ${wide('lg:min-h-11 lg:flex-row lg:justify-start lg:gap-3 lg:px-3 lg:text-[15px]')} ${current ? 'bg-sunken font-bold text-accent' : 'font-medium text-ink-2 hover:bg-sunken hover:text-ink'}`}
        >
          <span className="relative">
            <item.icon size={22} strokeWidth={current ? 2.25 : 1.75} aria-hidden="true" />
            {badge && <span className={`absolute -top-1.5 left-3.5 ${wide('lg:hidden')}`}><Badge badge={badge} /></span>}
          </span>
          {item.label}
          {badge && <span className={`ml-auto hidden ${wide('lg:block')}`}><Badge badge={badge} /></span>}
        </Link>
      </li>
    )
  }

  return (
    <aside className={`sticky top-0 hidden h-dvh w-19 shrink-0 flex-col border-r border-line px-2 pt-[calc(1.25rem+env(safe-area-inset-top))] pb-4 md:flex ${wide('lg:w-58 lg:px-3')}`}>
      <Link to="/" aria-label={APP_NAME} className={`mb-6 flex min-h-11 items-center justify-center gap-2.5 rounded-control ${wide('lg:justify-start lg:px-2')}`}>
        <img src="/icons/icon.svg" alt="" width={32} height={32} />
        <span className={`hidden font-display text-xl font-medium ${wide('lg:inline')}`}>{APP_NAME}</span>
      </Link>
      <nav aria-label="Main"><ul className="space-y-1">{[...TABS, SETTINGS].map(row)}</ul></nav>
      <div className="mt-auto space-y-2">
        {kobo.data && (
          <Link to={device ? '/shelf' : '/settings/kobo'} className={`hidden rounded-control p-3 hover:bg-sunken ${wide('lg:block')}`}>
            <span className="type-meta block font-semibold text-ink">{device?.model ?? DEFAULT_KOBO_MODEL}</span>
            <span className="type-meta block text-ink-2">{deviceSummary(device, readStored(SETUP_STARTED, false), serverNow())}</span>
          </Link>
        )}
        <button
          type="button" onClick={toggle} aria-label={collapsed ? 'Expand sidebar' : 'Collapse sidebar'}
          className={`press mx-auto hidden size-11 items-center justify-center rounded-control text-ink-3 hover:bg-sunken hover:text-ink lg:flex ${wide('lg:mx-0')}`}
        >
          {collapsed ? <PanelLeftOpen size={20} aria-hidden="true" /> : <PanelLeftClose size={20} aria-hidden="true" />}
        </button>
      </div>
    </aside>
  )
}
