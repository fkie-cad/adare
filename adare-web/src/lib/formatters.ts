/**
 * Pure utility formatters — no React, no side effects, never throw.
 */

/** An ISO date-time without a zone designator (`Z` or `±hh:mm`), e.g. `2026-01-02T03:04:05.123`. */
const NAIVE_ISO_DATETIME = /^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(:\d{2}(\.\d+)?)?$/

/**
 * Parse a backend timestamp (ISO string, epoch seconds/ms, Date) into a Date, or null if invalid.
 *
 * The backend stores times as naive UTC and sends them without a zone; `new Date()` would read
 * such a string as local time, so it is read as UTC here.
 */
export function parseTimestamp(value: unknown): Date | null {
  let d: Date
  if (value instanceof Date) {
    d = value
  } else if (typeof value === 'number') {
    // Heuristic: epoch-seconds have ~10 digits, epoch-ms ~13 digits
    d = new Date(value < 1e12 ? value * 1000 : value)
  } else if (typeof value === 'string') {
    const s = value.trim()
    if (s === '') return null
    d = new Date(NAIVE_ISO_DATETIME.test(s) ? `${s.replace(' ', 'T')}Z` : s)
  } else {
    return null
  }
  return isNaN(d.getTime()) ? null : d
}

/**
 * Parse an ISO-ish timestamp (string, number, Date, null, undefined) and
 * return a local "YYYY-MM-DD HH:mm" string, or "—" for anything invalid.
 */
export function formatDateTime(value: unknown): string {
  const d = parseTimestamp(value)
  if (!d) return '—'

  const pad = (n: number) => String(n).padStart(2, '0')
  const year = d.getFullYear()
  const month = pad(d.getMonth() + 1)
  const day = pad(d.getDate())
  const hours = pad(d.getHours())
  const minutes = pad(d.getMinutes())
  return `${year}-${month}-${day} ${hours}:${minutes}`
}

/**
 * Return a human-readable relative time string, e.g. "2 minutes ago",
 * "just now", "in 3 days", or "—" for null/undefined/invalid input.
 */
export function formatRelativeTime(value: unknown): string {
  const d = parseTimestamp(value)
  if (!d) return '—'

  const diffMs = Date.now() - d.getTime()
  const relative = (count: number, unit: string) => {
    const text = `${count} ${unit}${count === 1 ? '' : 's'}`
    return diffMs < 0 ? `in ${text}` : `${text} ago`
  }

  const diffSec = Math.round(Math.abs(diffMs) / 1000)
  if (diffSec < 10) return 'just now'
  if (diffSec < 60) return relative(diffSec, 'second')
  const diffMin = Math.round(diffSec / 60)
  if (diffMin < 60) return relative(diffMin, 'minute')
  const diffHr = Math.round(diffMin / 60)
  if (diffHr < 24) return relative(diffHr, 'hour')
  return relative(Math.round(diffHr / 24), 'day')
}

/**
 * Humanize a duration in seconds.
 *   < 60s  → "Xs"        e.g. "45s"
 *   < 1h   → "Xm [Ys]"  e.g. "2m 15s" (seconds omitted if zero: "2m")
 *   ≥ 1h   → "Xh [Ym]"  (minutes omitted if zero: "3h")
 *   invalid → "—"
 */
export function formatDuration(seconds: unknown): string {
  if (seconds == null) return '—'
  const s = typeof seconds === 'number' ? seconds : Number(seconds)
  if (!isFinite(s) || isNaN(s) || s < 0) return '—'

  const totalSec = Math.round(s)
  if (totalSec < 60) return `${totalSec}s`

  const mins = Math.floor(totalSec / 60)
  const secs = totalSec % 60
  if (mins < 60) {
    return secs === 0 ? `${mins}m` : `${mins}m ${secs}s`
  }

  const hours = Math.floor(mins / 60)
  const remMins = mins % 60
  return remMins === 0 ? `${hours}h` : `${hours}h ${remMins}m`
}

/**
 * Format a count with a singular/plural label.
 * e.g. formatCount(3, 'run') → '3 runs'; formatCount(1, 'run') → '1 run'
 * Handles null/undefined → "0 <plural>".
 */
export function formatCount(value: unknown, singular: string, plural?: string): string {
  const n = value == null ? 0 : Number(value)
  const count = isNaN(n) ? 0 : Math.round(n)
  const label = count === 1 ? singular : (plural ?? `${singular}s`)
  return `${count} ${label}`
}

/**
 * Human-readable binary size: 512 B, 3.4 GiB, 1.2 TiB. "—" for null/invalid.
 */
export function formatBytes(value: unknown, digits = 1): string {
  if (value == null) return '—'
  let n = typeof value === 'number' ? value : Number(value)
  if (!isFinite(n) || isNaN(n)) return '—'
  const units = ['B', 'KiB', 'MiB', 'GiB', 'TiB', 'PiB']
  let i = 0
  while (Math.abs(n) >= 1024 && i < units.length - 1) {
    n /= 1024
    i++
  }
  return i === 0 ? `${Math.round(n)} B` : `${n.toFixed(digits)} ${units[i]}`
}

/** A 0–100 percentage, rounded: "42%". */
export function formatPercent(value: unknown): string {
  const n = value == null ? NaN : Number(value)
  return isFinite(n) ? `${Math.round(n)}%` : '—'
}
