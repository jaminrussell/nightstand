import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
import { RouterProvider } from 'react-router/dom'
import { Providers } from '@/app/providers'
import { createRouter } from '@/app/router'
import { watchInstallPrompt } from '@/lib/install'
import { watchSystemTheme } from '@/lib/theme'
import { startServiceWorker } from '@/lib/updates'
import './styles/base.css'

watchSystemTheme()
watchInstallPrompt()
startServiceWorker()

createRoot(document.getElementById('root')!).render(
  <StrictMode>
    <Providers>
      <RouterProvider router={createRouter()} />
    </Providers>
  </StrictMode>,
)
