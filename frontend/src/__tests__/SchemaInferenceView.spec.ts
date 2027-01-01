import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount } from '@vue/test-utils'
import { nextTick } from 'vue'
import { useRouter } from 'vue-router'
import { setActivePinia, createPinia } from 'pinia'
import type { components } from '../lib/api/schema'
import type { ApiCall, ApiResponse } from './helpers/pipelineEditorViewApi'

const apiGetMock = vi.hoisted(() => vi.fn<ApiCall>())
const apiPostMock = vi.hoisted(() => vi.fn<ApiCall>())

vi.mock('../lib/api/client', () => ({
  api: {
    GET: apiGetMock,
    POST: apiPostMock,
  },
  getAccessToken: vi.fn().mockReturnValue('mock-token'),
}))

vi.mock('../lib/api/workspaces', () => ({
  resolveDefaultWorkspaceId: vi.fn().mockResolvedValue('ws-1'),
}))

import SchemaInferenceView from '../views/SchemaInferenceView.vue'

type Connector = Pick<
  components['schemas']['ConnectorResponse'],
  'id' | 'name' | 'connector_type_id'
>

type SchemaInferResponse = components['schemas']['SchemaInferResponse']

interface DraftSchema {
  name: string
  description: string | null
  fields: Array<{ name: string; type: string; required: boolean; description: string | null }>
}

interface SchemaInferenceVm {
  connectors: Connector[]
  selectedConnectorId: string
  draftSchema: DraftSchema | null
  showRawJson: boolean
}

function isSchemaInferenceVm(value: unknown): value is SchemaInferenceVm {
  if (typeof value !== 'object' || value === null) return false
  if (!('connectors' in value) || !Array.isArray(value.connectors)) return false
  if (!('selectedConnectorId' in value) || typeof value.selectedConnectorId !== 'string') return false
  if (!('showRawJson' in value) || typeof value.showRawJson !== 'boolean') return false
  return (
    'draftSchema' in value &&
    (value.draftSchema === null ||
      (typeof value.draftSchema === 'object' && value.draftSchema !== null))
  )
}

function viewVm(wrapper: { vm: unknown }): SchemaInferenceVm {
  const vm = wrapper.vm
  if (!isSchemaInferenceVm(vm)) {
    throw new Error('mounted instance does not expose the SchemaInferenceView bindings')
  }
  return vm
}

const CONNECTORS: Connector[] = [
  { id: 'conn-1', name: 'GitHub', connector_type_id: 'github' },
  { id: 'conn-2', name: 'Jira', connector_type_id: 'jira' },
]

const INFER_OK: SchemaInferResponse = {
  definition_json: {
    type: 'object',
    properties: {
      title: { type: 'string', description: 'Issue title' },
      priority: { type: 'number' },
    },
    required: ['title'],
  },
  sample_count: 2,
  suggestion_name: 'Inferred from GitHub',
  suggestion_description: 'Auto-inferred schema from GitHub (issues, 2 samples)',
}

describe('SchemaInferenceView', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    // PageTabs resolves tier-locked state via the plan store (FAR-47).
    setActivePinia(createPinia())
    apiGetMock.mockResolvedValue({ data: { items: [] }, error: undefined })
    apiPostMock.mockResolvedValue({ data: null, error: undefined })
  })

  async function mountView() {
    const wrapper = mount(SchemaInferenceView, {
      global: {
        stubs: { RouterLink: true },
      },
    })
    await nextTick()
    await nextTick()
    return wrapper
  }

  it('renders without crashing', async () => {
    const wrapper = await mountView()
    expect(wrapper.exists()).toBe(true)
    expect(wrapper.text()).toContain('Schema Inference')
    expect(wrapper.find('header.page-header + .page-tabs-wrapper').exists()).toBe(true)
    expect(wrapper.findAll('header.page-header + .page-tabs-wrapper .page-tab')).toHaveLength(3)
  })

  it('loads connectors on mount and populates the dropdown list', async () => {
    apiGetMock.mockResolvedValue({ data: { items: CONNECTORS }, error: undefined })
    const wrapper = await mountView()
    const connectors = viewVm(wrapper).connectors
    expect(connectors).toHaveLength(2)
    expect(connectors.map((c) => c.name)).toEqual(['GitHub', 'Jira'])
  })

  it('shows the no-connectors hint when the connector list is empty', async () => {
    const wrapper = await mountView()
    expect(wrapper.text()).toContain('No connectors available')
  })

  it('shows an error message when connector loading fails', async () => {
    apiGetMock.mockResolvedValue({ data: undefined, error: { detail: 'connector fetch exploded' } })
    const wrapper = await mountView()
    expect(wrapper.text()).toContain('Failed to load connectors')
    expect(wrapper.text()).toContain('connector fetch exploded')
  })

  it('offers Retry on a failed connectors load and re-fetches on click (FAR-1655)', async () => {
    apiGetMock.mockResolvedValue({ data: undefined, error: { detail: 'connector fetch exploded' } })
    const wrapper = await mountView()
    expect(wrapper.text()).toContain('connector fetch exploded')

    const retry = wrapper.find('[data-testid="error-alert-retry"]')
    expect(retry.exists()).toBe(true)

    apiGetMock.mockResolvedValue({ data: { items: CONNECTORS }, error: undefined })
    await retry.trigger('click')
    await nextTick()
    await nextTick()

    const connectors = viewVm(wrapper).connectors
    expect(connectors).toHaveLength(2)
    expect(wrapper.find('[data-testid="error-alert-retry"]').exists()).toBe(false)
  })

  it('disables the infer button until a connector and resource type are selected', async () => {
    apiGetMock.mockResolvedValue({ data: { items: CONNECTORS }, error: undefined })
    const wrapper = await mountView()
    const button = wrapper.find('[data-testid="schema-inference-infer-schema"]')
    expect(button.attributes('disabled')).toBeDefined()

    viewVm(wrapper).selectedConnectorId = 'conn-1'
    await wrapper.find('[data-testid="schema-inference-resource-type"]').setValue('issues')
    await nextTick()
    expect(wrapper.find('[data-testid="schema-inference-infer-schema"]').attributes('disabled')).toBeUndefined()
  })

  it('calls the infer endpoint with the sample_query body and renders the draft fields', async () => {
    apiGetMock.mockResolvedValue({ data: { items: CONNECTORS }, error: undefined })
    apiPostMock.mockResolvedValue({ data: INFER_OK, error: undefined })
    const wrapper = await mountView()

    viewVm(wrapper).selectedConnectorId = 'conn-1'
    await wrapper.find('[data-testid="schema-inference-resource-type"]').setValue('issues')
    await wrapper.find('[data-testid="schema-inference-infer-schema"]').trigger('click')
    await nextTick()
    await nextTick()

    expect(apiPostMock).toHaveBeenCalledWith('/api/v1/schemas/infer', {
      body: {
        connector_instance_id: 'conn-1',
        sample_query: { resource: 'issues', filters: {}, limit: 200, query: undefined },
      },
    })
    expect(wrapper.text()).toContain('Inferred from GitHub')
    expect(wrapper.text()).toContain('title')
    expect(wrapper.text()).toContain('priority')
  })

  it('shows the no-fields hint when the inferred definition has no properties', async () => {
    apiGetMock.mockResolvedValue({ data: { items: CONNECTORS }, error: undefined })
    apiPostMock.mockResolvedValue({
      data: {
        definition_json: { type: 'object', properties: {} },
        sample_count: 0,
        suggestion_name: 'Empty schema',
        suggestion_description: null,
      },
      error: undefined,
    })
    const wrapper = await mountView()

    viewVm(wrapper).selectedConnectorId = 'conn-1'
    await wrapper.find('[data-testid="schema-inference-resource-type"]').setValue('issues')
    await wrapper.find('[data-testid="schema-inference-infer-schema"]').trigger('click')
    await nextTick()
    await nextTick()

    expect(wrapper.text()).toContain('No fields inferred.')
    expect(wrapper.findAll('tbody tr')).toHaveLength(0)
  })

  it('shows the inference error message when the API call fails', async () => {
    apiGetMock.mockResolvedValue({ data: { items: CONNECTORS }, error: undefined })
    apiPostMock.mockResolvedValue({ data: undefined, error: { detail: 'LLM returned garbage' } })
    const wrapper = await mountView()

    viewVm(wrapper).selectedConnectorId = 'conn-1'
    await wrapper.find('[data-testid="schema-inference-resource-type"]').setValue('issues')
    await wrapper.find('[data-testid="schema-inference-infer-schema"]').trigger('click')
    await nextTick()
    await nextTick()

    expect(wrapper.text()).toContain('Schema inference failed')
    expect(wrapper.text()).toContain('LLM returned garbage')
  })

  it('publishes the draft as a schema envelope + version and navigates to the library', async () => {
    apiGetMock.mockResolvedValue({ data: { items: CONNECTORS }, error: undefined })
    apiPostMock
      .mockResolvedValueOnce({ data: INFER_OK, error: undefined })
      .mockResolvedValueOnce({ data: { id: 'schema-1', name: 'Inferred from GitHub' }, error: undefined })
      .mockResolvedValueOnce({ data: {}, error: undefined })
    const router = useRouter()
    const wrapper = await mountView()

    viewVm(wrapper).selectedConnectorId = 'conn-1'
    await wrapper.find('[data-testid="schema-inference-resource-type"]').setValue('issues')
    await wrapper.find('[data-testid="schema-inference-infer-schema"]').trigger('click')
    await nextTick()
    await nextTick()

    await wrapper.find('[data-testid="schema-inference-publish"]').trigger('click')
    await nextTick()
    await nextTick()

    expect(apiPostMock).toHaveBeenCalledWith('/api/v1/schemas', {
      body: { name: 'Inferred from GitHub', description: 'Auto-inferred schema from GitHub (issues, 2 samples)', workspace_id: 'ws-1' },
    })
    expect(apiPostMock).toHaveBeenCalledWith('/api/v1/schemas/{schema_id}/versions', {
      params: { path: { schema_id: 'schema-1' } },
      body: {
        version: 'v1',
        version_number: 1,
        definition_json: INFER_OK.definition_json,
        published: true,
      },
    })
    expect(wrapper.text()).toContain('published')

    await vi.waitFor(() => expect(router.push).toHaveBeenCalledWith({ name: 'library' }), { timeout: 3000 })
  })

  it('shows the publish error when creating the schema envelope fails', async () => {
    apiGetMock.mockResolvedValue({ data: { items: CONNECTORS }, error: undefined })
    apiPostMock
      .mockResolvedValueOnce({ data: INFER_OK, error: undefined })
      .mockResolvedValueOnce({ data: undefined, error: { detail: 'name already exists' } })
    const wrapper = await mountView()

    viewVm(wrapper).selectedConnectorId = 'conn-1'
    await wrapper.find('[data-testid="schema-inference-resource-type"]').setValue('issues')
    await wrapper.find('[data-testid="schema-inference-infer-schema"]').trigger('click')
    await nextTick()
    await nextTick()

    await wrapper.find('[data-testid="schema-inference-publish"]').trigger('click')
    await nextTick()
    await nextTick()

    expect(wrapper.text()).toContain('Publish failed')
    expect(wrapper.text()).toContain('name already exists')
  })

  it('shows the loading skeleton while connectors are being fetched', async () => {
    let resolveGet: (value: ApiResponse) => void = () => {}
    apiGetMock.mockReturnValue(
      new Promise<ApiResponse>((resolve) => {
        resolveGet = resolve
      }),
    )
    const wrapper = mount(SchemaInferenceView, {
      global: {
        stubs: { RouterLink: true },
      },
    })
    await nextTick()
    expect(wrapper.find('[data-testid="schema-inference-loading-skeleton"]').exists()).toBe(true)

    resolveGet({ data: { items: CONNECTORS }, error: undefined })
    await nextTick()
    await nextTick()
    expect(wrapper.find('[data-testid="schema-inference-loading-skeleton"]').exists()).toBe(false)
  })

  it('shows an error message when the connector request throws', async () => {
    apiGetMock.mockRejectedValue(new Error('network down'))
    const wrapper = await mountView()
    expect(wrapper.text()).toContain('Failed to load connectors')
    expect(wrapper.text()).toContain('network down')
  })

  it('renders an em dash when the inferred schema has no description', async () => {
    apiGetMock.mockResolvedValue({ data: { items: CONNECTORS }, error: undefined })
    apiPostMock.mockResolvedValue({ data: { ...INFER_OK, suggestion_description: null }, error: undefined })
    const wrapper = await mountView()

    const vm = viewVm(wrapper)
    vm.selectedConnectorId = 'conn-1'
    await wrapper.find('[data-testid="schema-inference-resource-type"]').setValue('issues')
    await wrapper.find('[data-testid="schema-inference-infer-schema"]').trigger('click')
    await nextTick()
    await nextTick()

    const draft = vm.draftSchema
    if (!draft) throw new Error('draftSchema was not populated after inference')
    expect(draft.description).toBeNull()
    expect(wrapper.text()).toContain('—')
  })

  it('toggles the raw JSON viewer', async () => {
    apiGetMock.mockResolvedValue({ data: { items: CONNECTORS }, error: undefined })
    apiPostMock.mockResolvedValue({ data: INFER_OK, error: undefined })
    const wrapper = await mountView()

    const vm = viewVm(wrapper)
    vm.selectedConnectorId = 'conn-1'
    await wrapper.find('[data-testid="schema-inference-resource-type"]').setValue('issues')
    await wrapper.find('[data-testid="schema-inference-infer-schema"]').trigger('click')
    await nextTick()
    await nextTick()

    const toggle = wrapper.find('[data-testid="schema-inference-toggle-raw-json"]')
    expect(toggle.attributes('aria-expanded')).toBe('false')
    expect(vm.showRawJson).toBe(false)

    await toggle.trigger('click')
    await nextTick()
    expect(toggle.attributes('aria-expanded')).toBe('true')
    expect(vm.showRawJson).toBe(true)
    expect(wrapper.find('#schema-inference-raw-json').exists()).toBe(true)

    await toggle.trigger('click')
    await nextTick()
    expect(toggle.attributes('aria-expanded')).toBe('false')
  })

  it('shows the inference error message when the infer request throws', async () => {
    apiGetMock.mockResolvedValue({ data: { items: CONNECTORS }, error: undefined })
    apiPostMock.mockRejectedValue(new Error('socket hangup'))
    const wrapper = await mountView()

    viewVm(wrapper).selectedConnectorId = 'conn-1'
    await wrapper.find('[data-testid="schema-inference-resource-type"]').setValue('issues')
    await wrapper.find('[data-testid="schema-inference-infer-schema"]').trigger('click')
    await nextTick()
    await nextTick()

    expect(wrapper.text()).toContain('Schema inference failed')
    expect(wrapper.text()).toContain('socket hangup')
  })

  it('shows the publish error when creating the schema returns no data', async () => {
    apiGetMock.mockResolvedValue({ data: { items: CONNECTORS }, error: undefined })
    apiPostMock
      .mockResolvedValueOnce({ data: INFER_OK, error: undefined })
      .mockResolvedValueOnce({ data: null, error: undefined })
    const wrapper = await mountView()

    viewVm(wrapper).selectedConnectorId = 'conn-1'
    await wrapper.find('[data-testid="schema-inference-resource-type"]').setValue('issues')
    await wrapper.find('[data-testid="schema-inference-infer-schema"]').trigger('click')
    await nextTick()
    await nextTick()

    await wrapper.find('[data-testid="schema-inference-publish"]').trigger('click')
    await nextTick()
    await nextTick()

    expect(wrapper.text()).toContain('Publish failed: no response')
  })

  it('shows the publish error when creating the schema version fails', async () => {
    apiGetMock.mockResolvedValue({ data: { items: CONNECTORS }, error: undefined })
    apiPostMock
      .mockResolvedValueOnce({ data: INFER_OK, error: undefined })
      .mockResolvedValueOnce({ data: { id: 'schema-1', name: 'Inferred from GitHub' }, error: undefined })
      .mockResolvedValueOnce({ data: undefined, error: { detail: 'version conflict' } })
    const wrapper = await mountView()

    viewVm(wrapper).selectedConnectorId = 'conn-1'
    await wrapper.find('[data-testid="schema-inference-resource-type"]').setValue('issues')
    await wrapper.find('[data-testid="schema-inference-infer-schema"]').trigger('click')
    await nextTick()
    await nextTick()

    await wrapper.find('[data-testid="schema-inference-publish"]').trigger('click')
    await nextTick()
    await nextTick()

    expect(wrapper.text()).toContain('Publish failed')
    expect(wrapper.text()).toContain('version conflict')
  })

  it('shows the publish error when the publish request throws', async () => {
    apiGetMock.mockResolvedValue({ data: { items: CONNECTORS }, error: undefined })
    apiPostMock
      .mockResolvedValueOnce({ data: INFER_OK, error: undefined })
      .mockRejectedValueOnce(new Error('server exploded'))
    const wrapper = await mountView()

    viewVm(wrapper).selectedConnectorId = 'conn-1'
    await wrapper.find('[data-testid="schema-inference-resource-type"]').setValue('issues')
    await wrapper.find('[data-testid="schema-inference-infer-schema"]').trigger('click')
    await nextTick()
    await nextTick()

    await wrapper.find('[data-testid="schema-inference-publish"]').trigger('click')
    await nextTick()
    await nextTick()

    expect(wrapper.text()).toContain('Publish failed')
    expect(wrapper.text()).toContain('server exploded')
  })
})
