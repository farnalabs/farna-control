import { describe, it, expect, vi, beforeEach } from 'vitest'
import { flushPromises } from '@vue/test-utils'
import { nextTick } from 'vue'
import type { FolderItem } from '../lib/api/folders'
import type { CanvasNodeProjection } from '../types/pipeline-graph-projection'
import {
  isPlainRecord,
  type AgentRecord,
  type CanvasNodeClickEvent,
  type EditorEdge,
  type EditorNode,
  type PipelineRecord,
  type SnapshotRecord,
} from '../views/pipelineEditorTypes'
import type { ApiCall, ApiResponse } from './helpers/pipelineEditorViewApi'

// NOTE: this spec mounts PipelineEditorView with the REAL useDataFetch —
// unlike PipelineEditorView.spec.ts, which mocks it — so the mount-time
// loader chain (loadPipeline/loadGraph/loadCatalog/loadFolders/
// loadLifecycleMaps) runs exactly as it does in the browser (FAR-629: the
// fetcher previously threw a pageErrorRef TDZ on every mount, which this
// suite now pins as fixed).

const apiGetMock = vi.hoisted(() => vi.fn<ApiCall>())

vi.mock('../composables/useApi', async () =>
  (await import('./helpers/pipelineEditorViewApi')).useApiMock(),
)

vi.mock('../lib/api/client', async () =>
  (await import('./helpers/pipelineEditorViewApi')).apiClientMock({ GET: apiGetMock }),
)

import { useApiFns } from './helpers/pipelineEditorViewApi'
import { mountPipelineEditor, pipelineEditorRouter as router, setPipelineEditorRoute } from './helpers/pipelineEditorViewHarness'

function pipelineFixture(): Partial<PipelineRecord> {
  return { id: 'test-pipeline-id', name: 'Test Pipeline' }
}

function agentFixture(): Partial<AgentRecord> {
  return { id: 'agent-1', name: 'Agent One' }
}

function snapshotFixture(id: string, snapshotVersion: number): Partial<SnapshotRecord> {
  return { id, snapshot_version: snapshotVersion }
}

function folderFixtures(): FolderItem[] {
  return [{ id: 'f-1', name: 'Prod', parent_id: null }]
}

function graphNode(overrides: Partial<EditorNode> = {}): EditorNode {
  return {
    id: 'node-1',
    node_type: 'agent',
    agent_id: 'agent-1',
    label: 'Agent Node',
    description: '',
    position: { x: 0, y: 0 },
    ...overrides,
  }
}

interface GraphPayload {
  nodes: EditorNode[]
  edges: EditorEdge[]
}

function graphPayload(): GraphPayload {
  return {
    nodes: [graphNode()],
    edges: [],
  }
}

interface PipelineEditorLoadVm {
  pageError: string | null
  pipeline: PipelineRecord | null | undefined
  rawNodes: EditorNode[]
  flowNodes: CanvasNodeProjection[]
  agents: AgentRecord[]
  snapshots: SnapshotRecord[]
  folders: FolderItem[]
  loading: boolean
  agentCatalogLoaded: boolean
  linkedLifecycleMaps?: unknown
  onNodeClick: (event: CanvasNodeClickEvent) => void
}

function isPipelineEditorLoadVm(value: unknown): value is PipelineEditorLoadVm {
  if (!isPlainRecord(value)) return false
  return (
    'pageError' in value &&
    'pipeline' in value &&
    Array.isArray(value.rawNodes) &&
    Array.isArray(value.flowNodes) &&
    Array.isArray(value.agents) &&
    Array.isArray(value.snapshots) &&
    Array.isArray(value.folders) &&
    typeof value.loading === 'boolean' &&
    typeof value.agentCatalogLoaded === 'boolean' &&
    typeof value.onNodeClick === 'function'
  )
}

function editorVm(wrapper: { vm: unknown }): PipelineEditorLoadVm {
  const vm = wrapper.vm
  if (!isPipelineEditorLoadVm(vm)) {
    throw new Error('mounted instance does not expose the PipelineEditorView load bindings')
  }
  return vm
}

function seedApiSuccess() {
  apiGetMock.mockImplementation((url: string) => {
    if (url.includes('/pipelines/{pipeline_id}/graph')) {
      return Promise.resolve({ data: graphPayload(), error: undefined })
    }
    if (url.includes('/snapshots')) {
      return Promise.resolve({
        data: { items: [snapshotFixture('s0', 0), snapshotFixture('s2', 2)] },
        error: undefined,
      })
    }
    if (url.includes('/pipelines/{pipeline_id}')) {
      return Promise.resolve({ data: pipelineFixture(), error: undefined })
    }
    return Promise.resolve({ data: { items: [] }, error: undefined })
  })
  useApiFns.get.mockImplementation((url: string) => {
    if (url.includes('/pipeline-folders')) {
      return Promise.resolve(folderFixtures())
    }
    if (url.endsWith('/lifecycle-maps')) {
      return Promise.resolve([{ id: 'lm-1' }])
    }
    if (url.includes('/lifecycle-maps/')) {
      return Promise.resolve({ id: 'lm-1', name: 'Checkout Flow', stages: [{ pipeline_id: 'test-pipeline-id' }] })
    }
    return Promise.resolve({ items: [] })
  })
}

function mountEditor() {
  return mountPipelineEditor()
}

// The global test setup mocks vue-router with a static route (params {}). The
// view captures `route.params.id` at setup, so seed it before every mount so
// pipeline-scoped calls and lifecycle-map matching carry the real id.
beforeEach(() => {
  setPipelineEditorRoute()
})

describe('PipelineEditorView — page load', () => {
  beforeEach(() => {
    vi.clearAllMocks()
  })

  it('loads the editor on mount: pipeline, graph, catalog and folders all land', async () => {
    seedApiSuccess()
    apiGetMock.mockImplementation((url: string) => {
      if (url.includes('/pipelines/{pipeline_id}/graph')) {
        return Promise.resolve({ data: graphPayload(), error: undefined })
      }
      if (url.includes('/snapshots')) {
        return Promise.resolve({
          data: { items: [snapshotFixture('s0', 0), snapshotFixture('s2', 2)] },
          error: undefined,
        })
      }
      if (url.includes('/api/v1/agents')) {
        return Promise.resolve({ data: { items: [agentFixture()] }, error: undefined })
      }
      if (url.includes('/pipelines/{pipeline_id}')) {
        return Promise.resolve({ data: pipelineFixture(), error: undefined })
      }
      return Promise.resolve({ data: { items: [] }, error: undefined })
    })

    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = mountEditor()
    await flushPromises()
    await nextTick()

    const vm = editorVm(wrapper)
    // the editor UI renders (toolbar + canvas), no error box
    expect(wrapper.find('[data-testid="pipeline-editor-toolbar"]').exists()).toBe(true)
    expect(wrapper.text()).toContain('Test Pipeline')
    expect(vm.pageError).toBeNull()
    // loadPipeline
    expect(vm.pipeline).toEqual(pipelineFixture())
    // loadGraph
    expect(vm.rawNodes).toEqual(graphPayload().nodes)
    expect(vm.flowNodes[0].data.label).toBe('Agent Node')
    // loadCatalog (snapshot_version 0 is filtered out)
    expect(vm.agents).toEqual([agentFixture()])
    expect(vm.snapshots).toEqual([snapshotFixture('s2', 2)])
    // loadFolders
    expect(vm.folders).toEqual(folderFixtures())
    expect(vm.linkedLifecycleMaps).toBeUndefined()
    wrapper.unmount()
  })

  it('surfaces a graph load failure as a page error instead of the editor', async () => {
    seedApiSuccess()
    apiGetMock.mockImplementation((url: string) => {
      if (url.includes('/pipelines/{pipeline_id}/graph')) {
        return Promise.resolve({ data: null, error: { detail: 'graph rejected' } })
      }
      if (url.includes('/pipelines/{pipeline_id}')) {
        return Promise.resolve({ data: pipelineFixture(), error: undefined })
      }
      return Promise.resolve({ data: { items: [] }, error: undefined })
    })

    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = mountEditor()
    await flushPromises()
    await nextTick()

    expect(wrapper.text()).toContain('Failed to load graph: graph rejected')
    expect(wrapper.find('[data-testid="pipeline-editor-toolbar"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('surfaces a pipeline fetch rejection as an announced banner while keeping the editor usable', async () => {
    // The pipeline RECORD supplies the name/settings; the graph drives the
    // editor and loads independently. Failing the whole page because the name
    // could not be fetched contradicts the environment-profile contract (the
    // editor must stay usable without the record), so a record failure is a
    // banner, never a page takeover.
    seedApiSuccess()
    apiGetMock.mockImplementation((url: string) => {
      if (url.includes('/pipelines/{pipeline_id}/graph')) {
        return Promise.resolve({ data: graphPayload(), error: undefined })
      }
      if (url.includes('/pipelines/{pipeline_id}')) {
        return Promise.reject(new Error('pipeline exploded'))
      }
      return Promise.resolve({ data: { items: [] }, error: undefined })
    })

    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = mountEditor()
    await flushPromises()
    await nextTick()

    const alert = wrapper.find('[role="alert"]')
    expect(alert.exists()).toBe(true)
    expect(alert.text()).toContain('Failed to load pipeline: pipeline exploded')
    expect(wrapper.find('[data-testid="pipeline-editor-toolbar"]').exists()).toBe(true)
    wrapper.unmount()
  })

  it('keeps the editor usable when the folder tree fails to load (fail-open loader)', async () => {
    seedApiSuccess()
    const warnSpy = vi.spyOn(console, 'warn').mockImplementation(() => {})
    useApiFns.get.mockImplementation((url: string) => {
      if (url.includes('/pipeline-folders')) return Promise.reject(new Error('folders down'))
      if (url.endsWith('/lifecycle-maps')) return Promise.resolve([])
      return Promise.resolve({ items: [] })
    })

    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = mountEditor()
    await flushPromises()
    await nextTick()

    const vm = editorVm(wrapper)
    expect(wrapper.find('[data-testid="pipeline-editor-toolbar"]').exists()).toBe(true)
    expect(vm.pageError).toBeNull()
    expect(vm.folders).toEqual([])
    warnSpy.mockRestore()
    wrapper.unmount()
  })

  it('does not request lifecycle maps when the editor loads', async () => {
    seedApiSuccess()
    apiGetMock.mockImplementation((url: string) => {
      if (url.includes('/pipelines/{pipeline_id}/graph')) {
        return Promise.resolve({ data: graphPayload(), error: undefined })
      }
      if (url.includes('/pipelines/{pipeline_id}')) {
        return Promise.resolve({ data: pipelineFixture(), error: undefined })
      }
      return Promise.resolve({ data: { items: [] }, error: undefined })
    })

    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = mountEditor()
    await flushPromises()
    await nextTick()

    const vm = editorVm(wrapper)
    expect(wrapper.find('[data-testid="pipeline-editor-toolbar"]').exists()).toBe(true)
    expect(vm.pageError).toBeNull()
    expect(useApiFns.get).not.toHaveBeenCalledWith(expect.stringContaining('/lifecycle-maps'))
    expect(vm.linkedLifecycleMaps).toBeUndefined()
    wrapper.unmount()
  })

  it('keeps the editor usable when the catalog fails to load (fail-open loader)', async () => {
    seedApiSuccess()
    const warnSpy = vi.spyOn(console, 'warn').mockImplementation(() => {})
    apiGetMock.mockImplementation((url: string) => {
      if (url.includes('/pipelines/{pipeline_id}/graph')) {
        return Promise.resolve({ data: graphPayload(), error: undefined })
      }
      if (url.includes('/pipelines/{pipeline_id}')) {
        return Promise.resolve({ data: pipelineFixture(), error: undefined })
      }
      // agents/connectors/model-backends/schemas/snapshots/parameter-schemas
      return Promise.reject(new Error('catalog down'))
    })

    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = mountEditor()
    await flushPromises()
    await nextTick()

    const vm = editorVm(wrapper)
    expect(wrapper.find('[data-testid="pipeline-editor-toolbar"]').exists()).toBe(true)
    expect(vm.pageError).toBeNull()
    expect(vm.agents).toEqual([])
    expect(vm.snapshots).toEqual([])
    warnSpy.mockRestore()
    wrapper.unmount()
  })

  it('does not let a stalled auxiliary version-chip request delay the editor load (FAR-1895)', async () => {
    // The chip's server-filtered version query (`exclude_created_kind`) NEVER
    // settles here. It is an auxiliary request, so the catalog-driven load must
    // still resolve and paint — spinner gone, toolbar up, pipeline named —
    // while that version request is STILL OUTSTANDING.
    //
    // Under the old `await versionRequest` inside loadCatalog this test FAILS:
    // loadCatalog never resolves, so the useDataFetch Promise.all never
    // resolves, `loading` stays true and the full-page spinner stays up.
    let releaseVersionRequest: (value: ApiResponse) => void = () => {}
    let versionRequestObserved = false
    apiGetMock.mockImplementation((url: string, init?: unknown) => {
      if (url.includes('/snapshots')) {
        const params = isPlainRecord(init) ? init.params : undefined
        const query = isPlainRecord(params) ? params.query : undefined
        const excludedKinds = isPlainRecord(query) ? query.exclude_created_kind : undefined
        if (Array.isArray(excludedKinds)) {
          versionRequestObserved = true
          return new Promise<ApiResponse>((resolve) => { releaseVersionRequest = resolve })
        }
        return Promise.resolve({
          data: { items: [snapshotFixture('s0', 0), snapshotFixture('s2', 2)] },
          error: undefined,
        })
      }
      if (url.includes('/pipelines/{pipeline_id}/graph')) {
        return Promise.resolve({ data: graphPayload(), error: undefined })
      }
      if (url.includes('/pipelines/{pipeline_id}')) {
        return Promise.resolve({ data: pipelineFixture(), error: undefined })
      }
      return Promise.resolve({ data: { items: [] }, error: undefined })
    })

    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = mountEditor()
    await flushPromises()
    await nextTick()

    // The load completed while the version request is still in flight.
    expect(versionRequestObserved).toBe(true)
    const vm = editorVm(wrapper)
    expect(vm.loading).toBe(false)
    expect(wrapper.find('[data-testid="pipeline-editor-toolbar"]').exists()).toBe(true)
    expect(wrapper.text()).toContain('Test Pipeline')

    // Cleanup: release the stalled request so no deadline timer lingers.
    releaseVersionRequest({ data: { items: [] }, error: undefined })
    await flushPromises()
    wrapper.unmount()
  })
})

describe('PipelineEditorView — page failure and retry', () => {
  beforeEach(() => {
    vi.clearAllMocks()
  })

  it('announces a graph load failure and retry re-runs the page loaders to recover the editor', async () => {
    seedApiSuccess()
    let graphFails = true
    apiGetMock.mockImplementation((url: string) => {
      if (url.includes('/pipelines/{pipeline_id}/graph')) {
        return graphFails
          ? Promise.reject(new Error('graph exploded'))
          : Promise.resolve({ data: graphPayload(), error: undefined })
      }
      if (url.includes('/snapshots')) {
        return Promise.resolve({ data: { items: [snapshotFixture('s2', 2)] }, error: undefined })
      }
      if (url.includes('/pipelines/{pipeline_id}')) {
        return Promise.resolve({ data: pipelineFixture(), error: undefined })
      }
      return Promise.resolve({ data: { items: [] }, error: undefined })
    })

    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = mountEditor()
    await flushPromises()
    await nextTick()

    // The failure replaces the editor with an ANNOUNCED alert carrying the
    // retry affordance, rather than a dead page with no recovery.
    const alert = wrapper.find('[role="alert"]')
    expect(alert.exists()).toBe(true)
    expect(alert.text()).toContain('Failed to load graph: graph exploded')
    expect(wrapper.find('[data-testid="pipeline-editor-toolbar"]').exists()).toBe(false)

    graphFails = false
    await alert.find('[data-testid="error-alert-retry"]').trigger('click')
    await flushPromises()
    await nextTick()

    // Recovery: reloadPage re-ran pipeline + graph + catalog loaders, so the
    // editor is back and the page error cleared.
    const vm = editorVm(wrapper)
    expect(vm.pageError).toBeNull()
    expect(wrapper.find('[role="alert"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="pipeline-editor-toolbar"]').exists()).toBe(true)
    expect(wrapper.text()).toContain('Test Pipeline')
    expect(vm.rawNodes).toEqual(graphPayload().nodes)
    wrapper.unmount()
  })

  it('surfaces a failed pipeline-record load as a non-fatal banner and retry recovers', async () => {
    // The record only supplies the name/settings; the graph-driven editor is
    // still usable (the environment-profile selector binds independently), so
    // this failure must be visible WITHOUT taking the page over.
    seedApiSuccess()
    let pipelineFails = true
    apiGetMock.mockImplementation((url: string) => {
      if (url.includes('/pipelines/{pipeline_id}/graph')) {
        return Promise.resolve({ data: graphPayload(), error: undefined })
      }
      if (url.includes('/pipelines/{pipeline_id}')) {
        return pipelineFails
          ? Promise.resolve({ data: null, error: { detail: 'pipeline rejected' } })
          : Promise.resolve({ data: pipelineFixture(), error: undefined })
      }
      return Promise.resolve({ data: { items: [] }, error: undefined })
    })

    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = mountEditor()
    await flushPromises()
    await nextTick()

    const alert = wrapper.find('[role="alert"]')
    expect(alert.exists()).toBe(true)
    expect(alert.text()).toContain('Failed to load pipeline: pipeline rejected')
    // Non-fatal: the editor is still there beneath the banner.
    expect(wrapper.find('[data-testid="pipeline-editor-toolbar"]').exists()).toBe(true)

    pipelineFails = false
    await alert.find('[data-testid="error-alert-retry"]').trigger('click')
    await flushPromises()
    await nextTick()

    expect(wrapper.find('[role="alert"]').exists()).toBe(false)
    expect(wrapper.text()).toContain('Test Pipeline')
    expect(wrapper.find('[data-testid="pipeline-editor-toolbar"]').exists()).toBe(true)
    wrapper.unmount()
  })
})

// FAR-2901 review: a failed /api/v1/agents fetch must never be mistaken for an
// org that has no agents. Both collapse to `[]`, so the empty-state "create
// one" link is gated on the catalog request having actually SUCCEEDED.
describe('PipelineEditorView — empty agent catalog gate', () => {
  const unboundGraph = (): GraphPayload => ({
    nodes: [graphNode({ id: 'node-unbound', agent_id: null, label: 'Unbound Agent' })],
    edges: [],
  })

  function seedGraph() {
    seedApiSuccess()
    apiGetMock.mockImplementation((url: string) => {
      if (url.includes('/pipelines/{pipeline_id}/graph')) {
        return Promise.resolve({ data: unboundGraph(), error: undefined })
      }
      if (url.includes('/snapshots')) {
        return Promise.resolve({ data: { items: [] }, error: undefined })
      }
      if (url.includes('/pipelines/{pipeline_id}')) {
        return Promise.resolve({ data: pipelineFixture(), error: undefined })
      }
      return Promise.resolve({ data: { items: [] }, error: undefined })
    })
  }

  async function mountAndSelectUnbound() {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = mountEditor()
    await flushPromises()
    await nextTick()
    editorVm(wrapper).onNodeClick({ node: { id: 'node-unbound' } })
    await nextTick()
    return wrapper
  }

  beforeEach(() => {
    vi.clearAllMocks()
  })

  it('offers the create-agent link when the agent catalog loaded empty', async () => {
    seedGraph()
    const wrapper = await mountAndSelectUnbound()

    expect(editorVm(wrapper).agentCatalogLoaded).toBe(true)
    expect(wrapper.find('[data-testid="pipeline-editor-create-agent-link"]').exists()).toBe(true)
    wrapper.unmount()
  })

  it('withholds the create-agent link when the agents request returns an error', async () => {
    seedGraph()
    apiGetMock.mockImplementation((url: string) => {
      if (url.includes('/api/v1/agents')) {
        return Promise.resolve({ data: null, error: { detail: 'agents down' } })
      }
      if (url.includes('/pipelines/{pipeline_id}/graph')) {
        return Promise.resolve({ data: unboundGraph(), error: undefined })
      }
      if (url.includes('/snapshots')) {
        return Promise.resolve({ data: { items: [] }, error: undefined })
      }
      if (url.includes('/pipelines/{pipeline_id}')) {
        return Promise.resolve({ data: pipelineFixture(), error: undefined })
      }
      return Promise.resolve({ data: { items: [] }, error: undefined })
    })
    const wrapper = await mountAndSelectUnbound()

    expect(editorVm(wrapper).agentCatalogLoaded).toBe(false)
    expect(wrapper.find('[data-testid="pipeline-editor-create-agent-link"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('withholds the create-agent link when the agents request rejects', async () => {
    seedGraph()
    apiGetMock.mockImplementation((url: string) => {
      if (url.includes('/api/v1/agents')) {
        return Promise.reject(new Error('network down'))
      }
      if (url.includes('/pipelines/{pipeline_id}/graph')) {
        return Promise.resolve({ data: unboundGraph(), error: undefined })
      }
      if (url.includes('/snapshots')) {
        return Promise.resolve({ data: { items: [] }, error: undefined })
      }
      if (url.includes('/pipelines/{pipeline_id}')) {
        return Promise.resolve({ data: pipelineFixture(), error: undefined })
      }
      return Promise.resolve({ data: { items: [] }, error: undefined })
    })
    const wrapper = await mountAndSelectUnbound()

    expect(editorVm(wrapper).agentCatalogLoaded).toBe(false)
    expect(wrapper.find('[data-testid="pipeline-editor-create-agent-link"]').exists()).toBe(false)
    wrapper.unmount()
  })
})
