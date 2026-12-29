import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, type VueWrapper } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { nextTick, defineComponent } from 'vue'
import type { components } from '../lib/api/schema'
import type { TriggerForm, TriggerFormSource } from '../composables/useTriggerForm'

type TriggerRequestBody = components['schemas']['TriggerCreate'] | components['schemas']['TriggerUpdate']

/** The request init mocked client methods observe; every call from the view passes one. */
interface ApiRequestOptions {
  params: {
    path: Record<string, string>
    query?: Record<string, unknown>
  }
  body: TriggerRequestBody
}

interface ApiMockResult {
  data?: unknown
  error?: unknown
  response?: { status: number; ok: boolean }
}

type ApiMockCall = (url: string, options: ApiRequestOptions) => Promise<ApiMockResult>
type PutMock = (
  path: string,
  body: { paused: boolean },
) => Promise<{ paused: boolean; paused_at: string | null }>

const { putMock, apiGet, apiPost, apiPut, apiDelete, getAccessTokenMock } = vi.hoisted(() => ({
  putMock: vi.fn<PutMock>(),
  apiGet: vi.fn<ApiMockCall>(),
  apiPost: vi.fn<ApiMockCall>().mockResolvedValue({ data: null, error: undefined }),
  apiPut: vi.fn<ApiMockCall>().mockResolvedValue({ data: null, error: undefined }),
  apiDelete: vi.fn<ApiMockCall>().mockResolvedValue({ error: undefined }),
  getAccessTokenMock: vi.fn<() => string | null>(),
}))

vi.mock('../lib/api/client', () => ({
  api: {
    GET: apiGet,
    POST: apiPost,
    PUT: apiPut,
    DELETE: apiDelete,
  },
  getAccessToken: getAccessTokenMock,
}))

vi.mock('../composables/useApi', () => ({
  useApi: () => ({ put: putMock, get: vi.fn(), post: vi.fn(), delete: vi.fn(), patch: vi.fn() }),
}))

vi.mock('../lib/api/schema', () => ({}))

import SettingsTriggersView from '../views/SettingsTriggersView.vue'
import { useTriggerForm } from '../composables/useTriggerForm'

const dialogStubs = ['Dialog', 'DialogContent', 'DialogDescription', 'DialogFooter', 'DialogHeader', 'DialogTitle']
const featureGateStub = { template: '<div><slot /></div>' }

function fakeJwt(orgRole: string): string {
  const header = btoa(JSON.stringify({ alg: 'HS256', typ: 'JWT' }))
  const payload = btoa(
    JSON.stringify({
      sub: 'test@example.com',
      org_id: '00000000-0000-0000-0000-000000000001',
      org_role: orgRole,
    }),
  )
  return `${header}.${payload}.signature`
}

// The Input wrapper emits numbers for `type="number"` fields while the form's
// default seed is '', so the runtime form carries either type for the spend limit.
type SettingsTriggerForm = Omit<TriggerForm, 'daily_spend_limit'> & {
  daily_spend_limit: string | number
}

/** The `<script setup>` bindings the tests drive directly through `wrapper.vm`. */
interface SettingsTriggersViewSetup {
  form: SettingsTriggerForm
  defaultForm: SettingsTriggerForm
  formError: string | null
  dialogOpen: boolean
  editingId: string | null
  editingType: string
  deleteDialogOpen: boolean
  saveTrigger: () => Promise<void>
  deleteTrigger: () => Promise<void>
  confirmDelete: (trigger: TriggerFormSource) => void
  openEditDialog: (trigger: TriggerFormSource) => void
  outcomeBadgeClass: (classification: string | null | undefined) => string
}

function isStringOrNull(value: unknown): value is string | null {
  return value === null || typeof value === 'string'
}

function isSettingsTriggersViewSetup(value: unknown): value is SettingsTriggersViewSetup {
  if (typeof value !== 'object' || value === null) return false
  return (
    'form' in value &&
    typeof value.form === 'object' &&
    value.form !== null &&
    'defaultForm' in value &&
    typeof value.defaultForm === 'object' &&
    value.defaultForm !== null &&
    'formError' in value &&
    isStringOrNull(value.formError) &&
    'dialogOpen' in value &&
    typeof value.dialogOpen === 'boolean' &&
    'editingId' in value &&
    isStringOrNull(value.editingId) &&
    'editingType' in value &&
    typeof value.editingType === 'string' &&
    'deleteDialogOpen' in value &&
    typeof value.deleteDialogOpen === 'boolean' &&
    'saveTrigger' in value &&
    typeof value.saveTrigger === 'function' &&
    'deleteTrigger' in value &&
    typeof value.deleteTrigger === 'function' &&
    'confirmDelete' in value &&
    typeof value.confirmDelete === 'function' &&
    'openEditDialog' in value &&
    typeof value.openEditDialog === 'function' &&
    'outcomeBadgeClass' in value &&
    typeof value.outcomeBadgeClass === 'function'
  )
}

function setupVm(wrapper: VueWrapper): SettingsTriggersViewSetup {
  const vm: unknown = wrapper.vm
  if (!isSettingsTriggersViewSetup(vm)) {
    throw new Error('SettingsTriggersView wrapper is missing an expected setup binding')
  }
  return vm
}

function mountView(token: string, listData: Record<string, unknown>) {
  ;apiGet.mockResolvedValue({ data: listData, error: undefined })
  ;getAccessTokenMock.mockReturnValue(token)
  return mount(SettingsTriggersView, {
    global: { stubs: { ...dialogStubs.reduce((a, k) => ({ ...a, [k]: true }), {}), FeatureGate: featureGateStub } },
  })
}

async function flush() {
  await nextTick()
  await nextTick()
  await nextTick()
}

const baseListData = { items: [], total: 0, page: 1, page_size: 100 }

describe('SettingsTriggersView — viewer read-only actions', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.clearAllMocks()
  })

  it('hides mutation actions and exposes trigger details for viewers', async () => {
    const wrapper = mountView(fakeJwt('viewer'), {
      items: [{
        id: 'trigger-1',
        pipeline_id: 'pipeline-1',
        name: 'PR opened',
        trigger_type: 'webhook',
        active: true,
        config_json: { events: ['pull_request'] },
      }],
      total: 1,
      page: 1,
      page_size: 100,
    })
    await flush()

    expect(wrapper.find('[data-testid="settings-triggers-create"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="settings-triggers-toggle"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="table-action-edit"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="table-action-delete"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="table-action-details"]').exists()).toBe(true)

    await wrapper.find('[data-testid="table-action-details"]').trigger('click')
    await flush()
    expect(wrapper.find('[data-testid="settings-triggers-details-dialog"]').exists()).toBe(true)
    expect(wrapper.text()).toContain('PR opened')
    expect(apiPut).not.toHaveBeenCalled()
    expect(apiDelete).not.toHaveBeenCalled()
  })

  it('renders the details body and config for both present and absent config_json', async () => {
    ;apiGet.mockResolvedValue({
      data: {
        items: [
          {
            id: 'trigger-1',
            pipeline_id: 'pipeline-1',
            name: 'PR opened',
            trigger_type: 'webhook',
            active: true,
            config_json: { events: ['pull_request'] },
          },
          {
            id: 'trigger-2',
            pipeline_id: 'pipeline-1',
            name: 'Cron trigger',
            trigger_type: 'cron',
            active: false,
          },
        ],
        total: 2,
        page: 1,
        page_size: 100,
      },
      error: undefined,
    })
    ;getAccessTokenMock.mockReturnValue(fakeJwt('viewer'))
    const wrapper = mount(SettingsTriggersView, {
      global: {
        renderStubDefaultSlot: true,
        stubs: { ...dialogStubs.reduce((a, k) => ({ ...a, [k]: true }), {}), FeatureGate: featureGateStub },
      },
    })
    await flush()

    const detailsButtons = wrapper.findAll('[data-testid="table-action-details"]')
    expect(detailsButtons).toHaveLength(2)

    await detailsButtons[0].trigger('click')
    await flush()
    expect(wrapper.text()).toContain('"events"')

    await detailsButtons[1].trigger('click')
    await flush()
    expect(wrapper.text()).toContain('Cron trigger')
  })
})

describe('SettingsTriggersView — org-wide trigger pause', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.clearAllMocks()
    putMock.mockResolvedValue({ paused: true, paused_at: null })
  })

  it('admin: renders the pause toggle, PUT fires only on toggle click, UI reflects response', async () => {
    const wrapper = mountView(fakeJwt('admin'), { ...baseListData, triggers_paused: false, paused_at: null })
    await flush()

    // Toggle present, banner hidden while not paused.
    expect(wrapper.find('[data-testid="settings-triggers-pause-all"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="settings-triggers-paused-banner"]').exists()).toBe(false)
    expect(putMock).not.toHaveBeenCalled()

    // Clicking the toggle PUTs the new value (not paused -> paused: true).
    await wrapper.find('[data-testid="settings-triggers-pause-all"]').trigger('click')
    await flush()
    expect(putMock).toHaveBeenCalledTimes(1)
    const [path, body] = putMock.mock.calls[0]
    expect(path).toContain('/api/v1/admin/orgs/')
    expect(path).toContain('/triggers/pause')
    expect(body).toEqual({ paused: true })

    // UI reflects the response (banner now shown).
    expect(wrapper.find('[data-testid="settings-triggers-paused-banner"]').exists()).toBe(true)
  })

  it('A11Y: banner announces status (aria-live) and toggle exposes aria-pressed', async () => {
    const wrapper = mountView(fakeJwt('admin'), { ...baseListData, triggers_paused: true, paused_at: '2026-08-04T00:00:00Z' })
    await flush()

    const banner = wrapper.find('[data-testid="settings-triggers-paused-banner"]')
    expect(banner.exists()).toBe(true)
    expect(banner.attributes('aria-live')).toBe('polite')

    const toggle = wrapper.find('[data-testid="settings-triggers-pause-all"]')
    expect(toggle.exists()).toBe(true)
    expect(toggle.attributes('aria-pressed')).toBe('true')
  })

  it('STATE-1: failed toggle surfaces an inline pause error without clobbering the loaded list', async () => {
    putMock.mockRejectedValue(new Error('network down'))
    const wrapper = mountView(fakeJwt('admin'), {
      ...baseListData,
      items: [{ id: 't1', pipeline_id: 'p1', name: 'fixture-trigger', trigger_type: 'webhook', active: true, config_json: {} }],
      triggers_paused: false,
      paused_at: null,
    })
    await flush()

    expect(wrapper.find('[data-testid="settings-triggers-pause-error"]').exists()).toBe(false)

    await wrapper.find('[data-testid="settings-triggers-pause-all"]').trigger('click')
    await flush()

    const inlineError = wrapper.find('[data-testid="settings-triggers-pause-error"]')
    expect(inlineError.exists()).toBe(true)
    expect(inlineError.text()).toContain('Failed to update trigger pause state')
    expect(inlineError.attributes('role')).toBe('alert')

    expect(wrapper.find('[data-testid="settings-triggers-pause-all"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="settings-triggers-paused-banner"]').exists()).toBe(false)
  })

  it('admin: banner shows when already paused and the button resumes (PUT paused: false)', async () => {
    const wrapper = mountView(fakeJwt('admin'), { ...baseListData, triggers_paused: true, paused_at: '2026-08-04T00:00:00Z' })
    await flush()

    expect(wrapper.find('[data-testid="settings-triggers-paused-banner"]').exists()).toBe(true)
    expect(putMock).not.toHaveBeenCalled()

    await wrapper.find('[data-testid="settings-triggers-pause-all"]').trigger('click')
    await flush()
    const [path, body] = putMock.mock.calls[0]
    expect(path).toContain('/triggers/pause')
    expect(body).toEqual({ paused: false })
  })

  it('non-admin: banner renders but toggle is absent and no PUT fires on mount', async () => {
    const wrapper = mountView(fakeJwt('viewer'), { ...baseListData, triggers_paused: true, paused_at: null })
    await flush()

    expect(wrapper.find('[data-testid="settings-triggers-paused-banner"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="settings-triggers-pause-all"]').exists()).toBe(false)
    expect(putMock).not.toHaveBeenCalled()
  })

  it('banner shows when the list GET returns triggers_paused: true and hides when false', async () => {
    const paused = mountView(fakeJwt('admin'), { ...baseListData, triggers_paused: true, paused_at: null })
    await flush()
    expect(paused.find('[data-testid="settings-triggers-paused-banner"]').exists()).toBe(true)

    const resumed = mountView(fakeJwt('admin'), { ...baseListData, triggers_paused: false, paused_at: null })
    await flush()
    expect(resumed.find('[data-testid="settings-triggers-paused-banner"]').exists()).toBe(false)
  })
})

describe('SettingsTriggersView', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.clearAllMocks()
  })

  it('renders without crashing', async () => {
    const wrapper = mountView(fakeJwt('admin'), baseListData)
    await flush()
    expect(wrapper.exists()).toBe(true)
    expect(wrapper.text()).toContain('Triggers')
  })

  // STATE-3 (ux-conformance): the list page renders a determinate table
  // skeleton, NOT an indeterminate spinner. The old assertion pinned
  // `.animate-spin`, which the criterion forbids for a list/table page.
  it('renders a table skeleton (not an indeterminate spinner) while loading', async () => {
    ;    apiGet.mockReturnValue(new Promise<ApiMockResult>(() => {}))

    const wrapper = mount(SettingsTriggersView, {
      global: { stubs: { ...dialogStubs.reduce((a, k) => ({ ...a, [k]: true }), {}), FeatureGate: featureGateStub } },
    })
    await nextTick()
    expect(wrapper.find('[data-testid="settings-triggers-loading"]').exists()).toBe(true)
    expect(wrapper.find('.animate-spin').exists()).toBe(false)
    expect(wrapper.find('.animate-pulse').exists()).toBe(true)
  })

  it('FAR-169: rejects a polling interval below 60 client-side without calling the API', async () => {
    const wrapper = mountView(fakeJwt('admin'), baseListData)
    await flush()
    const vm = setupVm(wrapper)
    vm.form = { ...vm.defaultForm, name: 'my-trigger', pipeline_id: 'p1', trigger_type: 'polling', poll_interval: 30 }
    await vm.saveTrigger()
    await flush()
    expect(vm.formError).toContain('at least 60')
    expect(apiPost).not.toHaveBeenCalled()
  })

  it('FAR-169: polling interval input enforces a 60s floor (min=60) with the cadence hint', async () => {
    ;apiGet.mockResolvedValue({ data: baseListData, error: undefined })
    ;getAccessTokenMock.mockReturnValue(fakeJwt('admin'))
    const wrapper = mount(SettingsTriggersView, {
      global: {
        stubs: {
          ...dialogStubs.reduce((a, k) => ({ ...a, [k]: true }), {}),
          FeatureGate: featureGateStub,
          FormDialog: { template: '<div><slot /></div>' },
        },
      },
    })
    await flush()
    const vm = setupVm(wrapper)
    vm.form = { ...vm.defaultForm, name: 'my-trigger', pipeline_id: 'p1', trigger_type: 'polling' }
    await nextTick()

    const input = wrapper.find('[data-testid="settings-triggers-form-polling-interval"]')
    expect(input.exists()).toBe(true)
    expect(input.attributes('min')).toBe('60')
    expect(wrapper.text()).toContain('Minimum 60 seconds')
  })

  it('renders webhook and cron JSON placeholders without i18n message-compile errors', async () => {
    ;apiGet.mockResolvedValue({ data: baseListData, error: undefined })
    ;getAccessTokenMock.mockReturnValue(fakeJwt('admin'))
    const wrapper = mount(SettingsTriggersView, {
      global: {
        stubs: {
          ...dialogStubs.reduce((a, k) => ({ ...a, [k]: true }), {}),
          FeatureGate: featureGateStub,
          FormDialog: { template: '<div><slot /></div>' },
        },
      },
    })
    await flush()
    const vm = setupVm(wrapper)

    vm.form = { ...vm.defaultForm, name: 'my-trigger', pipeline_id: 'p1', trigger_type: 'webhook' }
    await nextTick()
    const headers = wrapper.find('[data-testid="settings-triggers-form-webhook-headers"]')
    expect(headers.attributes('placeholder')).toContain('X-Custom-Header')

    vm.form = { ...vm.defaultForm, name: 'my-trigger', pipeline_id: 'p1', trigger_type: 'cron' }
    await nextTick()
    const tpl = wrapper.find('[data-testid="settings-triggers-form-cron-input"]')
    expect(tpl.attributes('placeholder')).toContain('"key"')
  })
})

describe('SettingsTriggersView — ongoing trigger (FAR-158)', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.clearAllMocks()
  })

  const ongoingTrigger = {
    id: 'trig-ongoing-1',
    pipeline_id: 'p1',
    name: 'fixture-trigger',
    trigger_type: 'ongoing',
    active: true,
    max_concurrent_runs: 4,
    daily_spend_limit: 50,
    config_json: { scan_interval_seconds: 300, input_template: { topic: 'security' } },
  }

  // The ``true`` dialog stubs do not render their default slot; the ongoing
  // form lives inside the FormDialog, so use slot-rendering stubs here.
  const slotStub = { template: '<div><slot /></div>' }
  const slotStubs = {
    Dialog: slotStub,
    DialogContent: slotStub,
    DialogDescription: slotStub,
    DialogFooter: slotStub,
    DialogHeader: slotStub,
    DialogTitle: slotStub,
    FeatureGate: featureGateStub,
  }

  function mountWithApi(token: string, listData: Record<string, unknown>) {
    ;apiGet.mockImplementation((url: string) => {
      if (url.includes('/pipelines')) {
        return Promise.resolve({ data: { items: [{ id: 'p1', name: 'P1 Pipeline' }], total: 1 }, error: undefined })
      }
      return Promise.resolve({ data: listData, error: undefined })
    })
    ;apiPost.mockResolvedValue({ data: null, error: undefined })
    ;apiPut.mockResolvedValue({ data: null, error: undefined })
    ;getAccessTokenMock.mockReturnValue(token)
    return mount(SettingsTriggersView, { global: { stubs: slotStubs } })
  }

  it('create: POST body carries exact snake_case keys for the ongoing form', async () => {
    const wrapper = mountWithApi(fakeJwt('admin'), { ...baseListData, triggers_paused: false, paused_at: null })
    await flush()

    await wrapper.find('[data-testid="settings-triggers-create"]').trigger('click')
    await flush()

    // Select 'ongoing' in the type dropdown (setupState-backed form binding).
    ;setupVm(wrapper).form.trigger_type = 'ongoing'
    ;setupVm(wrapper).form.pipeline_id = 'p1'
    ;setupVm(wrapper).form.name = 'my-trigger'
    await flush()

    // The ongoing form controls are rendered and carry the expected testids.
    expect(wrapper.find('[data-testid="settings-triggers-form-ongoing-target"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="settings-triggers-form-ongoing-interval"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="settings-triggers-form-ongoing-template"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="settings-triggers-form-ongoing-spend"]').exists()).toBe(true)

    await wrapper.find('[data-testid="settings-triggers-form-ongoing-target"]').setValue(3)
    await wrapper.find('[data-testid="settings-triggers-form-ongoing-interval"]').setValue(120)
    await wrapper.find('[data-testid="settings-triggers-form-ongoing-template"]').setValue('{"topic": "security"}')
    await wrapper.find('[data-testid="settings-triggers-form-ongoing-spend"]').setValue(25)
    await flush()

    await wrapper.find('form').trigger('submit')
    await flush()

    expect(apiPost).toHaveBeenCalledTimes(1)
    const [url, options] = apiPost.mock.calls[0]
    expect(url).toBe('/api/v1/pipelines/{pipeline_id}/triggers')
    expect(options.body).toEqual({
      name: 'my-trigger',
      trigger_type: 'ongoing',
      active: true,
      config_json: { scan_interval_seconds: 120, input_template: { topic: 'security' } },
      max_concurrent_runs: 3,
      daily_spend_limit: 25,
    })
  })

  it('create: saving without a daily spend limit shows a form error and no POST fires', async () => {
    const wrapper = mountWithApi(fakeJwt('admin'), { ...baseListData, triggers_paused: false, paused_at: null })
    await flush()

    await wrapper.find('[data-testid="settings-triggers-create"]').trigger('click')
    await flush()
    ;setupVm(wrapper).form.trigger_type = 'ongoing'
    ;setupVm(wrapper).form.pipeline_id = 'p1'
    ;setupVm(wrapper).form.name = 'my-trigger'
    await flush()

    await wrapper.find('[data-testid="settings-triggers-form-ongoing-target"]').setValue(3)
    await wrapper.find('[data-testid="settings-triggers-form-ongoing-interval"]').setValue(120)
    await flush()

    await wrapper.find('form').trigger('submit')
    await flush()

    expect(apiPost).not.toHaveBeenCalled()
    // Assert the error text itself: `.text-destructive` also matches the
    // required-field asterisk in the Field label, so it proved nothing.
    expect(wrapper.text()).toContain('A daily spend limit is required for ongoing triggers.')
  })

  it('edit: the form pre-fills target / interval / spend from the loaded ongoing trigger', async () => {
    const wrapper = mountWithApi(fakeJwt('admin'), { ...baseListData, items: [ongoingTrigger] })
    await flush()

    ;setupVm(wrapper).openEditDialog(ongoingTrigger)
    await flush()

    const target = wrapper.find('[data-testid="settings-triggers-form-ongoing-target"]')
    const interval = wrapper.find('[data-testid="settings-triggers-form-ongoing-interval"]')
    const spend = wrapper.find('[data-testid="settings-triggers-form-ongoing-spend"]')
    expect(target.exists()).toBe(true)
    expect((target.element as HTMLInputElement).value).toBe('4')
    expect((interval.element as HTMLInputElement).value).toBe('300')
    expect((spend.element as HTMLInputElement).value).toBe('50')
  })

  it('edit: PUT preserves existing config keys (merge, never wipe)', async () => {
    const wrapper = mountWithApi(fakeJwt('admin'), { ...baseListData, items: [ongoingTrigger] })
    await flush()

    ;setupVm(wrapper).openEditDialog(ongoingTrigger)
    await flush()
    await wrapper.find('form').trigger('submit')
    await flush()

    expect(apiPut).toHaveBeenCalledTimes(1)
    const [url, options] = apiPut.mock.calls[0]
    expect(url).toBe('/api/v1/triggers/{trigger_id}')
    expect(options.body.name).toBe('fixture-trigger')
    expect(options.body.max_concurrent_runs).toBe(4)
    expect(options.body.daily_spend_limit).toBe('50')
    expect(options.body.config_json?.scan_interval_seconds).toBe(300)
    expect(options.body.config_json?.input_template).toEqual({ topic: 'security' })
  })
})

describe('SettingsTriggersView — FAR-191 streak surfacing + operator re-enable', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.clearAllMocks()
  })

  const streakStatus = (over: Record<string, unknown> = {}) => ({
    enabled: true,
    streak: 3,
    threshold: 5,
    state: 'ok',
    deactivated_reason: null,
    last_outcomes: [],
    ...over,
  })

  const ongoing = (over: Record<string, unknown> = {}) => ({
    id: 'trig-ongoing-1',
    pipeline_id: 'p1',
    name: 'fixture-trigger',
    trigger_type: 'ongoing',
    active: true,
    max_concurrent_runs: 4,
    daily_spend_limit: 50,
    config_json: { scan_interval_seconds: 300, input_template: { topic: 'security' } },
    streak_status: streakStatus(),
    ...over,
  })

  const deactivated = (over: Record<string, unknown> = {}) =>
    ongoing({
      active: false,
      streak_status: streakStatus({ streak: 5, state: 'deactivated', deactivated_reason: 'no_delivery_streak' }),
      ...over,
    })

  // FAR-1405: the streak engine also covers `cron` (backend STREAK_TRIGGER_TYPES
  // = ("ongoing", "cron")), so the badge must render for it too.
  const cron = (over: Record<string, unknown> = {}) => ({
    id: 'trig-cron-1',
    pipeline_id: 'p1',
    name: 'fixture-trigger',
    trigger_type: 'cron',
    active: true,
    cron_expression: '0 * * * *',
    cron_timezone: 'UTC',
    config_json: {},
    streak_status: streakStatus(),
    ...over,
  })

  it('shows the x/N streak badge for an enabled ongoing trigger', async () => {
    const wrapper = mountView(fakeJwt('admin'), { ...baseListData, items: [ongoing()] })
    await flush()

    const badge = wrapper.find('[data-testid="settings-triggers-streak"]')
    expect(badge.exists()).toBe(true)
    expect(badge.text()).toContain('3/5')
  })

  it('FAR-1405: shows the x/N streak badge for an enabled cron trigger, with no deactivated wording', async () => {
    // FAR-1387: the backend returns REAL streak_status for cron. A cron trip
    // notifies — it does NOT auto-deactivate by default — so the payload is
    // state 'ok' / deactivated_reason null and the badge must read
    // "No-delivery streak x/N" with no "Deactivated" badge and no re-enable.
    const wrapper = mountView(fakeJwt('admin'), {
      ...baseListData,
      items: [cron({ streak_status: streakStatus({ streak: 3, threshold: 5, state: 'ok', deactivated_reason: null }) })],
    })
    await flush()

    const badge = wrapper.find('[data-testid="settings-triggers-streak"]')
    expect(badge.exists()).toBe(true)
    expect(badge.text()).toContain('No-delivery streak 3/5')
    // The badge conveys dynamic status, so it is a status region (WCAG 4.1.3).
    // `<output>` carries the implicit status role (Sonar Web:S6819 prefers the
    // native element), so assert the native carrier and that no explicit role
    // is layered on top of it.
    expect(badge.element.tagName).toBe('OUTPUT')
    expect(badge.attributes('role')).toBeUndefined()
    expect(badge.attributes('aria-live')).toBe('polite')
    // "Deactivated" is state-driven: a notify-only cron trip never says it.
    expect(wrapper.find('[data-testid="settings-triggers-deactivated-badge"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="settings-triggers-reenable"]').exists()).toBe(false)
  })

  it('FAR-2274: a cron streak made only of no_work outcomes is neutral, not red', async () => {
    const outcomes = Array.from({ length: 5 }, (_, i) => ({ run_id: `r${i}`, classification: 'no_delivery', reason: 'no_work' }))
    const wrapper = mountView(fakeJwt('admin'), {
      ...baseListData,
      items: [cron({ streak_status: streakStatus({ streak: 191, threshold: 5, state: 'ok', deactivated_reason: null, last_outcomes: outcomes }) })],
    })
    await flush()

    const badge = wrapper.find('[data-testid="settings-triggers-streak"]')
    expect(badge.text()).toContain('No-delivery streak 191/5')
    expect(badge.classes()).toContain('text-muted-foreground')
    expect(badge.classes()).not.toContain('text-destructive-text')
  })

  it('FAR-2274: a streak with any genuine failure outcome stays red', async () => {
    const outcomes = [
      { run_id: 'r1', classification: 'no_delivery', reason: 'no_work' },
      { run_id: 'r2', classification: 'no_delivery', reason: 'source_error' },
    ]
    const wrapper = mountView(fakeJwt('admin'), {
      ...baseListData,
      items: [cron({ streak_status: streakStatus({ streak: 5, threshold: 5, state: 'ok', deactivated_reason: null, last_outcomes: outcomes }) })],
    })
    await flush()

    const badge = wrapper.find('[data-testid="settings-triggers-streak"]')
    expect(badge.classes()).toContain('text-destructive-text')
  })

  it('FAR-1405: a cron streak AT threshold stays active — red tier, still no deactivated wording', async () => {
    const wrapper = mountView(fakeJwt('admin'), {
      ...baseListData,
      items: [cron({ streak_status: streakStatus({ streak: 5, threshold: 5, state: 'ok', deactivated_reason: null }) })],
    })
    await flush()

    const badge = wrapper.find('[data-testid="settings-triggers-streak"]')
    expect(badge.exists()).toBe(true)
    expect(badge.text()).toContain('No-delivery streak 5/5')
    expect(badge.classes()).toContain('text-destructive-text')
    expect(wrapper.find('[data-testid="settings-triggers-deactivated-badge"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="settings-triggers-reenable"]').exists()).toBe(false)
  })

  it('FAR-1405: an opt-in auto-deactivated cron DOES show the deactivated badge + re-enable (state, not type)', async () => {
    // Cron auto-deactivation is opt-in (config_json no_delivery_auto_deactivate);
    // when it happens the backend reports state 'deactivated' + a reason, and
    // the state-driven badge/re-enable must appear for cron exactly as for ongoing.
    const wrapper = mountView(fakeJwt('admin'), {
      ...baseListData,
      items: [
        cron({
          active: false,
          streak_status: streakStatus({ streak: 5, state: 'deactivated', deactivated_reason: 'no_delivery_streak' }),
        }),
      ],
    })
    await flush()

    const badge = wrapper.find('[data-testid="settings-triggers-deactivated-badge"]')
    expect(badge.exists()).toBe(true)
    expect(badge.attributes('aria-live')).toBe('polite')
    expect(badge.text()).toContain('Deactivated')
    expect(wrapper.find('[data-testid="settings-triggers-reenable"]').exists()).toBe(true)
    // The streak badge still renders alongside it (it still shows the streak).
    expect(wrapper.find('[data-testid="settings-triggers-streak"]').exists()).toBe(true)
  })

  it('FAR-1405: the covered-set gate keeps the badge off an uncovered trigger type', async () => {
    const wrapper = mountView(fakeJwt('admin'), {
      ...baseListData,
      items: [
        { id: 't-webhook', pipeline_id: 'p1', name: 'fixture-trigger', trigger_type: 'webhook', active: true, config_json: {}, streak_status: streakStatus() },
        { id: 't-polling', pipeline_id: 'p1', name: 'fixture-trigger', trigger_type: 'polling', active: true, config_json: {}, streak_status: streakStatus() },
      ],
    })
    await flush()

    expect(wrapper.findAll('[data-testid="settings-triggers-streak"]')).toHaveLength(0)
  })

  it('does not show a streak badge when the payload has no streak_status (legacy row) or the engine is disabled', async () => {
    const wrapper = mountView(fakeJwt('admin'), {
      ...baseListData,
      items: [
        // A cron row from a pre-FAR-1387 cached/stale payload: no streak_status
        // key at all. Covered type + enabled engine is what renders the badge,
        // so an absent status must not (and must not crash).
        { id: 't-cron', pipeline_id: 'p1', name: 'fixture-trigger', trigger_type: 'cron', active: true, config_json: {} },
        ongoing({ streak_status: { enabled: false, streak: 0, threshold: 5, state: 'unconfigured', deactivated_reason: null, last_outcomes: [] } }),
      ],
    })
    await flush()

    expect(wrapper.findAll('[data-testid="settings-triggers-streak"]')).toHaveLength(0)
  })

  it('warns when the streak approaches the deactivation threshold', async () => {
    const wrapper = mountView(fakeJwt('admin'), {
      ...baseListData,
      items: [ongoing({ streak_status: streakStatus({ streak: 4, state: 'ok' }) })],
    })
    await flush()

    const badge = wrapper.find('[data-testid="settings-triggers-streak"]')
    expect(badge.exists()).toBe(true)
    expect(badge.classes()).toContain('text-warning-text')
  })

  it('shows the deactivated badge with reason (a11y: aria-live) for a deactivated ongoing trigger', async () => {
    const wrapper = mountView(fakeJwt('admin'), { ...baseListData, items: [deactivated()] })
    await flush()

    const badge = wrapper.find('[data-testid="settings-triggers-deactivated-badge"]')
    expect(badge.exists()).toBe(true)
    expect(badge.attributes('aria-live')).toBe('polite')
    expect(badge.text()).toContain('Deactivated')
  })

  it('operator sees the re-enable button for a deactivated ongoing trigger and it toggles back on', async () => {
    const wrapper = mountView(fakeJwt('admin'), { ...baseListData, items: [deactivated()] })
    await flush()

    const btn = wrapper.find('[data-testid="settings-triggers-reenable"]')
    expect(btn.exists()).toBe(true)
    await btn.trigger('click')
    await flush()

    expect(apiPost).toHaveBeenCalledTimes(1)
    const [url, options] = apiPost.mock.calls[0]
    expect(url).toBe('/api/v1/triggers/{trigger_id}/toggle')
    expect(options.params.path.trigger_id).toBe('trig-ongoing-1')
  })

  it('non-operator (viewer) does NOT see the re-enable button for a deactivated ongoing trigger', async () => {
    const wrapper = mountView(fakeJwt('viewer'), { ...baseListData, items: [deactivated()] })
    await flush()

    expect(wrapper.find('[data-testid="settings-triggers-reenable"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="settings-triggers-deactivated-badge"]').exists()).toBe(true)
  })

  it('shows the last-N outcomes in an expandable detail', async () => {
    const wrapper = mountView(fakeJwt('admin'), {
      ...baseListData,
      items: [
        ongoing({
          streak_status: streakStatus({
            streak: 2,
            last_outcomes: [
              { run_id: 'r1', classification: 'no_delivery', reason: 'no_work', completed_at: '2026-08-01T00:00:00Z' },
              { run_id: 'r2', classification: 'delivered', reason: 'pr_merged', completed_at: '2026-08-01T01:00:00Z' },
            ],
          }),
        }),
      ],
    })
    await flush()

    const toggle = wrapper.find('[data-testid="settings-triggers-outcomes-toggle"]')
    expect(toggle.exists()).toBe(true)
    expect(toggle.attributes('aria-expanded')).toBe('false')

    await toggle.trigger('click')
    await flush()

    expect(toggle.attributes('aria-expanded')).toBe('true')
    expect(wrapper.text()).toContain('no_work')
    expect(wrapper.text()).toContain('pr_merged')
  })

  it('renders a neutral outcome badge for non-delivered, non-no-delivery classifications', async () => {
    const wrapper = mountView(fakeJwt('admin'), {
      ...baseListData,
      items: [
        ongoing({
          streak_status: streakStatus({
            streak: 2,
            last_outcomes: [
              { run_id: 'r1', classification: 'excluded', reason: 'gate_skip', completed_at: '2026-08-01T00:00:00Z' },
              { run_id: 'r2', classification: 'unclassified', reason: 'unknown', completed_at: '2026-08-01T01:00:00Z' },
            ],
          }),
        }),
      ],
    })
    await flush()

    await wrapper.find('[data-testid="settings-triggers-outcomes-toggle"]').trigger('click')
    await flush()

    expect(wrapper.text()).toContain('gate_skip')
    expect(wrapper.text()).toContain('unknown')
  })

  it('FAR-1373/FAR-1388: renders a visible qualifier for an agent-reported outcome', async () => {
    const wrapper = mountView(fakeJwt('admin'), {
      ...baseListData,
      items: [
        ongoing({
          streak_status: streakStatus({
            streak: 1,
            last_outcomes: [
              {
                run_id: 'r1',
                classification: 'delivered',
                reason: 'pr_merged',
                completed_at: '2026-08-01T00:00:00Z',
                delivery_confidence: 'agent_reported',
              },
            ],
          }),
        }),
      ],
    })
    await flush()

    await wrapper.find('[data-testid="settings-triggers-outcomes-toggle"]').trigger('click')
    await flush()

    const qualifier = wrapper.find('.outcome-confidence')
    expect(qualifier.exists()).toBe(true)
    expect(qualifier.text()).toContain('Agent-reported')
    // Not tooltip-only: the qualifier text is visible in the DOM, and the full
    // explanation is carried by aria-label + title. role="note" is what makes
    // that aria-label reach assistive tech — a bare span has the implicit
    // `generic` role, whose author-provided name is ignored.
    expect(qualifier.attributes('role')).toBe('note')
    const detail = "This delivery verdict is agent-reported from the run's own output. It has not been verified against a source of truth."
    expect(qualifier.attributes('aria-label')).toBe(detail)
    expect(qualifier.attributes('title')).toBe(detail)
  })

  it('FAR-1388: renders the qualifier for the pre-rename legacy alias value', async () => {
    // Records persisted BEFORE FAR-1388's `self_reported` -> `agent_reported`
    // rename carry the old value and nothing backfills them. The chip must
    // still render for those rows — the alias exists precisely so a stored
    // pre-rename value never silently loses its qualifier (the silent-loss
    // failure this feature exists to prevent).
    const wrapper = mountView(fakeJwt('admin'), {
      ...baseListData,
      items: [
        ongoing({
          streak_status: streakStatus({
            streak: 1,
            last_outcomes: [
              {
                run_id: 'r1',
                classification: 'delivered',
                reason: 'pr_merged',
                completed_at: '2026-08-01T00:00:00Z',
                delivery_confidence: 'self_reported',
              },
            ],
          }),
        }),
      ],
    })
    await flush()

    await wrapper.find('[data-testid="settings-triggers-outcomes-toggle"]').trigger('click')
    await flush()

    const qualifier = wrapper.find('.outcome-confidence')
    expect(qualifier.exists()).toBe(true)
    expect(qualifier.text()).toContain('Agent-reported')
    // The alias renders the CURRENT copy, not the pre-rename wording.
    expect(wrapper.text()).not.toContain('Self-reported')
  })

  it('FAR-1373: renders NO qualifier for a non-agent-reported confidence', async () => {
    const wrapper = mountView(fakeJwt('admin'), {
      ...baseListData,
      items: [
        ongoing({
          streak_status: streakStatus({
            streak: 1,
            last_outcomes: [
              {
                run_id: 'r1',
                classification: 'delivered',
                reason: 'pr_merged',
                completed_at: '2026-08-01T00:00:00Z',
                delivery_confidence: 'verified',
              },
            ],
          }),
        }),
      ],
    })
    await flush()

    await wrapper.find('[data-testid="settings-triggers-outcomes-toggle"]').trigger('click')
    await flush()

    // A verified verdict needs no qualifier. Guards against regressing to a
    // truthy check (v-if="o.delivery_confidence"), which would render the chip
    // for EVERY non-empty confidence value.
    expect(wrapper.find('[role="note"]').exists()).toBe(false)
    expect(wrapper.text()).not.toContain('Agent-reported')
    expect(wrapper.text()).toContain('pr_merged')
  })

  it('FAR-1373: renders NO qualifier on a non-positive verdict even when confidence is agent_reported', async () => {
    const wrapper = mountView(fakeJwt('admin'), {
      ...baseListData,
      items: [
        ongoing({
          streak_status: streakStatus({
            streak: 1,
            last_outcomes: [
              {
                run_id: 'r1',
                classification: 'no_delivery',
                reason: 'no_work',
                completed_at: '2026-08-01T00:00:00Z',
                delivery_confidence: 'agent_reported',
              },
            ],
          }),
        }),
      ],
    })
    await flush()

    await wrapper.find('[data-testid="settings-triggers-outcomes-toggle"]').trigger('click')
    await flush()

    // The record defaults delivery_confidence to agent_reported on every row,
    // so an "Agent-reported" chip beside "No delivery" would be nonsense: a
    // no-delivery row makes no positive claim about the world.
    expect(wrapper.text()).toContain('no_work')
    expect(wrapper.find('[role="note"]').exists()).toBe(false)
    expect(wrapper.text()).not.toContain('Agent-reported')
  })

  it('FAR-1373: renders NO qualifier for an outcome without delivery_confidence (legacy record)', async () => {
    const wrapper = mountView(fakeJwt('admin'), {
      ...baseListData,
      items: [
        ongoing({
          streak_status: streakStatus({
            streak: 1,
            last_outcomes: [
              {
                run_id: 'r1',
                classification: 'delivered',
                reason: 'pr_merged',
                completed_at: '2026-08-01T00:00:00Z',
                // legacy six-key record: no delivery_confidence at all
              },
            ],
          }),
        }),
      ],
    })
    await flush()

    await wrapper.find('[data-testid="settings-triggers-outcomes-toggle"]').trigger('click')
    await flush()

    // The outcome row itself still renders (badge + reason + timestamp) ...
    expect(wrapper.text()).toContain('pr_merged')
    // ... but no confidence qualifier: an unknown confidence must never read
    // as verified (or as any other asserted state).
    expect(wrapper.find('.outcome-confidence').exists()).toBe(false)
  })

  it('FAR-1373: renders NO qualifier when delivery_confidence is explicitly null', async () => {
    const wrapper = mountView(fakeJwt('admin'), {
      ...baseListData,
      items: [
        ongoing({
          streak_status: streakStatus({
            streak: 1,
            last_outcomes: [
              {
                run_id: 'r1',
                classification: 'delivered',
                reason: 'pr_merged',
                completed_at: '2026-08-01T00:00:00Z',
                delivery_confidence: null,
              },
            ],
          }),
        }),
      ],
    })
    await flush()

    await wrapper.find('[data-testid="settings-triggers-outcomes-toggle"]').trigger('click')
    await flush()

    expect(wrapper.find('.outcome-confidence').exists()).toBe(false)
  })

  it('FIX 4: a failed toggle shows an inline row error without wiping the loaded list', async () => {
    ;apiPost.mockRejectedValue(new Error('network down'))
    const wrapper = mountView(fakeJwt('admin'), { ...baseListData, items: [ongoing()] })
    await flush()

    expect(wrapper.find('[data-testid="settings-triggers-toggle-error"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="settings-triggers-toggle"]').exists()).toBe(true)

    await wrapper.find('[data-testid="settings-triggers-toggle"]').trigger('click')
    await flush()

    const inline = wrapper.find('[data-testid="settings-triggers-toggle-error"]')
    expect(inline.exists()).toBe(true)
    expect(inline.attributes('role')).toBe('alert')
    expect(inline.text()).toContain('toggling trigger')

    // The list survives: the row, its toggle, and the streak badge are all
    // still rendered (no page-level ErrorAlert replaced the whole table).
    expect(wrapper.find('[data-testid="settings-triggers-toggle"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="settings-triggers-streak"]').exists()).toBe(true)
  })

  it('FIX 5: a streak at/over threshold gets the red tier, and a threshold=1 fresh trigger (0/1) is never amber', async () => {
    const wrapper = mountView(fakeJwt('admin'), {
      ...baseListData,
      items: [
        ongoing({ id: 'trig-at-threshold', streak_status: streakStatus({ streak: 5, threshold: 5, state: 'ok' }) }),
        ongoing({ id: 'trig-fresh-1', streak_status: streakStatus({ streak: 0, threshold: 1 }) }),
      ],
    })
    await flush()

    const badges = wrapper.findAll('[data-testid="settings-triggers-streak"]')
    expect(badges).toHaveLength(2)
    expect(badges[0].classes()).toContain('text-destructive-text')
    expect(badges[0].classes()).not.toContain('text-warning-text')
    expect(badges[1].classes()).not.toContain('text-warning-text')
    expect(badges[1].classes()).not.toContain('text-destructive-text')
  })
})

describe('SettingsTriggersView — FAR-617 create/delete/error-state coverage', () => {
  const slotStub = { template: '<div><slot /></div>' }
  const viewStubs = {
    Dialog: slotStub,
    DialogContent: slotStub,
    DialogDescription: slotStub,
    DialogFooter: slotStub,
    DialogHeader: slotStub,
    DialogTitle: slotStub,
    FormDialog: slotStub,
    LoadingSpinner: true,
    FeatureGate: featureGateStub,
    PageHeader: { template: '<div><slot name="right" /></div>' },
  }

  const cronTrigger = {
    id: 'trig-cron-1',
    pipeline_id: 'p1',
    name: 'fixture-trigger',
    trigger_type: 'cron',
    active: true,
    config_json: {},
    cron_expression: '0 * * * *',
    cron_timezone: 'UTC',
    last_fired_at: null,
    next_fire_at: null,
  }

  beforeEach(() => {
    setActivePinia(createPinia())
    vi.clearAllMocks()
    // Restore resolving defaults: implementations set with mockRejectedValue in
    // earlier describes survive clearAllMocks (calls-only reset).
    ;apiPost.mockResolvedValue({ data: null, error: undefined })
    ;apiPut.mockResolvedValue({ data: null, error: undefined })
    ;apiDelete.mockResolvedValue({ response: { status: 204, ok: true }, error: undefined })
  })

  function mountWithApi(token: string, listData: Record<string, unknown>) {
    ;apiGet.mockImplementation((url: string) => {
      if (url.includes('/pipelines')) {
        return Promise.resolve({ data: { items: [{ id: 'p1', name: 'P1 Pipeline' }], total: 1 }, error: undefined })
      }
      return Promise.resolve({ data: listData, error: undefined })
    })
    ;getAccessTokenMock.mockReturnValue(token)
    return mount(SettingsTriggersView, { global: { stubs: viewStubs } })
  }

  async function flush() {
    await nextTick()
    await nextTick()
    await nextTick()
  }

  it('empty list renders the no-triggers empty state', async () => {
    const wrapper = mountWithApi(fakeJwt('admin'), baseListData)
    await flush()

    expect(wrapper.text()).toContain('No triggers configured')
    expect(wrapper.find('table').exists()).toBe(false)
  })

  it('a failed list load renders the ErrorAlert (no infinite spinner) and Retry recovers', async () => {
    // FAR-631: `loaded` is gated on fetched-flags that only flip on a
    // successful queryFn. A load error now unlocks the gate, so the ErrorAlert
    // branch renders instead of spinning forever, and Retry reloads cleanly.
    ;apiGet.mockRejectedValue(new Error('triggers backend down'))
    const wrapper = mount(SettingsTriggersView, { global: { stubs: viewStubs } })
    await flush()

    expect(wrapper.find('loading-spinner-stub').exists()).toBe(false)
    expect(wrapper.find('.border-destructive\\/50').exists()).toBe(true)
    expect(wrapper.text()).toContain('triggers backend down')
    expect(wrapper.text()).toContain('Retry')
    expect(wrapper.find('table').exists()).toBe(false)
    wrapper.unmount()
  })

  it('table rows resolve pipeline names and render type badges; unknown pipelines fall back to the short id', async () => {
    const wrapper = mountWithApi(fakeJwt('admin'), {
      ...baseListData,
      items: [cronTrigger, { id: 't2', pipeline_id: 'unknown-pipeline-id', trigger_type: 'webhook', active: true, config_json: {} }],
    })
    await flush()

    expect(wrapper.text()).toContain('P1 Pipeline')
    expect(wrapper.text()).toContain('#unknown-') // shortId fallback
    expect(wrapper.text()).toContain('Cron')
    expect(wrapper.text()).toContain('Webhook')
    // Null timestamps render the em-dash placeholder.
    expect(wrapper.text()).toContain('\u2014')
  })

  it('create webhook: invalid headers JSON blocks the POST; valid headers POST the parsed config', async () => {
    const wrapper = mountWithApi(fakeJwt('admin'), baseListData)
    await flush()

    await wrapper.find('[data-testid="settings-triggers-create"]').trigger('click')
    await flush()
    const vm = setupVm(wrapper)
    vm.form = { ...vm.defaultForm, name: 'my-trigger', pipeline_id: 'p1', trigger_type: 'webhook', webhook_url: 'https://hook.example/x', webhook_method: 'POST' }

    await nextTick()
    await wrapper.find('[data-testid="settings-triggers-form-webhook-url"]').setValue('https://hook.example/x')
    await wrapper.find('[data-testid="settings-triggers-form-webhook-headers"]').setValue('{bad json')
    await wrapper.find('form').trigger('submit')
    await flush()

    expect(apiPost).not.toHaveBeenCalled()
    expect(vm.formError).toContain('Headers must be valid JSON')

    await wrapper.find('[data-testid="settings-triggers-form-webhook-headers"]').setValue('{"X-Key":"v"}')
    await wrapper.find('form').trigger('submit')
    await flush()

    expect(apiPost).toHaveBeenCalledTimes(1)
    const [url, options] = apiPost.mock.calls[0]
    expect(url).toBe('/api/v1/pipelines/{pipeline_id}/triggers')
    expect(options.params.path.pipeline_id).toBe('p1')
    expect(options.body).toEqual({
      name: 'my-trigger',
      trigger_type: 'webhook',
      active: true,
      config_json: { url: 'https://hook.example/x', method: 'POST', headers: { 'X-Key': 'v' } },
    })
    expect(vm.dialogOpen).toBe(false)
  })

  it('create webhook: empty headers are omitted from the POSTed config', async () => {
    const wrapper = mountWithApi(fakeJwt('admin'), baseListData)
    await flush()

    await wrapper.find('[data-testid="settings-triggers-create"]').trigger('click')
    await flush()
    const vm = setupVm(wrapper)
    vm.form = {
      ...vm.defaultForm,
      name: 'my-trigger',
      pipeline_id: 'p1',
      trigger_type: 'webhook',
      webhook_url: 'https://hook.example/x',
      webhook_method: 'POST',
      webhook_headers: '',
    }
    await flush()

    await wrapper.find('form').trigger('submit')
    await flush()

    expect(apiPost).toHaveBeenCalledTimes(1)
    const [, options] = apiPost.mock.calls[0]
    expect(options.body.config_json).toEqual({ url: 'https://hook.example/x', method: 'POST' })
  })

  it('create polling: full config (connector, query, condition) lands in the POST body', async () => {
    const wrapper = mountWithApi(fakeJwt('admin'), baseListData)
    await flush()

    await wrapper.find('[data-testid="settings-triggers-create"]').trigger('click')
    await flush()
    const vm = setupVm(wrapper)
    vm.form = {
      ...vm.defaultForm,
      name: 'my-trigger',
      pipeline_id: 'p1',
      trigger_type: 'polling',
      connector_instance_id: 'conn-1',
      poll_query: 'SELECT 1',
      poll_interval: 120,
      condition_expression: 'rows > 0',
    }
    await flush()

    await wrapper.find('form').trigger('submit')
    await flush()

    expect(apiPost).toHaveBeenCalledTimes(1)
    const [, options] = apiPost.mock.calls[0]
    expect(options.body.config_json).toEqual({
      connector_instance_id: 'conn-1',
      poll_query: 'SELECT 1',
      poll_interval_seconds: 120,
      condition_expression: 'rows > 0',
    })
  })

  it('create observability_alert: connector id lands in the POST body', async () => {
    const wrapper = mountWithApi(fakeJwt('admin'), baseListData)
    await flush()

    await wrapper.find('[data-testid="settings-triggers-create"]').trigger('click')
    await flush()
    const vm = setupVm(wrapper)
    vm.form = {
      ...vm.defaultForm,
      name: 'my-observability-trigger',
      pipeline_id: 'p1',
      trigger_type: 'observability_alert',
      connector_instance_id: 'conn-sentry-1',
    }
    await flush()

    await wrapper.find('form').trigger('submit')
    await flush()

    expect(apiPost).toHaveBeenCalledTimes(1)
    const [, options] = apiPost.mock.calls[0]
    expect(options.body).toEqual({
      name: 'my-observability-trigger',
      trigger_type: 'observability_alert',
      active: true,
      config_json: { connector_instance_id: 'conn-sentry-1' },
    })
  })

  it('create observability_alert: missing connector id blocks the POST', async () => {
    const wrapper = mountView(fakeJwt('admin'), baseListData)
    await flush()
    const vm = setupVm(wrapper)
    vm.form = { ...vm.defaultForm, name: 'my-observability-trigger', pipeline_id: 'p1', trigger_type: 'observability_alert' }
    await vm.saveTrigger()
    await flush()
    expect(vm.formError).toContain('Connector Instance ID is required')
    expect(apiPost).not.toHaveBeenCalled()
  })

  it('create agent_signal: source pipeline/node ids land in the POST config', async () => {
    const wrapper = mountWithApi(fakeJwt('admin'), baseListData)
    await flush()

    await wrapper.find('[data-testid="settings-triggers-create"]').trigger('click')
    await flush()
    const vm = setupVm(wrapper)
    vm.form = {
      ...vm.defaultForm,
      name: 'my-trigger',
      pipeline_id: 'p1',
      trigger_type: 'agent_signal',
      signal_source_pipeline: 'p1',
      signal_source_node: 'node-9',
    }
    await flush()

    await wrapper.find('form').trigger('submit')
    await flush()

    expect(apiPost).toHaveBeenCalledTimes(1)
    const [, options] = apiPost.mock.calls[0]
    expect(options.body.config_json).toEqual({ source_pipeline_id: 'p1', source_node_id: 'node-9' })
  })

  it('create cron: cron expression/timezone and parsed input template land in the POST body', async () => {
    const wrapper = mountWithApi(fakeJwt('admin'), baseListData)
    await flush()

    await wrapper.find('[data-testid="settings-triggers-create"]').trigger('click')
    await flush()
    const vm = setupVm(wrapper)
    vm.form = {
      ...vm.defaultForm,
      name: 'my-trigger',
      pipeline_id: 'p1',
      trigger_type: 'cron',
      cron_expression: '*/5 * * * *',
      cron_timezone: 'Europe/London',
      input_template: '{"topic":"x"}',
    }
    await flush()

    await wrapper.find('form').trigger('submit')
    await flush()

    expect(apiPost).toHaveBeenCalledTimes(1)
    const [, options] = apiPost.mock.calls[0]
    expect(options.body).toMatchObject({
      trigger_type: 'cron',
      cron_expression: '*/5 * * * *',
      cron_timezone: 'Europe/London',
      config_json: { input_template: { topic: 'x' } },
    })
  })

  it('create webhook: omitting the optional url/method leaves an empty config_json', async () => {
    const wrapper = mountWithApi(fakeJwt('admin'), baseListData)
    await flush()

    await wrapper.find('[data-testid="settings-triggers-create"]').trigger('click')
    await flush()
    const vm = setupVm(wrapper)
    vm.form = { ...vm.defaultForm, name: 'my-trigger', pipeline_id: 'p1', trigger_type: 'webhook', webhook_url: '', webhook_method: '' }
    await flush()

    await wrapper.find('form').trigger('submit')
    await flush()

    expect(apiPost).toHaveBeenCalledTimes(1)
    const [, options] = apiPost.mock.calls[0]
    expect(options.body.config_json).toEqual({})
  })

  it('create polling: omitting the optional connector/query/condition yields only the interval', async () => {
    const wrapper = mountWithApi(fakeJwt('admin'), baseListData)
    await flush()

    await wrapper.find('[data-testid="settings-triggers-create"]').trigger('click')
    await flush()
    const vm = setupVm(wrapper)
    vm.form = {
      ...vm.defaultForm,
      name: 'my-trigger',
      pipeline_id: 'p1',
      trigger_type: 'polling',
      poll_interval: 120,
      connector_instance_id: '',
      poll_query: '',
      condition_expression: '',
    }
    await flush()

    await wrapper.find('form').trigger('submit')
    await flush()

    expect(apiPost).toHaveBeenCalledTimes(1)
    const [, options] = apiPost.mock.calls[0]
    expect(options.body.config_json).toEqual({ poll_interval_seconds: 120 })
  })

  it('create agent_signal: omitting the optional source pipeline/node leaves an empty config_json', async () => {
    const wrapper = mountWithApi(fakeJwt('admin'), baseListData)
    await flush()

    await wrapper.find('[data-testid="settings-triggers-create"]').trigger('click')
    await flush()
    const vm = setupVm(wrapper)
    vm.form = {
      ...vm.defaultForm,
      name: 'my-trigger',
      pipeline_id: 'p1',
      trigger_type: 'agent_signal',
      signal_source_pipeline: '',
      signal_source_node: '',
    }
    await flush()

    await wrapper.find('form').trigger('submit')
    await flush()

    expect(apiPost).toHaveBeenCalledTimes(1)
    const [, options] = apiPost.mock.calls[0]
    expect(options.body.config_json).toEqual({})
  })

  it('create cron: an invalid input template blocks the POST with the template error', async () => {
    const wrapper = mountWithApi(fakeJwt('admin'), baseListData)
    await flush()

    await wrapper.find('[data-testid="settings-triggers-create"]').trigger('click')
    await flush()
    const vm = setupVm(wrapper)
    vm.form = { ...vm.defaultForm, name: 'my-trigger', pipeline_id: 'p1', trigger_type: 'cron', input_template: '{bad json' }
    await flush()

    await wrapper.find('form').trigger('submit')
    await flush()

    expect(apiPost).not.toHaveBeenCalled()
    expect(vm.formError).toContain('Input template must be valid JSON')
  })

  it('create ongoing: an unset interval falls back to 60s and a snapshot id is carried', async () => {
    const wrapper = mountWithApi(fakeJwt('admin'), baseListData)
    await flush()

    await wrapper.find('[data-testid="settings-triggers-create"]').trigger('click')
    await flush()
    const vm = setupVm(wrapper)
    vm.form = {
      ...vm.defaultForm,
      name: 'my-trigger',
      pipeline_id: 'p1',
      trigger_type: 'ongoing',
      ongoing_scan_interval: 0,
      input_template: '',
      snapshot_id: 'snap-1',
      daily_spend_limit: 25,
      max_concurrent_runs: 3,
    }
    await flush()

    await wrapper.find('form').trigger('submit')
    await flush()

    expect(apiPost).toHaveBeenCalledTimes(1)
    const [, options] = apiPost.mock.calls[0]
    expect(options.body.config_json).toEqual({ scan_interval_seconds: 60, snapshot_id: 'snap-1' })
  })

  it('create ongoing: an invalid input template blocks the POST with the template error', async () => {
    const wrapper = mountWithApi(fakeJwt('admin'), baseListData)
    await flush()

    await wrapper.find('[data-testid="settings-triggers-create"]').trigger('click')
    await flush()
    const vm = setupVm(wrapper)
    vm.form = {
      ...vm.defaultForm,
      name: 'my-trigger',
      pipeline_id: 'p1',
      trigger_type: 'ongoing',
      ongoing_scan_interval: 120,
      input_template: '{bad json',
      daily_spend_limit: 25,
      max_concurrent_runs: 3,
    }
    await flush()

    await wrapper.find('form').trigger('submit')
    await flush()

    expect(apiPost).not.toHaveBeenCalled()
    expect(vm.formError).toContain('Input template must be valid JSON')
  })

  it('create: an unknown trigger type builds an empty config_json (switch default)', async () => {
    const wrapper = mountWithApi(fakeJwt('admin'), baseListData)
    await flush()

    await wrapper.find('[data-testid="settings-triggers-create"]').trigger('click')
    await flush()
    const vm = setupVm(wrapper)
    vm.form = { ...vm.defaultForm, name: 'my-trigger', pipeline_id: 'p1', trigger_type: 'mystery' }
    await flush()

    await wrapper.find('form').trigger('submit')
    await flush()

    expect(apiPost).toHaveBeenCalledTimes(1)
    const [, options] = apiPost.mock.calls[0]
    expect(options.body.config_json).toEqual({})
  })

  // FAR-2227: every trigger carries a required name.
  it('lists each trigger by its name in the first column', async () => {
    const wrapper = mountWithApi(fakeJwt('admin'), {
      ...baseListData,
      items: [{ id: 't-named', pipeline_id: 'p1', name: 'Nightly release notes', trigger_type: 'cron', active: true, config_json: {} }],
    })
    await flush()

    const cell = wrapper.find('[data-testid="settings-triggers-name"]')
    expect(cell.exists()).toBe(true)
    expect(cell.text()).toBe('Nightly release notes')
  })

  it.each(['', '   '])('create: a blank name (%j) blocks the POST with the name error', async (blank) => {
    const wrapper = mountWithApi(fakeJwt('admin'), baseListData)
    await flush()

    await wrapper.find('[data-testid="settings-triggers-create"]').trigger('click')
    await flush()
    const vm = setupVm(wrapper)
    vm.form = { ...vm.defaultForm, name: blank, pipeline_id: 'p1', trigger_type: 'webhook' }
    await flush()

    await wrapper.find('form').trigger('submit')
    await flush()

    expect(apiPost).not.toHaveBeenCalled()
    expect(vm.formError).toContain('Please enter a name')
  })

  it('create: a name typed into the form input over 255 characters is rejected before the POST', async () => {
    const wrapper = mountWithApi(fakeJwt('admin'), baseListData)
    await flush()

    await wrapper.find('[data-testid="settings-triggers-create"]').trigger('click')
    await flush()

    const longName = 'x'.repeat(256)
    await wrapper.find('[data-testid="settings-triggers-form-name"]').setValue(longName)
    await flush()

    const vm = setupVm(wrapper)
    expect(vm.form.name).toBe(longName)

    await wrapper.find('form').trigger('submit')
    await flush()

    expect(apiPost).not.toHaveBeenCalled()
    expect(vm.formError).toContain('255')
  })

  it('create: the name is trimmed before it is sent', async () => {
    const wrapper = mountWithApi(fakeJwt('admin'), baseListData)
    await flush()

    await wrapper.find('[data-testid="settings-triggers-create"]').trigger('click')
    await flush()
    const vm = setupVm(wrapper)
    vm.form = { ...vm.defaultForm, name: '  Padded name  ', pipeline_id: 'p1', trigger_type: 'webhook' }
    await flush()

    await wrapper.find('form').trigger('submit')
    await flush()

    const [, options] = apiPost.mock.calls[0]
    expect(options.body.name).toBe('Padded name')
  })

  it('create: a 409 duplicate-name error from the API surfaces in the form', async () => {
    ;apiPost.mockResolvedValue({ data: null, error: { detail: "duplicate trigger name 'x' for this pipeline" } })
    const wrapper = mountWithApi(fakeJwt('admin'), baseListData)
    await flush()

    await wrapper.find('[data-testid="settings-triggers-create"]').trigger('click')
    await flush()
    const vm = setupVm(wrapper)
    vm.form = { ...vm.defaultForm, name: 'x', pipeline_id: 'p1', trigger_type: 'webhook' }
    await flush()

    await wrapper.find('form').trigger('submit')
    await flush()

    expect(vm.formError).toContain('duplicate trigger name')
    expect(vm.dialogOpen).toBe(true)
  })

  it('save without a pipeline shows the pipeline error and never calls the API', async () => {
    const wrapper = mountWithApi(fakeJwt('admin'), baseListData)
    await flush()

    const vm = setupVm(wrapper)
    vm.form = { ...vm.defaultForm, name: 'my-trigger', trigger_type: 'webhook' }
    await vm.saveTrigger()
    await flush()

    expect(vm.formError).toContain('Please select a pipeline')
    expect(apiPost).not.toHaveBeenCalled()
  })

  it('edit cron: PUT carries the cron fields and timezone; an API error payload surfaces the form error', async () => {
    const wrapper = mountWithApi(fakeJwt('admin'), { ...baseListData, items: [cronTrigger] })
    await flush()

    ;setupVm(wrapper).openEditDialog(cronTrigger)
    await flush()
    expect(setupVm(wrapper).form.cron_expression).toBe('0 * * * *')

    ;apiPut.mockResolvedValue({ data: null, error: { detail: 'cron rejected' } })
    await wrapper.find('form').trigger('submit')
    await flush()

    expect(apiPut).toHaveBeenCalledTimes(1)
    const [url, options] = apiPut.mock.calls[0]
    expect(url).toBe('/api/v1/triggers/{trigger_id}')
    expect(options.params.path.trigger_id).toBe('trig-cron-1')
    expect(options.body).toMatchObject({
      cron_expression: '0 * * * *',
      cron_timezone: 'UTC',
      max_concurrent_runs: 1,
    })
    expect(setupVm(wrapper).formError).toContain('Failed to update trigger')
    expect(setupVm(wrapper).formError).toContain('cron rejected')
  })

  // Characterisation of `openEditDialog`: the one place that maps a stored
  // trigger's `config_json` back onto the form model. It covers every trigger
  // type's keys plus the defaults a missing key must fall back to, so the
  // mapping can be moved/refactored without silently changing which field a
  // config key populates (or prettifying headers/templates differently).
  it('edit: restores webhook, polling and agent_signal config keys onto the form', async () => {
    const wrapper = mountWithApi(fakeJwt('admin'), baseListData)
    await flush()
    const vm = setupVm(wrapper)

    vm.openEditDialog({
      id: 'trig-webhook-1',
      pipeline_id: 'p1',
      name: 'Webhook trigger',
      trigger_type: 'webhook',
      active: false,
      config_json: { url: 'https://hook.example/x', method: 'PUT', headers: { 'X-Key': 'v' } },
    })
    expect(vm.dialogOpen).toBe(true)
    expect(vm.editingId).toBe('trig-webhook-1')
    expect(vm.editingType).toBe('webhook')
    expect(vm.form).toMatchObject({
      name: 'Webhook trigger',
      pipeline_id: 'p1',
      trigger_type: 'webhook',
      active: false,
      webhook_url: 'https://hook.example/x',
      webhook_method: 'PUT',
      // Headers are pretty-printed so the textarea shows editable JSON.
      webhook_headers: '{\n  "X-Key": "v"\n}',
    })

    vm.openEditDialog({
      id: 'trig-polling-1',
      pipeline_id: 'p1',
      name: 'Polling trigger',
      trigger_type: 'polling',
      active: true,
      config_json: {
        connector_instance_id: 'conn-1',
        poll_query: 'select 1',
        poll_interval_seconds: 120,
        condition_expression: 'x > 1',
      },
    })
    expect(vm.form).toMatchObject({
      connector_instance_id: 'conn-1',
      poll_query: 'select 1',
      poll_interval: 120,
      condition_expression: 'x > 1',
    })

    vm.openEditDialog({
      id: 'trig-signal-1',
      pipeline_id: 'p1',
      name: 'Signal trigger',
      trigger_type: 'agent_signal',
      active: true,
      config_json: { source_pipeline_id: 'p2', source_node_id: 'node-1' },
    })
    expect(vm.form).toMatchObject({
      signal_source_pipeline: 'p2',
      signal_source_node: 'node-1',
    })
    await flush()
  })

  it('edit: pre-fills the documented defaults when the row and config_json omit them', async () => {
    const wrapper = mountWithApi(fakeJwt('admin'), baseListData)
    await flush()
    const vm = setupVm(wrapper)

    vm.openEditDialog({
      id: 'trig-bare',
      pipeline_id: 'p1',
      name: 'Bare trigger',
      trigger_type: 'webhook',
      active: true,
    })

    expect(vm.form).toMatchObject({
      webhook_url: '',
      webhook_method: 'POST',
      webhook_headers: '',
      cron_expression: '',
      cron_timezone: 'UTC',
      input_template: '',
      connector_instance_id: '',
      poll_query: '',
      poll_interval: 60,
      condition_expression: '',
      signal_source_pipeline: '',
      signal_source_node: '',
      max_concurrent_runs: 1,
      daily_spend_limit: '',
      ongoing_scan_interval: 60,
      snapshot_id: '',
    })
    await flush()
  })

  // Proves the typed config readers extracted into `useTriggerForm.ts`
  // (`readConfigString` / `readConfigNumber` / `stringifyConfigValue`): a
  // mis-shaped `config_json` — a number or boolean where a string is expected,
  // a structured value for a string field, a function for a structured field, a
  // numeric string where a number is expected, an unparseable interval — is
  // normalised onto the form instead of passed through raw. Against the
  // pre-change `openEditDialog` (`(cfg as any).key || default`) these raw values
  // reached the form unchanged (42, true, the object, the function, '90',
  // 'not-a-number'); the readers coerce/fall back.
  it('edit: typed config readers normalise a mis-shaped config_json instead of passing raw values onto the form', () => {
    // Drive the composable directly through a minimal typed harness. The harness
    // returns the real `useTriggerForm` bindings, so every assertion below is
    // fully typed without narrowing through the view's setup predicate.
    const TriggerFormHarness = defineComponent({
      setup() {
        return useTriggerForm({ reload: async () => {} })
      },
      render: () => null,
    })
    const wrapper = mount(TriggerFormHarness)

    wrapper.vm.openEditDialog({
      id: 'trig-misshapen',
      pipeline_id: 'p1',
      name: 'Mis-shaped trigger',
      trigger_type: 'webhook',
      active: true,
      config_json: {
        url: 42,
        method: true,
        connector_instance_id: { nested: true },
        headers: () => ({ 'X-Test': '1' }),
        poll_interval_seconds: '90',
        scan_interval_seconds: 'not-a-number',
      },
    })

    // readConfigString coerces the numeric `url` to '42' (pre-change: 42).
    expect(wrapper.vm.form.webhook_url).toBe('42')
    // readConfigString coerces a boolean `method` to 'true' (the boolean arm).
    expect(wrapper.vm.form.webhook_method).toBe('true')
    // readConfigString returns '' for a truthy value that is not a
    // string/number/boolean (an object here) — the final fall-through arm.
    expect(wrapper.vm.form.connector_instance_id).toBe('')
    // stringifyConfigValue: a function is truthy but JSON.stringify yields
    // undefined, so the `?? ''` nullish arm yields ''.
    expect(wrapper.vm.form.webhook_headers).toBe('')
    // readConfigNumber coerces the numeric string '90' to the number 90
    // (pre-change: the string '90').
    expect(wrapper.vm.form.poll_interval).toBe(90)
    // readConfigNumber falls back to 60 for an unparseable interval
    // (pre-change: the string 'not-a-number').
    expect(wrapper.vm.form.ongoing_scan_interval).toBe(60)
  })

  it('create: a thrown API error surfaces the catch-path form error ("Error: {detail}")', async () => {
    const wrapper = mountWithApi(fakeJwt('admin'), baseListData)
    await flush()
    ;apiPost.mockRejectedValue(new Error('socket hang up'))

    const vm = setupVm(wrapper)
    vm.form = { ...vm.defaultForm, name: 'my-trigger', pipeline_id: 'p1', trigger_type: 'webhook', webhook_url: 'https://h.example' }
    await wrapper.find('form').trigger('submit')
    await flush()

    // The thrown path renders the error_saving_trigger template ("Error: {detail}"),
    // not failed_to_create_trigger (which is reserved for { error } payloads).
    expect(vm.formError).toBe('Error: socket hang up')
  })

  it('delete flow: confirm deletes via the API and reloads; an error payload surfaces the inline delete error', async () => {
    const wrapper = mountWithApi(fakeJwt('admin'), { ...baseListData, items: [cronTrigger] })
    await flush()

    const vm = setupVm(wrapper)
    // Row buttons in DOM order: status toggle, then TableActions (Edit, Delete).
    await wrapper.find('tbody tr').findAll('button')[2].trigger('click')
    await flush()
    expect(vm.deleteDialogOpen).toBe(true)

    await vm.deleteTrigger()
    await flush()

    expect(apiDelete).toHaveBeenCalledTimes(1)
    const [url, options] = apiDelete.mock.calls[0]
    expect(url).toBe('/api/v1/triggers/{trigger_id}')
    expect(options.params.path.trigger_id).toBe('trig-cron-1')
    expect(vm.deleteDialogOpen).toBe(false)

    // Error path: dialog stays open with the inline error.
    ;apiDelete.mockResolvedValue({ response: { status: 409, ok: false }, error: { detail: 'trigger busy' } })
    await vm.confirmDelete(cronTrigger)
    await flush()
    await vm.deleteTrigger()
    await flush()

    expect(wrapper.find('[data-testid="settings-triggers-delete-error"]').exists()).toBe(true)
    expect(wrapper.text()).toContain('trigger busy')
    expect(vm.deleteDialogOpen).toBe(true)
  })

  // FAR-617: the extracted composable's remaining branch arms. The logic moved
  // out of the view's template into useTriggerForm.ts, so these paths must be
  // exercised here or the changed-lines branch gate regresses (it failed the
  // merge train at 93.8% < 98% before these cases were added).
  it('edit: restores an ongoing trigger snapshot id onto the form (openEditDialog ternary)', async () => {
    const wrapper = mountWithApi(fakeJwt('admin'), baseListData)
    await flush()
    const vm = setupVm(wrapper)

    vm.openEditDialog({
      id: 'trig-ongoing-snap',
      pipeline_id: 'p1',
      name: 'Ongoing snapshot',
      trigger_type: 'ongoing',
      active: true,
      config_json: { scan_interval_seconds: 300, snapshot_id: 'snap-9' },
      max_concurrent_runs: 2,
      daily_spend_limit: 10,
    })

    expect(vm.form.snapshot_id).toBe('snap-9')
    await flush()
  })

  it('create: saving without a trigger type shows the trigger-type error and never POSTs', async () => {
    const wrapper = mountWithApi(fakeJwt('admin'), baseListData)
    await flush()
    const vm = setupVm(wrapper)
    vm.form = { ...vm.defaultForm, name: 'my-trigger', pipeline_id: 'p1', trigger_type: '' }
    await vm.saveTrigger()
    await flush()

    expect(vm.formError).toContain('Please select a trigger type')
    expect(apiPost).not.toHaveBeenCalled()
  })

  it('create ongoing: a zero target run count is rejected before the POST', async () => {
    const wrapper = mountWithApi(fakeJwt('admin'), baseListData)
    await flush()
    const vm = setupVm(wrapper)
    vm.form = {
      ...vm.defaultForm,
      name: 'my-trigger',
      pipeline_id: 'p1',
      trigger_type: 'ongoing',
      daily_spend_limit: 10,
      max_concurrent_runs: 0,
      ongoing_scan_interval: 60,
    }
    await vm.saveTrigger()
    await flush()

    expect(vm.formError).toContain('Target runs must be between 1 and 20')
    expect(apiPost).not.toHaveBeenCalled()
  })

  it('edit cron: an empty expression is omitted and an empty timezone defaults to UTC', async () => {
    const wrapper = mountWithApi(fakeJwt('admin'), { ...baseListData, items: [cronTrigger] })
    await flush()
    const vm = setupVm(wrapper)

    vm.openEditDialog(cronTrigger)
    await flush()
    vm.form.cron_expression = ''
    vm.form.cron_timezone = ''
    await flush()

    await wrapper.find('form').trigger('submit')
    await flush()

    expect(apiPut).toHaveBeenCalledTimes(1)
    const [, options] = apiPut.mock.calls[0]
    expect(options.body.cron_expression).toBeUndefined()
    expect(options.body.cron_timezone).toBe('UTC')
  })

  it('create cron: an empty expression is omitted and an empty timezone defaults to UTC', async () => {
    const wrapper = mountWithApi(fakeJwt('admin'), baseListData)
    await flush()

    await wrapper.find('[data-testid="settings-triggers-create"]').trigger('click')
    await flush()
    const vm = setupVm(wrapper)
    vm.form = {
      ...vm.defaultForm,
      name: 'my-trigger',
      pipeline_id: 'p1',
      trigger_type: 'cron',
      cron_expression: '',
      cron_timezone: '',
      input_template: '',
    }
    await flush()

    await wrapper.find('form').trigger('submit')
    await flush()

    expect(apiPost).toHaveBeenCalledTimes(1)
    const [, options] = apiPost.mock.calls[0]
    expect(options.body.cron_expression).toBeUndefined()
    expect(options.body.cron_timezone).toBe('UTC')
  })

  // FAR-3719: a stored snapshot pin must be removable from the UI. The backend
  // PUT merges config_json — an explicit null deletes the stored key while an
  // omitted key leaves it intact — so an edited pin-capable trigger with a
  // blank field must send snapshot_id: null; a create with a blank field omits
  // the key entirely.
  describe('snapshot pin (FAR-3719)', () => {
    const pinCapableTypes = ['cron', 'polling', 'ongoing', 'agent_signal']
    const snapshotField = '[data-testid="settings-triggers-form-snapshot"]'

    async function openCreate(triggerType: string, overrides: Partial<SettingsTriggerForm> = {}) {
      const wrapper = mountWithApi(fakeJwt('admin'), baseListData)
      await flush()
      await wrapper.find('[data-testid="settings-triggers-create"]').trigger('click')
      await flush()
      const vm = setupVm(wrapper)
      vm.form = { ...vm.defaultForm, name: 'pin-trigger', pipeline_id: 'p1', trigger_type: triggerType, ...overrides }
      await flush()
      return wrapper
    }

    function triggerWithPin(triggerType: string, pin: string): TriggerFormSource {
      const configJson: Record<string, unknown> = { snapshot_id: pin }
      const trigger: TriggerFormSource = {
        id: `trig-${triggerType}-1`,
        pipeline_id: 'p1',
        name: `pin-${triggerType}`,
        trigger_type: triggerType,
        active: true,
        config_json: configJson,
      }
      if (triggerType === 'polling') configJson.poll_interval_seconds = 120
      if (triggerType === 'ongoing') {
        configJson.scan_interval_seconds = 300
        trigger.max_concurrent_runs = 1
        trigger.daily_spend_limit = 10
      }
      if (triggerType === 'cron') {
        trigger.cron_expression = '0 * * * *'
        trigger.cron_timezone = 'UTC'
      }
      return trigger
    }

    async function openEdit(trigger: TriggerFormSource) {
      const wrapper = mountWithApi(fakeJwt('admin'), { ...baseListData, items: [trigger] })
      await flush()
      setupVm(wrapper).openEditDialog(trigger)
      await flush()
      return wrapper
    }

    it('create: renders the snapshot pin field only for the pin-capable trigger types', async () => {
      const wrapper = await openCreate('webhook')
      const pinCapable = new Set(pinCapableTypes)

      for (const type of ['webhook', 'observability_alert', 'cron', 'polling', 'ongoing', 'agent_signal']) {
        setupVm(wrapper).form.trigger_type = type
        await flush()
        expect(wrapper.find(snapshotField).exists()).toBe(pinCapable.has(type))
      }
      wrapper.unmount()
    })

    it('create: a pin-capable type sends the trimmed snapshot pin in the POST config_json', async () => {
      for (const type of pinCapableTypes) {
        apiPost.mockClear()
        const wrapper = await openCreate(type, { snapshot_id: '  snap-7  ', daily_spend_limit: '25' })

        await wrapper.find('form').trigger('submit')
        await flush()

        expect(apiPost).toHaveBeenCalledTimes(1)
        const [, options] = apiPost.mock.calls[0]
        const config = options.body.config_json as Record<string, unknown>
        expect(config.snapshot_id).toBe('snap-7')
        wrapper.unmount()
      }
    })

    it('create: a blank snapshot pin omits the snapshot_id key from the POST config_json', async () => {
      for (const type of pinCapableTypes) {
        apiPost.mockClear()
        const wrapper = await openCreate(type, { snapshot_id: '   ', daily_spend_limit: '25' })

        await wrapper.find('form').trigger('submit')
        await flush()

        expect(apiPost).toHaveBeenCalledTimes(1)
        const [, options] = apiPost.mock.calls[0]
        const config = options.body.config_json as Record<string, unknown>
        expect('snapshot_id' in config).toBe(false)
        wrapper.unmount()
      }
    })

    it('edit: blanking the stored snapshot pin sends snapshot_id null for every pin-capable type', async () => {
      for (const type of pinCapableTypes) {
        apiPut.mockClear()
        const wrapper = await openEdit(triggerWithPin(type, 'snap-1'))

        // The stored pin is shown in the field before it is blanked.
        const input = wrapper.find(snapshotField)
        expect(input.exists()).toBe(true)
        expect((input.element as HTMLInputElement).value).toBe('snap-1')

        await input.setValue('   ')
        await flush()
        await wrapper.find('form').trigger('submit')
        await flush()

        expect(apiPut).toHaveBeenCalledTimes(1)
        const [, options] = apiPut.mock.calls[0]
        const config = options.body.config_json as Record<string, unknown>
        expect(config.snapshot_id).toBeNull()
        wrapper.unmount()
      }
    })

    it('edit: a changed snapshot pin is sent trimmed for every pin-capable type', async () => {
      for (const type of pinCapableTypes) {
        apiPut.mockClear()
        const wrapper = await openEdit(triggerWithPin(type, 'snap-1'))

        await wrapper.find(snapshotField).setValue('  snap-2  ')
        await flush()
        await wrapper.find('form').trigger('submit')
        await flush()

        expect(apiPut).toHaveBeenCalledTimes(1)
        const [, options] = apiPut.mock.calls[0]
        const config = options.body.config_json as Record<string, unknown>
        expect(config.snapshot_id).toBe('snap-2')
        wrapper.unmount()
      }
    })

    it('edit: a non-pin trigger type never adds a snapshot_id key on PUT', async () => {
      const nonPinTriggers: TriggerFormSource[] = [
        {
          id: 'trig-webhook-1',
          pipeline_id: 'p1',
          name: 'plain-webhook',
          trigger_type: 'webhook',
          active: true,
          config_json: { url: 'https://hook.example/x', method: 'POST' },
        },
        {
          id: 'trig-observability-1',
          pipeline_id: 'p1',
          name: 'plain-observability',
          trigger_type: 'observability_alert',
          active: true,
          config_json: { connector_instance_id: 'conn-sentry-1' },
        },
      ]

      for (const trigger of nonPinTriggers) {
        apiPut.mockClear()
        const wrapper = await openEdit(trigger)

        await wrapper.find('form').trigger('submit')
        await flush()

        expect(apiPut).toHaveBeenCalledTimes(1)
        const [, options] = apiPut.mock.calls[0]
        const config = options.body.config_json as Record<string, unknown>
        expect('snapshot_id' in config).toBe(false)
        wrapper.unmount()
      }
    })
  })
})

describe('SettingsTriggersView — outcome badge classification', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.clearAllMocks()
  })

  it('maps a no-delivery outcome to the warning badge and every other value to neutral', async () => {
    const wrapper = mountView(fakeJwt('admin'), baseListData)
    await flush()
    const vm = setupVm(wrapper)

    expect(vm.outcomeBadgeClass('no_delivery')).toContain('bg-warning')
    expect(vm.outcomeBadgeClass('excluded')).toContain('bg-muted')
    expect(vm.outcomeBadgeClass(null)).toContain('bg-muted')
  })
})
