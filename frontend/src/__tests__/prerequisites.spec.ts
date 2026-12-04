import { describe, it, expect } from 'vitest'
import { readPrerequisites } from '../components/library/prerequisites'

describe('readPrerequisites', () => {
  it('returns an empty list for a null or absent content object', () => {
    expect(readPrerequisites(null)).toEqual([])
    expect(readPrerequisites(undefined)).toEqual([])
  })

  it('returns an empty list when the content declares no prerequisites', () => {
    expect(readPrerequisites({})).toEqual([])
  })

  it('returns an empty list when prerequisites is not an array', () => {
    expect(readPrerequisites({ prerequisites: 'not-a-list' })).toEqual([])
    expect(readPrerequisites({ prerequisites: { label: 'not-a-list' } })).toEqual([])
  })

  it('skips entries that are not objects (FAR-2941)', () => {
    const result = readPrerequisites({
      prerequisites: ['not-an-object', null, 42, { kind: 'connector', label: 'Kept entry' }],
    })
    expect(result).toEqual([{ kind: 'connector', label: 'Kept entry' }])
  })

  it('skips entries whose label is missing or not a string (FAR-2941)', () => {
    const result = readPrerequisites({
      prerequisites: [
        { kind: 'connector' },
        { kind: 'connector', label: 123 },
        { kind: 'connector', label: 'Valid label' },
      ],
    })
    expect(result).toEqual([{ kind: 'connector', label: 'Valid label' }])
  })

  it('skips entries whose label is empty or whitespace (FAR-2941)', () => {
    const result = readPrerequisites({
      prerequisites: [
        { kind: 'connector', label: '' },
        { kind: 'connector', label: '   ' },
        { kind: 'connector', label: 'Valid label' },
      ],
    })
    expect(result).toEqual([{ kind: 'connector', label: 'Valid label' }])
  })

  it("defaults a missing, non-string or empty kind to 'other' (FAR-2941)", () => {
    const result = readPrerequisites({
      prerequisites: [
        { label: 'No kind' },
        { kind: 7, label: 'Numeric kind' },
        { kind: '', label: 'Empty kind' },
        { kind: 'model_backend', label: 'Kept kind' },
      ],
    })
    expect(result).toEqual([
      { kind: 'other', label: 'No kind' },
      { kind: 'other', label: 'Numeric kind' },
      { kind: 'other', label: 'Empty kind' },
      { kind: 'model_backend', label: 'Kept kind' },
    ])
  })
})
