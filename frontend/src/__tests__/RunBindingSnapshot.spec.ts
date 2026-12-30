import { describe, it, expect } from 'vitest'
import { mount } from '@vue/test-utils'
import type { components } from '../lib/api/schema'
import RunBindingSnapshot from '../components/runs/RunBindingSnapshot.vue'

type BindingSnapshot = components['schemas']['BindingSnapshotResponse']

const snapshot: BindingSnapshot = {
  schema_version: '1',
  snapshot_identity: {
    run_id: 'run-1',
    minted_at: '2026-12-21T10:00:00+00:00',
    snapshot_digest: 'sha256:' + 'e'.repeat(64),
  },
  snapshot_identity_provenance: {
    run_id: { provenance_class: 'observed' },
    minted_at: { provenance_class: 'observed' },
    snapshot_digest: { provenance_class: 'derived', method: 'binding_snapshot.canonical_digest' },
  },
  slots: [
    {
      slot: 'agent_runtime',
      contract_version: '1.0',
      adapter_identifier: 'unbound:agent_runtime',
      adapter_version: '0',
      adapter_digest: 'sha256:' + 'a'.repeat(64),
      manifest_digest: 'sha256:' + 'b'.repeat(64),
      resolved_capabilities: [],
      capability_deltas: [
        {
          port: 'agent_runtime',
          contract_version: '1.0',
          adapter_identifier: 'unbound:agent_runtime',
          adapter_version: '0',
          capability: 'tool.invoke',
          required: false,
          reason: 'unbound',
          effect: 'No concrete adapter is bound for slot agent_runtime.',
          reference: 'binding_snapshot.unbound:agent_runtime',
        },
      ],
      model_requested_classes: [],
      model_requested_identities: [],
      model_served_identities: [],
      model_identity_origins: [],
      model_identity_provenance: {},
      binding_config: {},
    },
    {
      slot: 'model_endpoint',
      contract_version: '1.0',
      adapter_identifier: 'model_endpoint/custom',
      adapter_version: '1',
      adapter_digest: 'sha256:' + 'c'.repeat(64),
      manifest_digest: 'sha256:' + 'd'.repeat(64),
      resolved_capabilities: ['completion.invoke', 'completion.stream'],
      capability_deltas: [],
      model_requested_classes: ['builder'],
      model_requested_identities: ['snapshot-model'],
      model_served_identities: [],
      model_identity_origins: ['node_model_class'],
      model_identity_provenance: {
        model_requested_classes: { provenance_class: 'derived', method: 'run_snapshot.graph_json.nodes.model_class' },
        model_requested_identities: { provenance_class: 'reported', author: 'agent' },
        model_served_identities: { provenance_class: 'unavailable', reason: 'No model call has been observed yet.' },
        model_identity_origins: { provenance_class: 'observed' },
      },
      binding_config: {
        model_backends: [{ model_backend_id: 'backend-1', model_id: 'snapshot-model', name: 'Snap Backend' }],
      },
    },
  ],
}

function mountSnapshot() {
  return mount(RunBindingSnapshot, { props: { snapshot } })
}

describe('RunBindingSnapshot', () => {
  it('renders every slot with adapter identity capabilities and model identity', () => {
    const wrapper = mountSnapshot()

    const rows = wrapper.findAll('[data-testid="run-binding-snapshot-slot"]')
    expect(rows).toHaveLength(2)
    expect(rows[0].attributes('data-slot')).toBe('agent_runtime')
    expect(rows[0].find('[data-testid="run-binding-snapshot-adapter"]').text()).toContain('unbound:agent_runtime v0')
    expect(rows[0].find('[data-testid="run-binding-snapshot-deltas"]').text()).toContain('tool.invoke')

    expect(rows[1].attributes('data-slot')).toBe('model_endpoint')
    expect(rows[1].find('[data-testid="run-binding-snapshot-adapter"]').text()).toContain('model_endpoint/custom v1')
    expect(rows[1].find('[data-testid="run-binding-snapshot-capabilities"]').text()).toContain('completion.invoke')
    expect(rows[1].find('[data-testid="run-binding-snapshot-model-classes"]').text()).toContain('builder')
    expect(rows[1].find('[data-testid="run-binding-snapshot-model-requested"]').text()).toContain('snapshot-model')
    expect(rows[1].find('[data-testid="run-binding-snapshot-model-origins"]').text()).toContain('node_model_class')
  })

  it('renders the frozen binding configuration from the snapshot', () => {
    const wrapper = mountSnapshot()

    const disclosure = wrapper.find('[data-testid="run-binding-snapshot-config-disclosure"]')
    expect(disclosure.exists()).toBe(true)
    const config = disclosure.find('[data-testid="run-binding-snapshot-config"]')
    expect(config.exists()).toBe(true)
    expect(config.text()).toContain('"model_id": "snapshot-model"')
    expect(config.text()).toContain('"name": "Snap Backend"')
  })

  it('renders the snapshot identity digest and mint timestamp', () => {
    const wrapper = mountSnapshot()

    const identity = wrapper.find('[data-testid="run-binding-snapshot-identity"]')
    expect(identity.exists()).toBe(true)
    expect(identity.find('[data-testid="run-binding-snapshot-digest"]').text()).toContain('Snapshot identity: sha256:' + 'e'.repeat(64))
    expect(identity.find('[data-testid="run-binding-snapshot-minted-at"]').text()).toContain('2026-12-21T10:00:00+00:00')
  })

  it('renders a single space between the snapshot identity label and digest', () => {
    const wrapper = mountSnapshot()

    const digest = wrapper.find('[data-testid="run-binding-snapshot-digest"]')
    expect(digest.text()).toContain('Snapshot identity: sha256:' + 'e'.repeat(64))
  })

  it('renders the snapshot identity and slot model identity provenance without collapsing classes', () => {
    const wrapper = mountSnapshot()

    const provenance = wrapper.find('[data-testid="run-binding-snapshot-provenance"]')
    expect(provenance.exists()).toBe(true)
    const rows = provenance.findAll('[data-testid="run-field-provenance-row"]')
    expect(rows.map(row => row.attributes('data-provenance-class'))).toEqual([
      'observed',
      'observed',
      'derived',
      'derived',
      'reported',
      'unavailable',
      'observed',
    ])
    expect(provenance.text()).toContain('snapshot_identity.snapshot_digest')
    expect(provenance.text()).toContain('binding_snapshot.canonical_digest')
    expect(provenance.text()).toContain('agent')
    expect(provenance.text()).toContain('No model call has been observed yet.')
  })

  it('omits provenance rows without a class and tolerates absent provenance maps', () => {
    const sparse = {
      schema_version: '1',
      snapshot_identity: { snapshot_digest: 'sha256:' + 'f'.repeat(64) },
      snapshot_identity_provenance: { snapshot_digest: {} },
      slots: [
        {
          ...snapshot.slots[1],
          model_identity_provenance: { model_requested_classes: {} },
        },
      ],
    } as unknown as BindingSnapshot
    const classlessWrapper = mount(RunBindingSnapshot, { props: { snapshot: sparse } })
    expect(classlessWrapper.find('[data-testid="run-binding-snapshot-provenance"]').exists()).toBe(false)

    const withoutMaps = {
      schema_version: '1',
      snapshot_identity: { snapshot_digest: 'sha256:' + 'f'.repeat(64) },
      snapshot_identity_provenance: undefined,
      slots: [{ ...snapshot.slots[1], model_identity_provenance: undefined }],
    } as unknown as BindingSnapshot
    const withoutMapsWrapper = mount(RunBindingSnapshot, { props: { snapshot: withoutMaps } })
    expect(withoutMapsWrapper.find('[data-testid="run-binding-snapshot-provenance"]').exists()).toBe(false)
  })

  it('shows only snapshot and model endpoint provenance on a full eight-slot record', () => {
    const otherSlots = ['tracker', 'source_host', 'agent_runtime'].map(slot => ({
      ...snapshot.slots[0],
      slot,
      model_identity_provenance: {
        model_requested_classes: { provenance_class: 'unavailable', reason: 'slot is not the model endpoint binding' },
        model_requested_identities: { provenance_class: 'unavailable', reason: 'slot is not the model endpoint binding' },
        model_served_identities: { provenance_class: 'unavailable', reason: 'slot is not the model endpoint binding' },
        model_identity_origins: { provenance_class: 'unavailable', reason: 'slot is not the model endpoint binding' },
      },
    }))
    const fullSnapshot: BindingSnapshot = { ...snapshot, slots: [...snapshot.slots, ...otherSlots] }

    const wrapper = mount(RunBindingSnapshot, { props: { snapshot: fullSnapshot } })

    const provenance = wrapper.find('[data-testid="run-binding-snapshot-provenance"]')
    expect(provenance.findAll('[data-testid="run-field-provenance-row"]')).toHaveLength(7)
    expect(provenance.text()).not.toContain('slot is not the model endpoint binding')
    expect(provenance.text()).toContain('model_endpoint.model_requested_classes')
  })

  it('renders served model identities when the snapshot records them', () => {
    const servedSnapshot: BindingSnapshot = {
      ...snapshot,
      slots: snapshot.slots.map(slot =>
        slot.slot === 'model_endpoint' ? { ...slot, model_served_identities: ['served-model'] } : slot,
      ),
    }
    const wrapper = mount(RunBindingSnapshot, { props: { snapshot: servedSnapshot } })

    const rows = wrapper.findAll('[data-testid="run-binding-snapshot-slot"]')
    expect(rows[1].find('[data-testid="run-binding-snapshot-model-served"]').text()).toContain('served-model')
  })

  it('omits optional rows the snapshot does not carry', () => {
    const wrapper = mountSnapshot()

    const rows = wrapper.findAll('[data-testid="run-binding-snapshot-slot"]')
    expect(rows[0].find('[data-testid="run-binding-snapshot-capabilities"]').exists()).toBe(false)
    expect(rows[0].find('[data-testid="run-binding-snapshot-model-requested"]').exists()).toBe(false)
    expect(rows[1].find('[data-testid="run-binding-snapshot-model-served"]').exists()).toBe(false)
  })
})
