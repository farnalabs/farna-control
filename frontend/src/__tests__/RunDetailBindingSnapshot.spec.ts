import { describe, it, expect, vi, beforeEach } from 'vitest'

vi.mock('vue-router', async () => (await import('./helpers/runDetailViewApi')).vueRouterMock())
vi.mock('../lib/api/client', async () => (await import('./helpers/runDetailViewApi')).apiClientMock())
vi.mock('../lib/jwt', async () => (await import('./helpers/runDetailViewApi')).jwtMock())

import { baseRun, mountWith, postMock } from './helpers/runDetailViewHarness'

beforeEach(() => {
  vi.clearAllMocks()
  postMock.mockResolvedValue({ data: { run_id: 'test-run-id', status: 'pending' }, error: undefined })
})

const bindingSnapshot = {
  schema_version: '1',
  slots: [
    {
      slot: 'model_endpoint',
      contract_version: '1.0',
      adapter_identifier: 'model_endpoint/custom',
      adapter_version: '1',
      adapter_digest: 'sha256:' + 'a'.repeat(64),
      manifest_digest: 'sha256:' + 'b'.repeat(64),
      resolved_capabilities: ['completion.invoke'],
      capability_deltas: [],
      model_requested_classes: ['builder'],
      model_requested_identities: ['snapshot-model'],
      model_served_identities: [],
      model_identity_origins: ['node_model_class'],
      model_identity_provenance: {},
      binding_config: { model_backends: [{ model_backend_id: 'backend-1', model_id: 'snapshot-model' }] },
    },
  ],
}

describe('RunDetailView — SNAP-02 binding snapshot', () => {
  it('renders the frozen binding snapshot values on the run record', async () => {
    const wrapper = await mountWith(baseRun({ binding_snapshot: bindingSnapshot }), { outputs_json: null })

    const card = wrapper.find('[data-testid="run-detail-binding-snapshot"]')
    expect(card.exists()).toBe(true)
    expect(card.text()).toContain('Frozen binding snapshot')
    const slot = card.find('[data-testid="run-binding-snapshot-slot"]')
    expect(slot.attributes('data-slot')).toBe('model_endpoint')
    expect(slot.text()).toContain('model_endpoint/custom v1')
    expect(slot.text()).toContain('snapshot-model')
    expect(slot.find('[data-testid="run-binding-snapshot-config"]').text()).toContain('"model_id": "snapshot-model"')
  })

  it('renders no snapshot card for a legacy run with no minted snapshot', async () => {
    const wrapper = await mountWith(baseRun({ binding_snapshot: null }), { outputs_json: null })

    expect(wrapper.find('[data-testid="run-detail-binding-snapshot"]').exists()).toBe(false)
  })
})
