import * as Menu from '@radix-ui/react-dropdown-menu'
import { Ellipsis } from 'lucide-react'
import { useNavigate } from 'react-router'
import { useBookActions } from '@/app/useBookActions'
import type { BookView } from '@/domain/bookState'
import type { Book } from '@/domain/types'
import { bookHref } from './bookLink'

const item = 'type-label flex min-h-11 cursor-pointer items-center rounded-lg px-3 text-ink outline-none data-highlighted:bg-sunken'

/** Every choice for a book on her shelf, behind a button that she can see. */
export function BookMenu({ book, view }: { book: Book; view: BookView }) {
  const run = useBookActions()
  const navigate = useNavigate()
  const href = bookHref(book)
  const onKobo = ['ready', 'onKobo', 'reading', 'finished'].includes(view.state)
  const delivered = onKobo && view.state !== 'ready'
  return (
    <Menu.Root modal={false}>
      <Menu.Trigger aria-label={`More choices for ${book.title}`} className="press flex size-11 items-center justify-center rounded-full text-ink-2 hover:bg-sunken hover:text-ink">
        <Ellipsis size={20} aria-hidden="true" />
      </Menu.Trigger>
      <Menu.Portal>
        <Menu.Content
          align="end" sideOffset={4} collisionPadding={12}
          className="z-40 min-w-60 rounded-control border border-line bg-card p-1.5" style={{ boxShadow: 'var(--drawer-shadow)' }}
        >
          {onKobo && <Menu.Item className={item} onSelect={() => void run('remove', book)}>Remove from Kobo</Menu.Item>}
          {view.state === 'leaving' && <Menu.Item className={item} onSelect={() => void run('keep', book)}>Keep on Kobo</Menu.Item>}
          {view.state === 'library' && <Menu.Item className={item} onSelect={() => void run('sendStored', book)}>Send to Kobo</Menu.Item>}
          {delivered && <Menu.Item className={item} onSelect={() => void run('resend', book)}>Send to Kobo again</Menu.Item>}
          <Menu.Item className={item} onSelect={() => void run('changeFile', book)}>Choose a different file</Menu.Item>
          {book.library && (
            <Menu.Item asChild className={item}>
              <a href={`/api/library/${book.library.id}/download?format=epub`} download>Download the file</a>
            </Menu.Item>
          )}
          {href && <Menu.Item className={item} onSelect={() => void navigate(href, { state: { book } })}>Book details</Menu.Item>}
        </Menu.Content>
      </Menu.Portal>
    </Menu.Root>
  )
}
