/**
 * FAR-3739: capacity-queue priority band mapping. The backend stores only the
 * integer 0..9 (lower runs sooner, 5 = Normal); the UI renders the band name.
 * Every surface (pipeline editor, runs list, run detail) goes through this one
 * mapping so they can never disagree, and a missing or out-of-range value
 * raises instead of rendering a fallback band.
 */
export type QueuePriorityBand = 'urgent' | 'high' | 'normal' | 'low' | 'background'

export const QUEUE_PRIORITY_MIN = 0
export const QUEUE_PRIORITY_MAX = 9
export const QUEUE_PRIORITY_DEFAULT = 5

/**
 * Band for a stored queue priority. `context` names the source record and
 * field (for example `run <id> queue_priority`) so the raised error is
 * actionable and never silently orders or renders a bad value as Normal.
 */
export function queuePriorityBand(priority: unknown, context: string): QueuePriorityBand {
  if (
    typeof priority !== 'number'
    || !Number.isInteger(priority)
    || priority < QUEUE_PRIORITY_MIN
    || priority > QUEUE_PRIORITY_MAX
  ) {
    throw new RangeError(
      `${context} must be an integer between ${QUEUE_PRIORITY_MIN} and ${QUEUE_PRIORITY_MAX}, got ${String(priority)}`,
    )
  }
  if (priority <= 1) return 'urgent'
  if (priority <= 4) return 'high'
  if (priority <= 5) return 'normal'
  if (priority <= 8) return 'low'
  return 'background'
}

/** Localised band name for a stored queue priority (0..1 Urgent, 2..4 High, 5 Normal, 6..8 Low, 9 Background). */
export function queuePriorityBandLabel(
  priority: unknown,
  context: string,
  t: (key: string) => string,
): string {
  return t(`common.queue_priority.band_${queuePriorityBand(priority, context)}`)
}

/** Hover/accessible explanation for a queue-priority badge: numeric value, band and ordering direction. */
export function queuePriorityTitle(
  priority: unknown,
  context: string,
  t: (key: string, named?: Record<string, unknown>) => string,
): string {
  const band = queuePriorityBandLabel(priority, context, t)
  return t('common.queue_priority.title', { priority: priority as number, band })
}
