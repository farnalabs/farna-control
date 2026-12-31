import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { mount, flushPromises, enableAutoUnmount, type VueWrapper } from '@vue/test-utils'
import { nextTick } from 'vue'

const { mockGet, mockPut, mockPost, mockDelete } = vi.hoisted(() => ({
  mockGet: vi.fn(),
  mockPut: vi.fn(),
  mockPost: vi.fn(),
  mockDelete: vi.fn(),
}))

vi.mock('../lib/api/client', () => ({
  api: { GET: mockGet, PUT: mockPut, POST: mockPost, DELETE: mockDelete },
}))

import DirectoryCheckPanel from '../components/DirectoryCheckPanel.vue'
import AppSelect from '../components/shared/AppSelect.vue'
import FormDialog from '../components/shared/FormDialog.vue'

// Every test mounts the panel, and polling tests schedule timers; tear wrappers
// down after each test so pending requests and timers cannot bleed into a later
// spec in the same worker.
enableAutoUnmount(afterEach)

const BASE_URL = '/api/v1/admin/directory-check'
const CONNECTION_URL = `${BASE_URL}/connection`
const LINKS_URL = `${BASE_URL}/group-links`
const LATEST_URL = `${BASE_URL}/runs/latest`
const RUNS_URL = `${BASE_URL}/runs`
const TEAMS_URL = '/api/v1/teams'
const POLL_INTERVAL_MS = 3000

const TEAMS = [
  { id: 'team-1', name: 'Platform', description: null, account_id: 'acct-1', created_at: '2026-01-01T00:00:00Z' },
  { id: 'team-2', name: 'Ops', description: null, account_id: 'acct-1', created_at: '2026-01-01T00:00:00Z' },
]

const NO_CONNECTION = {
  configured: false,
  provider: null,
  domain: null,
  tenant_id: null,
  client_id: null,
  key_id: null,
  match_attribute: null,
  updated_at: null,
}

function oktaConnection(overrides: Record<string, unknown> = {}) {
  return {
    configured: true,
    provider: 'okta',
    domain: 'acme.okta.com',
    tenant_id: null,
    client_id: 'client-123',
    key_id: 'kid-9',
    match_attribute: 'id',
    updated_at: '2026-12-29T09:00:00Z',
    ...overrides,
  }
}

function entraConnection(overrides: Record<string, unknown> = {}) {
  return {
    configured: true,
    provider: 'entra',
    domain: null,
    tenant_id: '11111111-1111-1111-1111-111111111111',
    client_id: 'client-entra',
    key_id: null,
    match_attribute: 'mail_nickname',
    updated_at: '2026-12-29T09:00:00Z',
    ...overrides,
  }
}

function runningRun(overrides: Record<string, unknown> = {}) {
  return {
    id: 'run-1',
    status: 'running',
    error_code: null,
    started_at: '2026-12-29T10:00:00Z',
    finished_at: null,
    counts: {},
    findings: [],
    truncated: false,
    ...overrides,
  }
}

function failedRun(errorCode: string) {
  return runningRun({ status: 'failed', error_code: errorCode, finished_at: '2026-12-29T10:00:30Z' })
}

function finding(overrides: Record<string, unknown> = {}) {
  return {
    type: 'scim_missing_from_group',
    team_id: null,
    team_name: null,
    account_id: null,
    email: null,
    display_name: null,
    directory_user_id: null,
    ...overrides,
  }
}

function succeededRun(overrides: Record<string, unknown> = {}) {
  return {
    id: 'run-1',
    status: 'succeeded',
    error_code: null,
    started_at: '2026-12-29T10:00:00Z',
    finished_at: '2026-12-29T10:01:00Z',
    counts: {
      total: 5,
      accounts_checked: 7,
      teams_checked: 2,
      directory_users: 9,
      scim_missing_from_group: 1,
      local_missing_from_group: 0,
      group_member_not_in_team: 0,
      group_member_without_account: 1,
      disabled_in_directory: 1,
      not_found_in_directory: 1,
      unmatched_user: 1,
    },
    findings: [
      finding({ type: 'scim_missing_from_group', team_id: 'team-1', team_name: 'Platform', display_name: 'Alice', email: 'alice@example.com' }),
      finding({ type: 'group_member_without_account', team_id: 'team-9', email: 'ghost@example.com' }),
      finding({ type: 'disabled_in_directory', directory_user_id: 'dir-77' }),
      finding({ type: 'not_found_in_directory', account_id: 'acct-5' }),
      finding({ type: 'unmatched_user' }),
    ],
    truncated: false,
    ...overrides,
  }
}

function defaultResponse(path: string): unknown {
  if (path === CONNECTION_URL) return { data: NO_CONNECTION }
  if (path === LINKS_URL) return { data: { items: [] } }
  if (path === LATEST_URL) return { data: { run: null } }
  if (path === TEAMS_URL) return { data: { items: TEAMS, total: 2, page: 1, page_size: 100 } }
  throw new Error(`Unexpected GET ${path}`)
}

let routeOverrides: Record<string, () => unknown> = {}

function routeGet(path: string): Promise<unknown> {
  const custom = routeOverrides[path]
  return Promise.resolve(custom ? custom() : defaultResponse(path))
}

async function mountPanel(overrides: Record<string, () => unknown> = {}) {
  routeOverrides = overrides
  mockGet.mockImplementation((path: string) => routeGet(path))
  const wrapper = mount(DirectoryCheckPanel)
  await flushPromises()
  return wrapper
}

function selectByTestId(wrapper: VueWrapper, testId: string) {
  const target = wrapper.find(`[data-testid="${testId}"]`)
  expect(target.exists(), `${testId} must render`).toBe(true)
  const matches = wrapper.findAllComponents(AppSelect).filter((candidate) => {
    const el = candidate.element as HTMLElement
    return el === target.element || el.contains(target.element) || target.element.contains(el)
  })
  expect(matches.length, `${testId} must be one AppSelect`).toBe(1)
  return matches[0]
}

async function choose(wrapper: VueWrapper, testId: string, value: unknown) {
  selectByTestId(wrapper, testId).vm.$emit('update:modelValue', value)
  await nextTick()
}

async function submitConnectionForm(wrapper: VueWrapper) {
  await wrapper.find('[data-testid="directory-check-save"]').trigger('click')
  await flushPromises()
}

describe('DirectoryCheckPanel', () => {
  beforeEach(() => {
    mockGet.mockReset()
    mockPut.mockReset()
    mockPost.mockReset()
    mockDelete.mockReset()
    routeOverrides = {}
  })

  afterEach(() => {
    vi.useRealTimers()
  })

  it('renders nothing when the directory check is not included in the plan', async () => {
    routeOverrides = {}
    mockGet.mockResolvedValue({ error: { status: 402, detail: 'SCIM is not included in your plan' } })

    const wrapper = mount(DirectoryCheckPanel)
    await flushPromises()

    expect(wrapper.find('[data-testid="directory-check-panel"]').exists()).toBe(false)
    expect(wrapper.find('[role="alert"]').exists()).toBe(false)
  })

  it('renders nothing when the endpoint answers 403 in the response', async () => {
    mockGet.mockResolvedValue({ response: { status: 403 }, error: { detail: 'Forbidden' } })

    const wrapper = mount(DirectoryCheckPanel)
    await flushPromises()

    expect(wrapper.find('[data-testid="directory-check-panel"]').exists()).toBe(false)
  })

  it('renders nothing when a later endpoint answers 403 in the error', async () => {
    mockGet.mockImplementation((path: string) =>
      Promise.resolve(path === LINKS_URL ? { error: { status: 403 } } : defaultResponse(path)),
    )

    const wrapper = mount(DirectoryCheckPanel)
    await flushPromises()

    expect(wrapper.find('[data-testid="directory-check-panel"]').exists()).toBe(false)
  })

  it('shows the setup form when no directory connection is saved', async () => {
    const wrapper = await mountPanel()

    expect(wrapper.find('[data-testid="directory-check-panel"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="directory-check-connection-summary"]').exists()).toBe(false)
    expect(wrapper.text()).toContain('No directory connection is saved yet')
    expect(wrapper.find('[data-testid="directory-check-domain"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="directory-check-match-attribute"]').exists()).toBe(false)
    const credential = wrapper.find('[data-testid="directory-check-credential"]')
    expect(credential.attributes('type')).toBe('password')
    expect(credential.attributes('autocomplete')).toBe('off')
    expect(wrapper.text()).toContain('Write-only and stored encrypted')
    expect(wrapper.find('[data-testid="directory-check-save"]').text()).toBe('Save connection')
    expect(wrapper.find('[data-testid="directory-check-delete"]').exists()).toBe(false)
    expect(mockGet).toHaveBeenCalledWith(TEAMS_URL, { params: { query: { page: 1, page_size: 100 } } })
  })

  it('shows the configured Okta connection and never renders a credential value', async () => {
    const wrapper = await mountPanel({
      [CONNECTION_URL]: () => ({ data: oktaConnection() }),
    })

    const summary = wrapper.find('[data-testid="directory-check-connection-summary"]')
    expect(summary.exists()).toBe(true)
    expect(summary.text()).toContain('Okta')
    expect(summary.text()).toContain('acme.okta.com')
    expect(summary.text()).toContain('client-123')
    expect(summary.text()).toContain('kid-9')
    expect(summary.text()).toContain('Directory user id')
    expect(wrapper.find('[data-testid="directory-check-save"]').text()).toBe('Update connection')
    expect(wrapper.find('[data-testid="directory-check-delete"]').exists()).toBe(true)
    const credential = wrapper.find('[data-testid="directory-check-credential"]')
    expect(credential.attributes('type')).toBe('password')
    expect((credential.element as HTMLInputElement).value).toBe('')
    expect(credential.attributes('placeholder')).toBe('Leave empty to keep the stored credential')
  })

  it('shows the configured Entra connection with its tenant and match attribute', async () => {
    const wrapper = await mountPanel({
      [CONNECTION_URL]: () => ({ data: entraConnection() }),
    })

    const summary = wrapper.find('[data-testid="directory-check-connection-summary"]')
    expect(summary.text()).toContain('Microsoft Entra')
    expect(summary.text()).toContain('11111111-1111-1111-1111-111111111111')
    expect(summary.text()).toContain('client-entra')
    expect(summary.text()).toContain('mailNickname')
    expect(summary.text()).not.toContain('acme.okta.com')
    expect(wrapper.find('[data-testid="directory-check-match-attribute"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="directory-check-domain"]').exists()).toBe(false)
  })

  it('saves an Okta connection with the entered credential and clears it from the form', async () => {
    mockPut.mockResolvedValue({ data: oktaConnection() })
    const wrapper = await mountPanel()

    await wrapper.find('[data-testid="directory-check-domain"]').setValue(' acme.okta.com ')
    await wrapper.find('[data-testid="directory-check-client-id"]').setValue(' client-123 ')
    await wrapper.find('[data-testid="directory-check-key-id"]').setValue(' kid-9 ')
    await wrapper.find('[data-testid="directory-check-credential"]').setValue('pem-secret')
    await submitConnectionForm(wrapper)

    expect(mockPut).toHaveBeenCalledWith(CONNECTION_URL, {
      body: {
        provider: 'okta',
        domain: 'acme.okta.com',
        client_id: 'client-123',
        key_id: 'kid-9',
        match_attribute: 'id',
        credential: 'pem-secret',
      },
    })
    expect(wrapper.find('[data-testid="directory-check-connection-summary"]').exists()).toBe(true)
    expect((wrapper.find('[data-testid="directory-check-credential"]').element as HTMLInputElement).value).toBe('')
    expect(wrapper.text()).not.toContain('pem-secret')
    expect(wrapper.text()).toContain('Directory connection saved.')
  })

  it('saves an Entra connection with a client secret and the chosen match attribute', async () => {
    mockPut.mockResolvedValue({ data: entraConnection() })
    const wrapper = await mountPanel()

    await choose(wrapper, 'directory-check-provider', 'entra')
    expect(wrapper.find('[data-testid="directory-check-tenant-id"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="directory-check-domain"]').exists()).toBe(false)
    await wrapper.find('[data-testid="directory-check-tenant-id"]').setValue('11111111-1111-1111-1111-111111111111')
    await wrapper.find('[data-testid="directory-check-client-id"]').setValue('client-entra')
    await choose(wrapper, 'directory-check-match-attribute', 'mail_nickname')
    await wrapper.find('[data-testid="directory-check-credential"]').setValue('s3cret')
    await submitConnectionForm(wrapper)

    expect(mockPut).toHaveBeenCalledWith(CONNECTION_URL, {
      body: {
        provider: 'entra',
        tenant_id: '11111111-1111-1111-1111-111111111111',
        client_id: 'client-entra',
        match_attribute: 'mail_nickname',
        credential: 's3cret',
      },
    })
    expect(wrapper.find('[data-testid="directory-check-connection-summary"]').text()).toContain('Microsoft Entra')
  })

  it('lets an update keep the stored credential and resets an unselected provider', async () => {
    mockPut.mockResolvedValue({ data: entraConnection() })
    const wrapper = await mountPanel({
      [CONNECTION_URL]: () => ({ data: entraConnection() }),
    })

    // Selecting an unknown provider falls back to Okta, then back to Entra.
    await choose(wrapper, 'directory-check-provider', 'something-else')
    expect(wrapper.find('[data-testid="directory-check-domain"]').exists()).toBe(true)
    await choose(wrapper, 'directory-check-provider', 'entra')
    await choose(wrapper, 'directory-check-match-attribute', 'bogus')
    expect(wrapper.find('[data-testid="directory-check-credential"]').attributes('placeholder')).toBe('Leave empty to keep the stored credential')
    await submitConnectionForm(wrapper)

    expect(mockPut).toHaveBeenCalledWith(CONNECTION_URL, {
      body: {
        provider: 'entra',
        tenant_id: '11111111-1111-1111-1111-111111111111',
        client_id: 'client-entra',
        match_attribute: 'id',
      },
    })
  })

  it('clears the displayed group links when the saved provider changes', async () => {
    mockPut.mockResolvedValue({ data: entraConnection() })
    const wrapper = await mountPanel({
      [CONNECTION_URL]: () => ({ data: oktaConnection() }),
      [LINKS_URL]: () => ({ data: { items: [{ team_id: 'team-1', group_id: 'group-1' }] } }),
    })

    expect(wrapper.findAll('[data-testid="directory-check-link-row"]')).toHaveLength(1)

    await choose(wrapper, 'directory-check-provider', 'entra')
    await wrapper.find('[data-testid="directory-check-tenant-id"]').setValue('11111111-1111-1111-1111-111111111111')
    await wrapper.find('[data-testid="directory-check-client-id"]').setValue('client-entra')
    await wrapper.find('[data-testid="directory-check-credential"]').setValue('s3cret')
    await submitConnectionForm(wrapper)

    expect(mockPut).toHaveBeenCalledWith(CONNECTION_URL, {
      body: {
        provider: 'entra',
        tenant_id: '11111111-1111-1111-1111-111111111111',
        client_id: 'client-entra',
        match_attribute: 'id',
        credential: 's3cret',
      },
    })
    expect(wrapper.find('[data-testid="directory-check-link-row"]').exists()).toBe(false)
    expect(wrapper.text()).toContain('No team is linked to a directory group yet.')
  })

  it('keeps the displayed group links when the saved provider is unchanged', async () => {
    mockPut.mockResolvedValue({ data: oktaConnection() })
    const wrapper = await mountPanel({
      [CONNECTION_URL]: () => ({ data: oktaConnection() }),
      [LINKS_URL]: () => ({ data: { items: [{ team_id: 'team-1', group_id: 'group-1' }] } }),
    })

    await submitConnectionForm(wrapper)

    expect(mockPut).toHaveBeenCalledWith(CONNECTION_URL, {
      body: {
        provider: 'okta',
        domain: 'acme.okta.com',
        client_id: 'client-123',
        key_id: 'kid-9',
        match_attribute: 'id',
      },
    })
    expect(wrapper.findAll('[data-testid="directory-check-link-row"]')).toHaveLength(1)
  })

  it('rejects an incomplete connection form before calling the API', async () => {
    const wrapper = await mountPanel()

    await submitConnectionForm(wrapper)
    expect(wrapper.find('[data-testid="directory-check-connection-error"]').text()).toContain('Enter the client id.')

    await wrapper.find('[data-testid="directory-check-client-id"]').setValue('client-123')
    await submitConnectionForm(wrapper)
    expect(wrapper.find('[data-testid="directory-check-connection-error"]').text()).toContain('Enter the Okta host name.')

    await choose(wrapper, 'directory-check-provider', 'entra')
    await submitConnectionForm(wrapper)
    expect(wrapper.find('[data-testid="directory-check-connection-error"]').text()).toContain('Enter the Entra tenant id.')

    await wrapper.find('[data-testid="directory-check-tenant-id"]').setValue('11111111-1111-1111-1111-111111111111')
    await submitConnectionForm(wrapper)
    expect(wrapper.find('[data-testid="directory-check-connection-error"]').text()).toContain('Enter the directory credential the first time you save.')
    expect(mockPut).not.toHaveBeenCalled()
  })

  it('shows the server message when a connection save is rejected', async () => {
    mockPut.mockResolvedValue({ error: { detail: 'Enter the credential again when the provider, address or client id changes.' } })
    const wrapper = await mountPanel({ [CONNECTION_URL]: () => ({ data: oktaConnection() }) })

    await submitConnectionForm(wrapper)

    expect(wrapper.find('[data-testid="directory-check-connection-error"]').text()).toContain('Enter the credential again')
  })

  it('shows a failure when a connection save returns no connection', async () => {
    mockPut.mockResolvedValue({ data: undefined })
    const wrapper = await mountPanel()

    await wrapper.find('[data-testid="directory-check-domain"]').setValue('acme.okta.com')
    await wrapper.find('[data-testid="directory-check-client-id"]').setValue('client-123')
    await wrapper.find('[data-testid="directory-check-credential"]').setValue('pem-secret')
    await submitConnectionForm(wrapper)

    expect(wrapper.find('[data-testid="directory-check-connection-error"]').text()).toContain('Could not save the directory connection.')
  })

  it('shows a failure when the connection save request itself fails', async () => {
    mockPut.mockRejectedValue(new Error('Network down'))
    const wrapper = await mountPanel()

    await wrapper.find('[data-testid="directory-check-domain"]').setValue('acme.okta.com')
    await wrapper.find('[data-testid="directory-check-client-id"]').setValue('client-123')
    await wrapper.find('[data-testid="directory-check-credential"]').setValue('pem-secret')
    await submitConnectionForm(wrapper)

    expect(wrapper.find('[data-testid="directory-check-connection-error"]').text()).toContain('Network down')
  })

  it('deletes the connection and its links after confirmation', async () => {
    mockDelete.mockResolvedValue({})
    const wrapper = await mountPanel({
      [CONNECTION_URL]: () => ({ data: oktaConnection() }),
      [LINKS_URL]: () => ({ data: { items: [{ team_id: 'team-1', group_id: 'group-1' }] } }),
    })

    await wrapper.find('[data-testid="directory-check-delete"]').trigger('click')
    const dialog = wrapper.findComponent(FormDialog)
    expect(dialog.props('open')).toBe(true)
    expect(dialog.props('title')).toBe('Delete the directory connection?')
    expect(dialog.props('confirmTestId')).toBe('directory-check-delete-confirm')
    expect(dialog.props('cancelTestId')).toBe('directory-check-delete-cancel')
    expect(mockDelete).not.toHaveBeenCalled()

    dialog.vm.$emit('update:open', false)
    await flushPromises()
    expect(wrapper.findComponent(FormDialog).props('open')).toBe(false)
    expect(mockDelete).not.toHaveBeenCalled()

    await wrapper.find('[data-testid="directory-check-delete"]').trigger('click')
    wrapper.findComponent(FormDialog).vm.$emit('confirm')
    await flushPromises()

    expect(mockDelete).toHaveBeenCalledWith(CONNECTION_URL)
    expect(wrapper.find('[data-testid="directory-check-connection-summary"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="directory-check-link-row"]').exists()).toBe(false)
    expect(wrapper.text()).toContain('Directory connection deleted.')
  })

  it('shows why a connection delete failed', async () => {
    mockDelete.mockResolvedValue({ error: { detail: 'No directory connection is configured' } })
    const wrapper = await mountPanel({ [CONNECTION_URL]: () => ({ data: oktaConnection() }) })

    await wrapper.find('[data-testid="directory-check-delete"]').trigger('click')
    wrapper.findComponent(FormDialog).vm.$emit('confirm')
    await flushPromises()

    expect(wrapper.find('[data-testid="directory-check-connection-error"]').text()).toContain('No directory connection is configured')
  })

  it('shows why a connection delete request failed', async () => {
    mockDelete.mockRejectedValue(new Error('Network down'))
    const wrapper = await mountPanel({ [CONNECTION_URL]: () => ({ data: oktaConnection() }) })

    await wrapper.find('[data-testid="directory-check-delete"]').trigger('click')
    wrapper.findComponent(FormDialog).vm.$emit('confirm')
    await flushPromises()

    expect(wrapper.find('[data-testid="directory-check-connection-error"]').text()).toContain('Network down')
  })

  it('adds a team-to-group link and saves the replaced links', async () => {
    mockPut.mockResolvedValue({ data: { items: [{ team_id: 'team-1', group_id: 'group-123' }] } })
    const wrapper = await mountPanel()

    expect(wrapper.find('[data-testid="directory-check-link-row"]').exists()).toBe(false)
    expect(wrapper.text()).toContain('No team is linked to a directory group yet.')
    expect(selectByTestId(wrapper, 'directory-check-link-team').props('options')).toEqual([
      { value: 'team-1', label: 'Platform' },
      { value: 'team-2', label: 'Ops' },
    ])

    await choose(wrapper, 'directory-check-link-team', 'team-1')
    await wrapper.find('[data-testid="directory-check-link-group-id"]').setValue('group-123')
    await wrapper.find('[data-testid="directory-check-link-add"]').trigger('click')

    const row = wrapper.find('[data-testid="directory-check-link-row"]')
    expect(row.text()).toContain('Platform')
    expect(row.text()).toContain('group-123')
    expect(row.find('[data-testid="directory-check-link-remove"]').attributes('aria-label')).toBe(
      'Remove the link from Platform to group group-123',
    )
    expect((wrapper.find('[data-testid="directory-check-link-group-id"]').element as HTMLInputElement).value).toBe('')

    await wrapper.find('[data-testid="directory-check-links-save"]').trigger('click')
    await flushPromises()

    expect(mockPut).toHaveBeenCalledWith(LINKS_URL, {
      body: { items: [{ team_id: 'team-1', group_id: 'group-123' }] },
    })
    expect(wrapper.text()).toContain('Group links saved.')
  })

  it('removes a chosen link and falls back to the team id when the team is unknown', async () => {
    const wrapper = await mountPanel({
      [LINKS_URL]: () => ({
        data: {
          items: [
            { team_id: 'team-1', group_id: 'group-1' },
            { team_id: 'team-unknown', group_id: 'group-2' },
          ],
        },
      }),
    })

    const rows = wrapper.findAll('[data-testid="directory-check-link-row"]')
    expect(rows).toHaveLength(2)
    expect(rows[0].text()).toContain('Platform')
    expect(rows[1].text()).toContain('team-unknown')

    await rows[0].find('[data-testid="directory-check-link-remove"]').trigger('click')

    const remaining = wrapper.findAll('[data-testid="directory-check-link-row"]')
    expect(remaining).toHaveLength(1)
    expect(remaining[0].text()).toContain('team-unknown')
  })

  it('validates group ids, duplicates and the link limit before adding', async () => {
    const manyLinks = Array.from({ length: 200 }, (_, index) => ({
      team_id: 'team-1',
      group_id: `group-${index}`,
    }))
    const wrapper = await mountPanel({
      [LINKS_URL]: () => ({ data: { items: manyLinks } }),
    })

    await choose(wrapper, 'directory-check-link-team', 'team-1')
    await wrapper.find('[data-testid="directory-check-link-group-id"]').setValue('has spaces')
    await wrapper.find('[data-testid="directory-check-link-add"]').trigger('click')
    expect(wrapper.find('[data-testid="directory-check-links-error"]').text()).toContain('1 to 100 letters, digits or hyphens')

    await wrapper.find('[data-testid="directory-check-link-group-id"]').setValue('group-0')
    await wrapper.find('[data-testid="directory-check-link-add"]').trigger('click')
    expect(wrapper.find('[data-testid="directory-check-links-error"]').text()).toContain('At most 200 links can be saved')

    const fewerLinks = await mountPanel({
      [LINKS_URL]: () => ({ data: { items: [{ team_id: 'team-1', group_id: 'group-0' }] } }),
    })
    await choose(fewerLinks, 'directory-check-link-team', 'team-1')
    await fewerLinks.find('[data-testid="directory-check-link-group-id"]').setValue('group-0')
    await fewerLinks.find('[data-testid="directory-check-link-add"]').trigger('click')
    expect(fewerLinks.find('[data-testid="directory-check-links-error"]').text()).toContain('already linked to that group')
  })

  it('requires a team and accepts a typed team id when the team list is unavailable', async () => {
    const wrapper = await mountPanel({
      [TEAMS_URL]: () => ({ error: { detail: 'Forbidden' } }),
    })

    expect(wrapper.find('[data-testid="directory-check-link-team"]').exists()).toBe(false)
    await wrapper.find('[data-testid="directory-check-link-add"]').trigger('click')
    expect(wrapper.find('[data-testid="directory-check-links-error"]').text()).toContain('Choose or enter a team.')

    await wrapper.find('[data-testid="directory-check-link-team-id"]').setValue('team-7')
    await wrapper.find('[data-testid="directory-check-link-group-id"]').setValue('group-7')
    await wrapper.find('[data-testid="directory-check-link-add"]').trigger('click')

    const row = wrapper.find('[data-testid="directory-check-link-row"]')
    expect(row.text()).toContain('team-7')
    expect(row.text()).toContain('group-7')
  })

  it('loads every team page so teams beyond the first 100 can be selected', async () => {
    const firstPage = Array.from({ length: 100 }, (_, index) => ({
      id: `team-${index + 1}`,
      name: `Team ${index + 1}`,
      description: null,
      account_id: 'acct-1',
      created_at: '2026-01-01T00:00:00Z',
    }))
    const secondPage = [
      { id: 'team-101', name: 'Team 101', description: null, account_id: 'acct-1', created_at: '2026-01-01T00:00:00Z' },
    ]
    mockGet.mockImplementation((path: string, options?: { params?: { query?: { page?: number } } }) => {
      if (path === TEAMS_URL) {
        const page = options?.params?.query?.page ?? 1
        return Promise.resolve({
          data: { items: page === 1 ? firstPage : secondPage, total: 101, page, page_size: 100 },
        })
      }
      return Promise.resolve(defaultResponse(path))
    })

    const wrapper = mount(DirectoryCheckPanel)
    await flushPromises()

    const options = selectByTestId(wrapper, 'directory-check-link-team').props('options') as Array<{ value: string; label: string }>
    expect(options).toHaveLength(101)
    expect(options[100]).toEqual({ value: 'team-101', label: 'Team 101' })
    expect(wrapper.find('[data-testid="directory-check-link-team-id"]').exists()).toBe(false)
    expect(mockGet).toHaveBeenCalledWith(TEAMS_URL, { params: { query: { page: 1, page_size: 100 } } })
    expect(mockGet).toHaveBeenCalledWith(TEAMS_URL, { params: { query: { page: 2, page_size: 100 } } })
  })

  it('offers the manual team id entry when a later team page cannot be loaded', async () => {
    const firstPage = Array.from({ length: 100 }, (_, index) => ({
      id: `team-${index + 1}`,
      name: `Team ${index + 1}`,
      description: null,
      account_id: 'acct-1',
      created_at: '2026-01-01T00:00:00Z',
    }))
    mockGet.mockImplementation((path: string, options?: { params?: { query?: { page?: number } } }) => {
      if (path === TEAMS_URL) {
        const page = options?.params?.query?.page ?? 1
        if (page === 1) {
          return Promise.resolve({ data: { items: firstPage, total: 150, page: 1, page_size: 100 } })
        }
        return Promise.resolve({ error: { detail: 'Forbidden' } })
      }
      return Promise.resolve(defaultResponse(path))
    })

    const wrapper = mount(DirectoryCheckPanel)
    await flushPromises()

    const options = selectByTestId(wrapper, 'directory-check-link-team').props('options') as Array<{ value: string; label: string }>
    expect(options).toHaveLength(100)
    expect(options[0]).toEqual({ value: 'team-1', label: 'Team 1' })
    expect(wrapper.find('[data-testid="directory-check-link-team-id"]').exists()).toBe(true)

    await wrapper.find('[data-testid="directory-check-link-team-id"]').setValue('team-150')
    await wrapper.find('[data-testid="directory-check-link-group-id"]').setValue('group-150')
    await wrapper.find('[data-testid="directory-check-link-add"]').trigger('click')
    expect(wrapper.find('[data-testid="directory-check-link-row"]').text()).toContain('team-150')
  })

  it('offers the manual team id entry when the team list returns an empty page', async () => {
    const wrapper = await mountPanel({
      [TEAMS_URL]: () => ({ data: { items: [], total: 5, page: 1, page_size: 100 } }),
    })

    expect(wrapper.find('[data-testid="directory-check-link-team"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="directory-check-link-team-id"]').exists()).toBe(true)
  })

  it('stops after the team page cap and offers manual entry for the rest', async () => {
    let calls = 0
    mockGet.mockImplementation((path: string) => {
      if (path === TEAMS_URL) {
        calls += 1
        const items = Array.from({ length: 100 }, (_, index) => ({
          id: `team-${calls}-${index}`,
          name: `Team ${calls}-${index}`,
          description: null,
          account_id: 'acct-1',
          created_at: '2026-01-01T00:00:00Z',
        }))
        return Promise.resolve({ data: { items, total: 5000, page: calls, page_size: 100 } })
      }
      return Promise.resolve(defaultResponse(path))
    })

    const wrapper = mount(DirectoryCheckPanel)
    await flushPromises()

    expect(calls).toBe(20)
    expect(selectByTestId(wrapper, 'directory-check-link-team').props('options')).toHaveLength(2000)
    expect(wrapper.find('[data-testid="directory-check-link-team-id"]').exists()).toBe(true)
  })

  it('offers the manual team id entry when the team request rejects or returns short pages', async () => {
    mockGet.mockImplementation((path: string) => {
      if (path === TEAMS_URL) return Promise.reject(new Error('Network down'))
      return Promise.resolve(defaultResponse(path))
    })
    const rejected = mount(DirectoryCheckPanel)
    await flushPromises()
    expect(rejected.find('[data-testid="directory-check-link-team-id"]').exists()).toBe(true)

    mockGet.mockImplementation((path: string) => {
      if (path === TEAMS_URL) {
        return Promise.resolve({ data: { items: TEAMS, total: 10, page: 1, page_size: 100 } })
      }
      return Promise.resolve(defaultResponse(path))
    })
    const shortPage = mount(DirectoryCheckPanel)
    await flushPromises()
    expect(shortPage.find('[data-testid="directory-check-link-team"]').exists()).toBe(true)
    expect(shortPage.find('[data-testid="directory-check-link-team-id"]').exists()).toBe(true)

    mockGet.mockImplementation((path: string) => {
      if (path === TEAMS_URL) return Promise.resolve({ data: undefined })
      return Promise.resolve(defaultResponse(path))
    })
    const emptyData = mount(DirectoryCheckPanel)
    await flushPromises()
    expect(emptyData.find('[data-testid="directory-check-link-team-id"]').exists()).toBe(true)
  })

  it('clears the chosen team when the team select reports a non-string value', async () => {
    const wrapper = await mountPanel()

    await choose(wrapper, 'directory-check-link-team', null)
    await wrapper.find('[data-testid="directory-check-link-group-id"]').setValue('group-1')
    await wrapper.find('[data-testid="directory-check-link-add"]').trigger('click')

    expect(wrapper.find('[data-testid="directory-check-links-error"]').text()).toContain('Choose or enter a team.')
  })

  it('shows the reasons a links save can fail', async () => {
    const wrapper = await mountPanel({
      [LINKS_URL]: () => ({ data: { items: [{ team_id: 'team-1', group_id: 'group-1' }] } }),
    })

    mockPut.mockResolvedValueOnce({ error: { detail: 'A linked team does not exist.' } })
    await wrapper.find('[data-testid="directory-check-links-save"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="directory-check-links-error"]').text()).toContain('A linked team does not exist.')

    mockPut.mockResolvedValueOnce({ data: undefined })
    await wrapper.find('[data-testid="directory-check-links-save"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="directory-check-links-error"]').text()).toContain('Could not save the group links.')

    mockPut.mockRejectedValueOnce(new Error('Network down'))
    await wrapper.find('[data-testid="directory-check-links-save"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="directory-check-links-error"]').text()).toContain('Network down')
  })

  it('starts a check and polls until it succeeds with findings', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    let latestCalls = 0
    mockGet.mockImplementation((path: string) => {
      if (path === LATEST_URL) {
        latestCalls += 1
        return Promise.resolve({ data: { run: latestCalls === 1 ? null : succeededRun() } })
      }
      return Promise.resolve(defaultResponse(path))
    })
    mockPost.mockResolvedValue({ data: runningRun() })
    const wrapper = mount(DirectoryCheckPanel)
    await flushPromises()

    await wrapper.find('[data-testid="directory-check-run-start"]').trigger('click')
    await flushPromises()

    expect(mockPost).toHaveBeenCalledWith(RUNS_URL)
    expect(wrapper.find('[data-testid="directory-check-run-status"]').text()).toBe('Running')

    await vi.advanceTimersByTimeAsync(POLL_INTERVAL_MS)
    await flushPromises()

    expect(wrapper.find('[data-testid="directory-check-run-status"]').text()).toBe('Succeeded')
    expect(wrapper.find('[data-testid="directory-check-run-counts"]').text()).toContain(
      'Checked 7 accounts, 2 linked teams and 9 directory users. 5 finding(s).',
    )
    const rows = wrapper.findAll('[data-testid="directory-check-finding"]')
    expect(rows.map(row => row.findAll('td').map(cell => cell.text()))).toEqual([
      ['In the team but not in its directory group (SCIM account)', 'Platform', 'Alice · alice@example.com'],
      ['In the directory group but has no account here', 'team-9', 'ghost@example.com'],
      ['Account is disabled in the directory', '—', 'dir-77'],
      ['SCIM account not found in the directory', '—', 'acct-5'],
      ['User could not be matched to a directory user', '—', '—'],
    ])
    expect(wrapper.find('[data-testid="directory-check-run-truncated"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="directory-check-no-findings"]').exists()).toBe(false)
    expect(latestCalls).toBe(2)
  })

  it('keeps polling while the latest run is still running and shows the truncation notice', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    let latestCalls = 0
    mockGet.mockImplementation((path: string) => {
      if (path === LATEST_URL) {
        latestCalls += 1
        if (latestCalls === 1) return Promise.resolve({ data: { run: null } })
        if (latestCalls === 2) return Promise.resolve({ data: { run: null } })
        return Promise.resolve({ data: { run: succeededRun({ findings: [], truncated: true }) } })
      }
      return Promise.resolve(defaultResponse(path))
    })
    mockPost.mockResolvedValue({ data: runningRun() })
    const wrapper = mount(DirectoryCheckPanel)
    await flushPromises()

    await wrapper.find('[data-testid="directory-check-run-start"]').trigger('click')
    await flushPromises()

    await vi.advanceTimersByTimeAsync(POLL_INTERVAL_MS)
    await flushPromises()
    expect(wrapper.find('[data-testid="directory-check-run-status"]').text()).toBe('Running')

    await vi.advanceTimersByTimeAsync(POLL_INTERVAL_MS)
    await flushPromises()

    expect(wrapper.find('[data-testid="directory-check-run-status"]').text()).toBe('Succeeded')
    expect(wrapper.find('[data-testid="directory-check-run-truncated"]').text()).toContain('Only the first 500 findings are listed')
    expect(wrapper.find('[data-testid="directory-check-no-findings"]').text()).toContain('No differences found')
    expect(wrapper.find('[data-testid="directory-check-finding"]').exists()).toBe(false)
  })

  it('shows the translated reason a check failed and falls back for an unknown code', async () => {
    mockPost
      .mockResolvedValueOnce({ data: failedRun('auth_failed') })
      .mockResolvedValueOnce({ data: failedRun('redirect') })
      .mockResolvedValueOnce({ data: failedRun('mystery_code') })
    const wrapper = await mountPanel()

    await wrapper.find('[data-testid="directory-check-run-start"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="directory-check-run-status"]').text()).toBe('Failed')
    expect(wrapper.find('[data-testid="directory-check-run-error-code"]').text()).toBe('The directory refused the credential.')

    await wrapper.find('[data-testid="directory-check-run-start"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="directory-check-run-error-code"]').text()).toBe('The directory answered with a redirect, which is not allowed.')

    await wrapper.find('[data-testid="directory-check-run-start"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="directory-check-run-error-code"]').text()).toBe('The check failed (mystery_code).')
    expect(wrapper.find('[data-testid="directory-check-run-counts"]').exists()).toBe(false)
  })

  it('shows why a run could not start', async () => {
    mockPost
      .mockResolvedValueOnce({ error: { detail: 'A check is already running.' } })
      .mockResolvedValueOnce({ data: undefined })
      .mockRejectedValueOnce(new Error('Network down'))
    const wrapper = await mountPanel()

    await wrapper.find('[data-testid="directory-check-run-start"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="directory-check-run-error"]').text()).toContain('A check is already running.')

    await wrapper.find('[data-testid="directory-check-run-start"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="directory-check-run-error"]').text()).toContain('Could not start the check.')

    await wrapper.find('[data-testid="directory-check-run-start"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="directory-check-run-error"]').text()).toContain('Network down')
  })

  it('stops polling after the attempt limit and says the check is still running', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    let latestCalls = 0
    mockGet.mockImplementation((path: string) => {
      if (path === LATEST_URL) {
        latestCalls += 1
        return Promise.resolve({ data: { run: runningRun() } })
      }
      return Promise.resolve(defaultResponse(path))
    })
    mockPost.mockResolvedValue({ data: runningRun() })
    const wrapper = mount(DirectoryCheckPanel)
    await flushPromises()
    const loadCalls = latestCalls
    expect(loadCalls).toBe(1)

    await wrapper.find('[data-testid="directory-check-run-start"]').trigger('click')
    await flushPromises()

    for (let attempt = 0; attempt < 40; attempt++) {
      await vi.advanceTimersByTimeAsync(POLL_INTERVAL_MS)
      await flushPromises()
    }

    expect(latestCalls).toBe(loadCalls + 40)
    expect(wrapper.find('[data-testid="directory-check-run-slow"]').text()).toContain('The check is still running')

    await vi.advanceTimersByTimeAsync(POLL_INTERVAL_MS * 5)
    await flushPromises()
    expect(latestCalls).toBe(loadCalls + 40)
  })

  it('shows why a polling request failed and stops', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    let latestCalls = 0
    mockGet.mockImplementation((path: string) => {
      if (path === LATEST_URL) {
        latestCalls += 1
        if (latestCalls === 1) return Promise.resolve({ data: { run: null } })
        return Promise.reject(new Error('Network down'))
      }
      return Promise.resolve(defaultResponse(path))
    })
    mockPost.mockResolvedValue({ data: runningRun() })
    const wrapper = mount(DirectoryCheckPanel)
    await flushPromises()

    await wrapper.find('[data-testid="directory-check-run-start"]').trigger('click')
    await flushPromises()

    await vi.advanceTimersByTimeAsync(POLL_INTERVAL_MS)
    await flushPromises()

    expect(wrapper.find('[data-testid="directory-check-run-error"]').text()).toContain('Network down')
    await vi.advanceTimersByTimeAsync(POLL_INTERVAL_MS * 2)
    await flushPromises()
    expect(latestCalls).toBe(2)
  })

  it('shows the reason the latest run could not be read while polling', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    let latestCalls = 0
    mockGet.mockImplementation((path: string) => {
      if (path === LATEST_URL) {
        latestCalls += 1
        if (latestCalls === 1) return Promise.resolve({ data: { run: null } })
        return Promise.resolve({ error: { detail: 'Run service unavailable' } })
      }
      return Promise.resolve(defaultResponse(path))
    })
    mockPost.mockResolvedValue({ data: runningRun() })
    const wrapper = mount(DirectoryCheckPanel)
    await flushPromises()

    await wrapper.find('[data-testid="directory-check-run-start"]').trigger('click')
    await flushPromises()
    await vi.advanceTimersByTimeAsync(POLL_INTERVAL_MS)
    await flushPromises()

    expect(wrapper.find('[data-testid="directory-check-run-error"]').text()).toContain('Run service unavailable')
    await vi.advanceTimersByTimeAsync(POLL_INTERVAL_MS * 2)
    await flushPromises()
    expect(latestCalls).toBe(2)
  })

  it('stops polling when the panel unmounts with a pending timer', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    let latestCalls = 0
    mockGet.mockImplementation((path: string) => {
      if (path === LATEST_URL) {
        latestCalls += 1
        return Promise.resolve({ data: { run: null } })
      }
      return Promise.resolve(defaultResponse(path))
    })
    mockPost.mockResolvedValue({ data: runningRun() })
    const wrapper = mount(DirectoryCheckPanel)
    await flushPromises()

    await wrapper.find('[data-testid="directory-check-run-start"]').trigger('click')
    await flushPromises()
    expect(latestCalls).toBe(1)

    wrapper.unmount()
    await vi.advanceTimersByTimeAsync(POLL_INTERVAL_MS * 3)
    await flushPromises()

    expect(latestCalls).toBe(1)
  })

  it('does not schedule polling when the panel unmounts before the run starts', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    let latestCalls = 0
    mockGet.mockImplementation((path: string) => {
      if (path === LATEST_URL) {
        latestCalls += 1
        return Promise.resolve({ data: { run: null } })
      }
      return Promise.resolve(defaultResponse(path))
    })
    let resolvePost: (value: unknown) => void = () => {}
    mockPost.mockReturnValue(new Promise((resolve) => { resolvePost = resolve }))
    const wrapper = mount(DirectoryCheckPanel)
    await flushPromises()

    await wrapper.find('[data-testid="directory-check-run-start"]').trigger('click')
    wrapper.unmount()
    resolvePost({ data: runningRun() })
    await flushPromises()
    await vi.advanceTimersByTimeAsync(POLL_INTERVAL_MS * 2)
    await flushPromises()

    expect(latestCalls).toBe(1)
  })

  it('resumes polling when the latest run is already running', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    let latestCalls = 0
    mockGet.mockImplementation((path: string) => {
      if (path === LATEST_URL) {
        latestCalls += 1
        return Promise.resolve({ data: { run: latestCalls === 1 ? runningRun() : failedRun('stale') } })
      }
      return Promise.resolve(defaultResponse(path))
    })
    const wrapper = mount(DirectoryCheckPanel)
    await flushPromises()

    expect(wrapper.find('[data-testid="directory-check-run-status"]').text()).toBe('Running')
    await vi.advanceTimersByTimeAsync(POLL_INTERVAL_MS)
    await flushPromises()

    expect(wrapper.find('[data-testid="directory-check-run-status"]').text()).toBe('Failed')
    expect(wrapper.find('[data-testid="directory-check-run-error-code"]').text()).toBe('The check stopped before it finished.')
  })

  it('shows a load failure and recovers on retry', async () => {
    mockGet.mockImplementation((path: string) =>
      Promise.resolve(path === CONNECTION_URL ? { error: { detail: 'Database error' } } : defaultResponse(path)),
    )
    const wrapper = mount(DirectoryCheckPanel)
    await flushPromises()

    expect(wrapper.find('[data-testid="directory-check-load-error"]').text()).toContain('Database error')
    expect(wrapper.find('[data-testid="directory-check-save"]').exists()).toBe(false)

    mockGet.mockImplementation((path: string) => Promise.resolve(defaultResponse(path)))
    await wrapper.find('[data-testid="error-alert-retry"]').trigger('click')
    await flushPromises()

    expect(wrapper.find('[data-testid="directory-check-save"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="directory-check-load-error"]').exists()).toBe(false)
  })

  it('shows a load failure when the load request itself fails', async () => {
    mockGet.mockRejectedValue(new Error('Connection refused'))
    const wrapper = mount(DirectoryCheckPanel)
    await flushPromises()

    expect(wrapper.find('[data-testid="directory-check-load-error"]').text()).toContain('Connection refused')
  })

  it('tolerates empty payloads from the API', async () => {
    const wrapper = await mountPanel({
      [CONNECTION_URL]: () => ({ data: undefined }),
      [LINKS_URL]: () => ({ data: {} }),
      [LATEST_URL]: () => ({ data: {} }),
      [TEAMS_URL]: () => ({ data: {} }),
    })

    expect(wrapper.find('[data-testid="directory-check-panel"]').exists()).toBe(true)
    expect(wrapper.text()).toContain('No directory connection is saved yet')
    expect(wrapper.find('[data-testid="directory-check-link-row"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="directory-check-link-team-id"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="directory-check-run-status"]').exists()).toBe(false)
  })
})
