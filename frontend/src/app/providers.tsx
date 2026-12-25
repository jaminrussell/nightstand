import { del, get, set } from 'idb-keyval'
import { createAsyncStoragePersister } from '@tanstack/query-async-storage-persister'
import { PersistQueryClientProvider } from '@tanstack/react-query-persist-client'
import type { ReactNode } from 'react'
import { keys } from '@/api/keys'
import { createQueryClient, KEEP_OFFLINE } from '@/api/queries'
import { APP_VERSION } from './config'

export const queryClient = createQueryClient()

const quiet = async <T,>(task: Promise<T>) => task.catch(() => undefined)
const persister = createAsyncStoragePersister({
  key: 'nightstand-cache',
  throttleTime: 2000,
  storage: {
    getItem: async (key: string) => (await quiet(get<string>(key))) ?? null,
    setItem: (key: string, value: string) => quiet(set(key, value)),
    removeItem: (key: string) => quiet(del(key)),
  },
})

/** Only the library and Discover stay on the phone. The Kobo line is private, so it does not. */
const KEEP = new Set<unknown>([keys.library[0], keys.home[0]])

export function Providers({ children }: { children: ReactNode }) {
  return (
    <PersistQueryClientProvider
      client={queryClient}
      persistOptions={{
        persister,
        maxAge: KEEP_OFFLINE,
        buster: APP_VERSION,
        dehydrateOptions: { shouldDehydrateQuery: (q) => KEEP.has(q.queryKey[0]) && q.state.data !== undefined },
      }}
    >
      {children}
    </PersistQueryClientProvider>
  )
}

/** Sign-out leaves nothing of hers on a shared phone. */
export async function forgetEverything() {
  queryClient.clear()
  await persister.removeClient()
  if ('caches' in window) await quiet(caches.delete('covers'))
}
