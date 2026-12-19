import { describe, it, expect, vi, beforeEach } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { nextTick as vueNextTick } from 'vue'
import type { Mock } from 'vitest'

async function nextTick() { await vueNextTick(); await flushPromises() }

vi.mock('../lib/api/client', () => ({
  api: {
    GET: vi.fn(),
    POST: vi.fn(),
    PUT: vi.fn(),
    DELETE: vi.fn(),
  },
  getAccessToken: vi.fn().mockReturnValue('mock-token'),
}))

import OnboardingWizard from '../views/OnboardingWizard.vue'
import FirstRunFastPath from '../components/onboarding/FirstRunFastPath.vue'
import AppSelect from '../components/shared/AppSelect.vue'
import { api } from '../lib/api/client'

const connector = (id: string, name: string, over: Record<string, unknown> = {}) => ({
  id,
  name,
  connector_type_id: 'github',
  status: 'active',
  config_json: {},
  ...over,
})

const inferResponse = {
  suggestion_name: 'GitHub Issues',
  suggestion_description: 'Fields for issues',
  definition_json: {
    type: 'object',
    properties: {
      title: { type: 'string', description: 'Issue title' },
      points: { type: 'number' },
    },
    required: ['title'],
  },
}

// The default fixture is an INSTALLABLE primitive: the onboarding endpoint
// accepts only `library_collection`, `pipeline_template` and `workflow`, so a
// test that selects item[0] must select something production accepts.
const libraryItem = (id: string, over: Record<string, unknown> = {}) => ({
  id,
  primitive_type: 'library_collection',
  name: `Item ${id}`,
  description: `Description ${id}`,
  tags: ['deploy', 'ci'],
  visibility: 'org',
  ...over,
})

const simplestWorkflowItem = {
  id: 'lib-simplest',
  primitive_type: 'workflow',
  name: 'Simplest Workflow',
  slug: 'simplest-workflow',
  description: 'One agent, no connectors',
  tags: ['simplest-workflow'],
  visibility: 'org',
}

const firstRunCompletedRun = {
  run_id: 'run-1',
  status: 'complete',
  pipeline_id: 'materialised-pipe-1',
  langgraph_thread_id: 'thread-1',
  total_cost_usd: '0.0123',
  aggregate_cost_usd: '0.0123',
  child_runs_cost_usd: '0.000000',
  child_runs_count: 0,
  token_consumption: { total_tokens: 150 },
  gate_fired: false,
  guardrail_summary: null,
}

const firstRunIo = {
  run_id: 'run-1',
  status: 'complete',
  outputs_json: { 'spec-implementer': { output: 'Done: implemented greet()' } },
  stdout_total_length: 0,
  stderr_total_length: 0,
}

function mockApis(over: {
  connectors?: unknown
  connectorsError?: boolean
  library?: unknown
  libraryError?: boolean
  modelBackends?: number
  modelBackendItems?: unknown[]
  run?: unknown
  runIo?: unknown
  runLogs?: unknown
  runChecks?: unknown
} = {}) {
  ;(api.GET as Mock).mockImplementation(async (url: string) => {
    if (url === '/api/v1/connectors') {
      if (over.connectorsError) throw new Error('connectors offline')
      return { data: { items: over.connectors ?? [connector('conn-1', 'My GitHub')] }, error: undefined }
    }
    if (url === '/api/v1/libraries') {
      if (over.libraryError) return { data: undefined, error: { detail: 'library offline' } }
      return { data: { items: over.library ?? [libraryItem('lib-1'), libraryItem('lib-2', { primitive_type: 'pipeline_template', tags: [] })] }, error: undefined }
    }
    if (url === '/api/v1/model-backends') {
      const items = over.modelBackendItems ?? []
      return { data: { total: over.modelBackends ?? items.length, items }, error: undefined }
    }
    if (url === '/api/v1/runs/{run_id}') {
      return { data: over.run ?? firstRunCompletedRun, error: undefined }
    }
    if (url === '/api/v1/runs/{run_id}/io') {
      return { data: over.runIo ?? firstRunIo, error: undefined }
    }
    if (url === '/api/v1/runs/{run_id}/logs') {
      return { data: over.runLogs ?? { run_id: 'run-1', entries: [] }, error: undefined }
    }
    if (url === '/api/v1/runs/{run_id}/checks') {
      return { data: over.runChecks ?? { items: [], total: 0, page: 1, page_size: 20 }, error: undefined }
    }
    return { data: { items: [] }, error: undefined }
  })
  ;(api.POST as Mock).mockImplementation(async (url: string) => {
    if (url === '/api/v1/schemas/infer') return { data: inferResponse, error: undefined }
    if (url === '/api/v1/schemas') return { data: { id: 'schema-1' }, error: undefined }
    if (url === '/api/v1/schemas/{schema_id}/versions') return { data: { id: 'ver-1' }, error: undefined }
    if (url === '/api/v1/pipelines') return { data: { id: 'pipe-1', name: 'My Pipeline' }, error: undefined }
    if (url === '/api/v1/libraries/{primitive_id}/onboarding-pipeline') {
       return {
         data: {
           pipeline_id: 'materialised-pipe-1',
           pipeline_name: 'Materialised Pipeline',
           primitive_id: 'lib-1',
           bundle_version: '1.0',
           already_installed: false,
           installed_entities: [{ entity_type: 'pipeline', entity_id: 'materialised-pipe-1' }],
           readiness: { runnable: true, unmet: [] },
           connector_checklist: [],
           warnings: [],
         },
         error: undefined,
       }
     }
    if (url === '/api/v1/runs') return { data: { id: 'run-1', run_id: 'run-1' }, error: undefined }
    return { data: null, error: undefined }
  })
}

// A library item whose materialised pipeline exists but cannot run yet, plus
// the legacy empty-pipeline endpoint. Used by the readiness tests.
function mockNotRunnableMaterialisation() {
  ;(api.POST as Mock).mockImplementation(async (url: string) => {
    if (url === '/api/v1/schemas/infer') return { data: inferResponse, error: undefined }
    if (url === '/api/v1/schemas') return { data: { id: 'schema-1' }, error: undefined }
    if (url === '/api/v1/schemas/{schema_id}/versions') return { data: { id: 'ver-1' }, error: undefined }
    if (url === '/api/v1/pipelines') return { data: { id: 'pipe-1', name: 'My Pipeline' }, error: undefined }
    if (url === '/api/v1/libraries/{primitive_id}/onboarding-pipeline') {
      return {
        data: {
          pipeline_id: 'blocked-pipe-1',
          pipeline_name: 'Blocked Pipeline',
          primitive_id: 'lib-1',
          bundle_version: '1.0',
          already_installed: false,
          installed_entities: [{ entity_type: 'pipeline', entity_id: 'blocked-pipe-1' }],
          readiness: {
            runnable: false,
            unmet: [
              { code: 'connector.unbound', detail: "Connector 'github' is not configured and bound in this organisation" },
              { code: 'model_backend.missing', detail: 'The organisation has no active model backend' },
            ],
          },
          connector_checklist: [{ connector_type_id: 'github', status: 'pending' }],
          warnings: ['Re-provision the connector before running.'],
        },
        error: undefined,
      }
    }
    return { data: null, error: undefined }
  })
}

// Drives step 4/5 to a created, non-runnable materialised pipeline.
async function materialiseBlockedPipeline(wrapper: ReturnType<typeof mountWizard>) {
  await wrapper.findAll('[data-testid="onboarding-wizard-library-item"]')[0].trigger('click')
  await clickNext(wrapper)
  await wrapper.find('[data-testid="onboarding-wizard-pipeline-name"]').setValue('Blocked Pipeline')
  await wrapper.find('[data-testid="onboarding-wizard-create-pipeline"]').trigger('click')
  await nextTick()
}

function mountWizard() {
  return mount(OnboardingWizard)
}

async function clickNext(wrapper: ReturnType<typeof mountWizard>) {
  await wrapper.find('[data-testid="onboarding-wizard-next"]').trigger('click')
  await nextTick()
}

async function clickPrevious(wrapper: ReturnType<typeof mountWizard>) {
  await wrapper.find('[data-testid="onboarding-wizard-previous"]').trigger('click')
  await nextTick()
}

// Drives the wizard to step 2 (Run Inference): a connector must be selected.
async function advanceToStep2() {
  const wrapper = mountWizard()
  await nextTick()
  await clickNext(wrapper)
  await wrapper.find('[data-testid="onboarding-wizard-connector-card"]').trigger('click')
  await nextTick()
  await clickNext(wrapper)
  return wrapper
}

// Drives the wizard to step 3 (Review Schemas): inference must have run.
async function advanceToStep3() {
  const wrapper = await advanceToStep2()
  await wrapper.find('[data-testid="onboarding-wizard-resource-type"]').setValue('issues')
  await wrapper.find('[data-testid="onboarding-wizard-infer-schema"]').trigger('click')
  await nextTick()
  await clickNext(wrapper)
  return wrapper
}

// Drives the wizard to step 4 (Browse Library): the schema must be saved.
async function advanceToStep4() {
  const wrapper = await advanceToStep3()
  await wrapper.find('[data-testid="onboarding-wizard-confirm-save-schema"]').trigger('click')
  await nextTick()
  await clickNext(wrapper)
  return wrapper
}

// Drives the wizard to step 5 (Wire Pipeline), saving the schema on the way.
async function advanceToStep5() {
  const wrapper = await advanceToStep4()
  await clickNext(wrapper) // -> step 5
  return wrapper
}

// Drives the wizard to step 6 (Telemetry), creating the pipeline on the way.
async function advanceToTelemetry() {
  const wrapper = await advanceToStep5()
  await wrapper.find('[data-testid="onboarding-wizard-pipeline-name"]').setValue('My Pipeline')
  await wrapper.find('[data-testid="onboarding-wizard-create-pipeline"]').trigger('click')
  await nextTick()
  await clickNext(wrapper) // -> step 6 (telemetry)
  return wrapper
}

// Drives the wizard to step 7 (Done) by creating the pipeline and skipping telemetry.
async function advanceToDone() {
  const wrapper = await advanceToTelemetry()
  // Telemetry step: click skip-to-end or next to advance to Done
  await clickNext(wrapper) // -> step 7 (Done)
  return wrapper
}

beforeEach(() => {
  vi.clearAllMocks()
  mockApis()
})

describe('OnboardingWizard — navigation & gating', () => {
  it('renders the step frame through the BaseCard primitive', async () => {
    const wrapper = mountWizard()
    await nextTick()

    const stepTitle = wrapper.get('h2')
    expect(stepTitle.text()).toContain('Welcome')
    // The step frame is the element holding the step header. `card-base` exists
    // only on BaseCard's own root (components/ui/BaseCard.vue); the hand-rolled
    // <div> this replaced carried neither class, so this fails unless the frame
    // is rendered by the primitive (FAR-2769).
    const frame = stepTitle.element.closest('.card-base')
    expect(frame).not.toBeNull()
    expect(frame!.classList.contains('card')).toBe(true)
  })

  it('renders the welcome step with the 6-step guide', async () => {
    const wrapper = mountWizard()
    await nextTick()
    expect(wrapper.text()).toContain('SDLC Onboarding')
    expect(wrapper.text()).toContain('Welcome')
    expect(wrapper.text()).toContain('Connect Tools:')
    expect(wrapper.text()).toContain('Wire Pipeline:')
    expect(wrapper.find('[data-testid="onboarding-wizard-previous"]').exists()).toBe(false)
  })

  it('loads connectors as soon as the wizard mounts', async () => {
    mountWizard()
    await nextTick()
    expect(api.GET).toHaveBeenCalledWith('/api/v1/connectors')
  })

  it('step 1 disables Next until a connector is selected, then proceeds', async () => {
    const wrapper = mountWizard()
    await nextTick()
    await clickNext(wrapper)

    expect(wrapper.text()).toContain('Connect Tools')
    expect(wrapper.text()).toContain('My GitHub')
    expect(wrapper.find('[data-testid="onboarding-wizard-next"]').attributes('disabled')).toBeDefined()

    await wrapper.find('[data-testid="onboarding-wizard-connector-card"]').trigger('click')
    await nextTick()
    expect(wrapper.find('[data-testid="onboarding-wizard-next"]').attributes('disabled')).toBeUndefined()
  })

  it('step 1 shows the empty state with a create-connector link when none exist', async () => {
    mockApis({ connectors: [] })
    const wrapper = mountWizard()
    await nextTick()
    await clickNext(wrapper)
    expect(wrapper.text()).toContain('No connectors found.')
    expect(wrapper.find('[data-testid="onboarding-wizard-create-connector"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="onboarding-wizard-connector-card"]').exists()).toBe(false)
  })

  it('step 1 shows the connectors load failure', async () => {
    mockApis({ connectorsError: true })
    const wrapper = mountWizard()
    await nextTick()
    await clickNext(wrapper)
    expect(wrapper.text()).toContain('Failed to load connectors:')
    expect(wrapper.text()).toContain('connectors offline')
    // FAR-1669: rendered via the shared ErrorAlert with a wired Retry.
    expect(wrapper.findAll('button').filter((b) => b.text() === 'Retry')).toHaveLength(1)
  })

  it('previous returns to the prior step and skip-to-end jumps to Done', async () => {
    const wrapper = await advanceToStep2()
    await clickPrevious(wrapper)
    expect(wrapper.text()).toContain('Connect Tools')

    await clickNext(wrapper) // back to step 2
    await wrapper.find('[data-testid="onboarding-wizard-skip-to-end"]').trigger('click')
    await nextTick()
    expect(wrapper.text()).toContain("You're all set!")
  })

  it('step 3 shows the no-schema message when reached without a draft', async () => {
    const wrapper = mountWizard()
    await nextTick()
    const vm = wrapper.vm as unknown as { currentStep: number }
    vm.currentStep = 3
    await nextTick()
    expect(wrapper.text()).toContain('No schema inferred yet.')
  })
})

describe('OnboardingWizard — inference (step 2)', () => {
  it('disables Infer until a resource type is entered, then POSTs and renders the draft fields', async () => {
    const wrapper = await advanceToStep2()

    const inferBtn = wrapper.find('[data-testid="onboarding-wizard-infer-schema"]')
    expect(inferBtn.attributes('disabled')).toBeDefined()

    await wrapper.find('[data-testid="onboarding-wizard-resource-type"]').setValue(' issues ')
    await nextTick()
    expect(wrapper.find('[data-testid="onboarding-wizard-infer-schema"]').attributes('disabled')).toBeUndefined()

    await wrapper.find('[data-testid="onboarding-wizard-infer-schema"]').trigger('click')
    await nextTick()

    expect(api.POST).toHaveBeenCalledTimes(1)
    const [url, opts] = (api.POST as Mock).mock.calls[0]
    expect(url).toBe('/api/v1/schemas/infer')
    expect(opts.body).toEqual({
      connector_instance_id: 'conn-1',
      sample_query: { resource: 'issues', filters: {}, limit: 200 },
    })

    expect(wrapper.text()).toContain('Draft: GitHub Issues')
    expect(wrapper.text()).toContain('title')
    expect(wrapper.text()).toContain('Issue title')
    expect(wrapper.text()).toContain('points')
    // required flag rendering: title yes, points no (locale renders lowercase)
    const rows = wrapper.findAll('tbody tr')
    expect(rows).toHaveLength(2)
    expect(rows[0].text()).toContain('yes')
    expect(rows[1].text()).toContain('no')
  })

  it('shows the no-fields hint when the inferred definition has no properties', async () => {
    ;(api.POST as Mock).mockImplementation(async (url: string) => {
      if (url === '/api/v1/schemas/infer') {
        return {
          data: {
            suggestion_name: 'Empty schema',
            suggestion_description: null,
            definition_json: { type: 'object', properties: {} },
          },
          error: undefined,
        }
      }
      return { data: null, error: undefined }
    })
    const wrapper = await advanceToStep2()
    await wrapper.find('[data-testid="onboarding-wizard-resource-type"]').setValue('issues')
    await wrapper.find('[data-testid="onboarding-wizard-infer-schema"]').trigger('click')
    await nextTick()

    expect(wrapper.text()).toContain('Draft: Empty schema')
    expect(wrapper.text()).toContain('No fields inferred.')
    expect(wrapper.findAll('tbody tr')).toHaveLength(0)
  })

  it('shows the inference failure from the error envelope', async () => {
    ;(api.POST as Mock).mockImplementation(async (url: string) => {
      if (url === '/api/v1/schemas/infer') return { data: undefined, error: { detail: 'inference blew up' } }
      return { data: null, error: undefined }
    })
    const wrapper = await advanceToStep2()
    await wrapper.find('[data-testid="onboarding-wizard-resource-type"]').setValue('issues')
    await wrapper.find('[data-testid="onboarding-wizard-infer-schema"]').trigger('click')
    await nextTick()
    expect(wrapper.text()).toContain('Schema inference failed:')
    expect(wrapper.text()).toContain('inference blew up')
    // Next stays disabled without a draft schema.
    expect(wrapper.find('[data-testid="onboarding-wizard-next"]').attributes('disabled')).toBeDefined()
  })
})

describe('OnboardingWizard — save schema (step 3)', () => {
  it('saves the schema and publishes v1, then gates on the published id', async () => {
    const wrapper = await advanceToStep3()

    const nameInput = wrapper.find('[data-testid="onboarding-wizard-schema-name"]')
    expect((nameInput.element as HTMLInputElement).value).toBe('GitHub Issues')
    await nameInput.setValue('Renamed Schema')
    await wrapper.find('[data-testid="onboarding-wizard-schema-description"]').setValue('Updated description')

    await wrapper.find('[data-testid="onboarding-wizard-confirm-save-schema"]').trigger('click')
    await nextTick()

    // calls[0] is the inference POST; then schema create + version publish.
    expect(api.POST).toHaveBeenCalledTimes(3)
    const [, schemaCall] = (api.POST as Mock).mock.calls[1]
    expect(schemaCall.body).toEqual({ name: 'Renamed Schema', description: 'Updated description' })
    const [versionUrl, versionOpts] = (api.POST as Mock).mock.calls[2]
    expect(versionUrl).toBe('/api/v1/schemas/{schema_id}/versions')
    expect(versionOpts.params.path.schema_id).toBe('schema-1')
    expect(versionOpts.body).toMatchObject({ version: 'v1', version_number: 1, published: true })
    expect(versionOpts.body.definition_json).toEqual(inferResponse.definition_json)

    expect(wrapper.text()).toContain('Schema "Renamed Schema" saved.')
    expect(wrapper.find('[data-testid="onboarding-wizard-next"]').attributes('disabled')).toBeUndefined()
  })

  it('shows the save failure when schema creation returns an error envelope', async () => {
    ;(api.POST as Mock).mockImplementation(async (url: string) => {
      if (url === '/api/v1/schemas/infer') return { data: inferResponse, error: undefined }
      if (url === '/api/v1/schemas') return { data: undefined, error: { detail: 'duplicate schema name' } }
      return { data: null, error: undefined }
    })
    const wrapper = await advanceToStep3()
    await wrapper.find('[data-testid="onboarding-wizard-confirm-save-schema"]').trigger('click')
    await nextTick()
    expect(wrapper.text()).toContain('Save failed:')
    expect(wrapper.text()).toContain('duplicate schema name')
    expect(wrapper.find('[data-testid="onboarding-wizard-next"]').attributes('disabled')).toBeDefined()
  })

  it('shows the save failure when the version publish fails', async () => {
    ;(api.POST as Mock).mockImplementation(async (url: string) => {
      if (url === '/api/v1/schemas/infer') return { data: inferResponse, error: undefined }
      if (url === '/api/v1/schemas/{schema_id}/versions') return { data: undefined, error: { detail: 'version rejected' } }
      if (url === '/api/v1/schemas') return { data: { id: 'schema-1' }, error: undefined }
      return { data: null, error: undefined }
    })
    const wrapper = await advanceToStep3()
    await wrapper.find('[data-testid="onboarding-wizard-confirm-save-schema"]').trigger('click')
    await nextTick()
    expect(wrapper.text()).toContain('Save failed:')
    expect(wrapper.text()).toContain('version rejected')
  })

  it('shows the no-response failure when schema creation returns nothing', async () => {
    ;(api.POST as Mock).mockImplementation(async (url: string) => {
      if (url === '/api/v1/schemas/infer') return { data: inferResponse, error: undefined }
      if (url === '/api/v1/schemas') return { data: undefined, error: undefined }
      return { data: null, error: undefined }
    })
    const wrapper = await advanceToStep3()
    await wrapper.find('[data-testid="onboarding-wizard-confirm-save-schema"]').trigger('click')
    await nextTick()
    expect(wrapper.text()).toContain('Save failed: no response')
  })
})

describe('OnboardingWizard — library (step 4)', () => {
  it('loads the library when the step opens and renders items', async () => {
    const wrapper = await advanceToStep4()
    await nextTick()

    expect(api.GET).toHaveBeenCalledWith('/api/v1/libraries', { params: { query: { page: 1, page_size: 50 } } })
    const items = wrapper.findAll('[data-testid="onboarding-wizard-library-item"]')
    expect(items).toHaveLength(2)
    expect(wrapper.text()).toContain('Item lib-1')
    expect(wrapper.text()).toContain('deploy')
  })

  it('filters items by the search box and by type', async () => {
    const wrapper = await advanceToStep4()

    await wrapper.find('[data-testid="onboarding-wizard-library-search"]').setValue('Item lib-2')
    await nextTick()
    expect(wrapper.findAll('[data-testid="onboarding-wizard-library-item"]')).toHaveLength(1)

    await wrapper.find('[data-testid="onboarding-wizard-library-search"]').setValue('')
    const vm = wrapper.vm as unknown as { libraryTypeFilter: string }
    vm.libraryTypeFilter = 'library_collection'
    await nextTick()
    const filtered = wrapper.findAll('[data-testid="onboarding-wizard-library-item"]')
    expect(filtered).toHaveLength(1)
    expect(filtered[0].text()).toContain('Item lib-1')
  })

  it('lists only installable primitives and offers an installable-only type filter', async () => {
    mockApis({
      library: [
        libraryItem('lib-1'),
        libraryItem('agent-1', { primitive_type: 'agent', name: 'Agent Item' }),
        libraryItem('schema-1', { primitive_type: 'schema', name: 'Schema Item' }),
        libraryItem('wf-1', { primitive_type: 'workflow', name: 'Workflow Item' }),
      ],
    })
    const wrapper = await advanceToStep4()
    await nextTick()

    const items = wrapper.findAll('[data-testid="onboarding-wizard-library-item"]')
    expect(items).toHaveLength(2)
    expect(wrapper.text()).toContain('Item lib-1')
    expect(wrapper.text()).toContain('Workflow Item')
    // A non-installable primitive is never offered for selection: the backend
    // rejects it with a 422, so showing it would only produce a hard error.
    expect(wrapper.text()).not.toContain('Agent Item')
    expect(wrapper.text()).not.toContain('Schema Item')

    // Every installable type is a filter option, so the filter can never hide
    // one of them.
    const options = wrapper.findComponent(AppSelect).props('options') as Array<{ value: string }>
    expect(options.map((option) => option.value)).toEqual(['library_collection', 'pipeline_template', 'workflow'])
  })

  it('filters the installable list by the workflow type', async () => {
    mockApis({
      library: [libraryItem('lib-1'), libraryItem('wf-1', { primitive_type: 'workflow', name: 'Workflow Item' })],
    })
    const wrapper = await advanceToStep4()
    await nextTick()

    const vm = wrapper.vm as unknown as { libraryTypeFilter: string }
    vm.libraryTypeFilter = 'workflow'
    await nextTick()
    const filtered = wrapper.findAll('[data-testid="onboarding-wizard-library-item"]')
    expect(filtered).toHaveLength(1)
    expect(filtered[0].text()).toContain('Workflow Item')
  })

  it('selecting an item highlights it and selecting again deselects', async () => {
    const wrapper = await advanceToStep4()

    const first = wrapper.findAll('[data-testid="onboarding-wizard-library-item"]')[0]
    await first.trigger('click')
    await nextTick()
    expect(first.classes()).toContain('border-primary')

    await first.trigger('click')
    await nextTick()
    expect(first.classes()).not.toContain('border-primary')
  })

  it('the library error surfaces the error detail (FAR-608 fix)', async () => {
    // loadLibrary formats the error envelope with formatApiError, so the
    // detail accompanies the "Failed to load library" message.
    mockApis({ libraryError: true })
    const wrapper = await advanceToStep4()
    await nextTick()
    expect(wrapper.text()).toContain('Failed to load library')
    expect(wrapper.text()).toContain('library offline')
    // FAR-1669: rendered via the shared ErrorAlert with a wired Retry.
    expect(wrapper.findAll('button').filter((b) => b.text() === 'Retry')).toHaveLength(1)
  })

  it('shows the empty library state', async () => {
    mockApis({ library: [] })
    const wrapper = await advanceToStep4()
    await nextTick()
    expect(wrapper.text()).toContain('No library items available.')
  })
})

describe('OnboardingWizard — create pipeline (step 5)', () => {
  const uuid = (value: string) => value as ReturnType<typeof crypto.randomUUID>

  const pipelinePostCalls = () =>
    (api.POST as Mock).mock.calls.filter(([url]) => url === '/api/v1/pipelines')

  const pipelineKeys = () =>
    pipelinePostCalls().map(
      (call) =>
        (call[1] as { params?: { header?: Record<string, string | null | undefined> } }).params?.header?.['Idempotency-Key'],
    )

  it('disables Create without a name, then POSTs the pipeline with defaults', async () => {
    const wrapper = await advanceToStep5()

    expect(wrapper.find('[data-testid="onboarding-wizard-create-pipeline"]').attributes('disabled')).toBeDefined()

    await wrapper.find('[data-testid="onboarding-wizard-pipeline-name"]').setValue('  My Pipeline  ')
    await wrapper.find('[data-testid="onboarding-wizard-pipeline-description"]').setValue('Does things')
    await nextTick()
    await wrapper.find('[data-testid="onboarding-wizard-create-pipeline"]').trigger('click')
    await nextTick()

    expect(api.POST).toHaveBeenCalledTimes(4)
    const [url, opts] = (api.POST as Mock).mock.calls[3]
    expect(url).toBe('/api/v1/pipelines')
    expect(opts.body).toMatchObject({
      name: 'My Pipeline',
      description: 'Does things',
      visibility: 'org',
      default_autonomy_level: 'manual_approval',
    })

    // Next becomes available after creation (telemetry step follows).
    const nextBtn = wrapper.find('[data-testid="onboarding-wizard-next"]')
    expect(nextBtn.attributes('disabled')).toBeUndefined()
    expect(nextBtn.text()).toContain('Next')
  })

  it('sends an Idempotency-Key on the blank-pipeline create', async () => {
    const randomUUIDSpy = vi
      .spyOn(crypto, 'randomUUID')
      .mockReturnValue(uuid('77777777-7777-4777-8777-777777777777'))
    try {
      const wrapper = await advanceToStep5()
      await wrapper.find('[data-testid="onboarding-wizard-pipeline-name"]').setValue('Blank Pipeline')
      await wrapper.find('[data-testid="onboarding-wizard-create-pipeline"]').trigger('click')
      await nextTick()

      expect(pipelineKeys()).toEqual(['77777777-7777-4777-8777-777777777777'])
      expect(randomUUIDSpy).toHaveBeenCalledTimes(1)
    } finally {
      randomUUIDSpy.mockRestore()
    }
  })

  it('reuses the same Idempotency-Key on an inline blank-pipeline retry', async () => {
    const randomUUIDSpy = vi
      .spyOn(crypto, 'randomUUID')
      .mockReturnValue(uuid('88888888-8888-4888-8888-888888888888'))
    try {
      let pipelineAttempts = 0
      ;(api.POST as Mock).mockImplementation(async (url: string) => {
        if (url === '/api/v1/schemas/infer') return { data: inferResponse, error: undefined }
        if (url === '/api/v1/schemas') return { data: { id: 'schema-1' }, error: undefined }
        if (url === '/api/v1/schemas/{schema_id}/versions') return { data: { id: 'ver-1' }, error: undefined }
        if (url === '/api/v1/pipelines') {
          pipelineAttempts += 1
          if (pipelineAttempts === 1) return { data: undefined, error: { detail: 'quota exhausted' } }
          return { data: { id: 'pipe-1', name: 'Retried Pipeline' }, error: undefined }
        }
        return { data: null, error: undefined }
      })
      const wrapper = await advanceToStep5()
      await wrapper.find('[data-testid="onboarding-wizard-pipeline-name"]').setValue('Retried Pipeline')
      await wrapper.find('[data-testid="onboarding-wizard-create-pipeline"]').trigger('click')
      await nextTick()

      expect(wrapper.text()).toContain('Failed to create pipeline')
      const retry = wrapper.find('[data-testid="error-alert-retry"]')
      expect(retry.exists()).toBe(true)
      await retry.trigger('click')
      await nextTick()

      expect(pipelineKeys()).toEqual([
        '88888888-8888-4888-8888-888888888888',
        '88888888-8888-4888-8888-888888888888',
      ])
      expect(randomUUIDSpy).toHaveBeenCalledTimes(1)
    } finally {
      randomUUIDSpy.mockRestore()
    }
  })

  it('mints a fresh Idempotency-Key for a blank-pipeline create after a successful one', async () => {
    const randomUUIDSpy = vi
      .spyOn(crypto, 'randomUUID')
      .mockReturnValueOnce(uuid('99999999-9999-4999-8999-999999999999'))
      .mockReturnValueOnce(uuid('aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa'))
    try {
      const wrapper = await advanceToStep5()
      await wrapper.find('[data-testid="onboarding-wizard-pipeline-name"]').setValue('First Pipeline')
      await wrapper.find('[data-testid="onboarding-wizard-create-pipeline"]').trigger('click')
      await nextTick()

      await wrapper.find('[data-testid="onboarding-wizard-create-pipeline"]').trigger('click')
      await nextTick()

      expect(pipelineKeys()).toEqual([
        '99999999-9999-4999-8999-999999999999',
        'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa',
      ])
      expect(randomUUIDSpy).toHaveBeenCalledTimes(2)
    } finally {
      randomUUIDSpy.mockRestore()
    }
  })

  it('does not mint or send an Idempotency-Key on the materialised onboarding path', async () => {
    const randomUUIDSpy = vi
      .spyOn(crypto, 'randomUUID')
      .mockReturnValue(uuid('bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb'))
    try {
      const wrapper = await advanceToStep4()
      await wrapper.findAll('[data-testid="onboarding-wizard-library-item"]')[0].trigger('click')
      await clickNext(wrapper)
      await wrapper.find('[data-testid="onboarding-wizard-pipeline-name"]').setValue('Materialised Pipeline')
      await wrapper.find('[data-testid="onboarding-wizard-create-pipeline"]').trigger('click')
      await nextTick()

      const onboardingCall = (api.POST as Mock).mock.calls.find(
        ([url]) => url === '/api/v1/libraries/{primitive_id}/onboarding-pipeline',
      )
      expect(onboardingCall).toBeDefined()
      const options = onboardingCall?.[1] as { params?: Record<string, unknown> }
      expect(options.params).toEqual({ path: { primitive_id: 'lib-1' } })
      expect(randomUUIDSpy).not.toHaveBeenCalled()
    } finally {
      randomUUIDSpy.mockRestore()
    }
  })

  it('the pipeline creation failure surfaces the error detail (FAR-608 fix)', async () => {
    // createPipeline formats the error envelope with formatApiError, so
    // "quota exhausted" accompanies the "Failed to create pipeline" message.
    ;(api.POST as Mock).mockImplementation(async (url: string) => {
      if (url === '/api/v1/pipelines') return { data: undefined, error: { detail: 'quota exhausted' } }
      if (url === '/api/v1/schemas/infer') return { data: inferResponse, error: undefined }
      if (url === '/api/v1/schemas') return { data: { id: 'schema-1' }, error: undefined }
      if (url === '/api/v1/schemas/{schema_id}/versions') return { data: { id: 'ver-1' }, error: undefined }
      return { data: null, error: undefined }
    })
    const wrapper = await advanceToStep5()
    await wrapper.find('[data-testid="onboarding-wizard-pipeline-name"]').setValue('Nope')
    await wrapper.find('[data-testid="onboarding-wizard-create-pipeline"]').trigger('click')
    await nextTick()
    expect(wrapper.text()).toContain('Failed to create pipeline')
    expect(wrapper.text()).toContain('quota exhausted')
    expect(wrapper.find('[data-testid="onboarding-wizard-next"]').attributes('disabled')).toBeDefined()
  })

   it('summarises the selected library item', async () => {
     const wrapper = await advanceToStep4()
     await nextTick()
     await wrapper.findAll('[data-testid="onboarding-wizard-library-item"]')[0].trigger('click')
     await nextTick()
     await clickNext(wrapper) // step 5

     expect(wrapper.text()).toContain('Selected library item')
     expect(wrapper.text()).toContain('Item lib-1')
   })

   it('does not render a description line for a selected item without one', async () => {
     mockApis({ library: [libraryItem('lib-1', { description: null })] })
     const wrapper = await advanceToStep4()
     await nextTick()
     await wrapper.findAll('[data-testid="onboarding-wizard-library-item"]')[0].trigger('click')
     await clickNext(wrapper) // step 5

     expect(wrapper.text()).toContain('Selected library item')
     expect(wrapper.text()).not.toContain('Description lib-1')
   })

   it('does not send a non-installable selected item to the onboarding endpoint', async () => {
     mockApis({
       library: [libraryItem('lib-1'), libraryItem('agent-1', { primitive_type: 'agent', name: 'Agent Item' })],
     })
     const wrapper = await advanceToStep5()
     const vm = wrapper.vm as unknown as { wizardState: { selectedLibraryItemId: string | null } }
     // The UI can no longer select an agent, but a pre-existing id (a stale
     // wizard state) must still fall back to the empty-pipeline path rather
     // than be POSTed to an endpoint that answers 422.
     vm.wizardState.selectedLibraryItemId = 'agent-1'
     await nextTick()

     expect(wrapper.text()).not.toContain('Selected library item')

     await wrapper.find('[data-testid="onboarding-wizard-pipeline-name"]').setValue('Legacy Pipeline')
     await wrapper.find('[data-testid="onboarding-wizard-create-pipeline"]').trigger('click')
     await nextTick()

     expect((api.POST as Mock).mock.calls.some(([url]) => url === '/api/v1/libraries/{primitive_id}/onboarding-pipeline')).toBe(false)
     expect(api.POST).toHaveBeenCalledWith(
       '/api/v1/pipelines',
       expect.objectContaining({ body: expect.objectContaining({ name: 'Legacy Pipeline' }) }),
     )
   })

   it('surfaces the onboarding materialisation failure', async () => {
     ;(api.POST as Mock).mockImplementation(async (url: string) => {
       if (url === '/api/v1/schemas/infer') return { data: inferResponse, error: undefined }
       if (url === '/api/v1/schemas') return { data: { id: 'schema-1' }, error: undefined }
       if (url === '/api/v1/schemas/{schema_id}/versions') return { data: { id: 'ver-1' }, error: undefined }
       if (url === '/api/v1/libraries/{primitive_id}/onboarding-pipeline') {
         return { data: undefined, error: { detail: 'library_collection feature is disabled' } }
       }
       return { data: null, error: undefined }
     })
     const wrapper = await advanceToStep4()
     await wrapper.findAll('[data-testid="onboarding-wizard-library-item"]')[0].trigger('click')
     await clickNext(wrapper)
     await wrapper.find('[data-testid="onboarding-wizard-pipeline-name"]').setValue('Materialised Pipeline')
     await wrapper.find('[data-testid="onboarding-wizard-create-pipeline"]').trigger('click')
     await nextTick()

     expect(wrapper.text()).toContain('Failed to create pipeline')
     expect(wrapper.text()).toContain('library_collection feature is disabled')
     expect(wrapper.find('[data-testid="onboarding-wizard-next"]').attributes('disabled')).toBeDefined()
   })

   it('leaves the pipeline uncreated when the onboarding response carries no data', async () => {
     ;(api.POST as Mock).mockImplementation(async (url: string) => {
       if (url === '/api/v1/schemas/infer') return { data: inferResponse, error: undefined }
       if (url === '/api/v1/schemas') return { data: { id: 'schema-1' }, error: undefined }
       if (url === '/api/v1/schemas/{schema_id}/versions') return { data: { id: 'ver-1' }, error: undefined }
       if (url === '/api/v1/libraries/{primitive_id}/onboarding-pipeline') {
         return { data: undefined, error: undefined }
       }
       return { data: null, error: undefined }
     })
     const wrapper = await advanceToStep4()
     await wrapper.findAll('[data-testid="onboarding-wizard-library-item"]')[0].trigger('click')
     await clickNext(wrapper)
     await wrapper.find('[data-testid="onboarding-wizard-pipeline-name"]').setValue('Nothing Created')
     await wrapper.find('[data-testid="onboarding-wizard-create-pipeline"]').trigger('click')
     await nextTick()

     const vm = wrapper.vm as unknown as { wizardState: { createdPipelineId: string | null } }
     expect(vm.wizardState.createdPipelineId).toBeNull()
     expect(wrapper.find('[data-testid="onboarding-wizard-next"]').attributes('disabled')).toBeDefined()
   })

   it('leaves the pipeline uncreated when the legacy create response carries no data', async () => {
     ;(api.POST as Mock).mockImplementation(async (url: string) => {
       if (url === '/api/v1/schemas/infer') return { data: inferResponse, error: undefined }
       if (url === '/api/v1/schemas') return { data: { id: 'schema-1' }, error: undefined }
       if (url === '/api/v1/schemas/{schema_id}/versions') return { data: { id: 'ver-1' }, error: undefined }
       if (url === '/api/v1/pipelines') return { data: undefined, error: undefined }
       return { data: null, error: undefined }
     })
     const wrapper = await advanceToStep5()
     await wrapper.find('[data-testid="onboarding-wizard-pipeline-name"]').setValue('Nothing Created')
     await wrapper.find('[data-testid="onboarding-wizard-create-pipeline"]').trigger('click')
     await nextTick()

     const vm = wrapper.vm as unknown as { wizardState: { createdPipelineId: string | null } }
     expect(vm.wizardState.createdPipelineId).toBeNull()
     expect(wrapper.find('[data-testid="onboarding-wizard-next"]').attributes('disabled')).toBeDefined()
   })

   it('materialises the selected item through the onboarding endpoint', async () => {
     const wrapper = await advanceToStep4()
     await wrapper.findAll('[data-testid="onboarding-wizard-library-item"]')[0].trigger('click')
     await clickNext(wrapper)
     await wrapper.find('[data-testid="onboarding-wizard-pipeline-name"]').setValue('  Materialised Pipeline  ')
     await wrapper.find('[data-testid="onboarding-wizard-pipeline-description"]').setValue('Built from the selected item')

     await wrapper.find('[data-testid="onboarding-wizard-create-pipeline"]').trigger('click')
     await nextTick()

     const onboardingCall = (api.POST as Mock).mock.calls.find(([url]) => url === '/api/v1/libraries/{primitive_id}/onboarding-pipeline')
     expect(onboardingCall).toBeDefined()
     expect(onboardingCall?.[1]).toEqual({
       params: { path: { primitive_id: 'lib-1' } },
       body: { name: 'Materialised Pipeline', description: 'Built from the selected item' },
     })
     expect(wrapper.vm).toMatchObject({
       wizardState: {
         createdPipelineId: 'materialised-pipe-1',
         createdPipelineName: 'Materialised Pipeline',
         materialisedBundleVersion: '1.0',
         materialisedInstalledEntities: [{ entity_type: 'pipeline', entity_id: 'materialised-pipe-1' }],
       },
     })
   })
})

describe('OnboardingWizard — done (step 6)', () => {
  it('shows the accomplishments summary for everything completed', async () => {
    const wrapper = await advanceToDone()
    expect(wrapper.text()).toContain("You're all set!")
    expect(wrapper.text()).toContain('My Pipeline')
    expect(wrapper.text()).toContain('Connected')
    expect(wrapper.text()).toContain('My GitHub')
    expect(wrapper.text()).toContain('Inferred schema')
    expect(wrapper.text()).toContain('GitHub Issues')
    expect(wrapper.text()).toContain('Published to schema registry')
  })

  it('Run Pipeline Now warns about the empty payload first, then starts the run on confirm', async () => {
    const wrapper = await advanceToDone()

    await wrapper.find('[data-testid="onboarding-wizard-run-pipeline-now"]').trigger('click')
    await nextTick()
    expect(wrapper.find('[data-testid="onboarding-wizard-run-empty-warning"]').exists()).toBe(true)
    expect(api.POST).not.toHaveBeenCalledWith('/api/v1/runs', expect.anything())

    await wrapper.find('[data-testid="onboarding-wizard-run-pipeline-now"]').trigger('click')
    await nextTick()
    expect(api.POST).toHaveBeenCalledWith('/api/v1/runs', { body: { pipeline_id: 'pipe-1', input_payload: {} } })
    expect(wrapper.text()).toContain('Pipeline started!')
    expect(wrapper.find('[data-testid="onboarding-wizard-run-empty-warning"]').exists()).toBe(false)
  })

  it('warns about the empty payload for a materialised pipeline too, then starts on confirm', async () => {
    const wrapper = await advanceToStep4()
    await wrapper.findAll('[data-testid="onboarding-wizard-library-item"]')[0].trigger('click')
    await clickNext(wrapper)
    await wrapper.find('[data-testid="onboarding-wizard-pipeline-name"]').setValue('Materialised Pipeline')
    await wrapper.find('[data-testid="onboarding-wizard-create-pipeline"]').trigger('click')
    await nextTick()
    await clickNext(wrapper) // telemetry
    await clickNext(wrapper) // done

    expect(wrapper.text()).toContain('and is ready to run')

    await wrapper.find('[data-testid="onboarding-wizard-run-pipeline-now"]').trigger('click')
    await nextTick()

    // STATE-4: a materialised graph is still started with an EMPTY input
    // payload, so the empty-payload confirmation applies here too.
    expect(wrapper.find('[data-testid="onboarding-wizard-run-empty-warning"]').exists()).toBe(true)
    expect(api.POST).not.toHaveBeenCalledWith('/api/v1/runs', expect.anything())

    await wrapper.find('[data-testid="onboarding-wizard-run-pipeline-now"]').trigger('click')
    await nextTick()
    expect(api.POST).toHaveBeenCalledWith('/api/v1/runs', { body: { pipeline_id: 'materialised-pipe-1', input_payload: {} } })
    expect(wrapper.text()).toContain('Pipeline started!')
    expect(wrapper.find('[data-testid="onboarding-wizard-run-empty-warning"]').exists()).toBe(false)
  })

  it('keeps the materialised pipeline runnable after the library selection is cleared', async () => {
    const wrapper = await advanceToStep4()
    await wrapper.findAll('[data-testid="onboarding-wizard-library-item"]')[0].trigger('click')
    await clickNext(wrapper)
    await wrapper.find('[data-testid="onboarding-wizard-pipeline-name"]').setValue('Materialised Pipeline')
    await wrapper.find('[data-testid="onboarding-wizard-create-pipeline"]').trigger('click')
    await nextTick()
    await clickNext(wrapper)
    await clickNext(wrapper)

    const vm = wrapper.vm as unknown as { wizardState: { selectedLibraryItemId: string | null } }
    vm.wizardState.selectedLibraryItemId = null
    await nextTick()

    // Still materialised and runnable, so Run remains offered; confirming the
    // empty payload (STATE-4) starts it.
    await wrapper.find('[data-testid="onboarding-wizard-run-pipeline-now"]').trigger('click')
    await nextTick()
    await wrapper.find('[data-testid="onboarding-wizard-run-pipeline-now"]').trigger('click')
    await nextTick()

    expect(api.POST).toHaveBeenCalledWith('/api/v1/runs', { body: { pipeline_id: 'materialised-pipe-1', input_payload: {} } })
  })

  it('shows exact readiness details and does not offer Run when materialisation is not runnable', async () => {
    mockNotRunnableMaterialisation()
    const wrapper = await advanceToStep4()
    await materialiseBlockedPipeline(wrapper)
    expect((api.POST as Mock).mock.calls.some(([url]) => url === '/api/v1/libraries/{primitive_id}/onboarding-pipeline')).toBe(true)
    const vm = wrapper.vm as unknown as { wizardState: { materialisedReadiness: { runnable: boolean } | null } }
    expect(vm.wizardState.materialisedReadiness?.runnable).toBe(false)
    await clickNext(wrapper)
    await clickNext(wrapper)

    expect(wrapper.text()).toContain('This pipeline is not ready to run')
    expect(wrapper.text()).not.toContain('and is ready to run')
    expect(wrapper.text()).toContain("Connector 'github' is not configured and bound in this organisation")
    expect(wrapper.text()).toContain('The organisation has no active model backend')
    expect(wrapper.find('[data-testid="onboarding-wizard-run-pipeline-now"]').exists()).toBe(false)
    expect(wrapper.text()).toContain('Re-provision the connector before running.')
  })

  it('does not start a run when materialisation is not runnable', async () => {
    mockNotRunnableMaterialisation()
    const wrapper = await advanceToStep4()
    await materialiseBlockedPipeline(wrapper)
    await clickNext(wrapper)
    await clickNext(wrapper)

    const vm = wrapper.vm as unknown as { runPipeline: () => Promise<void> }
    await vm.runPipeline()
    await nextTick()

    expect(wrapper.find('[data-testid="onboarding-wizard-run-pipeline-now"]').exists()).toBe(false)
    expect(api.POST).not.toHaveBeenCalledWith('/api/v1/runs', expect.anything())
    expect(wrapper.find('[data-testid="onboarding-wizard-run-empty-warning"]').exists()).toBe(false)
  })

  it('clears a previous materialised verdict when the empty-pipeline path runs', async () => {
    mockNotRunnableMaterialisation()
    const wrapper = await advanceToStep4()
    await materialiseBlockedPipeline(wrapper)
    const vm = wrapper.vm as unknown as {
      wizardState: {
        selectedLibraryItemId: string | null
        createdPipelineId: string | null
        materialisedReadiness: unknown
        materialisedWarnings: string[]
        materialisedBundleVersion: string | null
        materialisedInstalledEntities: unknown[]
      }
    }
    expect(vm.wizardState.materialisedReadiness).not.toBeNull()
    expect(wrapper.text()).toContain('This pipeline is not ready to run')

    vm.wizardState.selectedLibraryItemId = null
    await nextTick()
    await wrapper.find('[data-testid="onboarding-wizard-pipeline-name"]').setValue('Empty Pipeline')
    await wrapper.find('[data-testid="onboarding-wizard-create-pipeline"]').trigger('click')
    await nextTick()

    expect(vm.wizardState.createdPipelineId).toBe('pipe-1')
    expect(vm.wizardState.materialisedReadiness).toBeNull()
    expect(vm.wizardState.materialisedWarnings).toEqual([])
    expect(vm.wizardState.materialisedBundleVersion).toBeNull()
    expect(vm.wizardState.materialisedInstalledEntities).toEqual([])
    expect(wrapper.text()).not.toContain('This pipeline is not ready to run')
    expect(wrapper.text()).not.toContain('Re-provision the connector before running.')

    await clickNext(wrapper)
    await clickNext(wrapper)
    expect(wrapper.find('[data-testid="onboarding-wizard-run-pipeline-now"]').exists()).toBe(true)
  })

  it('defaults to no warnings when the materialisation response omits them', async () => {
    ;(api.POST as Mock).mockImplementation(async (url: string) => {
      if (url === '/api/v1/schemas/infer') return { data: inferResponse, error: undefined }
      if (url === '/api/v1/schemas') return { data: { id: 'schema-1' }, error: undefined }
      if (url === '/api/v1/schemas/{schema_id}/versions') return { data: { id: 'ver-1' }, error: undefined }
      if (url === '/api/v1/libraries/{primitive_id}/onboarding-pipeline') {
        return {
          data: {
            pipeline_id: 'materialised-pipe-1',
            pipeline_name: 'Materialised Pipeline',
            primitive_id: 'lib-1',
            bundle_version: null,
            already_installed: false,
            installed_entities: [],
            readiness: { runnable: true, unmet: [] },
          },
          error: undefined,
        }
      }
      return { data: null, error: undefined }
    })
    const wrapper = await advanceToStep4()
    await wrapper.findAll('[data-testid="onboarding-wizard-library-item"]')[0].trigger('click')
    await clickNext(wrapper)
    await wrapper.find('[data-testid="onboarding-wizard-pipeline-name"]').setValue('Materialised Pipeline')
    await wrapper.find('[data-testid="onboarding-wizard-create-pipeline"]').trigger('click')
    await nextTick()

    const vm = wrapper.vm as unknown as {
      wizardState: { materialisedWarnings: string[]; materialisedBundleVersion: string | null }
    }
    expect(vm.wizardState.materialisedWarnings).toEqual([])
    expect(vm.wizardState.materialisedBundleVersion).toBeNull()

    await clickNext(wrapper)
    await clickNext(wrapper)
    expect(wrapper.find('[data-testid="onboarding-wizard-run-pipeline-now"]').exists()).toBe(true)
    expect(wrapper.text()).not.toContain('This pipeline is not ready to run')
  })

  it('falls back to the typed pipeline name when no created name was returned', async () => {
    const wrapper = await advanceToStep5()
    await wrapper.find('[data-testid="onboarding-wizard-pipeline-name"]').setValue('Typed Pipeline')
    await wrapper.find('[data-testid="onboarding-wizard-create-pipeline"]').trigger('click')
    await nextTick()

    const vm = wrapper.vm as unknown as { wizardState: { createdPipelineName: string | null } }
    vm.wizardState.createdPipelineName = null
    await nextTick()
    expect(wrapper.text()).toContain('"Typed Pipeline"')

    await clickNext(wrapper)
    await clickNext(wrapper)
    expect(wrapper.text()).toContain('Typed Pipeline')
  })

  it('editing the pipeline description clears the empty-run warning', async () => {
    const wrapper = await advanceToDone()
    await wrapper.find('[data-testid="onboarding-wizard-run-pipeline-now"]').trigger('click')
    await nextTick()
    expect(wrapper.find('[data-testid="onboarding-wizard-run-empty-warning"]').exists()).toBe(true)

    const vm = wrapper.vm as unknown as { wizardState: { pipelineDescription: string } }
    vm.wizardState.pipelineDescription = 'now has a description'
    await nextTick()
    expect(wrapper.find('[data-testid="onboarding-wizard-run-empty-warning"]').exists()).toBe(false)
  })

  it('the run failure surfaces the error detail (FAR-608 fix)', async () => {
    // runPipeline formats the error envelope with formatApiError, so the
    // detail accompanies the "Failed to start pipeline" message.
    ;(api.POST as Mock).mockImplementation(async (url: string) => {
      if (url === '/api/v1/runs') return { data: undefined, error: { detail: 'runner unavailable' } }
      if (url === '/api/v1/schemas/infer') return { data: inferResponse, error: undefined }
      if (url === '/api/v1/schemas') return { data: { id: 'schema-1' }, error: undefined }
      if (url === '/api/v1/schemas/{schema_id}/versions') return { data: { id: 'ver-1' }, error: undefined }
      if (url === '/api/v1/pipelines') return { data: { id: 'pipe-1', name: 'My Pipeline' }, error: undefined }
      return { data: null, error: undefined }
    })
    const wrapper = await advanceToDone()
    await wrapper.find('[data-testid="onboarding-wizard-run-pipeline-now"]').trigger('click')
    await nextTick()
    await wrapper.find('[data-testid="onboarding-wizard-run-pipeline-now"]').trigger('click')
    await nextTick()
    expect(wrapper.text()).toContain('Failed to start pipeline')
    expect(wrapper.text()).toContain('runner unavailable')
  })
})

describe('OnboardingWizard — telemetry step (FAR-1131)', () => {
  it('shows telemetry step after Wire Pipeline', async () => {
    const wrapper = await advanceToStep5()
    await wrapper.find('[data-testid="onboarding-wizard-pipeline-name"]').setValue('My Pipeline')
    await wrapper.find('[data-testid="onboarding-wizard-create-pipeline"]').trigger('click')
    await nextTick()
    await clickNext(wrapper) // -> step 6 (telemetry)
    expect(wrapper.text()).toContain('Help Improve Farna Control')
    expect(wrapper.text()).toContain('Enable Telemetry')
    expect(wrapper.text()).toContain('Skip for Now')
  })

  it('loads telemetry status when reaching the telemetry step', async () => {
    const wrapper = await advanceToStep5()
    await wrapper.find('[data-testid="onboarding-wizard-pipeline-name"]').setValue('My Pipeline')
    await wrapper.find('[data-testid="onboarding-wizard-create-pipeline"]').trigger('click')
    await nextTick()
    await clickNext(wrapper) // -> step 6 (telemetry)
    await nextTick()
    expect(api.GET).toHaveBeenCalledWith('/api/v1/admin/telemetry')
  })

  it('enable button calls PUT with enabled=true', async () => {
    ;(api.PUT as Mock).mockResolvedValue({ data: { enabled: true }, error: undefined })
    const wrapper = await advanceToStep5()
    await wrapper.find('[data-testid="onboarding-wizard-pipeline-name"]').setValue('My Pipeline')
    await wrapper.find('[data-testid="onboarding-wizard-create-pipeline"]').trigger('click')
    await nextTick()
    await clickNext(wrapper) // -> step 6 (telemetry)
    await nextTick()
    await wrapper.find('[data-testid="onboarding-wizard-telemetry-enable"]').trigger('click')
    await flushPromises()
    expect(api.PUT).toHaveBeenCalledWith('/api/v1/admin/telemetry', { body: { enabled: true } })
  })

  it('skip button advances to Done without calling PUT', async () => {
    const wrapper = await advanceToStep5()
    await wrapper.find('[data-testid="onboarding-wizard-pipeline-name"]').setValue('My Pipeline')
    await wrapper.find('[data-testid="onboarding-wizard-create-pipeline"]').trigger('click')
    await nextTick()
    await clickNext(wrapper) // -> step 6 (telemetry)
    await nextTick()
    await wrapper.find('[data-testid="onboarding-wizard-telemetry-skip"]').trigger('click')
    await nextTick()
    expect(api.PUT).not.toHaveBeenCalled()
    // Should now be on Done step
    expect(wrapper.text()).toContain("You're all set!")
  })

  it('telemetry step shows what-is-collected items', async () => {
    const wrapper = await advanceToStep5()
    await wrapper.find('[data-testid="onboarding-wizard-pipeline-name"]').setValue('My Pipeline')
    await wrapper.find('[data-testid="onboarding-wizard-create-pipeline"]').trigger('click')
    await nextTick()
    await clickNext(wrapper) // -> step 6 (telemetry)
    await nextTick()
    expect(wrapper.text()).toContain('pipeline run counts')
    expect(wrapper.text()).toContain('Error category')
    expect(wrapper.text()).toContain('features are used')
  })

  it('telemetry step shows can-change-later notice', async () => {
    const wrapper = await advanceToStep5()
    await wrapper.find('[data-testid="onboarding-wizard-pipeline-name"]').setValue('My Pipeline')
    await wrapper.find('[data-testid="onboarding-wizard-create-pipeline"]').trigger('click')
    await nextTick()
    await clickNext(wrapper) // -> step 6 (telemetry)
    await nextTick()
    expect(wrapper.text()).toContain('change this anytime')
  })

  it('surfaces the telemetry status load failure from the error envelope', async () => {
    const wrapper = await advanceToStep5()
    await wrapper.find('[data-testid="onboarding-wizard-pipeline-name"]').setValue('My Pipeline')
    await wrapper.find('[data-testid="onboarding-wizard-create-pipeline"]').trigger('click')
    await nextTick()
    const defaultGet = (api.GET as Mock).getMockImplementation()!
    ;(api.GET as Mock).mockImplementation(async (url: string, opts?: unknown) => {
      if (url === '/api/v1/admin/telemetry') return { data: undefined, error: { detail: 'telemetry offline' } }
      return defaultGet(url, opts)
    })
    await clickNext(wrapper) // -> step 6 (telemetry) triggers loadTelemetryStatus
    await flushPromises()
    expect(wrapper.text()).toContain('telemetry offline')
  })

  it('surfaces the telemetry status load exception from the catch path', async () => {
    const wrapper = await advanceToStep5()
    await wrapper.find('[data-testid="onboarding-wizard-pipeline-name"]').setValue('My Pipeline')
    await wrapper.find('[data-testid="onboarding-wizard-create-pipeline"]').trigger('click')
    await nextTick()
    const defaultGet = (api.GET as Mock).getMockImplementation()!
    ;(api.GET as Mock).mockImplementation(async (url: string, opts?: unknown) => {
      if (url === '/api/v1/admin/telemetry') throw new Error('telemetry unreachable')
      return defaultGet(url, opts)
    })
    await clickNext(wrapper) // -> step 6 (telemetry) triggers loadTelemetryStatus
    await flushPromises()
    expect(wrapper.text()).toContain('telemetry unreachable')
  })

  it('surfaces the telemetry save failure from the error envelope', async () => {
    const wrapper = await advanceToTelemetry()
    await flushPromises()
    ;(api.PUT as Mock).mockResolvedValue({ data: undefined, error: { detail: 'save rejected' } })
    await wrapper.find('[data-testid="onboarding-wizard-telemetry-enable"]').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('save rejected')
  })

  it('surfaces the telemetry save exception from the catch path', async () => {
    const wrapper = await advanceToTelemetry()
    await flushPromises()
    ;(api.PUT as Mock).mockRejectedValue(new Error('telemetry write exploded'))
    await wrapper.find('[data-testid="onboarding-wizard-telemetry-enable"]').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('telemetry write exploded')
  })

  it('renders an inline ErrorAlert with a Retry that re-loads telemetry status', async () => {
    const wrapper = await advanceToStep5()
    await wrapper.find('[data-testid="onboarding-wizard-pipeline-name"]').setValue('My Pipeline')
    await wrapper.find('[data-testid="onboarding-wizard-create-pipeline"]').trigger('click')
    await nextTick()
    const defaultGet = (api.GET as Mock).getMockImplementation()!
    let telemetryCalls = 0
    ;(api.GET as Mock).mockImplementation(async (url: string, opts?: unknown) => {
      if (url === '/api/v1/admin/telemetry') {
        telemetryCalls += 1
        if (telemetryCalls === 1) return { data: undefined, error: { detail: 'telemetry offline' } }
        return { data: { enabled: false }, error: undefined }
      }
      return defaultGet(url, opts)
    })
    await clickNext(wrapper) // -> step 6 triggers loadTelemetryStatus (fails)
    await flushPromises()
    expect(wrapper.text()).toContain('telemetry offline')
    const retry = wrapper.findAll('button').find((b) => b.text() === 'Retry')
    expect(retry).toBeTruthy()
    await retry!.trigger('click')
    await flushPromises()
    expect(telemetryCalls).toBe(2)
    expect(wrapper.text()).not.toContain('telemetry offline')
  })

  it('renders an inline ErrorAlert with a Retry that re-saves telemetry', async () => {
    const wrapper = await advanceToTelemetry()
    await flushPromises()
    let putCalls = 0
    ;(api.PUT as Mock).mockImplementation(async () => {
      putCalls += 1
      if (putCalls === 1) return { data: undefined, error: { detail: 'save rejected' } }
      return { data: { enabled: true }, error: undefined }
    })
    await wrapper.find('[data-testid="onboarding-wizard-telemetry-enable"]').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('save rejected')
    const retry = wrapper.findAll('button').find((b) => b.text() === 'Retry')
    expect(retry).toBeTruthy()
    await retry!.trigger('click')
    await flushPromises()
    expect(putCalls).toBe(2)
    expect(wrapper.text()).not.toContain('save rejected')
  })

  it('ignores a second telemetry save while one is already in flight', async () => {
    const wrapper = await advanceToTelemetry()
    await flushPromises()
    let resolvePut: (value: unknown) => void = () => {}
    ;(api.PUT as Mock).mockReturnValue(
      new Promise((resolve) => {
        resolvePut = resolve
      }),
    )
    const vm = wrapper.vm as unknown as { saveTelemetry: (enabled: boolean) => Promise<void> }
    const first = vm.saveTelemetry(true)
    const second = vm.saveTelemetry(true)
    resolvePut({ data: { enabled: true }, error: undefined })
    await first
    await second
    expect(api.PUT).toHaveBeenCalledTimes(1)
  })

  it('renders the current telemetry status returned by the GET', async () => {
    const wrapper = await advanceToStep5()
    const defaultGet = (api.GET as Mock).getMockImplementation()!
    ;(api.GET as Mock).mockImplementation(async (url: string, opts?: unknown) => {
      if (url === '/api/v1/admin/telemetry') return { data: { enabled: true }, error: undefined }
      return defaultGet(url, opts)
    })
    await wrapper.find('[data-testid="onboarding-wizard-pipeline-name"]').setValue('My Pipeline')
    await wrapper.find('[data-testid="onboarding-wizard-create-pipeline"]').trigger('click')
    await nextTick()
    await clickNext(wrapper) // -> step 6 (telemetry) loads status
    await flushPromises()
    expect(wrapper.find('[data-testid="onboarding-wizard-telemetry-status"]').text()).toContain('currently on')
  })

  it('softens a 403 into an admin-only note and hides the enable button', async () => {
    const wrapper = await advanceToStep5()
    const defaultGet = (api.GET as Mock).getMockImplementation()!
    ;(api.GET as Mock).mockImplementation(async (url: string, opts?: unknown) => {
      if (url === '/api/v1/admin/telemetry') {
        return { data: undefined, error: { detail: 'requires system.config.manage' }, response: { status: 403 } }
      }
      return defaultGet(url, opts)
    })
    await wrapper.find('[data-testid="onboarding-wizard-pipeline-name"]').setValue('My Pipeline')
    await wrapper.find('[data-testid="onboarding-wizard-create-pipeline"]').trigger('click')
    await nextTick()
    await clickNext(wrapper) // -> step 6 (telemetry)
    await flushPromises()
    expect(wrapper.find('[data-testid="onboarding-wizard-telemetry-forbidden"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="onboarding-wizard-telemetry-enable"]').exists()).toBe(false)
  })

  it('confirms success after enabling telemetry', async () => {
    ;(api.PUT as Mock).mockResolvedValue({ data: { enabled: true }, error: undefined })
    const wrapper = await advanceToTelemetry()
    await flushPromises()
    await wrapper.find('[data-testid="onboarding-wizard-telemetry-enable"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="onboarding-wizard-telemetry-saved"]').text()).toContain('Telemetry enabled')
  })

  it('softens a 403 on save into an admin-only note and hides the enable button', async () => {
    const wrapper = await advanceToTelemetry()
    await flushPromises()
    ;(api.PUT as Mock).mockResolvedValue({
      data: undefined,
      error: { detail: 'requires system.config.manage' },
      response: { status: 403 },
    })
    await wrapper.find('[data-testid="onboarding-wizard-telemetry-enable"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="onboarding-wizard-telemetry-forbidden"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="onboarding-wizard-telemetry-enable"]').exists()).toBe(false)
  })

  it('falls back to the requested value when the save response omits enabled', async () => {
    ;(api.PUT as Mock).mockResolvedValue({ data: undefined, error: undefined })
    const wrapper = await advanceToTelemetry()
    await flushPromises()
    await wrapper.find('[data-testid="onboarding-wizard-telemetry-enable"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="onboarding-wizard-telemetry-saved"]').text()).toContain('Telemetry enabled')
  })
})

describe('OnboardingWizard - first run with one credential and no connector (FAR-2842)', () => {
  it('offers the first-run fast path from the welcome step', async () => {
    const wrapper = mountWizard()
    await nextTick()
    const cta = wrapper.find('[data-testid="onboarding-wizard-start-first-run"]')
    expect(cta.exists()).toBe(true)
    expect(cta.text()).toContain('Run your first agent now')
  })

  it('renders the first-run fast path through the extracted FirstRunFastPath component', async () => {
    mockApis({ modelBackends: 0 })
    const wrapper = mountWizard()
    await nextTick()

    await wrapper.find('[data-testid="onboarding-wizard-start-first-run"]').trigger('click')
    await nextTick()

    expect(wrapper.findComponent(FirstRunFastPath).exists()).toBe(true)
  })

  it('only needs a model backend: it shows the add-backend affordance when none exists', async () => {
    mockApis({ modelBackends: 0 })
    const wrapper = mountWizard()
    await nextTick()

    await wrapper.find('[data-testid="onboarding-wizard-start-first-run"]').trigger('click')
    await nextTick()

    expect(api.GET).toHaveBeenCalledWith('/api/v1/model-backends', {
      params: { query: { page_size: 1 } },
    })
    expect(wrapper.find('[data-testid="onboarding-wizard-first-run-needs-backend"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="onboarding-wizard-first-run-add-backend"]').exists()).toBe(true)
    // The connector and schema steps must NOT be reachable from this branch.
    expect(wrapper.find('[data-testid="onboarding-wizard-connector-card"]').exists()).toBe(false)
    // The full wizard stays reachable.
    expect(wrapper.find('[data-testid="onboarding-wizard-first-run-full-setup"]').exists()).toBe(true)
  })

  it('reaches a real completed run with a model backend and NO connector or schema', async () => {
    mockApis({ modelBackends: 1, library: [simplestWorkflowItem] })
    const wrapper = mountWizard()
    await nextTick()

    await wrapper.find('[data-testid="onboarding-wizard-start-first-run"]').trigger('click')
    await nextTick()

    expect(wrapper.find('[data-testid="onboarding-wizard-first-run-outcome-title"]').text()).toContain('Run an agent on a spec')

    await wrapper.find('[data-testid="onboarding-wizard-first-run-spec"]').setValue('Add a greet function')
    await wrapper.find('[data-testid="onboarding-wizard-first-run-start"]').trigger('click')
    await nextTick()

    // The bundle is materialised into a REAL pipeline (no stub run).
    const onboardingCall = (api.POST as Mock).mock.calls.find(
      ([url]) => url === '/api/v1/libraries/{primitive_id}/onboarding-pipeline',
    )
    expect(onboardingCall?.[1]?.params?.path).toEqual({ primitive_id: 'lib-simplest' })

    // The run is started with the spec as input.
    const runCall = (api.POST as Mock).mock.calls.find(([url]) => url === '/api/v1/runs')
    expect(runCall?.[1]?.body).toMatchObject({
      pipeline_id: 'materialised-pipe-1',
      input_payload: { spec: 'Add a greet function' },
    })

    // No connector or schema was ever created on this path.
    const schemaCalls = (api.POST as Mock).mock.calls.filter(([url]) => url === '/api/v1/schemas')
    expect(schemaCalls).toHaveLength(0)

    // The real run record, its model usage, the gate result and the result render.
    expect(wrapper.find('[data-testid="onboarding-wizard-first-run-result"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="onboarding-wizard-first-run-status"]').text()).toContain('complete')
    const usage = wrapper.find('[data-testid="onboarding-wizard-first-run-usage"]').text()
    expect(usage).toContain('$0.0123')
    expect(usage).toContain('150 tokens')
    expect(wrapper.find('[data-testid="onboarding-wizard-first-run-gate"]').text()).toContain('Passed')
    expect(wrapper.find('[data-testid="onboarding-wizard-first-run-output"]').text()).toContain('Done: implemented greet()')

    // FAR-2885: the path ends on the same evidence as the public walkthrough.
    expect(wrapper.find('[data-testid="onboarding-wizard-first-run-audit"]').text()).toContain(
      'No audit event recorded for this run.',
    )
    expect(wrapper.find('[data-testid="onboarding-wizard-first-run-check"]').text()).toContain(
      'No check attached to this run.',
    )
    expect(wrapper.find('[data-testid="onboarding-wizard-first-run-walkthrough"]').attributes('href')).toBe(
      'https://farna.dev/control/docs/first-governed-run',
    )
  })

  it('shows the run audit event and a passing check result when the run carries them', async () => {
    mockApis({
      modelBackends: 1,
      library: [simplestWorkflowItem],
      runLogs: {
        run_id: 'run-1',
        entries: [
          {
            run_id: 'run-1',
            source: 'structured_event',
            provenance: 'attested',
            excerpt: 'run_started',
            recorded_at: '2026-01-01T12:00:00Z',
          },
        ],
      },
      runChecks: {
        items: [
          {
            id: 'check-result-1',
            run_id: 'run-1',
            node_id: null,
            check_id: 'check-def-1',
            outcome: 'pass',
            passed: true,
            score: 1,
            detail: 'meets the spec',
            error_code: null,
            judge_confidence_kind: null,
            evaluated_at: '2026-01-01T12:00:00Z',
            resolution: 'auto',
            resolution_reason: null,
            resolved_at: null,
            resolved_by: null,
          },
        ],
        total: 1,
        page: 1,
        page_size: 20,
      },
    })
    const wrapper = mountWizard()
    await nextTick()

    await wrapper.find('[data-testid="onboarding-wizard-start-first-run"]').trigger('click')
    await nextTick()
    await wrapper.find('[data-testid="onboarding-wizard-first-run-spec"]').setValue('Add a greet function')
    await wrapper.find('[data-testid="onboarding-wizard-first-run-start"]').trigger('click')
    await nextTick()

    expect(api.GET).toHaveBeenCalledWith('/api/v1/runs/{run_id}/logs', {
      params: { path: { run_id: 'run-1' } },
    })
    expect(api.GET).toHaveBeenCalledWith('/api/v1/runs/{run_id}/checks', {
      params: { path: { run_id: 'run-1' }, query: { page_size: 20 } },
    })
    expect(wrapper.find('[data-testid="onboarding-wizard-first-run-audit"]').text()).toContain('run_started')
    const checkText = wrapper.find('[data-testid="onboarding-wizard-first-run-check"]').text()
    expect(checkText).toContain('Passed')
    expect(checkText).toContain('meets the spec')
  })

  it('re-reads the audit and check evidence when the fast path asks to retry', async () => {
    mockApis({ modelBackends: 1, library: [simplestWorkflowItem] })
    const wrapper = mountWizard()
    await nextTick()

    await wrapper.find('[data-testid="onboarding-wizard-start-first-run"]').trigger('click')
    await nextTick()

    const logsCalls = () =>
      (api.GET as Mock).mock.calls.filter(([url]) => url === '/api/v1/runs/{run_id}/logs').length
    const checkCalls = () =>
      (api.GET as Mock).mock.calls.filter(([url]) => url === '/api/v1/runs/{run_id}/checks').length

    // Before a run exists there is no run id, so the retry handlers are no-ops.
    wrapper.findComponent(FirstRunFastPath).vm.$emit('retry-audit')
    wrapper.findComponent(FirstRunFastPath).vm.$emit('retry-checks')
    await nextTick()
    expect(logsCalls()).toBe(0)
    expect(checkCalls()).toBe(0)

    // Reach a terminal run so a run id exists, then retry both reads.
    await wrapper.find('[data-testid="onboarding-wizard-first-run-spec"]').setValue('Add a greet function')
    await wrapper.find('[data-testid="onboarding-wizard-first-run-start"]').trigger('click')
    await nextTick()

    const logsBefore = logsCalls()
    const checksBefore = checkCalls()
    wrapper.findComponent(FirstRunFastPath).vm.$emit('retry-audit')
    wrapper.findComponent(FirstRunFastPath).vm.$emit('retry-checks')
    await nextTick()

    expect(logsCalls()).toBe(logsBefore + 1)
    expect(checkCalls()).toBe(checksBefore + 1)
  })

  it('trims a whole-dollar cost to no trailing dot or zeros', async () => {
    // A fixed-point `15.000000` must render `$15`, not `$15.` or `$15.000000`:
    // this pins the second step of trimTrailingFractionalZeros (drop the dot the
    // zeros leave behind), the branch the plain fractional case never exercises.
    mockApis({
      modelBackends: 1,
      library: [simplestWorkflowItem],
      run: { ...firstRunCompletedRun, total_cost_usd: '15.000000', aggregate_cost_usd: '15.000000' },
    })
    const wrapper = mountWizard()
    await nextTick()

    await wrapper.find('[data-testid="onboarding-wizard-start-first-run"]').trigger('click')
    await nextTick()
    await wrapper.find('[data-testid="onboarding-wizard-first-run-spec"]').setValue('Add a greet function')
    await wrapper.find('[data-testid="onboarding-wizard-first-run-start"]').trigger('click')
    await nextTick()

    const usage = wrapper.find('[data-testid="onboarding-wizard-first-run-usage"]').text()
    expect(usage).toContain('$15')
    expect(usage).not.toContain('$15.')
    expect(usage).not.toContain('15.000000')
  })

  it('opens the full wizard from the fast path when the operator wants connectors or schemas', async () => {
    mockApis({ modelBackends: 1, library: [simplestWorkflowItem] })
    const wrapper = mountWizard()
    await nextTick()

    await wrapper.find('[data-testid="onboarding-wizard-start-first-run"]').trigger('click')
    await nextTick()
    await wrapper.find('[data-testid="onboarding-wizard-first-run-full-setup"]').trigger('click')
    await nextTick()

    // Back in the step wizard at Connect Tools.
    expect(wrapper.find('[data-testid="onboarding-wizard-first-run-spec"]').exists()).toBe(false)
    expect(wrapper.text()).toContain('Connect Tools')
  })

  it('offers bundles as a later step from the same surface after the first run', async () => {
    mockApis({ modelBackends: 1, library: [simplestWorkflowItem] })
    const wrapper = mountWizard()
    await nextTick()

    await wrapper.find('[data-testid="onboarding-wizard-start-first-run"]').trigger('click')
    await nextTick()
    await wrapper.find('[data-testid="onboarding-wizard-first-run-spec"]').setValue('Add a greet function')
    await wrapper.find('[data-testid="onboarding-wizard-first-run-start"]').trigger('click')
    await nextTick()

    await wrapper.find('[data-testid="onboarding-wizard-first-run-add-bundle"]').trigger('click')
    await nextTick()

    // The library step is shown, ready to add a bundle.
    expect(wrapper.find('[data-testid="onboarding-wizard-library-item"]').exists()).toBe(true)
  })

  it('reflects a failed run outcome instead of a success card', async () => {
    mockApis({
      modelBackends: 1,
      library: [simplestWorkflowItem],
      run: { ...firstRunCompletedRun, status: 'failed' },
    })
    const wrapper = mountWizard()
    await nextTick()

    await wrapper.find('[data-testid="onboarding-wizard-start-first-run"]').trigger('click')
    await nextTick()
    await wrapper.find('[data-testid="onboarding-wizard-first-run-spec"]').setValue('Add a greet function')
    await wrapper.find('[data-testid="onboarding-wizard-first-run-start"]').trigger('click')
    await nextTick()

    const result = wrapper.find('[data-testid="onboarding-wizard-first-run-result"]')
    expect(result.exists()).toBe(true)
    // A failed run must not read as the green "Your first run" success.
    expect(result.text()).toContain('This run did not complete')
    expect(result.text()).not.toContain('Here is the real run record: its status')
    expect(wrapper.find('[data-testid="onboarding-wizard-first-run-status"]').text()).toContain('failed')
  })

  it('shows the queued explanation while the run is still pending', async () => {
    mockApis({
      modelBackends: 1,
      library: [simplestWorkflowItem],
      run: { ...firstRunCompletedRun, status: 'pending' },
    })
    const wrapper = mountWizard()
    await nextTick()

    await wrapper.find('[data-testid="onboarding-wizard-start-first-run"]').trigger('click')
    await nextTick()
    await wrapper.find('[data-testid="onboarding-wizard-first-run-spec"]').setValue('Add a greet function')
    await wrapper.find('[data-testid="onboarding-wizard-first-run-start"]').trigger('click')
    await nextTick()

    const running = wrapper.find('[data-testid="onboarding-wizard-first-run-running"]')
    expect(running.exists()).toBe(true)
    expect(running.text()).toContain('Your run is queued')
    // A pending run is not rendered as active work ("Running your agent").
    expect(running.text()).not.toContain('Running your agent')

    // Stop the composable's pending poll timer before the test ends.
    wrapper.unmount()
  })
})

// FAR-2973: the install step carries the entry-declared review tier -> backend
// mapping, so entry 2 installs ready instead of landing with every tier
// unbound and no remedy in the product path.
const backendOption = (id: string, over: Record<string, unknown> = {}) => ({
  id,
  name: `${id}-model`,
  display_name: `Backend ${id}`,
  provider: 'openai',
  model_id: 'gpt-4o-mini',
  has_credentials: true,
  default_params: {},
  visibility: 'org',
  tier: 'native',
  created_by: 'acct-1',
  created_at: '2026-01-01T00:00:00Z',
  ...over,
})

const tieredReviewItem = (over: Record<string, unknown> = {}) => libraryItem('lib-2', {
  name: 'Risk-Tiered PR Review',
  content_json: {
    tier_backend_mapping: {
      config_key: 'tier_backend_mapping',
      requires: ['light', 'standard', 'deep'],
    },
  },
  ...over,
})

async function advanceToStep5WithItem(item: unknown, backends: unknown[] = []) {
  mockApis({ library: [item], modelBackendItems: backends })
  const wrapper = await advanceToStep4()
  await wrapper.findAll('[data-testid="onboarding-wizard-library-item"]')[0].trigger('click')
  await nextTick()
  await clickNext(wrapper) // -> step 5
  return wrapper
}

describe('OnboardingWizard - review tier mapping (FAR-2973)', () => {
  it('does not offer the mapping step for an entry that does not declare it', async () => {
    const wrapper = await advanceToStep5WithItem(libraryItem('lib-1'), [backendOption('b1')])

    expect(wrapper.find('[data-testid="tier-backend-mapping-light"]').exists()).toBe(false)
    expect(wrapper.text()).not.toContain('Review tier model backends')
  })

  it('suggests a binding and sends the mapping with the install', async () => {
    const wrapper = await advanceToStep5WithItem(tieredReviewItem(), [
      backendOption('b1'),
      backendOption('b2'),
    ])

    expect(wrapper.find('[data-testid="tier-backend-mapping-light"]').exists()).toBe(true)
    // The suggestion fills every unbound tier with the first backend, so the
    // install lands ready without the operator having to touch it.
    expect(wrapper.find('[data-testid="tier-backend-mapping-unbound"]').exists()).toBe(false)

    await wrapper.find('[data-testid="onboarding-wizard-pipeline-name"]').setValue('Tiered Review')
    await wrapper.find('[data-testid="onboarding-wizard-create-pipeline"]').trigger('click')
    await nextTick()

    const call = (api.POST as Mock).mock.calls.find(
      ([url]) => url === '/api/v1/libraries/{primitive_id}/onboarding-pipeline',
    )
    expect(call).toBeDefined()
    expect(call?.[1].body).toMatchObject({
      name: 'Tiered Review',
      tier_backend_mapping: { light: 'b1', standard: 'b1', deep: 'b1' },
    })
  })

  it('warns that every tier is unbound when the organisation has no backend, and still installs', async () => {
    const wrapper = await advanceToStep5WithItem(tieredReviewItem(), [])

    expect(wrapper.find('[data-testid="tier-backend-mapping-no-backends"]').exists()).toBe(true)
    const warning = wrapper.get('[data-testid="tier-backend-mapping-unbound"]')
    expect(warning.text()).toContain('Light, Standard, Deep')

    await wrapper.find('[data-testid="onboarding-wizard-pipeline-name"]').setValue('Tiered Review')
    await wrapper.find('[data-testid="onboarding-wizard-create-pipeline"]').trigger('click')
    await nextTick()

    const call = (api.POST as Mock).mock.calls.find(
      ([url]) => url === '/api/v1/libraries/{primitive_id}/onboarding-pipeline',
    )
    expect(call).toBeDefined()
    // No binding to send: omitted rather than sent empty.
    expect(call?.[1].body).not.toHaveProperty('tier_backend_mapping')
  })

  it('does not send a mapping for an entry that declares none', async () => {
    const wrapper = await advanceToStep5WithItem(libraryItem('lib-1'), [backendOption('b1')])

    await wrapper.find('[data-testid="onboarding-wizard-pipeline-name"]').setValue('Plain Install')
    await wrapper.find('[data-testid="onboarding-wizard-create-pipeline"]').trigger('click')
    await nextTick()

    const call = (api.POST as Mock).mock.calls.find(
      ([url]) => url === '/api/v1/libraries/{primitive_id}/onboarding-pipeline',
    )
    expect(call?.[1].body).not.toHaveProperty('tier_backend_mapping')
  })

  it('readiness names each unbound tier and offers the install that can complete it', async () => {
    const wrapper = await advanceToStep5WithItem(tieredReviewItem(), [backendOption('b1')])

    ;(api.POST as Mock).mockImplementation(async (url: string) => {
      if (url === '/api/v1/libraries/{primitive_id}/onboarding-pipeline') {
        return {
          data: {
            pipeline_id: 'blocked-pipe-1',
            pipeline_name: 'Tiered Review',
            primitive_id: 'lib-2',
            bundle_version: '1.0',
            already_installed: false,
            installed_entities: [],
            readiness: {
              runnable: false,
              unmet: [
                { code: 'tier_backend.unmapped', detail: "Review tier 'standard' has no model backend bound on this install; bind one before running" },
              ],
            },
            connector_checklist: [],
            warnings: [],
          },
          error: undefined,
        }
      }
      return { data: null, error: undefined }
    })

    await wrapper.find('[data-testid="onboarding-wizard-pipeline-name"]').setValue('Tiered Review')
    await wrapper.find('[data-testid="onboarding-wizard-create-pipeline"]').trigger('click')
    await nextTick()

    expect(wrapper.text()).toContain("Review tier 'standard' has no model backend bound")
    expect(wrapper.text()).toContain('Complete the tier mapping on this install')
  })
})
