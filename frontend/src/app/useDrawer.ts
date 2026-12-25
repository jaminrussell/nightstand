import { useCallback } from 'react'
import { useLocation, useNavigate, useSearchParams } from 'react-router'

export type DrawerName = 'pick' | 'upload' | 'sync' | 'remove'
export type DrawerParams = { job?: string; work?: string; item?: string }
const PARAMS = ['drawer', 'job', 'work', 'item'] as const

let returnFocusTo: HTMLElement | null = null
/** The drawer gives focus back to the button that opened it. */
export const takeReturnFocus = () => {
  const el = returnFocusTo
  returnFocusTo = null
  return el?.isConnected ? el : null
}
function rememberFocus() {
  const el = document.activeElement
  if (!(el instanceof HTMLElement)) return
  // A menu item disappears with its menu, so go back to the button of the menu.
  const menu = el.closest('[role="menu"]')
  const trigger = menu?.getAttribute('aria-labelledby')
  returnFocusTo = trigger ? document.getElementById(trigger) : el
}

/** Drawers live in the URL, so that Back closes them. */
export function useDrawer() {
  const [search] = useSearchParams()
  const location = useLocation()
  const navigate = useNavigate()

  const open = useCallback(
    (name: DrawerName, params: DrawerParams = {}) => {
      rememberFocus()
      const next = new URLSearchParams(location.search)
      const replacing = next.has('drawer')
      PARAMS.forEach((p) => next.delete(p))
      next.set('drawer', name)
      for (const [k, v] of Object.entries(params)) if (v) next.set(k, v)
      void navigate(
        { search: `?${next}` },
        {
          preventScrollReset: true,
          replace: replacing,
          state: { ...location.state, drawerPushed: replacing ? location.state?.drawerPushed : true },
        },
      )
    },
    [location, navigate],
  )

  const close = useCallback(() => {
    if (location.state?.drawerPushed) return void navigate(-1)
    const next = new URLSearchParams(location.search)
    PARAMS.forEach((p) => next.delete(p))
    void navigate({ search: next.size ? `?${next}` : '' }, { replace: true, preventScrollReset: true })
  }, [location, navigate])

  const name = search.get('drawer') as DrawerName | null
  return {
    name,
    job: search.get('job'),
    work: search.get('work'),
    item: search.get('item') ? Number(search.get('item')) : null,
    open,
    close,
  }
}
