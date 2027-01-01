import { describe, it, expect } from 'vitest'
import {
  QUEUE_PRIORITY_MAX,
  QUEUE_PRIORITY_MIN,
  queuePriorityBand,
  queuePriorityBandLabel,
  queuePriorityTitle,
} from '../utils/queuePriority'

const t = (key: string, params?: Record<string, unknown>) =>
  params ? `${key}:${JSON.stringify(params)}` : key

describe('queuePriorityBand (FAR-3739)', () => {
  it('maps every priority 0..9 to its band', () => {
    expect(queuePriorityBand(0, 'ctx')).toBe('urgent')
    expect(queuePriorityBand(1, 'ctx')).toBe('urgent')
    expect(queuePriorityBand(2, 'ctx')).toBe('high')
    expect(queuePriorityBand(3, 'ctx')).toBe('high')
    expect(queuePriorityBand(4, 'ctx')).toBe('high')
    expect(queuePriorityBand(5, 'ctx')).toBe('normal')
    expect(queuePriorityBand(6, 'ctx')).toBe('low')
    expect(queuePriorityBand(7, 'ctx')).toBe('low')
    expect(queuePriorityBand(8, 'ctx')).toBe('low')
    expect(queuePriorityBand(9, 'ctx')).toBe('background')
    expect(QUEUE_PRIORITY_MIN).toBe(0)
    expect(QUEUE_PRIORITY_MAX).toBe(9)
  })

  it('throws naming the record and field for a missing or out-of-range value', () => {
    for (const bad of [-1, 10, 1.5, Number.NaN, undefined, null, '5']) {
      expect(() => queuePriorityBand(bad, 'run r1 queue_priority')).toThrow(
        /run r1 queue_priority must be an integer between 0 and 9/,
      )
    }
  })

  it('labels the band from the common queue_priority namespace', () => {
    expect(queuePriorityBandLabel(5, 'ctx', t)).toBe('common.queue_priority.band_normal')
    expect(queuePriorityBandLabel(0, 'ctx', t)).toBe('common.queue_priority.band_urgent')
    expect(queuePriorityBandLabel(9, 'ctx', t)).toBe('common.queue_priority.band_background')
  })

  it('builds the title from the stored number and its band', () => {
    expect(queuePriorityTitle(2, 'ctx', t)).toBe(
      'common.queue_priority.title:{"priority":2,"band":"common.queue_priority.band_high"}',
    )
  })
})
