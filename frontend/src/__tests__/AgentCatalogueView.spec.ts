import { describe, it, expect, vi, beforeEach } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { nextTick as vueNextTick } from 'vue'
import { useRouter } from 'vue-router'

const getMock = vi.fn()
const postMock = vi.fn()

function asApiResponse(result: unknown): { data?: unknown; error?: unknown } {
  if (result && typeof result === 'object' && 'error' in result) {
    return result as { data?: unknown; error?: unknown }
  }
  return { data: result, error: undefined }
}

vi.mock('../lib/api/client', () => ({
  getAccessToken: vi.fn().mockReturnValue(`h.${btoa(JSON.stringify({ org_role: 'operator' }))}.s`),
  api: {
    GET: vi.fn(async (...args: unknown[]) => asApiResponse(await getMock(...args))),
    POST: vi.fn(async (...args: unknown[]) => asApiResponse(await postMock(...args))),
  },
}))

import AgentCatalogueView from '../views/AgentCatalogueView.vue'
import AppSelect from '../components/shared/AppSelect.vue'

const routerMock = useRouter() as unknown as { push: ReturnType<typeof vi.fn> }

const DIGEST_PERSONA = 'sha256:' + '1'.repeat(64)
const DIGEST_RUNTIME = 'sha256:' + '2'.repeat(64)

const COMPATIBILITY = {
  compatible_stack_tuples: ['python-uv-pytest'],
  compatible_stack_names: ['Python with uv and pytest'],
}

const PERSONA_BUNDLE = {
  identifier: 'persona-pull-request-reviewer',
  name: 'Pull Request Reviewer',
  kind: 'persona',
  version: '1.0.0',
  digest: DIGEST_PERSONA,
  provenance_class: 'observed',
  description: 'Reviews a pull request and returns a decision.',
  prompt_template: 'You review a pull request diff.',
  agent_commands: null,
  required_environment_capabilities: [],
  connector_type_refs: [],
  ...COMPATIBILITY,
  required_capabilities: ['workspace.exec', 'workspace.file.read', 'pull_request.read'],
  deprecated: false,
  deprecation_notice: null,
  replaced_by_version: null,
  available_versions: [
    {
      version: '1.0.0',
      digest: DIGEST_PERSONA,
      description: 'Reviews a pull request and returns a decision.',
      required_environment_capabilities: [],
      ...COMPATIBILITY,
      deprecated: false,
      deprecation_notice: null,
      replaced_by_version: null,
    },
  ],
}

const RUNTIME_BUNDLE = {
  identifier: 'runtime-repository',
  name: 'Repository Runtime',
  kind: 'runtime',
  version: '1.0.0',
  digest: DIGEST_RUNTIME,
  provenance_class: 'observed',
  description: 'Starts each run with a short repository status check.',
  prompt_template: 'You are working inside a checked-out repository workspace.',
  agent_commands: ['git status --short'],
  required_environment_capabilities: ['git'],
  connector_type_refs: [],
  ...COMPATIBILITY,
  required_capabilities: ['workspace.create', 'workspace.exec', 'workspace.file.read', 'workspace.file.write', 'workspace.teardown'],
  deprecated: false,
  deprecation_notice: null,
  replaced_by_version: null,
  available_versions: [
    {
      version: '1.0.0',
      digest: DIGEST_RUNTIME,
      description: 'Starts each run with a short repository status check.',
      required_environment_capabilities: ['git'],
      ...COMPATIBILITY,
      deprecated: false,
      deprecation_notice: null,
      replaced_by_version: null,
    },
  ],
}

const COPY_AGENT = {
  id: 'copy-1',
  organisation_id: '1',
  name: 'Pull Request Reviewer',
  description: 'Reviews a pull request and returns a decision.',
  is_executable: true,
  input_schema_id: null,
  input_schema_version: null,
  output_schema_id: null,
  output_schema_version: null,
  prompt_template: 'Edited prompt',
  prompt_version_history: [],
  model_backend_id: null,
  connector_type_refs: [],
  checks: null,
  retry_policy: {},
  token_budget: null,
  max_input_length: null,
  library_id: null,
  prompt_always_visible: false,
  required_environment_capabilities: [],
  template_id: null,
  agent_commands: null,
  catalogue_source: {
    identifier: PERSONA_BUNDLE.identifier,
    version: PERSONA_BUNDLE.version,
    digest: PERSONA_BUNDLE.digest,
    provenance_class: 'observed',
  },
  diverged_from_source: true,
  created_by: '2',
  created_at: '2026-01-01T00:00:00Z',
  updated_at: '2026-01-01T00:00:00Z',
}

const FormDialogStub = {
  name: 'FormDialog',
  props: ['open', 'title', 'description', 'confirmText', 'confirmDisabled', 'loading', 'cancelTestId', 'confirmTestId'],
  emits: ['update:open', 'confirm'],
  template:
    '<div v-if="open" data-testid="form-dialog-stub">' +
    '<h2>{{ title }}</h2><p>{{ description }}</p><slot />' +
    '<button type="button" :data-testid="cancelTestId" @click="$emit(\'update:open\', false)">Cancel</button>' +
    '<button type="button" :data-testid="confirmTestId" :disabled="confirmDisabled || loading" @click="$emit(\'confirm\')">{{ confirmText }}</button>' +
    '</div>',
}

async function settle() {
  await vueNextTick()
  await flushPromises()
  await vueNextTick()
}

function seedApi(overrides: { copies?: unknown[]; pipelines?: unknown[] } = {}) {
  getMock.mockImplementation((url: string) => {
    if (url === '/api/v1/agents/catalogue') {
      return Promise.resolve({ items: [RUNTIME_BUNDLE, PERSONA_BUNDLE], total: 2 })
    }
    if (url === '/api/v1/agents') {
      return Promise.resolve({ items: overrides.copies ?? [], total: (overrides.copies ?? []).length, page: 1, page_size: 100 })
    }
    if (url === '/api/v1/pipelines') {
      return Promise.resolve({ items: overrides.pipelines ?? [{ id: 'pipe-1', name: 'Delivery Pipeline', archived_at: null }], total: 1, page: 1, page_size: 100 })
    }
    return Promise.resolve({ items: [], total: 0 })
  })
}

function mountView() {
  return mount(AgentCatalogueView, {
    global: { stubs: { FormDialog: FormDialogStub } },
  })
}

describe('AgentCatalogueView', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    routerMock.push.mockResolvedValue(undefined)
    seedApi()
    postMock.mockResolvedValue({})
  })

  it('loads and renders the Agents catalogue bundles with no marketplace chrome', async () => {
    const wrapper = mountView()
    await settle()

    expect(getMock).toHaveBeenCalledWith('/api/v1/agents/catalogue')
    expect(wrapper.text()).toContain('Agents')
    expect(wrapper.text()).toContain('Pull Request Reviewer')
    expect(wrapper.text()).toContain('Repository Runtime')
    expect(wrapper.text()).toContain('Persona')
    expect(wrapper.text()).toContain('Runtime')
    expect(wrapper.text()).toContain(DIGEST_PERSONA)
    expect(wrapper.text()).toContain(DIGEST_RUNTIME)
    expect(wrapper.findAll('[data-testid="agent-catalogue-copy-button"]')).toHaveLength(2)
    expect(wrapper.findAll('[data-testid="agent-catalogue-add-button"]')).toHaveLength(2)

    const copy = wrapper.text().toLowerCase()
    expect(copy).not.toMatch(/\brat(?:ed|ings?)\b/)
    expect(copy).not.toMatch(/\bpurchas(?:e|es|ed|ing|able)\b/)
    expect(copy).not.toMatch(/\blistings?\b/)
    expect(copy).not.toMatch(/\bcommerce\b/)
    expect(copy).not.toMatch(/\bcheckouts?\b/)
    expect(copy).not.toMatch(/\bcarts?\b/)
    expect(copy).not.toMatch(/\bmarketplaces?\b/)
    expect(copy).not.toMatch(/\bpric(?:e|es|ed|ing)\b/)
    expect(copy).not.toMatch(/\bbuy(?:s|ing)?\b/)
    expect(copy).not.toMatch(/\bsell(?:er|ers|ing)?\b/)
  })



  it('falls back to the bundle fields when available versions are empty', async () => {
    const legacyBundle = {
      ...PERSONA_BUNDLE,
      available_versions: [],
    }
    getMock.mockImplementation((url: string) => {
      if (url === '/api/v1/agents/catalogue') return Promise.resolve({ items: [legacyBundle], total: 1 })
      if (url === '/api/v1/agents') return Promise.resolve({ items: [], total: 0, page: 1, page_size: 100 })
      return Promise.resolve({ items: [], total: 0 })
    })
    const wrapper = mountView()
    await settle()

    expect(wrapper.find('[data-testid="agent-catalogue-version"]').text()).toBe('1.0.0')
    expect(wrapper.find('[data-testid="agent-catalogue-digest"]').text()).toBe(DIGEST_PERSONA)
    expect(wrapper.find('[data-testid="agent-catalogue-compatibility"]').text()).toBe(
      'Compatible stacks: Python with uv and pytest',
    )
    expect(wrapper.find('[data-testid="agent-catalogue-version-select"]').exists()).toBe(false)
  })

  it('falls back to compatible tuple ids when display names are empty', async () => {
    const bundleWithoutNames = {
      ...PERSONA_BUNDLE,
      compatible_stack_names: [],
      available_versions: [
        {
          ...PERSONA_BUNDLE.available_versions[0],
          compatible_stack_names: [],
        },
      ],
    }
    getMock.mockImplementation((url: string) => {
      if (url === '/api/v1/agents/catalogue') return Promise.resolve({ items: [bundleWithoutNames], total: 1 })
      if (url === '/api/v1/agents') return Promise.resolve({ items: [], total: 0, page: 1, page_size: 100 })
      return Promise.resolve({ items: [], total: 0 })
    })
    const wrapper = mountView()
    await settle()

    expect(wrapper.find('[data-testid="agent-catalogue-compatibility"]').text()).toBe('Compatible stacks: python-uv-pytest')
  })

  it('ignores a non-string version selection value and a deprecated version with no notice', async () => {
    const historical = {
      version: '1.0.0',
      digest: 'sha256:' + '3'.repeat(64),
      description: 'Older review behaviour.',
      required_environment_capabilities: [],
      ...COMPATIBILITY,
      deprecated: true,
      deprecation_notice: null,
      replaced_by_version: null,
    }
    const modern = {
      version: '1.1.0',
      digest: 'sha256:' + '4'.repeat(64),
      description: 'Current review behaviour.',
      required_environment_capabilities: [],
      ...COMPATIBILITY,
      deprecated: false,
      deprecation_notice: null,
      replaced_by_version: null,
    }
    getMock.mockImplementation((url: string) => {
      if (url === '/api/v1/agents/catalogue') {
        return Promise.resolve({ items: [{ ...PERSONA_BUNDLE, version: '1.1.0', available_versions: [modern, historical] }], total: 1 })
      }
      if (url === '/api/v1/agents') return Promise.resolve({ items: [], total: 0, page: 1, page_size: 100 })
      return Promise.resolve({ items: [], total: 0 })
    })
    const wrapper = mountView()
    await settle()

    const versionSelect = wrapper.findComponent(AppSelect)
    versionSelect.vm.$emit('update:modelValue', 42)
    await settle()
    expect(wrapper.find('[data-testid="agent-catalogue-version"]').text()).toBe('1.1.0')

    versionSelect.vm.$emit('update:modelValue', '1.0.0')
    await settle()
    const notice = wrapper.find('[data-testid="agent-catalogue-deprecation-notice"]')
    expect(notice.exists()).toBe(true)
    expect(notice.text()).toContain('Deprecated')
    expect(notice.text()).not.toContain('Replaced by version')
  })


  it('uses the first available version when the selected version is no longer listed', async () => {
    const onlyNewer = {
      ...PERSONA_BUNDLE,
      version: '1.0.0',
      available_versions: [
        {
          ...PERSONA_BUNDLE.available_versions[0],
          version: '2.0.0',
          description: 'Newer bundle content.',
        },
      ],
    }
    getMock.mockImplementation((url: string) => {
      if (url === '/api/v1/agents/catalogue') return Promise.resolve({ items: [onlyNewer], total: 1 })
      if (url === '/api/v1/agents') return Promise.resolve({ items: [], total: 0, page: 1, page_size: 100 })
      return Promise.resolve({ items: [], total: 0 })
    })
    const wrapper = mountView()
    await settle()

    expect(wrapper.find('[data-testid="agent-catalogue-version"]').text()).toBe('2.0.0')
    expect(wrapper.text()).toContain('Newer bundle content.')
  })

  it('renders each bundle compatibility declaration', async () => {
    const wrapper = mountView()
    await settle()
    const declarations = wrapper.findAll('[data-testid="agent-catalogue-compatibility"]').map((el) => el.text())
    expect(declarations).toEqual([
      'Compatible stacks: Python with uv and pytest',
      'Compatible stacks: Python with uv and pytest',
    ])
  })

  it('shows a deprecation notice for a historical version and pins it when copying or adding', async () => {
    const historical = {
      version: '1.0.0',
      digest: 'sha256:' + '3'.repeat(64),
      description: 'Older review behaviour.',
      required_environment_capabilities: ['git'],
      ...COMPATIBILITY,
      deprecated: true,
      deprecation_notice: 'Version 1.0.0 is deprecated. Use version 1.1.0.',
      replaced_by_version: '1.1.0',
    }
    const current = {
      version: '1.1.0',
      digest: 'sha256:' + '4'.repeat(64),
      description: 'Current review behaviour.',
      required_environment_capabilities: [],
      ...COMPATIBILITY,
      deprecated: false,
      deprecation_notice: null,
      replaced_by_version: null,
    }
    const versioned = {
      ...PERSONA_BUNDLE,
      version: '1.1.0',
      digest: current.digest,
      available_versions: [current, historical],
    }
    getMock.mockImplementation((url: string) => {
      if (url === '/api/v1/agents/catalogue') return Promise.resolve({ items: [versioned], total: 1 })
      if (url === '/api/v1/agents') return Promise.resolve({ items: [], total: 0, page: 1, page_size: 100 })
      if (url === '/api/v1/pipelines') {
        return Promise.resolve({ items: [{ id: 'pipe-1', name: 'Delivery Pipeline', archived_at: null }], total: 1, page: 1, page_size: 100 })
      }
      return Promise.resolve({ items: [], total: 0 })
    })
    postMock.mockResolvedValue({ ...COPY_AGENT, diverged_from_source: false })
    const wrapper = mountView()
    await settle()

    expect(wrapper.find('[data-testid="agent-catalogue-deprecation-notice"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="agent-catalogue-version"]').text()).toBe('1.1.0')

    const versionSelect = wrapper.findComponent(AppSelect)
    expect(versionSelect.exists()).toBe(true)
    versionSelect.vm.$emit('update:modelValue', '1.0.0')
    await settle()

    expect(wrapper.find('[data-testid="agent-catalogue-version"]').text()).toBe('1.0.0')
    expect(wrapper.find('[data-testid="agent-catalogue-digest"]').text()).toBe(historical.digest)
    expect(wrapper.text()).toContain('Older review behaviour.')
    const notice = wrapper.find('[data-testid="agent-catalogue-deprecation-notice"]')
    expect(notice.exists()).toBe(true)
    expect(notice.text()).toContain('Deprecated')
    expect(notice.text()).toContain('Version 1.0.0 is deprecated. Use version 1.1.0.')
    expect(notice.text()).toContain('Replaced by version 1.1.0')

    await wrapper.find('[data-testid="agent-catalogue-copy-button"]').trigger('click')
    await settle()
    expect(postMock).toHaveBeenCalledWith(
      '/api/v1/agents/catalogue/{identifier}/copy',
      { params: { path: { identifier: PERSONA_BUNDLE.identifier }, query: { version: '1.0.0' } } },
    )

    postMock.mockResolvedValue({ pipeline_id: 'pipe-1', node_id: 'node-1', node_type: 'agent', agent: COPY_AGENT })
    await wrapper.find('[data-testid="agent-catalogue-add-button"]').trigger('click')
    await settle()
    await wrapper.find('[data-testid="agent-catalogue-pipeline-option-pipe-1"]').setValue(true)
    await settle()
    await wrapper.find('[data-testid="agent-catalogue-add-confirm"]').trigger('click')
    await settle()
    expect(postMock).toHaveBeenCalledWith(
      '/api/v1/pipelines/{pipeline_id}/catalogue-agents/{identifier}',
      { params: { path: { pipeline_id: 'pipe-1', identifier: PERSONA_BUNDLE.identifier }, query: { version: '1.0.0' } } },
    )
  })

  it('shows persistent based-on provenance and divergence for an existing copy', async () => {
    seedApi({ copies: [COPY_AGENT] })
    const wrapper = mountView()
    await settle()

    const provenance = wrapper.find('[data-testid="agent-catalogue-copy-provenance"]')
    expect(provenance.exists()).toBe(true)
    expect(provenance.text()).toContain('Based on persona-pull-request-reviewer, version 1.0.0, digest ' + DIGEST_PERSONA)
    expect(wrapper.find('[data-testid="agent-catalogue-copy-status"]').text()).toBe('Edited from source')
  })

  it('copies a bundle and opens the existing Agent editor', async () => {
    postMock.mockImplementation((url: string) => {
      expect(url).toBe('/api/v1/agents/catalogue/{identifier}/copy')
      return Promise.resolve({ ...COPY_AGENT, diverged_from_source: false, prompt_template: PERSONA_BUNDLE.prompt_template })
    })
    const wrapper = mountView()
    await settle()

    await wrapper.findAll('[data-testid="agent-catalogue-copy-button"]')[1].trigger('click')
    await settle()

    expect(postMock).toHaveBeenCalledWith(
      '/api/v1/agents/catalogue/{identifier}/copy',
      { params: { path: { identifier: PERSONA_BUNDLE.identifier }, query: { version: PERSONA_BUNDLE.version } } },
    )
    expect(routerMock.push).toHaveBeenCalledWith({ name: 'agent-edit', params: { id: 'copy-1' } })
  })

  it('adds a catalogue bundle to a selected pipeline and opens the pipeline editor', async () => {
    postMock.mockResolvedValue({
      pipeline_id: 'pipe-1',
      node_id: 'node-1',
      node_type: 'agent',
      agent: { ...COPY_AGENT, diverged_from_source: false },
    })
    const wrapper = mountView()
    await settle()

    await wrapper.findAll('[data-testid="agent-catalogue-add-button"]')[1].trigger('click')
    await settle()

    expect(getMock).toHaveBeenCalledWith('/api/v1/pipelines', {
      params: { query: { page: 1, page_size: 100, include_archived: false } },
    })
    const radios = wrapper.findAll('[data-testid="agent-catalogue-pipeline-picker"] input[type="radio"]')
    expect(radios).toHaveLength(1)
    const option = wrapper.find('[data-testid="agent-catalogue-pipeline-option-pipe-1"]')
    expect(option.exists()).toBe(true)
    await option.setValue(true)
    await settle()

    await wrapper.find('[data-testid="agent-catalogue-add-confirm"]').trigger('click')
    await settle()

    expect(postMock).toHaveBeenCalledWith(
      '/api/v1/pipelines/{pipeline_id}/catalogue-agents/{identifier}',
      { params: { path: { pipeline_id: 'pipe-1', identifier: PERSONA_BUNDLE.identifier }, query: { version: PERSONA_BUNDLE.version } } },
    )
    expect(routerMock.push).toHaveBeenCalledWith({ name: 'pipeline-editor', params: { id: 'pipe-1' } })
  })

  it('reports a copy failure without navigating and retries the failed bundle', async () => {
    postMock.mockRejectedValueOnce(new Error('copy failed'))
    postMock.mockResolvedValueOnce({ ...COPY_AGENT, diverged_from_source: false })
    const wrapper = mountView()
    await settle()

    await wrapper.findAll('[data-testid="agent-catalogue-copy-button"]')[0].trigger('click')
    await settle()

    const error = wrapper.find('[data-testid="agent-catalogue-copy-error"]')
    expect(error.exists()).toBe(true)
    expect(error.text()).toContain('copy failed')
    expect(routerMock.push).not.toHaveBeenCalled()

    await error.find('[data-testid="error-alert-retry"]').trigger('click')
    await settle()

    expect(postMock).toHaveBeenCalledTimes(2)
    expect(postMock).toHaveBeenLastCalledWith(
      '/api/v1/agents/catalogue/{identifier}/copy',
      { params: { path: { identifier: RUNTIME_BUNDLE.identifier }, query: { version: RUNTIME_BUNDLE.version } } },
    )
    expect(routerMock.push).toHaveBeenCalledWith({ name: 'agent-edit', params: { id: COPY_AGENT.id } })
  })

  it('shows the catalogue error state and retries the load', async () => {
    let catalogueAttempts = 0
    getMock.mockImplementation((url: string) => {
      if (url === '/api/v1/agents/catalogue') {
        catalogueAttempts += 1
        if (catalogueAttempts === 1) return Promise.resolve({ error: { detail: 'catalogue down' } })
        return Promise.resolve({ items: [RUNTIME_BUNDLE], total: 1 })
      }
      if (url === '/api/v1/agents') return Promise.resolve({ items: [], total: 0, page: 1, page_size: 100 })
      return Promise.resolve({ items: [], total: 0 })
    })
    const wrapper = mountView()
    await settle()

    const error = wrapper.find('[data-testid="agent-catalogue-error"]')
    expect(error.exists()).toBe(true)
    expect(error.text()).toContain('catalogue down')
    await error.find('[data-testid="error-alert-retry"]').trigger('click')
    await settle()
    expect(wrapper.find('[data-testid="agent-catalogue-error"]').exists()).toBe(false)
    expect(wrapper.text()).toContain('Repository Runtime')
  })

  it('shows the empty catalogue state when no bundles are shipped', async () => {
    seedApi()
    getMock.mockImplementation((url: string) => {
      if (url === '/api/v1/agents/catalogue') return Promise.resolve({ items: [], total: 0 })
      if (url === '/api/v1/agents') return Promise.resolve({ items: [], total: 0, page: 1, page_size: 100 })
      return Promise.resolve({ items: [], total: 0 })
    })
    const wrapper = mountView()
    await settle()
    expect(wrapper.find('[data-testid="agent-catalogue-empty"]').exists()).toBe(true)
  })

  it('shows copies errors and retries through rejected and empty-payload responses', async () => {
    seedApi()
    let agentsCalls = 0
    getMock.mockImplementation((url: string) => {
      if (url === '/api/v1/agents/catalogue') return Promise.resolve({ items: [RUNTIME_BUNDLE, PERSONA_BUNDLE], total: 2 })
      if (url === '/api/v1/agents') {
        agentsCalls += 1
        if (agentsCalls === 1) return Promise.reject(new Error('copies rejected'))
        if (agentsCalls === 2) return Promise.resolve({ error: { detail: 'copies down' } })
        if (agentsCalls === 3) return Promise.resolve(undefined)
        return Promise.resolve({ items: [COPY_AGENT], total: 1, page: 1, page_size: 100 })
      }
      return Promise.resolve({ items: [], total: 0 })
    })
    const wrapper = mountView()
    await settle()

    expect(wrapper.find('[data-testid="agent-catalogue-copies-error"]').exists()).toBe(true)
    await wrapper.find('[data-testid="agent-catalogue-copies-error"] [data-testid="error-alert-retry"]').trigger('click')
    await settle()
    expect(wrapper.find('[data-testid="agent-catalogue-copies-error"]').text()).toContain('copies down')
    await wrapper.find('[data-testid="agent-catalogue-copies-error"] [data-testid="error-alert-retry"]').trigger('click')
    await settle()
    expect(wrapper.find('[data-testid="agent-catalogue-copies-empty"]').exists()).toBe(true)
  })

  it('shows both matching and edited source status on copies', async () => {
    seedApi({
      copies: [
        COPY_AGENT,
        { ...COPY_AGENT, id: 'copy-2', diverged_from_source: false },
      ],
    })
    const wrapper = mountView()
    await settle()

    const statuses = wrapper.findAll('[data-testid="agent-catalogue-copy-status"]').map((el) => el.text())
    expect(statuses).toEqual(['Edited from source', 'Matches source'])
  })

  it('loads catalogue copies beyond the first agents page', async () => {
    const firstPage = Array.from({ length: 100 }, (_, index) => ({
      ...COPY_AGENT,
      id: `agent-${index + 1}`,
      catalogue_source: index === 99 ? COPY_AGENT.catalogue_source : null,
    }))
    const secondPageCopy = { ...COPY_AGENT, id: 'copy-page-2' }
    getMock.mockImplementation((url: string, options?: { params?: { query?: { page?: number } } }) => {
      if (url === '/api/v1/agents/catalogue') {
        return Promise.resolve({ items: [RUNTIME_BUNDLE, PERSONA_BUNDLE], total: 2 })
      }
      if (url === '/api/v1/agents') {
        const page = options?.params?.query?.page ?? 1
        return Promise.resolve(
          page === 1
            ? { items: firstPage, total: 101, page: 1, page_size: 100 }
            : { items: [secondPageCopy], total: 101, page: 2, page_size: 100 },
        )
      }
      return Promise.resolve({ items: [], total: 0 })
    })
    const wrapper = mountView()
    await settle()

    const agentCalls = getMock.mock.calls.filter(([url]) => url === '/api/v1/agents')
    expect(agentCalls).toHaveLength(2)
    expect(agentCalls[1][1]).toEqual({ params: { query: { page: 2, page_size: 100, catalogue_only: true } } })
    expect(wrapper.find('[data-testid="agent-catalogue-copy-agent-100"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="agent-catalogue-copy-copy-page-2"]').exists()).toBe(true)
  })

  it('reports a copy failure with no response payload', async () => {
    postMock.mockResolvedValue(undefined)
    const wrapper = mountView()
    await settle()

    await wrapper.findAll('[data-testid="agent-catalogue-copy-button"]')[0].trigger('click')
    await settle()

    expect(wrapper.find('[data-testid="agent-catalogue-copy-error"]').text()).toContain('Could not copy this bundle.')
  })

  it('reports a copy failure returned as an API error response', async () => {
    postMock.mockResolvedValue({ error: { detail: 'copy refused' } })
    const wrapper = mountView()
    await settle()

    await wrapper.findAll('[data-testid="agent-catalogue-copy-button"]')[0].trigger('click')
    await settle()

    expect(wrapper.find('[data-testid="agent-catalogue-copy-error"]').text()).toContain('copy refused')
  })

  it('shows a pipelines error and retries through rejection and a missing payload', async () => {
    seedApi()
    let pipelineCalls = 0
    getMock.mockImplementation((url: string) => {
      if (url === '/api/v1/agents/catalogue') return Promise.resolve({ items: [RUNTIME_BUNDLE, PERSONA_BUNDLE], total: 2 })
      if (url === '/api/v1/agents') return Promise.resolve({ items: [], total: 0, page: 1, page_size: 100 })
      if (url === '/api/v1/pipelines') {
        pipelineCalls += 1
        if (pipelineCalls === 1) return Promise.resolve({ error: { detail: 'pipelines down' } })
        if (pipelineCalls === 2) return Promise.reject(new Error('pipelines rejected'))
        return Promise.resolve(undefined)
      }
      return Promise.resolve({ items: [], total: 0 })
    })
    const wrapper = mountView()
    await settle()
    await wrapper.findAll('[data-testid="agent-catalogue-add-button"]')[0].trigger('click')
    await settle()

    const error = wrapper.find('[data-testid="agent-catalogue-add-pipelines-error"]')
    expect(error.exists()).toBe(true)
    expect(error.text()).toContain('pipelines down')
    await error.find('[data-testid="error-alert-retry"]').trigger('click')
    await settle()
    expect(wrapper.find('[data-testid="agent-catalogue-add-pipelines-error"]').text()).toContain('pipelines rejected')
    await wrapper.find('[data-testid="agent-catalogue-add-pipelines-error"] [data-testid="error-alert-retry"]').trigger('click')
    await settle()
    expect(wrapper.find('[data-testid="agent-catalogue-add-pipelines-empty"]').exists()).toBe(true)
  })

  it('ignores a confirm when no pipeline is selected', async () => {
    const wrapper = mountView()
    await settle()
    await wrapper.findAll('[data-testid="agent-catalogue-add-button"]')[0].trigger('click')
    await settle()
    ;(wrapper.findComponent(FormDialogStub).vm as unknown as { $emit: (event: string) => void }).$emit('confirm')
    await settle()
    expect(postMock).not.toHaveBeenCalled()
  })

  it('loads pipeline options beyond the first page', async () => {
    const firstPage = Array.from({ length: 100 }, (_, index) => ({
      id: `pipe-${index + 1}`,
      name: `Pipeline ${index + 1}`,
      archived_at: null,
    }))
    const secondPage = { id: 'pipe-101', name: 'Pipeline 101', archived_at: null }
    getMock.mockImplementation((url: string, options?: { params?: { query?: { page?: number } } }) => {
      if (url === '/api/v1/agents/catalogue') {
        return Promise.resolve({ items: [RUNTIME_BUNDLE, PERSONA_BUNDLE], total: 2 })
      }
      if (url === '/api/v1/agents') {
        return Promise.resolve({ items: [], total: 0, page: 1, page_size: 100 })
      }
      if (url === '/api/v1/pipelines') {
        const page = options?.params?.query?.page ?? 1
        return Promise.resolve(
          page === 1
            ? { items: firstPage, total: 101, page: 1, page_size: 100 }
            : { items: [secondPage], total: 101, page: 2, page_size: 100 },
        )
      }
      return Promise.resolve({ items: [], total: 0 })
    })
    const wrapper = mountView()
    await settle()

    await wrapper.findAll('[data-testid="agent-catalogue-add-button"]')[0].trigger('click')
    await settle()

    const calls = getMock.mock.calls.filter(([url]) => url === '/api/v1/pipelines')
    expect(calls).toHaveLength(2)
    expect(calls[1][1]).toEqual({ params: { query: { page: 2, page_size: 100, include_archived: false } } })
    expect(wrapper.find('[data-testid="agent-catalogue-pipeline-option-pipe-101"]').exists()).toBe(true)
  })

  it('reports add-to-pipeline failures from a response error, a rejected request and a missing payload', async () => {
    const wrapper = mountView()
    await settle()
    await wrapper.findAll('[data-testid="agent-catalogue-add-button"]')[1].trigger('click')
    await settle()
    await wrapper.find('[data-testid="agent-catalogue-pipeline-picker"] input[type="radio"]').setValue(true)
    await settle()

    postMock.mockRejectedValueOnce(new Error('add rejected'))
    await wrapper.find('[data-testid="agent-catalogue-add-confirm"]').trigger('click')
    await settle()
    const addError = wrapper.find('[data-testid="agent-catalogue-add-error"]')
    expect(addError.text()).toContain('add rejected')
    expect(addError.find('[data-testid="error-alert-retry"]').exists()).toBe(true)

    postMock.mockResolvedValueOnce({ error: { detail: 'add refused' } })
    await addError.find('[data-testid="error-alert-retry"]').trigger('click')
    await settle()
    expect(wrapper.find('[data-testid="agent-catalogue-add-error"]').text()).toContain('add refused')

    postMock.mockResolvedValueOnce(undefined)
    await wrapper.find('[data-testid="agent-catalogue-add-error"] [data-testid="error-alert-retry"]').trigger('click')
    await settle()
    expect(wrapper.find('[data-testid="agent-catalogue-add-error"]').text()).toContain('Could not add this bundle to the pipeline.')
  })
})
