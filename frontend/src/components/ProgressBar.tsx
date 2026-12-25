export function ProgressBar({ percent, label, tone = 'onkobo' }: { percent: number; label: string; tone?: 'onkobo' | 'working' }) {
  return (
    <span role="progressbar" aria-label={label} aria-valuenow={percent} aria-valuemin={0} aria-valuemax={100} className="block h-1 overflow-hidden rounded-full bg-line">
      <span className={`block h-full rounded-full ${tone === 'onkobo' ? 'bg-onkobo' : 'bg-working'}`} style={{ width: `${percent}%` }} />
    </span>
  )
}
