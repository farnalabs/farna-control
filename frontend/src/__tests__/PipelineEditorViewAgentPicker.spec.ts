import { describe, it, expect, vi, beforeEach } from 'vitest'
import { flushPromises } from '@vue/test-utils'
import { nextTick } from 'vue'

const state = vi.hoisted(() => ({
  pipeline: {} as Record<string, unknown>,
  graph: { nodes: [] as Array<Record<string, unknown>>, edges: [] as Array<Record<string, unknown>> },
  agents: [] as Array<Record<string, unknown>>,
  versions: [] as Array<Record<string, unknown>>,
  profiles: [] as Array<Record<string, unknown>>,
  versionsError: null as unknown,
  role: 'admin',
  putError: null as unknown,
  putIssues: [] as Array<Record<string, unknown>>,
}))

vi.mock('../composables/useApi', async () =>
  (await import('./helpers/pipelineEditorViewApi')).useApiMock(),
)

vi.mock('../composables/useCurrentUser', async () => {
  const helpers = await import('./helpers/pipelineEditorViewApi')
  return helpers.useCurrentUserMock({ orgRole: () => state.role })
})

vi.mock('../lib/api/client', async () =>
  (await import('./helpers/pipelineEditorViewApi')).apiClientMock({
    routes: [
      {
        match: '/api/v1/agents/{agent_id}/versions',
        respond: async () =>
          state.versionsError
            ? { data: undefined, error: state.versionsError }
            : {
                data: {
                  items: structuredClone(state.versions),
                  total: state.versions.length,
                  has_more: false,
                },
                error: undefined,
              },
      },
      {
        match: '/api/v1/agents',
        respond: async () => ({ data: { items: structuredClone(state.agents), total: state.agents.length, page: 1, page_size: 100 }, error: undefined }),
      },
      {
        match: '/api/v1/environment-profiles',
        respond: async () => ({ data: { items: structuredClone(state.profiles), total: state.profiles.length }, error: undefined }),
      },
    ],
    pipeline: () => ({ data: { ...state.pipeline }, error: undefined }),
    graph: () => ({
      data: { nodes: structuredClone(state.graph.nodes), edges: structuredClone(state.graph.edges) },
      error: undefined,
    }),
  }),
)

import { api } from '../lib/api/client'
import enUS from '../locales/en-US.js'
import { useApiFns } from './helpers/pipelineEditorViewApi'
import { mountPipelineEditor, setPipelineEditorRoute } from './helpers/pipelineEditorViewHarness'

const MESSAGES = enUS as unknown as {
  views: { PipelineEditorView: Record<string, string> }
  components: { RunnerTier: Record<string, string> }
}

const AGENTS = [
  { id: 'agent-1', name: 'PR Reviewer', kind: 'harness', slug: 'pr-reviewer', current_version_id: 'version-3', current_version_no: 3, current_version_status: 'published' },
  { id: 'agent-2', name: 'Builder', kind: 'harness', slug: 'builder', current_version_id: 'version-2', current_version_no: 2, current_version_status: 'published' },
]

const VERSIONS = [
  { id: 'version-3', organisation_id: 'org-1', agent_id: 'agent-1', version_no: 3, status: 'published', kind: 'harness', source: 'authored', created_at: '2026-01-01T00:00:00Z', updated_at: '2026-01-01T00:00:00Z' },
  { id: 'version-draft', organisation_id: 'org-1', agent_id: 'agent-1', version_no: 4, status: 'draft', kind: 'harness', source: 'authored', created_at: '2026-01-01T00:00:00Z', updated_at: '2026-01-01T00:00:00Z' },
]

const PROFILES = [
  { id: 'prof-e2b', name: 'Cloud Sandbox', provider_type: 'e2b' },
  { id: 'prof-docker', name: 'Staging Docker', provider_type: 'runner_docker' },
]

const AGENT_SECTION = '[data-testid="pipeline-editor-node-agent-section"]'

function sandboxNode(overrides: Record<string, unknown> = {}): Record<string, unknown> {
  return {
    id: 'sandbox-1',
    node_type: 'sandbox_agent',
    position: { x: 0, y: 0 },
    label: 'Sandbox Node',
    description: '',
    template_id: 'opencode',
    agent_commands: ['echo hi'],
    commands_concatenation_string: ' && ',
    ...overrides,
  }
}

async function mountEditor(options: { role?: string; features?: Record<string, boolean> } = {}) {
  state.role = options.role ?? 'admin'
  const features = options.features ?? {
    environment_profiles: true,
    node_environment_profile_binding: true,
  }
  const wrapper = mountPipelineEditor({ tier: 'team', features })
  await flushPromises()
  await (wrapper.vm as unknown as { loadCatalog: () => Promise<void> }).loadCatalog()
  await flushPromises()
  await nextTick()
  return wrapper
}

type EditorVm = {
  rawNodes: Array<Record<string, unknown>>
  selectedNodeData: Record<string, unknown> | null
  onNodeClick: (event: { node?: { id: string } | null }) => void
  saveGraph: () => Promise<void>
  saveGraphError: string | null
  runError: string | null
  runErrorNeedsModelBackend: boolean
  isAgentVersionPending: (node: Record<string, unknown> | null | undefined) => boolean
  setSelectedNodeAgentSelection: (value: { agentId: string | null; agentVersionId: string | null; pendingVersion: boolean }) => void
}

function selectNode(wrapper: Awaited<ReturnType<typeof mountEditor>>, id: string) {
  const vm = wrapper.vm as unknown as EditorVm
  vm.onNodeClick({ node: { id } })
}

function agentSelect(wrapper: Awaited<ReturnType<typeof mountEditor>>) {
  return wrapper
    .findAllComponents({ name: 'Select' })
    .find((component) => component.props('inputId') === 'pipeline-node-agent')
}

function versionSelect(wrapper: Awaited<ReturnType<typeof mountEditor>>) {
  return wrapper
    .findAllComponents({ name: 'Select' })
    .find((component) => component.props('inputId') === 'pipeline-node-agent-version')
}

function putNodes(): Array<Record<string, unknown>> {
  return vi
    .mocked(api.PUT)
    .mock.calls
    .flatMap((call) => {
      const body = (call[1] as { body?: { nodes?: Array<Record<string, unknown>> } } | undefined)?.body
      return body && Array.isArray(body.nodes) ? body.nodes : []
    })
}

beforeEach(() => {
  vi.clearAllMocks()
  state.pipeline = { id: 'test-pipeline-id', name: 'Test Pipeline', environment_profile_id: null }
  state.graph = { nodes: [], edges: [] }
  state.agents = AGENTS
  state.versions = VERSIONS
  state.profiles = PROFILES
  state.versionsError = null
  state.role = 'admin'
  state.putError = null
  state.putIssues = []
  useApiFns.get.mockImplementation((url: string) => {
    if (url.includes('/api/v1/environment-profiles')) return Promise.resolve({ items: state.profiles })
    return Promise.resolve({ items: [] })
  })
  useApiFns.post.mockResolvedValue({})
  useApiFns.put.mockResolvedValue({})
  useApiFns.delete.mockResolvedValue({})
  vi.mocked(api.PUT).mockImplementation(async () => {
    if (state.putError) return { data: undefined, error: state.putError } as never
    return { data: { validation_issues: state.putIssues }, error: undefined } as never
  })
  setPipelineEditorRoute()
})

describe('PipelineEditorView agent version picker', () => {
  it('pins an exact agent version on save and shows the agent-on-runner summary', async () => {
    state.pipeline = { ...state.pipeline, environment_profile_id: 'prof-e2b' }
    state.graph.nodes = [sandboxNode()]
    const wrapper = await mountEditor()
    await flushPromises()
    selectNode(wrapper, 'sandbox-1')
    await flushPromises()
    await nextTick()

    expect(wrapper.find(AGENT_SECTION).exists()).toBe(true)
    expect(agentSelect(wrapper)!.props('modelValue')).toBe('')
    expect(versionSelect(wrapper)!.props('disabled')).toBe(true)

    agentSelect(wrapper)!.vm.$emit('update:modelValue', 'agent-1')
    await flushPromises()
    await nextTick()

    const vm = wrapper.vm as unknown as EditorVm
    expect(vm.selectedNodeData?.agent_id).toBe('agent-1')
    expect(vm.selectedNodeData?.agent_version_id).toBeNull()
    expect(wrapper.find('[data-testid="pipeline-editor-node-agent-error"]').text()).toContain(
      MESSAGES.views.PipelineEditorView.node_agent_version_required,
    )
    expect(versionSelect(wrapper)!.props('disabled')).toBe(false)
    expect(versionSelect(wrapper)!.props('modelValue')).toBe('')
    const versionOptions = versionSelect(wrapper)!.props('options') as Array<{ value: string; label: string }>
    expect(versionOptions.map((option) => option.value)).toEqual(['', 'version-3'])
    expect(versionOptions[1].label).toBe('v3 — Published')

    versionSelect(wrapper)!.vm.$emit('update:modelValue', 'version-3')
    await flushPromises()
    await nextTick()
    expect(vm.selectedNodeData?.agent_version_id).toBe('version-3')
    expect(wrapper.find('[data-testid="pipeline-editor-node-agent-error"]').exists()).toBe(false)

    const summary = wrapper.find('[data-testid="pipeline-editor-node-agent-summary"]')
    expect(summary.exists()).toBe(true)
    expect(summary.text()).toContain('Runs PR Reviewer v3 on')
    expect(summary.text()).toContain('Cloud Sandbox — ' + MESSAGES.components.RunnerTier.external_e2b)
    expect(summary.text()).toContain(MESSAGES.views.PipelineEditorView.node_runner_source_pipeline_default)

    await vm.saveGraph()
    await flushPromises()

    const saved = putNodes().find((node) => node.id === 'sandbox-1')
    expect(saved?.agent_id).toBe('agent-1')
    expect(saved?.agent_version_id).toBe('version-3')
    wrapper.unmount()
  })

  it('blocks saving a chosen agent without an exact version and names the node', async () => {
    state.graph.nodes = [sandboxNode()]
    const wrapper = await mountEditor()
    await flushPromises()
    selectNode(wrapper, 'sandbox-1')
    await flushPromises()
    await nextTick()

    agentSelect(wrapper)!.vm.$emit('update:modelValue', 'agent-2')
    await flushPromises()
    await nextTick()

    const vm = wrapper.vm as unknown as EditorVm
    await vm.saveGraph()
    await flushPromises()

    expect(api.PUT).not.toHaveBeenCalled()
    expect(vm.saveGraphError).toBe(
      MESSAGES.views.PipelineEditorView.node_agent_version_required_save.replace('{nodes}', 'Sandbox Node'),
    )
    expect(wrapper.find('[data-testid="pipeline-editor-node-agent-error"]').text()).toContain(
      MESSAGES.views.PipelineEditorView.node_agent_version_required,
    )

    versionSelect(wrapper)!.vm.$emit('update:modelValue', 'version-3')
    await flushPromises()
    await nextTick()
    expect(vm.saveGraphError).toBeNull()
    expect(wrapper.find('[data-testid="pipeline-editor-node-agent-error"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('allows an explicit no-pinned-version legacy binding to save', async () => {
    state.graph.nodes = [sandboxNode({ agent_id: 'agent-1' })]
    const wrapper = await mountEditor()
    await flushPromises()
    selectNode(wrapper, 'sandbox-1')
    await flushPromises()
    await nextTick()

    expect(wrapper.find('[data-testid="pipeline-editor-node-agent-summary"]').text()).toContain(
      'PR Reviewer (no pinned version)',
    )
    const vm = wrapper.vm as unknown as EditorVm
    await vm.saveGraph()
    await flushPromises()
    const saved = putNodes().find((node) => node.id === 'sandbox-1')
    expect(saved?.agent_id).toBe('agent-1')
    expect(saved?.agent_version_id ?? null).toBeNull()
    wrapper.unmount()
  })

  it('shows a server agent-version save refusal next to the node', async () => {
    state.graph.nodes = [sandboxNode({ agent_id: 'agent-1', agent_version_id: 'version-draft' })]
    state.putError = {
      detail:
        "agent_version_not_published: node 'sandbox-1' agent_version_id 'version-draft' is 'draft', not published",
    }
    const wrapper = await mountEditor()
    await flushPromises()
    selectNode(wrapper, 'sandbox-1')
    await flushPromises()
    await nextTick()

    const vm = wrapper.vm as unknown as EditorVm
    await vm.saveGraph()
    await flushPromises()
    await nextTick()

    const error = wrapper.find('[data-testid="pipeline-editor-node-agent-error"]')
    expect(error.exists()).toBe(true)
    expect(error.attributes('role')).toBe('alert')
    expect(error.text()).toContain("agent_version_not_published: node 'sandbox-1'")
    expect(error.text()).toContain(MESSAGES.views.PipelineEditorView.node_agent_error_guidance)
    wrapper.unmount()
  })

  it('shows server validation issues for kind mismatch and model-class resolution beside the node', async () => {
    state.graph.nodes = [sandboxNode({ agent_id: 'agent-1', agent_version_id: 'version-3' })]
    state.putIssues = [
      {
        severity: 'error',
        code: 'agent_version_kind_mismatch',
        node_id: 'sandbox-1',
        message: "agent_version_kind_mismatch: node 'sandbox-1' agent_version_id 'version-3' has kind 'inline_llm', incompatible with node type 'sandbox_agent'",
      },
      {
        severity: 'error',
        code: 'agent_version_model_class_unresolved',
        node_id: 'sandbox-1',
        message: "Node 'sandbox-1' pinned harness version 'version-3' model_class 'builder' could not be resolved",
      },
      {
        severity: 'error',
        code: 'agent_version_not_published',
        node_id: 'sandbox-2',
        message: 'other node only',
      },
    ]
    const wrapper = await mountEditor()
    await flushPromises()
    selectNode(wrapper, 'sandbox-1')
    await flushPromises()
    await nextTick()

    const vm = wrapper.vm as unknown as EditorVm
    await vm.saveGraph()
    await flushPromises()
    await nextTick()

    const text = wrapper.find('[data-testid="pipeline-editor-node-agent-error"]').text()
    expect(text).toContain('agent_version_kind_mismatch')
    expect(text).toContain('could not be resolved')
    expect(text).not.toContain('other node only')
    wrapper.unmount()
  })

  it('surfaces a versions load failure and retries when the server recovers', async () => {
    state.graph.nodes = [sandboxNode({ agent_id: 'agent-1', agent_version_id: 'version-3' })]
    state.versionsError = { detail: 'versions endpoint down' }
    const wrapper = await mountEditor()
    await flushPromises()
    selectNode(wrapper, 'sandbox-1')
    await flushPromises()
    await nextTick()

    const error = wrapper.find('[data-testid="pipeline-editor-node-agent-error"]')
    expect(error.text()).toContain('versions endpoint down')
    expect(versionSelect(wrapper)!.props('disabled')).toBe(true)

    state.versionsError = null
    await wrapper.find('[data-testid="pipeline-editor-node-agent-versions-retry"]').trigger('click')
    await flushPromises()
    await nextTick()
    expect(versionSelect(wrapper)!.props('disabled')).toBe(false)
    expect(wrapper.find('[data-testid="pipeline-editor-node-agent-error"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('does not show the picker on non-sandbox nodes and keeps runner controls single', async () => {
    state.graph.nodes = [
      {
        id: 'agent-1-node',
        node_type: 'agent',
        position: { x: 0, y: 0 },
        label: 'Agent Node',
        description: '',
        agent_id: 'agent-1',
      },
    ]
    const wrapper = await mountEditor()
    await flushPromises()
    selectNode(wrapper, 'agent-1-node')
    await nextTick()

    expect(wrapper.find(AGENT_SECTION).exists()).toBe(false)
    expect(
      wrapper
        .findAllComponents({ name: 'Select' })
        .filter((component) => component.props('inputId') === 'pipeline-node-runner'),
    ).toHaveLength(0)
    wrapper.unmount()
  })

  it('keeps the picker visible but read-only for a viewer and ignores direct selection calls', async () => {
    state.graph.nodes = [sandboxNode({ agent_id: 'agent-1', agent_version_id: 'version-3' })]
    const wrapper = await mountEditor({ role: 'viewer' })
    await flushPromises()
    selectNode(wrapper, 'sandbox-1')
    await flushPromises()
    await nextTick()

    expect(agentSelect(wrapper)!.props('disabled')).toBe(true)
    expect(versionSelect(wrapper)!.props('disabled')).toBe(true)
    const vm = wrapper.vm as unknown as EditorVm
    vm.setSelectedNodeAgentSelection({ agentId: 'agent-2', agentVersionId: null, pendingVersion: true })
    await nextTick()
    expect(vm.selectedNodeData?.agent_id).toBe('agent-1')
    expect(vm.selectedNodeData?.agent_version_id).toBe('version-3')
    wrapper.unmount()
  })

  it('clears agent validation errors for the node when the binding changes', async () => {
    state.graph.nodes = [sandboxNode({ agent_id: 'agent-1', agent_version_id: 'version-draft' })]
    state.putError = {
      detail:
        "agent_version_not_published: node 'sandbox-1' agent_version_id 'version-draft' is 'draft', not published",
    }
    const wrapper = await mountEditor()
    await flushPromises()
    selectNode(wrapper, 'sandbox-1')
    await flushPromises()
    await nextTick()

    const vm = wrapper.vm as unknown as EditorVm
    await vm.saveGraph()
    await flushPromises()
    await nextTick()
    expect(wrapper.find('[data-testid="pipeline-editor-node-agent-error"]').exists()).toBe(true)

    versionSelect(wrapper)!.vm.$emit('update:modelValue', 'version-3')
    await flushPromises()
    await nextTick()
    expect(wrapper.find('[data-testid="pipeline-editor-node-agent-error"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('shows the effective runner summary from the existing node runner controls', async () => {
    state.graph.nodes = [sandboxNode({ agent_id: 'agent-1', agent_version_id: 'version-3', environment_profile_id: 'prof-docker' })]
    const wrapper = await mountEditor()
    await flushPromises()
    selectNode(wrapper, 'sandbox-1')
    await flushPromises()
    await nextTick()

    const summary = wrapper.find('[data-testid="pipeline-editor-node-agent-summary"]')
    expect(summary.text()).toContain('Runs PR Reviewer v3 on')
    expect(summary.text()).toContain('Staging Docker — ' + MESSAGES.components.RunnerTier.bundled_docker)
    expect(summary.text()).toContain(MESSAGES.views.PipelineEditorView.node_runner_source_node)
    expect(
      wrapper
        .findAllComponents({ name: 'Select' })
        .filter((component) => component.props('inputId') === 'pipeline-node-runner'),
    ).toHaveLength(1)
    wrapper.unmount()
  })

  it('handles missing and whitespace agent bindings without inventing a version', async () => {
    state.graph.nodes = [sandboxNode({ agent_id: 'missing-agent', agent_version_id: 'version-missing' })]
    const wrapper = await mountEditor()
    await flushPromises()
    selectNode(wrapper, 'sandbox-1')
    await flushPromises()
    await nextTick()
    expect(wrapper.find('[data-testid="pipeline-editor-node-agent-summary"]').text()).toContain('Runs #missing-')

    await wrapper.setProps({})
    state.graph.nodes = [sandboxNode({ agent_id: '   ' })]
    const wrappedSecond = await mountEditor()
    await flushPromises()
    selectNode(wrappedSecond, 'sandbox-1')
    await flushPromises()
    await nextTick()
    expect(wrappedSecond.find('[data-testid="pipeline-editor-node-agent-summary"]').text()).toContain(
      'Legacy inline prompt and commands on',
    )
    wrapper.unmount()
    wrappedSecond.unmount()
  })

  it('shows the agent name when a pinned version is not in the loaded version list', async () => {
    state.graph.nodes = [sandboxNode({ agent_id: 'agent-1', agent_version_id: 'version-unknown' })]
    const wrapper = await mountEditor()
    await flushPromises()
    selectNode(wrapper, 'sandbox-1')
    await flushPromises()
    await nextTick()
    const summary = wrapper.find('[data-testid="pipeline-editor-node-agent-summary"]')
    expect(summary.text()).toContain('Runs PR Reviewer on')
    expect(summary.text()).not.toContain('v3')
    wrapper.unmount()
  })

  it('guards pending-version state and clears agent or runner errors on selection', async () => {
    state.graph.nodes = [
      sandboxNode({ id: 'sandbox-1', label: '', agent_id: null }),
      { id: 'agent-node', node_type: 'agent', position: { x: 0, y: 0 }, label: 'Agent Node', description: '' },
      { id: 'sandbox-no-id', node_type: 'sandbox_agent', position: { x: 0, y: 0 } },
    ]
    const wrapper = await mountEditor()
    await flushPromises()
    selectNode(wrapper, 'sandbox-1')
    await flushPromises()
    await nextTick()
    const vm = wrapper.vm as unknown as EditorVm

    expect(vm.isAgentVersionPending(null)).toBe(false)
    expect(vm.isAgentVersionPending({ id: 'agent-node', node_type: 'agent' })).toBe(false)
    expect(vm.isAgentVersionPending({ node_type: 'sandbox_agent' })).toBe(false)
    expect(vm.isAgentVersionPending({ id: '', node_type: 'sandbox_agent' })).toBe(false)
    expect(vm.isAgentVersionPending({ id: 'sandbox-1', node_type: 'sandbox_agent' })).toBe(false)

    vm.setSelectedNodeAgentSelection({ agentId: '   ', agentVersionId: '  ', pendingVersion: false })
    expect(vm.selectedNodeData?.agent_id).toBeNull()
    expect(vm.selectedNodeData?.agent_version_id).toBeNull()

    vm.runError = "agent_version_not_published: node 'sandbox-1' is draft"
    vm.runErrorNeedsModelBackend = true
    vm.setSelectedNodeAgentSelection({ agentId: 'agent-1', agentVersionId: null, pendingVersion: true })
    expect(vm.runError).toBeNull()
    expect(vm.runErrorNeedsModelBackend).toBe(false)
    expect(vm.isAgentVersionPending(vm.selectedNodeData)).toBe(true)

    vm.setSelectedNodeAgentSelection({ agentId: 'agent-1', agentVersionId: 'version-3', pendingVersion: true })
    await vm.saveGraph()
    await flushPromises()

    vm.runError = "agent_version_not_published: node 'sandbox-other' is draft"
    vm.setSelectedNodeAgentSelection({ agentId: 'agent-1', agentVersionId: null, pendingVersion: true })
    expect(vm.runError).toBe("agent_version_not_published: node 'sandbox-other' is draft")

    vm.runError = "node_environment_profile_invalid: node 'sandbox-1' missing"
    vm.runErrorNeedsModelBackend = true
    vm.setSelectedNodeAgentSelection({ agentId: 'agent-1', agentVersionId: null, pendingVersion: true })
    expect(vm.runError).toBeNull()
    expect(vm.runErrorNeedsModelBackend).toBe(false)

    vm.runError = "SANDBOX_MISSING_COMMAND: node 'sandbox-1' has no command"
    vm.setSelectedNodeAgentSelection({ agentId: 'agent-1', agentVersionId: null, pendingVersion: true })
    expect(vm.runError).toBe("SANDBOX_MISSING_COMMAND: node 'sandbox-1' has no command")

    vm.selectedNodeData = null
    vm.setSelectedNodeAgentSelection({ agentId: 'agent-1', agentVersionId: null, pendingVersion: true })
    vm.selectedNodeData = { id: 'agent-node', node_type: 'agent' }
    vm.setSelectedNodeAgentSelection({ agentId: 'agent-1', agentVersionId: null, pendingVersion: true })
    vm.selectedNodeData = { node_type: 'sandbox_agent' }
    vm.setSelectedNodeAgentSelection({ agentId: 'agent-1', agentVersionId: null, pendingVersion: true })

    selectNode(wrapper, 'sandbox-1')
    await flushPromises()
    await nextTick()
    vm.runError = null
    vm.setSelectedNodeAgentSelection({ agentId: null, agentVersionId: null, pendingVersion: true })
    await vm.saveGraph()
    await flushPromises()
    expect(api.PUT).toHaveBeenCalled()
    wrapper.unmount()
  })

  it('blocks an edge save while a node has a newly chosen agent without a pinned version', async () => {
    state.graph.nodes = [sandboxNode()]
    const wrapper = await mountEditor()
    await flushPromises()
    selectNode(wrapper, 'sandbox-1')
    await flushPromises()
    await nextTick()

    agentSelect(wrapper)!.vm.$emit('update:modelValue', 'agent-2')
    await flushPromises()
    await nextTick()

    const vm = wrapper.vm as unknown as EditorVm & {
      rawEdges: Array<Record<string, unknown>>
      selectedEdgeData: Record<string, unknown> | null
      populateEdgeForm: (edge: Record<string, unknown>) => void
      edgeSaveError: string | null
      edgeForm: { hitl_enabled: boolean; description: string }
      saveEdgeConfig: () => Promise<void>
    }
    vm.rawEdges = [
      {
        id: 'edge-1',
        source_node_id: 'sandbox-1',
        target_node_id: 'target-1',
        edge_type: 'normal',
        hitl_review_config: null,
      },
    ]
    vm.selectedEdgeData = vm.rawEdges[0]
    vm.populateEdgeForm(vm.rawEdges[0])
    vm.edgeForm.hitl_enabled = false
    vi.mocked(api.PUT).mockClear()

    const expected = MESSAGES.views.PipelineEditorView.node_agent_version_required_save.replace(
      '{nodes}',
      'Sandbox Node',
    )
    await vm.saveEdgeConfig()
    await flushPromises()
    expect(api.PUT).not.toHaveBeenCalled()
    expect(vm.edgeSaveError).toBe(expected)
    expect(vm.saveGraphError).toBeNull()

    vm.setSelectedNodeAgentSelection({ agentId: 'agent-2', agentVersionId: 'version-3', pendingVersion: false })
    await nextTick()
    expect(vm.edgeSaveError).toBeNull()
    await vm.saveEdgeConfig()
    await flushPromises()
    expect(api.PUT).toHaveBeenCalled()
    wrapper.unmount()
  })

  it('blocks starting a run while a node has a newly chosen agent without a pinned version', async () => {
    state.graph.nodes = [sandboxNode()]
    const wrapper = await mountEditor()
    await flushPromises()
    selectNode(wrapper, 'sandbox-1')
    await flushPromises()
    await nextTick()

    agentSelect(wrapper)!.vm.$emit('update:modelValue', 'agent-2')
    await flushPromises()
    await nextTick()

    const vm = wrapper.vm as unknown as EditorVm & { triggerRun: () => Promise<void>; runPrompt: string }
    vm.runPrompt = 'run now'
    vi.mocked(api.PUT).mockClear()
    vi.mocked(api.POST).mockClear()
    await vm.triggerRun()
    await flushPromises()

    expect(api.PUT).not.toHaveBeenCalled()
    expect(api.POST).not.toHaveBeenCalled()
    expect(vm.runError).toContain(
      MESSAGES.views.PipelineEditorView.node_agent_version_required_save.replace('{nodes}', 'Sandbox Node'),
    )
    wrapper.unmount()
  })

  it('blocks pending nodes without labels and includes their short id', async () => {
    state.graph.nodes = [sandboxNode({ id: 'sandbox-1', label: '', agent_id: 'agent-1' })]
    const wrapper = await mountEditor()
    await flushPromises()
    selectNode(wrapper, 'sandbox-1')
    await flushPromises()
    await nextTick()
    const vm = wrapper.vm as unknown as EditorVm
    vm.setSelectedNodeAgentSelection({ agentId: 'agent-2', agentVersionId: null, pendingVersion: true })
    await vm.saveGraph()
    await flushPromises()
    expect(api.PUT).not.toHaveBeenCalled()
    expect(vm.saveGraphError).toContain('#sandbox')
    wrapper.unmount()
  })
})
