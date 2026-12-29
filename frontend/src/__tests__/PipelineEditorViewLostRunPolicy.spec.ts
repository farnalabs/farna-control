// FAR-1626: per-pipeline lost-run policy control. Shows the stored policy and
// requeue limit, saves both via PATCH, rejects out-of-range limits locally and
// reverts on PATCH failure.
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { flushPromises } from '@vue/test-utils'
import { nextTick } from 'vue'

const state = vi.hoisted(() => ({
  pipeline: {} as Record<string, unknown>,
  orgRole: 'admin' as string | null,
}))

vi.mock('../composables/useApi', async () =>
  (await import('./helpers/pipelineEditorViewApi')).useApiMock(),
)

vi.mock('../composables/useCurrentUser', async () =>
  (await import('./helpers/pipelineEditorViewApi')).useCurrentUserMock({ orgRole: () => state.orgRole }),
)

vi.mock('../lib/api/client', async () =>
  (await import('./helpers/pipelineEditorViewApi')).apiClientMock({
    pipeline: () => ({ data: { ...state.pipeline }, error: undefined }),
  }),
)

import PipelineLostRunPolicyControl from '../components/pipeline/PipelineLostRunPolicyControl.vue'
import { api } from '../lib/api/client'
import { useApiFns } from './helpers/pipelineEditorViewApi'
import { mountPipelineEditor, setPipelineEditorRoute } from './helpers/pipelineEditorViewHarness'

const LIMIT_INPUT = '[data-testid="pipeline-editor-lost-run-requeue-limit"]'
const SAVE_BUTTON = '[data-testid="pipeline-editor-lost-run-save"]'
const CANCEL_BUTTON = '[data-testid="pipeline-editor-lost-run-cancel"]'
const WARNING = '[data-testid="pipeline-editor-lost-run-warning"]'
const ACK_CHECKBOX = '[data-testid="pipeline-editor-lost-run-ack"]'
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

function policySelect(wrapper: Awaited<ReturnType<typeof mountEditor>>) {
  const found = wrapper
    .findAllComponents({ name: 'Select' })
    .find((component) => component.props('inputId') === 'pipeline-lost-run-policy')
  expect(found, 'expected the lost-run policy AppSelect').toBeDefined()
  return found!
}

async function choosePolicy(wrapper: Awaited<ReturnType<typeof mountEditor>>, value: string): Promise<void> {
  policySelect(wrapper).vm.$emit('update:modelValue', value)
  await flushPromises()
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
  state.orgRole = 'admin'
  setPipelineEditorRoute()
})

describe('PipelineEditorView - per-pipeline lost-run policy', () => {
  it('shows the stored policy and requeue limit', async () => {
    state.pipeline.lost_run_policy = 'requeue'
    state.pipeline.lost_run_requeue_limit = 3
    const wrapper = await mountEditor()
    expect(policySelect(wrapper).props('modelValue')).toBe('requeue')
    expect((wrapper.find(LIMIT_INPUT).element as HTMLInputElement).value).toBe('3')
    expect((wrapper.find(LIMIT_INPUT).element as HTMLInputElement).disabled).toBe(false)
    wrapper.unmount()
  })

  it('disables the requeue limit while the policy is fail', async () => {
    const wrapper = await mountEditor()
    expect(policySelect(wrapper).props('modelValue')).toBe('fail')
    expect((wrapper.find(LIMIT_INPUT).element as HTMLInputElement).disabled).toBe(true)
    expect(wrapper.find(WARNING).exists()).toBe(false)
    wrapper.unmount()
  })

  it('shows a visible warning and requires acknowledgement before saving requeue', async () => {
    const wrapper = await mountEditor()
    await choosePolicy(wrapper, 'requeue')
    await flushPromises()

    expect(lostRunPatchBodies()).toHaveLength(0)
    expect(wrapper.find(WARNING).exists()).toBe(true)
    expect(wrapper.find(WARNING).text()).toContain('Only enable it when this pipeline is safe to run more than once')
    expect((wrapper.find(SAVE_BUTTON).element as HTMLButtonElement).disabled).toBe(true)
    wrapper.findComponent(PipelineLostRunPolicyControl).vm.$emit('save')
    await flushPromises()
    expect(lostRunPatchBodies()).toHaveLength(0)
    await wrapper.find(ACK_CHECKBOX).setValue(true)
    expect((wrapper.find(SAVE_BUTTON).element as HTMLButtonElement).disabled).toBe(false)
    await wrapper.find(SAVE_BUTTON).trigger('click')
    await flushPromises()

    expect(lostRunPatchBodies()).toEqual([{ lost_run_policy: 'requeue', lost_run_requeue_limit: 1 }])
    wrapper.unmount()
  })

  it('shows the warning for a stored requeue policy and saves a valid limit after acknowledgement', async () => {
    state.pipeline.lost_run_policy = 'requeue'
    state.pipeline.lost_run_requeue_limit = 1
    const wrapper = await mountEditor()
    expect(wrapper.find(WARNING).exists()).toBe(true)
    await wrapper.find(LIMIT_INPUT).setValue('5')
    await wrapper.find(ACK_CHECKBOX).setValue(true)
    await wrapper.find(SAVE_BUTTON).trigger('click')
    await flushPromises()

    expect(lostRunPatchBodies()).toEqual([{ lost_run_policy: 'requeue', lost_run_requeue_limit: 5 }])
    wrapper.unmount()
  })

  it('cancels an unacknowledged requeue selection and restores the stored policy', async () => {
    const wrapper = await mountEditor()
    await choosePolicy(wrapper, 'requeue')
    await flushPromises()
    expect(wrapper.find(WARNING).exists()).toBe(true)
    await wrapper.find(CANCEL_BUTTON).trigger('click')
    await flushPromises()

    expect(policySelect(wrapper).props('modelValue')).toBe('fail')
    expect(wrapper.find(WARNING).exists()).toBe(false)
    expect(lostRunPatchBodies()).toHaveLength(0)
    wrapper.unmount()
  })

  it('refuses an out-of-range limit without calling the API', async () => {
    state.pipeline.lost_run_policy = 'requeue'
    state.pipeline.lost_run_requeue_limit = 2
    const wrapper = await mountEditor()
    await wrapper.find(LIMIT_INPUT).setValue('6')
    await wrapper.find(ACK_CHECKBOX).setValue(true)
    await wrapper.find(SAVE_BUTTON).trigger('click')
    await flushPromises()

    expect(lostRunPatchBodies()).toHaveLength(0)
    expect(wrapper.find(SAVE_ERROR).text()).toContain('1 and 5')
    expect((wrapper.find(LIMIT_INPUT).element as HTMLInputElement).value).toBe('2')
    wrapper.unmount()
  })

  it('ignores a save emitted while the viewer cannot update the pipeline', async () => {
    state.orgRole = 'viewer'
    const wrapper = await mountEditor()
    wrapper.findComponent(PipelineLostRunPolicyControl).vm.$emit('save')
    await flushPromises()

    expect(lostRunPatchBodies()).toHaveLength(0)
    wrapper.unmount()
  })

  it('surfaces a PATCH failure and reverts to the stored policy', async () => {
    state.pipeline.lost_run_policy = 'requeue'
    state.pipeline.lost_run_requeue_limit = 2
    vi.mocked(api.PATCH).mockImplementationOnce(() => Promise.reject(new Error('lost_run_policy_rejected')))
    const wrapper = await mountEditor()
    await choosePolicy(wrapper, 'fail')
    await wrapper.find(SAVE_BUTTON).trigger('click')
    await flushPromises()

    expect(wrapper.find(SAVE_ERROR).text()).toContain('lost_run_policy_rejected')
    expect(policySelect(wrapper).props('modelValue')).toBe('requeue')
    wrapper.unmount()
  })
})
