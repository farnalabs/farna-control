import { describe, it, expect, vi, beforeEach, afterEach, type Mock } from 'vitest'
import { flushPromises, mount, enableAutoUnmount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { computed, nextTick as vueNextTick, ref } from 'vue'
import type { components } from '../lib/api/schema'

type LicenseStatus = components['schemas']['LicenseStatusResponse']
type ProblemDetail = components['schemas']['ProblemDetail']

/** Wire shape of the legacy admin feature-flag fixtures this spec seeds. */
interface FeatureFlagFixture {
  name: string
  description: string
  tier: string
  currently_active: boolean
  depends_on: string[] | null
}

interface FeatureFlagsFixture {
  license: { tier: string; has_license_key: boolean; is_valid: boolean }
  flags: FeatureFlagFixture[]
  would_activate: FeatureFlagFixture[]
}

/** Options the mocked openapi-fetch methods receive. */
interface ApiRequestInit {
  params?: {
    path?: { org_id?: string }
  }
  body?: {
    license_key?: string
  }
}

/** The `{ data, error, response }` envelope the generated client returns. */
interface ApiMockEnvelope {
  data?: unknown
  error?: ProblemDetail | string
  response?: { status?: number }
}

type ApiMockResult = ApiMockEnvelope
type ApiMockCall = (url: string, init?: ApiRequestInit) => Promise<ApiMockResult>

const { getMock, postMock, putMock, deleteMock } = vi.hoisted(() => {
  const postMock = vi.fn<ApiMockCall>()
  const putMock = vi.fn<ApiMockCall>()
  const deleteMock = vi.fn<ApiMockCall>()
  postMock.mockResolvedValue({ data: { tier: 'team', expires_at: '2027-01-01' }, error: undefined })
  putMock.mockResolvedValue({ data: { tier: 'team' }, error: undefined })
  deleteMock.mockResolvedValue({ error: undefined })
  return {
    getMock: vi.fn<ApiMockCall>(),
    postMock,
    putMock,
    deleteMock,
  }
})

async function nextTick() { await vueNextTick(); await flushPromises() }

const mockLicenseFree: LicenseStatus = {
  has_license: false,
  tier: 'community',
  features: [],
  expires_at: null,
  org_id: null,
  renewal_mode: 'manual',
  licence_state: 'none',
}

const mockLicenseTeam: LicenseStatus = {
  has_license: true,
  tier: 'team',
  features: ['parallel_branches', 'eval_system'],
  expires_at: '2026-12-31T23:59:59Z',
  org_id: '11111111-2222-3333-4444-555555555555',
  renewal_mode: 'manual',
  licence_state: 'active',
}

const mockFlagsFree: FeatureFlagsFixture = {
  license: { tier: 'community', has_license_key: false, is_valid: true },
  flags: [
    { name: 'parallel_branches', description: 'Run parallel branches', tier: 'team', currently_active: false, depends_on: null },
    { name: 'hitl_reviews', description: 'Human-in-the-loop gates', tier: 'community', currently_active: true, depends_on: null },
  ],
  would_activate: [
    { name: 'parallel_branches', description: 'Run parallel branches', tier: 'team', currently_active: false, depends_on: null },
  ],
}

const mockFlagsTeam: FeatureFlagsFixture = {
  license: { tier: 'team', has_license_key: true, is_valid: true },
  flags: [
    { name: 'parallel_branches', description: 'Run parallel branches', tier: 'team', currently_active: true, depends_on: null },
    { name: 'hitl_reviews', description: 'Human-in-the-loop gates', tier: 'community', currently_active: true, depends_on: null },
  ],
  would_activate: [],
}

vi.mock('../lib/api/client', () => ({
  api: {
    GET: getMock,
    POST: postMock,
    PUT: putMock,
    DELETE: deleteMock,
  },
  // A decodable token: the org-scoped licence controls need `org_id` from the
  // claims (FAR-2104), and the role/system flag come from the same payload.
  getAccessToken: vi.fn().mockReturnValue(
    `x.${btoa(JSON.stringify({ sub: 'admin@modulo.run', org_id: 'org-1', org_role: 'admin' }))}.y`,
  ),
}))

import SettingsLicenseView from '../views/SettingsLicenseView.vue'

// Every test mounts the view and triggers the plan bootstrap; unmount each
// wrapper so pending plan and permission reads cannot settle into another spec.
enableAutoUnmount(afterEach)

const dialogStubs = ['Dialog', 'DialogContent', 'DialogDescription', 'DialogFooter', 'DialogHeader', 'DialogTitle']

// Stub FormDialog so its @confirm handler (applyKey / removeLicense) can be
// triggered without rendering the full primevue Dialog tree. The description
// is rendered so a test can assert the scope-specific durability copy
// (FAR-2142), and the default slot is rendered so the install confirmation's
// key preview is reachable (FAR-2154).
const formDialogStub = {
  props: ['open', 'title', 'description', 'confirmText', 'loading'],
  emits: ['confirm'],
  template: `<div v-if="open"><p class="formdialog-description">{{ description }}</p><slot /><button class="formdialog-confirm" @click="$emit('confirm')">{{ confirmText }}</button></div>`,
}

// Renders the renewal notice's dialog body + footer so the grace actions are
// reachable (a bare `true` stub would swallow the slot content).
const primeDialogStub = {
  name: 'Dialog',
  props: ['visible'],
  template: '<div v-if="visible"><slot /><slot name="footer" /></div>',
}

// Object form of the stubs (name -> true) so we can also override FormDialog.
const dialogStubObj = Object.fromEntries(dialogStubs.map((name) => [name, true]))

// The page's licence audience is derived from the caller's server-resolved
// permission list (`GET /api/v1/auth/permissions`) — the same registry the
// licence endpoints enforce — so every mount answers that read. Default: an
// org admin (org.license.manage), which is the page's intended audience.
function planPayloadFor(licenseData: LicenseStatus, flagsData: FeatureFlagsFixture) {
  return {
    license: {
      tier: licenseData.tier,
      expires_at: licenseData.expires_at,
      org_id: licenseData.org_id,
    },
    dev_mode: false,
    flags: flagsData.flags.map((flag) => ({
      name: flag.name,
      description: flag.description,
      currently_active: flag.currently_active,
    })),
  }
}

function mockApiResponses(
  apiGet: Mock<ApiMockCall>,
  licenseData: LicenseStatus,
  flagsData: FeatureFlagsFixture,
  permissions: string[] = ['org.license.manage'],
) {
  apiGet.mockImplementation((path: string) => {
    if (path === '/api/v1/admin/license') {
      return Promise.resolve({ data: licenseData, error: undefined })
    }
    if (path === '/api/v1/plan') {
      return Promise.resolve({ data: planPayloadFor(licenseData, flagsData), error: undefined })
    }
    if (path === '/api/v1/auth/permissions') {
      return Promise.resolve({ data: { permissions }, error: undefined })
    }
    if (path === '/api/v1/admin/feature-flags') {
      return Promise.resolve({ data: flagsData, error: undefined })
    }
    return Promise.resolve({ data: null, error: undefined })
  })
}

const SYSTEM_PERMISSIONS = ['org.license.manage', 'system.config.manage']

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null
}

/** The `SettingsLicenseView` setup bindings these specs drive directly. */
interface SettingsLicenseVm {
  applyKey: () => Promise<void>
  applySystemKey: () => Promise<void>
  removeLicense: () => Promise<void>
}

function isSettingsLicenseVm(value: unknown): value is SettingsLicenseVm {
  if (!isRecord(value)) return false
  return (
    typeof value.applyKey === 'function' &&
    typeof value.applySystemKey === 'function' &&
    typeof value.removeLicense === 'function'
  )
}

/**
 * `SettingsLicenseView` is a `<script setup>` component with no `defineExpose`,
 * so its public instance type omits the setup bindings while `wrapper.vm` (the
 * VTU proxy over the raw setup state) does expose them. Check the proxy carries
 * the bindings before handing it back typed.
 */
function settingsLicenseVm(wrapper: { vm: unknown }): SettingsLicenseVm {
  const vm = wrapper.vm
  if (!isSettingsLicenseVm(vm)) {
    throw new Error('mounted SettingsLicenseView instance does not expose the expected setup bindings')
  }
  return vm
}

describe('SettingsLicenseView', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.clearAllMocks()
  })

  it('renders without crashing', async () => {
    mockApiResponses(getMock, mockLicenseFree, mockFlagsFree)

    const wrapper = mount(SettingsLicenseView, {
      global: { plugins: [createPinia()], stubs: dialogStubs },
    })
    await nextTick()
    await nextTick()
    await nextTick()
    expect(wrapper.exists()).toBe(true)
  })

  it('shows loading spinner initially', async () => {
    getMock.mockImplementation((path: string) => {
      if (path === '/api/v1/admin/license') {
        return new Promise<ApiMockResult>(() => {})
      }
      if (path === '/api/v1/plan') {
        return Promise.resolve({
          data: planPayloadFor(mockLicenseFree, mockFlagsFree),
          error: undefined,
        })
      }
      if (path === '/api/v1/auth/permissions') {
        return Promise.resolve({ data: { permissions: ['org.license.manage'] }, error: undefined })
      }
      return Promise.resolve({ data: null, error: undefined })
    })

    const wrapper = mount(SettingsLicenseView, {
      global: { plugins: [createPinia()], stubs: dialogStubs },
    })
    await nextTick()
    expect(wrapper.find('.animate-spin').exists()).toBe(true)
  })

  it('shows error alert on API failure', async () => {
    getMock.mockImplementation((path: string) => {
      if (path === '/api/v1/plan') {
        return Promise.resolve({
          data: planPayloadFor(mockLicenseFree, mockFlagsFree),
          error: undefined,
        })
      }
      if (path === '/api/v1/auth/permissions') {
        return Promise.resolve({ data: { permissions: ['org.license.manage'] }, error: undefined })
      }
      return Promise.resolve({ data: null, error: 'License API error' })
    })

    const wrapper = mount(SettingsLicenseView, {
      global: { plugins: [createPinia()], stubs: dialogStubs },
    })
    await nextTick()
    await nextTick()
    await nextTick()
    expect(wrapper.text()).toContain('License API error')
  })

  it('displays Free Tier content', async () => {
    mockApiResponses(getMock, mockLicenseFree, mockFlagsFree)

    const wrapper = mount(SettingsLicenseView, {
      global: { plugins: [createPinia()], stubs: dialogStubs },
    })
    await nextTick()
    await nextTick()
    await nextTick()
    expect(wrapper.text()).toContain('Community')
    expect(wrapper.text()).toContain('Get a Team License')
  })

  it('displays Team tier content', async () => {
    mockApiResponses(getMock, mockLicenseTeam, mockFlagsTeam)

    const wrapper = mount(SettingsLicenseView, {
      global: { plugins: [createPinia()], stubs: dialogStubs },
    })
    await nextTick()
    await nextTick()
    await nextTick()
    expect(wrapper.text()).toContain('Team')
    expect(wrapper.text()).toContain('#11111111')
    expect(wrapper.text()).toContain('December')
    expect(wrapper.text()).toContain('Team license key active')
  })

  it('renders a Team licence without an org id or expiry and omits those rows', async () => {
    mockApiResponses(getMock, { ...mockLicenseTeam, org_id: null, expires_at: null }, mockFlagsTeam)

    const wrapper = mount(SettingsLicenseView, {
      global: { plugins: [createPinia()], stubs: dialogStubs },
    })
    await nextTick()
    await nextTick()
    await nextTick()
    // A Team key is not guaranteed to carry an org id or an expiry, so the
    // tier still renders while the licensed-to / expires rows stay absent.
    expect(wrapper.text()).toContain('Team')
    expect(wrapper.text()).not.toContain('Licensed to')
    expect(wrapper.text()).not.toContain('Expires')
  })

  it('renders a non-ISO expiry verbatim instead of Invalid Date', async () => {
    mockApiResponses(getMock, { ...mockLicenseTeam, expires_at: 'not-a-date' }, mockFlagsTeam)

    const wrapper = mount(SettingsLicenseView, {
      global: { plugins: [createPinia()], stubs: dialogStubs },
    })
    await nextTick()
    await nextTick()
    await nextTick()
    expect(wrapper.text()).toContain('not-a-date')
    expect(wrapper.text()).not.toContain('Invalid Date')
  })

  it('does not render per-feature checklist (simplified UI)', async () => {
    mockApiResponses(getMock, mockLicenseTeam, mockFlagsTeam)

    const wrapper = mount(SettingsLicenseView, {
      global: { plugins: [createPinia()], stubs: dialogStubs },
    })
    await nextTick()
    await nextTick()
    await nextTick()
    expect(wrapper.text()).not.toContain('parallel_branches')
    expect(wrapper.text()).not.toContain('features active')
    expect(wrapper.text()).not.toContain('would activate with Team')
  })

  it('an org admin gets the organisation key controls and NOT the system controls', async () => {
    mockApiResponses(getMock, mockLicenseTeam, mockFlagsTeam)

    const wrapper = mount(SettingsLicenseView, {
      global: { plugins: [createPinia()], stubs: dialogStubs },
    })
    await nextTick()
    await nextTick()
    await nextTick()
    expect(wrapper.find('[data-testid="licence-org-controls"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="licence-system-controls"]').exists()).toBe(false)
    // FAR-2110: the instance-wide Remove control is the system admin's alone.
    expect(wrapper.find('[data-testid="license-remove-btn-system"]').exists()).toBe(false)
    expect(wrapper.find('textarea').exists()).toBe(true)
    expect(wrapper.text()).toContain('Apply Key')
    expect(wrapper.text()).toContain('Organization License')
    expect(wrapper.text()).not.toContain('Verify Key')
  })

  it('a system admin gets the system-level controls as well as the org ones', async () => {
    mockApiResponses(getMock, mockLicenseTeam, mockFlagsTeam, SYSTEM_PERMISSIONS)

    const wrapper = mount(SettingsLicenseView, {
      global: { plugins: [createPinia()], stubs: dialogStubs },
    })
    await nextTick()
    await nextTick()
    await nextTick()
    expect(wrapper.find('[data-testid="licence-system-controls"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="licence-org-controls"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="license-remove-btn-system"]').exists()).toBe(true)
    // FAR-2154: the misleading "Verify Key" control is gone — the only licence
    // write is install, behind a confirmation step.
    expect(wrapper.find('[data-testid="license-verify-btn"]').exists()).toBe(false)
    expect(wrapper.text()).not.toContain('Verify Key')
    expect(wrapper.text()).toContain('Install license')
  })

  // ── FAR-2142: no restart instruction; durability stated per scope ────

  it('never tells the operator a restart is required, and states each scope\'s durability', async () => {
    mockApiResponses(getMock, mockLicenseTeam, mockFlagsTeam, SYSTEM_PERMISSIONS)

    const wrapper = mount(SettingsLicenseView, {
      global: { plugins: [createPinia()], stubs: dialogStubs },
    })
    await nextTick(); await nextTick(); await nextTick()

    const text = wrapper.text()
    // Installing a key takes effect immediately, so the old "requires a
    // server restart" instruction is gone for BOTH scopes.
    expect(text).not.toContain('requires a server restart')
    expect(text).not.toContain('restart to take full effect')
    // Both scopes are persisted now (FAR-2158): the org key in the org row and
    // the instance-wide key in system_config, so neither note claims memory-only.
    expect(text).toContain('survives a restart or redeploy')
    expect(text).not.toContain('held in memory only')
    // FARNA_CONTROL_LICENSE_KEY survives only as the deployment-wide alternative.
    expect(text).toContain('FARNA_CONTROL_LICENSE_KEY')
  })

  it('the apply dialog states durability for the ORGANISATION scope', async () => {
    mockApiResponses(getMock, mockLicenseTeam, mockFlagsTeam)

    const wrapper = mount(SettingsLicenseView, {
      global: { plugins: [createPinia()], stubs: { ...dialogStubObj, FormDialog: formDialogStub } },
    })
    await nextTick(); await nextTick(); await nextTick()

    await wrapper.find('textarea').setValue('org-key')
    await wrapper.find('[data-testid="license-apply-btn"]').trigger('click')
    await nextTick()

    const description = wrapper.find('.formdialog-description').text()
    expect(description).toContain("organization's current license key")
    expect(description).toContain('survives a restart or redeploy')
    expect(description).not.toContain('requires a server restart')
    expect(description).not.toContain('held in memory only')
  })

  it('the apply dialog states the SYSTEM scope is durable and names FARNA_CONTROL_LICENSE_KEY', async () => {
    mockApiResponses(getMock, mockLicenseTeam, mockFlagsTeam, SYSTEM_PERMISSIONS)

    const wrapper = mount(SettingsLicenseView, {
      global: { plugins: [createPinia()], stubs: { ...dialogStubObj, FormDialog: formDialogStub } },
    })
    await nextTick(); await nextTick(); await nextTick()

    await wrapper.find('[data-testid="license-key-input-system"]').setValue('system-key')
    await wrapper.find('[data-testid="license-apply-btn-system"]').trigger('click')
    await nextTick()

    const description = wrapper.find('.formdialog-description').text()
    expect(description).toContain('instance-wide license key')
    expect(description).toContain('survives a restart or redeploy')
    expect(description).toContain('FARNA_CONTROL_LICENSE_KEY')
    expect(description).not.toContain('held in memory only')
    expect(description).not.toContain('requires a server restart')
  })

  it('shows why the server refused a key inside the still-open apply dialog (FAR-3073)', async () => {
    mockApiResponses(getMock, mockLicenseTeam, mockFlagsTeam)
    const detail = 'This license key was issued for a different organisation'
    putMock.mockResolvedValue({
      data: undefined,
      error: { type: 'about:blank', title: 'Validation Error', status: 422, detail },
    })

    const wrapper = mount(SettingsLicenseView, {
      global: { plugins: [createPinia()], stubs: { ...dialogStubObj, FormDialog: formDialogStub } },
    })
    await nextTick(); await nextTick(); await nextTick()

    await wrapper.find('textarea').setValue('other-org-key')
    await wrapper.find('[data-testid="license-apply-btn"]').trigger('click')
    await nextTick()
    await wrapper.find('.formdialog-confirm').trigger('click')
    await flushPromises(); await nextTick()

    expect(wrapper.find('[data-testid="licence-apply-error"]').text()).toContain(detail)
  })

  it('a principal without org.license.manage gets neither control section', async () => {
    mockApiResponses(getMock, mockLicenseTeam, mockFlagsTeam, [])

    const wrapper = mount(SettingsLicenseView, {
      global: { plugins: [createPinia()], stubs: dialogStubs },
    })
    await nextTick()
    await nextTick()
    await nextTick()
    expect(wrapper.find('[data-testid="licence-org-controls"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="licence-system-controls"]').exists()).toBe(false)
  })

  it('does not link to the removed /licence/claim page (FAR-2155)', async () => {
    mockApiResponses(getMock, mockLicenseTeam, mockFlagsTeam, SYSTEM_PERMISSIONS)

    const wrapper = mount(SettingsLicenseView, {
      global: { plugins: [createPinia()], stubs: dialogStubs },
    })
    await nextTick(); await nextTick(); await nextTick()

    const claimLinks = wrapper
      .findAll('a')
      .filter((anchor) => (anchor.attributes('href') ?? '').includes('/licence/claim'))
    expect(claimLinks).toHaveLength(0)
    expect(wrapper.text()).not.toContain('Renewed early')
  })

  it('has a single system licence action that installs only after confirmation (FAR-2154)', async () => {
    mockApiResponses(getMock, mockLicenseTeam, mockFlagsTeam, SYSTEM_PERMISSIONS)
    postMock.mockResolvedValue({ data: { tier: 'team' }, error: undefined })

    const wrapper = mount(SettingsLicenseView, {
      global: { plugins: [createPinia()], stubs: { ...dialogStubObj, FormDialog: formDialogStub } },
    })
    await nextTick(); await nextTick(); await nextTick()

    // Exactly one control that writes the instance-wide licence.
    expect(wrapper.find('[data-testid="license-verify-btn"]').exists()).toBe(false)
    expect(wrapper.findAll('[data-testid="license-apply-btn-system"]')).toHaveLength(1)

    await wrapper.find('[data-testid="license-key-input-system"]').setValue('system-key')
    // Typing and opening the confirmation are not writes.
    expect(postMock).not.toHaveBeenCalled()
    await wrapper.find('[data-testid="license-apply-btn-system"]').trigger('click')
    await nextTick(); await flushPromises(); await nextTick()
    expect(postMock).not.toHaveBeenCalled()

    // Confirming is the single write.
    await wrapper.find('.formdialog-confirm').trigger('click')
    await nextTick(); await flushPromises(); await nextTick()
    expect(postMock).toHaveBeenCalledTimes(1)
    expect(postMock).toHaveBeenCalledWith('/api/v1/admin/license', {
      body: { license_key: 'system-key' },
    })
  })

  it('shows the decoded key claims in the install confirmation before committing (FAR-2154)', async () => {
    mockApiResponses(getMock, mockLicenseTeam, mockFlagsTeam, SYSTEM_PERMISSIONS)
    postMock.mockResolvedValue({ data: { tier: 'team' }, error: undefined })

    // The wire format is <base64(payload)>.<base64(signature)> (license.py).
    // Midday UTC keeps the rendered date stable across host timezones.
    const payload = btoa(
      JSON.stringify({
        tier: 'team',
        expires_at: '2027-01-01T12:00:00Z',
        starts_at: '2026-12-01T12:00:00Z',
      }),
    )
    const key = `${payload}.${btoa('signature')}`

    const wrapper = mount(SettingsLicenseView, {
      global: { plugins: [createPinia()], stubs: { ...dialogStubObj, FormDialog: formDialogStub } },
    })
    await nextTick(); await nextTick(); await nextTick()

    await wrapper.find('[data-testid="license-key-input-system"]').setValue(key)
    await wrapper.find('[data-testid="license-apply-btn-system"]').trigger('click')
    await nextTick(); await flushPromises(); await nextTick()

    const preview = wrapper.find('[data-testid="licence-key-preview"]')
    expect(preview.exists()).toBe(true)
    expect(preview.text()).toContain('team')
    expect(preview.text()).toContain('January 1, 2027')
    expect(preview.text()).toContain('December 1, 2026')
    // Nothing is written until the operator confirms the parsed details.
    expect(postMock).not.toHaveBeenCalled()
  })

  it('omits preview claims whose value is not a string (FAR-2154)', async () => {
    mockApiResponses(getMock, mockLicenseTeam, mockFlagsTeam, SYSTEM_PERMISSIONS)

    // A well-formed payload whose claims are the wrong type must render an
    // empty review list rather than leaking a raw value into the dialog.
    const payload = btoa(JSON.stringify({ tier: 42, expires_at: null, starts_at: ['2026-12-01'] }))
    const key = `${payload}.${btoa('signature')}`

    const wrapper = mount(SettingsLicenseView, {
      global: { plugins: [createPinia()], stubs: { ...dialogStubObj, FormDialog: formDialogStub } },
    })
    await nextTick(); await nextTick(); await nextTick()

    await wrapper.find('[data-testid="license-key-input-system"]').setValue(key)
    await wrapper.find('[data-testid="license-apply-btn-system"]').trigger('click')
    await nextTick(); await flushPromises(); await nextTick()

    const preview = wrapper.find('[data-testid="licence-key-preview"]')
    expect(preview.exists()).toBe(true)
    expect(preview.text()).toContain('not yet verified')
    expect(preview.text()).not.toContain('42')
    expect(preview.text()).not.toContain('2026-12-01')
  })

  it('treats a key with no payload segment as unreadable (FAR-2154)', async () => {
    mockApiResponses(getMock, mockLicenseTeam, mockFlagsTeam, SYSTEM_PERMISSIONS)

    const wrapper = mount(SettingsLicenseView, {
      global: { plugins: [createPinia()], stubs: { ...dialogStubObj, FormDialog: formDialogStub } },
    })
    await nextTick(); await nextTick(); await nextTick()

    // `<signature>` with an empty payload segment: non-empty enough to open
    // the dialog, but nothing to decode.
    await wrapper.find('[data-testid="license-key-input-system"]').setValue('.signature')
    await wrapper.find('[data-testid="license-apply-btn-system"]').trigger('click')
    await nextTick(); await flushPromises(); await nextTick()

    expect(wrapper.find('[data-testid="licence-key-preview"]').exists()).toBe(false)
    expect(wrapper.text()).toContain("This key's details cannot be read here")
  })

  it('still installs a key whose payload cannot be decoded, and surfaces the server detail', async () => {
    mockApiResponses(getMock, mockLicenseTeam, mockFlagsTeam, SYSTEM_PERMISSIONS)
    // The server is what verifies the key, so an undecodable key must still be
    // installable — and its actionable ProblemDetail detail must reach the
    // operator rather than "[object Object]" (FAR-2091).
    postMock.mockResolvedValue({
      data: null,
      error: {
        type: 'urn:problem:modulo:bad_request',
        title: 'Bad Request',
        status: 400,
        detail: 'Licence key is not signed by the configured trust anchor',
      },
    })

    const wrapper = mount(SettingsLicenseView, {
      global: { plugins: [createPinia()], stubs: { ...dialogStubObj, FormDialog: formDialogStub } },
    })
    await nextTick(); await nextTick(); await nextTick()

    await wrapper.find('[data-testid="license-key-input-system"]').setValue('not-a-valid-key')
    await wrapper.find('[data-testid="license-apply-btn-system"]').trigger('click')
    await nextTick(); await flushPromises(); await nextTick()
    expect(wrapper.find('[data-testid="licence-key-preview"]').exists()).toBe(false)

    await wrapper.find('.formdialog-confirm').trigger('click')
    await nextTick(); await flushPromises(); await nextTick()
    expect(postMock).toHaveBeenCalledTimes(1)
    expect(wrapper.text()).toContain('Licence key is not signed by the configured trust anchor')
    expect(wrapper.text()).not.toContain('[object Object]')
  })

  it('an org admin installs the key through the org-scoped endpoint', async () => {
    mockApiResponses(getMock, mockLicenseTeam, mockFlagsTeam)
    putMock.mockResolvedValue({ data: { tier: 'team' }, error: undefined })

    const wrapper = mount(SettingsLicenseView, {
      global: { plugins: [createPinia()], stubs: { ...dialogStubObj, FormDialog: formDialogStub } },
    })
    await nextTick(); await nextTick(); await nextTick()
    await wrapper.find('textarea').setValue('org-key')
    await wrapper.find('[data-testid="license-apply-btn"]').trigger('click')
    await nextTick(); await flushPromises(); await nextTick()
    await wrapper.find('.formdialog-confirm').trigger('click')
    await nextTick(); await flushPromises(); await nextTick()

    expect(putMock).toHaveBeenCalledWith('/api/v1/admin/orgs/{org_id}/license', {
      params: { path: { org_id: 'org-1' } },
      body: { license_key: 'org-key' },
    })
    expect(postMock).not.toHaveBeenCalled()
  })

  it('a system admin installs the instance-wide key through the system endpoint', async () => {
    mockApiResponses(getMock, mockLicenseTeam, mockFlagsTeam, SYSTEM_PERMISSIONS)
    postMock.mockResolvedValue({ data: { tier: 'team' }, error: undefined })

    const wrapper = mount(SettingsLicenseView, {
      global: { plugins: [createPinia()], stubs: { ...dialogStubObj, FormDialog: formDialogStub } },
    })
    await nextTick(); await nextTick(); await nextTick()
    await wrapper.find('[data-testid="license-key-input-system"]').setValue('system-key')
    await wrapper.find('[data-testid="license-apply-btn-system"]').trigger('click')
    await nextTick(); await flushPromises(); await nextTick()
    await wrapper.find('.formdialog-confirm').trigger('click')
    await nextTick(); await flushPromises(); await nextTick()

    expect(postMock).toHaveBeenCalledWith('/api/v1/admin/license', {
      body: { license_key: 'system-key' },
    })
  })

  it('a system admin removes the INSTANCE-WIDE key through the system endpoint', async () => {
    mockApiResponses(getMock, mockLicenseTeam, mockFlagsTeam, SYSTEM_PERMISSIONS)
    deleteMock.mockResolvedValue({ error: undefined })

    const wrapper = mount(SettingsLicenseView, {
      global: { plugins: [createPinia()], stubs: { ...dialogStubObj, FormDialog: formDialogStub } },
    })
    await nextTick(); await nextTick(); await nextTick()
    await wrapper.find('[data-testid="license-remove-btn-system"]').trigger('click')
    await nextTick(); await flushPromises(); await nextTick()
    await wrapper.find('.formdialog-confirm').trigger('click')
    await nextTick(); await flushPromises(); await nextTick()

    expect(deleteMock).toHaveBeenCalledTimes(1)
    expect(deleteMock).toHaveBeenCalledWith('/api/v1/admin/license')
    // The org-scoped route is NOT touched by the system control.
    expect(deleteMock).not.toHaveBeenCalledWith('/api/v1/admin/orgs/{org_id}/license', expect.anything())
  })

  it('removeSystemLicense surfaces an error when the API returns an error', async () => {
    mockApiResponses(getMock, mockLicenseTeam, mockFlagsTeam, SYSTEM_PERMISSIONS)
    deleteMock.mockResolvedValue({ error: 'nope' })

    const wrapper = mount(SettingsLicenseView, {
      global: { plugins: [createPinia()], stubs: { ...dialogStubObj, FormDialog: formDialogStub } },
    })
    await nextTick(); await nextTick(); await nextTick()
    await wrapper.find('[data-testid="license-remove-btn-system"]').trigger('click')
    await nextTick(); await flushPromises(); await nextTick()
    await wrapper.find('.formdialog-confirm').trigger('click')
    await nextTick(); await flushPromises(); await nextTick()

    expect(wrapper.text()).toContain('Failed to remove')
  })

  it('removeSystemLicense surfaces an error when the API call throws', async () => {
    mockApiResponses(getMock, mockLicenseTeam, mockFlagsTeam, SYSTEM_PERMISSIONS)
    deleteMock.mockRejectedValue(new Error('network-down'))

    const wrapper = mount(SettingsLicenseView, {
      global: { plugins: [createPinia()], stubs: { ...dialogStubObj, FormDialog: formDialogStub } },
    })
    await nextTick(); await nextTick(); await nextTick()
    await wrapper.find('[data-testid="license-remove-btn-system"]').trigger('click')
    await nextTick(); await flushPromises(); await nextTick()
    await wrapper.find('.formdialog-confirm').trigger('click')
    await nextTick(); await flushPromises(); await nextTick()

    expect(wrapper.text()).toContain('Failed to remove')
  })

  it('a system admin sees the system Remove control only when a licence is installed', async () => {
    mockApiResponses(getMock, mockLicenseFree, mockFlagsFree, SYSTEM_PERMISSIONS)

    const wrapper = mount(SettingsLicenseView, {
      global: { plugins: [createPinia()], stubs: dialogStubs },
    })
    await nextTick(); await nextTick(); await nextTick()
    expect(wrapper.find('[data-testid="licence-system-controls"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="license-remove-btn-system"]').exists()).toBe(false)
  })

  it('applyKey surfaces an error when the API returns an error', async () => {
    mockApiResponses(getMock, mockLicenseTeam, mockFlagsTeam)
    putMock.mockResolvedValue({ data: null, error: 'boom' })

    const wrapper = mount(SettingsLicenseView, {
      global: { plugins: [createPinia()], stubs: { ...dialogStubObj, FormDialog: formDialogStub } },
    })
    await nextTick(); await nextTick(); await nextTick()
    await wrapper.find('textarea').setValue('some-key')
    await wrapper.find('[data-testid="license-apply-btn"]').trigger('click')
    await nextTick(); await flushPromises(); await nextTick()
    await wrapper.find('.formdialog-confirm').trigger('click')
    await nextTick(); await flushPromises(); await nextTick()
    expect(wrapper.text()).toContain('Failed to apply')
  })

  it('applyKey surfaces an error when the API call throws', async () => {
    mockApiResponses(getMock, mockLicenseTeam, mockFlagsTeam)
    putMock.mockRejectedValue(new Error('network-down'))

    const wrapper = mount(SettingsLicenseView, {
      global: { plugins: [createPinia()], stubs: { ...dialogStubObj, FormDialog: formDialogStub } },
    })
    await nextTick(); await nextTick(); await nextTick()
    await wrapper.find('textarea').setValue('some-key')
    await wrapper.find('[data-testid="license-apply-btn"]').trigger('click')
    await nextTick(); await flushPromises(); await nextTick()
    await wrapper.find('.formdialog-confirm').trigger('click')
    await nextTick(); await flushPromises(); await nextTick()
    expect(wrapper.text()).toContain('Failed to apply')
  })

  it('removeLicense surfaces an error when the API returns an error', async () => {
    mockApiResponses(getMock, mockLicenseTeam, mockFlagsTeam)
    deleteMock.mockResolvedValue({ error: 'nope' })

    const wrapper = mount(SettingsLicenseView, {
      global: { plugins: [createPinia()], stubs: { ...dialogStubObj, FormDialog: formDialogStub } },
    })
    await nextTick(); await nextTick(); await nextTick()
    const removeBtn = wrapper.findAll('button').find((b) => b.text() === 'Remove License')
    expect(removeBtn).toBeTruthy()
    if (!removeBtn) throw new Error('Remove License button is not rendered')
    await removeBtn.trigger('click')
    await nextTick(); await flushPromises(); await nextTick()
    await wrapper.find('.formdialog-confirm').trigger('click')
    await nextTick(); await flushPromises(); await nextTick()
    expect(wrapper.text()).toContain('Failed to remove')
  })

  it('an org admin removes the ORGANISATION key through the org-scoped endpoint', async () => {
    mockApiResponses(getMock, mockLicenseTeam, mockFlagsTeam)
    deleteMock.mockResolvedValue({ error: undefined })

    const wrapper = mount(SettingsLicenseView, {
      global: { plugins: [createPinia()], stubs: { ...dialogStubObj, FormDialog: formDialogStub } },
    })
    await nextTick(); await nextTick(); await nextTick()
    const removeBtn = wrapper.findAll('button').find((b) => b.text() === 'Remove License')
    if (!removeBtn) throw new Error('Remove License button is not rendered')
    await removeBtn.trigger('click')
    await nextTick(); await flushPromises(); await nextTick()
    await wrapper.find('.formdialog-confirm').trigger('click')
    await nextTick(); await flushPromises(); await nextTick()

    expect(deleteMock).toHaveBeenCalledWith('/api/v1/admin/orgs/{org_id}/license', {
      params: { path: { org_id: 'org-1' } },
    })
  })

  it('removeLicense surfaces an error when the API call throws', async () => {
    mockApiResponses(getMock, mockLicenseTeam, mockFlagsTeam)
    deleteMock.mockRejectedValue(new Error('network-down'))

    const wrapper = mount(SettingsLicenseView, {
      global: { plugins: [createPinia()], stubs: { ...dialogStubObj, FormDialog: formDialogStub } },
    })
    await nextTick(); await nextTick(); await nextTick()
    const removeBtn = wrapper.findAll('button').find((b) => b.text() === 'Remove License')
    expect(removeBtn).toBeTruthy()
    if (!removeBtn) throw new Error('Remove License button is not rendered')
    await removeBtn.trigger('click')
    await nextTick(); await flushPromises(); await nextTick()
    await wrapper.find('.formdialog-confirm').trigger('click')
    await nextTick(); await flushPromises(); await nextTick()
    expect(wrapper.text()).toContain('Failed to remove')
  })

  // ── Guards on the two licence scopes (FAR-2104) ─────────────────────

  it('applyKey does nothing when the org key field is empty', async () => {
    mockApiResponses(getMock, mockLicenseTeam, mockFlagsTeam)

    const wrapper = mount(SettingsLicenseView, {
      global: { plugins: [createPinia()], stubs: { ...dialogStubObj, FormDialog: formDialogStub } },
    })
    await nextTick(); await nextTick(); await nextTick()

    await settingsLicenseVm(wrapper).applyKey()
    expect(putMock).not.toHaveBeenCalled()
  })

  it('applySystemKey does nothing when the system key field is empty', async () => {
    mockApiResponses(getMock, mockLicenseTeam, mockFlagsTeam, SYSTEM_PERMISSIONS)

    const wrapper = mount(SettingsLicenseView, {
      global: { plugins: [createPinia()], stubs: { ...dialogStubObj, FormDialog: formDialogStub } },
    })
    await nextTick(); await nextTick(); await nextTick()

    await settingsLicenseVm(wrapper).applySystemKey()
    expect(postMock).not.toHaveBeenCalled()
  })

  it('applySystemKey surfaces an error when the API returns an error', async () => {
    mockApiResponses(getMock, mockLicenseTeam, mockFlagsTeam, SYSTEM_PERMISSIONS)
    postMock.mockResolvedValue({ data: null, error: 'boom' })

    const wrapper = mount(SettingsLicenseView, {
      global: { plugins: [createPinia()], stubs: { ...dialogStubObj, FormDialog: formDialogStub } },
    })
    await nextTick(); await nextTick(); await nextTick()
    await wrapper.find('[data-testid="license-key-input-system"]').setValue('system-key')
    await wrapper.find('[data-testid="license-apply-btn-system"]').trigger('click')
    await nextTick(); await flushPromises(); await nextTick()
    await wrapper.find('.formdialog-confirm').trigger('click')
    await nextTick(); await flushPromises(); await nextTick()

    expect(postMock).toHaveBeenCalledWith('/api/v1/admin/license', {
      body: { license_key: 'system-key' },
    })
    expect(wrapper.text()).toContain('Failed to apply')
  })

  it('applySystemKey surfaces an error when the API call throws', async () => {
    mockApiResponses(getMock, mockLicenseTeam, mockFlagsTeam, SYSTEM_PERMISSIONS)
    postMock.mockRejectedValue(new Error('network-down'))

    const wrapper = mount(SettingsLicenseView, {
      global: { plugins: [createPinia()], stubs: { ...dialogStubObj, FormDialog: formDialogStub } },
    })
    await nextTick(); await nextTick(); await nextTick()
    await wrapper.find('[data-testid="license-key-input-system"]').setValue('system-key')
    await wrapper.find('[data-testid="license-apply-btn-system"]').trigger('click')
    await nextTick(); await flushPromises(); await nextTick()
    await wrapper.find('.formdialog-confirm').trigger('click')
    await nextTick(); await flushPromises(); await nextTick()

    expect(wrapper.text()).toContain('Failed to apply')
  })

  it('removeLicense does nothing when the caller has no org id', async () => {
    const { getAccessToken } = await import('../lib/api/client')
    mockApiResponses(getMock, mockLicenseTeam, mockFlagsTeam)
    const withoutOrg = `x.${btoa(JSON.stringify({ sub: 'admin@modulo.run', org_role: 'admin' }))}.y`
    vi.mocked(getAccessToken).mockReturnValue(withoutOrg)

    try {
      const wrapper = mount(SettingsLicenseView, {
        global: { plugins: [createPinia()], stubs: { ...dialogStubObj, FormDialog: formDialogStub } },
      })
      await nextTick(); await nextTick(); await nextTick()

      // Without an org there is no org-scoped endpoint to call.
      await settingsLicenseVm(wrapper).removeLicense()
      expect(deleteMock).not.toHaveBeenCalled()
    } finally {
      vi.mocked(getAccessToken).mockReturnValue(
        `x.${btoa(JSON.stringify({ sub: 'admin@modulo.run', org_id: 'org-1', org_role: 'admin' }))}.y`,
      )
    }
  })

  // ── FAR-2075: shell-owned renewal surface ───────────────────────────

  it('does not render the renewal surface itself — the authenticated shell owns it', async () => {
    mockApiResponses(
      getMock,
      { ...mockLicenseTeam, licence_state: 'renewal_due', renewal_mode: 'manual', days_until_expiry: 9 },
      mockFlagsTeam,
    )

    const wrapper = mount(SettingsLicenseView, {
      global: { plugins: [createPinia()], stubs: { ...dialogStubObj, Dialog: primeDialogStub } },
    })
    await nextTick()
    await nextTick()
    await nextTick()

    // Mounting it here as well would show two banners (and, in grace, two
    // dialogs) on this one page.
    expect(wrapper.find('[data-testid="licence-renewal-banner"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="licence-grace-dialog"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="licence-lapsed-banner"]').exists()).toBe(false)
  })

  it('reloads its own licence status after a key is applied when mounted without the shell', async () => {
    mockApiResponses(getMock, mockLicenseTeam, mockFlagsTeam)
    putMock.mockResolvedValue({ data: { tier: 'team', expires_at: '2027-01-01' }, error: undefined })

    const wrapper = mount(SettingsLicenseView, {
      global: { plugins: [createPinia()], stubs: { ...dialogStubObj, FormDialog: formDialogStub } },
    })
    await nextTick(); await nextTick(); await nextTick()

    const licenceGets = () =>
      getMock.mock.calls.filter(([path]) => path === '/api/v1/admin/license')
    expect(licenceGets()).toHaveLength(1)

    await wrapper.find('textarea').setValue('some-key')
    await wrapper.find('[data-testid="license-apply-btn"]').trigger('click')
    await nextTick(); await flushPromises(); await nextTick()
    await wrapper.find('.formdialog-confirm').trigger('click')
    await nextTick(); await flushPromises(); await nextTick()

    expect(licenceGets()).toHaveLength(2)
  })

  it('reuses the shell-provided licence status instead of fetching it again', async () => {
    mockApiResponses(getMock, mockLicenseTeam, mockFlagsTeam)

    const status = ref({ ...mockLicenseTeam, licence_state: 'renewal_due', days_until_expiry: 9 })
    const source = {
      data: status,
      loading: computed(() => false),
      error: computed(() => null),
      load: vi.fn(async () => {}),
    }

    const wrapper = mount(SettingsLicenseView, {
      global: {
        plugins: [createPinia()],
        provide: { 'modulo:licence-status': source },
        stubs: { ...dialogStubObj, Dialog: primeDialogStub },
      },
    })
    await nextTick()
    await nextTick()

    // Rendered from the provided status…
    expect(wrapper.text()).toContain('Team')
    expect(wrapper.text()).toContain('#11111111')
    // …and no second GET against the endpoint the shell already read.
    const licenceGets = getMock.mock.calls.filter(
      ([path]) => path === '/api/v1/admin/license',
    )
    expect(licenceGets).toHaveLength(0)
  })

  it('refreshes the shared status after a licence key is applied', async () => {
    mockApiResponses(getMock, mockLicenseTeam, mockFlagsTeam)
    putMock.mockResolvedValue({ data: { tier: 'team', expires_at: '2027-01-01' }, error: undefined })

    const source = {
      data: ref({ ...mockLicenseTeam, licence_state: 'lapsed', has_license: false, tier: 'community' }),
      loading: computed(() => false),
      error: computed(() => null),
      load: vi.fn(async () => {}),
    }

    const wrapper = mount(SettingsLicenseView, {
      global: {
        plugins: [createPinia()],
        provide: { 'modulo:licence-status': source },
        stubs: { ...dialogStubObj, FormDialog: formDialogStub },
      },
    })
    await nextTick()
    await wrapper.find('textarea').setValue('some-key')
    await wrapper.find('[data-testid="license-apply-btn"]').trigger('click')
    await nextTick(); await flushPromises(); await nextTick()
    await wrapper.find('.formdialog-confirm').trigger('click')
    await nextTick(); await flushPromises(); await nextTick()

    // The shell's banner clears only if the shared query is refreshed.
    expect(source.load).toHaveBeenCalledTimes(1)
  })
})
