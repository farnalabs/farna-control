import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { computed, defineComponent, h, ref } from 'vue'
import { mount } from '@vue/test-utils'
import { usePipelineEditorPipelineSettings } from '../composables/usePipelineEditorPipelineSettings'
import type { PipelineRecord } from '../views/pipelineEditorTypes'

const { patchMock, postMock, getMock } = vi.hoisted(() => ({
  patchMock: vi.fn(),
  postMock: vi.fn(),
  getMock: vi.fn(),
}))

const role = vi.hoisted(() => ({ value: 'admin' as string | null }))

const planStore = vi.hoisted(() => ({
  loaded: true,
  fetchPlan: vi.fn(async () => {}),
  hasEntitlement: vi.fn((_key: string) => true),
}))

vi.mock('../lib/api/client', () => ({
  api: { PATCH: patchMock, POST: postMock, GET: getMock },
}))

vi.mock('../composables/useCurrentUser', async () => {
  const { computed: vueComputed } = await import('vue')
  return {
    useCurrentUser: () => ({ orgRole: vueComputed(() => role.value) }),
  }
})

vi.mock('../stores/planStore', () => ({
  usePlanStore: () => planStore,
}))

vi.mock('vue-i18n', () => ({
  useI18n: () => ({
    t: (key: string, params?: Record<string, unknown>) =>
      params ? `${key}:${JSON.stringify(params)}` : key,
  }),
}))

const PIPELINE_ID = 'test-pipeline-id'

function defaultPipeline(): Record<string, unknown> {
  return {
    id: PIPELINE_ID,
    name: 'Test Pipeline',
    max_duration_seconds: null,
    circuit_breaker_threshold: null,
    circuit_breaker_tripped: false,
    circuit_breaker_tripped_at: null,
    max_autonomy_level: null,
    hitl_review_window_seconds: null,
    queue_timeout_seconds: null,
    owner_team_id: null,
  }
}

const mounted: Array<{ unmount: () => void }> = []

interface SetupOptions {
  canUpdate?: boolean
  admin?: boolean
  pipeline?: Record<string, unknown> | null
}

function setup(options: SetupOptions = {}) {
  const pipeline = ref<PipelineRecord | null | undefined>(
    (options.pipeline === undefined ? defaultPipeline() : options.pipeline) as PipelineRecord | null,
  )
  const canUpdate = ref(options.canUpdate ?? true)
  const canUpdatePipeline = computed(() => canUpdate.value)
  const saveGraphError = ref<string | null>(null)
  role.value = options.admin === false ? 'operator' : 'admin'
  let settings!: ReturnType<typeof usePipelineEditorPipelineSettings>
  const Host = defineComponent({
    setup() {
      settings = usePipelineEditorPipelineSettings({
        pipelineId: PIPELINE_ID,
        pipeline,
        canUpdatePipeline,
        saveGraphError,
      })
      return {}
    },
    render() {
      return h('div')
    },
  })
  const wrapper = mount(Host)
  mounted.push(wrapper)
  return { wrapper, settings, pipeline, canUpdate, saveGraphError }
}

function lastPatchCall(): { url: string; init: { body?: Record<string, unknown> } } {
  const call = patchMock.mock.calls[patchMock.mock.calls.length - 1]
  return { url: call[0] as string, init: call[1] as { body?: Record<string, unknown> } }
}

beforeEach(() => {
  vi.clearAllMocks()
  role.value = 'admin'
  planStore.loaded = true
  planStore.fetchPlan = vi.fn(async () => {})
  planStore.hasEntitlement = vi.fn((_key: string) => true)
  patchMock.mockResolvedValue({ data: {}, error: undefined, response: { status: 200 } })
  postMock.mockResolvedValue({ data: {}, error: undefined, response: { status: 200 } })
  getMock.mockResolvedValue({ data: { items: [] }, error: undefined, response: { status: 200 } })
})

afterEach(() => {
  while (mounted.length > 0) mounted.pop()?.unmount()
})

describe('usePipelineEditorPipelineSettings', () => {
  describe('max duration', () => {
    it('sends a positive duration and stores it on the pipeline', async () => {
      const { settings, pipeline, saveGraphError } = setup()
      saveGraphError.value = 'previous error'
      settings.maxDurationInput.value = 120
      await settings.updateMaxDuration()
      expect(patchMock).toHaveBeenCalledTimes(1)
      expect(lastPatchCall().url).toBe('/api/v1/pipelines/{pipeline_id}')
      expect(lastPatchCall().init.body).toEqual({ max_duration_seconds: 120 })
      expect(pipeline.value?.max_duration_seconds).toBe(120)
      expect(saveGraphError.value).toBeNull()
    })

    it('sends undefined when the duration is empty or zero', async () => {
      const { settings, pipeline } = setup()
      settings.maxDurationInput.value = 0
      await settings.updateMaxDuration()
      expect(lastPatchCall().init.body).toEqual({ max_duration_seconds: undefined })
      expect(pipeline.value?.max_duration_seconds).toBeUndefined()
    })

    it('does nothing without the update permission', async () => {
      const { settings } = setup({ canUpdate: false })
      settings.maxDurationInput.value = 120
      await settings.updateMaxDuration()
      expect(patchMock).not.toHaveBeenCalled()
    })

    it('reports a failed update', async () => {
      const { settings, saveGraphError } = setup()
      patchMock.mockRejectedValueOnce(new Error('duration down'))
      settings.maxDurationInput.value = 120
      await settings.updateMaxDuration()
      expect(saveGraphError.value).toContain('views.PipelineEditorView.failed_to_update_max_duration')
      expect(saveGraphError.value).toContain('duration down')
    })

    it('reports a resolved envelope error and keeps the stored duration', async () => {
      const { settings, pipeline, saveGraphError } = setup({
        pipeline: { ...defaultPipeline(), max_duration_seconds: 60 },
      })
      patchMock.mockResolvedValueOnce({
        data: undefined,
        error: { detail: 'duration rejected' },
        response: { status: 400 },
      })
      settings.maxDurationInput.value = 120
      await settings.updateMaxDuration()
      expect(saveGraphError.value).toContain('views.PipelineEditorView.failed_to_update_max_duration')
      expect(saveGraphError.value).toContain('duration rejected')
      expect(pipeline.value?.max_duration_seconds).toBe(60)
    })

    it('tolerates a missing pipeline on success', async () => {
      const { settings } = setup({ pipeline: null })
      settings.maxDurationInput.value = 30
      await settings.updateMaxDuration()
      expect(patchMock).toHaveBeenCalledTimes(1)
    })
  })

  describe('circuit breaker', () => {
    it('rejects a non-positive threshold', async () => {
      const { settings, saveGraphError } = setup()
      settings.circuitBreakerInput.value = '-3'
      await settings.updateCircuitBreakerThreshold()
      expect(saveGraphError.value).toBe('views.PipelineEditorView.spend_circuit_breaker_invalid')
      expect(patchMock).not.toHaveBeenCalled()
    })

    it('rejects a non-numeric threshold', async () => {
      const { settings, saveGraphError } = setup()
      settings.circuitBreakerInput.value = 'many'
      await settings.updateCircuitBreakerThreshold()
      expect(saveGraphError.value).toBe('views.PipelineEditorView.spend_circuit_breaker_invalid')
    })

    it('sends null when the threshold is empty', async () => {
      const { settings, pipeline } = setup()
      settings.circuitBreakerInput.value = ''
      await settings.updateCircuitBreakerThreshold()
      expect(lastPatchCall().init.body).toEqual({ circuit_breaker_threshold: null })
      expect(pipeline.value?.circuit_breaker_threshold).toBeNull()
      expect(settings.circuitBreakerInput.value).toBe('')
    })

    it('treats a null or undefined input as empty', async () => {
      const { settings } = setup()
      Reflect.set(settings.circuitBreakerInput, 'value', null)
      await settings.updateCircuitBreakerThreshold()
      expect(lastPatchCall().init.body).toEqual({ circuit_breaker_threshold: null })
      Reflect.set(settings.circuitBreakerInput, 'value', undefined)
      await settings.updateCircuitBreakerThreshold()
      expect(lastPatchCall().init.body).toEqual({ circuit_breaker_threshold: null })
    })

    it('stores the threshold the server returns', async () => {
      const { settings, pipeline, saveGraphError } = setup()
      saveGraphError.value = 'stale'
      patchMock.mockResolvedValueOnce({
        data: { circuit_breaker_threshold: 30 },
        error: undefined,
        response: { status: 200 },
      })
      settings.circuitBreakerInput.value = 25
      await settings.updateCircuitBreakerThreshold()
      expect(pipeline.value?.circuit_breaker_threshold).toBe(30)
      expect(settings.circuitBreakerInput.value).toBe(30)
      expect(saveGraphError.value).toBeNull()
    })

    it('falls back to the parsed threshold when the response omits it', async () => {
      const { settings, pipeline } = setup()
      patchMock.mockResolvedValueOnce({ data: {}, error: undefined, response: { status: 200 } })
      settings.circuitBreakerInput.value = 25
      await settings.updateCircuitBreakerThreshold()
      expect(pipeline.value?.circuit_breaker_threshold).toBe(25)
      expect(settings.circuitBreakerInput.value).toBe(25)
    })

    it('reports a failed update', async () => {
      const { settings, saveGraphError } = setup()
      patchMock.mockRejectedValueOnce(new Error('breaker down'))
      settings.circuitBreakerInput.value = 25
      await settings.updateCircuitBreakerThreshold()
      expect(saveGraphError.value).toContain('views.PipelineEditorView.failed_to_update_spend_circuit_breaker')
    })

    it('reports a resolved envelope error and keeps the stored threshold', async () => {
      const { settings, pipeline, saveGraphError } = setup({
        pipeline: { ...defaultPipeline(), circuit_breaker_threshold: 10 },
      })
      patchMock.mockResolvedValueOnce({
        data: undefined,
        error: { detail: 'breaker rejected' },
        response: { status: 400 },
      })
      settings.circuitBreakerInput.value = '25'
      await settings.updateCircuitBreakerThreshold()
      expect(saveGraphError.value).toContain('views.PipelineEditorView.failed_to_update_spend_circuit_breaker')
      expect(saveGraphError.value).toContain('breaker rejected')
      expect(pipeline.value?.circuit_breaker_threshold).toBe(10)
    })

    it('does nothing without the update permission', async () => {
      const { settings } = setup({ canUpdate: false })
      settings.circuitBreakerInput.value = 25
      await settings.updateCircuitBreakerThreshold()
      expect(patchMock).not.toHaveBeenCalled()
    })

    it('tolerates a missing pipeline on success', async () => {
      const { settings } = setup({ pipeline: null })
      settings.circuitBreakerInput.value = 25
      await settings.updateCircuitBreakerThreshold()
      expect(patchMock).toHaveBeenCalledTimes(1)
    })
  })

  describe('circuit breaker reset', () => {
    it('clears the tripped state on success', async () => {
      const { settings, pipeline, saveGraphError } = setup({
        pipeline: {
          ...defaultPipeline(),
          circuit_breaker_tripped: true,
          circuit_breaker_tripped_at: '2026-01-01T00:00:00Z',
        },
      })
      saveGraphError.value = 'stale'
      await settings.resetCircuitBreaker()
      expect(postMock).toHaveBeenCalledTimes(1)
      expect(postMock.mock.calls[0][0]).toBe('/api/v1/admin/costs/circuit-breaker/{pipeline_id}/reset')
      expect(pipeline.value?.circuit_breaker_tripped).toBe(false)
      expect(pipeline.value?.circuit_breaker_tripped_at).toBeNull()
      expect(saveGraphError.value).toBeNull()
      expect(settings.resettingCircuitBreaker.value).toBe(false)
    })

    it('is refused for a non-admin role', async () => {
      const { settings } = setup({ admin: false })
      expect(settings.canResetCircuitBreaker.value).toBe(false)
      await settings.resetCircuitBreaker()
      expect(postMock).not.toHaveBeenCalled()
    })

    it('reports a failed reset and clears the busy flag', async () => {
      const { settings, saveGraphError } = setup()
      postMock.mockRejectedValueOnce(new Error('reset refused'))
      await settings.resetCircuitBreaker()
      expect(saveGraphError.value).toContain('views.PipelineEditorView.failed_to_reset_circuit_breaker')
      expect(settings.resettingCircuitBreaker.value).toBe(false)
    })

    it('reports a resolved envelope error and keeps the tripped state', async () => {
      const { settings, pipeline, saveGraphError } = setup({
        pipeline: {
          ...defaultPipeline(),
          circuit_breaker_tripped: true,
          circuit_breaker_tripped_at: '2026-01-01T00:00:00Z',
        },
      })
      postMock.mockResolvedValueOnce({
        data: undefined,
        error: { detail: 'reset refused' },
        response: { status: 500 },
      })
      await settings.resetCircuitBreaker()
      expect(saveGraphError.value).toContain('views.PipelineEditorView.failed_to_reset_circuit_breaker')
      expect(saveGraphError.value).toContain('reset refused')
      expect(pipeline.value?.circuit_breaker_tripped).toBe(true)
      expect(settings.resettingCircuitBreaker.value).toBe(false)
    })

    it('tolerates a missing pipeline on success', async () => {
      const { settings } = setup({ pipeline: null })
      await settings.resetCircuitBreaker()
      expect(postMock).toHaveBeenCalledTimes(1)
    })
  })

  describe('max autonomy level', () => {
    it('sends a selected level and stores it', async () => {
      const { settings, pipeline, saveGraphError } = setup()
      saveGraphError.value = 'stale'
      await settings.updateMaxAutonomyLevel('manual_approval')
      expect(lastPatchCall().init.body).toEqual({ max_autonomy_level: 'manual_approval' })
      expect(pipeline.value?.max_autonomy_level).toBe('manual_approval')
      expect(settings.maxAutonomyInput.value).toBe('manual_approval')
      expect(saveGraphError.value).toBeNull()
    })

    it('sends null when the selection is empty or not a string', async () => {
      const { settings, pipeline } = setup()
      await settings.updateMaxAutonomyLevel(null)
      expect(lastPatchCall().init.body).toEqual({ max_autonomy_level: null })
      expect(pipeline.value?.max_autonomy_level).toBeNull()
      await settings.updateMaxAutonomyLevel({ not: 'a string' })
      expect(lastPatchCall().init.body).toEqual({ max_autonomy_level: null })
    })

    it('explains a 422 ceiling refusal and reverts the control', async () => {
      const { settings, pipeline, saveGraphError } = setup({
        pipeline: { ...defaultPipeline(), max_autonomy_level: 'notify_on_complete' },
      })
      patchMock.mockResolvedValueOnce({
        data: undefined,
        error: { detail: 'ceiling below default' },
        response: { status: 422 },
      })
      await settings.updateMaxAutonomyLevel('fully_autonomous')
      expect(saveGraphError.value).toContain('views.PipelineEditorView.max_autonomy_below_default')
      expect(saveGraphError.value).toContain('ceiling below default')
      expect(settings.maxAutonomyInput.value).toBe('notify_on_complete')
      expect(pipeline.value?.max_autonomy_level).toBe('notify_on_complete')
    })

    it('reports a non-422 refusal and reverts the control', async () => {
      const { settings, saveGraphError } = setup()
      patchMock.mockResolvedValueOnce({
        data: undefined,
        error: { detail: 'server broke' },
        response: { status: 500 },
      })
      await settings.updateMaxAutonomyLevel('manual_approval')
      expect(saveGraphError.value).toContain('views.PipelineEditorView.failed_to_update_max_autonomy')
      expect(settings.maxAutonomyInput.value).toBeNull()
    })

    it('reverts the control when the request throws', async () => {
      const { settings, pipeline, saveGraphError } = setup({
        pipeline: { ...defaultPipeline(), max_autonomy_level: 'manual_approval' },
        canUpdate: true,
      })
      patchMock.mockRejectedValueOnce(new Error('network down'))
      await settings.updateMaxAutonomyLevel('fully_autonomous')
      expect(saveGraphError.value).toContain('views.PipelineEditorView.failed_to_update_max_autonomy')
      expect(settings.maxAutonomyInput.value).toBe('manual_approval')
      expect(pipeline.value?.max_autonomy_level).toBe('manual_approval')
    })

    it('does nothing without the update permission', async () => {
      const { settings } = setup({ canUpdate: false })
      await settings.updateMaxAutonomyLevel('manual_approval')
      expect(patchMock).not.toHaveBeenCalled()
    })

    it('tolerates a missing pipeline on success', async () => {
      const { settings } = setup({ pipeline: null })
      await settings.updateMaxAutonomyLevel('manual_approval')
      expect(patchMock).toHaveBeenCalledTimes(1)
    })

    it('reverts to null when the request throws and the pipeline is missing', async () => {
      const { settings } = setup({ pipeline: null })
      patchMock.mockRejectedValueOnce(new Error('network down'))
      await settings.updateMaxAutonomyLevel('manual_approval')
      expect(settings.maxAutonomyInput.value).toBeNull()
    })

    it('offers the inherit option first', () => {
      const { settings } = setup()
      expect(settings.maxAutonomyOptions.value.map((option) => option.value)).toEqual([
        '',
        'manual_approval',
        'notify_on_complete',
        'fully_autonomous',
      ])
    })
  })

  describe('HITL review window', () => {
    it('syncs the stored override into the input', () => {
      const { settings } = setup({
        pipeline: { ...defaultPipeline(), hitl_review_window_seconds: 300 },
      })
      settings.syncHitlReviewWindowFromPipeline()
      expect(settings.hitlReviewWindowInput.value).toBe(300)
    })

    it('syncs an empty input when there is no stored override', () => {
      const { settings } = setup({ pipeline: null })
      settings.syncHitlReviewWindowFromPipeline()
      expect(settings.hitlReviewWindowInput.value).toBe('')
    })

    it('clears the override with an explicit null', async () => {
      const { settings, pipeline, saveGraphError } = setup()
      saveGraphError.value = 'stale'
      settings.hitlReviewWindowInput.value = ''
      await settings.updateHitlReviewWindow()
      expect(lastPatchCall().init.body).toEqual({ hitl_review_window_seconds: null })
      expect(pipeline.value?.hitl_review_window_seconds).toBeNull()
      expect(settings.hitlReviewWindowInput.value).toBe('')
      expect(saveGraphError.value).toBeNull()
    })

    it('sends a valid integer override', async () => {
      const { settings, pipeline } = setup()
      settings.hitlReviewWindowInput.value = '300'
      await settings.updateHitlReviewWindow()
      expect(lastPatchCall().init.body).toEqual({ hitl_review_window_seconds: 300 })
      expect(pipeline.value?.hitl_review_window_seconds).toBe(300)
      expect(settings.hitlReviewWindowInput.value).toBe(300)
    })

    it('rejects out-of-range and non-integer values and restores the stored one', async () => {
      const { settings, saveGraphError } = setup({
        pipeline: { ...defaultPipeline(), hitl_review_window_seconds: 120 },
      })
      for (const bad of ['59', '604801', '60.5', 'abc']) {
        settings.hitlReviewWindowInput.value = bad
        await settings.updateHitlReviewWindow()
        expect(saveGraphError.value).toContain('views.PipelineEditorView.hitl_review_window_out_of_range')
        expect(settings.hitlReviewWindowInput.value).toBe(120)
      }
      expect(patchMock).not.toHaveBeenCalled()
    })

    it('reports a failed update and restores the stored value', async () => {
      const { settings, saveGraphError } = setup({
        pipeline: { ...defaultPipeline(), hitl_review_window_seconds: 120 },
      })
      patchMock.mockRejectedValueOnce(new Error('window down'))
      settings.hitlReviewWindowInput.value = '300'
      await settings.updateHitlReviewWindow()
      expect(saveGraphError.value).toContain('views.PipelineEditorView.hitl_review_window_update_failed')
      expect(settings.hitlReviewWindowInput.value).toBe(120)
    })

    it('reports a resolved envelope error and restores the stored value', async () => {
      const { settings, pipeline, saveGraphError } = setup({
        pipeline: { ...defaultPipeline(), hitl_review_window_seconds: 120 },
      })
      patchMock.mockResolvedValueOnce({
        data: undefined,
        error: { detail: 'window rejected' },
        response: { status: 400 },
      })
      settings.hitlReviewWindowInput.value = '300'
      await settings.updateHitlReviewWindow()
      expect(saveGraphError.value).toContain('views.PipelineEditorView.hitl_review_window_update_failed')
      expect(saveGraphError.value).toContain('window rejected')
      expect(settings.hitlReviewWindowInput.value).toBe(120)
      expect(pipeline.value?.hitl_review_window_seconds).toBe(120)
    })

    it('does nothing without the update permission', async () => {
      const { settings } = setup({ canUpdate: false })
      settings.hitlReviewWindowInput.value = '300'
      await settings.updateHitlReviewWindow()
      expect(patchMock).not.toHaveBeenCalled()
    })

    it('treats a nullish override as an empty value', async () => {
      const { settings, pipeline } = setup()
      Reflect.set(settings.hitlReviewWindowInput, 'value', undefined)
      await settings.updateHitlReviewWindow()
      expect(lastPatchCall().init.body).toEqual({ hitl_review_window_seconds: null })
      expect(pipeline.value?.hitl_review_window_seconds).toBeNull()
    })

    it('tolerates a missing pipeline on success', async () => {
      const { settings } = setup({ pipeline: null })
      settings.hitlReviewWindowInput.value = '300'
      await settings.updateHitlReviewWindow()
      expect(patchMock).toHaveBeenCalledTimes(1)
    })
  })

  describe('queue timeout', () => {
    it('syncs the stored timeout into the input', () => {
      const { settings } = setup({
        pipeline: { ...defaultPipeline(), queue_timeout_seconds: 45 },
      })
      settings.syncQueueTimeoutFromPipeline()
      expect(settings.queueTimeoutInput.value).toBe(45)
    })

    it('syncs an empty input when there is no stored timeout', () => {
      const { settings } = setup({ pipeline: null })
      settings.syncQueueTimeoutFromPipeline()
      expect(settings.queueTimeoutInput.value).toBe('')
    })

    it('clears the timeout with an explicit null', async () => {
      const { settings, pipeline, saveGraphError } = setup()
      saveGraphError.value = 'stale'
      settings.queueTimeoutInput.value = ''
      await settings.updateQueueTimeout()
      expect(lastPatchCall().init.body).toEqual({ queue_timeout_seconds: null })
      expect(pipeline.value?.queue_timeout_seconds).toBeNull()
      expect(settings.queueTimeoutInput.value).toBe('')
      expect(saveGraphError.value).toBeNull()
    })

    it('sends a valid integer timeout', async () => {
      const { settings, pipeline } = setup()
      settings.queueTimeoutInput.value = '45'
      await settings.updateQueueTimeout()
      expect(lastPatchCall().init.body).toEqual({ queue_timeout_seconds: 45 })
      expect(pipeline.value?.queue_timeout_seconds).toBe(45)
      expect(settings.queueTimeoutInput.value).toBe(45)
    })

    it('rejects out-of-range and non-integer values and restores the stored one', async () => {
      const { settings, saveGraphError } = setup({
        pipeline: { ...defaultPipeline(), queue_timeout_seconds: 30 },
      })
      for (const bad of ['0', '604801', '1.5', 'abc']) {
        settings.queueTimeoutInput.value = bad
        await settings.updateQueueTimeout()
        expect(saveGraphError.value).toContain('views.PipelineEditorView.queue_timeout_out_of_range')
        expect(settings.queueTimeoutInput.value).toBe(30)
      }
      expect(patchMock).not.toHaveBeenCalled()
    })

    it('reports a failed update and restores the stored value', async () => {
      const { settings, saveGraphError } = setup({
        pipeline: { ...defaultPipeline(), queue_timeout_seconds: 30 },
      })
      patchMock.mockRejectedValueOnce(new Error('queue down'))
      settings.queueTimeoutInput.value = '45'
      await settings.updateQueueTimeout()
      expect(saveGraphError.value).toContain('views.PipelineEditorView.queue_timeout_update_failed')
      expect(settings.queueTimeoutInput.value).toBe(30)
    })

    it('reports a resolved envelope error and restores the stored value', async () => {
      const { settings, pipeline, saveGraphError } = setup({
        pipeline: { ...defaultPipeline(), queue_timeout_seconds: 30 },
      })
      patchMock.mockResolvedValueOnce({
        data: undefined,
        error: { detail: 'queue rejected' },
        response: { status: 400 },
      })
      settings.queueTimeoutInput.value = '45'
      await settings.updateQueueTimeout()
      expect(saveGraphError.value).toContain('views.PipelineEditorView.queue_timeout_update_failed')
      expect(saveGraphError.value).toContain('queue rejected')
      expect(settings.queueTimeoutInput.value).toBe(30)
      expect(pipeline.value?.queue_timeout_seconds).toBe(30)
    })

    it('does nothing without the update permission', async () => {
      const { settings } = setup({ canUpdate: false })
      settings.queueTimeoutInput.value = '45'
      await settings.updateQueueTimeout()
      expect(patchMock).not.toHaveBeenCalled()
    })

    it('treats a nullish timeout as an empty value', async () => {
      const { settings, pipeline } = setup()
      Reflect.set(settings.queueTimeoutInput, 'value', undefined)
      await settings.updateQueueTimeout()
      expect(lastPatchCall().init.body).toEqual({ queue_timeout_seconds: null })
      expect(pipeline.value?.queue_timeout_seconds).toBeNull()
    })

    it('tolerates a missing pipeline on success', async () => {
      const { settings } = setup({ pipeline: null })
      settings.queueTimeoutInput.value = '45'
      await settings.updateQueueTimeout()
      expect(patchMock).toHaveBeenCalledTimes(1)
    })
  })

  describe('owner team', () => {
    it('loads the plan then the teams when the identity entitlement is granted', async () => {
      const { settings } = setup()
      planStore.loaded = false
      planStore.fetchPlan = vi.fn(async () => {
        planStore.loaded = true
      })
      getMock.mockResolvedValueOnce({
        data: { items: [{ id: 't1', name: 'Alpha' }] },
        error: undefined,
        response: { status: 200 },
      })
      await settings.loadOwnerTeamsIfEntitled()
      expect(planStore.fetchPlan).toHaveBeenCalledTimes(1)
      expect(getMock).toHaveBeenCalledTimes(1)
      expect(settings.teamNamesById.value).toEqual({ t1: 'Alpha' })
      expect(settings.ownerTeamSelectOptions.value).toEqual([
        { value: '', label: 'views.PipelineEditorView.owner_team_none' },
        { value: 't1', label: 'Alpha' },
      ])
      expect(settings.ownerTeamError.value).toBeNull()
    })

    it('skips the team request without the identity entitlement', async () => {
      const { settings } = setup()
      planStore.hasEntitlement = vi.fn(() => false)
      await settings.loadOwnerTeamsIfEntitled()
      expect(getMock).not.toHaveBeenCalled()
    })

    it('proceeds to the team request when the plan never loads', async () => {
      const { settings } = setup()
      planStore.loaded = false
      await settings.loadOwnerTeamsIfEntitled()
      expect(getMock).toHaveBeenCalledTimes(1)
    })

    it('stays silent on a feature-required refusal', async () => {
      const { settings } = setup()
      getMock.mockResolvedValueOnce({
        data: undefined,
        error: { detail: 'upgrade needed' },
        response: { status: 402 },
      })
      await settings.loadOwnerTeamsIfEntitled()
      expect(settings.ownerTeamError.value).toBeNull()
    })

    it('surfaces a team load failure to a user who can update', async () => {
      const { settings } = setup()
      getMock.mockResolvedValueOnce({
        data: undefined,
        error: { detail: 'teams unavailable' },
        response: { status: 500 },
      })
      await settings.loadOwnerTeamsIfEntitled()
      expect(settings.ownerTeamError.value).toContain('views.PipelineEditorView.owner_team_load_failed')
      expect(settings.ownerTeamError.value).toContain('teams unavailable')
    })

    it('hides a team load failure from a read-only user', async () => {
      const { settings } = setup({ canUpdate: false })
      getMock.mockResolvedValueOnce({
        data: undefined,
        error: { detail: 'teams unavailable' },
        response: { status: 500 },
      })
      await settings.loadOwnerTeamsIfEntitled()
      expect(settings.ownerTeamError.value).toBeNull()
    })

    it('surfaces a thrown team load failure', async () => {
      const { settings } = setup()
      getMock.mockRejectedValueOnce(new Error('teams exploded'))
      await settings.loadOwnerTeamsIfEntitled()
      expect(settings.ownerTeamError.value).toContain('teams exploded')
    })

    it('treats a team response without items as an empty list', async () => {
      const { settings } = setup()
      getMock.mockResolvedValueOnce({
        data: undefined,
        error: undefined,
        response: { status: 204 },
      })
      await settings.loadOwnerTeamsIfEntitled()
      expect(settings.teamNamesById.value).toEqual({})
      expect(settings.ownerTeamError.value).toBeNull()
    })

    it('adds an unavailable option for an unknown stored team id', async () => {
      const { settings, pipeline } = setup({
        pipeline: { ...defaultPipeline(), owner_team_id: 'team-ghost' },
      })
      settings.syncOwnerTeamFromPipeline()
      expect(settings.ownerTeamInput.value).toBe('team-ghost')
      expect(settings.ownerTeamSelectOptions.value).toEqual([
        { value: '', label: 'views.PipelineEditorView.owner_team_none' },
        { value: 'team-ghost', label: 'views.PipelineEditorView.owner_team_unavailable' },
      ])
      expect(pipeline.value?.owner_team_id).toBe('team-ghost')
    })

    it('inserts the unavailable option ahead of loaded teams for an unknown id', async () => {
      const { settings } = setup({
        pipeline: { ...defaultPipeline(), owner_team_id: 'team-ghost' },
      })
      getMock.mockResolvedValueOnce({
        data: { items: [{ id: 't1', name: 'Alpha' }] },
        error: undefined,
        response: { status: 200 },
      })
      await settings.loadOwnerTeamsIfEntitled()
      settings.syncOwnerTeamFromPipeline()
      expect(settings.ownerTeamSelectOptions.value.map((option) => option.value)).toEqual([
        '',
        'team-ghost',
        't1',
      ])
    })

    it('syncs an empty input when the pipeline has no owner team', () => {
      const { settings } = setup({ pipeline: null })
      settings.ownerTeamInput.value = 'stale'
      settings.syncOwnerTeamFromPipeline()
      expect(settings.ownerTeamInput.value).toBe('')
    })

    it('assigns a team and names it in the status', async () => {
      const { settings, pipeline } = setup()
      getMock.mockResolvedValueOnce({
        data: { items: [{ id: 't1', name: 'Alpha' }] },
        error: undefined,
        response: { status: 200 },
      })
      await settings.loadOwnerTeamsIfEntitled()
      patchMock.mockResolvedValueOnce({
        data: { connector_rebind_required: false },
        error: undefined,
        response: { status: 200 },
      })
      await settings.updateOwnerTeam('t1')
      expect(lastPatchCall().init.body).toEqual({ owner_team_id: 't1' })
      expect(pipeline.value?.owner_team_id).toBe('t1')
      expect(settings.ownerTeamStatus.value).toContain('views.PipelineEditorView.owner_team_set')
      expect(settings.ownerTeamStatus.value).toContain('Alpha')
      expect(settings.ownerTeamError.value).toBeNull()
    })

    it('clears the owner team with an explicit null', async () => {
      const { settings, pipeline } = setup({
        pipeline: { ...defaultPipeline(), owner_team_id: 't1' },
      })
      patchMock.mockResolvedValueOnce({
        data: { connector_rebind_required: false },
        error: undefined,
        response: { status: 200 },
      })
      await settings.updateOwnerTeam(null)
      expect(lastPatchCall().init.body).toEqual({ owner_team_id: null })
      expect(pipeline.value?.owner_team_id).toBeNull()
      expect(settings.ownerTeamStatus.value).toBe('views.PipelineEditorView.owner_team_cleared')
    })

    it('falls back to the raw id when the team name is unknown', async () => {
      const { settings } = setup()
      patchMock.mockResolvedValueOnce({
        data: { connector_rebind_required: false },
        error: undefined,
        response: { status: 200 },
      })
      await settings.updateOwnerTeam('team-unknown')
      expect(settings.ownerTeamStatus.value).toContain('team-unknown')
    })

    it('appends the connector rebind notice when the server asks for it', async () => {
      const { settings } = setup()
      patchMock.mockResolvedValueOnce({
        data: { connector_rebind_required: true },
        error: undefined,
        response: { status: 200 },
      })
      await settings.updateOwnerTeam('team-x')
      expect(settings.ownerTeamStatus.value).toContain('views.PipelineEditorView.owner_team_rebind_required')
    })

    it('reports a refused owner team write and restores the stored team', async () => {
      const { settings, saveGraphError } = setup({
        pipeline: { ...defaultPipeline(), owner_team_id: 't1' },
      })
      patchMock.mockResolvedValueOnce({
        data: undefined,
        error: { detail: 'not a member of that team' },
        response: { status: 403 },
      })
      await settings.updateOwnerTeam('t2')
      expect(settings.ownerTeamError.value).toContain('views.PipelineEditorView.owner_team_update_failed')
      expect(settings.ownerTeamError.value).toContain('not a member of that team')
      expect(settings.ownerTeamInput.value).toBe('t1')
      expect(settings.ownerTeamStatus.value).toBeNull()
      expect(saveGraphError.value).toBeNull()
    })

    it('reports a thrown owner team write and restores the stored team', async () => {
      const { settings } = setup({
        pipeline: { ...defaultPipeline(), owner_team_id: 't1' },
      })
      patchMock.mockRejectedValueOnce(new Error('owner patch down'))
      await settings.updateOwnerTeam('t2')
      expect(settings.ownerTeamError.value).toContain('owner patch down')
      expect(settings.ownerTeamInput.value).toBe('t1')
    })

    it('does nothing without the update permission', async () => {
      const { settings } = setup({ canUpdate: false })
      await settings.updateOwnerTeam('t1')
      expect(patchMock).not.toHaveBeenCalled()
    })

    it('tolerates a missing pipeline on an owner team write', async () => {
      const { settings } = setup({ pipeline: null })
      patchMock.mockResolvedValueOnce({
        data: { connector_rebind_required: false },
        error: undefined,
        response: { status: 200 },
      })
      await settings.updateOwnerTeam('t1')
      expect(patchMock).toHaveBeenCalledTimes(1)
    })
  })
})
