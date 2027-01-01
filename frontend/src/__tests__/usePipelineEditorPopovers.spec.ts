import { describe, it, expect, vi, afterEach } from 'vitest'
import { computed, defineComponent, h, nextTick, ref } from 'vue'
import { mount } from '@vue/test-utils'
import Button from '../components/ui/Button.vue'
import { usePipelineEditorPopovers } from '../composables/usePipelineEditorPopovers'
import { anchoredPopoverStyle } from '../composables/overlayPanelPosition'
import type { EditorNode, PipelineRecord } from '../views/pipelineEditorTypes'

const { patchMock } = vi.hoisted(() => ({ patchMock: vi.fn() }))

vi.mock('../lib/api/client', () => ({
  api: { PATCH: patchMock },
}))

vi.mock('vue-i18n', () => ({
  useI18n: () => ({
    t: (key: string, params?: Record<string, unknown>) =>
      params ? `${key}:${JSON.stringify(params)}` : key,
  }),
}))

const PIPELINE_ID = 'test-pipeline-id'

function pipelineWith(fields: Record<string, unknown>): PipelineRecord {
  return fields as PipelineRecord
}

interface SetupOptions {
  pipeline?: PipelineRecord | null
  selectedNodeData?: EditorNode | null
  canUpdate?: boolean
  loadPipeline?: () => Promise<void>
  withTriggers?: boolean
  attachTo?: HTMLElement
}

const mounted: Array<{ unmount: () => void }> = []

function setup(options: SetupOptions = {}) {
  const pipeline = ref<PipelineRecord | null | undefined>(options.pipeline ?? null)
  const selectedNodeData = ref<EditorNode | null>(options.selectedNodeData ?? null)
  const canUpdate = ref(options.canUpdate ?? true)
  const canUpdatePipeline = computed(() => canUpdate.value)
  const loadPipeline = options.loadPipeline ?? vi.fn(() => Promise.resolve())
  const saveGraphError = ref<string | null>(null)
  const withTriggers = options.withTriggers ?? false
  let popovers!: ReturnType<typeof usePipelineEditorPopovers>

  const Host = defineComponent({
    setup() {
      popovers = usePipelineEditorPopovers({
        pipelineId: PIPELINE_ID,
        pipeline,
        selectedNodeData,
        canUpdatePipeline,
        loadPipeline,
        saveGraphError,
      })
      return { ...popovers }
    },
    render() {
      if (!withTriggers) return h('div')
      return h('div', [
        h(Button, { ref: 'saveAsDropdownTriggerRef' }, () => 'save'),
        h(Button, { ref: 'retryPolicyToggleRef' }, () => 'retry'),
        h(Button, { ref: 'autonomyPanelToggleRef' }, () => 'autonomy'),
        h('div', { ref: 'retryPolicyPanelRef', tabindex: '-1' }),
        h('dialog', { ref: 'autonomyPanelDialogRef', tabindex: '-1' }),
        h('div', { ref: 'saveAsDropdownRef' }, [h('button', { role: 'menuitem' }, 'item')]),
      ])
    },
  })

  const wrapper = mount(Host, options.attachTo ? { attachTo: options.attachTo } : {})
  mounted.push(wrapper)
  return { wrapper, popovers, pipeline, selectedNodeData, canUpdate, loadPipeline, saveGraphError }
}

function lastPatchBody(): { retry_policy: Record<string, unknown> } {
  const calls = patchMock.mock.calls
  const call = calls[calls.length - 1]
  const options = call[1] as { body: { retry_policy: Record<string, unknown> } }
  return options.body
}

afterEach(() => {
  while (mounted.length > 0) mounted.pop()?.unmount()
  patchMock.mockReset()
  document.body.innerHTML = ''
})

describe('usePipelineEditorPopovers retry policy sync', () => {
  it('syncs a stored granular policy into the panel controls', () => {
    const { popovers } = setup({
      pipeline: pipelineWith({
        retry_policy: {
          max_retries: 3,
          on: ['stall', 'timeout'],
          backoff: 12,
          backoff_schedule: { delay_seconds: 30, multiplier: 1.5 },
        },
      }),
    })
    popovers.syncRetryPolicyFromPipeline()
    expect(popovers.retryPolicyMode.value).toBe('specific')
    expect(popovers.retryPolicyEvents.value).toEqual(['stall', 'timeout'])
    expect(popovers.retryPolicyMaxRetries.value).toBe(3)
    expect(popovers.retryPolicyDelaySeconds.value).toBe(30)
    expect(popovers.retryPolicyMultiplier.value).toBe(1.5)
    expect(popovers.retryPolicyScheduleWarning.value).toBeNull()
    expect(popovers.retryPolicyError.value).toBeNull()
  })

  it('syncs a stored all-errors policy without an event list', () => {
    const { popovers } = setup({
      pipeline: pipelineWith({ retry_policy: { max_retries: 2 } }),
    })
    popovers.syncRetryPolicyFromPipeline()
    expect(popovers.retryPolicyMode.value).toBe('all')
    expect(popovers.retryPolicyEvents.value).toEqual([])
    expect(popovers.retryPolicyMaxRetries.value).toBe(2)
    expect(popovers.retryPolicyDelaySeconds.value).toBe(45)
    expect(popovers.retryPolicyMultiplier.value).toBe(2)
    expect(popovers.retryPolicyScheduleWarning.value).toBeNull()
  })

  it('warns when a stored backoff schedule is clamped', () => {
    const { popovers } = setup({
      pipeline: pipelineWith({
        retry_policy: { max_retries: 1, backoff_schedule: { delay_seconds: 900, multiplier: 50 } },
      }),
    })
    popovers.syncRetryPolicyFromPipeline()
    expect(popovers.retryPolicyScheduleWarning.value).toBe(
      'views.PipelineEditorView.retry_policy_schedule_clamped_warning',
    )
    expect(popovers.retryPolicyDelaySeconds.value).toBe(300)
    expect(popovers.retryPolicyMultiplier.value).toBe(10)
  })

  it('resets to defaults when the stored policy is absent or malformed', () => {
    const { popovers, pipeline } = setup({
      pipeline: pipelineWith({ retry_policy: null }),
    })
    popovers.retryPolicyError.value = 'stale error'
    popovers.syncRetryPolicyFromPipeline()
    expect(popovers.retryPolicyMode.value).toBe('all')
    expect(popovers.retryPolicyEvents.value).toEqual([])
    expect(popovers.retryPolicyMaxRetries.value).toBe(0)
    expect(popovers.retryPolicyDelaySeconds.value).toBe(45)
    expect(popovers.retryPolicyMultiplier.value).toBe(2)
    expect(popovers.retryPolicyError.value).toBeNull()

    pipeline.value = pipelineWith({ retry_policy: ['bad'] })
    popovers.syncRetryPolicyFromPipeline()
    expect(popovers.retryPolicyMode.value).toBe('all')
    expect(popovers.retryPolicyMaxRetries.value).toBe(0)
  })

  it('warns when a granular policy selects no events', () => {
    const { popovers } = setup()
    popovers.retryPolicyMode.value = 'specific'
    popovers.retryPolicyEvents.value = []
    popovers.retryPolicyMaxRetries.value = 2
    expect(popovers.retryPolicyNoRetriesWarning.value).toBe(
      'views.PipelineEditorView.retry_policy_warning_no_events',
    )
    expect(popovers.retryPolicySaveBlocked.value).toBe(true)
  })

  it('warns when the retry budget is zero', () => {
    const { popovers } = setup()
    popovers.retryPolicyMode.value = 'all'
    popovers.retryPolicyMaxRetries.value = 0
    expect(popovers.retryPolicyNoRetriesWarning.value).toBe(
      'views.PipelineEditorView.retry_policy_warning_no_max',
    )
    expect(popovers.retryPolicySaveBlocked.value).toBe(false)
  })

  it('has no warning when events and a budget are configured', () => {
    const { popovers } = setup()
    popovers.retryPolicyMode.value = 'specific'
    popovers.retryPolicyEvents.value = ['stall']
    popovers.retryPolicyMaxRetries.value = 2
    expect(popovers.retryPolicyNoRetriesWarning.value).toBeNull()
    expect(popovers.retryPolicySaveBlocked.value).toBe(false)
  })

  it('builds retry event options with labels and testids', () => {
    const { popovers } = setup()
    expect(popovers.retryEventOptions.value).toEqual([
      {
        value: 'stall',
        label: 'views.PipelineEditorView.retry_policy_stall',
        testid: 'pipeline-editor-retry-event-stall',
      },
      {
        value: 'timeout',
        label: 'views.PipelineEditorView.retry_policy_timeout',
        testid: 'pipeline-editor-retry-event-timeout',
      },
      {
        value: 'failure',
        label: 'views.PipelineEditorView.retry_policy_failure',
        testid: 'pipeline-editor-retry-event-failure',
      },
      {
        value: 'check_failed',
        label: 'views.PipelineEditorView.retry_policy_check_failed',
        testid: 'pipeline-editor-retry-event-check_failed',
      },
    ])
  })
})

describe('usePipelineEditorPopovers worst case', () => {
  it('accepts only a plain object as a stored retry policy', () => {
    const { popovers, pipeline } = setup({
      pipeline: pipelineWith({ retry_policy: { max_retries: 1 } }),
    })
    expect(popovers.storedPipelineRetryPolicy.value).toEqual({ max_retries: 1 })

    pipeline.value = pipelineWith({ retry_policy: 'not-an-object' })
    expect(popovers.storedPipelineRetryPolicy.value).toBeNull()

    pipeline.value = pipelineWith({ retry_policy: ['bad'] })
    expect(popovers.storedPipelineRetryPolicy.value).toBeNull()

    pipeline.value = null
    expect(popovers.storedPipelineRetryPolicy.value).toBeNull()
  })

  it('prefers the node timeout and falls back to the pipeline default', () => {
    const { popovers, selectedNodeData, pipeline } = setup({
      selectedNodeData: { id: 'n1', node_type: 'agent', timeout_seconds: 300 },
      pipeline: pipelineWith({ node_timeout_seconds: 600 }),
    })
    expect(popovers.worstCaseTimeoutSeconds.value).toBe(300)

    selectedNodeData.value = { id: 'n1', node_type: 'agent', timeout_seconds: null }
    expect(popovers.worstCaseTimeoutSeconds.value).toBe(600)

    pipeline.value = pipelineWith({ node_timeout_seconds: null })
    expect(popovers.worstCaseTimeoutSeconds.value).toBeNull()
  })

  it('derives the panel worst case from the draft while the panel is open', () => {
    const { popovers, pipeline } = setup({
      pipeline: pipelineWith({ retry_policy: { max_retries: 1 }, node_timeout_seconds: 600 }),
    })
    popovers.retryPolicyOpen.value = false
    expect(popovers.retryPanelWorstCase.value).toEqual({
      attempts: 2,
      timeoutSeconds: 600,
      totalSeconds: 1200,
    })

    popovers.retryPolicyOpen.value = true
    popovers.retryPolicyMode.value = 'specific'
    popovers.retryPolicyEvents.value = ['timeout']
    popovers.retryPolicyMaxRetries.value = 2
    expect(popovers.retryPanelWorstCase.value).toEqual({
      attempts: 3,
      timeoutSeconds: 600,
      totalSeconds: 1800,
    })

    popovers.retryPolicyMode.value = 'all'
    popovers.retryPolicyMaxRetries.value = 0
    expect(popovers.retryPanelWorstCase.value).toEqual({
      attempts: 1,
      timeoutSeconds: 600,
      totalSeconds: 600,
    })

    pipeline.value = pipelineWith({ retry_policy: null, node_timeout_seconds: null })
    popovers.retryPolicyOpen.value = false
    expect(popovers.retryPanelWorstCase.value).toBeNull()
  })

  it('derives the selected node worst case from its own timeout', () => {
    const { popovers, selectedNodeData, pipeline } = setup({
      selectedNodeData: { id: 'n1', node_type: 'agent', timeout_seconds: 3300 },
      pipeline: pipelineWith({ retry_policy: { max_retries: 2 } }),
    })
    expect(popovers.selectedNodeWorstCase.value).toEqual({
      attempts: 3,
      timeoutSeconds: 3300,
      totalSeconds: 9900,
    })

    selectedNodeData.value = { id: 'n1', node_type: 'agent', timeout_seconds: null }
    pipeline.value = pipelineWith({ retry_policy: { max_retries: 1 }, node_timeout_seconds: 600 })
    expect(popovers.selectedNodeWorstCase.value).toEqual({
      attempts: 2,
      timeoutSeconds: 600,
      totalSeconds: 1200,
    })

    selectedNodeData.value = null
    pipeline.value = pipelineWith({ retry_policy: { max_retries: 1 }, node_timeout_seconds: null })
    expect(popovers.selectedNodeWorstCase.value).toBeNull()
  })

  it('formats the worst case with attempts and compact durations', () => {
    const { popovers } = setup()
    const text = popovers.worstCaseText({ attempts: 3, timeoutSeconds: 3300, totalSeconds: 9900 })
    expect(text).toContain('views.PipelineEditorView.worst_case')
    expect(text).toContain('55m')
    expect(text).toContain('2h45m')
    expect(text).toContain('"count":3')
  })
})

describe('usePipelineEditorPopovers retry policy panel', () => {
  it('exposes the shared anchored positioner', () => {
    const { popovers } = setup()
    expect(popovers.anchoredPopoverStyle).toBe(anchoredPopoverStyle)
  })

  it('toggles open after syncing and closes on the second toggle', async () => {
    const { popovers } = setup()
    popovers.toggleRetryPolicy()
    await nextTick()
    expect(popovers.retryPolicyOpen.value).toBe(true)
    expect(popovers.retryPolicyPanelStyle.value).toEqual({})

    popovers.toggleRetryPolicy()
    expect(popovers.retryPolicyOpen.value).toBe(false)
  })

  it('closes on Escape while open and ignores Escape while closed', async () => {
    const { popovers } = setup()
    const closedEvent = new KeyboardEvent('keydown', { key: 'Escape', cancelable: true })
    popovers.onRetryPolicyKeydown(closedEvent)
    expect(closedEvent.defaultPrevented).toBe(false)

    popovers.toggleRetryPolicy()
    await nextTick()
    const escapeEvent = new KeyboardEvent('keydown', { key: 'Escape', cancelable: true })
    popovers.onRetryPolicyKeydown(escapeEvent)
    expect(escapeEvent.defaultPrevented).toBe(true)
    expect(popovers.retryPolicyOpen.value).toBe(false)
  })

  it('forwards Tab to the focus trap only while the panel is open', async () => {
    const { popovers } = setup({ withTriggers: true })
    await nextTick()
    const closedTab = new KeyboardEvent('keydown', { key: 'Tab', cancelable: true })
    popovers.onRetryPolicyKeydown(closedTab)
    expect(closedTab.defaultPrevented).toBe(false)

    popovers.toggleRetryPolicy()
    await nextTick()
    const openTab = new KeyboardEvent('keydown', { key: 'Tab', cancelable: true })
    popovers.onRetryPolicyKeydown(openTab)
    expect(openTab.defaultPrevented).toBe(true)

    const otherKey = new KeyboardEvent('keydown', { key: 'Enter', cancelable: true })
    popovers.onRetryPolicyKeydown(otherKey)
    expect(otherKey.defaultPrevented).toBe(false)
  })

  it('closes the panel explicitly', async () => {
    const { popovers } = setup()
    popovers.toggleRetryPolicy()
    await nextTick()
    popovers.closeRetryPolicy()
    expect(popovers.retryPolicyOpen.value).toBe(false)
  })

  it('positions the panel from a bound trigger', async () => {
    const { popovers } = setup({ withTriggers: true })
    await nextTick()
    popovers.toggleRetryPolicy()
    await nextTick()
    expect(popovers.retryPolicyOpen.value).toBe(true)
    expect(popovers.retryPolicyPanelStyle.value.top).toBe('4px')
    expect(popovers.retryPolicyPanelStyle.value.maxHeight).toBeDefined()
    popovers.closeRetryPolicy()
    expect(popovers.retryPolicyOpen.value).toBe(false)
  })
})

describe('usePipelineEditorPopovers saveRetryPolicy', () => {
  it('does nothing without pipeline update permission', async () => {
    patchMock.mockResolvedValue({ data: {} })
    const { popovers } = setup({ canUpdate: false })
    await popovers.saveRetryPolicy()
    expect(patchMock).not.toHaveBeenCalled()
    expect(popovers.retryPolicyError.value).toBeNull()
  })

  it('ignores a save while one is already in flight', async () => {
    patchMock.mockResolvedValue({ data: {} })
    const { popovers } = setup()
    popovers.retryPolicySaving.value = true
    await popovers.saveRetryPolicy()
    expect(patchMock).not.toHaveBeenCalled()
  })

  it('blocks a granular policy with no events selected', async () => {
    patchMock.mockResolvedValue({ data: {} })
    const { popovers } = setup()
    popovers.retryPolicyMode.value = 'specific'
    popovers.retryPolicyEvents.value = []
    await popovers.saveRetryPolicy()
    expect(popovers.retryPolicyError.value).toBe(
      'views.PipelineEditorView.retry_policy_warning_no_events',
    )
    expect(patchMock).not.toHaveBeenCalled()
  })

  it('blocks a granular policy with a zero retry budget', async () => {
    patchMock.mockResolvedValue({ data: {} })
    const { popovers } = setup()
    popovers.retryPolicyMode.value = 'specific'
    popovers.retryPolicyEvents.value = ['stall']
    popovers.retryPolicyMaxRetries.value = 0
    await popovers.saveRetryPolicy()
    expect(popovers.retryPolicyError.value).toBe(
      'views.PipelineEditorView.retry_policy_warning_no_max',
    )
    expect(patchMock).not.toHaveBeenCalled()
  })

  it('rebuilds and clamps the policy from the panel inputs', async () => {
    patchMock.mockResolvedValue({ data: {} })
    const loadPipeline = vi.fn(() => Promise.resolve())
    const { popovers, saveGraphError } = setup({ loadPipeline })
    saveGraphError.value = 'old error'
    popovers.retryPolicyMode.value = 'all'
    popovers.retryPolicyMaxRetries.value = 9
    popovers.retryPolicyDelaySeconds.value = 0
    popovers.retryPolicyMultiplier.value = 0
    await popovers.saveRetryPolicy()

    expect(patchMock).toHaveBeenCalledTimes(1)
    expect(lastPatchBody().retry_policy).toEqual({
      max_retries: 5,
      backoff_schedule: { delay_seconds: 1, multiplier: 1 },
    })
    expect(loadPipeline).toHaveBeenCalledTimes(1)
    expect(popovers.retryPolicyOpen.value).toBe(false)
    expect(popovers.retryPolicySaving.value).toBe(false)
    expect(saveGraphError.value).toBeNull()
  })

  it('saves a granular policy with its events and legacy backoff', async () => {
    patchMock.mockResolvedValue({ data: {} })
    const { popovers, pipeline } = setup({
      pipeline: pipelineWith({
        retry_policy: { max_retries: 1, on: ['stall'], backoff: 7 },
      }),
    })
    popovers.syncRetryPolicyFromPipeline()
    popovers.retryPolicyDelaySeconds.value = 900
    popovers.retryPolicyMultiplier.value = 50
    await popovers.saveRetryPolicy()

    expect(lastPatchBody().retry_policy).toEqual({
      max_retries: 1,
      on: ['stall'],
      backoff: 7,
      backoff_schedule: { delay_seconds: 300, multiplier: 10 },
    })
    expect(patchMock.mock.calls[0][0]).toBe('/api/v1/pipelines/{pipeline_id}')
    expect(pipeline.value).toEqual(pipelineWith({ retry_policy: { max_retries: 1, on: ['stall'], backoff: 7 } }))
  })

  it('surfaces a save failure and clears the saving flag', async () => {
    patchMock.mockRejectedValue(new Error('boom'))
    const { popovers } = setup()
    await popovers.saveRetryPolicy()
    expect(popovers.retryPolicyError.value).toContain('views.PipelineEditorView.retry_policy_update_failed')
    expect(popovers.retryPolicyError.value).toContain('boom')
    expect(popovers.retryPolicySaving.value).toBe(false)
  })

  it('surfaces a resolved envelope error instead of treating the save as successful', async () => {
    patchMock.mockResolvedValue({ data: undefined, error: { detail: 'policy rejected' }, response: { status: 400 } })
    const loadPipeline = vi.fn(() => Promise.resolve())
    const saveGraphError = ref<string | null>('previous')
    const wrapper = mount({
      setup() {
        const popovers = usePipelineEditorPopovers({
          pipelineId: PIPELINE_ID,
          pipeline: ref<PipelineRecord | null | undefined>(null),
          selectedNodeData: ref(null),
          canUpdatePipeline: computed(() => true),
          loadPipeline,
          saveGraphError,
        })
        return { popovers }
      },
      render: () => h('div'),
    })
    const popovers = (wrapper.vm as unknown as { popovers: ReturnType<typeof usePipelineEditorPopovers> }).popovers
    await popovers.saveRetryPolicy()

    expect(popovers.retryPolicyError.value).toContain('views.PipelineEditorView.retry_policy_update_failed')
    expect(popovers.retryPolicyError.value).toContain('policy rejected')
    expect(popovers.retryPolicyOpen.value).toBe(false)
    expect(popovers.retryPolicySaving.value).toBe(false)
    expect(loadPipeline).not.toHaveBeenCalled()
    expect(saveGraphError.value).toBe('previous')
    wrapper.unmount()
  })
})

describe('usePipelineEditorPopovers autonomy panel', () => {
  it('toggles the dialog open and closed', async () => {
    const { popovers } = setup()
    popovers.toggleAutonomyPanel()
    await nextTick()
    expect(popovers.autonomyPanelOpen.value).toBe(true)
    expect(popovers.autonomyPanelStyle.value).toEqual({})

    popovers.toggleAutonomyPanel()
    expect(popovers.autonomyPanelOpen.value).toBe(false)
  })

  it('closes on Escape only while open', async () => {
    const { popovers } = setup()
    const closedEvent = new KeyboardEvent('keydown', { key: 'Escape', cancelable: true })
    popovers.onAutonomyPanelKeydown(closedEvent)
    expect(closedEvent.defaultPrevented).toBe(false)
    expect(popovers.autonomyPanelOpen.value).toBe(false)

    popovers.toggleAutonomyPanel()
    await nextTick()
    const openEvent = new KeyboardEvent('keydown', { key: 'Escape', cancelable: true })
    popovers.onAutonomyPanelKeydown(openEvent)
    expect(openEvent.defaultPrevented).toBe(true)
    expect(popovers.autonomyPanelOpen.value).toBe(false)
  })

  it('forwards Tab to the focus trap only while open', async () => {
    const { popovers } = setup({ withTriggers: true })
    await nextTick()
    const closedTab = new KeyboardEvent('keydown', { key: 'Tab', cancelable: true })
    popovers.onAutonomyPanelKeydown(closedTab)
    expect(closedTab.defaultPrevented).toBe(false)

    popovers.toggleAutonomyPanel()
    await nextTick()
    const openTab = new KeyboardEvent('keydown', { key: 'Tab', cancelable: true })
    popovers.onAutonomyPanelKeydown(openTab)
    expect(openTab.defaultPrevented).toBe(true)

    const otherKey = new KeyboardEvent('keydown', { key: 'Enter', cancelable: true })
    popovers.onAutonomyPanelKeydown(otherKey)
    expect(otherKey.defaultPrevented).toBe(false)
  })

  it('closes the panel explicitly and refetches on a change', async () => {
    const loadPipeline = vi.fn(() => Promise.resolve())
    const { popovers } = setup({ loadPipeline })
    popovers.toggleAutonomyPanel()
    await nextTick()
    popovers.closeAutonomyPanel()
    expect(popovers.autonomyPanelOpen.value).toBe(false)

    await popovers.onAutonomyChanged()
    expect(loadPipeline).toHaveBeenCalledTimes(1)
  })

  it('positions the dialog from a bound trigger', async () => {
    const { popovers } = setup({ withTriggers: true })
    await nextTick()
    popovers.toggleAutonomyPanel()
    await nextTick()
    expect(popovers.autonomyPanelOpen.value).toBe(true)
    expect(popovers.autonomyPanelStyle.value.top).toBe('4px')
    popovers.closeAutonomyPanel()
  })
})

describe('usePipelineEditorPopovers save-as dropdown', () => {
  it('toggles the menu open and closed', async () => {
    const { popovers } = setup()
    popovers.toggleSaveAsDropdown()
    await nextTick()
    expect(popovers.showSaveAsDropdown.value).toBe(true)
    expect(popovers.saveAsDropdownStyle.value).toEqual({})

    popovers.toggleSaveAsDropdown()
    await nextTick()
    expect(popovers.showSaveAsDropdown.value).toBe(false)
  })

  it('positions the menu from a bound trigger', async () => {
    const { popovers } = setup({ withTriggers: true })
    await nextTick()
    popovers.toggleSaveAsDropdown()
    await nextTick()
    expect(popovers.showSaveAsDropdown.value).toBe(true)
    expect(popovers.saveAsDropdownStyle.value.left).toBe('8px')
    expect(popovers.saveAsDropdownStyle.value.maxHeight).toBeDefined()
  })

  it('closes the menu when Escape is pressed on the document', async () => {
    const { popovers } = setup({ attachTo: document.body })

    popovers.toggleSaveAsDropdown()
    await nextTick()
    expect(popovers.showSaveAsDropdown.value).toBe(true)

    const event = new KeyboardEvent('keydown', { key: 'Escape', cancelable: true })
    document.dispatchEvent(event)
    await nextTick()
    expect(event.defaultPrevented).toBe(true)
    expect(popovers.showSaveAsDropdown.value).toBe(false)
  })

  it('keeps the menu open on a non-Escape key', async () => {
    const { popovers } = setup({ attachTo: document.body })

    popovers.toggleSaveAsDropdown()
    await nextTick()
    const event = new KeyboardEvent('keydown', { key: 'Enter', cancelable: true })
    document.dispatchEvent(event)
    await nextTick()
    expect(event.defaultPrevented).toBe(false)
    expect(popovers.showSaveAsDropdown.value).toBe(true)
  })

  it('ignores Escape once the menu has closed even before listeners detach', async () => {
    const { popovers } = setup({ attachTo: document.body })

    popovers.toggleSaveAsDropdown()
    await nextTick()
    popovers.showSaveAsDropdown.value = false
    const event = new KeyboardEvent('keydown', { key: 'Escape', cancelable: true })
    document.dispatchEvent(event)
    await nextTick()
    expect(event.defaultPrevented).toBe(false)
  })

  it('removes the document listeners when the host unmounts while open', async () => {
    const { popovers, wrapper } = setup({ attachTo: document.body })
    popovers.toggleRetryPolicy()
    popovers.toggleAutonomyPanel()
    popovers.toggleSaveAsDropdown()
    await nextTick()
    expect(popovers.retryPolicyOpen.value).toBe(true)
    expect(popovers.autonomyPanelOpen.value).toBe(true)
    expect(popovers.showSaveAsDropdown.value).toBe(true)

    const removeDocumentSpy = vi.spyOn(document, 'removeEventListener')
    const removeWindowSpy = vi.spyOn(window, 'removeEventListener')
    try {
      wrapper.unmount()
      mounted.pop()

      expect(removeDocumentSpy).toHaveBeenCalledWith('keydown', expect.any(Function))
      expect(removeDocumentSpy).toHaveBeenCalledWith('scroll', expect.any(Function), true)
      expect(removeWindowSpy).toHaveBeenCalledWith('resize', expect.any(Function))
      expect(removeDocumentSpy.mock.calls.filter(([type]) => type === 'keydown')).toHaveLength(3)
      expect(removeDocumentSpy.mock.calls.filter(([type]) => type === 'scroll')).toHaveLength(3)
      expect(removeWindowSpy.mock.calls.filter(([type]) => type === 'resize')).toHaveLength(3)

      const escape = new KeyboardEvent('keydown', { key: 'Escape', cancelable: true })
      document.dispatchEvent(escape)
      expect(escape.defaultPrevented).toBe(false)
    } finally {
      removeDocumentSpy.mockRestore()
      removeWindowSpy.mockRestore()
    }
  })
})
