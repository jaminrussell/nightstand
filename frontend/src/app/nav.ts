import { Activity, Compass, Search, Settings, Tablet, type LucideIcon } from 'lucide-react'
import type { MouseEvent } from 'react'
import { useLocation } from 'react-router'
import { useActivity } from '@/api/queries'
import { useBooks } from './live'
import { jobToBook, libraryToBook } from '@/api/adapters'
import { useLibrary } from '@/api/queries'
import { useLive } from './live'
import { jobKey, libraryKey, newestByBook } from '@/domain/overlay'
import type { Book } from '@/domain/types'
import { applyWaitingUpdate } from '@/lib/updates'

export type NavItem = { to: string; label: string; icon: LucideIcon }
export const TABS: NavItem[] = [
  { to: '/', label: 'Discover', icon: Compass },
  { to: '/search', label: 'Search', icon: Search },
  { to: '/shelf', label: 'My Kobo', icon: Tablet },
  { to: '/activity', label: 'Activity', icon: Activity },
]
export const SETTINGS: NavItem = { to: '/settings', label: 'Settings', icon: Settings }

export const isCurrent = (to: string, pathname: string) => (to === '/' ? pathname === '/' : pathname.startsWith(to))
export const SEARCH_FIELD_ID = 'search-field'
export const focusSearchField = () => {
  const field = document.getElementById(SEARCH_FIELD_ID) as HTMLInputElement | null
  field?.focus()
  field?.select()
}

/** A tap on the current tab goes to the top. On Search it also goes to the field. */
export function useTabTap() {
  const { pathname } = useLocation()
  return (item: NavItem) => (event: MouseEvent) => {
    if (pathname !== item.to) return applyWaitingUpdate()
    event.preventDefault()
    window.scrollTo({ top: 0 })
    if (item.to === '/search') focusSearchField()
  }
}

/** Everything that is hers, once each, with its live state. */
export function useMyBooks() {
  const active = useActivity().data?.active
  const library = useLibrary().data
  const live = useLive()
  const books = new Map<string, Book>()
  for (const item of library ?? []) books.set(libraryKey(item), libraryToBook(item))
  for (const job of active ? newestByBook(active).values() : []) {
    books.set(jobKey(job), jobToBook(job, live.library?.get(jobKey(job)) ?? null))
  }
  return useBooks([...books.values()])
}

export function useBadges(): Record<string, { count: number; label: string; tone: 'ready' | 'help' } | undefined> {
  const mine = useMyBooks()
  const ready = mine.filter((b) => b.view.state === 'ready').length
  const help = mine.filter((b) => b.view.state === 'help' || b.view.state === 'pick').length
  return {
    '/shelf': ready ? { count: ready, label: `${ready} ready to sync`, tone: 'ready' } : undefined,
    '/activity': help ? { count: help, label: `${help} ${help === 1 ? 'needs' : 'need'} your help`, tone: 'help' } : undefined,
  }
}
