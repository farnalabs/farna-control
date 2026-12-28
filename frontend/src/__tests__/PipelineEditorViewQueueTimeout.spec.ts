// FAR-1883: per-pipeline capacity-queue timeout override. Structurally the
// sibling of PipelineEditorViewHitlReviewWindow.spec.ts - the control has the
// same three branches (clear -> explicit null; out-of-range/non-integer ->
// reject without calling the API; PATCH failure -> revert to the stored value),
// so it gets the same spec shape covering all three.
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { flushPromises } from '@vue/test-utils'
import { nextTick } from 'vue'

const state = vi.hoisted(() => ({
  pipeline: {} as Record<string, unknown>,
}))

vi.mock('../composables/useApi', async () =>
  (await import('./helpers/pipelineEditorViewApi')).useApiMock(),
)

vi.mock('../composables/useCurrentUser', async () =>
  (await import('./helpers/pipelineEditorViewApi')).useCurrentUserMock(),
)

vi.mock('../lib/api/client', async () =>
  (await import('./helpers/pipelineEditorViewApi')).apiClientMock({
    pipeline: () => ({ data: { ...state.pipeline }, error: undefined }),
  }),
)

import { api } from '../lib/api/client'
import { isPlainRecord, type PipelineRecord } from '../views/pipelineEditorTypes'
import { useApiFns } from './helpers/pipelineEditorViewApi'
import { mountPipelineEditor, setPipelineEditorRoute } from './helpers/pipelineEditorViewHarness'

const TIMEOUT_INPUT = '[data-testid="pipeline-editor-queue-timeout"]'
const SAVE_ERROR = '[data-testid="pipeline-editor-save-error"]'

interface QueueTimeoutSetup {
  queueTimeoutInput: string | number | null
  pipeline: PipelineRecord | null | undefined
  updateQueueTimeout: () => Promise<void>
}

function isQueueTimeoutSetup(value: unknown): value is QueueTimeoutSetup {
  return (
    isPlainRecord(value) &&
    'queueTimeoutInput' in value &&
    'pipeline' in value &&
    typeof value.updateQueueTimeout === 'function'
  )
}

function queueTimeoutSetup(wrapper: ReturnType<typeof mountPipelineEditor>): QueueTimeoutSetup {
  const instance: unknown = wrapper.vm
  if (!isQueueTimeoutSetup(instance)) {
    throw new Error('PipelineEditorView does not expose the queue-timeout setup bindings')
  }
  return instance
}

function defaultPipeline(): Record<string, unknown> {
  return {
    id: 'test-pipeline-id',
    name: 'Test Pipeline',
    queue_timeout_seconds: null,
  }
}

async function mountEditor() {
  const wrapper = mountPipelineEditor({ tier: 'community', features: {} })
  await flushPromises()
  await nextTick()
  return wrapper
}

function timeoutPatchBodies(): unknown[] {
  return vi
    .mocked(api.PATCH)
    .mock.calls
    .filter((c) => c[0] === '/api/v1/pipelines/{pipeline_id}')
    .map((c) => (c[1] as { body?: Record<string, unknown> }).body)
    .filter((body) => body !== undefined && 'queue_timeout_seconds' in body)
}

beforeEach(() => {
  vi.clearAllMocks()
  useApiFns.get.mockResolvedValue({ items: [] })
  useApiFns.post.mockResolvedValue({})
  state.pipeline = defaultPipeline()
  setPipelineEditorRoute()
})

describe('PipelineEditorView - per-pipeline queue timeout override', () => {
  it('shows the stored override, or an empty (never) field when unset', async () => {
    state.pipeline.queue_timeout_seconds = 3600
    const set = await mountEditor()
    expect((set.find(TIMEOUT_INPUT).element as HTMLInputElement).value).toBe('3600')
    set.unmount()

    state.pipeline.queue_timeout_seconds = null
    const unset = await mountEditor()
    expect((unset.find(TIMEOUT_INPUT).element as HTMLInputElement).value).toBe('')
    unset.unmount()
  })

  it('saves a valid override via PATCH', async () => {
    const wrapper = await mountEditor()
    await wrapper.find(TIMEOUT_INPUT).setValue('3600')
    await flushPromises()

    expect(timeoutPatchBodies()).toEqual([{ queue_timeout_seconds: 3600 }])
    wrapper.unmount()
  })

  it('sends an explicit null to clear the override and queue indefinitely', async () => {
    state.pipeline.queue_timeout_seconds = 3600
    const wrapper = await mountEditor()
    await wrapper.find(TIMEOUT_INPUT).setValue('')
    await flushPromises()

    expect(timeoutPatchBodies()).toEqual([{ queue_timeout_seconds: null }])
    wrapper.unmount()
  })

  it('refuses a value below the 1 second floor without calling the API', async () => {
    state.pipeline.queue_timeout_seconds = 3600
    const wrapper = await mountEditor()
    await wrapper.find(TIMEOUT_INPUT).setValue('0')
    await flushPromises()

    expect(timeoutPatchBodies()).toHaveLength(0)
    expect(wrapper.find(SAVE_ERROR).text()).toContain('1 and 604800')
    expect((wrapper.find(TIMEOUT_INPUT).element as HTMLInputElement).value).toBe('3600')
    wrapper.unmount()
  })

  it('refuses a value above the 604800 second ceiling without calling the API', async () => {
    const wrapper = await mountEditor()
    await wrapper.find(TIMEOUT_INPUT).setValue('604801')
    await flushPromises()

    expect(timeoutPatchBodies()).toHaveLength(0)
    expect(wrapper.find(SAVE_ERROR).text()).toContain('1 and 604800')
    expect((wrapper.find(TIMEOUT_INPUT).element as HTMLInputElement).value).toBe('')
    wrapper.unmount()
  })

  it('refuses a non-integer second count without calling the API', async () => {
    const wrapper = await mountEditor()
    await wrapper.find(TIMEOUT_INPUT).setValue('600.5')
    await flushPromises()

    expect(timeoutPatchBodies()).toHaveLength(0)
    expect(wrapper.find(SAVE_ERROR).text()).toContain('1 and 604800')
    wrapper.unmount()
  })

  it('surfaces a PATCH failure and reverts the field to the stored value', async () => {
    state.pipeline.queue_timeout_seconds = 3600
    vi.mocked(api.PATCH).mockImplementationOnce(() => Promise.reject(new Error('queue_timeout_rejected')))
    const wrapper = await mountEditor()
    await wrapper.find(TIMEOUT_INPUT).setValue('900')
    await flushPromises()

    expect(wrapper.find(SAVE_ERROR).text()).toContain('queue_timeout_rejected')
    expect((wrapper.find(TIMEOUT_INPUT).element as HTMLInputElement).value).toBe('3600')
    wrapper.unmount()
  })

  it('clears a nullish input and still saves when no pipeline is loaded', async () => {
    const wrapper = await mountEditor()
    const vm = queueTimeoutSetup(wrapper)

    // A nullish input resolves through the ''-fallback to an explicit clear.
    vm.queueTimeoutInput = null
    await vm.updateQueueTimeout()
    await flushPromises()
    expect(timeoutPatchBodies()).toContainEqual({ queue_timeout_seconds: null })

    // With no pipeline object loaded the stored-value write is skipped, not
    // crashed; the PATCH still lands.
    vm.pipeline = null
    vm.queueTimeoutInput = '3600'
    await vm.updateQueueTimeout()
    await flushPromises()
    expect(timeoutPatchBodies()).toContainEqual({ queue_timeout_seconds: 3600 })
    wrapper.unmount()
  })
})
