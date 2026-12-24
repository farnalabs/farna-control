/**
 * Retry-policy view helpers, extracted from `PipelineEditorView` (which is at
 * its line budget) so the view keeps only state and wiring. Pure: no Vue import
 * and no component state — every function derives from a stored policy shape.
 *
 * The FAR-649 (coverage mode) and FAR-525 (backoff schedule) parsing rules live
 * here verbatim; the view renders the parsed result and never re-derives the
 * stored shape itself.
 */

/** Retry events the panel exposes, in display order. */
export const retryPolicyOptions = [
  { value: 'stall', labelKey: 'views.PipelineEditorView.retry_policy_stall' },
  { value: 'timeout', labelKey: 'views.PipelineEditorView.retry_policy_timeout' },
  { value: 'failure', labelKey: 'views.PipelineEditorView.retry_policy_failure' },
  { value: 'check_failed', labelKey: 'views.PipelineEditorView.retry_policy_check_failed' },
]

const retryPolicyEventValues = new Set(retryPolicyOptions.map((o) => o.value))

export interface RetryPolicy {
  on?: string[]
  max_retries?: number
  [key: string]: unknown
}

export type PipelineRetryPolicySource = {
  retry_policy?: RetryPolicy | null
}

// FAR-649: coverage mode from the stored shape. An ABSENT `on` (key
// missing or null) renders as All-errors — the runtime resolves it to all
// retryable events. An explicit `on` list renders as granular (a stored
// empty list is retry-effectively-off, surfaced by the zero-selected
// warning). A malformed non-list `on` fail-closes at runtime (no retry),
// so it renders as granular with nothing selected to surface the warning.
export function coverageFromStored(rp: RetryPolicy): { mode: 'all' | 'specific'; events: string[] } {
  const stored = rp as Record<string, unknown>
  if (stored.on === undefined || stored.on === null) {
    return { mode: 'all', events: [] }
  }
  if (Array.isArray(stored.on)) {
    return {
      mode: 'specific',
      events: (stored.on as unknown[]).filter((e): e is string =>
        retryPolicyEventValues.has(e as string),
      ),
    }
  }
  return { mode: 'specific', events: [] }
}

export function maxRetriesFromStored(rp: RetryPolicy): number {
  const max = typeof rp.max_retries === 'number' ? Math.round(rp.max_retries) : 0
  return Math.min(5, Math.max(0, max))
}

// FAR-525: the run-level backoff schedule. Out-of-range stored values are
// clamped here for editing ONLY — the runtime resolver fails open to the
// default 45s x 2.0 schedule, which the caller surfaces via `clamped`.
export function scheduleFromStored(rp: RetryPolicy): {
  delay: number
  multiplier: number
  clamped: boolean
} {
  const stored = rp as Record<string, unknown>
  const schedule = stored.backoff_schedule
  if (!schedule || typeof schedule !== 'object' || Array.isArray(schedule)) {
    return { delay: 45, multiplier: 2, clamped: false }
  }
  const s = schedule as Record<string, unknown>
  let clamped = false

  const rawDelay = Number(s.delay_seconds)
  let delay: number
  if (Number.isFinite(rawDelay) && rawDelay >= 1 && rawDelay <= 300) {
    delay = Math.round(rawDelay)
  } else {
    delay = Number.isFinite(rawDelay) ? Math.min(300, Math.max(1, Math.round(rawDelay))) : 45
    clamped = true
  }

  let multiplier: number
  if (s.multiplier === undefined) {
    multiplier = 2
  } else {
    const rawMult = Number(s.multiplier)
    if (Number.isFinite(rawMult) && rawMult >= 1 && rawMult <= 10) {
      multiplier = rawMult
    } else {
      multiplier = Number.isFinite(rawMult) ? Math.min(10, Math.max(1, rawMult)) : 2
      clamped = true
    }
  }

  return { delay, multiplier, clamped }
}
