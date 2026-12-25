// Run with `npm test` (Node 22.18+ runs the .ts file directly; no test framework needed).
import assert from 'node:assert/strict'
import { readdirSync, readFileSync } from 'node:fs'
import { join, relative } from 'node:path'
import { test } from 'node:test'

import {
  formatBytes,
  formatCount,
  formatDateTime,
  formatDuration,
  formatPercent,
  formatRelativeTime,
  parseTimestamp,
} from '../src/lib/formatters.ts'

const SRC = join(import.meta.dirname, '..', 'src')
const SECOND = 1000
const MINUTE = 60 * SECOND
const HOUR = 60 * MINUTE
const DAY = 24 * HOUR

test('a timestamp without a zone is UTC', () => {
  const utc = Date.UTC(2026, 0, 2, 3, 4, 5)
  for (const value of ['2026-01-02T03:04:05', '2026-01-02 03:04:05', '2026-01-02T03:04:05.000000', '2026-01-02T03:04:05Z']) {
    assert.equal(parseTimestamp(value)?.getTime(), utc, value)
  }
  assert.equal(parseTimestamp('2026-01-02T05:04:05+02:00')?.getTime(), utc)
})

test('epoch seconds and milliseconds are both read', () => {
  assert.equal(parseTimestamp(1767323045)?.getTime(), 1767323045000)
  assert.equal(parseTimestamp(1767323045000)?.getTime(), 1767323045000)
})

test('invalid timestamps show a dash', () => {
  for (const value of [null, undefined, '', '  ', 'soon', NaN, {}]) {
    assert.equal(parseTimestamp(value), null)
    assert.equal(formatDateTime(value), '—')
    assert.equal(formatRelativeTime(value), '—')
  }
})

test('formatDateTime shows local time', () => {
  const d = new Date(2026, 0, 2, 3, 4)
  assert.equal(formatDateTime(d.toISOString()), '2026-01-02 03:04')
})

test('relative times in the past and in the future', (t) => {
  const now = Date.UTC(2026, 0, 10)
  t.mock.timers.enable({ apis: ['Date'], now })
  const cases = [
    [0, 'just now'],
    [9 * SECOND, 'just now'],
    [-9 * SECOND, 'just now'],
    [30 * SECOND, '30 seconds ago'],
    [MINUTE, '1 minute ago'],
    [5 * MINUTE, '5 minutes ago'],
    [HOUR, '1 hour ago'],
    [3 * DAY, '3 days ago'],
    [-30 * SECOND, 'in 30 seconds'],
    [-MINUTE, 'in 1 minute'],
    [-HOUR, 'in 1 hour'],
    [-2 * DAY, 'in 2 days'],
  ]
  for (const [age, expected] of cases) {
    assert.equal(formatRelativeTime(new Date(now - age)), expected)
  }
})

test('durations', () => {
  const cases = [
    [0, '0s'],
    [45, '45s'],
    [59.6, '1m'],
    [135, '2m 15s'],
    [120, '2m'],
    [3 * 3600, '3h'],
    [3 * 3600 + 5 * 60, '3h 5m'],
    ['90', '1m 30s'],
    [null, '—'],
    [-1, '—'],
    ['x', '—'],
  ]
  for (const [seconds, expected] of cases) assert.equal(formatDuration(seconds), expected)
})

test('counts, sizes and percentages', () => {
  assert.equal(formatCount(1, 'run'), '1 run')
  assert.equal(formatCount(null, 'run'), '0 runs')
  assert.equal(formatCount(2, 'entry', 'entries'), '2 entries')
  assert.equal(formatBytes(512), '512 B')
  assert.equal(formatBytes(3.4 * 1024 ** 3), '3.4 GiB')
  assert.equal(formatBytes(null), '—')
  assert.equal(formatPercent(41.6), '42%')
  assert.equal(formatPercent(undefined), '—')
})

test('backend timestamps are only parsed by parseTimestamp', () => {
  // `new Date(run.start_time)` reads a UTC time as local time. The execution log's times are
  // made in the browser, with a zone.
  const own = ['lib/formatters.ts', 'stores/execution-store.ts']
  const direct = /new Date\([\w.!?[\]]*(_at|_time|_used|_run|timestamp)\b/
  const files = readdirSync(SRC, { recursive: true, withFileTypes: true })
    .filter((entry) => entry.isFile() && /\.tsx?$/.test(entry.name))
    .map((entry) => join(entry.parentPath, entry.name))
  assert.ok(files.length > 50)
  const offenders = files
    .filter((file) => direct.test(readFileSync(file, 'utf8')))
    .map((file) => relative(SRC, file).replaceAll('\\', '/'))
    .filter((file) => !own.includes(file))
  assert.deepEqual(offenders, [])
})
