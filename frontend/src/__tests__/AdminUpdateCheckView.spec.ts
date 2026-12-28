import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises, type DOMWrapper } from '@vue/test-utils'

vi.mock('../lib/api/client', () => ({
  api: {
    GET: vi.fn(),
    PUT: vi.fn(),
    POST: vi.fn(),
  },
  getAccessToken: vi.fn().mockReturnValue('mock-token'),
}))

const mockIsSystemAdmin = vi.hoisted(() => ({ value: true }))
vi.mock('../composables/useCurrentUser', async () => {
  const { computed } = await import('vue')
  return {
    useCurrentUser: () => ({ isSystemAdmin: computed(() => mockIsSystemAdmin.value) }),
  }
})

import AdminUpdateCheckView from '../views/AdminUpdateCheckView.vue'
import { api } from '../lib/api/client'

type Mock = ReturnType<typeof vi.fn>

function getMock(): Mock {
  return api.GET as unknown as Mock
}
function putMock(): Mock {
  return api.PUT as unknown as Mock
}
function postMock(): Mock {
  return api.POST as unknown as Mock
}

interface StatusOverrides {
  [key: string]: unknown
}

function statusPayload(overrides: StatusOverrides = {}): Record<string, unknown> {
  return {
    running_version: '0.4.6',
    egress_allowed: true,
    auto_check_enabled: false,
    feed_url: '',
    interval_seconds: 86400,
    last_check_at: null,
    last_check_result: 'never',
    last_check_error: null,
    latest_version: null,
    update_available: null,
    state: 'unknown',
    message: 'Update check has no verified latest version yet',
    channel: null,
    minimum_upgrade_from: null,
    release_date: null,
    notes_url: null,
    advisories: [],
    ...overrides,
  }
}

function resolveGet(payload: Record<string, unknown>): void {
  getMock().mockResolvedValue({ data: payload, error: undefined })
}

function mountView() {
  return mount(AdminUpdateCheckView)
}

function setFiles(input: Omit<DOMWrapper<HTMLInputElement>, 'exists'>, files: File[]): Promise<void> {
  Object.defineProperty(input.element, 'files', { value: files, configurable: true })
  return input.trigger('change')
}

function makeFile(name: string, content: string): File {
  return new File([content], name, { type: 'application/json' })
}

describe('AdminUpdateCheckView', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    mockIsSystemAdmin.value = true
  })

  it('renders the update-check toggle with the shared checkbox wrapper and control classes', async () => {
    resolveGet(statusPayload())

    const wrapper = mountView()
    await flushPromises()

    const control = wrapper.get('[data-testid="update-check-enabled-toggle"]')
    const label = wrapper.get(`label[for="${control.attributes('id')}"]`)

    expect(label.classes()).toContain('flex')
    expect(label.classes()).toContain('items-center')
    expect(label.classes()).toContain('gap-2')
    expect(label.classes()).toContain('text-sm')
    expect(label.classes()).toContain('cursor-pointer')
    expect(control.classes()).toContain('h-4')
    expect(control.classes()).toContain('w-4')
    expect(control.classes()).toContain('rounded')
    expect(control.classes()).toContain('border-input')
  })

  it('renders the egress-blocked disabled state without implying up to date', async () => {
    resolveGet(
      statusPayload({
        egress_allowed: false,
        auto_check_enabled: true,
        state: 'disabled',
        message:
          'Update check disabled: outbound egress is not allowed (FARNA_CONTROL_UPDATE_CHECK_EGRESS_ALLOWED is false), latest unknown',
      }),
    )

    const wrapper = mountView()
    await flushPromises()

    expect(wrapper.get('[data-testid="update-check-state"]').text()).toBe('Disabled')
    expect(wrapper.get('[data-testid="update-check-message"]').text()).toContain(
      'FARNA_CONTROL_UPDATE_CHECK_EGRESS_ALLOWED',
    )
    expect(wrapper.get('[data-testid="update-check-latest-version"]').text()).toBe('Unknown')
    expect(wrapper.get('[data-testid="update-check-egress-allowed"]').text()).toBe('Blocked')
    expect(wrapper.get('[data-testid="update-check-enabled"]').text()).toBe('Enabled')
    expect(wrapper.text().toLowerCase()).not.toContain('up to date')
  })

  it('renders the never-run (unknown) state without implying up to date', async () => {
    resolveGet(
      statusPayload({
        auto_check_enabled: true,
        state: 'unknown',
        last_check_result: 'never',
        message: 'Update check has no verified latest version yet',
      }),
    )

    const wrapper = mountView()
    await flushPromises()

    expect(wrapper.get('[data-testid="update-check-state"]').text()).toBe('Unknown')
    expect(wrapper.get('[data-testid="update-check-message"]').text()).toBe(
      'Update check has no verified latest version yet',
    )
    expect(wrapper.get('[data-testid="update-check-latest-version"]').text()).toBe('Unknown')
    expect(wrapper.get('[data-testid="update-check-last-check-result"]').text()).toBe('Never run')
    expect(wrapper.get('[data-testid="update-check-last-check-at"]').text()).toBe('Never')
    expect(wrapper.text().toLowerCase()).not.toContain('up to date')
  })

  it('renders the up-to-date state from a verified result', async () => {
    resolveGet(
      statusPayload({
        auto_check_enabled: true,
        state: 'up_to_date',
        last_check_result: 'ok',
        last_check_at: '2026-12-13T10:00:00+00:00',
        latest_version: '0.4.6',
        update_available: false,
        message: 'Running the latest known version (0.4.6).',
        feed_url: 'https://updates.example.com/release.json',
      }),
    )

    const wrapper = mountView()
    await flushPromises()

    expect(wrapper.get('[data-testid="update-check-state"]').text()).toBe('Up to date')
    expect(wrapper.get('[data-testid="update-check-latest-version"]').text()).toBe('0.4.6')
    expect(wrapper.get('[data-testid="update-check-message"]').text()).toContain(
      'Running the latest known version',
    )
    expect(wrapper.get('[data-testid="update-check-feed-url"]').text()).toBe(
      'https://updates.example.com/release.json',
    )
    expect(wrapper.get('[data-testid="update-check-interval"]').text()).toBe('86400')
  })

  it('renders the update-available state with the newer version', async () => {
    resolveGet(
      statusPayload({
        auto_check_enabled: true,
        state: 'update_available',
        last_check_result: 'ok',
        latest_version: '0.4.7',
        update_available: true,
        message: 'A newer version (0.4.7) is available.',
      }),
    )

    const wrapper = mountView()
    await flushPromises()

    expect(wrapper.get('[data-testid="update-check-state"]').text()).toBe('Update available')
    expect(wrapper.get('[data-testid="update-check-latest-version"]').text()).toBe('0.4.7')
    expect(wrapper.get('[data-testid="update-check-message"]').text()).toBe(
      'A newer version (0.4.7) is available.',
    )
  })

  it('lists advisories sorted by severity with affected and not-affected rows', async () => {
    resolveGet(
      statusPayload({
        auto_check_enabled: true,
        state: 'update_available',
        last_check_result: 'ok',
        latest_version: '0.4.7',
        update_available: true,
        message: 'A newer version (0.4.7) is available.',
        advisories: [
          {
            identifier: 'CVE-2026-0002',
            severity: 'low',
            fixed_in: '0.4.0',
            summary: 'A low-severity issue already fixed in the running version.',
            url: 'https://example.com/low',
            affected: false,
          },
          {
            identifier: 'CVE-2026-0001',
            severity: 'critical',
            fixed_in: '0.5.0',
            summary: 'A critical issue fixed only in a newer release.',
            url: 'https://example.com/critical',
            affected: true,
          },
        ],
      }),
    )

    const wrapper = mountView()
    await flushPromises()

    const rows = wrapper.findAll('[data-testid="update-check-advisory-row"]')
    expect(rows).toHaveLength(2)

    // Most severe first.
    expect(rows[0].get('[data-testid="update-check-advisory-identifier"]').text()).toBe(
      'CVE-2026-0001',
    )
    expect(rows[0].get('[data-testid="update-check-advisory-severity"]').text()).toBe('Critical')
    expect(rows[0].get('[data-testid="update-check-advisory-fixed-in"]').text()).toBe('0.5.0')
    expect(rows[0].get('[data-testid="update-check-advisory-status"]').text()).toBe('Affected')
    expect(rows[0].get('[data-testid="update-check-advisory-summary"]').text()).toContain(
      'fixed only in a newer release',
    )
    expect(rows[0].get('[data-testid="update-check-advisory-link"] a').attributes('href')).toBe(
      'https://example.com/critical',
    )

    expect(rows[1].get('[data-testid="update-check-advisory-identifier"]').text()).toBe(
      'CVE-2026-0002',
    )
    expect(rows[1].get('[data-testid="update-check-advisory-severity"]').text()).toBe('Low')
    expect(rows[1].get('[data-testid="update-check-advisory-status"]').text()).toBe('Not affected')

    expect(wrapper.find('[data-testid="update-check-advisories-empty"]').exists()).toBe(false)
  })

  it('announces a successful check in the polite live region and updates the status', async () => {
    resolveGet(statusPayload())
    postMock().mockResolvedValue({
      data: statusPayload({
        auto_check_enabled: true,
        state: 'update_available',
        last_check_result: 'ok',
        latest_version: '0.4.7',
        update_available: true,
        message: 'A newer version (0.4.7) is available.',
      }),
      error: undefined,
    })

    const wrapper = mountView()
    await flushPromises()

    expect(wrapper.get('[data-testid="update-check-state"]').text()).toBe('Unknown')

    await wrapper.get('[data-testid="update-check-run"]').trigger('click')
    await flushPromises()

    expect(postMock()).toHaveBeenCalledWith('/api/v1/admin/update-check/run')
    expect(wrapper.get('[data-testid="update-check-status-live"]').text()).toContain(
      'Check complete:',
    )
    expect(wrapper.get('[data-testid="update-check-status-live"]').attributes('aria-live')).toBe(
      'polite',
    )
    expect(wrapper.get('[data-testid="update-check-state"]').text()).toBe('Update available')
    expect(wrapper.get('[data-testid="update-check-latest-version"]').text()).toBe('0.4.7')
  })

  it('surfaces a failed check (server-recorded failure) in the assertive live region', async () => {
    resolveGet(statusPayload())
    postMock().mockResolvedValue({
      data: statusPayload({
        auto_check_enabled: true,
        state: 'unknown',
        last_check_result: 'failed',
        last_check_error: 'feed request failed: connection refused',
        message: 'Update check has no verified latest version yet',
      }),
      error: undefined,
    })

    const wrapper = mountView()
    await flushPromises()

    await wrapper.get('[data-testid="update-check-run"]').trigger('click')
    await flushPromises()

    const errorRegion = wrapper.get('[data-testid="update-check-error-live"]')
    expect(errorRegion.attributes('aria-live')).toBe('assertive')
    expect(errorRegion.text()).toContain('Check failed:')
    expect(errorRegion.text()).toContain('feed request failed: connection refused')
    expect(wrapper.get('[data-testid="update-check-last-check-error"]').text()).toContain(
      'feed request failed: connection refused',
    )
  })

  it('renders the permission state (not an error toast) when the status read is refused 403', async () => {
    getMock().mockResolvedValue({
      data: undefined,
      error: {
        status: 403,
        detail: "Permission 'system.config.manage' requires system admin role",
      },
      response: { status: 403 },
    })

    const wrapper = mountView()
    await flushPromises()

    expect(wrapper.find('[data-testid="update-check-permission-denied"]').exists()).toBe(true)
    expect(wrapper.get('[data-testid="update-check-permission-denied"]').text()).toContain(
      'You do not have permission',
    )
    expect(wrapper.find('[data-testid="update-check-load-error"]').exists()).toBe(false)
  })

  it('renders the permission state when a control action is refused 403', async () => {
    resolveGet(statusPayload())
    putMock().mockResolvedValue({
      data: undefined,
      error: { status: 403, detail: 'forbidden' },
      response: { status: 403 },
    })

    const wrapper = mountView()
    await flushPromises()

    await wrapper.findAll('form')[0].trigger('submit')
    await flushPromises()

    expect(wrapper.find('[data-testid="update-check-action-permission-denied"]').exists()).toBe(
      true,
    )
    expect(wrapper.get('[data-testid="update-check-action-permission-denied"]').text()).toContain(
      'You do not have permission',
    )
    expect(wrapper.get('[data-testid="update-check-error-live"]').text()).toContain(
      'You do not have permission',
    )
  })

  it('accepts an imported manifest file and reports success', async () => {
    resolveGet(statusPayload())
    postMock().mockResolvedValue({
      data: statusPayload({
        auto_check_enabled: true,
        state: 'up_to_date',
        last_check_result: 'ok',
        latest_version: '0.4.6',
        message: 'Running the latest known version (0.4.6).',
      }),
      error: undefined,
    })

    const wrapper = mountView()
    await flushPromises()

    await setFiles(wrapper.get('[data-testid="update-check-import-manifest-input"]'), [
      makeFile('RELEASE_MANIFEST.json', '{}'),
    ])
    await setFiles(wrapper.get('[data-testid="update-check-import-signature-input"]'), [
      makeFile('RELEASE_MANIFEST.json.sig', '{"key_id":"k","signature":"s"}'),
    ])

    await wrapper.findAll('form')[1].trigger('submit')
    await flushPromises()

    expect(postMock()).toHaveBeenCalledTimes(1)
    const [path, init] = postMock().mock.calls[0]
    expect(path).toBe('/api/v1/admin/update-check/import')
    expect(init.body).toBeInstanceOf(FormData)
    const body = init.body as FormData
    expect(body.get('manifest')).toBeInstanceOf(File)
    expect(body.get('signature')).toBeInstanceOf(File)

    expect(wrapper.get('[data-testid="update-check-status-live"]').text()).toContain(
      'Manifest imported:',
    )
    expect(wrapper.get('[data-testid="update-check-state"]').text()).toBe('Up to date')
  })

  it('reports a rejected import with the server error in the assertive live region', async () => {
    resolveGet(statusPayload())
    postMock().mockResolvedValue({
      data: undefined,
      error: { status: 400, detail: 'manifest verification failed: bad signature' },
      response: { status: 400 },
    })

    const wrapper = mountView()
    await flushPromises()

    await setFiles(wrapper.get('[data-testid="update-check-import-manifest-input"]'), [
      makeFile('RELEASE_MANIFEST.json', '{}'),
    ])
    await setFiles(wrapper.get('[data-testid="update-check-import-signature-input"]'), [
      makeFile('RELEASE_MANIFEST.json.sig', '{"key_id":"k","signature":"s"}'),
    ])

    await wrapper.findAll('form')[1].trigger('submit')
    await flushPromises()

    expect(wrapper.get('[data-testid="update-check-error-live"]').text()).toContain(
      'Action failed:',
    )
    expect(wrapper.get('[data-testid="update-check-error-live"]').text()).toContain(
      'manifest verification failed: bad signature',
    )
  })

  it('refuses an import with no files selected without calling the API', async () => {
    resolveGet(statusPayload())

    const wrapper = mountView()
    await flushPromises()

    await wrapper.findAll('form')[1].trigger('submit')
    await flushPromises()

    expect(postMock()).not.toHaveBeenCalled()
    expect(wrapper.get('[data-testid="update-check-error-live"]').text()).toContain(
      'Select both the manifest and its signature file',
    )
  })

  it('announces settings saved in the polite live region after a successful save', async () => {
    resolveGet(statusPayload())
    putMock().mockResolvedValue({
      data: statusPayload({ auto_check_enabled: true, feed_url: 'https://mirror.example.com/feed.json' }),
      error: undefined,
    })

    const wrapper = mountView()
    await flushPromises()

    await wrapper.findAll('form')[0].trigger('submit')
    await flushPromises()

    expect(putMock()).toHaveBeenCalledWith('/api/v1/admin/update-check/config', {
      body: { auto_check_enabled: false, feed_url: '', interval_seconds: 86400 },
    })
    expect(wrapper.get('[data-testid="update-check-status-live"]').text()).toBe('Settings saved.')
    expect(wrapper.get('[data-testid="update-check-feed-url"]').text()).toBe(
      'https://mirror.example.com/feed.json',
    )
  })

  it('keeps the last verified result when automatic checks are switched off', async () => {
    resolveGet(
      statusPayload({
        auto_check_enabled: true,
        state: 'up_to_date',
        last_check_result: 'ok',
        last_check_at: '2026-12-13T10:00:00+00:00',
        latest_version: '0.4.6',
        update_available: false,
        message: 'Running the latest known version (0.4.6).',
      }),
    )
    putMock().mockResolvedValue({
      data: statusPayload({
        auto_check_enabled: false,
        state: 'up_to_date',
        last_check_result: 'ok',
        last_check_at: '2026-12-13T10:00:00+00:00',
        latest_version: '0.4.6',
        update_available: false,
        message: 'Running the latest known version (0.4.6).',
      }),
      error: undefined,
    })

    const wrapper = mountView()
    await flushPromises()

    expect(wrapper.get('[data-testid="update-check-state"]').text()).toBe('Up to date')
    expect(wrapper.get('[data-testid="update-check-enabled"]').text()).toBe('Enabled')

    await wrapper.get('[data-testid="update-check-enabled-toggle"]').setValue(false)
    await wrapper.findAll('form')[0].trigger('submit')
    await flushPromises()

    expect(putMock()).toHaveBeenCalledWith('/api/v1/admin/update-check/config', {
      body: { auto_check_enabled: false, feed_url: '', interval_seconds: 86400 },
    })
    // The toggle controls automatic checks only; the verified result remains.
    expect(wrapper.get('[data-testid="update-check-enabled"]').text()).toBe('Disabled')
    expect(wrapper.get('[data-testid="update-check-state"]').text()).toBe('Up to date')
    expect(wrapper.get('[data-testid="update-check-latest-version"]').text()).toBe('0.4.6')
  })

  it('disables the check button with copy naming the env var when egress is blocked', async () => {
    resolveGet(
      statusPayload({
        egress_allowed: false,
        auto_check_enabled: false,
        state: 'disabled',
        message:
          'Update check disabled: outbound egress is not allowed (FARNA_CONTROL_UPDATE_CHECK_EGRESS_ALLOWED is false), latest unknown',
      }),
    )

    const wrapper = mountView()
    await flushPromises()

    const button = wrapper.get('[data-testid="update-check-run"]')
    expect(button.attributes('disabled')).toBeDefined()
    expect(wrapper.get('[data-testid="update-check-egress-blocked"]').text()).toContain(
      'FARNA_CONTROL_UPDATE_CHECK_EGRESS_ALLOWED',
    )

    await button.trigger('click')
    await flushPromises()

    expect(postMock()).not.toHaveBeenCalled()
  })

  it('hides the manual check button from a non-system-admin', async () => {
    mockIsSystemAdmin.value = false
    resolveGet(statusPayload())

    const wrapper = mountView()
    await flushPromises()

    expect(wrapper.find('[data-testid="update-check-run"]').exists()).toBe(false)
  })

  it('labels the stored toggle as automatic checks and saves auto_check_enabled', async () => {
    resolveGet(statusPayload({ auto_check_enabled: false }))
    putMock().mockResolvedValue({
      data: statusPayload({ auto_check_enabled: true }),
      error: undefined,
    })

    const wrapper = mountView()
    await flushPromises()

    const toggle = wrapper.get('[data-testid="update-check-enabled-toggle"]')
    const toggleLabel = wrapper.get(`label[for="${toggle.attributes('id')}"]`)
    expect(toggleLabel.text()).toContain('Enable automatic update checks')
    await toggle.setValue(true)
    await wrapper.findAll('form')[0].trigger('submit')
    await flushPromises()

    expect(putMock()).toHaveBeenCalledWith('/api/v1/admin/update-check/config', {
      body: { auto_check_enabled: true, feed_url: '', interval_seconds: 86400 },
    })
  })

  it('does not create a link for an advisory whose URL is not http(s)', async () => {
    resolveGet(
      statusPayload({
        auto_check_enabled: true,
        state: 'update_available',
        last_check_result: 'ok',
        latest_version: '0.4.7',
        update_available: true,
        message: 'A newer version (0.4.7) is available.',
        advisories: [
          {
            identifier: 'CVE-2026-0003',
            severity: 'high',
            fixed_in: '0.4.8',
            summary: 'Advisory with a hostile URL.',
            url: 'javascript:alert(document.cookie)',
            affected: true,
          },
        ],
      }),
    )

    const wrapper = mountView()
    await flushPromises()

    const cell = wrapper.get('[data-testid="update-check-advisory-link"]')
    expect(cell.find('a').exists()).toBe(false)
  })

  it('sends optional artifact files under the artifacts field of the multipart import', async () => {
    resolveGet(statusPayload())
    postMock().mockResolvedValue({
      data: statusPayload({
        auto_check_enabled: true,
        state: 'up_to_date',
        last_check_result: 'ok',
        latest_version: '0.4.6',
        message: 'Running the latest known version (0.4.6).',
      }),
      error: undefined,
    })

    const wrapper = mountView()
    await flushPromises()

    await setFiles(wrapper.get('[data-testid="update-check-import-manifest-input"]'), [
      makeFile('RELEASE_MANIFEST.json', '{}'),
    ])
    await setFiles(wrapper.get('[data-testid="update-check-import-signature-input"]'), [
      makeFile('RELEASE_MANIFEST.json.sig', '{"key_id":"k","signature":"s"}'),
    ])
    await setFiles(wrapper.get('[data-testid="update-check-import-artifacts-input"]'), [
      makeFile('farna-control-0.4.7.tar.gz', 'a'),
      makeFile('postgres-16.tar.gz', 'b'),
    ])

    await wrapper.findAll('form')[1].trigger('submit')
    await flushPromises()

    const init = postMock().mock.calls[0][1] as { body: FormData }
    const body = init.body
    expect(body.getAll('artifacts')).toHaveLength(2)
    expect((body.get('manifest') as File).name).toBe('RELEASE_MANIFEST.json')
    expect((body.get('signature') as File).name).toBe('RELEASE_MANIFEST.json.sig')
  })

  it('sends the edited feed URL and interval when saving settings', async () => {
    resolveGet(statusPayload())
    putMock().mockResolvedValue({ data: statusPayload(), error: undefined })

    const wrapper = mountView()
    await flushPromises()

    await wrapper.get('[data-testid="update-check-feed-url-input"]').setValue(
      'https://updates.example.com/release.json',
    )
    await wrapper.get('[data-testid="update-check-interval-input"]').setValue('7200')

    await wrapper.findAll('form')[0].trigger('submit')
    await flushPromises()

    expect(putMock()).toHaveBeenCalledWith('/api/v1/admin/update-check/config', {
      body: {
        auto_check_enabled: false,
        feed_url: 'https://updates.example.com/release.json',
        interval_seconds: 7200,
      },
    })
  })

  it('renders a load-error region and retries the status read after a non-permission failure', async () => {
    getMock()
      .mockResolvedValueOnce({
        data: undefined,
        error: { status: 500, detail: 'upstream unavailable' },
        response: { status: 500 },
      })
      .mockResolvedValueOnce({ data: statusPayload(), error: undefined })

    const wrapper = mountView()
    await flushPromises()

    const region = wrapper.get('[data-testid="update-check-load-error-region"]')
    expect(region.text()).toContain('Could not load update check status')
    expect(region.text()).toContain('upstream unavailable')
    expect(wrapper.find('[data-testid="update-check-permission-denied"]').exists()).toBe(false)

    await wrapper.get('[data-testid="update-check-retry"]').trigger('click')
    await flushPromises()

    expect(getMock()).toHaveBeenCalledTimes(2)
    expect(wrapper.get('[data-testid="update-check-state"]').text()).toBe('Unknown')
    expect(wrapper.find('[data-testid="update-check-load-error-region"]').exists()).toBe(false)
  })

  it('renders a load-error region when the status read throws (network failure)', async () => {
    getMock().mockRejectedValue(new Error('network down'))

    const wrapper = mountView()
    await flushPromises()

    const region = wrapper.get('[data-testid="update-check-load-error-region"]')
    expect(region.text()).toContain('network down')
    expect(wrapper.find('[data-testid="update-check-state"]').exists()).toBe(false)
  })

  it('treats a non-object error as a generic load failure, not a permission refusal', async () => {
    getMock().mockResolvedValue({
      data: undefined,
      error: 'gateway exploded',
      response: { status: 500 },
    })

    const wrapper = mountView()
    await flushPromises()

    const region = wrapper.get('[data-testid="update-check-load-error-region"]')
    expect(region.text()).toContain('gateway exploded')
    expect(wrapper.find('[data-testid="update-check-permission-denied"]').exists()).toBe(false)
  })

  it('renders nothing beyond the shell when the status read returns no data and no error', async () => {
    getMock().mockResolvedValue({ data: undefined, error: undefined })

    const wrapper = mountView()
    await flushPromises()

    expect(wrapper.find('[data-testid="update-check-state"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="update-check-load-error-region"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="update-check-permission-denied"]').exists()).toBe(false)
  })

  it('surfaces a failed settings save (non-permission) in the assertive live region', async () => {
    resolveGet(statusPayload())
    putMock().mockResolvedValue({
      data: undefined,
      error: { status: 400, detail: 'interval too small' },
      response: { status: 400 },
    })

    const wrapper = mountView()
    await flushPromises()

    await wrapper.findAll('form')[0].trigger('submit')
    await flushPromises()

    const errorRegion = wrapper.get('[data-testid="update-check-error-live"]')
    expect(errorRegion.text()).toContain('Action failed:')
    expect(errorRegion.text()).toContain('interval too small')
    expect(wrapper.find('[data-testid="update-check-action-permission-denied"]').exists()).toBe(false)
  })

  it('surfaces a thrown settings-save error in the assertive live region', async () => {
    resolveGet(statusPayload())
    putMock().mockRejectedValue(new Error('offline'))

    const wrapper = mountView()
    await flushPromises()

    await wrapper.findAll('form')[0].trigger('submit')
    await flushPromises()

    expect(wrapper.get('[data-testid="update-check-error-live"]').text()).toContain('offline')
  })

  it('leaves the status unchanged when a settings save returns no data and no error', async () => {
    resolveGet(statusPayload())
    putMock().mockResolvedValue({ data: undefined, error: undefined })

    const wrapper = mountView()
    await flushPromises()

    await wrapper.findAll('form')[0].trigger('submit')
    await flushPromises()

    expect(wrapper.get('[data-testid="update-check-status-live"]').text()).toBe('')
    expect(wrapper.get('[data-testid="update-check-state"]').text()).toBe('Unknown')
  })

  it('ignores a second settings save while one is already in flight', async () => {
    resolveGet(statusPayload())
    putMock().mockResolvedValue({ data: statusPayload(), error: undefined })

    const wrapper = mountView()
    await flushPromises()

    const form = wrapper.findAll('form')[0]
    await Promise.all([form.trigger('submit'), form.trigger('submit')])
    await flushPromises()

    expect(putMock()).toHaveBeenCalledTimes(1)
  })

  it('surfaces a failed run-check (non-permission) in the assertive live region', async () => {
    resolveGet(statusPayload())
    postMock().mockResolvedValue({
      data: undefined,
      error: { status: 500, detail: 'feed unreachable' },
      response: { status: 500 },
    })

    const wrapper = mountView()
    await flushPromises()

    await wrapper.get('[data-testid="update-check-run"]').trigger('click')
    await flushPromises()

    const errorRegion = wrapper.get('[data-testid="update-check-error-live"]')
    expect(errorRegion.text()).toContain('Action failed:')
    expect(errorRegion.text()).toContain('feed unreachable')
    expect(wrapper.find('[data-testid="update-check-action-permission-denied"]').exists()).toBe(false)
  })

  it('renders the permission state when a run-check action is refused 403', async () => {
    resolveGet(statusPayload())
    postMock().mockResolvedValue({
      data: undefined,
      error: { status: 403, detail: 'forbidden' },
      response: { status: 403 },
    })

    const wrapper = mountView()
    await flushPromises()

    await wrapper.get('[data-testid="update-check-run"]').trigger('click')
    await flushPromises()

    expect(wrapper.find('[data-testid="update-check-action-permission-denied"]').exists()).toBe(true)
    expect(wrapper.get('[data-testid="update-check-error-live"]').text()).toContain(
      'You do not have permission',
    )
  })

  it('surfaces a thrown run-check error in the assertive live region', async () => {
    resolveGet(statusPayload())
    postMock().mockRejectedValue(new Error('socket closed'))

    const wrapper = mountView()
    await flushPromises()

    await wrapper.get('[data-testid="update-check-run"]').trigger('click')
    await flushPromises()

    expect(wrapper.get('[data-testid="update-check-error-live"]').text()).toContain('socket closed')
  })

  it('leaves the status unchanged when a run-check returns no data and no error', async () => {
    resolveGet(statusPayload())
    postMock().mockResolvedValue({ data: undefined, error: undefined })

    const wrapper = mountView()
    await flushPromises()

    await wrapper.get('[data-testid="update-check-run"]').trigger('click')
    await flushPromises()

    expect(wrapper.get('[data-testid="update-check-status-live"]').text()).toBe('')
    expect(wrapper.get('[data-testid="update-check-state"]').text()).toBe('Unknown')
  })

  it('ignores a second run-check while one is already in flight', async () => {
    resolveGet(statusPayload())
    postMock().mockResolvedValue({ data: statusPayload(), error: undefined })

    const wrapper = mountView()
    await flushPromises()

    const runButton = wrapper.get('[data-testid="update-check-run"]')
    await Promise.all([runButton.trigger('click'), runButton.trigger('click')])
    await flushPromises()

    expect(postMock()).toHaveBeenCalledTimes(1)
  })

  it('falls back to the server message when a failed check carries no error detail', async () => {
    resolveGet(statusPayload())
    postMock().mockResolvedValue({
      data: statusPayload({
        auto_check_enabled: true,
        state: 'unknown',
        last_check_result: 'failed',
        last_check_error: null,
        message: 'feed timed out',
      }),
      error: undefined,
    })

    const wrapper = mountView()
    await flushPromises()

    await wrapper.get('[data-testid="update-check-run"]').trigger('click')
    await flushPromises()

    expect(wrapper.get('[data-testid="update-check-error-live"]').text()).toContain('feed timed out')
  })

  it('renders the permission state when an import is refused 403', async () => {
    resolveGet(statusPayload())
    postMock().mockResolvedValue({
      data: undefined,
      error: { status: 403, detail: 'forbidden' },
      response: { status: 403 },
    })

    const wrapper = mountView()
    await flushPromises()

    await setFiles(wrapper.get('[data-testid="update-check-import-manifest-input"]'), [
      makeFile('RELEASE_MANIFEST.json', '{}'),
    ])
    await setFiles(wrapper.get('[data-testid="update-check-import-signature-input"]'), [
      makeFile('RELEASE_MANIFEST.json.sig', '{"key_id":"k","signature":"s"}'),
    ])
    await wrapper.findAll('form')[1].trigger('submit')
    await flushPromises()

    expect(wrapper.find('[data-testid="update-check-action-permission-denied"]').exists()).toBe(true)
    expect(wrapper.get('[data-testid="update-check-error-live"]').text()).toContain(
      'You do not have permission',
    )
  })

  it('surfaces a thrown import error in the assertive live region', async () => {
    resolveGet(statusPayload())
    postMock().mockRejectedValue(new Error('upload aborted'))

    const wrapper = mountView()
    await flushPromises()

    await setFiles(wrapper.get('[data-testid="update-check-import-manifest-input"]'), [
      makeFile('RELEASE_MANIFEST.json', '{}'),
    ])
    await setFiles(wrapper.get('[data-testid="update-check-import-signature-input"]'), [
      makeFile('RELEASE_MANIFEST.json.sig', '{"key_id":"k","signature":"s"}'),
    ])
    await wrapper.findAll('form')[1].trigger('submit')
    await flushPromises()

    expect(wrapper.get('[data-testid="update-check-error-live"]').text()).toContain('upload aborted')
  })

  it('leaves the status unchanged when an import returns no data and no error', async () => {
    resolveGet(statusPayload())
    postMock().mockResolvedValue({ data: undefined, error: undefined })

    const wrapper = mountView()
    await flushPromises()

    await setFiles(wrapper.get('[data-testid="update-check-import-manifest-input"]'), [
      makeFile('RELEASE_MANIFEST.json', '{}'),
    ])
    await setFiles(wrapper.get('[data-testid="update-check-import-signature-input"]'), [
      makeFile('RELEASE_MANIFEST.json.sig', '{"key_id":"k","signature":"s"}'),
    ])
    await wrapper.findAll('form')[1].trigger('submit')
    await flushPromises()

    expect(wrapper.get('[data-testid="update-check-status-live"]').text()).toBe('')
    expect(wrapper.get('[data-testid="update-check-state"]').text()).toBe('Unknown')
  })

  it('ignores a second import while one is already in flight', async () => {
    resolveGet(statusPayload())
    postMock().mockResolvedValue({ data: statusPayload(), error: undefined })

    const wrapper = mountView()
    await flushPromises()

    await setFiles(wrapper.get('[data-testid="update-check-import-manifest-input"]'), [
      makeFile('RELEASE_MANIFEST.json', '{}'),
    ])
    await setFiles(wrapper.get('[data-testid="update-check-import-signature-input"]'), [
      makeFile('RELEASE_MANIFEST.json.sig', '{"key_id":"k","signature":"s"}'),
    ])

    const form = wrapper.findAll('form')[1]
    await Promise.all([form.trigger('submit'), form.trigger('submit')])
    await flushPromises()

    expect(postMock()).toHaveBeenCalledTimes(1)
  })

  it('handles file inputs with an empty or null selection without throwing', async () => {
    resolveGet(statusPayload())

    const wrapper = mountView()
    await flushPromises()

    const manifest = wrapper.get('[data-testid="update-check-import-manifest-input"]')
    Object.defineProperty(manifest.element, 'files', { value: [], configurable: true })
    await manifest.trigger('change')

    const signature = wrapper.get('[data-testid="update-check-import-signature-input"]')
    Object.defineProperty(signature.element, 'files', { value: [], configurable: true })
    await signature.trigger('change')

    const artifacts = wrapper.get('[data-testid="update-check-import-artifacts-input"]')
    Object.defineProperty(artifacts.element, 'files', { value: null, configurable: true })
    await artifacts.trigger('change')

    await wrapper.findAll('form')[1].trigger('submit')
    await flushPromises()

    expect(postMock()).not.toHaveBeenCalled()
    expect(wrapper.get('[data-testid="update-check-error-live"]').text()).toContain(
      'Select both the manifest',
    )
  })

  it('labels an unknown severity and falls back for an empty severity', async () => {
    resolveGet(
      statusPayload({
        auto_check_enabled: true,
        state: 'update_available',
        last_check_result: 'ok',
        latest_version: '0.4.7',
        update_available: true,
        message: 'A newer version (0.4.7) is available.',
        advisories: [
          {
            identifier: 'CVE-2026-0010',
            severity: 'unrated',
            fixed_in: '0.4.8',
            summary: 'Advisory with an unrecognised severity.',
            url: 'https://example.com/unrated',
            affected: true,
          },
          {
            identifier: 'CVE-2026-0011',
            severity: '',
            fixed_in: '0.4.9',
            summary: 'Advisory with a blank severity.',
            url: null,
            affected: false,
          },
        ],
      }),
    )

    const wrapper = mountView()
    await flushPromises()

    const severities = wrapper.findAll('[data-testid="update-check-advisory-severity"]')
    expect(severities).toHaveLength(2)
    expect(severities[0].text()).toBe('unrated')
    expect(severities[1].text()).toBe('Unknown')
  })

  it('renders the never-run result and empty advisories when those fields are null', async () => {
    resolveGet(
      statusPayload({
        auto_check_enabled: true,
        state: 'unknown',
        last_check_result: null,
        last_check_error: null,
        message: 'Update check has no verified latest version yet',
        advisories: null,
      }),
    )

    const wrapper = mountView()
    await flushPromises()

    expect(wrapper.get('[data-testid="update-check-last-check-result"]').text()).toBe('Never run')
    expect(wrapper.find('[data-testid="update-check-advisories-empty"]').exists()).toBe(true)
  })
})
