import { describe, it, expect, vi, beforeEach } from 'vitest'
import { flushPromises } from '@vue/test-utils'
import { nextTick, reactive } from 'vue'
import { useRoute, type RouteLocationNormalizedLoaded } from 'vue-router'

// FAR-1818 — editor-route wiring for the semantic-led version compare mode.
//
// The presentation itself is covered by
// components/PipelineSnapshotCompare.spec.ts; this suite pins the ROUTE seam:
// `?snapshot=<base>&compare=<other>` selects compare mode, `compare` defaults
// to the latest version, the banner entry point deep-links old-vs-latest, the
// pair pickers keep the route query authoritative, and leaving compare keeps
// the historic base version.

import type { ApiCall } from './helpers/pipelineEditorViewApi'

const apiGetMock = vi.hoisted(() => vi.fn<ApiCall>())
const apiPostMock = vi.hoisted(() => vi.fn<ApiCall>())
const apiPatchMock = vi.hoisted(() => vi.fn<ApiCall>())

vi.mock('../lib/api/client', async () =>
  (await import('./helpers/pipelineEditorViewApi')).apiClientMock({
    GET: apiGetMock,
    POST: apiPostMock,
    PATCH: apiPatchMock,
  }),
)

vi.mock('../composables/useApi', async () =>
  (await import('./helpers/pipelineEditorViewApi')).useApiMock(),
)

import { useApiFns } from './helpers/pipelineEditorViewApi'
import { mountPipelineEditor, pipelineEditorRouter as router } from './helpers/pipelineEditorViewHarness'
import type { components } from '../lib/api/schema'
import type { SnapshotRecord } from '../views/pipelineEditorTypes'

type SnapshotDetail = components['schemas']['SnapshotDetailResponse']

/** A graph fixture the editor loads (live graph or frozen snapshot graph). */
type GraphFixture = {
  nodes: Array<{
    id: string
    node_type: 'agent'
    label: string
    position: { x: number; y: number }
  }>
  edges: never[]
}

const LIVE_GRAPH: GraphFixture = {
  nodes: [{ id: 'node-live', node_type: 'agent', label: 'Live Node', position: { x: 0, y: 0 } }],
  edges: [],
}
const FROZEN_GRAPH: GraphFixture = {
  nodes: [{ id: 'node-frozen', node_type: 'agent', label: 'Frozen Node', position: { x: 40, y: 40 } }],
  edges: [],
}

const SNAPSHOT_LIST: SnapshotRecord[] = [
  { id: 'snap-9', pipeline_id: 'test-pipeline-id', snapshot_version: 9, tag: null, notes: null, created_at: '2026-08-02T12:00:00Z', created_by: 'acct-0123456789abcdef', version_kind: 'edit', created_kind: 'edit', draft: false, channel: 'none' },
  { id: 'snap-4', pipeline_id: 'test-pipeline-id', snapshot_version: 4, tag: 'release-b', notes: 'fourth version', created_at: '2026-08-01T12:00:00Z', created_by: 'acct-fedcba9876543210', version_kind: 'edit', created_kind: 'rollback', draft: false, channel: 'none' },
]
const SNAPSHOT_DETAIL: SnapshotDetail = { ...SNAPSHOT_LIST[1], graph_json: FROZEN_GRAPH }

// The global setup mocks `useRoute` to return a plain object whose query reads
// are not reactive. Point the mocked route at a reactive one, as
// PipelineEditorHistoricVersion.spec.ts does, so replacing the query
// re-evaluates the mode computeds like real navigation does.
const sharedRoute = reactive<RouteLocationNormalizedLoaded>({
  name: undefined,
  path: '',
  fullPath: '',
  params: {},
  query: {},
  hash: '',
  matched: [],
  meta: {},
  redirectedFrom: undefined,
})

function seedRoute(query: Record<string, string>) {
  vi.mocked(useRoute).mockReturnValue(sharedRoute)
  sharedRoute.params = { id: 'test-pipeline-id' }
  sharedRoute.path = '/pipelines/test-pipeline-id/editor'
  sharedRoute.query = { ...query }
}

/**
 * The setup bindings this suite drives on the mounted view.
 *
 * PipelineEditorView is a `<script setup>` component, so `wrapper.vm` at
 * runtime is the whole setup proxy while its generated instance type carries
 * only the `defineExpose` helpers. The bindings the compare specs touch are
 * declared here and `editorVm` confirms the instance carries them before
 * handing it back typed.
 */
interface CompareEditorVm {
  isViewing: boolean
  compareMode: boolean
  updateCompare: (payload: { base: string; compare: string }) => void
  exitCompare: () => void
  historicShareLink: () => string
  openCompare: () => void
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null
}

function isCompareEditorVm(value: unknown): value is CompareEditorVm {
  if (!isRecord(value)) return false
  return (
    typeof value.isViewing === 'boolean' &&
    typeof value.compareMode === 'boolean' &&
    typeof value.updateCompare === 'function' &&
    typeof value.exitCompare === 'function' &&
    typeof value.historicShareLink === 'function' &&
    typeof value.openCompare === 'function'
  )
}

function editorVm(wrapper: { vm: unknown }): CompareEditorVm {
  const vm = wrapper.vm
  if (!isCompareEditorVm(vm)) {
    throw new Error('mounted instance does not expose the PipelineEditorView compare bindings')
  }
  return vm
}

function seedApi() {
  apiGetMock.mockImplementation((url: string) => {
    if (url.includes('/snapshots/{snapshot_id}')) {
      return Promise.resolve({ data: { ...structuredClone(SNAPSHOT_DETAIL), graph_json: structuredClone(FROZEN_GRAPH) }, error: undefined, response: { status: 200 } })
    }
    if (url.endsWith('/snapshots')) {
      return Promise.resolve({ data: { items: structuredClone(SNAPSHOT_LIST) }, error: undefined })
    }
    if (url.includes('/pipelines/{pipeline_id}/graph')) {
      return Promise.resolve({ data: structuredClone(LIVE_GRAPH), error: undefined })
    }
    if (url.includes('/pipelines/{pipeline_id}')) {
      return Promise.resolve({ data: { id: 'test-pipeline-id', name: 'Test Pipeline' }, error: undefined })
    }
    return Promise.resolve({ data: { items: [] }, error: undefined })
  })
  apiPostMock.mockResolvedValue({ data: {}, error: undefined })
  apiPatchMock.mockResolvedValue({ data: {}, error: undefined })
}

// Stub the compare presentation so this suite is about the route seam, not the
// component's own rendering. The props drive what it would have loaded.
const CompareStub = {
  name: 'PipelineSnapshotCompare',
  props: ['pipelineId', 'baseSnapshotId', 'compareSnapshotId', 'snapshots', 'latestSnapshotId'],
  emits: ['change', 'close'],
  template: `<div data-testid="pipeline-compare-stub" :data-base="baseSnapshotId" :data-compare="compareSnapshotId === null ? 'null' : compareSnapshotId" :data-latest="latestSnapshotId === null ? 'null' : latestSnapshotId"></div>`,
}

async function mountEditor(query: Record<string, string> = {}, overrideGet?: ApiCall) {
  seedRoute(query)
  seedApi()
  if (overrideGet) apiGetMock.mockImplementation(overrideGet)
  const wrapper = mountPipelineEditor({
    stubs: { PipelineSnapshotCompare: CompareStub },
  })
  await flushPromises()
  await nextTick()
  return wrapper
}

describe('PipelineEditorView — version compare mode (FAR-1818)', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    useApiFns.get.mockResolvedValue([])
    useApiFns.post.mockResolvedValue({})
  })

  it('stays in the plain historic view without a compare key', async () => {
    const wrapper = await mountEditor({ snapshot: 'snap-4' })
    const vm = editorVm(wrapper)

    expect(vm.isViewing).toBe(true)
    expect(vm.compareMode).toBe(false)
    expect(wrapper.find('[data-testid="pipeline-compare-stub"]').exists()).toBe(false)
    // The banner carries the one-click compare entry point.
    expect(wrapper.find('[data-testid="pipeline-editor-historic-compare"]').exists()).toBe(true)
    wrapper.unmount()
  })

  it('enters compare mode from the deep link and passes the resolved base + compare ids', async () => {
    const wrapper = await mountEditor({ snapshot: 'snap-4', compare: 'snap-9' })
    const vm = editorVm(wrapper)

    expect(vm.compareMode).toBe(true)
    const stub = wrapper.find('[data-testid="pipeline-compare-stub"]')
    expect(stub.exists()).toBe(true)
    expect(stub.attributes('data-base')).toBe('snap-4')
    expect(stub.attributes('data-compare')).toBe('snap-9')
    expect(stub.attributes('data-latest')).toBe('snap-9')
    // Compare is read-only: the historic write-affordance guard still holds.
    expect(wrapper.find('[data-testid="pipeline-editor-save"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="pipeline-editor-run"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('hides the one-click compare entry point while the latest version is viewed', async () => {
    // snap-9 is the latest; comparing it against itself has no meaning, so the
    // banner must not offer the dead-end "Compare with latest" action.
    const wrapper = await mountEditor({ snapshot: 'snap-9' })
    const vm = editorVm(wrapper)

    expect(vm.isViewing).toBe(true)
    expect(wrapper.find('[data-testid="pipeline-editor-historic-compare"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('treats an empty compare id as "compare against latest"', async () => {
    const wrapper = await mountEditor({ snapshot: 'snap-4', compare: '' })
    const vm = editorVm(wrapper)

    expect(vm.compareMode).toBe(true)
    // The null reaches the component, which resolves the latest itself.
    expect(wrapper.find('[data-testid="pipeline-compare-stub"]').attributes('data-compare')).toBe('null')
    expect(wrapper.find('[data-testid="pipeline-compare-stub"]').attributes('data-latest')).toBe('snap-9')
    wrapper.unmount()
  })

  it('opens old-vs-latest from the banner entry point', async () => {
    const wrapper = await mountEditor({ snapshot: 'snap-4' })
    await wrapper.find('[data-testid="pipeline-editor-historic-compare"]').trigger('click')
    expect(router.push).toHaveBeenCalledWith({
      path: '/pipelines/test-pipeline-id/editor',
      query: { snapshot: 'snap-4', compare: 'snap-9' },
    })
    wrapper.unmount()
  })

  it('updates the deep link when the pair pickers change', async () => {
    const wrapper = await mountEditor({ snapshot: 'snap-4', compare: 'snap-9' })
    const vm = editorVm(wrapper)

    vm.updateCompare({ base: 'snap-9', compare: 'snap-4' })
    expect(router.push).toHaveBeenCalledWith({
      path: '/pipelines/test-pipeline-id/editor',
      query: { snapshot: 'snap-9', compare: 'snap-4' },
    })
    wrapper.unmount()
  })

  it('leaves compare mode but keeps the historic base version', async () => {
    const wrapper = await mountEditor({ snapshot: 'snap-4', compare: 'snap-9' })
    const vm = editorVm(wrapper)

    vm.exitCompare()
    expect(router.push).toHaveBeenCalledWith({
      path: '/pipelines/test-pipeline-id/editor',
      query: { snapshot: 'snap-4' },
    })
    wrapper.unmount()
  })

  it('copies a share link carrying the compare id while comparing', async () => {
    const wrapper = await mountEditor({ snapshot: 'snap-4', compare: 'snap-9' })
    const vm = editorVm(wrapper)
    const link = vm.historicShareLink()
    expect(link).toContain('snapshot=snap-4')
    expect(link).toContain('compare=snap-9')
    expect(link).toContain('snapshot=snap-4')
    expect(link).toContain('compare=snap-9')
    wrapper.unmount()
  })

  it('does not navigate when the compare entry point has no resolved base', async () => {
    const wrapper = await mountEditor({})
    const vm = editorVm(wrapper)

    vm.openCompare()
    expect(router.push).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('opens compare against an empty latest id when the catalog is empty', async () => {
    const wrapper = await mountEditor({ snapshot: 'snap-4' }, (url: string) => {
      if (url.endsWith('/snapshots')) return Promise.resolve({ data: { items: [] }, error: undefined })
      if (url.includes('/snapshots/{snapshot_id}')) {
        return Promise.resolve({ data: { ...structuredClone(SNAPSHOT_DETAIL), graph_json: structuredClone(FROZEN_GRAPH) }, error: undefined })
      }
      if (url.includes('/pipelines/{pipeline_id}/graph')) {
        return Promise.resolve({ data: structuredClone(LIVE_GRAPH), error: undefined })
      }
      return Promise.resolve({ data: { id: 'test-pipeline-id', name: 'Test Pipeline' }, error: undefined })
    })
    await flushPromises()
    await wrapper.find('[data-testid="pipeline-editor-historic-compare"]').trigger('click')
    expect(router.push).toHaveBeenCalledWith({
      path: '/pipelines/test-pipeline-id/editor',
      query: { snapshot: 'snap-4', compare: '' },
    })
    wrapper.unmount()
  })

  it('ignores a pair-picker change with no base id', async () => {
    const wrapper = await mountEditor({ snapshot: 'snap-4', compare: 'snap-9' })
    const vm = editorVm(wrapper)

    vm.updateCompare({ base: '', compare: 'snap-9' })
    expect(router.push).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('leaves compare without a snapshot param when no base is resolved', async () => {
    const wrapper = await mountEditor({})
    const vm = editorVm(wrapper)

    vm.exitCompare()
    expect(router.push).toHaveBeenCalledWith({
      path: '/pipelines/test-pipeline-id/editor',
      query: {},
    })
    wrapper.unmount()
  })

  it('share link resolves an empty compare id to the latest version', async () => {
    const wrapper = await mountEditor({ snapshot: 'snap-4', compare: '' })
    const vm = editorVm(wrapper)

    const link = vm.historicShareLink()
    expect(link).toContain('snapshot=snap-4')
    expect(link).toContain('compare=snap-9')
    expect(link).toContain('snapshot=snap-4')
    expect(link).toContain('compare=snap-9')
    wrapper.unmount()
  })

  it('share link keeps an empty compare id when no version is known', async () => {
    const wrapper = await mountEditor({ snapshot: 'snap-4', compare: '' }, (url: string) => {
      if (url.endsWith('/snapshots')) return Promise.resolve({ data: { items: [] }, error: undefined })
      if (url.includes('/snapshots/{snapshot_id}')) {
        return Promise.resolve({ data: { ...structuredClone(SNAPSHOT_DETAIL), graph_json: structuredClone(FROZEN_GRAPH) }, error: undefined })
      }
      if (url.includes('/pipelines/{pipeline_id}/graph')) {
        return Promise.resolve({ data: structuredClone(LIVE_GRAPH), error: undefined })
      }
      return Promise.resolve({ data: { id: 'test-pipeline-id', name: 'Test Pipeline' }, error: undefined })
    })
    await flushPromises()
    const vm = editorVm(wrapper)

    expect(vm.compareMode).toBe(true)
    const link = vm.historicShareLink()
    expect(link).toContain('snapshot=snap-4')
    expect(link).toContain('compare=')
    wrapper.unmount()
  })

  it('share link omits every version param when nothing is resolved', async () => {
    const wrapper = await mountEditor({})
    const vm = editorVm(wrapper)

    const link = vm.historicShareLink()
    expect(link).not.toContain('snapshot=')
    expect(link).not.toContain('compare=')
    wrapper.unmount()
  })
})
