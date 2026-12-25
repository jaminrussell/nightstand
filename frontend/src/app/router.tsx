import type { ComponentType } from 'react'
import { createBrowserRouter, type RouteObject } from 'react-router'
import { DiscoverPage } from '@/pages/DiscoverPage'
import { AppShell } from './AppShell'
import { ErrorPage, NotFoundPage } from './ErrorPage'

const page = (load: () => Promise<{ default: ComponentType }>) => async () => ({ Component: (await load()).default })

export const routes: RouteObject[] = [
  {
    ErrorBoundary: ErrorPage,
    HydrateFallback: () => <div className="min-h-dvh bg-paper" />,
    children: [
      { path: '/login', lazy: page(() => import('@/pages/LoginPage')) },
      { path: '/setup', lazy: page(() => import('@/pages/SetupPage')) },
      {
        Component: AppShell,
        children: [
          {
            ErrorBoundary: ErrorPage,
            children: [
              { index: true, Component: DiscoverPage },
              { path: 'browse/:slug', lazy: page(() => import('@/pages/BrowsePage')) },
              { path: 'search', lazy: page(() => import('@/pages/SearchPage')) },
              { path: 'book/:workId', lazy: page(() => import('@/pages/BookPage')) },
              { path: 'series/:seriesId', lazy: page(() => import('@/pages/SeriesPage')) },
              { path: 'author/:authorId', lazy: page(() => import('@/pages/AuthorPage')) },
              { path: 'shelf', lazy: page(() => import('@/pages/MyKoboPage')) },
              { path: 'activity', lazy: page(() => import('@/pages/ActivityPage')) },
              { path: 'settings', lazy: page(() => import('@/pages/SettingsPage')) },
              { path: 'settings/kobo', lazy: page(() => import('@/pages/KoboSetupPage')) },
              { path: '*', Component: NotFoundPage },
            ],
          },
        ],
      },
    ],
  },
]
export const createRouter = () => createBrowserRouter(routes)
