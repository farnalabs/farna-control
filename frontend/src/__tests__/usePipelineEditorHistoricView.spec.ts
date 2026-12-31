import { describe, it, expect, vi, afterEach, beforeEach } from 'vitest'
import { defineComponent, h, ref } from 'vue'
import { flushPromises, mount } from '@vue/test-utils'
import { createMemoryHistory, createRouter } from 'vue-router'
import { MarkerType } from '@vue-flow/core'
import type { components } from '../lib/api/schema'
import type { CanvasFlowEdge, CanvasNodeProjection } from '../types/pipeline-graph-projection'
import type { EditorEdge, EditorNode, SnapshotRecord } from '../views/pipelineEditorTypes'
import {
  usePipelineEditorHistoricView,
  type VersionDetailStatus,
  type VersionLookupStatus,
} from '../composables/usePipelineEditorHistoricView'
import { formatDateShort } from '../lib/formatDate'
import { shortId } from '../utils/format'

const { apiGetMock } = vi.hoisted(() => ({ apiGetMock: vi.fn() }))

vi.mock('../lib/api/client', () => ({
  api: { GET: apiGetMock },
}))

vi.mock('vue-i18n', () => ({
  useI18n: () => ({
    t: (key: string, params?: Record<string, unknown>) =>
      params ? `${key}:${JSON.stringify(params)}` : key,
  }),
}))

vi.mock('vue-router', async (importOriginal) => {
  const actual = await importOriginal<typeof import('vue-router')>()
  return { ...actual }
})

const PIPELINE_ID = 'test-pipeline-id'
const EDITOR_PATH = `/pipelines/${PIPELINE_ID}/editor`

type SnapshotDetail = components['schemas']['SnapshotDetailResponse']

interface ApiResult {
  data?: SnapshotDetail
  error?: unknown
  response?: { status: number }
}

interface Deferred<T> {
  promise: Promise<T>
  resolve: (value: T) => void
  reject: (reason?: unknown) => void
}

function deferred<T>(): Deferred<T> {
  let resolve!: (value: T) => void
  let reject!: (reason?: unknown) => void
  const promise = new Promise<T>((res, rej) => {
    resolve = res
    reject = rej
  })
  return { promise, resolve, reject }
}

function snapshot(id: string, snapshotVersion: number, createdKind = 'edit'): SnapshotRecord {
  return {
    id,
    pipeline_id: PIPELINE_ID,
    snapshot_version: snapshotVersion,
    tag: null,
    notes: null,
    created_at: '2026-08-01T12:00:00Z',
    created_by: 'acct-0123456789abcdef',
    version_kind: createdKind,
    created_kind: createdKind,
    draft: false,
    channel: 'none',
  }
}

function snapshotDetail(
  id: string,
  snapshotVersion: number,
  graph: Record<string, unknown> | null = { nodes: [], edges: [] },
  fields: Partial<SnapshotDetail> = {},
): SnapshotDetail {
  return {
    ...snapshot(id, snapshotVersion),
    graph_json: graph,
    ...fields,
  }
}

function canvasNode(id: string): CanvasNodeProjection {
  return {
    id,
    type: 'agent',
    position: { x: 0, y: 0 },
    data: {
      label: id,
      description: '',
      node_type: 'agent',
      hitl_config: null,
      policy_gate: null,
      parameter_set_id: null,
      parameter_overrides: null,
      hasCapabilityScope: false,
      connector_binding: null,
      router_config: null,
    },
  }
}

function canvasEdge(id: string): CanvasFlowEdge {
  return {
    id,
    source: 'node-a',
    target: 'node-b',
    type: 'smoothstep',
    animated: false,
    style: {},
    markerEnd: { type: MarkerType.ArrowClosed, width: 16, height: 16, color: '#000000' },
    data: {
      hitl_review_config: null,
      edge_type: 'normal',
      condition_expression: null,
      max_iterations: 0,
      routing_label: '',
    },
  }
}

function editorEdge(id: string): EditorEdge {
  return {
    id,
    source_node_id: 'node-a',
    target_node_id: 'node-b',
    edge_type: 'normal',
    source_port: 'out',
    target_port: 'in',
  }
}

type SecretCanvasNode = CanvasNodeProjection & { env_vars?: Record<string, string> }
type SecretEditorNode = EditorNode & { env_vars?: Record<string, string> }

function secretCanvasNode(id: string): SecretCanvasNode {
  return { ...canvasNode(id), env_vars: { TOKEN: 'secret-token' } }
}

function secretEditorNode(id: string): SecretEditorNode {
  return { id, node_type: 'agent', label: id, env_vars: { TOKEN: 'secret-token' } }
}

interface HarnessQuery {
  snapshotParam?: string | null
  versionParam?: string | null
  historicRequested?: boolean
  compareRequested?: boolean
  latestSnapshotId?: string | null
  requestedVersion?: number | null
  versionLookupStatus?: VersionLookupStatus
  resolvedSnapshotId?: string | null
}

interface HarnessState {
  versionDetailStatus?: VersionDetailStatus
  viewSnapshot?: SnapshotDetail | null
  viewSnapshotId?: string | null
  viewRawNodes?: EditorNode[]
  viewRawEdges?: EditorEdge[]
  viewFlowNodes?: CanvasNodeProjection[]
  viewFlowEdges?: CanvasFlowEdge[]
}

interface HarnessInput {
  query?: HarnessQuery
  state?: HarnessState
  routeQuery?: Record<string, string>
  snapshots?: SnapshotRecord[]
  currentVersionSnapshots?: SnapshotRecord[]
  rawNodes?: EditorNode[]
  rawEdges?: EditorEdge[]
  flowNodes?: CanvasNodeProjection[]
  flowEdges?: CanvasFlowEdge[]
  pageError?: string | null
  showVersionTimeline?: boolean
}

type Historic = ReturnType<typeof usePipelineEditorHistoricView>

const mounted: Array<{ unmount: () => void }> = []

async function createHarness(input: HarnessInput = {}) {
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      {
        path: '/pipelines/:id/editor',
        name: 'pipeline-editor',
        component: defineComponent({ template: '<div />' }),
      },
    ],
  })
  await router.push({ path: EDITOR_PATH, query: input.routeQuery ?? {} })
  const route = router.currentRoute.value
  const pushSpy = vi.spyOn(router, 'push').mockResolvedValue(undefined)

  const snapshotParam = ref<string | null>(input.query?.snapshotParam ?? null)
  const versionParam = ref<string | null>(input.query?.versionParam ?? null)
  const historicRequested = ref(input.query?.historicRequested ?? false)
  const compareRequested = ref(input.query?.compareRequested ?? false)
  const latestSnapshotId = ref<string | null>(input.query?.latestSnapshotId ?? null)
  const requestedVersion = ref<number | null>(input.query?.requestedVersion ?? null)
  const versionLookupStatus = ref<VersionLookupStatus>(input.query?.versionLookupStatus ?? 'idle')
  const resolvedSnapshotId = ref<string | null>(input.query?.resolvedSnapshotId ?? null)

  const snapshots = ref<SnapshotRecord[]>(input.snapshots ?? [])
  const currentVersionSnapshots = ref<SnapshotRecord[]>(input.currentVersionSnapshots ?? [])
  const versionDetailStatus = ref<VersionDetailStatus>(input.state?.versionDetailStatus ?? 'idle')
  const viewSnapshot = ref<SnapshotDetail | null>(input.state?.viewSnapshot ?? null)
  const viewSnapshotId = ref<string | null>(input.state?.viewSnapshotId ?? null)
  const viewRawNodes = ref<EditorNode[]>(input.state?.viewRawNodes ?? [])
  const viewRawEdges = ref<EditorEdge[]>(input.state?.viewRawEdges ?? [])
  const viewFlowNodes = ref<CanvasNodeProjection[]>(input.state?.viewFlowNodes ?? [])
  const viewFlowEdges = ref<CanvasFlowEdge[]>(input.state?.viewFlowEdges ?? [])
  const rawNodes = ref<EditorNode[]>(input.rawNodes ?? [])
  const rawEdges = ref<EditorEdge[]>(input.rawEdges ?? [])
  const flowNodes = ref<CanvasNodeProjection[]>(input.flowNodes ?? [])
  const flowEdges = ref<CanvasFlowEdge[]>(input.flowEdges ?? [])
  const pageError = ref<string | null>(input.pageError ?? null)
  const showVersionTimeline = ref(input.showVersionTimeline ?? false)
  const onPaneClick = vi.fn()

  let historic!: Historic
  const Host = defineComponent({
    setup() {
      historic = usePipelineEditorHistoricView({
        pipelineId: PIPELINE_ID,
        route,
        router,
        snapshots,
        currentVersionSnapshots,
        query: {
          snapshotParam,
          versionParam,
          historicRequested,
          compareRequested,
          latestSnapshotId,
          requestedVersion,
          versionLookupStatus,
          resolvedSnapshotId,
        },
        state: {
          versionDetailStatus,
          viewSnapshot,
          viewSnapshotId,
          viewRawNodes,
          viewRawEdges,
          viewFlowNodes,
          viewFlowEdges,
        },
        rawNodes,
        rawEdges,
        flowNodes,
        flowEdges,
        pageError,
        showVersionTimeline,
        onPaneClick,
      })
      return {}
    },
    render() {
      return h('div')
    },
  })
  const wrapper = mount(Host)
  const record: { unmount: () => void } = {
    unmount: () => {
      wrapper.unmount()
      const index = mounted.indexOf(record)
      if (index >= 0) mounted.splice(index, 1)
    },
  }
  mounted.push(record)

  return {
    historic,
    unmount: record.unmount,
    pushSpy,
    route,
    onPaneClick,
    snapshotParam,
    versionParam,
    historicRequested,
    compareRequested,
    latestSnapshotId,
    requestedVersion,
    versionLookupStatus,
    resolvedSnapshotId,
    snapshots,
    currentVersionSnapshots,
    versionDetailStatus,
    viewSnapshot,
    viewSnapshotId,
    viewRawNodes,
    viewRawEdges,
    viewFlowNodes,
    viewFlowEdges,
    rawNodes,
    rawEdges,
    flowNodes,
    flowEdges,
    pageError,
    showVersionTimeline,
  }
}

beforeEach(() => {
  apiGetMock.mockReset()
})

afterEach(() => {
  while (mounted.length > 0) mounted[0].unmount()
  vi.clearAllMocks()
})

describe('usePipelineEditorHistoricView projections', () => {
  it('displayNodes projects the frozen graph while viewing and the live graph otherwise', async () => {
    const frozen = secretCanvasNode('frozen')
    const harness = await createHarness({
      query: { resolvedSnapshotId: 'snap-4' },
      state: {
        viewSnapshot: snapshotDetail('snap-4', 4),
        viewSnapshotId: 'snap-4',
        viewFlowNodes: [frozen],
      },
      flowNodes: [canvasNode('live')],
    })

    expect('env_vars' in harness.viewFlowNodes.value[0]).toBe(true)
    expect(harness.historic.isViewing.value).toBe(true)
    expect(harness.historic.displayNodes.value.map((node) => node.id)).toEqual(['frozen'])
    expect('env_vars' in harness.historic.displayNodes.value[0]).toBe(false)
    expect('env_vars' in harness.viewFlowNodes.value[0]).toBe(true)
    expect(harness.flowNodes.value.map((node) => node.id)).toEqual(['live'])

    harness.historic.displayNodes.value = [secretCanvasNode('edited-frozen')]
    expect(harness.viewFlowNodes.value.map((node) => node.id)).toEqual(['edited-frozen'])
    expect('env_vars' in harness.viewFlowNodes.value[0]).toBe(false)
    expect(harness.flowNodes.value.map((node) => node.id)).toEqual(['live'])

    harness.viewSnapshotId.value = 'other'
    expect(harness.historic.isViewing.value).toBe(false)
    expect(harness.historic.displayNodes.value.map((node) => node.id)).toEqual(['live'])

    harness.historic.displayNodes.value = [canvasNode('live-edited')]
    expect(harness.flowNodes.value.map((node) => node.id)).toEqual(['live-edited'])
    expect(harness.viewFlowNodes.value.map((node) => node.id)).toEqual(['edited-frozen'])
  })

  it('displayEdges projects the frozen edges while viewing and the live edges otherwise', async () => {
    const harness = await createHarness({
      query: { resolvedSnapshotId: 'snap-4' },
      state: {
        viewSnapshot: snapshotDetail('snap-4', 4),
        viewSnapshotId: 'snap-4',
        viewFlowEdges: [canvasEdge('frozen-edge')],
      },
      flowEdges: [canvasEdge('live-edge')],
    })

    expect(harness.historic.displayEdges.value.map((edge) => edge.id)).toEqual(['frozen-edge'])

    harness.historic.displayEdges.value = [canvasEdge('edited-frozen-edge')]
    expect(harness.viewFlowEdges.value.map((edge) => edge.id)).toEqual(['edited-frozen-edge'])
    expect(harness.flowEdges.value.map((edge) => edge.id)).toEqual(['live-edge'])

    harness.viewSnapshotId.value = 'other'
    expect(harness.historic.displayEdges.value.map((edge) => edge.id)).toEqual(['live-edge'])

    harness.historic.displayEdges.value = [canvasEdge('live-edited-edge')]
    expect(harness.flowEdges.value.map((edge) => edge.id)).toEqual(['live-edited-edge'])
    expect(harness.viewFlowEdges.value.map((edge) => edge.id)).toEqual(['edited-frozen-edge'])
  })

  it('inspectSourceNodes and inspectSourceEdges read the frozen graph while viewing and the live graph otherwise', async () => {
    const frozenNode = secretEditorNode('frozen-node')
    const harness = await createHarness({
      query: { resolvedSnapshotId: 'snap-4' },
      state: {
        viewSnapshot: snapshotDetail('snap-4', 4),
        viewSnapshotId: 'snap-4',
        viewRawNodes: [frozenNode],
        viewRawEdges: [editorEdge('frozen-edge')],
      },
      rawNodes: [secretEditorNode('live-node')],
      rawEdges: [editorEdge('live-edge')],
    })

    expect('env_vars' in harness.viewRawNodes.value[0]).toBe(true)
    expect(harness.historic.inspectSourceNodes.value.map((node) => node.id)).toEqual(['frozen-node'])
    expect('env_vars' in harness.historic.inspectSourceNodes.value[0]).toBe(false)
    expect(harness.historic.inspectSourceEdges.value.map((edge) => edge.id)).toEqual(['frozen-edge'])

    harness.viewSnapshotId.value = 'other'
    expect(harness.historic.inspectSourceNodes.value.map((node) => node.id)).toEqual(['live-node'])
    expect('env_vars' in harness.historic.inspectSourceNodes.value[0]).toBe(true)
    expect(harness.historic.inspectSourceEdges.value.map((edge) => edge.id)).toEqual(['live-edge'])
  })
})

describe('usePipelineEditorHistoricView route-derived flags', () => {
  it('isViewing turns true only when the resolved snapshot matches the loaded detail', async () => {
    const harness = await createHarness()

    expect(harness.historic.isViewing.value).toBe(false)

    harness.resolvedSnapshotId.value = 'snap-4'
    expect(harness.historic.isViewing.value).toBe(false)

    harness.viewSnapshotId.value = 'snap-9'
    harness.viewSnapshot.value = snapshotDetail('snap-4', 4)
    expect(harness.historic.isViewing.value).toBe(false)

    harness.viewSnapshotId.value = 'snap-4'
    expect(harness.historic.isViewing.value).toBe(true)

    harness.viewSnapshot.value = null
    expect(harness.historic.isViewing.value).toBe(false)
  })

  it('compareMode needs the compare query key and a viewing state', async () => {
    const harness = await createHarness({
      query: { resolvedSnapshotId: 'snap-4' },
      state: {
        viewSnapshot: snapshotDetail('snap-4', 4),
        viewSnapshotId: 'snap-4',
      },
    })
    expect(harness.historic.isViewing.value).toBe(true)
    expect(harness.historic.compareMode.value).toBe(false)

    harness.compareRequested.value = true
    expect(harness.historic.compareMode.value).toBe(true)

    const hidden = await createHarness({ query: { compareRequested: true } })
    expect(hidden.historic.compareMode.value).toBe(false)
  })

  it('versionMissing handles detail misses and version alias outcomes', async () => {
    const harness = await createHarness()
    const missing = harness.historic.versionMissing

    expect(missing.value).toBe(false)

    harness.versionDetailStatus.value = 'missing'
    expect(missing.value).toBe(true)

    harness.versionDetailStatus.value = 'idle'
    expect(missing.value).toBe(false)

    harness.snapshotParam.value = 'snap-4'
    expect(missing.value).toBe(false)

    harness.snapshotParam.value = null
    harness.versionParam.value = 'abc'
    harness.requestedVersion.value = -1
    expect(missing.value).toBe(true)

    harness.requestedVersion.value = 0
    expect(missing.value).toBe(true)

    harness.requestedVersion.value = null
    expect(missing.value).toBe(true)

    harness.requestedVersion.value = 3
    harness.versionLookupStatus.value = 'absent'
    expect(missing.value).toBe(true)

    harness.versionLookupStatus.value = 'found'
    expect(missing.value).toBe(false)
  })

  it('historicResolving is true only while a version request is genuinely in flight', async () => {
    const harness = await createHarness({
      query: {
        historicRequested: true,
        versionLookupStatus: 'loading',
      },
      state: { versionDetailStatus: 'loading' },
    })
    const resolving = harness.historic.historicResolving

    expect(resolving.value).toBe(true)

    harness.historicRequested.value = false
    expect(resolving.value).toBe(false)
    harness.historicRequested.value = true

    harness.resolvedSnapshotId.value = 'snap-4'
    harness.viewSnapshotId.value = 'snap-4'
    harness.viewSnapshot.value = snapshotDetail('snap-4', 4)
    expect(harness.historic.isViewing.value).toBe(true)
    expect(resolving.value).toBe(false)
    harness.viewSnapshotId.value = null

    harness.versionDetailStatus.value = 'missing'
    expect(resolving.value).toBe(false)
    harness.versionDetailStatus.value = 'loading'

    harness.versionLookupStatus.value = 'failed'
    expect(resolving.value).toBe(false)
    harness.versionLookupStatus.value = 'loading'

    harness.versionDetailStatus.value = 'failed'
    expect(resolving.value).toBe(false)
  })

  it('currentVersionSnapshot prefers the filtered version list and falls back to the catalog', async () => {
    const catalog = [
      snapshot('run-9', 9, 'run'),
      snapshot('snap-4', 4, 'edit'),
    ]
    const harness = await createHarness({ snapshots: catalog })
    expect(harness.historic.currentVersionSnapshot.value?.id).toBe('snap-4')

    harness.currentVersionSnapshots.value = [
      snapshot('run-8', 8, 'run'),
      snapshot('snap-7', 7, 'edit'),
    ]
    expect(harness.historic.currentVersionSnapshot.value?.id).toBe('snap-7')
    expect(harness.historic.versionChipSnapshot.value?.id).toBe('snap-7')

    harness.resolvedSnapshotId.value = 'snap-4'
    harness.viewSnapshotId.value = 'snap-4'
    const viewed = snapshotDetail('snap-4', 4)
    harness.viewSnapshot.value = viewed
    expect(harness.historic.versionChipSnapshot.value?.id).toBe('snap-4')
    expect(harness.historic.versionChipSnapshot.value).toEqual(viewed)
    expect(harness.historic.versionChipSnapshot.value?.id).not.toBe('snap-7')
  })

  it('viewedVersionDate and viewedVersionAuthor read the loaded snapshot with a fallback', async () => {
    const harness = await createHarness()

    expect(harness.historic.viewedVersionDate.value).toBe(formatDateShort(null))
    expect(harness.historic.viewedVersionAuthor.value).toBe(
      'views.PipelineEditorView.historic_unknown_author',
    )

    harness.viewSnapshot.value = snapshotDetail('snap-4', 4, { nodes: [], edges: [] }, {
      created_at: '2026-08-01T12:00:00Z',
      created_by: 'acct-0123456789abcdef',
    })
    expect(harness.historic.viewedVersionDate.value).toBe(formatDateShort('2026-08-01T12:00:00Z'))
    expect(harness.historic.viewedVersionDate.value).not.toBe(formatDateShort(null))
    expect(harness.historic.viewedVersionAuthor.value).toBe(shortId('acct-0123456789abcdef'))

    harness.viewSnapshot.value = snapshotDetail('snap-4', 4, { nodes: [], edges: [] }, {
      created_by: null,
    })
    expect(harness.historic.viewedVersionAuthor.value).toBe(
      'views.PipelineEditorView.historic_unknown_author',
    )
  })
})

describe('usePipelineEditorHistoricView snapshot detail load', () => {
  it('resetHistoricView with no snapshot clears the frozen state and asks the pane to close', async () => {
    const harness = await createHarness({
      state: {
        versionDetailStatus: 'ready',
        viewSnapshot: snapshotDetail('snap-4', 4),
        viewSnapshotId: 'snap-4',
        viewRawNodes: [secretEditorNode('frozen-node')],
        viewRawEdges: [editorEdge('frozen-edge')],
        viewFlowNodes: [canvasNode('frozen-node')],
        viewFlowEdges: [canvasEdge('frozen-edge')],
      },
    })

    harness.historic.resetHistoricView(null)

    expect(harness.versionDetailStatus.value).toBe('idle')
    expect(harness.viewSnapshot.value).toBeNull()
    expect(harness.viewSnapshotId.value).toBeNull()
    expect(harness.viewRawNodes.value).toEqual([])
    expect(harness.viewRawEdges.value).toEqual([])
    expect(harness.viewFlowNodes.value).toEqual([])
    expect(harness.viewFlowEdges.value).toEqual([])
    expect(harness.onPaneClick).toHaveBeenCalledTimes(1)
    expect(apiGetMock).not.toHaveBeenCalled()
  })

  it('resetHistoricView enters loading and loads the viewed snapshot detail', async () => {
    const graph = {
      nodes: [
        {
          id: 'node-1',
          node_type: 'agent',
          label: 'Node 1',
          position: { x: 10, y: 20 },
          env_vars: { TOKEN: 'secret-token' },
        },
      ],
      edges: [
        {
          id: 'edge-1',
          source_node_id: 'node-1',
          target_node_id: 'node-2',
          edge_type: 'normal',
          source_port: 'out',
          target_port: 'in',
        },
      ],
    }
    const detail = snapshotDetail('snap-4', 4, graph)
    apiGetMock.mockResolvedValue({ data: detail, error: undefined, response: { status: 200 } })
    const harness = await createHarness({ query: { resolvedSnapshotId: 'snap-4' } })

    harness.historic.resetHistoricView('snap-4')
    expect(harness.versionDetailStatus.value).toBe('loading')
    expect(harness.onPaneClick).toHaveBeenCalledTimes(1)
    await flushPromises()

    expect(apiGetMock).toHaveBeenCalledTimes(1)
    const call = apiGetMock.mock.calls[0] as [
      string,
      { params: { path: { pipeline_id: string; snapshot_id: string } } },
    ]
    expect(call[0]).toBe('/api/v1/pipelines/{pipeline_id}/snapshots/{snapshot_id}')
    expect(call[1].params.path).toEqual({ pipeline_id: PIPELINE_ID, snapshot_id: 'snap-4' })

    expect(harness.versionDetailStatus.value).toBe('ready')
    expect(harness.viewSnapshot.value).toEqual(detail)
    expect(harness.viewSnapshotId.value).toBe('snap-4')
    expect(harness.viewRawNodes.value.map((node) => node.id)).toEqual(['node-1'])
    expect(harness.viewRawEdges.value.map((edge) => edge.id)).toEqual(['edge-1'])
    expect(harness.viewFlowNodes.value.map((node) => node.id)).toEqual(['node-1'])
    expect(harness.viewFlowEdges.value.map((edge) => edge.id)).toEqual(['edge-1'])
  })

  it('records a 404 detail response as a graceful missing version', async () => {
    apiGetMock.mockResolvedValue({
      error: { detail: 'not found' },
      response: { status: 404 },
    })
    const harness = await createHarness({ query: { resolvedSnapshotId: 'snap-4' } })
    harness.historic.resetHistoricView('snap-4')
    await flushPromises()

    expect(harness.versionDetailStatus.value).toBe('missing')
    expect(harness.pageError.value).toBeNull()
  })

  it('records a non-404 detail error as failed and surfaces the page error', async () => {
    apiGetMock.mockResolvedValue({
      error: { detail: 'server exploded' },
      response: { status: 500 },
    })
    const harness = await createHarness({ query: { resolvedSnapshotId: 'snap-4' } })
    harness.historic.resetHistoricView('snap-4')
    await flushPromises()

    expect(harness.versionDetailStatus.value).toBe('failed')
    expect(harness.pageError.value).toContain('views.PipelineEditorView.version_load_failed')
    expect(harness.pageError.value).toContain('server exploded')
  })

  it('treats an error response without a status as a failed detail load', async () => {
    apiGetMock.mockResolvedValue({ error: { detail: 'network down' } })
    const harness = await createHarness({ query: { resolvedSnapshotId: 'snap-4' } })
    harness.historic.resetHistoricView('snap-4')
    await flushPromises()

    expect(harness.versionDetailStatus.value).toBe('failed')
    expect(harness.pageError.value).toContain('network down')
  })

  it('treats a missing detail body and a missing graph as a graceful miss', async () => {
    const harness = await createHarness({ query: { resolvedSnapshotId: 'snap-4' } })

    apiGetMock.mockResolvedValueOnce({ data: undefined, error: undefined })
    harness.historic.resetHistoricView('snap-4')
    await flushPromises()
    expect(harness.versionDetailStatus.value).toBe('missing')

    apiGetMock.mockResolvedValueOnce({
      data: snapshotDetail('snap-4', 4, null),
      error: undefined,
      response: { status: 200 },
    })
    harness.historic.resetHistoricView('snap-4')
    await flushPromises()
    expect(harness.versionDetailStatus.value).toBe('missing')
    expect(harness.viewSnapshot.value).toBeNull()
  })

  it('records a rejected detail request as failed and surfaces the page error', async () => {
    apiGetMock.mockRejectedValue(new Error('request timed out'))
    const harness = await createHarness({ query: { resolvedSnapshotId: 'snap-4' } })
    harness.historic.resetHistoricView('snap-4')
    await flushPromises()

    expect(harness.versionDetailStatus.value).toBe('failed')
    expect(harness.pageError.value).toContain('request timed out')
  })

  it('drops a detail response that arrives after the resolved snapshot changed', async () => {
    const gate = deferred<ApiResult>()
    apiGetMock.mockReturnValue(gate.promise)
    const harness = await createHarness({ query: { resolvedSnapshotId: 'snap-4' } })

    harness.historic.resetHistoricView('snap-4')
    harness.resolvedSnapshotId.value = 'snap-5'
    gate.resolve({ data: snapshotDetail('snap-4', 4), error: undefined, response: { status: 200 } })
    await flushPromises()

    expect(harness.versionDetailStatus.value).toBe('loading')
    expect(harness.viewSnapshot.value).toBeNull()
  })

  it('drops a detail rejection that arrives after the resolved snapshot changed', async () => {
    const gate = deferred<ApiResult>()
    apiGetMock.mockReturnValue(gate.promise)
    const harness = await createHarness({ query: { resolvedSnapshotId: 'snap-4' } })

    harness.historic.resetHistoricView('snap-4')
    harness.resolvedSnapshotId.value = 'snap-5'
    gate.reject(new Error('superseded request'))
    await flushPromises()

    expect(harness.versionDetailStatus.value).toBe('loading')
    expect(harness.pageError.value).toBeNull()
  })
})

describe('usePipelineEditorHistoricView navigation', () => {
  it('version navigation strips selection params and deep-links the target view', async () => {
    const harness = await createHarness({
      routeQuery: { snapshot: 'snap-1', version: '3', compare: 'snap-9', tab: 'graph' },
      query: { resolvedSnapshotId: 'snap-4', latestSnapshotId: 'snap-9' },
    })
    const path = harness.route.path

    harness.historic.viewLatest()
    expect(harness.pushSpy).toHaveBeenCalledWith({ path, query: { tab: 'graph' } })

    harness.pushSpy.mockClear()
    harness.historic.openCompare()
    expect(harness.onPaneClick).toHaveBeenCalledTimes(1)
    expect(harness.pushSpy).toHaveBeenCalledWith({
      path,
      query: { tab: 'graph', snapshot: 'snap-4', compare: 'snap-9' },
    })

    harness.pushSpy.mockClear()
    harness.historic.updateCompare({ base: 'snap-7', compare: 'snap-8' })
    expect(harness.pushSpy).toHaveBeenCalledWith({
      path,
      query: { tab: 'graph', snapshot: 'snap-7', compare: 'snap-8' },
    })

    harness.pushSpy.mockClear()
    harness.historic.exitCompare()
    expect(harness.pushSpy).toHaveBeenCalledWith({
      path,
      query: { tab: 'graph', snapshot: 'snap-4' },
    })

    harness.pushSpy.mockClear()
    harness.resolvedSnapshotId.value = null
    harness.historic.exitCompare()
    expect(harness.pushSpy).toHaveBeenCalledWith({ path, query: { tab: 'graph' } })
  })

  it('openCompare does nothing without a resolved base and defaults compare to empty', async () => {
    const empty = await createHarness({
      routeQuery: { tab: 'graph' },
      query: { resolvedSnapshotId: null, latestSnapshotId: 'snap-9' },
    })
    empty.historic.openCompare()
    expect(empty.pushSpy).not.toHaveBeenCalled()
    expect(empty.onPaneClick).not.toHaveBeenCalled()

    const missingLatest = await createHarness({
      routeQuery: { tab: 'graph' },
      query: { resolvedSnapshotId: 'snap-4', latestSnapshotId: null },
    })
    missingLatest.historic.openCompare()
    expect(missingLatest.pushSpy).toHaveBeenCalledWith({
      path: missingLatest.route.path,
      query: { tab: 'graph', snapshot: 'snap-4', compare: '' },
    })
  })

  it('updateCompare ignores an empty base', async () => {
    const harness = await createHarness({ routeQuery: { tab: 'graph' } })
    harness.historic.updateCompare({ base: '', compare: 'snap-8' })
    expect(harness.pushSpy).not.toHaveBeenCalled()
  })

  it('openVersionTimeline opens the timeline', async () => {
    const harness = await createHarness({ showVersionTimeline: false })
    harness.historic.openVersionTimeline()
    expect(harness.showVersionTimeline.value).toBe(true)
  })

  it('requestViewSnapshot clears the timeline and deep-links when the graph is clean', async () => {
    const harness = await createHarness({
      routeQuery: { snapshot: 'snap-1', tab: 'graph' },
      showVersionTimeline: true,
    })

    await harness.historic.requestViewSnapshot('snap-4')

    expect(harness.showVersionTimeline.value).toBe(false)
    expect(harness.pushSpy).toHaveBeenCalledWith({
      path: harness.route.path,
      query: { tab: 'graph', snapshot: 'snap-4' },
    })
  })
})

describe('usePipelineEditorHistoricView unsaved-changes guard', () => {
  it('isGraphDirty tracks the baseline fingerprint and ignores an unset baseline', async () => {
    const harness = await createHarness({
      rawNodes: [secretEditorNode('node-1')],
      rawEdges: [editorEdge('edge-1')],
    })
    const fingerprint = harness.historic.graphFingerprint()
    expect(fingerprint).toBe(JSON.stringify({
      nodes: harness.rawNodes.value,
      edges: harness.rawEdges.value,
    }))
    expect(harness.historic.isGraphDirty.value).toBe(false)

    harness.historic.graphBaseline.value = fingerprint
    expect(harness.historic.isGraphDirty.value).toBe(false)

    harness.rawNodes.value = [secretEditorNode('node-2')]
    expect(harness.historic.isGraphDirty.value).toBe(true)
    expect(harness.historic.graphFingerprint()).not.toBe(fingerprint)
  })

  it('requestViewSnapshot asks before discarding edits and honours a declined confirmation', async () => {
    const harness = await createHarness({
      routeQuery: { tab: 'graph' },
      rawNodes: [secretEditorNode('node-1')],
      showVersionTimeline: true,
    })
    harness.historic.graphBaseline.value = harness.historic.graphFingerprint()
    harness.rawNodes.value = [secretEditorNode('node-2')]

    const pending = harness.historic.requestViewSnapshot('snap-4')
    expect(harness.historic.unsavedConfirmVisible.value).toBe(true)
    expect(harness.pushSpy).not.toHaveBeenCalled()

    harness.historic.resolveUnsavedConfirm(false)
    await pending

    expect(harness.historic.unsavedConfirmVisible.value).toBe(false)
    expect(harness.pushSpy).not.toHaveBeenCalled()
    expect(harness.showVersionTimeline.value).toBe(true)
  })

  it('requestViewSnapshot proceeds after an accepted confirmation', async () => {
    const harness = await createHarness({
      routeQuery: { tab: 'graph' },
      rawNodes: [secretEditorNode('node-1')],
      showVersionTimeline: true,
    })
    harness.historic.graphBaseline.value = harness.historic.graphFingerprint()
    harness.rawNodes.value = [secretEditorNode('node-2')]

    const pending = harness.historic.requestViewSnapshot('snap-4')
    expect(harness.historic.unsavedConfirmVisible.value).toBe(true)
    harness.historic.resolveUnsavedConfirm(true)
    await pending

    expect(harness.showVersionTimeline.value).toBe(false)
    expect(harness.pushSpy).toHaveBeenCalledWith({
      path: harness.route.path,
      query: { tab: 'graph', snapshot: 'snap-4' },
    })
  })

  it('resolveUnsavedConfirm without a pending confirmation is a no-op', async () => {
    const harness = await createHarness()
    harness.historic.unsavedConfirmVisible.value = true
    harness.historic.resolveUnsavedConfirm(true)
    expect(harness.historic.unsavedConfirmVisible.value).toBe(false)
  })

  it('confirmLeaveUnsaved returns the chosen proceed value', async () => {
    const harness = await createHarness()
    const pending = harness.historic.confirmLeaveUnsaved()
    expect(harness.historic.unsavedConfirmVisible.value).toBe(true)
    harness.historic.resolveUnsavedConfirm(false)
    await expect(pending).resolves.toBe(false)
  })

  it('unmounting with a pending confirmation resolves it false', async () => {
    const harness = await createHarness()
    const pending = harness.historic.confirmLeaveUnsaved()
    expect(harness.historic.unsavedConfirmVisible.value).toBe(true)

    harness.unmount()

    await expect(pending).resolves.toBe(false)
  })
})
