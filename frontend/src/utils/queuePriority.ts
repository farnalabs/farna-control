export type QueuePriorityBand = 'urgent' | 'high' | 'normal' | 'low' | 'background'

export const QUEUE_PRIORITY_MIN = 0
export const QUEUE_PRIORITY_MAX = 9
export const QUEUE_PRIORITY_DEFAULT = 5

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

export function queuePriorityBandLabel(
  priority: unknown,
  context: string,
  t: (key: string) => string,
): string {
  return t(`common.queue_priority.band_${queuePriorityBand(priority, context)}`)
}

export function queuePriorityTitle(
  priority: unknown,
  context: string,
  t: (key: string, named?: Record<string, unknown>) => string,
): string {
  const band = queuePriorityBandLabel(priority, context, t)
  return t('common.queue_priority.title', { priority: priority as number, band })
}
