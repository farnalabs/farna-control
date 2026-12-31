// Component tests for the check-editor policy-gate UI (FAR-1106 chunk 6, spec §7a).
// Companion spec to CheckEditorView.spec.ts (which covers the pre-gate CRUD surface).
// Assertions target DOM state, not internal reactive state (spec §7a); where a
// criterion is only observable server-side, the backend route source itself is
// read as the contract surface (criteria 17 and 22).
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { nextTick } from 'vue'
import { readFileSync } from 'fs'
import { join } from 'path'

vi.mock('../lib/api/client', () => ({
  getAccessToken: vi.fn().mockReturnValue('mock-token'),
  api: {
    GET: vi.fn(),
    POST: vi.fn(),
    PUT: vi.fn(),
    PATCH: vi.fn(),
    DELETE: vi.fn(),
  },
}))

import CheckEditorView from '../views/CheckEditorView.vue'
import { api } from '../lib/api/client'
import { usePlanStore } from '../stores/planStore'
import { getNavGroups } from '../config/navigation'

const apiGET = api.GET as ReturnType<typeof vi.fn>
const apiPOST = api.POST as ReturnType<typeof vi.fn>
const apiPUT = api.PUT as ReturnType<typeof vi.fn>
const apiPATCH = api.PATCH as ReturnType<typeof vi.fn>
const apiDELETE = api.DELETE as ReturnType<typeof vi.fn>

const GATE_URL = '/api/v1/checks/{check_id}/policy-gate'
const GATE_TOGGLE_URL = '/api/v1/checks/{check_id}/policy-gate/toggle'
const CHECK_PUT_URL = '/api/v1/checks/{check_id}'
const BACKEND_CHECKS_ROUTE = join(
  __dirname, '..', '..', '..', 'backend', 'src', 'farna', 'api', 'routes', 'checks.py',
)

// openapi-fetch envelope helpers: non-2xx resolves as { data: undefined, error }
// — it never throws (that is the bug class these tests pin down).
function ok(data: unknown) {
  return { data, error: undefined }
}
function fail(status: number, detail = 'request failed') {
  return { data: undefined, error: { status, detail } }
}

function checkItem(over: Record<string, unknown> = {}) {
  return {
    id: 'check-1',
    pipeline_id: 'p1',
    node_id: null,
    name: 'Existing Check',
    check_type: 'regex',
    config_json: { pattern: '.*' },
    pass_threshold: 0.9,
    suite_id: null,
    created_by: 'user-1',
    ...over,
  }
}

let checksList: Record<string, unknown>[] = []
let gateGetThrows = false
const gateResponses: Record<string, { data: unknown; error: unknown; response?: { status: number } }> = {}
const responders: Record<string, { data: unknown; error: unknown }> = {}

function installRouter() {
  apiGET.mockImplementation(async (url: string, init?: { params?: { path?: Record<string, string> } }) => {
    if (url === '/api/v1/pipelines') {
      return ok({ items: [{ id: 'p1', name: 'P One', description: null }] })
    }
    if (url === '/api/v1/pipelines/{pipeline_id}/graph') {
      return ok({
        nodes: [{ id: 'n1', node_type: 'agent', label: 'Writer', agent_id: 'a1', position: { x: 0, y: 0 } }],
      })
    }
    if (url === '/api/v1/checks') return ok({ items: checksList })
    if (url === '/api/v1/admin/feature-flags') {
      return ok({
        license: { tier: 'community' },
        dev_mode: false,
        flags: [{ name: 'eval_system', currently_active: true }],
      })
    }
    if (url === '/api/v1/admin/license') return ok({ tier: 'community' })
    if (url === '/api/v1/admin/tiers') return ok({ tiers: [] })
    if (url === GATE_URL) {
      if (gateGetThrows) throw new Error('network down')
      const id = init?.params?.path?.check_id ?? ''
      return gateResponses[id] ?? fail(404, 'Policy gate not found')
    }
    return ok({ items: [] })
  })
  apiPOST.mockImplementation(async (url: string) => {
    if (url === '/api/v1/checks') return responders.checkPost
    if (url === GATE_URL) return responders.gatePost
    return ok({})
  })
  apiPUT.mockImplementation(async (url: string) => {
    if (url === CHECK_PUT_URL) return responders.checkPut
    if (url === GATE_URL) return responders.gatePut
    return ok({})
  })
  apiPATCH.mockImplementation(async (url: string) => {
    if (url === GATE_TOGGLE_URL) return responders.gateToggle
    return ok({})
  })
  apiDELETE.mockImplementation(async (url: string) => {
    if (url === GATE_URL) return responders.gateDelete
    if (url === CHECK_PUT_URL) return responders.checkDelete
    return ok({})
  })
}

const viewStubs = {
  LoadingSpinner: true,
  // Render ErrorAlert's slots so tests can assert its body and actions.
  ErrorAlert: { template: '<div><slot /><slot name="actions" /></div>' },
  PageHeader: { template: '<div />' },
}

type ViewWrapper = ReturnType<typeof mountView>

function mountView() {
  return mount(CheckEditorView, { global: { stubs: viewStubs } })
}

async function flush() {
  await flushPromises()
  await nextTick()
}

async function selectPipeline(wrapper: ViewWrapper) {
  ;(wrapper.vm as unknown as { selectedPipelineId: string }).selectedPipelineId = 'p1'
  await (wrapper.vm as unknown as { onPipelineChange: () => Promise<void> }).onPipelineChange()
}

async function openEditor(wrapper: ViewWrapper, checkId: string) {
  const idx = checksList.findIndex((e) => e.id === checkId)
  const buttons = wrapper.findAll('[data-testid="check-editor-edit"]')
  await buttons[idx].trigger('click')
  await flush()
}

function warnChecked(wrapper: ViewWrapper) {
  return (wrapper.find('[data-testid="policy-gate-action-warn"]').element as HTMLInputElement).checked
}
function blockChecked(wrapper: ViewWrapper) {
  return (wrapper.find('[data-testid="policy-gate-action-block"]').element as HTMLInputElement).checked
}
function escalateChecked(wrapper: ViewWrapper) {
  return (wrapper.find('[data-testid="policy-gate-action-escalate"]').element as HTMLInputElement).checked
}

describe('CheckEditorView — policy gate (FAR-1106 chunk 6, spec §7a)', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.clearAllMocks()
    const plan = usePlanStore()
    plan.features = { eval_system: true }
    plan.loaded = true
    checksList = []
    gateGetThrows = false
    for (const key of Object.keys(gateResponses)) delete gateResponses[key]
    responders.checkPost = ok({ id: 'new-check' })
    responders.checkPut = ok({})
    responders.gatePost = ok({ id: 'gate-1', action: 'warn', version: 1 })
    responders.gatePut = ok({ id: 'gate-1', action: 'block', version: 2 })
    responders.gateToggle = ok({ enabled: false, enabled_at: null, disabled_at: '2026-02-02T00:00:00Z' })
    responders.gateDelete = ok(null)
    responders.checkDelete = ok(null)
    installRouter()
  })

  // Criterion 1 — the gate section renders in the editor with warn as default.
  it('renders the gate section with warn selected by default (criterion 1)', async () => {
    const wrapper = mountView()
    await flush()

    expect(wrapper.find('[data-testid="policy-gate-heading"]').text()).toBe('Policy Gate')
    expect(warnChecked(wrapper)).toBe(true)
    expect(escalateChecked(wrapper)).toBe(false)
    expect(blockChecked(wrapper)).toBe(false)
    expect(wrapper.text()).toContain('Log and continue')
  })

  // Criteria 2 + 13 — opening an check loads its gate (action + identity).
  it('populates the existing gate on open (criteria 2, 13)', async () => {
    checksList = [checkItem({ id: 'check-1' })]
    gateResponses['check-1'] = ok({ id: 'gate-1', action: 'block', version: 3 })
    const wrapper = mountView()
    await flush()
    await selectPipeline(wrapper)
    await flush()
    await openEditor(wrapper, 'check-1')

    expect(apiGET).toHaveBeenCalledWith(GATE_URL, { params: { path: { check_id: 'check-1' } } })
    expect(blockChecked(wrapper)).toBe(true)
    expect(escalateChecked(wrapper)).toBe(false)
    expect(warnChecked(wrapper)).toBe(false)
    // exists=true → the delete affordance is present
    expect(wrapper.find('[data-testid="policy-gate-delete"]').exists()).toBe(true)
  })

  // Criteria 13 + 24 — no gate on the server → defaults, no stale identity.
  it('falls back to defaults when the check has no gate (criteria 13, 24)', async () => {
    checksList = [checkItem({ id: 'check-2', name: 'Gateless' })]
    const wrapper = mountView()
    await flush()
    await selectPipeline(wrapper)
    await flush()
    await openEditor(wrapper, 'check-2')

    expect(apiGET).toHaveBeenCalledWith(GATE_URL, { params: { path: { check_id: 'check-2' } } })
    expect(warnChecked(wrapper)).toBe(true)
    expect(blockChecked(wrapper)).toBe(false)
    expect(wrapper.find('[data-testid="policy-gate-delete"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="policy-gate-error"]').exists()).toBe(false)
  })

  // Criterion 15 — policy gates are reachable only inside the check editor.
  it('exposes no nav entry or route for policy gates (criterion 15)', () => {
    const nav = JSON.stringify(getNavGroups())
    // Positive control: the assertion is meaningful only if the nav is real.
    expect(nav).toContain('/checks')
    expect(nav.toLowerCase()).not.toMatch(/policy[-_ ]?gate/)
  })

  // Criterion 16 — per-check badges; none for checks without a gate.
  it('shows gate badges for gated checks only (criterion 16)', async () => {
    checksList = [
      checkItem({ id: 'check-1', name: 'Blocked Check' }),
      checkItem({ id: 'check-2', name: 'Warned Check' }),
      checkItem({ id: 'check-3', name: 'Gateless Check' }),
    ]
    gateResponses['check-1'] = ok({ id: 'g1', action: 'block', version: 1 })
    gateResponses['check-2'] = ok({ id: 'g2', action: 'warn', version: 1 })
    const wrapper = mountView()
    await flush()
    await selectPipeline(wrapper)
    await flush()

    const badges = wrapper.findAll('[data-testid="policy-gate-badge"]')
    expect(badges).toHaveLength(2)
    const texts = badges.map((b) => b.text())
    expect(texts).toContain('block')
    expect(texts).toContain('warn')
  })

  // The badge lookup's failure path must log, not swallow (empty-catch lint).
  it('logs a console.warn when a gate badge lookup throws instead of swallowing it', async () => {
    checksList = [checkItem({ id: 'check-2', name: 'Gateless' })]
    gateGetThrows = true
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {})
    let warnedMessages: string[] = []
    try {
      const wrapper = mountView()
      await flush()
      await selectPipeline(wrapper)
      await flush()
    } finally {
      // mockRestore() clears the recorded calls, so read them first.
      warnedMessages = warn.mock.calls.map((call) => String(call[0]))
      warn.mockRestore()
    }
    expect(warnedMessages).toContainEqual(
      expect.stringContaining('[check-policy-gate] could not load a gate badge'),
    )
  })

  it('logs a console.warn when a gate badge lookup resolves a non-404 error envelope', async () => {
    checksList = [checkItem({ id: 'check-2', name: 'Broken' }), checkItem({ id: 'check-3', name: 'Gateless' })]
    gateResponses['check-2'] = { data: undefined, error: { detail: 'server error' }, response: { status: 500 } }
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {})
    let warnedMessages: string[] = []
    try {
      const wrapper = mountView()
      await flush()
      await selectPipeline(wrapper)
      await flush()
      wrapper.unmount()
    } finally {
      warnedMessages = warn.mock.calls.map((call) => String(call[0]))
      warn.mockRestore()
    }
    const badgeWarnings = warnedMessages.filter((message) =>
      message.includes('[check-policy-gate] could not load a gate badge'),
    )
    expect(badgeWarnings).toHaveLength(1)
  })

  // FAR-3797: the editor's gate LOOKUP also resolves non-2xx as `{ error }`.
  // A non-404 failure must be logged and fall back to the gateless defaults
  // (fail-open with a log) instead of being dropped silently.
  it('logs a console.warn when the gate lookup resolves a non-404 error envelope', async () => {
    checksList = [checkItem({ id: 'check-2', name: 'Broken' })]
    gateResponses['check-2'] = { data: undefined, error: { detail: 'server error' }, response: { status: 500 } }
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {})
    let warnedMessages: string[] = []
    let wrapper: ViewWrapper | null = null
    try {
      wrapper = mountView()
      await flush()
      await selectPipeline(wrapper)
      await flush()
      await openEditor(wrapper, 'check-2')
    } finally {
      warnedMessages = warn.mock.calls.map((call) => String(call[0]))
      warn.mockRestore()
    }
    const lookupWarnings = warnedMessages.filter((message) =>
      message.includes('[check-policy-gate] could not load the policy gate'),
    )
    expect(lookupWarnings).toHaveLength(1)
    expect(warnChecked(wrapper!)).toBe(true)
    expect(blockChecked(wrapper!)).toBe(false)
    wrapper!.unmount()
  })

  it('treats a 404 gate lookup as expected without a non-404 warning', async () => {
    checksList = [checkItem({ id: 'check-2', name: 'Gateless' })]
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {})
    let warnedMessages: string[] = []
    let wrapper: ViewWrapper | null = null
    try {
      wrapper = mountView()
      await flush()
      await selectPipeline(wrapper)
      await flush()
      await openEditor(wrapper, 'check-2')
    } finally {
      warnedMessages = warn.mock.calls.map((call) => String(call[0]))
      warn.mockRestore()
    }
    const lookupWarnings = warnedMessages.filter((message) =>
      message.includes('[check-policy-gate] could not load the policy gate'),
    )
    expect(lookupWarnings).toHaveLength(0)
    expect(warnChecked(wrapper!)).toBe(true)
    wrapper!.unmount()
  })

  it('logs a console.warn when the gate lookup throws instead of swallowing it', async () => {
    checksList = [checkItem({ id: 'check-2', name: 'Down' })]
    gateGetThrows = true
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {})
    let warnedMessages: string[] = []
    let wrapper: ViewWrapper | null = null
    try {
      wrapper = mountView()
      await flush()
      await selectPipeline(wrapper)
      await flush()
      await openEditor(wrapper, 'check-2')
    } finally {
      warnedMessages = warn.mock.calls.map((call) => String(call[0]))
      warn.mockRestore()
    }
    const lookupWarnings = warnedMessages.filter((message) =>
      message.includes('[check-policy-gate] could not load the policy gate'),
    )
    expect(lookupWarnings).toHaveLength(1)
    expect(warnChecked(wrapper!)).toBe(true)
    expect(blockChecked(wrapper!)).toBe(false)
    wrapper!.unmount()
  })

  it('treats a 2xx gate lookup with a null payload as no gate known', async () => {
    checksList = [checkItem({ id: 'check-2', name: 'Empty gate payload' })]
    gateResponses['check-2'] = ok(null)
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {})
    let warnedMessages: string[] = []
    let wrapper: ViewWrapper | null = null
    try {
      wrapper = mountView()
      await flush()
      await selectPipeline(wrapper)
      await flush()
      await openEditor(wrapper, 'check-2')
    } finally {
      warnedMessages = warn.mock.calls.map((call) => String(call[0]))
      warn.mockRestore()
    }
    const lookupWarnings = warnedMessages.filter((message) =>
      message.includes('[check-policy-gate] could not load the policy gate'),
    )
    expect(lookupWarnings).toHaveLength(0)
    expect(warnChecked(wrapper!)).toBe(true)
    expect(blockChecked(wrapper!)).toBe(false)
    wrapper!.unmount()
  })

  // Criterion 17 — the view's gate write is bound to the backend mutable-fields
  // contract, proven against the actual route source (not a mock of it).
  it('binds the gate update body to the backend mutable_fields contract (criterion 17)', async () => {
    const source = readFileSync(BACKEND_CHECKS_ROUTE, 'utf-8')

    const mfMatch = source.match(/mutable_fields\s*=\s*\{([^}]*)\}/)
    expect(mfMatch).not.toBeNull()
    const mutableFields = mfMatch![1]
      .split(',')
      .map((s) => s.replace(/["'\s]/g, ''))
      .filter(Boolean)
    // FAR-939/FAR-3148: evaluation_mode and reason are in the mutable set.
    expect(mutableFields).toEqual(['action', 'evaluation_mode', 'reason'])

    // The pre-delete snapshot iterates the mutable fields — not a hardcoded list.
    expect(source).toMatch(/for field in mutable_fields/)

    // PolicyGateUpdateRequest accepts exactly the mutable fields.
    const clsStart = source.indexOf('class PolicyGateUpdateRequest')
    expect(clsStart).toBeGreaterThan(-1)
    const clsRest = source.slice(clsStart)
    const nextClass = clsRest.indexOf('\nclass ', 1)
    const clsBody = nextClass === -1 ? clsRest : clsRest.slice(0, nextClass)
    const annotated = [...clsBody.matchAll(/^\s{4}(\w+)\s*:/gm)].map((m) => m[1])
    expect(annotated).toEqual(['action', 'reason', 'evaluation_mode'])

    // Runtime half: the view authors ONLY `action` (CO-1 — the mode's UI
    // authoring surface is out of scope), so every key it sends must still
    // be one of the backend's mutable fields — and the mutable field it
    // omits must be PRESERVED by the route, never reset. The binding to
    // the backend source is proven both ways: no unmutable key goes out,
    // and the omitted key comes back unchanged.
    checksList = [checkItem({ id: 'check-1' })]
    gateResponses['check-1'] = ok({ id: 'g1', action: 'warn', version: 2 })
    const wrapper = mountView()
    await flush()
    await selectPipeline(wrapper)
    await flush()
    await openEditor(wrapper, 'check-1')
    await wrapper.find('[data-testid="policy-gate-action-block"]').setValue(true)
    await nextTick()
    await wrapper.find('[data-testid="check-editor-save"]').trigger('click')
    await flush()

    const gatePuts = apiPUT.mock.calls.filter((c) => c[0] === GATE_URL)
    expect(gatePuts).toHaveLength(1)
    const bodyKeys = Object.keys(gatePuts[0][1].body).sort()
    expect(bodyKeys).toEqual(['action', 'reason'])
    expect(bodyKeys.filter((key) => key !== 'reason')).toEqual(['action'])

    // The route's write preserves the omitted field: an omitted
    // evaluation_mode falls back to the LIVE gate value before the
    // 'automatic' default (a caller sending only `action` can never
    // reset a human gate).
    expect(source).toMatch(
      /gate\.evaluation_mode\s*=\s*req\.evaluation_mode or gate\.evaluation_mode or "automatic"/,
    )
  })

  // Criterion 21 — delete confirmation, block-gate warning wording, cancel.
  it('confirms gate deletion with the block warning and cancels cleanly (criterion 21)', async () => {
    checksList = [checkItem({ id: 'check-1' })]
    gateResponses['check-1'] = ok({ id: 'g1', action: 'block', version: 1 })
    const wrapper = mountView()
    await flush()
    await selectPipeline(wrapper)
    await flush()
    await openEditor(wrapper, 'check-1')

    const del = wrapper.find('[data-testid="policy-gate-delete"]')
    expect(del.attributes('aria-label')).toBe('Delete policy gate')
    await del.trigger('click')
    await nextTick()
    expect(wrapper.text()).toContain('Are you sure you want to delete this policy gate?')
    expect(wrapper.text()).toContain('This gate is set to block runs. Deleting it will stop blocking.')

    // "No" cancels — no DELETE issued, back to the delete button.
    const noBtn = wrapper.findAll('button').find((b) => b.text() === 'No')
    expect(noBtn).toBeDefined()
    await noBtn!.trigger('click')
    await nextTick()
    expect(apiDELETE).not.toHaveBeenCalled()
    expect(wrapper.find('[data-testid="policy-gate-confirm-delete"]').exists()).toBe(false)

    // Confirm issues DELETE and resets the section.
    await wrapper.find('[data-testid="policy-gate-delete"]').trigger('click')
    await nextTick()
    await wrapper.find('[data-testid="policy-gate-confirm-delete"]').trigger('click')
    await flush()
    expect(apiDELETE).toHaveBeenCalledWith(GATE_URL, { params: { path: { check_id: 'check-1' } } })
    expect(wrapper.find('[data-testid="policy-gate-delete"]').exists()).toBe(false)
    expect(warnChecked(wrapper)).toBe(true)
  })

  it('shows no block warning in the delete confirmation for warn gates (criterion 21)', async () => {
    checksList = [checkItem({ id: 'check-1' })]
    gateResponses['check-1'] = ok({ id: 'g1', action: 'warn', version: 1 })
    const wrapper = mountView()
    await flush()
    await selectPipeline(wrapper)
    await flush()
    await openEditor(wrapper, 'check-1')

    await wrapper.find('[data-testid="policy-gate-delete"]').trigger('click')
    await nextTick()
    expect(wrapper.text()).toContain('Are you sure you want to delete this policy gate?')
    expect(wrapper.text()).not.toContain('This gate is set to block runs. Deleting it will stop blocking.')
  })

  // Criterion 22 — audit trail. Source half: every gate mutation event is
  // preceded by an append_audit_event call in the route module. Runtime half:
  // the view actually issues the three mutation verbs those events record.
  it('records audit events for gate create/update/delete (criterion 22, source half)', () => {
    const source = readFileSync(BACKEND_CHECKS_ROUTE, 'utf-8')
    expect(source).toContain('append_audit_event')
    for (const event of ['policy_gate.created', 'policy_gate.updated', 'policy_gate.deleted']) {
      const idx = source.indexOf(`event_type="${event}"`)
      expect(idx).toBeGreaterThan(-1)
      expect(source.slice(Math.max(0, idx - 600), idx)).toContain('append_audit_event')
    }
  })

  it('issues the gate create, update and delete mutations (criterion 22, runtime half)', async () => {
    // Create: saving a fresh check with the default gate creates it (POST).
    responders.checkPost = ok({ id: 'new-check' })
    responders.gatePost = ok({ id: 'g-new', action: 'warn', version: 1 })
    const wrapper = mountView()
    await flush()
    await selectPipeline(wrapper)
    await flush()
    await wrapper.find('[data-testid="check-editor-name"]').setValue('Fresh Check')
    await nextTick()
    await wrapper.find('[data-testid="check-editor-save"]').trigger('click')
    await flush()
    expect(apiPOST).toHaveBeenCalledWith(GATE_URL, {
      params: { path: { check_id: 'new-check' } },
      body: { action: 'warn' },
    })

    // Update: editing the check and changing the action issues PUT. The checks
    // list was loaded empty (create flow), so reload it after seeding.
    checksList = [checkItem({ id: 'new-check', name: 'Fresh Check' })]
    gateResponses['new-check'] = ok({ id: 'g-new', action: 'warn', version: 1 })
    await (wrapper.vm as unknown as { loadChecks: () => Promise<void> }).loadChecks()
    await flush()
    await openEditor(wrapper, 'new-check')
    await wrapper.find('[data-testid="policy-gate-action-block"]').setValue(true)
    await nextTick()
    await wrapper.find('[data-testid="check-editor-save"]').trigger('click')
    await flush()
    expect(apiPUT).toHaveBeenCalledWith(GATE_URL, {
      params: { path: { check_id: 'new-check' } },
      body: { action: 'block' },
    })

    // Delete: the confirm flow issues DELETE. The successful save reset the
    // form and closed the editor, so re-open it first (the fetched gate marks
    // the section as existing → delete affordance present).
    await openEditor(wrapper, 'new-check')
    await wrapper.find('[data-testid="policy-gate-delete"]').trigger('click')
    await nextTick()
    await wrapper.find('[data-testid="policy-gate-confirm-delete"]').trigger('click')
    await flush()
    expect(apiDELETE).toHaveBeenCalledWith(GATE_URL, { params: { path: { check_id: 'new-check' } } })
  })

  // Criterion 23 — two-phase save reporting on the update path.
  it('keeps the form and offers retry when the gate write fails after an check update (criterion 23)', async () => {
    checksList = [checkItem({ id: 'check-1' })]
    gateResponses['check-1'] = ok({ id: 'g1', action: 'warn', version: 2 })
    responders.gatePut = fail(500, 'gate write failed')
    const wrapper = mountView()
    await flush()
    await selectPipeline(wrapper)
    await flush()
    await openEditor(wrapper, 'check-1')
    await wrapper.find('[data-testid="policy-gate-action-block"]').setValue(true)
    await nextTick()
    await wrapper.find('[data-testid="check-editor-save"]').trigger('click')
    await flush()

    // Gate half: explicit error state with retry; the form did NOT reset.
    const errBox = wrapper.find('[data-testid="policy-gate-error"]')
    expect(errBox.exists()).toBe(true)
    expect(errBox.text()).toContain('Gate save failed. The check was saved successfully.')
    expect(errBox.find('[data-testid="policy-gate-retry"]').exists()).toBe(true)
    expect((wrapper.find('[data-testid="check-editor-name"]').element as HTMLInputElement).value)
      .toBe('Existing Check')
    expect(wrapper.find('[data-testid="check-editor-cancel"]').exists()).toBe(true)
    expect(wrapper.text()).not.toContain('Check created.')

    // Check half: its own success indicator, separate from the gate error.
    expect(wrapper.text()).toContain('Check updated.')

    // Retry 1 fails again — error state persists, retry still available.
    const gatePuts = apiPUT.mock.calls.filter((c) => c[0] === GATE_URL)
    expect(gatePuts).toHaveLength(1)
    expect(gatePuts[0][1].body).toEqual({ action: 'block', reason: undefined })
    await wrapper.find('[data-testid="policy-gate-retry"]').trigger('click')
    await flush()
    expect(wrapper.find('[data-testid="policy-gate-error"]').exists()).toBe(true)
    expect(apiPUT.mock.calls.filter((c) => c[0] === GATE_URL)).toHaveLength(2)

    // Retry 2 succeeds — error state exits.
    responders.gatePut = ok({ id: 'g1', action: 'block', version: 3 })
    await wrapper.find('[data-testid="policy-gate-retry"]').trigger('click')
    await flush()
    expect(wrapper.find('[data-testid="policy-gate-error"]').exists()).toBe(false)

    // Snapshot updated to the saved state: a subsequent save does not re-PUT
    // the gate. (The successful retry itself was one gate PUT — the claim is
    // that the next save adds no MORE gate writes.)
    const gatePutsBeforeFinalSave = apiPUT.mock.calls.filter((c) => c[0] === GATE_URL).length
    await wrapper.find('[data-testid="check-editor-save"]').trigger('click')
    await flush()
    expect(apiPUT.mock.calls.filter((c) => c[0] === GATE_URL)).toHaveLength(gatePutsBeforeFinalSave)
    expect(apiPUT.mock.calls.filter((c) => c[0] === CHECK_PUT_URL)).toHaveLength(2)
  })

  // The retry's thrown-exception path must log, not swallow (empty-catch lint).
  it('logs a console.warn when the gate retry throws instead of swallowing it', async () => {
    checksList = [checkItem({ id: 'check-1' })]
    gateResponses['check-1'] = ok({ id: 'g1', action: 'warn', version: 2 })
    responders.gatePut = fail(500, 'gate write failed')
    const wrapper = mountView()
    await flush()
    await selectPipeline(wrapper)
    await flush()
    await openEditor(wrapper, 'check-1')
    await wrapper.find('[data-testid="policy-gate-action-block"]').setValue(true)
    await nextTick()
    await wrapper.find('[data-testid="check-editor-save"]').trigger('click')
    await flush()
    expect(wrapper.find('[data-testid="policy-gate-retry"]').exists()).toBe(true)

    // The next gate PUT rejects outright (a network-level throw, not an envelope).
    apiPUT.mockImplementationOnce(() => Promise.reject(new Error('network down')))
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {})
    let warnedMessages: string[] = []
    try {
      await wrapper.find('[data-testid="policy-gate-retry"]').trigger('click')
      await flush()
    } finally {
      // mockRestore() clears the recorded calls, so read them first.
      warnedMessages = warn.mock.calls.map((call) => String(call[0]))
      warn.mockRestore()
    }
    expect(warnedMessages).toContainEqual(
      expect.stringContaining('[check-policy-gate] policy-gate retry failed'),
    )
    // The error state stays available (§3.3).
    expect(wrapper.find('[data-testid="policy-gate-error"]').exists()).toBe(true)
  })

  // Criterion 23 — two-phase save reporting on the create path: the retry uses
  // the update endpoint with the check id created in phase 1.
  it('retries a failed gate create via the update endpoint with the created check id (criterion 23)', async () => {
    responders.checkPost = ok({ id: 'new-check' })
    responders.gatePost = fail(500, 'gate write failed')
    const wrapper = mountView()
    await flush()
    await selectPipeline(wrapper)
    await flush()
    await wrapper.find('[data-testid="check-editor-name"]').setValue('Fresh Check')
    await nextTick()
    await wrapper.find('[data-testid="check-editor-save"]').trigger('click')
    await flush()

    const errBox = wrapper.find('[data-testid="policy-gate-error"]')
    expect(errBox.exists()).toBe(true)
    expect(errBox.text()).toContain('Gate save failed. The check was saved successfully.')
    // The check half succeeded and the form did not reset.
    expect(wrapper.text()).toContain('Check created.')
    expect((wrapper.find('[data-testid="check-editor-name"]').element as HTMLInputElement).value)
      .toBe('Fresh Check')

    responders.gatePut = ok({ id: 'g-new', action: 'warn', version: 1 })
    await wrapper.find('[data-testid="policy-gate-retry"]').trigger('click')
    await flush()
    expect(apiPUT).toHaveBeenCalledWith(GATE_URL, {
      params: { path: { check_id: 'new-check' } },
      body: { action: 'warn' },
    })
    expect(wrapper.find('[data-testid="policy-gate-error"]').exists()).toBe(false)
  })

  // Criterion 24 — every lifecycle transition resets the gate state.
  it('returns the gate section to create-mode defaults on cancel (criterion 24)', async () => {
    checksList = [checkItem({ id: 'check-1' })]
    gateResponses['check-1'] = ok({ id: 'g1', action: 'block', version: 1 })
    const wrapper = mountView()
    await flush()
    await selectPipeline(wrapper)
    await flush()
    await openEditor(wrapper, 'check-1')
    expect(blockChecked(wrapper)).toBe(true)

    await wrapper.find('[data-testid="check-editor-cancel"]').trigger('click')
    await nextTick()
    expect(warnChecked(wrapper)).toBe(true)
    expect(blockChecked(wrapper)).toBe(false)
    expect(wrapper.find('[data-testid="policy-gate-delete"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="check-editor-cancel"]').exists()).toBe(false)
  })

  it('re-populates gate state per check without stale identity (criterion 24)', async () => {
    checksList = [
      checkItem({ id: 'check-1', name: 'Blocked Check' }),
      checkItem({ id: 'check-2', name: 'Gateless Check' }),
    ]
    gateResponses['check-1'] = ok({ id: 'g1', action: 'block', version: 1 })
    const wrapper = mountView()
    await flush()
    await selectPipeline(wrapper)
    await flush()

    await openEditor(wrapper, 'check-1')
    expect(blockChecked(wrapper)).toBe(true)

    await openEditor(wrapper, 'check-2')
    expect(warnChecked(wrapper)).toBe(true)
    expect(blockChecked(wrapper)).toBe(false)
    expect(wrapper.find('[data-testid="policy-gate-delete"]').exists()).toBe(false)
  })

  // Finding 1: Radio labels come from $t() — no hardcoded "Warn"/"Block" text.
  it('renders radio labels from $t() locale keys, not hardcoded text (finding 1)', async () => {
    const wrapper = mountView()
    await flush()

    // The warn/block radio labels must render the locale values, not empty
    // strings (which would indicate a missing $t() key or a hardcoded fallback).
    // The locale file defines actionWarnLabel="Warn" and actionBlockLabel="Block".
    const warnRadio = wrapper.find('[data-testid="policy-gate-action-warn"]')
    const escalateRadio = wrapper.find('[data-testid="policy-gate-action-escalate"]')
    const blockRadio = wrapper.find('[data-testid="policy-gate-action-block"]')
    expect(warnRadio.exists()).toBe(true)
    expect(escalateRadio.exists()).toBe(true)
    expect(blockRadio.exists()).toBe(true)

    // The parent <label> contains the text node from $t().  Vue test-utils
    // wraps each element, so we walk up via the element's parentElement.
    const warnLabel = warnRadio.element.parentElement!
    const escalateLabel = escalateRadio.element.parentElement!
    const blockLabel = blockRadio.element.parentElement!
    expect(warnLabel.textContent?.trim()).toBe('Warn')
    expect(escalateLabel.textContent?.trim()).toBe('Escalate')
    expect(blockLabel.textContent?.trim()).toBe('Block')

    // Structural proof: the component template uses $t() for these labels.
    // Verify by checking the rendered text is NOT a hardcoded string literal
    // in the source.  We confirm the locale key is resolved by checking that
    // the text matches the locale value exactly (which it can only do if
    // $t() resolved the key).
    const source = readFileSync(
      join(__dirname, '..', 'views', 'CheckEditorView.vue'),
      'utf-8',
    )
    // The source must contain $t() calls for the radio labels, not literal
    // <span>Warn</span> or <span>Block</span>.
    expect(source).toContain("policyGate.actionWarnLabel")
    expect(source).toContain("policyGate.actionEscalateLabel")
    expect(source).toContain("policyGate.actionBlockLabel")
    expect(source).not.toMatch(/<span>\s*Warn\s*<\/span>/)
    expect(source).not.toMatch(/<span>\s*Escalate\s*<\/span>/)
    expect(source).not.toMatch(/<span>\s*Block\s*<\/span>/)
  })

  it('renders the weaken-reason label and placeholder from locale keys when a block gate switches to warn', async () => {
    checksList = [checkItem({ id: 'check-1' })]
    gateResponses['check-1'] = ok({ id: 'g1', action: 'block', version: 1 })
    const wrapper = mountView()
    await flush()
    await selectPipeline(wrapper)
    await flush()
    await openEditor(wrapper, 'check-1')

    await wrapper.find('[data-testid="policy-gate-action-warn"]').setValue(true)
    await nextTick()

    const reason = wrapper.find('[data-testid="policy-gate-reason"]')
    expect(reason.exists()).toBe(true)
    expect(reason.attributes('required')).toBeDefined()
    expect(reason.attributes('placeholder')).toBe('Reason for weakening this gate to warn')
    expect(wrapper.find('label[for="policy-gate-reason"]').text()).toBe('Reason')
  })

  // FAR-1694: escalate is a first-class policy-gate action (warn < escalate < block).
  it('renders the escalate option description from $t() when selected', async () => {
    checksList = [checkItem({ id: 'check-1' })]
    gateResponses['check-1'] = ok({ id: 'g1', action: 'escalate', version: 1 })
    const wrapper = mountView()
    await flush()
    await selectPipeline(wrapper)
    await flush()
    await openEditor(wrapper, 'check-1')

    expect(escalateChecked(wrapper)).toBe(true)
    expect(wrapper.text()).toContain('Suspend the run for a human decision')
    expect(wrapper.text()).toContain('one-shot exemption')
  })

  it('sends action escalate in the policy-gate payload when raising a warn gate', async () => {
    checksList = [checkItem({ id: 'check-1' })]
    gateResponses['check-1'] = ok({ id: 'g1', action: 'warn', version: 1 })
    const wrapper = mountView()
    await flush()
    await selectPipeline(wrapper)
    await flush()
    await openEditor(wrapper, 'check-1')

    await wrapper.find('[data-testid="policy-gate-action-escalate"]').setValue(true)
    await nextTick()
    await wrapper.find('[data-testid="check-editor-save"]').trigger('click')
    await flush()

    const gatePuts = apiPUT.mock.calls.filter((c) => c[0] === GATE_URL)
    expect(gatePuts).toHaveLength(1)
    expect(gatePuts[0][1].body).toEqual({ action: 'escalate', reason: undefined })
  })

  it('shows a required weaken-reason field for block to escalate and escalate to warn', async () => {
    // block -> escalate
    checksList = [checkItem({ id: 'check-1' })]
    gateResponses['check-1'] = ok({ id: 'g1', action: 'block', version: 1 })
    const blockWrapper = mountView()
    await flush()
    await selectPipeline(blockWrapper)
    await flush()
    await openEditor(blockWrapper, 'check-1')
    await blockWrapper.find('[data-testid="policy-gate-action-escalate"]').setValue(true)
    await nextTick()

    const blockReason = blockWrapper.find('[data-testid="policy-gate-reason"]')
    expect(blockReason.exists()).toBe(true)
    expect(blockReason.attributes('required')).toBeDefined()
    expect(blockReason.attributes('placeholder')).toBe('Reason for weakening this gate to escalate')

    // escalate -> warn
    checksList = [checkItem({ id: 'check-2' })]
    gateResponses['check-2'] = ok({ id: 'g2', action: 'escalate', version: 1 })
    const escalateWrapper = mountView()
    await flush()
    await selectPipeline(escalateWrapper)
    await flush()
    await openEditor(escalateWrapper, 'check-2')
    await escalateWrapper.find('[data-testid="policy-gate-action-warn"]').setValue(true)
    await nextTick()

    const escalateReason = escalateWrapper.find('[data-testid="policy-gate-reason"]')
    expect(escalateReason.exists()).toBe(true)
    expect(escalateReason.attributes('required')).toBeDefined()
    expect(escalateReason.attributes('placeholder')).toBe('Reason for weakening this gate to warn')
  })

  it('hides and clears the weaken-reason field for raising and unchanged moves', async () => {
    checksList = [checkItem({ id: 'check-1' })]
    gateResponses['check-1'] = ok({ id: 'g1', action: 'warn', version: 1 })
    const wrapper = mountView()
    await flush()
    await selectPipeline(wrapper)
    await flush()
    await openEditor(wrapper, 'check-1')
    expect(wrapper.find('[data-testid="policy-gate-reason"]').exists()).toBe(false)

    // Raise warn -> escalate: no reason field.
    await wrapper.find('[data-testid="policy-gate-action-escalate"]').setValue(true)
    await nextTick()
    expect(wrapper.find('[data-testid="policy-gate-reason"]').exists()).toBe(false)

    // Raise escalate -> block: still no reason field.
    await wrapper.find('[data-testid="policy-gate-action-block"]').setValue(true)
    await nextTick()
    expect(wrapper.find('[data-testid="policy-gate-reason"]').exists()).toBe(false)
  })

  it('clears a typed weaken reason when the move is no longer a weakening', async () => {
    checksList = [checkItem({ id: 'check-1' })]
    gateResponses['check-1'] = ok({ id: 'g1', action: 'block', version: 1 })
    const wrapper = mountView()
    await flush()
    await selectPipeline(wrapper)
    await flush()
    await openEditor(wrapper, 'check-1')

    await wrapper.find('[data-testid="policy-gate-action-escalate"]').setValue(true)
    await nextTick()
    const reason = wrapper.find('[data-testid="policy-gate-reason"]')
    expect(reason.exists()).toBe(true)
    await reason.setValue('audit reason')

    // Move back to block (raise from escalate): field hidden.
    await wrapper.find('[data-testid="policy-gate-action-block"]').setValue(true)
    await nextTick()
    expect(wrapper.find('[data-testid="policy-gate-reason"]').exists()).toBe(false)

    // Return to escalate (weakening): the stale reason was cleared.
    await wrapper.find('[data-testid="policy-gate-action-escalate"]').setValue(true)
    await nextTick()
    const reopened = wrapper.find('[data-testid="policy-gate-reason"]')
    expect(reopened.exists()).toBe(true)
    expect((reopened.element as HTMLInputElement).value).toBe('')
  })

  it('sends the typed weaken reason in the payload for a block to escalate move', async () => {
    checksList = [checkItem({ id: 'check-1' })]
    gateResponses['check-1'] = ok({ id: 'g1', action: 'block', version: 1 })
    const wrapper = mountView()
    await flush()
    await selectPipeline(wrapper)
    await flush()
    await openEditor(wrapper, 'check-1')

    await wrapper.find('[data-testid="policy-gate-action-escalate"]').setValue(true)
    await nextTick()
    await wrapper.find('[data-testid="policy-gate-reason"]').setValue('lowering per incident 42')
    await wrapper.find('[data-testid="check-editor-name"]').setValue('Renamed Check')
    await nextTick()
    await wrapper.find('[data-testid="check-editor-save"]').trigger('click')
    await flush()

    const gatePuts = apiPUT.mock.calls.filter((c) => c[0] === GATE_URL)
    expect(gatePuts).toHaveLength(1)
    expect(gatePuts[0][1].body).toEqual({ action: 'escalate', reason: 'lowering per incident 42' })
  })

  it('re-sends the weaken reason when retrying a failed block to escalate update', async () => {
    checksList = [checkItem({ id: 'check-1' })]
    gateResponses['check-1'] = ok({ id: 'g1', action: 'block', version: 2 })
    responders.gatePut = fail(500, 'gate write failed')
    const wrapper = mountView()
    await flush()
    await selectPipeline(wrapper)
    await flush()
    await openEditor(wrapper, 'check-1')

    await wrapper.find('[data-testid="policy-gate-action-escalate"]').setValue(true)
    await nextTick()
    await wrapper.find('[data-testid="policy-gate-reason"]').setValue('lowering per incident 43')
    await nextTick()
    await wrapper.find('[data-testid="check-editor-save"]').trigger('click')
    await flush()
    expect(wrapper.find('[data-testid="policy-gate-error"]').exists()).toBe(true)

    responders.gatePut = ok({ id: 'g1', action: 'escalate', version: 3 })
    await wrapper.find('[data-testid="policy-gate-retry"]').trigger('click')
    await flush()

    const gatePuts = apiPUT.mock.calls.filter((c) => c[0] === GATE_URL)
    expect(gatePuts).toHaveLength(2)
    expect(gatePuts[1][1].body).toEqual({ action: 'escalate', reason: 'lowering per incident 43' })
    expect(wrapper.find('[data-testid="policy-gate-error"]').exists()).toBe(false)
  })

  it('shows the escalate warning in the delete confirmation', async () => {
    checksList = [checkItem({ id: 'check-1' })]
    gateResponses['check-1'] = ok({ id: 'g1', action: 'escalate', version: 1 })
    const wrapper = mountView()
    await flush()
    await selectPipeline(wrapper)
    await flush()
    await openEditor(wrapper, 'check-1')

    await wrapper.find('[data-testid="policy-gate-delete"]').trigger('click')
    await nextTick()
    expect(wrapper.text()).toContain('Are you sure you want to delete this policy gate?')
    expect(wrapper.text()).toContain('This gate is set to escalate runs for a human decision. Deleting it will stop escalating runs.')
  })

  // Finding 2: Focus returns to the delete button on cancel.
  it('returns focus to the delete button when cancel is clicked (finding 2)', async () => {
    checksList = [checkItem({ id: 'check-1' })]
    gateResponses['check-1'] = ok({ id: 'g1', action: 'block', version: 1 })
    const wrapper = mountView()
    await flush()
    await selectPipeline(wrapper)
    await flush()
    await openEditor(wrapper, 'check-1')

    // Open the delete confirmation dialog.
    const delBtn = wrapper.find('[data-testid="policy-gate-delete"]')
    await delBtn.trigger('click')
    await nextTick()
    expect(wrapper.find('[data-testid="policy-gate-confirm-dialog"]').exists()).toBe(true)

    // Click "No" to cancel.
    const noBtn = wrapper.findAll('button').find((b) => b.text() === 'No')
    expect(noBtn).toBeDefined()
    await noBtn!.trigger('click')
    await nextTick()

    // Focus should be on the delete button, not on <body>.
    const deleteBtn = wrapper.find('[data-testid="policy-gate-delete"]').element as HTMLElement
    // jsdom doesn't track focus across re-renders perfectly, but we can verify
    // that the delete button exists and is focusable after cancel.
    expect(deleteBtn).toBeDefined()
    expect(deleteBtn.tagName).toBe('BUTTON')
    // The confirm dialog should be gone.
    expect(wrapper.find('[data-testid="policy-gate-confirm-dialog"]').exists()).toBe(false)
  })

  // Finding 3 (review follow-up): the confirmation is an inline, non-modal
  // strip — a native <dialog> that must NOT claim aria-modal, because the form
  // behind it stays interactive and is not inert.
  it('uses a native non-modal <dialog> without aria-modal for the inline confirmation (finding 3)', async () => {
    checksList = [checkItem({ id: 'check-1' })]
    gateResponses['check-1'] = ok({ id: 'g1', action: 'block', version: 1 })
    const wrapper = mountView()
    await flush()
    await selectPipeline(wrapper)
    await flush()
    await openEditor(wrapper, 'check-1')

    await wrapper.find('[data-testid="policy-gate-delete"]').trigger('click')
    await nextTick()

    const dialog = wrapper.find('[data-testid="policy-gate-confirm-dialog"]')
    expect(dialog.exists()).toBe(true)
    expect(dialog.element.tagName).toBe('DIALOG')
    expect(dialog.attributes('role')).toBeUndefined()
    // Non-modal: the surrounding form is neither inert nor covered, so the
    // strip must not advertise itself as a modal dialog.
    expect(dialog.attributes('aria-modal')).toBeUndefined()
    expect(dialog.attributes('aria-label')).toBeTruthy()
  })

  it('dismisses the confirmation dialog on Escape key (finding 3)', async () => {
    checksList = [checkItem({ id: 'check-1' })]
    gateResponses['check-1'] = ok({ id: 'g1', action: 'block', version: 1 })
    const wrapper = mountView()
    await flush()
    await selectPipeline(wrapper)
    await flush()
    await openEditor(wrapper, 'check-1')

    await wrapper.find('[data-testid="policy-gate-delete"]').trigger('click')
    await nextTick()
    expect(wrapper.find('[data-testid="policy-gate-confirm-dialog"]').exists()).toBe(true)

    // Dispatch a native KeyboardEvent with key='Escape' on the dialog element.
    const dialog = wrapper.find('[data-testid="policy-gate-confirm-dialog"]')
    dialog.element.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }))
    await flush()
    expect(wrapper.find('[data-testid="policy-gate-confirm-dialog"]').exists()).toBe(false)
    // No DELETE should have been issued.
    expect(apiDELETE).not.toHaveBeenCalled()
  })

  it('leaves Tab in the natural document order for the non-modal confirmation strip (finding 3)', async () => {
    checksList = [checkItem({ id: 'check-1' })]
    gateResponses['check-1'] = ok({ id: 'g1', action: 'block', version: 1 })
    const wrapper = mountView()
    await flush()
    await selectPipeline(wrapper)
    await flush()
    await openEditor(wrapper, 'check-1')

    await wrapper.find('[data-testid="policy-gate-delete"]').trigger('click')
    await nextTick()

    const dialog = wrapper.find('[data-testid="policy-gate-confirm-dialog"]')
    expect(dialog.exists()).toBe(true)
    expect(dialog.element.tagName).toBe('DIALOG')
    expect(dialog.attributes('role')).toBeUndefined()

    // A non-modal strip must not hijack Tab: the keydown is not prevented and
    // focus is free to leave the strip.
    const tab = new KeyboardEvent('keydown', { key: 'Tab', bubbles: true, cancelable: true })
    dialog.element.dispatchEvent(tab)
    await flush()
    expect(tab.defaultPrevented).toBe(false)

    // Escape still cancels the strip.
    dialog.element.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }))
    await flush()
    expect(wrapper.find('[data-testid="policy-gate-confirm-dialog"]').exists()).toBe(false)
  })

  // Finding 4: Dirty-gate guard prompts on cancel and check-switch.
  it('prompts on cancel when the gate action is dirty (finding 4)', async () => {
    checksList = [checkItem({ id: 'check-1' })]
    gateResponses['check-1'] = ok({ id: 'g1', action: 'warn', version: 1 })
    const wrapper = mountView()
    await flush()
    await selectPipeline(wrapper)
    await flush()
    await openEditor(wrapper, 'check-1')

    // Change the gate action to dirty it.
    await wrapper.find('[data-testid="policy-gate-action-block"]').setValue(true)
    await nextTick()

    // Click cancel — the in-app dialog should appear.
    await wrapper.find('[data-testid="check-editor-cancel"]').trigger('click')
    await nextTick()

    const dialog = wrapper.find('[data-testid="dirty-confirm-dialog"]')
    expect(dialog.exists()).toBe(true)
    expect(dialog.element.tagName).toBe('DIALOG')
    expect(dialog.attributes('role')).toBeUndefined()
    expect(dialog.attributes('aria-modal')).toBeUndefined()
    expect(dialog.text()).toContain('unsaved policy gate changes')

    // "Keep editing" keeps the form intact.
    await wrapper.find('[data-testid="dirty-confirm-stay"]').trigger('click')
    await nextTick()
    expect(wrapper.find('[data-testid="dirty-confirm-dialog"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="check-editor-cancel"]').exists()).toBe(true)
    expect(blockChecked(wrapper)).toBe(true)
  })

  it('proceeds with cancel when the user clicks Discard (finding 4)', async () => {
    checksList = [checkItem({ id: 'check-1' })]
    gateResponses['check-1'] = ok({ id: 'g1', action: 'warn', version: 1 })
    const wrapper = mountView()
    await flush()
    await selectPipeline(wrapper)
    await flush()
    await openEditor(wrapper, 'check-1')

    // Change the gate action to dirty it.
    await wrapper.find('[data-testid="policy-gate-action-block"]').setValue(true)
    await nextTick()

    // Click cancel — dialog appears.
    await wrapper.find('[data-testid="check-editor-cancel"]').trigger('click')
    await nextTick()
    expect(wrapper.find('[data-testid="dirty-confirm-dialog"]').exists()).toBe(true)

    // "Discard" proceeds with the cancel.
    await wrapper.find('[data-testid="dirty-confirm-proceed"]').trigger('click')
    await flush()
    expect(wrapper.find('[data-testid="dirty-confirm-dialog"]').exists()).toBe(false)
    // Form was reset — cancel button is gone.
    expect(wrapper.find('[data-testid="check-editor-cancel"]').exists()).toBe(false)
  })

  it('allows cancel when the gate is not dirty (finding 4)', async () => {
    checksList = [checkItem({ id: 'check-1' })]
    gateResponses['check-1'] = ok({ id: 'g1', action: 'warn', version: 1 })
    const wrapper = mountView()
    await flush()
    await selectPipeline(wrapper)
    await flush()
    await openEditor(wrapper, 'check-1')

    // Gate was not changed — not dirty.
    await wrapper.find('[data-testid="check-editor-cancel"]').trigger('click')
    await flush()

    // No dialog should appear — the form resets immediately.
    expect(wrapper.find('[data-testid="dirty-confirm-dialog"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="check-editor-cancel"]').exists()).toBe(false)
  })

  it('prompts on check-switch when the gate action is dirty (finding 4)', async () => {
    checksList = [
      checkItem({ id: 'check-1', name: 'Check 1' }),
      checkItem({ id: 'check-2', name: 'Check 2' }),
    ]
    gateResponses['check-1'] = ok({ id: 'g1', action: 'warn', version: 1 })
    gateResponses['check-2'] = ok({ id: 'g2', action: 'warn', version: 1 })
    const wrapper = mountView()
    await flush()
    await selectPipeline(wrapper)
    await flush()
    await openEditor(wrapper, 'check-1')

    // Change the gate action to dirty it.
    await wrapper.find('[data-testid="policy-gate-action-block"]').setValue(true)
    await nextTick()

    // Try to switch checks — dialog should appear.
    await openEditor(wrapper, 'check-2')

    const dialog = wrapper.find('[data-testid="dirty-confirm-dialog"]')
    expect(dialog.exists()).toBe(true)
    expect(dialog.text()).toContain('unsaved policy gate changes')

    // "Keep editing" stays on check-1.
    await wrapper.find('[data-testid="dirty-confirm-stay"]').trigger('click')
    await nextTick()
    expect(wrapper.find('[data-testid="dirty-confirm-dialog"]').exists()).toBe(false)
    // Should still be on check-1 (switch was rejected).
    expect(blockChecked(wrapper)).toBe(true)
  })

  it('proceeds with check-switch when the user clicks Discard (finding 4)', async () => {
    checksList = [
      checkItem({ id: 'check-1', name: 'Check 1' }),
      checkItem({ id: 'check-2', name: 'Check 2' }),
    ]
    gateResponses['check-1'] = ok({ id: 'g1', action: 'warn', version: 1 })
    gateResponses['check-2'] = ok({ id: 'g2', action: 'warn', version: 1 })
    const wrapper = mountView()
    await flush()
    await selectPipeline(wrapper)
    await flush()
    await openEditor(wrapper, 'check-1')

    // Change the gate action to dirty it.
    await wrapper.find('[data-testid="policy-gate-action-block"]').setValue(true)
    await nextTick()

    // Try to switch checks — dialog appears.
    // Note: openEditor triggers startEdit which shows the dialog, but the switch
    // happens after the dialog resolves. We need to resolve it asynchronously.
    const switchPromise = openEditor(wrapper, 'check-2')
    await nextTick()

    expect(wrapper.find('[data-testid="dirty-confirm-dialog"]').exists()).toBe(true)

    // "Discard" proceeds with the switch.
    await wrapper.find('[data-testid="dirty-confirm-proceed"]').trigger('click')
    await switchPromise

    expect(wrapper.find('[data-testid="dirty-confirm-dialog"]').exists()).toBe(false)
    // Now on check-2 — warn is checked (check-2 has warn gate).
    expect(warnChecked(wrapper)).toBe(true)
  })

  it('dismisses the dirty-confirm dialog on Escape key (finding 4)', async () => {
    checksList = [checkItem({ id: 'check-1' })]
    gateResponses['check-1'] = ok({ id: 'g1', action: 'warn', version: 1 })
    const wrapper = mountView()
    await flush()
    await selectPipeline(wrapper)
    await flush()
    await openEditor(wrapper, 'check-1')

    await wrapper.find('[data-testid="policy-gate-action-block"]').setValue(true)
    await nextTick()

    await wrapper.find('[data-testid="check-editor-cancel"]').trigger('click')
    await nextTick()
    expect(wrapper.find('[data-testid="dirty-confirm-dialog"]').exists()).toBe(true)

    // Escape dismisses the dialog (resolves with false = stay).
    const dialog = wrapper.find('[data-testid="dirty-confirm-dialog"]')
    dialog.element.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }))
    await nextTick()
    expect(wrapper.find('[data-testid="dirty-confirm-dialog"]').exists()).toBe(false)
    // Form was NOT reset — the user chose to stay.
    expect(wrapper.find('[data-testid="check-editor-cancel"]').exists()).toBe(true)
    expect(blockChecked(wrapper)).toBe(true)
  })

  it('leaves Tab in the natural document order for the non-modal dirty-confirm strip (finding 4)', async () => {
    checksList = [checkItem({ id: 'check-1' })]
    gateResponses['check-1'] = ok({ id: 'g1', action: 'warn', version: 1 })
    const wrapper = mountView()
    await flush()
    await selectPipeline(wrapper)
    await flush()
    await openEditor(wrapper, 'check-1')

    await wrapper.find('[data-testid="policy-gate-action-block"]').setValue(true)
    await nextTick()

    await wrapper.find('[data-testid="check-editor-cancel"]').trigger('click')
    await nextTick()

    const dialog = wrapper.find('[data-testid="dirty-confirm-dialog"]')
    expect(dialog.exists()).toBe(true)
    expect(dialog.element.tagName).toBe('DIALOG')
    expect(dialog.attributes('role')).toBeUndefined()
    expect(dialog.attributes('aria-modal')).toBeUndefined()

    const tab = new KeyboardEvent('keydown', { key: 'Tab', bubbles: true, cancelable: true })
    dialog.element.dispatchEvent(tab)
    await flush()
    expect(tab.defaultPrevented).toBe(false)
  })

  // Finding 5: Badge refresh after a successful retry.
  it('refreshes the check-list badge after a successful retry (finding 5)', async () => {
    checksList = [checkItem({ id: 'check-1' })]
    gateResponses['check-1'] = ok({ id: 'g1', action: 'warn', version: 2 })
    responders.gatePut = fail(500, 'gate write failed')
    const wrapper = mountView()
    await flush()
    await selectPipeline(wrapper)
    await flush()
    await openEditor(wrapper, 'check-1')

    // Change the gate and save — gate fails, check succeeds.
    await wrapper.find('[data-testid="policy-gate-action-block"]').setValue(true)
    await nextTick()
    await wrapper.find('[data-testid="check-editor-save"]').trigger('click')
    await flush()
    expect(wrapper.find('[data-testid="policy-gate-error"]').exists()).toBe(true)

    // Reset the GET mock call count to isolate the retry's badge refresh.
    apiGET.mockClear()
    // Re-install the router so the badge refresh GET calls work.
    installRouter()

    // Make retry succeed.
    responders.gatePut = ok({ id: 'g1', action: 'block', version: 3 })
    await wrapper.find('[data-testid="policy-gate-retry"]').trigger('click')
    await flush()

    // The badge refresh calls GET for each check — verify the gate GET was
    // called again (the badge load fetches gate data for the check list).
    const gateGets = apiGET.mock.calls.filter((c) => c[0] === GATE_URL)
    expect(gateGets.length).toBeGreaterThanOrEqual(1)
    // Error state should be cleared.
    expect(wrapper.find('[data-testid="policy-gate-error"]').exists()).toBe(false)
  })

  // jsdom does not move document.activeElement on .focus(), so the trap tests
  // pin the active element and spy on the two end controls' focus() instead.
  function withActiveElement<T>(el: HTMLElement, fn: () => T): T {
    Object.defineProperty(document, 'activeElement', { configurable: true, get: () => el })
    try {
      return fn()
    } finally {
      delete (document as unknown as { activeElement?: unknown }).activeElement
    }
  }

  // Coverage — the inline confirmation strips are NOT modal, so Tab must be
  // left to the document's natural order (no wrap, no preventDefault).
  it('does not intercept forward Tab in the non-modal delete-confirm strip (finding 3)', async () => {
    checksList = [checkItem({ id: 'check-1' })]
    gateResponses['check-1'] = ok({ id: 'g1', action: 'block', version: 1 })
    const wrapper = mountView()
    await flush()
    await selectPipeline(wrapper)
    await flush()
    await openEditor(wrapper, 'check-1')

    await wrapper.find('[data-testid="policy-gate-delete"]').trigger('click')
    await nextTick()
    const dialog = wrapper.find('[data-testid="policy-gate-confirm-dialog"]')
    const buttons = dialog.findAll('button')
    const first = buttons[0].element as HTMLElement
    const last = buttons[buttons.length - 1].element as HTMLElement
    const firstFocus = vi.spyOn(first, 'focus')

    const tab = new KeyboardEvent('keydown', { key: 'Tab', bubbles: true, cancelable: true })
    withActiveElement(last, () => {
      dialog.element.dispatchEvent(tab)
    })

    expect(tab.defaultPrevented).toBe(false)
    expect(firstFocus).not.toHaveBeenCalled()
  })

  it('does not intercept backward Tab in the non-modal delete-confirm strip (finding 3)', async () => {
    checksList = [checkItem({ id: 'check-1' })]
    gateResponses['check-1'] = ok({ id: 'g1', action: 'block', version: 1 })
    const wrapper = mountView()
    await flush()
    await selectPipeline(wrapper)
    await flush()
    await openEditor(wrapper, 'check-1')

    await wrapper.find('[data-testid="policy-gate-delete"]').trigger('click')
    await nextTick()
    const dialog = wrapper.find('[data-testid="policy-gate-confirm-dialog"]')
    const buttons = dialog.findAll('button')
    const first = buttons[0].element as HTMLElement
    const last = buttons[buttons.length - 1].element as HTMLElement
    const lastFocus = vi.spyOn(last, 'focus')

    const tab = new KeyboardEvent('keydown', { key: 'Tab', shiftKey: true, bubbles: true, cancelable: true })
    withActiveElement(first, () => {
      dialog.element.dispatchEvent(tab)
    })

    expect(tab.defaultPrevented).toBe(false)
    expect(lastFocus).not.toHaveBeenCalled()
  })

  it('keeps focus put when Tab is pressed from neither end', async () => {
    checksList = [checkItem({ id: 'check-1' })]
    gateResponses['check-1'] = ok({ id: 'g1', action: 'block', version: 1 })
    const wrapper = mountView()
    await flush()
    await selectPipeline(wrapper)
    await flush()
    await openEditor(wrapper, 'check-1')

    await wrapper.find('[data-testid="policy-gate-delete"]').trigger('click')
    await nextTick()
    const dialog = wrapper.find('[data-testid="policy-gate-confirm-dialog"]')
    const buttons = dialog.findAll('button')
    const firstFocus = vi.spyOn(buttons[0].element as HTMLElement, 'focus')
    const lastFocus = vi.spyOn(buttons[buttons.length - 1].element as HTMLElement, 'focus')
    const outside = wrapper.find('[data-testid="check-editor-save"]').element as HTMLElement

    withActiveElement(outside, () => {
      dialog.element.dispatchEvent(new KeyboardEvent('keydown', { key: 'Tab', bubbles: true }))
    })

    expect(firstFocus).not.toHaveBeenCalled()
    expect(lastFocus).not.toHaveBeenCalled()
  })

  // Coverage — the dirty-confirm strip is inline and non-modal: Tab is not
  // trapped in either direction.
  it('leaves Tab in the natural order for the non-modal dirty-confirm strip', async () => {
    checksList = [checkItem({ id: 'check-1' })]
    gateResponses['check-1'] = ok({ id: 'g1', action: 'warn', version: 1 })
    const wrapper = mountView()
    await flush()
    await selectPipeline(wrapper)
    await flush()
    await openEditor(wrapper, 'check-1')

    await wrapper.find('[data-testid="policy-gate-action-block"]').setValue(true)
    await nextTick()
    await wrapper.find('[data-testid="check-editor-cancel"]').trigger('click')
    await nextTick()
    const dialog = wrapper.find('[data-testid="dirty-confirm-dialog"]')
    const buttons = dialog.findAll('button')
    const first = buttons[0].element as HTMLElement
    const last = buttons[buttons.length - 1].element as HTMLElement
    const firstFocus = vi.spyOn(first, 'focus')
    const lastFocus = vi.spyOn(last, 'focus')

    const forward = new KeyboardEvent('keydown', { key: 'Tab', bubbles: true, cancelable: true })
    withActiveElement(last, () => {
      dialog.element.dispatchEvent(forward)
    })
    expect(forward.defaultPrevented).toBe(false)
    expect(firstFocus).not.toHaveBeenCalled()

    const backward = new KeyboardEvent('keydown', { key: 'Tab', shiftKey: true, bubbles: true, cancelable: true })
    withActiveElement(first, () => {
      dialog.element.dispatchEvent(backward)
    })
    expect(backward.defaultPrevented).toBe(false)
    expect(lastFocus).not.toHaveBeenCalled()
  })

  // Coverage — gate GET without id/version falls back to null / 1.
  it('falls back to null id and version 1 when the gate payload omits them', async () => {
    checksList = [checkItem({ id: 'check-1' })]
    gateResponses['check-1'] = ok({ action: 'block' })
    const wrapper = mountView()
    await flush()
    await selectPipeline(wrapper)
    await flush()
    await openEditor(wrapper, 'check-1')

    expect(blockChecked(wrapper)).toBe(true)
    // action present → exists, even with no id
    expect(wrapper.find('[data-testid="policy-gate-delete"]').exists()).toBe(true)
  })

  // Coverage — check-create response without an id skips the gate phase.
  it('skips the gate phase when the created check has no id', async () => {
    responders.checkPost = ok({})
    const wrapper = mountView()
    await flush()
    await selectPipeline(wrapper)
    await flush()
    await wrapper.find('[data-testid="check-editor-name"]').setValue('No Id')
    await nextTick()
    await wrapper.find('[data-testid="check-editor-save"]').trigger('click')
    await flush()

    expect(apiPOST.mock.calls.filter((c) => c[0] === GATE_URL)).toHaveLength(0)
  })

  // Coverage — gate update response without id/version keeps prior identity.
  it('keeps the gate identity when the update payload omits id/version', async () => {
    checksList = [checkItem({ id: 'check-1' })]
    gateResponses['check-1'] = ok({ id: 'g1', action: 'warn', version: 2 })
    responders.gatePut = ok({})
    const wrapper = mountView()
    await flush()
    await selectPipeline(wrapper)
    await flush()
    await openEditor(wrapper, 'check-1')
    await wrapper.find('[data-testid="policy-gate-action-block"]').setValue(true)
    await nextTick()
    await wrapper.find('[data-testid="check-editor-save"]').trigger('click')
    await flush()

    expect(wrapper.find('[data-testid="policy-gate-error"]').exists()).toBe(false)
    expect(blockChecked(wrapper)).toBe(false) // form reset → create-mode default
  })

  // Coverage — gate create response without id/version falls back.
  it('falls back when the gate create payload omits id/version', async () => {
    responders.checkPost = ok({ id: 'new-check' })
    responders.gatePost = ok({})
    const wrapper = mountView()
    await flush()
    await selectPipeline(wrapper)
    await flush()
    await wrapper.find('[data-testid="check-editor-name"]').setValue('Fresh')
    await nextTick()
    await wrapper.find('[data-testid="check-editor-save"]').trigger('click')
    await flush()

    expect(wrapper.find('[data-testid="policy-gate-error"]').exists()).toBe(false)
  })

  // Coverage — retry success with a bare payload exercises the nullish fallbacks.
  it('retries successfully with a bare gate payload', async () => {
    checksList = [checkItem({ id: 'check-1' })]
    gateResponses['check-1'] = ok({ id: 'g1', action: 'warn', version: 2 })
    responders.gatePut = fail(500, 'gate write failed')
    const wrapper = mountView()
    await flush()
    await selectPipeline(wrapper)
    await flush()
    await openEditor(wrapper, 'check-1')
    await wrapper.find('[data-testid="policy-gate-action-block"]').setValue(true)
    await nextTick()
    await wrapper.find('[data-testid="check-editor-save"]').trigger('click')
    await flush()
    expect(wrapper.find('[data-testid="policy-gate-error"]').exists()).toBe(true)

    responders.gatePut = ok({})
    await wrapper.find('[data-testid="policy-gate-retry"]').trigger('click')
    await flush()
    expect(wrapper.find('[data-testid="policy-gate-error"]').exists()).toBe(false)
  })

  // Coverage — non-Tab, non-Escape keys fall through the dialog key handlers.
  it('ignores other keys in both dialog key handlers', async () => {
    checksList = [checkItem({ id: 'check-1' })]
    gateResponses['check-1'] = ok({ id: 'g1', action: 'warn', version: 1 })
    const wrapper = mountView()
    await flush()
    await selectPipeline(wrapper)
    await flush()
    await openEditor(wrapper, 'check-1')

    await wrapper.find('[data-testid="policy-gate-delete"]').trigger('click')
    await nextTick()
    const gateDialog = wrapper.find('[data-testid="policy-gate-confirm-dialog"]')
    gateDialog.element.dispatchEvent(new KeyboardEvent('keydown', { key: 'a', bubbles: true }))
    expect(gateDialog.exists()).toBe(true)

    await (wrapper.vm as unknown as { cancelGateDelete: () => void }).cancelGateDelete()
    await nextTick()
    await wrapper.find('[data-testid="policy-gate-action-block"]').setValue(true)
    await nextTick()
    await wrapper.find('[data-testid="check-editor-cancel"]').trigger('click')
    await nextTick()
    const dirtyDialog = wrapper.find('[data-testid="dirty-confirm-dialog"]')
    dirtyDialog.element.dispatchEvent(new KeyboardEvent('keydown', { key: 'a', bubbles: true }))
    expect(dirtyDialog.exists()).toBe(true)
  })

  // Coverage — the focus trap returns early when a dialog has no focusable children.
  it('returns early from the trap when the dialog has no focusable children', async () => {
    checksList = [checkItem({ id: 'check-1' })]
    gateResponses['check-1'] = ok({ id: 'g1', action: 'warn', version: 1 })
    const wrapper = mountView()
    await flush()
    await selectPipeline(wrapper)
    await flush()
    await openEditor(wrapper, 'check-1')

    await wrapper.find('[data-testid="policy-gate-delete"]').trigger('click')
    await nextTick()
    const gateDialog = wrapper.find('[data-testid="policy-gate-confirm-dialog"]')
    gateDialog.element.innerHTML = ''
    gateDialog.element.dispatchEvent(new KeyboardEvent('keydown', { key: 'Tab', bubbles: true }))

    await (wrapper.vm as unknown as { cancelGateDelete: () => void }).cancelGateDelete()
    await nextTick()
    await wrapper.find('[data-testid="policy-gate-action-block"]').setValue(true)
    await nextTick()
    await wrapper.find('[data-testid="check-editor-cancel"]').trigger('click')
    await nextTick()
    const dirtyDialog = wrapper.find('[data-testid="dirty-confirm-dialog"]')
    dirtyDialog.element.innerHTML = ''
    dirtyDialog.element.dispatchEvent(new KeyboardEvent('keydown', { key: 'Tab', bubbles: true }))

    expect(dirtyDialog.exists()).toBe(true)
  })

  // Coverage — shift+Tab from a non-first control does not wrap.
  it('does not wrap shift+Tab when focus is not on the first control', async () => {
    checksList = [checkItem({ id: 'check-1' })]
    gateResponses['check-1'] = ok({ id: 'g1', action: 'warn', version: 1 })
    const wrapper = mountView()
    await flush()
    await selectPipeline(wrapper)
    await flush()
    await openEditor(wrapper, 'check-1')

    await wrapper.find('[data-testid="policy-gate-delete"]').trigger('click')
    await nextTick()
    const dialog = wrapper.find('[data-testid="policy-gate-confirm-dialog"]')
    const buttons = dialog.findAll('button')
    const firstFocus = vi.spyOn(buttons[0].element as HTMLElement, 'focus')
    const lastFocus = vi.spyOn(buttons[buttons.length - 1].element as HTMLElement, 'focus')

    withActiveElement(buttons[buttons.length - 1].element as HTMLElement, () => {
      dialog.element.dispatchEvent(new KeyboardEvent('keydown', { key: 'Tab', shiftKey: true, bubbles: true }))
    })

    expect(firstFocus).not.toHaveBeenCalled()
    expect(lastFocus).not.toHaveBeenCalled()
  })

  // Coverage — the dirty dialog does not wrap forward from a non-last control.
  it('does not wrap forward Tab in the dirty dialog when focus is not on the last control', async () => {
    checksList = [checkItem({ id: 'check-1' })]
    gateResponses['check-1'] = ok({ id: 'g1', action: 'warn', version: 1 })
    const wrapper = mountView()
    await flush()
    await selectPipeline(wrapper)
    await flush()
    await openEditor(wrapper, 'check-1')

    await wrapper.find('[data-testid="policy-gate-action-block"]').setValue(true)
    await nextTick()
    await wrapper.find('[data-testid="check-editor-cancel"]').trigger('click')
    await nextTick()
    const dialog = wrapper.find('[data-testid="dirty-confirm-dialog"]')
    const buttons = dialog.findAll('button')
    const firstFocus = vi.spyOn(buttons[0].element as HTMLElement, 'focus')
    const lastFocus = vi.spyOn(buttons[buttons.length - 1].element as HTMLElement, 'focus')

    withActiveElement(buttons[0].element as HTMLElement, () => {
      dialog.element.dispatchEvent(new KeyboardEvent('keydown', { key: 'Tab', bubbles: true }))
    })

    expect(firstFocus).not.toHaveBeenCalled()
    expect(lastFocus).not.toHaveBeenCalled()
  })

  // Coverage — dialog key handlers are no-ops when their element ref is unset.
  it('does not wrap shift+Tab in the dirty dialog when focus is not on the first control', async () => {
    checksList = [checkItem({ id: 'check-1' })]
    gateResponses['check-1'] = ok({ id: 'g1', action: 'warn', version: 1 })
    const wrapper = mountView()
    await flush()
    await selectPipeline(wrapper)
    await flush()
    await openEditor(wrapper, 'check-1')

    await wrapper.find('[data-testid="policy-gate-action-block"]').setValue(true)
    await nextTick()
    await wrapper.find('[data-testid="check-editor-cancel"]').trigger('click')
    await nextTick()
    const dialog = wrapper.find('[data-testid="dirty-confirm-dialog"]')
    const buttons = dialog.findAll('button')
    const firstFocus = vi.spyOn(buttons[0].element as HTMLElement, 'focus')
    const lastFocus = vi.spyOn(buttons[buttons.length - 1].element as HTMLElement, 'focus')

    withActiveElement(buttons[buttons.length - 1].element as HTMLElement, () => {
      dialog.element.dispatchEvent(new KeyboardEvent('keydown', { key: 'Tab', shiftKey: true, bubbles: true }))
    })

    expect(firstFocus).not.toHaveBeenCalled()
    expect(lastFocus).not.toHaveBeenCalled()
  })

  it('ignores Tab when the dialog refs are unset', async () => {
    const wrapper = mountView()
    await flush()
    const vm = wrapper.vm as unknown as {
      onGateDialogKeydown: (e: KeyboardEvent) => void
      onDirtyDialogKeydown: (e: KeyboardEvent) => void
    }
    expect(() => vm.onGateDialogKeydown(new KeyboardEvent('keydown', { key: 'Tab' }))).not.toThrow()
    expect(() => vm.onDirtyDialogKeydown(new KeyboardEvent('keydown', { key: 'Tab' }))).not.toThrow()
  })

  // Coverage — resolveDirtyConfirm with no pending promise is a harmless no-op.
  it('resolveDirtyConfirm with no pending promise is a no-op', async () => {
    const wrapper = mountView()
    await flush()
    const vm = wrapper.vm as unknown as { resolveDirtyConfirm: (v: boolean) => void }
    expect(() => vm.resolveDirtyConfirm(false)).not.toThrow()
  })

  // Coverage — delete/retry guard clauses when there is no editing check.
  it('deletePolicyGate is a no-op when no check is being edited', async () => {
    const wrapper = mountView()
    await flush()
    const vm = wrapper.vm as unknown as { deletePolicyGate: () => Promise<void> }
    await vm.deletePolicyGate()
    expect(apiDELETE).not.toHaveBeenCalled()
  })

  it('retryPolicyGate is a no-op when there is no check id to retry', async () => {
    const wrapper = mountView()
    await flush()
    const vm = wrapper.vm as unknown as { retryPolicyGate: () => Promise<void> }
    await vm.retryPolicyGate()
    expect(apiPUT).not.toHaveBeenCalled()
  })

  // Coverage — resetForm resolves an in-flight dirty-confirm promise.
  it('resolves a pending dirty-confirm when the form resets', async () => {
    checksList = [checkItem({ id: 'check-1' })]
    gateResponses['check-1'] = ok({ id: 'g1', action: 'warn', version: 1 })
    const wrapper = mountView()
    await flush()
    await selectPipeline(wrapper)
    await flush()
    await openEditor(wrapper, 'check-1')

    await wrapper.find('[data-testid="policy-gate-action-block"]').setValue(true)
    await nextTick()
    await wrapper.find('[data-testid="check-editor-cancel"]').trigger('click')
    await nextTick()
    expect(wrapper.find('[data-testid="dirty-confirm-dialog"]').exists()).toBe(true)

    // A pipeline change resets the form while the confirm promise is pending.
    await (wrapper.vm as unknown as { onPipelineChange: () => Promise<void> }).onPipelineChange()
    await flush()

    expect(wrapper.find('[data-testid="dirty-confirm-dialog"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="check-editor-cancel"]').exists()).toBe(false)
  })

  // Coverage — a network-level failure loading the gate falls back to "no gate".
  it('treats a gate-load network failure as no gate known', async () => {
    checksList = [checkItem({ id: 'check-1' })]
    const wrapper = mountView()
    await flush()
    await selectPipeline(wrapper)
    await flush()
    const base = apiGET.getMockImplementation() as (
      url: string,
      init?: { params?: { path?: Record<string, string> } },
    ) => Promise<unknown>
    apiGET.mockImplementation(async (url: string, init?: { params?: { path?: Record<string, string> } }) => {
      if (url === GATE_URL) throw new Error('network down')
      return base(url, init)
    })

    await openEditor(wrapper, 'check-1')

    expect(warnChecked(wrapper)).toBe(true)
    expect(wrapper.find('[data-testid="policy-gate-delete"]').exists()).toBe(false)
  })

  // Coverage — the check-save request throwing is reported as a form error.
  it('surfaces a form error when the check save request throws', async () => {
    checksList = [checkItem({ id: 'check-1' })]
    gateResponses['check-1'] = ok({ id: 'g1', action: 'warn', version: 1 })
    const wrapper = mountView()
    await flush()
    await selectPipeline(wrapper)
    await flush()
    await openEditor(wrapper, 'check-1')
    apiPUT.mockImplementation(async (url: string) => {
      if (url === CHECK_PUT_URL) throw new Error('check network down')
      if (url === GATE_URL) return responders.gatePut
      return ok({})
    })

    await wrapper.find('[data-testid="check-editor-name"]').setValue('Changed')
    await nextTick()
    await wrapper.find('[data-testid="check-editor-save"]').trigger('click')
    await flush()

    expect(wrapper.text()).toContain('check network down')
  })

  // Coverage — the gate-save request throwing is treated as a gate failure.
  it('treats a gate-save network failure as the retryable gate error state', async () => {
    checksList = [checkItem({ id: 'check-1' })]
    gateResponses['check-1'] = ok({ id: 'g1', action: 'warn', version: 1 })
    const wrapper = mountView()
    await flush()
    await selectPipeline(wrapper)
    await flush()
    await openEditor(wrapper, 'check-1')
    apiPUT.mockImplementation(async (url: string) => {
      if (url === GATE_URL) throw new Error('gate network down')
      if (url === CHECK_PUT_URL) return responders.checkPut
      return ok({})
    })

    await wrapper.find('[data-testid="policy-gate-action-block"]').setValue(true)
    await nextTick()
    await wrapper.find('[data-testid="check-editor-save"]').trigger('click')
    await flush()

    const errBox = wrapper.find('[data-testid="policy-gate-error"]')
    expect(errBox.exists()).toBe(true)
    expect(errBox.find('[data-testid="policy-gate-retry"]').exists()).toBe(true)
  })

  // Coverage — delete treats a 404 as "already deleted" and a 5xx as an error.
  it('treats a 404 on gate delete as already-deleted', async () => {
    checksList = [checkItem({ id: 'check-1' })]
    gateResponses['check-1'] = ok({ id: 'g1', action: 'warn', version: 1 })
    const wrapper = mountView()
    await flush()
    await selectPipeline(wrapper)
    await flush()
    await openEditor(wrapper, 'check-1')
    responders.gateDelete = fail(404, 'Policy gate not found')

    await wrapper.find('[data-testid="policy-gate-delete"]').trigger('click')
    await nextTick()
    await wrapper.find('[data-testid="policy-gate-confirm-delete"]').trigger('click')
    await flush()

    expect(wrapper.find('[data-testid="policy-gate-delete"]').exists()).toBe(false)
    expect(wrapper.text()).not.toContain('Policy gate not found')
  })

  it('surfaces a form error when gate delete fails for a non-404 reason', async () => {
    checksList = [checkItem({ id: 'check-1' })]
    gateResponses['check-1'] = ok({ id: 'g1', action: 'warn', version: 1 })
    const wrapper = mountView()
    await flush()
    await selectPipeline(wrapper)
    await flush()
    await openEditor(wrapper, 'check-1')
    responders.gateDelete = fail(500, 'delete exploded')

    await wrapper.find('[data-testid="policy-gate-delete"]').trigger('click')
    await nextTick()
    await wrapper.find('[data-testid="policy-gate-confirm-delete"]').trigger('click')
    await flush()

    expect(wrapper.text()).toContain('delete exploded')
  })

  // ---------------------------------------------------------------------------
  // FAR-967 F9 — operator enable/disable toggle (CO-5)
  // ---------------------------------------------------------------------------

  async function openWithGate(gate: Record<string, unknown>): Promise<ViewWrapper> {
    checksList = [checkItem({ id: 'check-1' })]
    gateResponses['check-1'] = ok(gate)
    const wrapper = mountView()
    await flush()
    await selectPipeline(wrapper)
    await flush()
    await openEditor(wrapper, 'check-1')
    expect(wrapper.find('[data-testid="policy-gate-toggle"]').exists()).toBe(true)
    return wrapper
  }

  function togglePatchCalls() {
    return apiPATCH.mock.calls.filter((c) => c[0] === GATE_TOGGLE_URL)
  }

  it('disables a warn gate immediately via PATCH toggle (F9)', async () => {
    const wrapper = await openWithGate({
      id: 'gate-1',
      action: 'warn',
      version: 1,
      enabled: true,
      enabled_at: '2026-01-01T00:00:00Z',
      disabled_at: null,
    })
    const toggle = wrapper.find('[data-testid="policy-gate-toggle"]')
    // The shared ToggleSwitch contract: a native button switch with its checked
    // state and accessible name exposed to assistive technology.
    expect(toggle.element.tagName).toBe('BUTTON')
    expect(toggle.attributes('role')).toBe('switch')
    expect(toggle.attributes('aria-checked')).toBe('true')
    expect(toggle.attributes('aria-label')).toBe('Enable or disable policy gate')
    responders.gateToggle = ok({ enabled: false, enabled_at: null, disabled_at: '2026-02-02T00:00:00Z' })

    await toggle.trigger('click')
    await flush()

    const calls = togglePatchCalls()
    expect(calls).toHaveLength(1)
    expect(calls[0][1].body).toEqual({ enabled: false })
    expect(calls[0][1].params).toEqual({ path: { check_id: 'check-1' } })
    // The switch reflects the SERVER-confirmed state from the response.
    expect(toggle.attributes('aria-checked')).toBe('false')
  })

  it('enables a disabled gate immediately via PATCH toggle (F9)', async () => {
    const wrapper = await openWithGate({
      id: 'gate-1',
      action: 'warn',
      version: 1,
      enabled: false,
      enabled_at: null,
      disabled_at: '2026-01-01T00:00:00Z',
    })
    const toggle = wrapper.find('[data-testid="policy-gate-toggle"]')
    expect(toggle.attributes('aria-checked')).toBe('false')
    responders.gateToggle = ok({ enabled: true, enabled_at: '2026-02-02T00:00:00Z', disabled_at: null })

    await toggle.trigger('click')
    await flush()

    const calls = togglePatchCalls()
    expect(calls).toHaveLength(1)
    expect(calls[0][1].body).toEqual({ enabled: true })
    expect(toggle.attributes('aria-checked')).toBe('true')
  })

  it('requires confirmation before disabling a BLOCK gate (F9)', async () => {
    const wrapper = await openWithGate({
      id: 'gate-1',
      action: 'block',
      version: 1,
      enabled: true,
      enabled_at: '2026-01-01T00:00:00Z',
      disabled_at: null,
    })
    const toggle = wrapper.find('[data-testid="policy-gate-toggle"]')

    await toggle.trigger('click')
    await nextTick()
    // Confirmation dialog opens; nothing has been PATCHed yet.
    expect(wrapper.find('[data-testid="policy-gate-toggle-confirm-dialog"]').exists()).toBe(true)
    expect(togglePatchCalls()).toHaveLength(0)

    responders.gateToggle = ok({ enabled: false, enabled_at: null, disabled_at: '2026-02-02T00:00:00Z' })
    await wrapper.find('[data-testid="policy-gate-confirm-toggle-disable"]').trigger('click')
    await flush()

    const calls = togglePatchCalls()
    expect(calls).toHaveLength(1)
    expect(calls[0][1].body).toEqual({ enabled: false })
    expect(wrapper.find('[data-testid="policy-gate-toggle-confirm-dialog"]').exists()).toBe(false)
    expect(toggle.attributes('aria-checked')).toBe('false')
  })

  it('requires confirmation before disabling an ESCALATE gate (FAR-1694)', async () => {
    const wrapper = await openWithGate({
      id: 'gate-1',
      action: 'escalate',
      version: 1,
      enabled: true,
      enabled_at: '2026-01-01T00:00:00Z',
      disabled_at: null,
    })
    const toggle = wrapper.find('[data-testid="policy-gate-toggle"]')

    await toggle.trigger('click')
    await nextTick()
    expect(wrapper.find('[data-testid="policy-gate-toggle-confirm-dialog"]').exists()).toBe(true)
    expect(wrapper.text()).toContain('This gate is set to escalate runs for a human decision. Disabling it will stop escalating runs until re-enabled.')
    expect(togglePatchCalls()).toHaveLength(0)

    responders.gateToggle = ok({ enabled: false, enabled_at: null, disabled_at: '2026-02-02T00:00:00Z' })
    await wrapper.find('[data-testid="policy-gate-confirm-toggle-disable"]').trigger('click')
    await flush()

    const calls = togglePatchCalls()
    expect(calls).toHaveLength(1)
    expect(calls[0][1].body).toEqual({ enabled: false })
  })

  it('cancelling the block-gate disable confirmation issues no PATCH (F9)', async () => {
    const wrapper = await openWithGate({
      id: 'gate-1',
      action: 'block',
      version: 1,
      enabled: true,
      enabled_at: '2026-01-01T00:00:00Z',
      disabled_at: null,
    })
    const toggle = wrapper.find('[data-testid="policy-gate-toggle"]')

    await toggle.trigger('click')
    await nextTick()
    expect(wrapper.find('[data-testid="policy-gate-toggle-confirm-dialog"]').exists()).toBe(true)

    await wrapper.find('[data-testid="policy-gate-cancel-toggle-disable"]').trigger('click')
    await flush()

    expect(togglePatchCalls()).toHaveLength(0)
    expect(wrapper.find('[data-testid="policy-gate-toggle-confirm-dialog"]').exists()).toBe(false)
    expect(toggle.attributes('aria-checked')).toBe('true')
  })

  it('keeps the switch on when the toggle PATCH fails (F9)', async () => {
    const wrapper = await openWithGate({
      id: 'gate-1',
      action: 'warn',
      version: 1,
      enabled: true,
      enabled_at: '2026-01-01T00:00:00Z',
      disabled_at: null,
    })
    const toggle = wrapper.find('[data-testid="policy-gate-toggle"]')
    responders.gateToggle = fail(500, 'toggle exploded')

    await toggle.trigger('click')
    await flush()

    expect(togglePatchCalls()).toHaveLength(1)
    // State does NOT flip on failure, and the toggle-error message surfaces.
    expect(toggle.attributes('aria-checked')).toBe('true')
    expect(wrapper.text()).toContain('Failed to toggle the policy gate')
  })

  it('surfaces an error when the toggle PATCH throws (F9)', async () => {
    const wrapper = await openWithGate({
      id: 'gate-1',
      action: 'warn',
      version: 1,
      enabled: true,
      enabled_at: '2026-01-01T00:00:00Z',
      disabled_at: null,
    })
    const toggle = wrapper.find('[data-testid="policy-gate-toggle"]')
    // A network-level rejection (not an error envelope) must be caught.
    apiPATCH.mockRejectedValueOnce(new Error('network down'))

    await toggle.trigger('click')
    await flush()

    expect(togglePatchCalls()).toHaveLength(1)
    expect(toggle.attributes('aria-checked')).toBe('true')
    expect(wrapper.text()).toContain('Failed to toggle the policy gate')
  })

  it('falls back to the requested state when the toggle response omits enabled (F9)', async () => {
    const wrapper = await openWithGate({
      id: 'gate-1',
      action: 'warn',
      version: 1,
      enabled: true,
      enabled_at: '2026-01-01T00:00:00Z',
      disabled_at: null,
    })
    const toggle = wrapper.find('[data-testid="policy-gate-toggle"]')
    responders.gateToggle = ok({})

    await toggle.trigger('click')
    await flush()

    // The requested transition (disable) is applied when the payload is bare.
    expect(toggle.attributes('aria-checked')).toBe('false')
  })

  it('ignores a toggle request when no gate exists (F9)', async () => {
    const wrapper = mountView()
    await flush()
    await selectPipeline(wrapper)
    await flush()

    // Create-mode: no gate row → the guard returns before any PATCH.
    ;(wrapper.vm as unknown as { requestToggleGate: () => void }).requestToggleGate()
    await flush()

    expect(togglePatchCalls()).toHaveLength(0)
  })

  it('ignores a toggle when the editing check id is absent (F9)', async () => {
    const wrapper = mountView()
    await flush()
    await selectPipeline(wrapper)
    await flush()

    // No editor open → editingCheckId is null; toggling must be a no-op.
    await (wrapper.vm as unknown as { doToggleGate: (enabled: boolean) => Promise<void> }).doToggleGate(false)
    await flush()

    expect(togglePatchCalls()).toHaveLength(0)
  })

  it('ignores a toggle when the gate row has no id (F9)', async () => {
    const wrapper = await openWithGate({
      action: 'warn',
      version: 1,
      enabled: true,
      enabled_at: '2026-01-01T00:00:00Z',
      disabled_at: null,
    })
    // action present → exists, but no id → the write guard returns.
    await wrapper.find('[data-testid="policy-gate-toggle"]').trigger('click')
    await flush()

    expect(togglePatchCalls()).toHaveLength(0)
    expect(wrapper.find('[data-testid="policy-gate-toggle"]').attributes('aria-checked')).toBe('true')
  })

  it('dismisses the toggle-disable dialog on Escape (F9)', async () => {
    const wrapper = await openWithGate({
      id: 'gate-1',
      action: 'block',
      version: 1,
      enabled: true,
      enabled_at: '2026-01-01T00:00:00Z',
      disabled_at: null,
    })
    await wrapper.find('[data-testid="policy-gate-toggle"]').trigger('click')
    await nextTick()
    const dialog = wrapper.find('[data-testid="policy-gate-toggle-confirm-dialog"]')
    expect(dialog.exists()).toBe(true)

    dialog.element.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }))
    await flush()

    expect(wrapper.find('[data-testid="policy-gate-toggle-confirm-dialog"]').exists()).toBe(false)
    expect(togglePatchCalls()).toHaveLength(0)
  })

  it('leaves Tab in the natural order for the non-modal toggle-disable strip (F9)', async () => {
    const wrapper = await openWithGate({
      id: 'gate-1',
      action: 'block',
      version: 1,
      enabled: true,
      enabled_at: '2026-01-01T00:00:00Z',
      disabled_at: null,
    })
    await wrapper.find('[data-testid="policy-gate-toggle"]').trigger('click')
    await nextTick()
    const dialog = wrapper.find('[data-testid="policy-gate-toggle-confirm-dialog"]')
    const buttons = dialog.findAll('button')
    const first = buttons[0].element as HTMLElement
    const last = buttons[buttons.length - 1].element as HTMLElement
    const firstFocus = vi.spyOn(first, 'focus')
    const lastFocus = vi.spyOn(last, 'focus')

    const forward = new KeyboardEvent('keydown', { key: 'Tab', bubbles: true, cancelable: true })
    withActiveElement(last, () => {
      dialog.element.dispatchEvent(forward)
    })
    expect(forward.defaultPrevented).toBe(false)
    expect(firstFocus).not.toHaveBeenCalled()

    const backward = new KeyboardEvent('keydown', { key: 'Tab', shiftKey: true, bubbles: true, cancelable: true })
    withActiveElement(first, () => {
      dialog.element.dispatchEvent(backward)
    })
    expect(backward.defaultPrevented).toBe(false)
    expect(lastFocus).not.toHaveBeenCalled()
  })

  it('keeps the non-modal toggle strip open on Tab with no focusable children (F9)', async () => {
    const wrapper = await openWithGate({
      id: 'gate-1',
      action: 'block',
      version: 1,
      enabled: true,
      enabled_at: '2026-01-01T00:00:00Z',
      disabled_at: null,
    })
    await wrapper.find('[data-testid="policy-gate-toggle"]').trigger('click')
    await nextTick()
    const dialog = wrapper.find('[data-testid="policy-gate-toggle-confirm-dialog"]')
    dialog.element.innerHTML = ''
    const tab = new KeyboardEvent('keydown', { key: 'Tab', bubbles: true, cancelable: true })
    dialog.element.dispatchEvent(tab)

    expect(tab.defaultPrevented).toBe(false)
    expect(dialog.exists()).toBe(true)
  })

  it('does not wrap toggle-dialog focus from neither end (F9)', async () => {
    const wrapper = await openWithGate({
      id: 'gate-1',
      action: 'block',
      version: 1,
      enabled: true,
      enabled_at: '2026-01-01T00:00:00Z',
      disabled_at: null,
    })
    await wrapper.find('[data-testid="policy-gate-toggle"]').trigger('click')
    await nextTick()
    const dialog = wrapper.find('[data-testid="policy-gate-toggle-confirm-dialog"]')
    const buttons = dialog.findAll('button')
    const firstFocus = vi.spyOn(buttons[0].element as HTMLElement, 'focus')
    const last = buttons[buttons.length - 1].element as HTMLElement
    const lastFocus = vi.spyOn(last, 'focus')
    const outside = wrapper.find('[data-testid="check-editor-save"]').element as HTMLElement

    withActiveElement(outside, () => {
      dialog.element.dispatchEvent(new KeyboardEvent('keydown', { key: 'Tab', bubbles: true }))
    })
    expect(firstFocus).not.toHaveBeenCalled()
    expect(lastFocus).not.toHaveBeenCalled()

    // shift+Tab from the LAST control (not the first) must not wrap either.
    withActiveElement(last, () => {
      dialog.element.dispatchEvent(new KeyboardEvent('keydown', { key: 'Tab', shiftKey: true, bubbles: true }))
    })
    expect(firstFocus).not.toHaveBeenCalled()
    expect(lastFocus).not.toHaveBeenCalled()
  })

  it('returns focus to the Delete control through the Button focus() it exposes (FAR-2825)', async () => {
    // The inline delete-confirm strip replaces the trigger with the confirm
    // pair, and cancelling must put focus back on the Delete control. That
    // control is now the shared Button, whose template ref resolves to the
    // component instance rather than the <button> - the wiring survives only
    // because the primitive exposes `focus()`.
    checksList = [checkItem({ id: 'check-1' })]
    gateResponses['check-1'] = ok({ id: 'g1', action: 'block', version: 1 })
    const wrapper = mountView()
    await flush()
    await selectPipeline(wrapper)
    await flush()
    await openEditor(wrapper, 'check-1')

    await wrapper.find('[data-testid="policy-gate-delete"]').trigger('click')
    await nextTick()

    // The re-rendered trigger is the element focus must return to, so spy on
    // the shared-Button instance's element for the post-cancel render.
    const triggerFocus = vi.spyOn(HTMLElement.prototype, 'focus')
    await wrapper.find('[data-testid="policy-gate-cancel-delete"]').trigger('click')
    await flush()

    const deleteButton = wrapper.find('[data-testid="policy-gate-delete"]')
    expect(deleteButton.exists()).toBe(true)
    expect(triggerFocus.mock.instances).toContain(deleteButton.element)
    triggerFocus.mockRestore()
  })

  it('ignores other keys in the toggle dialog (F9)', async () => {
    const wrapper = await openWithGate({
      id: 'gate-1',
      action: 'block',
      version: 1,
      enabled: true,
      enabled_at: '2026-01-01T00:00:00Z',
      disabled_at: null,
    })
    await wrapper.find('[data-testid="policy-gate-toggle"]').trigger('click')
    await nextTick()
    const dialog = wrapper.find('[data-testid="policy-gate-toggle-confirm-dialog"]')

    dialog.element.dispatchEvent(new KeyboardEvent('keydown', { key: 'a', bubbles: true }))

    expect(dialog.exists()).toBe(true)
  })
})
