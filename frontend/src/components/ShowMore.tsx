import { useEffect } from 'react'
import { useInView } from '@/hooks/useInView'
import { Button } from './Button'

/** Loads the next page as she reaches it. After an error it waits for a tap. */
export function ShowMore({ onMore, loading, failed }: { onMore: () => void; loading: boolean; failed: boolean }) {
  const [ref, near] = useInView<HTMLDivElement>(false, '600px')
  useEffect(() => {
    if (near && !loading && !failed) onMore()
  }, [near, loading, failed, onMore])
  return (
    <div ref={ref} className="mt-8 flex flex-col items-center gap-2">
      {failed && <p role="alert" className="type-meta text-help">More books didn't load.</p>}
      <Button variant="outline" onClick={onMore} disabled={loading} aria-busy={loading}>{failed ? 'Try again' : loading ? 'Loading more' : 'Show more'}</Button>
    </div>
  )
}
