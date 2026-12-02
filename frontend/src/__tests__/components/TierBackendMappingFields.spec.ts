import { describe, it, expect } from 'vitest'
import { mount } from '@vue/test-utils'
import TierBackendMappingFields from '../../components/library/TierBackendMappingFields.vue'
import AppSelect from '../../components/shared/AppSelect.vue'
import {
  REVIEW_TIERS,
  backendOptionLabel,
  declaresTierBackendMapping,
  suggestTierBackendMapping,
  toMappingPayload,
  unboundReviewTiers,
} from '../../lib/reviewTiers'

const backends = [
  { id: 'backend-cheap', name: 'cheap-1', display_name: 'Cheap' },
  { id: 'backend-mid', name: 'mid-1', display_name: null },
]

function mountFields(modelValue: Record<string, string> = {}, list = backends) {
  return mount(TierBackendMappingFields, {
    props: { modelValue, backends: list },
  })
}

/** The three tier pickers, in escalation order (light, standard, deep). */
function selects(wrapper: ReturnType<typeof mountFields>) {
  return wrapper.findAllComponents(AppSelect)
}

describe('TierBackendMappingFields (FAR-2973)', () => {
  it('renders one selectable backend list per review tier', () => {
    const wrapper = mountFields({})

    for (const tier of REVIEW_TIERS) {
      expect(wrapper.find(`[data-testid="tier-backend-mapping-${tier}"]`).exists()).toBe(true)
    }
  })

  it('names every unbound tier in an announced warning', () => {
    const wrapper = mountFields({ light: 'backend-cheap' })

    const warning = wrapper.get('[data-testid="tier-backend-mapping-unbound"]')
    expect(warning.text()).toContain('Standard')
    expect(warning.text()).toContain('Deep')
    expect(warning.text()).not.toContain('Light')
    // The announcing container is the persistent live region, not the warning
    // itself: a region that mounts WITH its text is never announced.
    expect(wrapper.get('[data-testid="tier-backend-mapping-unbound-live"]').attributes('aria-live')).toBe('polite')
  })

  it('renders no warning when every tier is bound', () => {
    const wrapper = mountFields({ light: 'a', standard: 'b', deep: 'c' })

    expect(wrapper.find('[data-testid="tier-backend-mapping-unbound"]').exists()).toBe(false)
  })

  it('offers a link to add a backend when the organisation has none', () => {
    const wrapper = mountFields({}, [])

    expect(wrapper.find('[data-testid="tier-backend-mapping-no-backends"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="tier-backend-mapping-add-backend"]').exists()).toBe(true)
  })

  it('shows the organisation label and the backend name when they differ', () => {
    // PrimeVue renders options into an overlay only when opened, so the label
    // composition is exercised directly.
    expect(backendOptionLabel(backends[0])).toBe('Cheap (cheap-1)')
    expect(backendOptionLabel(backends[1])).toBe('mid-1')
  })

  it('emits the whole mapping with the changed tier', async () => {
    const wrapper = mountFields({ light: 'backend-cheap' })

    selects(wrapper)[2].vm.$emit('update:modelValue', 'backend-mid')
    await wrapper.vm.$nextTick()

    expect(wrapper.emitted('update:modelValue')?.at(-1)?.[0]).toEqual({
      light: 'backend-cheap',
      deep: 'backend-mid',
    })
  })

  it('deletes a tier when it is cleared rather than storing a blank id', async () => {
    const wrapper = mountFields({ light: 'backend-cheap', deep: 'backend-mid' })

    selects(wrapper)[0].vm.$emit('update:modelValue', '')
    await wrapper.vm.$nextTick()

    expect(wrapper.emitted('update:modelValue')?.at(-1)?.[0]).toEqual({ deep: 'backend-mid' })
  })
})

describe('reviewTiers helpers (FAR-2973)', () => {
  it('recognises an entry that declares the mapping step', () => {
    expect(declaresTierBackendMapping({ tier_backend_mapping: { config_key: 'tier_backend_mapping' } })).toBe(true)
  })

  it('does not treat an ordinary entry as declaring the mapping', () => {
    expect(declaresTierBackendMapping({})).toBe(false)
    expect(declaresTierBackendMapping(null)).toBe(false)
    expect(declaresTierBackendMapping({ tier_backend_mapping: 'yes' })).toBe(false)
  })

  it('reports every tier unbound when the install carried no mapping key', () => {
    expect(unboundReviewTiers(null)).toEqual(['light', 'standard', 'deep'])
    expect(unboundReviewTiers({ light: '   ' })).toEqual(['light', 'standard', 'deep'])
  })

  it('suggests the first backend for unbound tiers and keeps existing choices', () => {
    expect(suggestTierBackendMapping({ light: 'chosen' }, ['first', 'second'])).toEqual({
      light: 'chosen',
      standard: 'first',
      deep: 'first',
    })
  })

  it('suggests nothing when there is no backend to suggest', () => {
    expect(suggestTierBackendMapping({}, [])).toEqual({})
  })

  it('drops blank ids from the payload it sends', () => {
    expect(toMappingPayload({ light: 'a', standard: '', deep: 'c' })).toEqual({ light: 'a', deep: 'c' })
    expect(toMappingPayload(null)).toEqual({})
  })
})
