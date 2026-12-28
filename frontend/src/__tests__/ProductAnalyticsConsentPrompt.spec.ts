import { describe, it, expect, vi, beforeEach } from 'vitest'
import { setActivePinia, createPinia } from 'pinia'
import { mount } from '@vue/test-utils'
import type { components } from '../lib/api/schema'
import ProductAnalyticsConsentPrompt from '../components/product-analytics/ProductAnalyticsConsentPrompt.vue'
import { useProductAnalyticsStore } from '../stores/productAnalyticsStore'

type ConsentResponse = components['schemas']['ConsentResponse']
type LevelUpdateResponse = components['schemas']['LevelUpdateResponse']

interface ApiResponseFixture {
  data?: unknown
  error?: unknown
}

type ApiClientCall = (url: string, init?: unknown) => Promise<ApiResponseFixture>

const { apiGetMock, apiPostMock, apiPutMock } = vi.hoisted(() => ({
  apiGetMock: vi.fn<ApiClientCall>(),
  apiPostMock: vi.fn<ApiClientCall>(),
  apiPutMock: vi.fn<ApiClientCall>(),
}))

vi.mock('../lib/api/client', () => ({
  api: {
    GET: apiGetMock,
    POST: apiPostMock,
    PUT: apiPutMock,
  },
}))

vi.mock('vue-i18n', () => ({
  useI18n: () => ({
    t: (key: string) => key,
  }),
}))

vi.mock('primevue/button', () => ({
  default: {
    name: 'Button',
    template: '<button type="button" @click="$emit(\'click\')"><slot /></button>',
    emits: ['click'],
  },
}))

// Real flat wire shape returned by the backend (ConsentResponse).
const flatConsent: ConsentResponse = {
  level: 'off',
  prompted: null,
  prompted_at: null,
  level_changed_at: null,
  instance_enabled: true,
  egress_allowed: false,
  prompt_eligible: true,
}

function mockGet(data: ConsentResponse = flatConsent) {
  return apiGetMock.mockResolvedValue({ data, error: undefined })
}
function mockPost(data: ConsentResponse = flatConsent) {
  return apiPostMock.mockResolvedValue({ data, error: undefined })
}
function mockPut(data: LevelUpdateResponse = { level: 'all', level_changed_at: null }) {
  return apiPutMock.mockResolvedValue({ data, error: undefined })
}

type ConsentOverrides = {
  instanceEnabled?: boolean
  promptEligible?: boolean
}

function setupConsentStore(overrides: ConsentOverrides = {}): ReturnType<typeof useProductAnalyticsStore> {
  const store = useProductAnalyticsStore()
  store.instanceEnabled = overrides.instanceEnabled ?? true
  store.consent.prompt_eligible = overrides.promptEligible ?? true
  return store
}

describe('ProductAnalyticsConsentPrompt', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.clearAllMocks()
    apiGetMock.mockResolvedValue({ data: flatConsent, error: undefined })
  })

  // Eligibility is backend-driven via consent.prompt_eligible (the backend owns
  // the dismiss-cooldown policy), so the render decision is a pure reflection of
  // that field gated by instance enablement.
  const visibilityCases: Array<[string, ConsentOverrides, boolean]> = [
    ['renders when backend reports prompt eligible', {}, true],
    ['does not render when backend reports not eligible', { promptEligible: false }, false],
    ['does not render when instance is disabled', { instanceEnabled: false }, false],
    ['does not render when already consented', { promptEligible: false }, false],
    ['does not render when declined permanently', { promptEligible: false }, false],
    ['renders when dismiss cooldown has expired (backend-driven)', { promptEligible: true }, true],
  ]

  it.each(visibilityCases)(
    '%s',
    (_name: string, overrides: ConsentOverrides, expectedVisible: boolean) => {
      setupConsentStore(overrides)

      const wrapper = mount(ProductAnalyticsConsentPrompt)
      expect(
        wrapper.find('[data-testid="product-analytics-consent-prompt"]').exists(),
      ).toBe(expectedVisible)
    },
  )

  it.each([
    ['accept', 'product-analytics-accept'],
    ['decline', 'product-analytics-decline'],
    ['dismiss', 'product-analytics-dismiss'],
  ])('calls submitConsent with %s on %s button click', async (action: string, testid: string) => {
    const store = setupConsentStore()
    const submitSpy = vi.spyOn(store, 'submitConsent').mockResolvedValue(true)

    const wrapper = mount(ProductAnalyticsConsentPrompt)
    await wrapper.find(`[data-testid="${testid}"]`).trigger('click')

    expect(submitSpy).toHaveBeenCalledWith(action)
  })

  describe('contract round-trip (real flat payloads)', () => {
    it('maps GET /api/v1/org/product-analytics into store state', async () => {
      mockGet(flatConsent)
      const store = useProductAnalyticsStore()
      const ok = await store.fetchConsent()
      expect(ok).toBe(true)
      expect(store.consent.level).toBe('off')
      expect(store.consent.prompted).toBeNull()
      expect(store.instanceEnabled).toBe(true)
      expect(store.isOptedIn).toBe(false)
      expect(store.error).toBeNull()
    })

    it('maps POST /consent response and reflects opted-in state', async () => {
      mockPost({ ...flatConsent, level: 'all', prompted: 'yes' })
      const store = useProductAnalyticsStore()
      const ok = await store.submitConsent('accept')
      expect(ok).toBe(true)
      expect(store.isOptedIn).toBe(true)
      expect(store.consent.prompted).toBe('yes')
    })

    it('updateLevel PUTs and re-fetches the full consent state', async () => {
      const getSpy = mockGet({ ...flatConsent, level: 'all' })
      mockPut({ level: 'all', level_changed_at: '2026-08-22T00:00:00Z' })
      const store = useProductAnalyticsStore()
      const ok = await store.updateLevel('all')
      expect(ok).toBe(true)
      expect(getSpy).toHaveBeenCalledWith('/api/v1/org/product-analytics')
      expect(store.isOptedIn).toBe(true)
      expect(store.error).toBeNull()
    })

    it('surfaces an API error from GET as store.error', async () => {
      apiGetMock.mockResolvedValue({
        data: undefined,
        error: { detail: 'boom' },
      })
      const store = useProductAnalyticsStore()
      const ok = await store.fetchConsent()
      expect(ok).toBe(false)
      expect(store.error).toBe('boom')
    })
  })
})
