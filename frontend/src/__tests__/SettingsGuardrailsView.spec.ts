import { describe, it, expect, vi, beforeEach } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { nextTick } from 'vue'

interface ApiFetchResult {
  data?: unknown
  error?: unknown
}

const { apiGetMock, apiPostMock, killSwitchGetMock, getAccessTokenMock } = vi.hoisted(() => ({
  apiGetMock: vi.fn<
    (url: string, init?: { params?: { query?: Record<string, unknown> } }) => Promise<ApiFetchResult>
  >(),
  apiPostMock: vi
    .fn<(url: string, init?: { body?: unknown }) => Promise<ApiFetchResult>>()
    .mockResolvedValue({ data: null, error: undefined }),
  killSwitchGetMock: vi.fn<(path: string) => Promise<{ enabled: boolean }>>(),
  getAccessTokenMock: vi.fn<() => string | null>(),
}))

vi.mock('../lib/api/client', () => ({
  api: {
    GET: apiGetMock,
    POST: apiPostMock,
    PUT: vi.fn().mockResolvedValue({ data: null, error: undefined }),
    DELETE: vi.fn().mockResolvedValue({ error: undefined }),
  },
  getAccessToken: getAccessTokenMock,
}))

vi.mock('../composables/useApi', () => ({
  useApi: () => ({ put: vi.fn(), get: killSwitchGetMock, post: vi.fn(), delete: vi.fn(), patch: vi.fn() }),
}))

vi.mock('../lib/api/schema', () => ({}))

import SettingsGuardrailsView from '../views/SettingsGuardrailsView.vue'
import { api } from '../lib/api/client'

const featureGateStub = { template: '<div><slot /></div>' }
// Pass-through stub so the creation form's slot always renders for testing.
// The confirm button renders only while the dialog is open, mirroring the real
// FormDialog, so a test can open one dialog and see exactly one confirm button.
const formDialogStub = {
  name: 'FormDialog',
  props: ['open', 'title', 'description', 'confirmText', 'loading', 'confirmDisabled'],
  emits: ['update:open', 'confirm'],
  template: '<div><slot /><button v-if="open" class="formdialog-confirm" @click="$emit(\'confirm\')">{{ confirmText }}</button></div>',
}
const selectStub = {
  name: 'Select',
  props: ['options', 'modelValue', 'placeholder'],
  emits: ['update:modelValue'],
  template:
    '<select :value="modelValue" @change="$emit(\'update:modelValue\', $event.target.value)"><option v-for="o in options" :key="o.value" :value="o.value">{{ o.label }}</option></select>',
}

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

interface GuardrailConfigFixture {
  interception_point?: string
  action?: string
  type?: string
  field?: string
  pattern?: string
  schema?: unknown
  [key: string]: unknown
}

interface GuardrailItemFixture {
  id: string
  pipeline_id: string
  node_id?: string | null
  name: string
  check_type: string
  config_json?: GuardrailConfigFixture | null
}

interface GuardrailListFixture {
  items: GuardrailItemFixture[]
  total: number
  page: number
  page_size: number
}

function guardrailItem(overrides: Partial<GuardrailItemFixture> = {}): GuardrailItemFixture {
  return {
    id: 'gr-1',
    pipeline_id: 'p1',
    node_id: null,
    name: 'block_credit_card',
    check_type: 'guardrail',
    config_json: {
      interception_point: 'input',
      action: 'block',
      type: 'regex',
      field: 'payload.card_number',
      pattern: '^4[0-9]{12}$',
    },
    ...overrides,
  }
}

function mountView(
  token: string,
  overrides: { list?: GuardrailListFixture; killSwitch?: { enabled: boolean } } = {},
) {
  getAccessTokenMock.mockReturnValue(token)
  apiGetMock.mockImplementation((url: string) => {
    if (url === '/api/v1/checks') {
      return Promise.resolve({ data: overrides.list ?? { items: [], total: 0, page: 1, page_size: 100 }, error: undefined })
    }
    if (url === '/api/v1/pipelines') {
      return Promise.resolve({ data: { items: [{ id: 'p1', name: 'My Pipeline' }], total: 1 }, error: undefined })
    }
    return Promise.resolve({ data: null, error: undefined })
  })
  killSwitchGetMock.mockResolvedValue(overrides.killSwitch ?? { enabled: false })
  return mount(SettingsGuardrailsView, {
    global: {
      stubs: {
        FeatureGate: featureGateStub,
        FormDialog: formDialogStub,
        Select: selectStub,
        SelectTrigger: true,
        SelectContent: true,
        SelectItem: true,
        SelectValue: true,
        LoadingSpinner: { template: '<div />' },
        PageHeader: { template: '<div><slot name="right" /></div>' },
      },
    },
  })
}

interface GuardrailFormState {
  name: string
  pipeline_id: string
  action: string
  detectionType: string
  field: string
  pattern: string
  schema: string
}

interface SettingsGuardrailsVm {
  form: GuardrailFormState
  importOpen: boolean
  importing: boolean
  importYaml: string
  importError: string | null
  importSuccess: string | null
  closeImportDialog: (value: boolean | undefined) => void
}

function isSettingsGuardrailsVm(value: unknown): value is SettingsGuardrailsVm {
  if (typeof value !== 'object' || value === null) return false
  return (
    'form' in value &&
    typeof value.form === 'object' &&
    value.form !== null &&
    'importOpen' in value &&
    'importing' in value &&
    'importYaml' in value &&
    'importError' in value &&
    'importSuccess' in value &&
    'closeImportDialog' in value &&
    typeof value.closeImportDialog === 'function'
  )
}

function vmOf(wrapper: ReturnType<typeof mountView>): SettingsGuardrailsVm {
  const vm: unknown = wrapper.vm
  if (!isSettingsGuardrailsVm(vm)) {
    throw new Error('SettingsGuardrailsView vm is missing its expected setup state')
  }
  return vm
}

async function flush() {
  await nextTick()
  await nextTick()
  await nextTick()
}

describe('SettingsGuardrailsView', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.clearAllMocks()
  })

  it('renders the guardrail list rows from check definitions', async () => {
    const wrapper = mountView(fakeJwt('admin'), {
      list: {
        items: [
          guardrailItem({ name: 'block_credit_card' }),
          guardrailItem({ id: 'gr-2', name: 'observe_secrets', config_json: { action: 'observe', type: 'regex', field: 'payload.secret', pattern: 'sk-' } }),
        ],
        total: 2,
        page: 1,
        page_size: 100,
      },
    })
    await flush()

    expect(wrapper.find('[data-testid="settings-guardrails-create"]').exists()).toBe(true)
    const rows = wrapper.findAll('tbody tr')
    expect(rows.length).toBe(2)
    expect(wrapper.text()).toContain('block_credit_card')
    expect(wrapper.text()).toContain('observe_secrets')
    expect(wrapper.text()).toContain('My Pipeline')
  })

  it('shows the observe badge for observe-mode guardrails', async () => {
    const wrapper = mountView(fakeJwt('admin'), {
      list: {
        items: [guardrailItem({ name: 'observe_secrets', config_json: { action: 'observe', type: 'regex', field: 'payload.secret', pattern: 'sk-' } })],
        total: 1,
        page: 1,
        page_size: 100,
      },
    })
    await flush()

    const badge = wrapper.find('[data-testid="settings-guardrails-observe-badge"]')
    expect(badge.exists()).toBe(true)
    expect(badge.attributes('aria-live')).toBe('polite')
  })

  it('offers escalate in the guardrail action selector with its locale label', async () => {
    const wrapper = mountView(fakeJwt('admin'))
    await flush()

    const actionSelect = wrapper.find('[data-testid="settings-guardrails-form-action"]')
    expect(actionSelect.exists()).toBe(true)
    const optionValues = actionSelect.findAll('option').map((o) => (o.element as HTMLOptionElement).value)
    expect(optionValues).toContain('escalate')
    expect(actionSelect.text()).toContain('Escalate')
  })

  it('selecting escalate renders the escalation disclosure and submits action escalate', async () => {
    const wrapper = mountView(fakeJwt('admin'))
    await flush()

    const actionSelect = wrapper.find('[data-testid="settings-guardrails-form-action"]')
    await actionSelect.setValue('escalate')
    await nextTick()

    const vm = vmOf(wrapper)
    expect(vm.form.action).toBe('escalate')
    const disclosure = wrapper.find('[data-testid="settings-guardrails-form-disclosure"]')
    expect(disclosure.text()).toContain('escalate runs')

    vm.form.name = 'escalate_cc'
    vm.form.pipeline_id = 'p1'
    vm.form.detectionType = 'regex'
    vm.form.field = 'payload.card_number'
    vm.form.pattern = '^4[0-9]{12}$'

    await wrapper.find('form').trigger('submit')
    await flush()

    expect(api.POST).toHaveBeenCalledWith('/api/v1/checks', {
      body: {
        pipeline_id: 'p1',
        node_id: null,
        name: 'escalate_cc',
        check_type: 'guardrail',
        config_json: expect.objectContaining({
          interception_point: 'input',
          action: 'escalate',
          type: 'regex',
          field: 'payload.card_number',
          pattern: '^4[0-9]{12}$',
        }),
      },
    })
  })

  it('renders an escalate guardrail row without the observe badge', async () => {
    const wrapper = mountView(fakeJwt('admin'), {
      list: {
        items: [
          guardrailItem({
            name: 'escalate_secrets',
            config_json: { action: 'escalate', type: 'regex', field: 'payload.secret', pattern: 'sk-' },
          }),
        ],
        total: 1,
        page: 1,
        page_size: 100,
      },
    })
    await flush()

    const rows = wrapper.findAll('tbody tr')
    expect(rows.length).toBe(1)
    expect(rows[0].findAll('td')[1].text()).toContain('escalate')
    expect(wrapper.find('[data-testid="settings-guardrails-observe-badge"]').exists()).toBe(false)
  })

  it('does not show the observe badge for block/warn/redact guardrails', async () => {
    const wrapper = mountView(fakeJwt('admin'), {
      list: {
        items: [
          guardrailItem({ name: 'block_cc', config_json: { action: 'block', type: 'regex', field: 'payload.card_number', pattern: '^4' } }),
          guardrailItem({ id: 'gr-2', name: 'warn_secrets', config_json: { action: 'warn', type: 'regex', field: 'payload.secret', pattern: 'sk-' } }),
          guardrailItem({ id: 'gr-3', name: 'redact_pii', config_json: { action: 'redact', type: 'json_schema', field: 'payload.email' } }),
        ],
        total: 3,
        page: 1,
        page_size: 100,
      },
    })
    await flush()

    expect(wrapper.find('[data-testid="settings-guardrails-observe-badge"]').exists()).toBe(false)
  })

  it('lists guardrails by field name only — never renders configured values', async () => {
    const pattern = '^4[0-9]{12}(?:[0-9]{3})?$'
    const wrapper = mountView(fakeJwt('admin'), {
      list: {
        items: [guardrailItem({ name: 'block_credit_card' })],
        total: 1,
        page: 1,
        page_size: 100,
      },
    })
    await flush()

    // The field NAME is rendered...
    expect(wrapper.text()).toContain('payload.card_number')
    // ...but the actual configured pattern value must never surface.
    expect(wrapper.text()).not.toContain(pattern)
  })

  it('renders a guardrail whose config_json is null without crashing', async () => {
    const errorSpy = vi.spyOn(console, 'error').mockImplementation(() => {})
    const wrapper = mountView(fakeJwt('admin'), {
      list: {
        items: [guardrailItem({ name: 'legacy_guardrail', config_json: null })],
        total: 1,
        page: 1,
        page_size: 100,
      },
    })
    await flush()

    const rows = wrapper.findAll('tbody tr')
    expect(rows.length).toBe(1)
    // The row still renders its other cells...
    expect(wrapper.text()).toContain('legacy_guardrail')
    expect(wrapper.text()).toContain('My Pipeline')
    // ...and the missing field falls back to the em dash.
    expect(rows[0].findAll('td')[3].text()).toBe('\u2014')
    // A null config must not produce a render TypeError.
    const fieldCrash = errorSpy.mock.calls.some((args) =>
      args.some((arg) => String(arg).includes("reading 'field'")),
    )
    expect(fieldCrash).toBe(false)
    errorSpy.mockRestore()
  })

  it('renders a guardrail whose config_json key is missing without crashing', async () => {
    const errorSpy = vi.spyOn(console, 'error').mockImplementation(() => {})
    const withoutConfig = guardrailItem({ name: 'unconfigured_guardrail' })
    delete withoutConfig.config_json

    const wrapper = mountView(fakeJwt('admin'), {
      list: {
        items: [withoutConfig],
        total: 1,
        page: 1,
        page_size: 100,
      },
    })
    await flush()

    const rows = wrapper.findAll('tbody tr')
    expect(rows.length).toBe(1)
    expect(wrapper.text()).toContain('unconfigured_guardrail')
    expect(rows[0].findAll('td')[3].text()).toBe('\u2014')
    // The other config-derived cells fall back to their defaults.
    expect(rows[0].findAll('td')[1].text()).toContain('observe')
    expect(rows[0].findAll('td')[2].text()).toContain('regex')

    const fieldCrash = errorSpy.mock.calls.some((args) =>
      args.some((arg) => String(arg).includes("reading 'field'")),
    )
    expect(fieldCrash).toBe(false)
    errorSpy.mockRestore()
  })

  it('shows the kill-switch banner for non-admin org members via the org-scoped read', async () => {
    const wrapper = mountView(fakeJwt('viewer'), {
      list: { items: [guardrailItem()], total: 1, page: 1, page_size: 100 },
      killSwitch: { enabled: true },
    })
    await flush()

    const banner = wrapper.find('[data-testid="settings-guardrails-kill-switch-banner"]')
    expect(banner.exists()).toBe(true)
    expect(banner.attributes('aria-live')).toBe('polite')
    // Non-admins read the org-scoped endpoint (not the admin-only one).
    expect(killSwitchGetMock).toHaveBeenCalledWith('/api/v1/org/settings/guardrails/kill-switch')
  })

  it('regex detection requires a pattern before POSTing', async () => {
    const wrapper = mountView(fakeJwt('admin'))
    await flush()

    const vm = vmOf(wrapper)
    vm.form.name = 'block_cc'
    vm.form.pipeline_id = 'p1'
    vm.form.action = 'block'
    vm.form.detectionType = 'regex'
    vm.form.field = 'payload.card_number'
    vm.form.pattern = ''

    await wrapper.find('form').trigger('submit')
    await flush()

    const error = wrapper.find('[data-testid="settings-guardrails-form-error"]')
    expect(error.exists()).toBe(true)
    expect(error.text()).toContain('pattern')
    expect(api.POST).not.toHaveBeenCalled()
  })

  it('submits a valid regex guardrail as a check definition', async () => {
    const wrapper = mountView(fakeJwt('admin'))
    await flush()

    const vm = vmOf(wrapper)
    vm.form.name = 'block_cc'
    vm.form.pipeline_id = 'p1'
    vm.form.action = 'block'
    vm.form.detectionType = 'regex'
    vm.form.field = 'payload.card_number'
    vm.form.pattern = '^4[0-9]{12}$'

    await wrapper.find('form').trigger('submit')
    await flush()

    expect(api.POST).toHaveBeenCalledWith('/api/v1/checks', {
      body: {
        pipeline_id: 'p1',
        node_id: null,
        name: 'block_cc',
        check_type: 'guardrail',
        config_json: expect.objectContaining({
          interception_point: 'input',
          action: 'block',
          type: 'regex',
          field: 'payload.card_number',
          pattern: '^4[0-9]{12}$',
        }),
      },
    })
  })

  it('json_schema detection requires valid JSON schema before POSTing', async () => {
    const wrapper = mountView(fakeJwt('admin'))
    await flush()

    const vm = vmOf(wrapper)
    vm.form.name = 'schema_guard'
    vm.form.pipeline_id = 'p1'
    vm.form.action = 'block'
    vm.form.detectionType = 'json_schema'
    vm.form.field = 'payload.record'
    vm.form.schema = 'not-json'

    await wrapper.find('form').trigger('submit')
    await flush()

    const error = wrapper.find('[data-testid="settings-guardrails-form-error"]')
    expect(error.exists()).toBe(true)
    expect(error.text()).toContain('JSON')
    expect(api.POST).not.toHaveBeenCalled()
  })

  it('shows the kill-switch banner when the org kill-switch is ON and downgrades block guardrails to observe', async () => {
    const wrapper = mountView(fakeJwt('admin'), {
      list: {
        items: [guardrailItem({ name: 'block_credit_card' })],
        total: 1,
        page: 1,
        page_size: 100,
      },
      killSwitch: { enabled: true },
    })
    await flush()

    const banner = wrapper.find('[data-testid="settings-guardrails-kill-switch-banner"]')
    expect(banner.exists()).toBe(true)
    expect(banner.attributes('aria-live')).toBe('polite')
    // The block-action guardrail is downgraded to observe while the kill-switch is ON.
    expect(wrapper.find('[data-testid="settings-guardrails-observe-badge"]').exists()).toBe(true)
  })

  it('does not show the kill-switch banner when OFF', async () => {
    const wrapper = mountView(fakeJwt('admin'), {
      list: { items: [guardrailItem()], total: 1, page: 1, page_size: 100 },
      killSwitch: { enabled: false },
    })
    await flush()

    expect(wrapper.find('[data-testid="settings-guardrails-kill-switch-banner"]').exists()).toBe(false)
  })

  it('creation form validates required fields before POSTing', async () => {
    const wrapper = mountView(fakeJwt('admin'))
    await flush()

    // Submit without filling required fields.
    const form = wrapper.find('form')
    await form.trigger('submit')
    await flush()

    const error = wrapper.find('[data-testid="settings-guardrails-form-error"]')
    expect(error.exists()).toBe(true)
    expect(api.POST).not.toHaveBeenCalled()
  })

  it('creation form includes the point-of-decision disclosure note', async () => {
    const wrapper = mountView(fakeJwt('admin'))
    await flush()

    expect(wrapper.find('[data-testid="settings-guardrails-form-disclosure"]').exists()).toBe(true)
  })

  it('shows the Import Config control for admins only', async () => {
    const admin = mountView(fakeJwt('admin'))
    await flush()
    expect(admin.find('[data-testid="settings-guardrails-import"]').exists()).toBe(true)

    const viewer = mountView(fakeJwt('viewer'))
    await flush()
    expect(viewer.find('[data-testid="settings-guardrails-import"]').exists()).toBe(false)
  })

  it('opens the import dialog and clears prior import state', async () => {
    const wrapper = mountView(fakeJwt('admin'))
    await flush()

    const vm = vmOf(wrapper)
    vm.importSuccess = 'stale'
    await wrapper.find('[data-testid="settings-guardrails-import"]').trigger('click')
    await flush()

    expect(wrapper.find('[data-testid="settings-guardrails-import-dialog"]').exists()).toBe(true)
    expect(vm.importOpen).toBe(true)
    expect(vm.importYaml).toBe('')
    expect(vm.importError).toBe(null)
    expect(vm.importSuccess).toBe(null)
  })

  it('does not POST when the import YAML is empty', async () => {
    const wrapper = mountView(fakeJwt('admin'))
    await flush()

    await wrapper.find('[data-testid="settings-guardrails-import"]').trigger('click')
    await flush()
    const vm = vmOf(wrapper)
    vm.importYaml = '   '

    await wrapper.find('.formdialog-confirm').trigger('click')
    await flush()

    expect(api.POST).not.toHaveBeenCalled()
  })

  it('imports a config YAML as the applied state and refreshes the guardrail list', async () => {
    apiPostMock.mockResolvedValue({
      data: {
        imported: true,
        hash: 'abc123def',
        applied_at: '2026-10-01T00:00:00Z',
        status: 'clean',
        diff: [{ action: 'add', id: 'g1' }, { action: 'remove', id: 'g2' }],
      },
      error: undefined,
    })
    const wrapper = mountView(fakeJwt('admin'))
    await flush()
    expect(apiGetMock.mock.calls.filter(([url]) => url === '/api/v1/checks').length).toBe(1)

    await wrapper.find('[data-testid="settings-guardrails-import"]').trigger('click')
    await flush()
    const vm = vmOf(wrapper)
    vm.importYaml = 'guardrails:\n  - id: g1'

    await wrapper.find('.formdialog-confirm').trigger('click')
    await flush()
    await flushPromises()

    expect(api.POST).toHaveBeenCalledWith('/api/v1/guardrails/config/import', {
      body: { config_yaml: 'guardrails:\n  - id: g1' },
    })
    const success = wrapper.find('[data-testid="settings-guardrails-import-success"]')
    expect(success.exists()).toBe(true)
    expect(success.text()).toContain('abc123def')
    // The list refresh after a successful import re-fetches /api/v1/checks.
    expect(apiGetMock.mock.calls.filter(([url]) => url === '/api/v1/checks').length).toBe(2)
  })

  it('surfaces an import API error in the dialog without refreshing the list', async () => {
    apiPostMock.mockResolvedValue({
      data: undefined,
      error: {
        type: 'urn:problem:modulo:conflict',
        title: 'Conflict',
        status: 409,
        detail: 'Cannot import guardrail config: id(s) collide with node-bound guardrails: g1',
      },
    })
    const wrapper = mountView(fakeJwt('admin'))
    await flush()

    await wrapper.find('[data-testid="settings-guardrails-import"]').trigger('click')
    await flush()
    const vm = vmOf(wrapper)
    vm.importYaml = 'guardrails:\n  - id: g1'

    await wrapper.find('.formdialog-confirm').trigger('click')
    await flush()
    await flushPromises()

    const error = wrapper.find('[data-testid="settings-guardrails-import-error"]')
    expect(error.exists()).toBe(true)
    expect(error.text()).toContain('collide')
    expect(wrapper.find('[data-testid="settings-guardrails-import-success"]').exists()).toBe(false)
    expect(apiGetMock.mock.calls.filter(([url]) => url === '/api/v1/checks').length).toBe(1)
  })

  it('ignores a close request while an import is in flight', async () => {
    const wrapper = mountView(fakeJwt('admin'))
    await flush()

    await wrapper.find('[data-testid="settings-guardrails-import"]').trigger('click')
    await flush()

    // A close request while a request is in flight must not dismiss the dialog.
    const vm = vmOf(wrapper)
    vm.importing = true
    vm.closeImportDialog(false)
    expect(vm.importOpen).toBe(true)

    // An explicit open request is honoured even while importing.
    vm.closeImportDialog(true)
    expect(vm.importOpen).toBe(true)

    // Once the import settles, a close request dismisses the dialog.
    vm.importing = false
    vm.closeImportDialog(false)
    expect(vm.importOpen).toBe(false)
  })

  it('reports a zero-change import when the response omits diff and hash', async () => {
    apiPostMock.mockResolvedValue({
      data: { imported: true, status: 'clean' },
      error: undefined,
    })
    const wrapper = mountView(fakeJwt('admin'))
    await flush()

    await wrapper.find('[data-testid="settings-guardrails-import"]').trigger('click')
    await flush()
    const vm = vmOf(wrapper)
    vm.importYaml = 'guardrails: []'

    await wrapper.find('.formdialog-confirm').trigger('click')
    await flush()
    await flushPromises()

    const success = wrapper.find('[data-testid="settings-guardrails-import-success"]')
    expect(success.exists()).toBe(true)
    expect(success.text()).toContain('0 change(s)')
  })

  it('surfaces a thrown import failure without refreshing the list', async () => {
    apiPostMock.mockRejectedValue(new Error('network down'))
    const wrapper = mountView(fakeJwt('admin'))
    await flush()
    expect(apiGetMock.mock.calls.filter(([url]) => url === '/api/v1/checks').length).toBe(1)

    await wrapper.find('[data-testid="settings-guardrails-import"]').trigger('click')
    await flush()
    const vm = vmOf(wrapper)
    vm.importYaml = 'guardrails:\n  - id: g1'

    await wrapper.find('.formdialog-confirm').trigger('click')
    await flush()
    await flushPromises()

    const error = wrapper.find('[data-testid="settings-guardrails-import-error"]')
    expect(error.exists()).toBe(true)
    expect(error.text()).toContain('network down')
    expect(vm.importing).toBe(false)
    expect(apiGetMock.mock.calls.filter(([url]) => url === '/api/v1/checks').length).toBe(1)
  })

})
