import { describe, it, expect, vi, beforeEach } from 'vitest'
import { flushPromises } from '@vue/test-utils'
import { nextTick } from 'vue'

const state = vi.hoisted(() => ({
  pipeline: {} as Record<string, unknown>,
  graph: { nodes: [] as Array<Record<string, unknown>>, edges: [] as Array<Record<string, unknown>> },
  profiles: [] as Array<{ id: string; name: string; provider_type: string }>,
  profileFetches: 0,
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
import { mountPipelineEditor, pipelineEditorRouter, setPipelineEditorRoute } from './helpers/pipelineEditorViewHarness'

const MESSAGES = enUS as unknown as {
  views: { PipelineEditorView: Record<string, string> }
  components: { RunnerTier: Record<string, string> }
}

const PROFILES = [
  { id: 'prof-docker', name: 'Staging Docker', provider_type: 'runner_docker' },
  { id: 'prof-e2b', name: 'Cloud Sandbox', provider_type: 'e2b' },
]

const SECTION = '[data-testid="pipeline-editor-node-runner-section"]'
const EFFECTIVE = '[data-testid="pipeline-editor-node-runner-effective"]'
const SOURCE = '[data-testid="pipeline-editor-node-runner-source"]'
const ERROR = '[data-testid="pipeline-editor-node-runner-error"]'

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

function compositeNode(overrides: Record<string, unknown> = {}): Record<string, unknown> {
  return {
    id: 'composite-1',
    node_type: 'composite',
    position: { x: 120, y: 0 },
    label: 'Composite Node',
    description: '',
    composite_ref: '00000000-0000-0000-0000-000000000001',
    ...overrides,
  }
}

async function mountEditor(options: { featureEnabled?: boolean; bindingEnabled?: boolean; role?: string } = {}) {
  state.role = options.role ?? 'admin'
  const features: Record<string, boolean> = {}
  if (options.featureEnabled) features.environment_profiles = true
  if (options.bindingEnabled ?? options.featureEnabled) features.node_environment_profile_binding = true
  const wrapper = mountPipelineEditor({
    tier: options.featureEnabled ? 'team' : 'community',
    features,
  })
  await flushPromises()
  await nextTick()
  return wrapper
}

type EditorVm = {
  rawNodes: Array<Record<string, unknown>>
  selectedNodeData: Record<string, unknown> | null
  onNodeClick: (event: { node?: { id: string } | null }) => void
  saveGraph: () => Promise<void>
}

function runnerSelect(wrapper: Awaited<ReturnType<typeof mountEditor>>) {
  return wrapper
    .findAllComponents({ name: 'Select' })
    .find((component) => component.props('inputId') === 'pipeline-node-runner')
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

function selectNode(wrapper: Awaited<ReturnType<typeof mountEditor>>, id: string) {
  const vm = wrapper.vm as unknown as EditorVm
  vm.onNodeClick({ node: { id } })
}

beforeEach(() => {
  vi.clearAllMocks()
  state.pipeline = { id: 'test-pipeline-id', name: 'Test Pipeline', environment_profile_id: null }
  state.graph = { nodes: [], edges: [] }
  state.profiles = PROFILES
  state.profileFetches = 0
  state.role = 'admin'
  state.putError = null
  state.putIssues = []
  useApiFns.get.mockImplementation((url: string) => {
    if (url.includes('/api/v1/environment-profiles')) {
      state.profileFetches += 1
      return Promise.resolve({ items: state.profiles })
    }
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

describe('PipelineEditorView - per-node and composite runner selector', () => {
  it('is hidden and never fetches profiles while the plan lacks the environment_profiles feature', async () => {
    state.graph.nodes = [sandboxNode()]
    const wrapper = await mountEditor({ featureEnabled: false })

    selectNode(wrapper, 'sandbox-1')
    await nextTick()

    expect(wrapper.find(SECTION).exists()).toBe(false)
    expect(state.profileFetches).toBe(0)
    wrapper.unmount()
  })

  it('is hidden while node_environment_profile_binding is disabled even when environment_profiles is enabled', async () => {
    state.graph.nodes = [sandboxNode()]
    const wrapper = await mountEditor({ featureEnabled: true, bindingEnabled: false })

    selectNode(wrapper, 'sandbox-1')
    await nextTick()

    expect(wrapper.find(SECTION).exists()).toBe(false)
    wrapper.unmount()
  })

  it('renders the sandbox runner selector with labelled inherit/profile options and effective pipeline default', async () => {
    state.pipeline = { ...state.pipeline, environment_profile_id: 'prof-e2b' }
    state.graph.nodes = [sandboxNode()]
    const wrapper = await mountEditor({ featureEnabled: true })
    await flushPromises()

    selectNode(wrapper, 'sandbox-1')
    await nextTick()

    expect(wrapper.find(SECTION).exists()).toBe(true)
    expect(wrapper.find('label[for="pipeline-node-runner"]').text()).toBe(
      MESSAGES.views.PipelineEditorView.node_runner_label,
    )
    const select = runnerSelect(wrapper)
    expect(select, 'expected the node runner AppSelect').toBeDefined()
    expect(select!.props('modelValue')).toBe('')
    expect((select!.props('options') as Array<{ label: string }>).map((option) => option.label)).toEqual([
      MESSAGES.views.PipelineEditorView.node_runner_inherit_pipeline_default,
      `Staging Docker — ${MESSAGES.components.RunnerTier.bundled_docker}`,
      `Cloud Sandbox — ${MESSAGES.components.RunnerTier.external_e2b}`,
    ])
    expect(wrapper.find(EFFECTIVE).text()).toBe(
      `Cloud Sandbox — ${MESSAGES.components.RunnerTier.external_e2b}`,
    )
    expect(wrapper.find(SOURCE).text()).toBe(
      MESSAGES.views.PipelineEditorView.node_runner_source_pipeline_default,
    )
    expect(wrapper.find('p[aria-live="polite"]').exists()).toBe(true)
    wrapper.unmount()
  })

  it('saves a chosen sandbox node runner id through the existing graph save payload', async () => {
    state.graph.nodes = [sandboxNode()]
    const wrapper = await mountEditor({ featureEnabled: true })
    await flushPromises()
    selectNode(wrapper, 'sandbox-1')
    await nextTick()

    const vm = wrapper.vm as unknown as EditorVm
    runnerSelect(wrapper)!.vm.$emit('update:modelValue', 'prof-docker')
    await nextTick()
    expect(vm.selectedNodeData?.environment_profile_id).toBe('prof-docker')

    await vm.saveGraph()
    await flushPromises()

    expect(putNodes().find((node) => node.id === 'sandbox-1')?.environment_profile_id).toBe('prof-docker')
    wrapper.unmount()
  })

  it('clears the binding with an explicit null when inherit pipeline default is chosen', async () => {
    state.graph.nodes = [sandboxNode({ environment_profile_id: 'prof-docker' })]
    const wrapper = await mountEditor({ featureEnabled: true })
    await flushPromises()
    selectNode(wrapper, 'sandbox-1')
    await nextTick()

    const vm = wrapper.vm as unknown as EditorVm
    expect(wrapper.find(EFFECTIVE).text()).toBe(
      `Staging Docker — ${MESSAGES.components.RunnerTier.bundled_docker}`,
    )
    expect(wrapper.find(SOURCE).text()).toBe(
      MESSAGES.views.PipelineEditorView.node_runner_source_node,
    )

    runnerSelect(wrapper)!.vm.$emit('update:modelValue', '')
    await nextTick()
    expect(vm.selectedNodeData?.environment_profile_id).toBeNull()

    await vm.saveGraph()
    await flushPromises()

    const saved = putNodes().find((node) => node.id === 'sandbox-1')
    expect(saved).toBeDefined()
    expect(saved && 'environment_profile_id' in saved).toBe(true)
    expect(saved?.environment_profile_id).toBeNull()
    wrapper.unmount()
  })

  it('keeps a real live-graph sandbox node top-level and ignores a sibling composite scope', async () => {
    state.pipeline = { ...state.pipeline, environment_profile_id: 'prof-e2b' }
    state.graph.nodes = [
      compositeNode({ environment_profile_id: 'prof-docker', position: { x: 120, y: 40 } }),
      sandboxNode({ position: { x: 120, y: 160 } }),
    ]
    const wrapper = await mountEditor({ featureEnabled: true })
    await flushPromises()
    selectNode(wrapper, 'sandbox-1')
    await nextTick()

    const select = runnerSelect(wrapper)
    expect(select, 'expected the node runner AppSelect').toBeDefined()
    expect((select!.props('options') as Array<{ label: string }>)[0].label).toBe(
      MESSAGES.views.PipelineEditorView.node_runner_inherit_pipeline_default,
    )
    expect(wrapper.find(EFFECTIVE).text()).toBe(
      `Cloud Sandbox — ${MESSAGES.components.RunnerTier.external_e2b}`,
    )
    expect(wrapper.find(SOURCE).text()).toBe(
      MESSAGES.views.PipelineEditorView.node_runner_source_pipeline_default,
    )

    select!.vm.$emit('update:modelValue', 'prof-docker')
    await nextTick()
    const vm = wrapper.vm as unknown as EditorVm
    expect(vm.selectedNodeData?.environment_profile_id).toBe('prof-docker')
    expect(wrapper.find(EFFECTIVE).text()).toBe(
      `Staging Docker — ${MESSAGES.components.RunnerTier.bundled_docker}`,
    )
    expect(wrapper.find(SOURCE).text()).toBe(
      MESSAGES.views.PipelineEditorView.node_runner_source_node,
    )
    wrapper.unmount()
  })

  it('opens the composite template editor with the composite node scope as context', async () => {
    state.graph.nodes = [
      compositeNode({ environment_profile_id: 'prof-docker', position: { x: 120, y: 40 } }),
    ]
    const wrapper = await mountEditor({ featureEnabled: true })
    await flushPromises()
    selectNode(wrapper, 'composite-1')
    await nextTick()

    const pushSpy = vi.spyOn(pipelineEditorRouter, 'push').mockResolvedValue(undefined as never)
    const button = wrapper.find('[data-testid="pipeline-editor-edit-composite-template"]')
    expect(button.exists()).toBe(true)
    await button.trigger('click')

    expect(pushSpy).toHaveBeenCalledWith({
      path: '/composites/00000000-0000-0000-0000-000000000001/editor',
      query: { composite_node_id: 'composite-1', composite_profile_id: 'prof-docker' },
    })
    pushSpy.mockRestore()
    wrapper.unmount()
  })

  it('passes the pipeline default into the composite editor when the composite node has no own profile', async () => {
    state.pipeline = { ...state.pipeline, environment_profile_id: 'prof-e2b' }
    state.graph.nodes = [compositeNode({ position: { x: 120, y: 40 } })]
    const wrapper = await mountEditor({ featureEnabled: true })
    await flushPromises()
    selectNode(wrapper, 'composite-1')
    await nextTick()

    const pushSpy = vi.spyOn(pipelineEditorRouter, 'push').mockResolvedValue(undefined as never)
    const button = wrapper.find('[data-testid="pipeline-editor-edit-composite-template"]')
    expect(button.exists()).toBe(true)
    await button.trigger('click')

    expect(pushSpy).toHaveBeenCalledWith({
      path: '/composites/00000000-0000-0000-0000-000000000001/editor',
      query: { composite_node_id: 'composite-1', pipeline_default_profile_id: 'prof-e2b' },
    })
    pushSpy.mockRestore()
    wrapper.unmount()
  })

  it('renders composite runner scope, inherited pipeline default and saves the scope binding', async () => {
    state.pipeline = { ...state.pipeline, environment_profile_id: 'prof-e2b' }
    state.graph.nodes = [compositeNode()]
    const wrapper = await mountEditor({ featureEnabled: true })
    await flushPromises()
    selectNode(wrapper, 'composite-1')
    await nextTick()

    expect(wrapper.find('label[for="pipeline-node-runner"]').text()).toBe(
      MESSAGES.views.PipelineEditorView.node_runner_scope_label,
    )
    expect(wrapper.find('#pipeline-node-runner-help').text()).toBe(
      MESSAGES.views.PipelineEditorView.node_runner_scope_hint,
    )
    expect(wrapper.find(EFFECTIVE).text()).toBe(
      `Cloud Sandbox — ${MESSAGES.components.RunnerTier.external_e2b}`,
    )
    expect(wrapper.find(SOURCE).text()).toBe(
      MESSAGES.views.PipelineEditorView.node_runner_source_pipeline_default,
    )

    runnerSelect(wrapper)!.vm.$emit('update:modelValue', 'prof-docker')
    await nextTick()
    expect(wrapper.find(SOURCE).text()).toBe(
      MESSAGES.views.PipelineEditorView.node_runner_source_composite,
    )

    const vm = wrapper.vm as unknown as EditorVm
    await vm.saveGraph()
    await flushPromises()
    expect(putNodes().find((node) => node.id === 'composite-1')?.environment_profile_id).toBe('prof-docker')
    wrapper.unmount()
  })

  it('never offers the runner selector on unsupported node types', async () => {
    state.graph.nodes = [
      {
        id: 'agent-1',
        node_type: 'agent',
        position: { x: 0, y: 0 },
        label: 'Agent Node',
        description: '',
        agent_id: 'agent-1',
      },
    ]
    const wrapper = await mountEditor({ featureEnabled: true })
    await flushPromises()
    selectNode(wrapper, 'agent-1')
    await nextTick()

    expect(wrapper.find(SECTION).exists()).toBe(false)
    expect(runnerSelect(wrapper)).toBeUndefined()
    wrapper.unmount()
  })

  it('shows the runner read-only to a viewer and does not accept a selection', async () => {
    state.graph.nodes = [sandboxNode({ environment_profile_id: 'prof-e2b' })]
    const wrapper = await mountEditor({ featureEnabled: true, role: 'viewer' })
    await flushPromises()
    selectNode(wrapper, 'sandbox-1')
    await nextTick()

    const select = runnerSelect(wrapper)
    expect(select).toBeDefined()
    expect(select!.props('disabled')).toBe(true)
    expect(wrapper.find(EFFECTIVE).text()).toBe(
      `Cloud Sandbox — ${MESSAGES.components.RunnerTier.external_e2b}`,
    )

    select!.vm.$emit('update:modelValue', 'prof-docker')
    await nextTick()
    const vm = wrapper.vm as unknown as EditorVm & {
      setSelectedNodeEnvironmentProfile: (value: string | null) => void
    }
    expect(vm.selectedNodeData?.environment_profile_id).toBe('prof-e2b')
    vm.setSelectedNodeEnvironmentProfile('prof-docker')
    await nextTick()
    expect(vm.selectedNodeData?.environment_profile_id).toBe('prof-e2b')
    wrapper.unmount()
  })

  it('surfaces a server graph-save validation refusal next to the selected node', async () => {
    state.graph.nodes = [sandboxNode({ environment_profile_id: 'prof-docker' })]
    state.putError = {
      detail:
        "node_environment_profile_invalid: node 'sandbox-1' environment_profile_id 'prof-docker' does not resolve to an environment profile in this organisation",
    }
    const wrapper = await mountEditor({ featureEnabled: true })
    await flushPromises()
    selectNode(wrapper, 'sandbox-1')
    await nextTick()

    const vm = wrapper.vm as unknown as EditorVm
    await vm.saveGraph()
    await flushPromises()
    await nextTick()

    const error = wrapper.find(ERROR)
    expect(error.exists()).toBe(true)
    expect(error.attributes('role')).toBe('alert')
    expect(error.text()).toContain("node_environment_profile_invalid: node 'sandbox-1'")
    expect(error.text()).toContain(MESSAGES.views.PipelineEditorView.node_runner_error_guidance)
    wrapper.unmount()
  })

  it('keeps non-runner node save errors out of the runner alert', async () => {
    state.graph.nodes = [sandboxNode({ environment_profile_id: 'prod-should-not-matter' })]
    state.putError = {
      detail: "SANDBOX_MISSING_COMMAND: node 'sandbox-1' requires at least one command",
    }
    const wrapper = await mountEditor({ featureEnabled: true })
    await flushPromises()
    selectNode(wrapper, 'sandbox-1')
    await nextTick()

    const vm = wrapper.vm as unknown as EditorVm
    await vm.saveGraph()
    await flushPromises()
    await nextTick()

    expect(wrapper.find(ERROR).exists()).toBe(false)
    const genericError = wrapper.find('[data-testid="pipeline-editor-save-error"]')
    expect(genericError.exists()).toBe(true)
    expect(genericError.text()).toContain('SANDBOX_MISSING_COMMAND')
    wrapper.unmount()
  })

  it('surfaces server validation issues returned by a save next to the selected node', async () => {
    state.graph.nodes = [sandboxNode({ environment_profile_id: 'prof-docker' })]
    state.putIssues = [
      {
        severity: 'error',
        code: 'ENV_MISSING_CAPABILITIES',
        node_id: 'sandbox-1',
        message: "Agent 'Builder' requires capabilities ['docker'] not declared by EnvironmentProfile 'Staging Docker'",
      },
    ]
    const wrapper = await mountEditor({ featureEnabled: true })
    await flushPromises()
    selectNode(wrapper, 'sandbox-1')
    await nextTick()

    const vm = wrapper.vm as unknown as EditorVm
    await vm.saveGraph()
    await flushPromises()
    await nextTick()

    const error = wrapper.find(ERROR)
    expect(error.exists()).toBe(true)
    expect(error.text()).toContain("requires capabilities ['docker'] not declared")
    wrapper.unmount()
  })

  it('shows an inherited pipeline-default capability issue with node_id null beside the node', async () => {
    state.pipeline = { ...state.pipeline, environment_profile_id: 'prof-e2b' }
    state.graph.nodes = [sandboxNode()]
    state.putIssues = [
      {
        severity: 'error',
        code: 'ENV_MISSING_CAPABILITIES',
        node_id: null,
        message: "Agent 'Builder' requires capabilities ['docker'] not declared by EnvironmentProfile 'Cloud Sandbox'",
      },
    ]
    const wrapper = await mountEditor({ featureEnabled: true })
    await flushPromises()
    selectNode(wrapper, 'sandbox-1')
    await nextTick()

    const vm = wrapper.vm as unknown as EditorVm
    await vm.saveGraph()
    await flushPromises()
    await nextTick()

    const error = wrapper.find(ERROR)
    expect(error.exists()).toBe(true)
    expect(error.text()).toContain("requires capabilities ['docker']")
    wrapper.unmount()
  })

  it('surfaces a profile load failure in the pipeline runner section and recovers on retry', async () => {
    let failProfiles = true
    useApiFns.get.mockImplementation((url: string) => {
      if (!url.includes('/api/v1/environment-profiles')) return Promise.resolve({ items: [] })
      state.profileFetches += 1
      if (failProfiles) return Promise.reject(new Error('profiles endpoint down'))
      return Promise.resolve({ items: state.profiles })
    })
    state.graph.nodes = [sandboxNode()]
    const wrapper = await mountEditor({ featureEnabled: true })
    await flushPromises()
    selectNode(wrapper, 'sandbox-1')
    await nextTick()
    await flushPromises()

    const error = wrapper.find(ERROR)
    expect(error.exists()).toBe(true)
    expect(error.text()).toContain('Failed to load environment profiles')
    expect(error.text()).toContain('profiles endpoint down')
    const retry = wrapper.find('[data-testid="pipeline-editor-node-runner-profiles-retry"]')
    expect(retry.exists()).toBe(true)

    failProfiles = false
    await retry.trigger('click')
    await flushPromises()
    await nextTick()

    expect(wrapper.find(ERROR).exists()).toBe(false)
    const select = runnerSelect(wrapper)
    expect(select).toBeDefined()
    expect((select!.props('options') as Array<{ label: string }>).map((option) => option.label)).toContain(
      `Staging Docker — ${MESSAGES.components.RunnerTier.bundled_docker}`,
    )
    wrapper.unmount()
  })

  it('keeps a runner save error naming another node out of the selected node runner alert', async () => {
    state.graph.nodes = [sandboxNode({ environment_profile_id: 'prof-docker' })]
    state.putError = {
      detail:
        "node_environment_profile_invalid: node 'sandbox-other' environment_profile_id 'prof-docker' does not resolve to an environment profile in this organisation",
    }
    const wrapper = await mountEditor({ featureEnabled: true })
    await flushPromises()
    selectNode(wrapper, 'sandbox-1')
    await nextTick()

    const vm = wrapper.vm as unknown as EditorVm
    await vm.saveGraph()
    await flushPromises()
    await nextTick()

    expect(wrapper.find(ERROR).exists()).toBe(false)
    const genericError = wrapper.find('[data-testid="pipeline-editor-save-error"]')
    expect(genericError.exists()).toBe(true)
    expect(genericError.text()).toContain('sandbox-other')
    wrapper.unmount()
  })

  it('guards composite template navigation and runner error clearing on invalid graph state', async () => {
    state.graph.nodes = [
      compositeNode({ composite_ref: '   ' }),
      sandboxNode({ environment_profile_id: 'prof-docker' }),
    ]
    const wrapper = await mountEditor({ featureEnabled: true })
    await flushPromises()
    const vm = wrapper.vm as unknown as {
      selectedNodeData: Record<string, unknown> | null
      selectedCompositeRef: string
      saveGraphError: string | null
      runError: string | null
      runErrorNeedsModelBackend: boolean
      onNodeClick: (event?: { node?: { id?: string } | null }) => void
      openCompositeTemplateEditor: () => void
      setSelectedNodeEnvironmentProfile: (value: string | null) => void
    }
    const pushSpy = vi.spyOn(pipelineEditorRouter, 'push').mockResolvedValue(undefined as never)

    vm.openCompositeTemplateEditor()
    expect(pushSpy).not.toHaveBeenCalled()

    vm.onNodeClick({ node: { id: 'composite-1' } })
    await nextTick()
    expect(vm.selectedCompositeRef).toBe('')
    vm.openCompositeTemplateEditor()
    expect(pushSpy).not.toHaveBeenCalled()

    vm.selectedNodeData = { node_type: 'composite', composite_ref: 42 }
    await nextTick()
    expect(vm.selectedCompositeRef).toBe('')

    vm.selectedNodeData = { node_type: 'composite', composite_ref: '  ref-x  ' }
    await nextTick()
    expect(vm.selectedCompositeRef).toBe('ref-x')
    vm.openCompositeTemplateEditor()
    expect(pushSpy).toHaveBeenCalledWith({ path: '/composites/ref-x/editor', query: {} })

    vm.selectedNodeData = null
    vm.setSelectedNodeEnvironmentProfile('prof-e2b')

    const noIdNode: Record<string, unknown> = {
      node_type: 'sandbox_agent',
      environment_profile_id: 'prof-docker',
    }
    vm.selectedNodeData = noIdNode
    vm.saveGraphError = 'stale error'
    vm.runError = 'node_environment_profile_invalid: node missing'
    vm.setSelectedNodeEnvironmentProfile('prof-e2b')
    expect(noIdNode.environment_profile_id).toBe('prof-e2b')
    expect(vm.saveGraphError).toBe('stale error')
    expect(vm.runError).toBe('node_environment_profile_invalid: node missing')

    vm.onNodeClick({ node: { id: 'sandbox-1' } })
    await nextTick()
    vm.saveGraphError = "save failed for node 'sandbox-1'"
    vm.runError = "node_environment_profile_invalid: node 'sandbox-1' environment_profile_id missing"
    vm.runErrorNeedsModelBackend = true
    vm.setSelectedNodeEnvironmentProfile('prof-e2b')
    expect(vm.saveGraphError).toBeNull()
    expect(vm.runError).toBeNull()
    expect(vm.runErrorNeedsModelBackend).toBe(false)

    vm.runError = null
    vm.runErrorNeedsModelBackend = true
    vm.setSelectedNodeEnvironmentProfile('prof-e2b')
    expect(vm.runError).toBeNull()
    expect(vm.runErrorNeedsModelBackend).toBe(true)

    vm.runError = "SANDBOX_MISSING_COMMAND: node 'sandbox-1' has no command"
    vm.setSelectedNodeEnvironmentProfile('prof-docker')
    expect(vm.runError).toBe("SANDBOX_MISSING_COMMAND: node 'sandbox-1' has no command")

    pushSpy.mockRestore()
    wrapper.unmount()
  })
})
