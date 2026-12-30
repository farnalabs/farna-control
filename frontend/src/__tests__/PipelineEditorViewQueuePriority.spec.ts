// FAR-3739: per-pipeline capacity-queue priority. Structurally the sibling of
// PipelineEditorViewQueueTimeout.spec.ts - the control shows the stored number
// with its derived band name, PATCHes a valid integer 0..9, rejects
// out-of-range/non-integer input without calling the API, and reverts to the
// stored value when the write fails.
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
import { useApiFns } from './helpers/pipelineEditorViewApi'
import { mountPipelineEditor, setPipelineEditorRoute } from './helpers/pipelineEditorViewHarness'

const PRIORITY_INPUT = '[data-testid="pipeline-editor-queue-priority"]'
const PRIORITY_BAND = '[data-testid="pipeline-editor-queue-priority-band"]'
const SAVE_ERROR = '[data-testid="pipeline-editor-queue-priority-error"]'

function defaultPipeline(): Record<string, unknown> {
  return {
    id: 'test-pipeline-id',
    name: 'Test Pipeline',
    queue_priority: 5,
  }
}

async function mountEditor() {
  const wrapper = mountPipelineEditor({ tier: 'community', features: {} })
  await flushPromises()
  await nextTick()
  return wrapper
}

function priorityPatchBodies(): unknown[] {
  return vi
    .mocked(api.PATCH)
    .mock.calls
    .filter((c) => c[0] === '/api/v1/pipelines/{pipeline_id}')
    .map((c) => (c[1] as { body?: Record<string, unknown> }).body)
    .filter((body) => body !== undefined && 'queue_priority' in body)
}

beforeEach(() => {
  vi.clearAllMocks()
  useApiFns.get.mockResolvedValue({ items: [] })
  useApiFns.post.mockResolvedValue({})
  state.pipeline = defaultPipeline()
  setPipelineEditorRoute()
})

describe('PipelineEditorView - per-pipeline queue priority', () => {
  it('shows the stored priority and its rendered band name', async () => {
    state.pipeline.queue_priority = 0
    const urgent = await mountEditor()
    expect((urgent.find(PRIORITY_INPUT).element as HTMLInputElement).value).toBe('0')
    expect(urgent.find(PRIORITY_BAND).text()).toBe('Urgent')
    urgent.unmount()

    state.pipeline.queue_priority = 5
    const normal = await mountEditor()
    expect((normal.find(PRIORITY_INPUT).element as HTMLInputElement).value).toBe('5')
    expect(normal.find(PRIORITY_BAND).text()).toBe('Normal')
    normal.unmount()

    state.pipeline.queue_priority = 9
    const background = await mountEditor()
    expect(background.find(PRIORITY_BAND).text()).toBe('Background')
    background.unmount()
  })

  it('saves a valid priority via PATCH and updates the band name', async () => {
    const wrapper = await mountEditor()
    await wrapper.find(PRIORITY_INPUT).setValue('2')
    await flushPromises()

    expect(priorityPatchBodies()).toEqual([{ queue_priority: 2 }])
    expect(wrapper.find(PRIORITY_BAND).text()).toBe('High')
    wrapper.unmount()
  })

  it('refuses out-of-range and non-integer priorities without calling the API', async () => {
    state.pipeline.queue_priority = 3
    const wrapper = await mountEditor()
    for (const bad of ['10', '-1', '1.5', '']) {
      await wrapper.find(PRIORITY_INPUT).setValue(bad)
      await flushPromises()
      expect(priorityPatchBodies()).toHaveLength(0)
      expect(wrapper.find(SAVE_ERROR).text()).toContain('0 and 9')
      expect((wrapper.find(PRIORITY_INPUT).element as HTMLInputElement).value).toBe('3')
    }
    wrapper.unmount()
  })

  it('surfaces a PATCH failure and reverts the field to the stored value', async () => {
    state.pipeline.queue_priority = 5
    vi.mocked(api.PATCH).mockImplementationOnce(() => Promise.reject(new Error('queue_priority_rejected')))
    const wrapper = await mountEditor()
    await wrapper.find(PRIORITY_INPUT).setValue('1')
    await flushPromises()

    expect(wrapper.find(SAVE_ERROR).text()).toContain('queue_priority_rejected')
    expect((wrapper.find(PRIORITY_INPUT).element as HTMLInputElement).value).toBe('5')
    expect(wrapper.find(PRIORITY_BAND).text()).toBe('Normal')
    wrapper.unmount()
  })
})
