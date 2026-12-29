// FAR-1626: per-pipeline lost-run policy control. Shows the stored policy and
// requeue limit, saves both via PATCH, rejects out-of-range limits locally and
// reverts on PATCH failure.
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

const POLICY_SELECT = '[data-testid="pipeline-editor-lost-run-policy"]'
const LIMIT_INPUT = '[data-testid="pipeline-editor-lost-run-requeue-limit"]'
const SAVE_ERROR = '[data-testid="pipeline-editor-save-error"]'

function defaultPipeline(): Record<string, unknown> {
  return {
    id: 'test-pipeline-id',
    name: 'Test Pipeline',
    lost_run_policy: 'fail',
    lost_run_requeue_limit: 1,
  }
}

async function mountEditor() {
  const wrapper = mountPipelineEditor({ tier: 'community', features: {} })
  await flushPromises()
  await nextTick()
  return wrapper
}

function lostRunPatchBodies(): unknown[] {
  return vi
    .mocked(api.PATCH)
    .mock.calls
    .filter((c) => c[0] === '/api/v1/pipelines/{pipeline_id}')
    .map((c) => (c[1] as { body?: Record<string, unknown> }).body)
    .filter((body) => body !== undefined && 'lost_run_policy' in body)
}

beforeEach(() => {
  vi.clearAllMocks()
  useApiFns.get.mockResolvedValue({ items: [] })
  useApiFns.post.mockResolvedValue({})
  state.pipeline = defaultPipeline()
  setPipelineEditorRoute()
})

describe('PipelineEditorView - per-pipeline lost-run policy', () => {
  it('shows the stored policy and requeue limit', async () => {
    state.pipeline.lost_run_policy = 'requeue'
    state.pipeline.lost_run_requeue_limit = 3
    const wrapper = await mountEditor()
    expect((wrapper.find(POLICY_SELECT).element as HTMLSelectElement).value).toBe('requeue')
    expect((wrapper.find(LIMIT_INPUT).element as HTMLInputElement).value).toBe('3')
    expect((wrapper.find(LIMIT_INPUT).element as HTMLInputElement).disabled).toBe(false)
    wrapper.unmount()
  })

  it('disables the requeue limit while the policy is fail', async () => {
    const wrapper = await mountEditor()
    expect((wrapper.find(POLICY_SELECT).element as HTMLSelectElement).value).toBe('fail')
    expect((wrapper.find(LIMIT_INPUT).element as HTMLInputElement).disabled).toBe(true)
    wrapper.unmount()
  })

  it('saves a policy change via PATCH', async () => {
    const wrapper = await mountEditor()
    await wrapper.find(POLICY_SELECT).setValue('requeue')
    await flushPromises()

    expect(lostRunPatchBodies()).toEqual([{ lost_run_policy: 'requeue', lost_run_requeue_limit: 1 }])
    wrapper.unmount()
  })

  it('saves a valid requeue limit via PATCH', async () => {
    state.pipeline.lost_run_policy = 'requeue'
    state.pipeline.lost_run_requeue_limit = 1
    const wrapper = await mountEditor()
    await wrapper.find(LIMIT_INPUT).setValue('5')
    await flushPromises()

    expect(lostRunPatchBodies()).toEqual([{ lost_run_policy: 'requeue', lost_run_requeue_limit: 5 }])
    wrapper.unmount()
  })

  it('refuses an out-of-range limit without calling the API', async () => {
    state.pipeline.lost_run_policy = 'requeue'
    state.pipeline.lost_run_requeue_limit = 2
    const wrapper = await mountEditor()
    await wrapper.find(LIMIT_INPUT).setValue('6')
    await flushPromises()

    expect(lostRunPatchBodies()).toHaveLength(0)
    expect(wrapper.find(SAVE_ERROR).text()).toContain('1 and 5')
    expect((wrapper.find(LIMIT_INPUT).element as HTMLInputElement).value).toBe('2')
    wrapper.unmount()
  })

  it('surfaces a PATCH failure and reverts to the stored policy', async () => {
    state.pipeline.lost_run_policy = 'requeue'
    state.pipeline.lost_run_requeue_limit = 2
    vi.mocked(api.PATCH).mockImplementationOnce(() => Promise.reject(new Error('lost_run_policy_rejected')))
    const wrapper = await mountEditor()
    await wrapper.find(POLICY_SELECT).setValue('fail')
    await flushPromises()

    expect(wrapper.find(SAVE_ERROR).text()).toContain('lost_run_policy_rejected')
    expect((wrapper.find(POLICY_SELECT).element as HTMLSelectElement).value).toBe('requeue')
    wrapper.unmount()
  })
})
