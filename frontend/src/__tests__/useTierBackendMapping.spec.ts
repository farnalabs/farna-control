import { beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises } from '@vue/test-utils'
import { ref } from 'vue'

const getMock = vi.hoisted(() => vi.fn())

vi.mock('vue-i18n', () => ({ useI18n: () => ({ t: (key: string) => key }) }))
vi.mock('@/lib/api/client', () => ({ api: { GET: getMock } }))
vi.mock('@/lib/api/formatError', () => ({ formatApiError: (e: unknown) => String(e) }))

import { useTierBackendMapping } from '@/composables/useTierBackendMapping'

describe('useTierBackendMapping', () => {
  beforeEach(() => {
    getMock.mockReset()
  })

  it('records an error returned in the response body', async () => {
    getMock.mockResolvedValue({ data: undefined, error: { detail: 'unavailable' } })

    const composable = useTierBackendMapping({ currentStep: ref(5), declaresTierMapping: () => true })
    await flushPromises()

    expect(composable.modelBackendsError.value).toContain('failed_to_load_model_backends')
    expect(composable.loadingModelBackends.value).toBe(false)
  })

  it('records a thrown request error', async () => {
    getMock.mockRejectedValue(new Error('network down'))

    const composable = useTierBackendMapping({ currentStep: ref(5), declaresTierMapping: () => true })
    await flushPromises()

    expect(composable.modelBackendsError.value).toContain('failed_to_load_model_backends')
    expect(composable.loadingModelBackends.value).toBe(false)
  })

  it('loads the backends and suggests a full mapping when the tier step is reached', async () => {
    getMock.mockResolvedValue({ data: { items: [{ id: 'backend-1', name: 'Backend One' }] }, error: undefined })

    const step = ref(0)
    const composable = useTierBackendMapping({ currentStep: step, declaresTierMapping: () => true })
    step.value = 5
    await flushPromises()

    expect(composable.modelBackends.value.map((backend) => backend.id)).toEqual(['backend-1'])
    expect(composable.tierMapping.value).toEqual({ light: 'backend-1', standard: 'backend-1', deep: 'backend-1' })
  })

  it('loads a backend that only appears on a later page', async () => {
    const firstPage = Array.from({ length: 100 }, (_, index) => ({
      id: `backend-${index + 1}`,
      name: `Backend ${index + 1}`,
    }))
    const secondPage = [{ id: 'backend-page-2', name: 'Page Two Backend' }]
    getMock.mockImplementation(
      async (_url: string, options?: { params?: { query?: { page?: number } } }) => ({
        data: { items: options?.params?.query?.page === 2 ? secondPage : firstPage, total: 101 },
        error: undefined,
      }),
    )

    const composable = useTierBackendMapping({ currentStep: ref(5), declaresTierMapping: () => true })
    await flushPromises()

    expect(composable.modelBackends.value.map((backend) => backend.id)).toContain('backend-page-2')
    expect(getMock).toHaveBeenCalledTimes(2)
  })
})
