import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'

const patchMock = vi.hoisted(() => vi.fn())

vi.mock('../../lib/api/client', () => ({
  api: { PATCH: patchMock },
}))

import PipelineQueuePriorityControl from './PipelineQueuePriorityControl.vue'

const INPUT = '[data-testid="pipeline-editor-queue-priority"]'
const BAND = '[data-testid="pipeline-editor-queue-priority-band"]'
const ERROR = '[data-testid="pipeline-editor-queue-priority-error"]'

function mountControl(overrides: Record<string, unknown> = {}) {
  return mount(PipelineQueuePriorityControl, {
    props: {
      pipelineId: 'pipe-1',
      pipeline: { queue_priority: 5 },
      canUpdatePipeline: true,
      ...overrides,
    },
  })
}

beforeEach(() => {
  vi.clearAllMocks()
  patchMock.mockResolvedValue({ data: {}, error: undefined })
})

describe('PipelineQueuePriorityControl (FAR-3739)', () => {
  it('shows the stored priority and band, and resyncs when the pipeline changes', async () => {
    const wrapper = mountControl({ pipeline: { queue_priority: 0 } })
    expect((wrapper.find(INPUT).element as HTMLInputElement).value).toBe('0')
    expect(wrapper.find(BAND).text()).toBe('Urgent')

    await wrapper.setProps({ pipeline: { queue_priority: 9 } })
    expect((wrapper.find(INPUT).element as HTMLInputElement).value).toBe('9')
    expect(wrapper.find(BAND).text()).toBe('Background')
    wrapper.unmount()
  })

  it('renders no band or error when the pipeline has no stored priority', () => {
    const wrapper = mountControl({ pipeline: {} })
    expect((wrapper.find(INPUT).element as HTMLInputElement).value).toBe('')
    expect(wrapper.find(BAND).exists()).toBe(false)
    expect(wrapper.find(ERROR).exists()).toBe(false)
    wrapper.unmount()
  })

  it('renders no band for an out-of-range draft value', () => {
    const wrapper = mountControl({ pipeline: { queue_priority: 5 } })
    const vm = wrapper.vm as unknown as { queuePriorityInput: number; queuePriorityBandName: string }
    vm.queuePriorityInput = 12
    expect(vm.queuePriorityBandName).toBe('')
    wrapper.unmount()
  })

  it('saves a valid integer and keeps the saved value as the revert target', async () => {
    const wrapper = mountControl({ pipeline: { queue_priority: 5 } })
    await wrapper.find(INPUT).setValue('2')
    await flushPromises()

    expect(patchMock).toHaveBeenCalledWith('/api/v1/pipelines/{pipeline_id}', expect.objectContaining({
      params: { path: { pipeline_id: 'pipe-1' } },
      body: { queue_priority: 2 },
    }))
    expect(wrapper.find(BAND).text()).toBe('High')

    await wrapper.find(INPUT).setValue('10')
    await flushPromises()
    expect(wrapper.find(ERROR).text()).toContain('0 and 9')
    expect((wrapper.find(INPUT).element as HTMLInputElement).value).toBe('2')
    wrapper.unmount()
  })

  it('rejects empty, out-of-range and non-integer input without calling the API', async () => {
    const wrapper = mountControl({ pipeline: { queue_priority: 3 } })
    for (const bad of ['10', '-1', '1.5', '']) {
      await wrapper.find(INPUT).setValue(bad)
      await flushPromises()
      expect(patchMock).not.toHaveBeenCalled()
      expect(wrapper.find(ERROR).text()).toContain('0 and 9')
      expect((wrapper.find(INPUT).element as HTMLInputElement).value).toBe('3')
    }
    wrapper.unmount()
  })

  it('surfaces a PATCH failure and reverts to the stored value', async () => {
    patchMock.mockRejectedValueOnce(new Error('queue_priority_rejected'))
    const wrapper = mountControl({ pipeline: { queue_priority: 5 } })
    await wrapper.find(INPUT).setValue('1')
    await flushPromises()

    expect(wrapper.find(ERROR).text()).toContain('queue_priority_rejected')
    expect((wrapper.find(INPUT).element as HTMLInputElement).value).toBe('5')
    expect(wrapper.find(BAND).text()).toBe('Normal')
    wrapper.unmount()
  })

  it('reverts a failed write to an empty field when no priority was stored', async () => {
    patchMock.mockRejectedValueOnce(new Error('queue_priority_rejected'))
    const wrapper = mountControl({ pipeline: {} })
    await wrapper.find(INPUT).setValue('1')
    await flushPromises()

    expect(wrapper.find(ERROR).text()).toContain('queue_priority_rejected')
    expect((wrapper.find(INPUT).element as HTMLInputElement).value).toBe('')
    wrapper.unmount()
  })

  it('surfaces a resolved API error body and reverts to the stored value', async () => {
    patchMock.mockResolvedValueOnce({ data: undefined, error: { detail: 'queue priority refused' } })
    const wrapper = mountControl({ pipeline: { queue_priority: 5 } })
    await wrapper.find(INPUT).setValue('1')
    await flushPromises()

    expect(wrapper.find(ERROR).text()).toContain('queue priority refused')
    expect((wrapper.find(INPUT).element as HTMLInputElement).value).toBe('5')
    wrapper.unmount()
  })

  it('does nothing without update permission', async () => {
    const wrapper = mountControl({ canUpdatePipeline: false })
    expect(wrapper.find(INPUT).attributes('disabled')).toBeDefined()
    const vm = wrapper.vm as unknown as { queuePriorityInput: number; updateQueuePriority: () => Promise<void> }
    vm.queuePriorityInput = 1
    await vm.updateQueuePriority()
    expect(patchMock).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('reverts a nullish input against a missing stored value', async () => {
    const wrapper = mountControl({ pipeline: {} })
    const vm = wrapper.vm as unknown as { queuePriorityInput: null; updateQueuePriority: () => Promise<void> }
    vm.queuePriorityInput = null
    await vm.updateQueuePriority()
    expect(patchMock).not.toHaveBeenCalled()
    expect(wrapper.find(ERROR).text()).toContain('0 and 9')
    expect((wrapper.find(INPUT).element as HTMLInputElement).value).toBe('')
    wrapper.unmount()
  })
})
