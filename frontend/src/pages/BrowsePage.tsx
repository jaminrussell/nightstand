import { useCallback } from 'react'
import { useParams } from 'react-router'
import { isNotFound } from '@/api/client'
import { useHome, useShelf } from '@/api/queries'
import { useBooks } from '@/app/live'
import { BookCard } from '@/components/BookCard'
import { BookGrid, GRID_SIZES } from '@/components/BookGrid'
import { ButtonLink } from '@/components/Button'
import { EmptyState, LoadError } from '@/components/EmptyState'
import { BackButton, PageHeader } from '@/components/Page'
import { ShowMore } from '@/components/ShowMore'
import { GridSkeleton, Loading } from '@/components/Skeleton'
import { chipsFrom, shelfTitle } from '@/domain/discover'

export default function BrowsePage() {
  const { slug = '' } = useParams()
  const shelf = useShelf(slug)
  const home = useHome().data
  const { fetchNextPage } = shelf
  const more = useCallback(() => void fetchNextPage(), [fetchNextPage])

  const pages = shelf.data?.pages ?? []
  const unique = new Map(pages.flatMap((p) => p.books).map((b) => [b.id, b]))
  const items = useBooks([...unique.values()])
  const title =
    shelfTitle(slug) ?? pages[0]?.title ?? (home && chipsFrom(home).find((c) => c.key === slug)?.title) ??
    home?.shelves.find((s) => s.key === slug)?.title ?? sentence(slug)
  const discover = <ButtonLink to="/" variant={shelf.isError ? 'outline' : 'primary'}>Go to Discover</ButtonLink>

  return (
    <>
      <div className="pt-2"><BackButton /></div>
      <PageHeader title={title} className="pt-1 lg:pt-3" />
      {shelf.isPending ? (
        <><Loading /><BookGrid label={title}><GridSkeleton /></BookGrid></>
      ) : shelf.isError && items.length === 0 ? (
        isNotFound(shelf.error)
          ? <EmptyState title="There's nothing on this shelf yet." actions={<ButtonLink to="/">Go to Discover</ButtonLink>} />
          : <LoadError title="These books didn't load." error={shelf.error} onRetry={() => void shelf.refetch()} retrying={shelf.isFetching}>{discover}</LoadError>
      ) : items.length === 0 ? (
        <EmptyState title="There's nothing on this shelf yet." actions={discover} />
      ) : (
        <>
          <BookGrid label={title}>
            {items.map(({ book, view }, i) => <li key={book.id}><BookCard book={book} view={view} sizes={GRID_SIZES} priority={i < 6} /></li>)}
          </BookGrid>
          {shelf.hasNextPage && <ShowMore onMore={more} loading={shelf.isFetchingNextPage} failed={shelf.isFetchNextPageError} />}
        </>
      )}
    </>
  )
}
const sentence = (slug: string) => {
  const text = slug.replace(/-/g, ' ')
  return text.charAt(0).toUpperCase() + text.slice(1)
}
