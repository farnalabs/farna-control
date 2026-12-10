import { describe, expect, it } from 'vitest'

import { suggestTierBackendMapping } from '../lib/reviewTiers'

describe('suggestTierBackendMapping', () => {
  it('spreads a null or undefined current mapping into an empty object', () => {
    expect(suggestTierBackendMapping(null, ['backend-a'])).toEqual({
      light: 'backend-a',
      standard: 'backend-a',
      deep: 'backend-a',
    })
    expect(suggestTierBackendMapping(undefined, [])).toEqual({})
  })

  it('keeps an existing binding and fills only the unbound tiers', () => {
    expect(suggestTierBackendMapping({ light: 'backend-x' }, ['backend-a'])).toEqual({
      light: 'backend-x',
      standard: 'backend-a',
      deep: 'backend-a',
    })
  })
})
