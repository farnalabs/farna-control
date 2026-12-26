import { describe, expect, it } from 'vitest'
import { MAX_SLUG_LENGTH, slugify } from '../../lib/agentEditorForm'

describe('slugify', () => {
  it('lowercases, hyphenates and trims separators', () => {
    expect(slugify('  My Agent!!  ')).toBe('my-agent')
    expect(slugify('---Already--Settled---')).toBe('already-settled')
  })

  it('trims long leading and trailing hyphen runs without super-linear backtracking', () => {
    const longRun = '-'.repeat(5000)
    expect(slugify(`${longRun}agent${longRun}`)).toBe('agent')
  })

  it('drops a trailing hyphen cut by the length limit', () => {
    const name = `${'a'.repeat(MAX_SLUG_LENGTH - 1)} b`
    const slug = slugify(name)
    expect(slug.length).toBeLessThanOrEqual(MAX_SLUG_LENGTH)
    expect(slug.endsWith('-')).toBe(false)
    expect(slug).toBe('a'.repeat(MAX_SLUG_LENGTH - 1))
  })
})
