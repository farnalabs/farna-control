import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { flushPromises } from '@vue/test-utils'
import { nextTick } from 'vue'

// The module doubles live in ./helpers/pipelineEditorViewApi; the router and
// mount host live in ./helpers/pipelineEditorViewHarness, so the four
// PipelineEditorView sweeps share them instead of each carrying a copy.
import {
  mountPipelineEditor as mountEditor,
  pipelineEditorRouter as router,
  setPipelineEditorRoute,
} from './helpers/pipelineEditorViewHarness'
import { useApiFns } from './helpers/pipelineEditorViewApi'
import { isPlainRecord, type EditorNode, type PipelineRecord } from '../views/pipelineEditorTypes'
import type { WorstCase } from '../lib/worstCase'

type PipelineFixture = Omit<Partial<PipelineRecord>, 'retry_policy' | 'node_timeout_seconds'> & {
  retry_policy?: Record<string, unknown> | unknown[] | string | null
  node_timeout_seconds?: number | null
}

type EditorNodeFixture = Omit<Partial<EditorNode>, 'timeout_seconds'> & {
  id: string
  timeout_seconds?: unknown
}

interface PipelineEditorWorstCaseVm {
  pipeline: PipelineFixture | null | undefined
  selectedNodeData: EditorNodeFixture | null
  retryPolicyOpen: boolean
  retryPolicyMode: 'all' | 'specific'
  retryPolicyEvents: string[]
  retryPolicyMaxRetries: number
  storedPipelineRetryPolicy: Record<string, unknown> | null
  worstCaseTimeoutSeconds: number | null
  selectedNodeWorstCase: WorstCase | null
}

function isPipelineEditorWorstCaseVm(value: unknown): value is PipelineEditorWorstCaseVm {
  return (
    isPlainRecord(value) &&
    'pipeline' in value &&
    'selectedNodeData' in value &&
    'storedPipelineRetryPolicy' in value &&
    'worstCaseTimeoutSeconds' in value &&
    'selectedNodeWorstCase' in value
  )
}

function editorVm(wrapper: { vm: unknown }): PipelineEditorWorstCaseVm {
  const vm = wrapper.vm
  if (!isPipelineEditorWorstCaseVm(vm)) {
    throw new Error('mounted instance does not expose the PipelineEditorView bindings')
  }
  return vm
}

vi.mock('../composables/useDataFetch', async () => (await import('./helpers/pipelineEditorViewApi')).useDataFetchMock())
vi.mock('../composables/useApi', async () => (await import('./helpers/pipelineEditorViewApi')).useApiMock())
vi.mock('../lib/api/client', async () => (await import('./helpers/pipelineEditorViewApi')).apiClientMock())

beforeEach(async () => {
  vi.clearAllMocks()
  useApiFns.get.mockReset()
  useApiFns.post.mockReset()
  useApiFns.get.mockResolvedValue({ items: [] })
  useApiFns.post.mockResolvedValue({})
  setPipelineEditorRoute()
})

afterEach(() => {
  vi.restoreAllMocks()
})

describe('PipelineEditorView worst-case node time (FAR-2072)', () => {
  it('renders the retry-panel and node ceilings from the stored retry policy', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = mountEditor()
    await flushPromises()
    const vm = editorVm(wrapper)

    vm.pipeline = { retry_policy: { max_retries: 2 }, node_timeout_seconds: 3300 }
    vm.retryPolicyOpen = true
    vm.retryPolicyMode = 'all'
    vm.retryPolicyMaxRetries = 2
    vm.selectedNodeData = {
      id: 'node-1',
      node_type: 'sandbox_agent',
      label: 'Node One',
      description: '',
      timeout_seconds: 3300,
      agent_commands: [],
    }
    await nextTick()

    const panelCeiling = wrapper.find('[data-testid="pipeline-editor-retry-policy-worst-case"]')
    expect(panelCeiling.exists()).toBe(true)
    expect(panelCeiling.text()).toContain('worst case: 3 attempts × 55m = 2h45m')

    const nodeCeiling = wrapper.find('[data-testid="pipeline-editor-node-worst-case"]')
    expect(nodeCeiling.exists()).toBe(true)
    expect(nodeCeiling.text()).toContain('worst case: 3 attempts × 55m = 2h45m')

    wrapper.unmount()
  })

  it('falls back to the pipeline default timeout when the node has none', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = mountEditor()
    await flushPromises()
    const vm = editorVm(wrapper)

    vm.pipeline = { retry_policy: { max_retries: 1 }, node_timeout_seconds: 600 }
    vm.retryPolicyOpen = false
    vm.selectedNodeData = {
      id: 'node-1',
      node_type: 'sandbox_agent',
      label: 'Node One',
      description: '',
      timeout_seconds: null,
      agent_commands: [],
    }
    await nextTick()

    expect(vm.storedPipelineRetryPolicy).toEqual({ max_retries: 1 })
    expect(vm.worstCaseTimeoutSeconds).toBe(600)
    expect(vm.selectedNodeWorstCase).toEqual({
      attempts: 2,
      timeoutSeconds: 600,
      totalSeconds: 1200,
    })

    wrapper.unmount()
  })

  it('has no ceiling when neither the node nor the pipeline sets a timeout', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = mountEditor()
    await flushPromises()
    const vm = editorVm(wrapper)

    vm.pipeline = { retry_policy: null, node_timeout_seconds: null }
    vm.retryPolicyOpen = false
    vm.selectedNodeData = {
      id: 'node-1',
      node_type: 'sandbox_agent',
      label: 'Node One',
      description: '',
      timeout_seconds: undefined,
      agent_commands: [],
    }
    await nextTick()

    expect(vm.storedPipelineRetryPolicy).toBeNull()
    expect(vm.worstCaseTimeoutSeconds).toBeNull()
    expect(vm.selectedNodeWorstCase).toBeNull()

    wrapper.unmount()
  })

  it('treats a malformed stored retry policy as absent', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = mountEditor()
    await flushPromises()
    const vm = editorVm(wrapper)

    for (const retryPolicy of ['not-an-object', ['bad']]) {
      vm.pipeline = { retry_policy: retryPolicy, node_timeout_seconds: 3300 }
      expect(vm.storedPipelineRetryPolicy).toBeNull()
    }

    wrapper.unmount()
  })

  it('hides the panel ceiling when no timeout is configured', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = mountEditor()
    await flushPromises()
    const vm = editorVm(wrapper)

    vm.pipeline = { retry_policy: { max_retries: 2 }, node_timeout_seconds: null }
    vm.retryPolicyOpen = true
    // A zero budget exercises the falsy draft branch; no timeout leaves the
    // ceiling null so the v-if hides it.
    vm.retryPolicyMode = 'all'
    vm.retryPolicyMaxRetries = 0
    await nextTick()

    expect(wrapper.find('[data-testid="pipeline-editor-retry-policy-panel"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="pipeline-editor-retry-policy-worst-case"]').exists()).toBe(false)

    wrapper.unmount()
  })

  it('follows a specific-event draft policy while the panel is open', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = mountEditor()
    await flushPromises()
    const vm = editorVm(wrapper)

    vm.pipeline = { retry_policy: null, node_timeout_seconds: 3300 }
    vm.retryPolicyOpen = true
    vm.retryPolicyMode = 'specific'
    vm.retryPolicyEvents = ['timeout']
    vm.retryPolicyMaxRetries = 1
    await nextTick()

    const ceiling = wrapper.find('[data-testid="pipeline-editor-retry-policy-worst-case"]')
    expect(ceiling.exists()).toBe(true)
    expect(ceiling.text()).toContain('worst case: 2 attempts × 55m = 1h50m')

    wrapper.unmount()
  })

  it('hides the node ceiling when the timeout cannot be resolved to a number', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = mountEditor()
    await flushPromises()
    const vm = editorVm(wrapper)

    vm.pipeline = { retry_policy: null, node_timeout_seconds: null }
    vm.retryPolicyOpen = false
    vm.selectedNodeData = {
      id: 'node-1',
      node_type: 'sandbox_agent',
      label: 'Node One',
      description: '',
      // Truthy so the timeout block renders, but not resolvable to a duration.
      timeout_seconds: 'not-a-number',
      agent_commands: [],
    }
    await nextTick()

    expect(wrapper.find('[data-testid="pipeline-editor-node-worst-case"]').exists()).toBe(false)

    wrapper.unmount()
  })
})
