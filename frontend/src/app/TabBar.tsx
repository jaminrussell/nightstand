import { Link, useLocation } from 'react-router'
import { isCurrent, TABS, useBadges, useTabTap } from './nav'

export const Badge = ({ badge }: { badge: { count: number; label: string; tone: 'ready' | 'help' } }) => (
  <span className="flex h-[18px] min-w-[18px] items-center justify-center rounded-full px-1 text-[11px] leading-none font-bold text-white tabular-nums" style={{ background: `var(--ribbon-${badge.tone})` }}>
    <span aria-hidden="true">{badge.count > 99 ? '99+' : badge.count}</span>
    <span className="sr-only">, {badge.label}</span>
  </span>
)

export function TabBar() {
  const { pathname } = useLocation()
  const badges = useBadges()
  const tap = useTabTap()
  return (
    <nav aria-label="Main" className="fixed inset-x-0 bottom-0 z-40 border-t border-line bg-paper pb-[env(safe-area-inset-bottom)] md:hidden">
      <ul className="flex h-16">
        {TABS.map((tab) => {
          const current = isCurrent(tab.to, pathname)
          const badge = badges[tab.to]
          return (
            <li key={tab.to} className="flex-1">
              <Link
                to={tab.to} state={tab.to === '/search' ? { focus: true } : undefined}
                aria-current={current ? 'page' : undefined} onClick={tap(tab)}
                className={`press flex h-full flex-col items-center justify-center gap-1 text-[12px] leading-4 ${current ? 'font-bold text-accent' : 'font-medium text-ink-2'}`}
              >
                <span className="relative">
                  <tab.icon size={23} strokeWidth={current ? 2.25 : 1.75} fill={current ? 'currentColor' : 'none'} fillOpacity={current ? 0.18 : 0} aria-hidden="true" />
                  {badge && <span className="absolute -top-1.5 left-3.5"><Badge badge={badge} /></span>}
                </span>
                {tab.label}
              </Link>
            </li>
          )
        })}
      </ul>
    </nav>
  )
}
