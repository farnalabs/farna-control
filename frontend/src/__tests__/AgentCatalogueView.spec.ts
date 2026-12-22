import { describe, it, expect, vi, beforeEach } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { nextTick as vueNextTick } from 'vue'
import { useRouter } from 'vue-router'

const getMock = vi.fn()
const postMock = vi.fn()

vi.mock('../lib/api/client', () => ({
  getAccessToken: vi.fn().mockReturnValue(`h.${btoa(JSON.stringify({ org_role: 'operator' }))}.s`),
  api: {
    GET: vi.fn(async (...args: unknown[]) => ({ data: await getMock(...args), error: undefined })),
    POST: vi.fn(async (...args: unknown[]) => ({ data: await postMock(...args), error: undefined })),
  },
}))

import AgentCatalogueView from '../views/AgentCatalogueView.vue'

const routerMock = useRouter() as unknown as { push: ReturnType<typeof vi.fn> }

const DIGEST_PERSONA = 'sha256:' + '1'.repeat(64)
const DIGEST_RUNTIME = 'sha256:' + '2'.repeat(64)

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

  it('renders the Agents catalogue bundles with no marketplace chrome', async () => {
    const wrapper = mountView()
    await settle()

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
    expect(copy).not.toMatch(/\bratings?\b/)
    expect(copy).not.toMatch(/\bpurchas(e|ing)\b/)
    expect(copy).not.toMatch(/\bcheckout\b/)
    expect(copy).not.toMatch(/\bcart\b/)
    expect(copy).not.toMatch(/\bmarketplace\b/)
    expect(copy).not.toMatch(/\bprice\b/)
    expect(copy).not.toMatch(/\bbuy\b/)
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
      { params: { path: { identifier: PERSONA_BUNDLE.identifier } } },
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
    await radios[0].setValue(true)
    await settle()

    await wrapper.find('[data-testid="agent-catalogue-add-confirm"]').trigger('click')
    await settle()

    expect(postMock).toHaveBeenCalledWith(
      '/api/v1/pipelines/{pipeline_id}/catalogue-agents/{identifier}',
      { params: { path: { pipeline_id: 'pipe-1', identifier: PERSONA_BUNDLE.identifier } } },
    )
    expect(routerMock.push).toHaveBeenCalledWith({ name: 'pipeline-editor', params: { id: 'pipe-1' } })
  })

  it('reports a copy failure without navigating', async () => {
    postMock.mockRejectedValue(new Error('copy failed'))
    const wrapper = mountView()
    await settle()

    await wrapper.findAll('[data-testid="agent-catalogue-copy-button"]')[0].trigger('click')
    await settle()

    expect(wrapper.find('[data-testid="agent-catalogue-copy-error"]').exists()).toBe(true)
    expect(routerMock.push).not.toHaveBeenCalled()
  })
})
