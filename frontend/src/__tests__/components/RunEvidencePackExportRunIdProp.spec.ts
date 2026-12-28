import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { useRoute } from 'vue-router'

const getMock = vi.hoisted(() => vi.fn())

vi.mock('@/lib/api/client', () => ({
  api: { GET: (...args: unknown[]) => getMock(...args) },
}))
vi.mock('@/composables/useRunSurfacePermissions', () => ({
  useRunSurfacePermissions: () => ({ canExportEvidencePack: true }),
}))

import RunEvidencePackExport from '@/components/runs/RunEvidencePackExport.vue'

const useRouteMock = useRoute as unknown as { mockReturnValue: (value: unknown) => void }

const PACK = {
  pack_version: '1',
  manifest: { run_ids: ['prop-run-id'] },
  signature: { algorithm: 'ed25519', value: 'sig' },
  verification_key: { public_key_pem: 'PEM' },
  files: {},
}

let clickSpy: ReturnType<typeof vi.spyOn>
let originalCreate: typeof URL.createObjectURL
let originalRevoke: typeof URL.revokeObjectURL

beforeEach(() => {
  getMock.mockReset()
  useRouteMock.mockReturnValue({ params: {} })
  originalCreate = URL.createObjectURL
  originalRevoke = URL.revokeObjectURL
  URL.createObjectURL = vi.fn(() => 'blob:mock-url') as unknown as typeof URL.createObjectURL
  URL.revokeObjectURL = vi.fn() as unknown as typeof URL.revokeObjectURL
  clickSpy = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {})
})

afterEach(() => {
  clickSpy.mockRestore()
  URL.createObjectURL = originalCreate
  URL.revokeObjectURL = originalRevoke
  vi.restoreAllMocks()
})

describe('RunEvidencePackExport runId prop override', () => {
  it('uses the runId prop when the route carries no run id', async () => {
    getMock.mockResolvedValue({ data: PACK, error: undefined })
    const wrapper = mount(RunEvidencePackExport, { props: { runId: 'prop-run-id' } })

    await wrapper.find('[data-testid="run-detail-export-evidence-pack"]').trigger('click')
    await flushPromises()

    expect(getMock).toHaveBeenCalledWith('/api/v1/admin/audit/evidence-pack', {
      params: { query: { run_id: 'prop-run-id' } },
    })
    wrapper.unmount()
  })
})
