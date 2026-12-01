import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { mount } from '@vue/test-utils'
import { setActivePinia, createPinia } from 'pinia'
import { nextTick } from 'vue'

// SchemaMappingPanel renders PrimeVue's tab primitives directly (it imports
// `primevue/tabs`, `primevue/tablist`, ...), not the local `ui/tabs` wrappers.
// Stub the ACTUAL modules the component imports: the real PrimeVue TabList
// schedules an `updateInkBar` setTimeout that touches `HTMLElement`, which
// fires after this file's jsdom environment is torn down and surfaces as an
// unhandled `ReferenceError: HTMLElement is not defined` (failing the 4-worker
// merge-queue parity run even though every assertion passed). Stubbing the
// real tab modules keeps this a unit test of the panel, not of PrimeVue.
vi.mock('primevue/tabs', () => ({
  default: {
    name: 'Tabs',
    template: '<div data-testid="mock-tabs"><slot /></div>',
  },
}))

vi.mock('primevue/tablist', () => ({
  default: {
    name: 'TabList',
    template: '<div data-testid="mock-tablist"><slot /></div>',
  },
}))

vi.mock('primevue/tab', () => ({
  default: {
    name: 'Tab',
    props: ['value'],
    template: '<button type="button" data-testid="mock-tab"><slot /></button>',
  },
}))

vi.mock('primevue/tabpanels', () => ({
  default: {
    name: 'TabPanels',
    template: '<div data-testid="mock-tabpanels"><slot /></div>',
  },
}))

vi.mock('primevue/tabpanel', () => ({
  default: {
    name: 'TabPanel',
    props: ['value'],
    template: '<div data-testid="mock-tabpanel"><slot /></div>',
  },
}))

vi.mock('../../components/pipeline/composite/FieldMappingPair.vue', () => ({
  default: {
    name: 'FieldMappingPair',
    props: ['sourceFields', 'targetFields', 'mappings', 'direction'],
    template: '<div data-testid="mock-field-mapping-pair">{{ mappings ? Object.keys(mappings).length + " mapped" : "0 mapped" }}</div>',
  },
}))

vi.mock('../../composables/useApi', () => ({
  useApi: () => ({
    get: vi.fn().mockResolvedValue({
      fields: [
        { name: 'title', type: 'string', required: true },
        { name: 'body', type: 'string', required: false },
      ],
    }),
    post: vi.fn().mockResolvedValue({}),
  }),
}))

import SchemaMappingPanel from '../../components/pipeline/composite/SchemaMappingPanel.vue'
import { useCompositeStore } from '../../stores/compositeStore'
import type { CompositeDefinition } from '../../types/pipeline'

function composite(overrides: Partial<CompositeDefinition> = {}): CompositeDefinition {
  return {
    id: 'comp-1',
    name: 'Test Composite',
    description: null,
    version: '1.0.0',
    sub_pipeline_graph_json: {},
    parameter_ports_json: [],
    input_schema_id: null,
    output_schema_id: null,
    organisation_id: 'org-1',
    created_by: 'user-1',
    created_at: '2024-01-01T00:00:00Z',
    updated_at: '2024-01-01T00:00:00Z',
    ...overrides,
  }
}

describe('SchemaMappingPanel', () => {
  let pinia: ReturnType<typeof createPinia>

  // The `vi.mock` block above already keeps the real TabList out of this file,
  // so no PrimeVue timer is scheduled here today. Faking the timeout pair and
  // dropping anything still pending keeps that guarantee if a future edit
  // swaps a stub back for the real component: a leaked timer would otherwise
  // outlive the file and fire against a torn-down environment.
  beforeEach(() => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    pinia = createPinia()
    setActivePinia(pinia)
    vi.clearAllMocks()
  })

  afterEach(() => {
    vi.clearAllTimers()
    vi.useRealTimers()
  })

  it('renders without crashing', async () => {
    const store = useCompositeStore()
    store.composites = [
      composite({
        input_schema_id: 'schema-1',
        output_schema_id: 'schema-2',
      }),
    ]

    const wrapper = mount(SchemaMappingPanel, {
      props: {
        compositeRef: 'comp-1',
        inputMapping: {},
        outputMapping: {},
        precedingNodeSchemaId: null,
        downstreamNodeSchemaId: null,
      },
      global: { plugins: [pinia] },
    })
    await nextTick()
    await nextTick()
    await nextTick()

    expect(wrapper.exists()).toBe(true)
    expect(wrapper.text()).toContain('Schema Mapping')
  })

  it('shows empty state when no composite is selected', async () => {
    const wrapper = mount(SchemaMappingPanel, {
      props: {
        compositeRef: null,
        inputMapping: {},
        outputMapping: {},
        precedingNodeSchemaId: null,
        downstreamNodeSchemaId: null,
      },
      global: { plugins: [pinia] },
    })
    await nextTick()

    expect(wrapper.text()).toContain('No composite selected.')
  })

  it('shows JSON preview section', async () => {
    const store = useCompositeStore()
    store.composites = [
      composite(),
    ]

    const wrapper = mount(SchemaMappingPanel, {
      props: {
        compositeRef: 'comp-1',
        inputMapping: { title: 'title' },
        outputMapping: {},
        precedingNodeSchemaId: null,
        downstreamNodeSchemaId: null,
      },
      global: { plugins: [pinia] },
    })
    await nextTick()
    await nextTick()

    expect(wrapper.text()).toContain('JSON preview')
  })

  it('renders with mapping tab visible', async () => {
    const store = useCompositeStore()
    store.composites = [
      composite({
        input_schema_id: 'schema-1',
        output_schema_id: 'schema-2',
      }),
    ]

    const wrapper = mount(SchemaMappingPanel, {
      props: {
        compositeRef: 'comp-1',
        inputMapping: { title: 'title' },
        outputMapping: { result: 'output' },
        precedingNodeSchemaId: 'schema-prev',
        downstreamNodeSchemaId: 'schema-next',
      },
      global: { plugins: [pinia] },
    })
    await nextTick()
    await nextTick()
    await nextTick()

    expect(wrapper.exists()).toBe(true)
  })
})
