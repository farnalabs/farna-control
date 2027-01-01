import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { defineComponent, nextTick } from 'vue'

const { mockGet, mockPost, mockPatch, mockDelete } = vi.hoisted(() => ({
  mockGet: vi.fn(),
  mockPost: vi.fn(),
  mockPatch: vi.fn(),
  mockDelete: vi.fn(),
}))

vi.mock('../lib/api/client', () => ({
  api: {
    GET: mockGet,
    POST: mockPost,
    PATCH: mockPatch,
    PUT: vi.fn(),
    DELETE: mockDelete,
  },
}))

const authState = vi.hoisted(() => ({ orgRole: 'admin' as string | null }))

vi.mock('../composables/useCurrentUser', async () => {
  const { ref } = await import('vue')
  return {
    useCurrentUser: () => ({ orgRole: ref(authState.orgRole) }),
  }
})

import WorkspacesView from '../views/WorkspacesView.vue'
import FormDialog from '../components/shared/FormDialog.vue'
import Notice from '../components/shared/Notice.vue'
import RadioGroup from '../components/ui/RadioGroup.vue'

interface WorkspaceFixture {
  id: string
  organisation_id: string
  name: string
  description: string | null
  owner_team_id: string | null
  visibility: string
  created_by: string | null
  created_at: string
  updated_at: string
}

function makeWorkspace(overrides: Partial<WorkspaceFixture> = {}): WorkspaceFixture {
  return {
    id: 'ws-1',
    organisation_id: 'org-1',
    name: 'Default',
    description: 'Default workspace',
    owner_team_id: null,
    visibility: 'org',
    created_by: 'acc-1',
    created_at: '2026-01-15T10:00:00Z',
    updated_at: '2026-01-15T10:00:00Z',
    ...overrides,
  }
}

function pageResponse(
  items: WorkspaceFixture[],
  total = items.length,
): { data: { items: WorkspaceFixture[]; total: number; page: number; page_size: number }; error: undefined } {
  return { data: { items, total, page: 1, page_size: 100 }, error: undefined }
}

function deferred<T>() {
  let resolve!: (value: T) => void
  let reject!: (reason: unknown) => void
  const promise = new Promise<T>((res, rej) => {
    resolve = res
    reject = rej
  })
  return { promise, resolve, reject }
}

interface ServerState {
  workspaces: WorkspaceFixture[]
  counts: Record<string, number>
  teams: Array<{ id: string; name: string }>
  myTeams: Array<{ team_id: string; team_name: string; role: string }>
  loadError: Record<string, unknown> | null
  createError: Record<string, unknown> | null
  patchError: Record<string, unknown> | null
  deleteError: Record<string, unknown> | null
  nextId: string
}

const server: ServerState = {
  workspaces: [],
  counts: {},
  teams: [],
  myTeams: [],
  loadError: null,
  createError: null,
  patchError: null,
  deleteError: null,
  nextId: 'ws-new',
}

const DialogStub = defineComponent({
  props: { visible: { type: Boolean, default: false } },
  emits: ['update:visible'],
  template: '<div v-if="visible" class="p-dialog"><slot name="header" /><slot /><slot name="footer" /></div>',
})

const RouterLinkStub = defineComponent({
  props: { to: { type: [String, Object], default: '' } },
  template: '<a :href="String(to)"><slot /></a>',
})

let wrapper: VueWrapper | null = null

async function settle(): Promise<void> {
  await flushPromises()
  await nextTick()
  await flushPromises()
}

function mountView(): VueWrapper {
  wrapper = mount(WorkspacesView, {
    attachTo: document.body,
    global: {
      stubs: {
        Dialog: DialogStub,
        RouterLink: RouterLinkStub,
      },
    },
  })
  return wrapper
}

function handleGet(url: string, init?: { params?: { query?: Record<string, unknown> } }) {
  if (url === '/api/v1/workspaces') {
    if (server.loadError) return Promise.resolve({ data: undefined, error: server.loadError })
    return Promise.resolve({
      data: { items: server.workspaces, total: server.workspaces.length, page: 1, page_size: 100 },
      error: undefined,
    })
  }
  if (url === '/api/v1/pipelines') {
    const workspaceId = String(init?.params?.query?.workspace_id ?? '')
    const count = server.counts[workspaceId]
    if (count === undefined) return Promise.resolve({ data: undefined, error: { detail: 'count unavailable' } })
    return Promise.resolve({ data: { items: [], total: count, page: 1, page_size: 1 }, error: undefined })
  }
  if (url === '/api/v1/teams') {
    return Promise.resolve({
      data: { items: server.teams, total: server.teams.length, page: 1, page_size: 100 },
      error: undefined,
    })
  }
  if (url === '/api/v1/teams/my') {
    return Promise.resolve({ data: server.myTeams, error: undefined })
  }
  return Promise.resolve({ data: undefined, error: { detail: `unexpected GET ${url}` } })
}

beforeEach(() => {
  vi.clearAllMocks()
  authState.orgRole = 'admin'
  server.workspaces = []
  server.counts = {}
  server.teams = []
  server.myTeams = []
  server.loadError = null
  server.createError = null
  server.patchError = null
  server.deleteError = null
  server.nextId = 'ws-new'

  mockGet.mockImplementation(handleGet)

  mockPost.mockImplementation((url: string, init?: { body?: Record<string, unknown> }) => {
    if (url !== '/api/v1/workspaces') {
      return Promise.resolve({ data: undefined, error: { detail: `unexpected POST ${url}` } })
    }
    if (server.createError) return Promise.resolve({ data: undefined, error: server.createError })
    const body = init?.body ?? {}
    const created = makeWorkspace({
      id: server.nextId,
      name: String(body.name ?? ''),
      description: (body.description as string | null) ?? null,
      visibility: String(body.visibility ?? 'org'),
    })
    server.workspaces = [...server.workspaces, created]
    return Promise.resolve({ data: created, error: undefined })
  })

  mockPatch.mockImplementation((_url: string, init?: { params?: { path?: { workspace_id?: string } }; body?: Record<string, unknown> }) => {
    if (server.patchError) return Promise.resolve({ data: undefined, error: server.patchError })
    const id = init?.params?.path?.workspace_id
    const body = init?.body ?? {}
    const existing = server.workspaces.find((item) => item.id === id)
    if (!existing) return Promise.resolve({ data: undefined, error: { detail: 'missing' } })
    const updated = {
      ...existing,
      name: String(body.name ?? existing.name),
      description: (body.description as string | null) ?? null,
      visibility: String(body.visibility ?? existing.visibility),
    }
    server.workspaces = server.workspaces.map((item) => (item.id === id ? updated : item))
    return Promise.resolve({ data: updated, error: undefined })
  })

  mockDelete.mockImplementation((_url: string, init?: { params?: { path?: { workspace_id?: string } } }) => {
    if (server.deleteError) return Promise.resolve({ data: undefined, error: server.deleteError })
    const id = init?.params?.path?.workspace_id
    server.workspaces = server.workspaces.filter((item) => item.id !== id)
    return Promise.resolve({ data: undefined, error: undefined })
  })
})

afterEach(() => {
  wrapper?.unmount()
  wrapper = null
  document.body.innerHTML = ''
})

describe('WorkspacesView', () => {
  it('lists workspaces with owner team visibility item count and created date', async () => {
    server.workspaces = [
      makeWorkspace({ id: 'ws-1', name: 'Alpha', description: 'First stream', owner_team_id: 'team-1' }),
      makeWorkspace({ id: 'ws-2', name: 'Beta', visibility: 'team', owner_team_id: 'team-2', description: null }),
    ]
    server.counts = { 'ws-1': 3, 'ws-2': 0 }
    server.teams = [
      { id: 'team-1', name: 'Platform' },
      { id: 'team-2', name: 'Growth' },
    ]
    server.myTeams = [{ team_id: 'team-1', team_name: 'Platform', role: 'operator' }]

    const view = mountView()
    await settle()

    const text = view.text()
    expect(text).toContain('Alpha')
    expect(text).toContain('First stream')
    expect(text).toContain('Platform')
    expect(text).toContain('Everyone in the organisation')
    expect(text).toContain('Only Growth')
    expect(text).toContain('Jan 15, 2026')
    const rows = view.findAll('[data-testid^="workspaces-row-"]')
    expect(rows).toHaveLength(2)
    expect(rows[0].text()).toContain('3')
    expect(rows[1].text()).toContain('0')
    expect(view.find('[data-testid="workspaces-filter-input"]').exists()).toBe(false)
  })

  it('renders fallback copy for an unknown owner team and a team visibility without an owner team', async () => {
    server.workspaces = [
      makeWorkspace({ id: 'ws-1', name: 'Unknown', owner_team_id: 'team-x' }),
      makeWorkspace({ id: 'ws-2', name: 'Orphan', visibility: 'team', owner_team_id: null }),
    ]
    server.counts = { 'ws-1': 0, 'ws-2': 0 }
    server.teams = []
    server.myTeams = []

    const view = mountView()
    await settle()

    expect(view.text()).toContain('Team team-x')
    expect(view.text()).toContain('Only one team')
  })

  it('shows the empty state explaining workspaces and offers create to admins', async () => {
    const view = mountView()
    await settle()

    const empty = view.get('[data-testid="workspaces-empty"]')
    expect(empty.text()).toContain('No workspaces yet')
    expect(empty.text()).toContain('later phase')
    const create = empty.get('[data-testid="workspaces-empty-create"]')
    await create.trigger('click')
    await settle()
    expect(view.find('[data-testid="workspaces-form-name"]').exists()).toBe(true)
  })

  it('shows the load error with a retry that reloads', async () => {
    server.loadError = { detail: 'Workspace lookup failed' }
    const view = mountView()
    await settle()

    const alert = view.get('[data-testid="workspaces-load-error"]')
    expect(alert.text()).toContain('Workspace lookup failed')
    server.loadError = null
    server.workspaces = [makeWorkspace()]
    server.counts = { 'ws-1': 1 }
    await alert.get('[data-testid="error-alert-retry"]').trigger('click')
    await settle()

    expect(view.find('[data-testid="workspaces-load-error"]').exists()).toBe(false)
    expect(view.find('[data-testid="workspaces-row-ws-1"]').exists()).toBe(true)
  })

  it('shows no create edit or delete controls for non-admin callers', async () => {
    authState.orgRole = 'operator'
    server.workspaces = [makeWorkspace({ owner_team_id: 'team-1' })]
    server.counts = { 'ws-1': 0 }
    server.teams = [{ id: 'team-1', name: 'Platform' }]
    server.myTeams = []

    const view = mountView()
    await settle()

    expect(view.find('[data-testid="workspaces-create"]').exists()).toBe(false)
    expect(view.find('[data-testid="workspaces-edit-ws-1"]').exists()).toBe(false)
    expect(view.find('[data-testid="workspaces-delete-ws-1"]').exists()).toBe(false)
    expect(view.find('[data-testid="workspaces-admin-view-marker-ws-1"]').exists()).toBe(false)
    expect(view.text()).not.toContain('Actions')
  })

  it('creates a workspace from the dialog and announces it', async () => {
    const view = mountView()
    await settle()

    await view.get('[data-testid="workspaces-create"]').trigger('click')
    await settle()
    await view.get('[data-testid="workspaces-form-name"]').setValue('Docs')
    await view.get('[data-testid="workspaces-form-description"]').setValue('Documentation')
    await view.get('[data-testid="workspaces-form-submit"]').trigger('click')
    await settle()

    expect(mockPost).toHaveBeenCalledWith('/api/v1/workspaces', {
      body: { name: 'Docs', description: 'Documentation', visibility: 'org' },
    })
    expect(view.get('[data-testid="workspaces-status"]').text()).toContain('Workspace Docs created.')
    expect(view.find('[data-testid="workspaces-form-name"]').exists()).toBe(false)
    expect(view.text()).toContain('Docs')
    expect(document.activeElement).toBe(view.get('[data-testid="workspaces-create"]').element)
    expect(view.find('[data-testid="workspaces-loading"]').exists()).toBe(false)
  })

  it('creates a workspace with no description and reports an empty name guard', async () => {
    const view = mountView()
    await settle()

    await view.get('[data-testid="workspaces-create"]').trigger('click')
    await settle()
    const dialog = view.findComponent(FormDialog)
    dialog.vm.$emit('confirm')
    await settle()
    expect(mockPost).not.toHaveBeenCalled()

    await view.get('[data-testid="workspaces-form-name"]').setValue('Bare')
    await view.get('[data-testid="workspaces-form-submit"]').trigger('click')
    await settle()

    expect(mockPost).toHaveBeenCalledWith('/api/v1/workspaces', {
      body: { name: 'Bare', description: null, visibility: 'org' },
    })
  })

  it('submits a workspace form only once while a save is in flight', async () => {
    const view = mountView()
    await settle()

    await view.get('[data-testid="workspaces-create"]').trigger('click')
    await settle()
    await view.get('[data-testid="workspaces-form-name"]').setValue('Slow')
    const pending = deferred<unknown>()
    mockPost.mockImplementationOnce(() => pending.promise)
    const dialog = view.findComponent(FormDialog)
    dialog.vm.$emit('confirm')
    dialog.vm.$emit('confirm')
    await nextTick()
    expect(mockPost).toHaveBeenCalledTimes(1)

    pending.resolve({ data: makeWorkspace({ id: 'ws-slow', name: 'Slow' }), error: undefined })
    await settle()
    expect(view.get('[data-testid="workspaces-status"]').text()).toContain('Workspace Slow created.')
  })

  it('renames a workspace and saves its description', async () => {
    server.workspaces = [makeWorkspace({ description: 'Old description' })]
    server.counts = { 'ws-1': 0 }
    const view = mountView()
    await settle()

    await view.get('[data-testid="workspaces-edit-ws-1"]').trigger('click')
    await settle()
    const nameInput = view.get('[data-testid="workspaces-form-name"]')
    const descriptionInput = view.get('[data-testid="workspaces-form-description"]')
    expect((nameInput.element as HTMLInputElement).value).toBe('Default')
    expect((descriptionInput.element as HTMLTextAreaElement).value).toBe('Old description')
    await nameInput.setValue('Renamed')
    await descriptionInput.setValue('New description')
    await view.get('[data-testid="workspaces-form-submit"]').trigger('click')
    await settle()

    expect(mockPatch).toHaveBeenCalledWith('/api/v1/workspaces/{workspace_id}', {
      params: { path: { workspace_id: 'ws-1' } },
      body: { name: 'Renamed', description: 'New description' },
    })
    expect(view.get('[data-testid="workspaces-status"]').text()).toContain('Workspace Renamed updated.')
    expect(view.text()).toContain('Renamed')
    expect(document.activeElement).toBe(view.get('[data-testid="workspaces-edit-ws-1"]').element)
  })

  it('preserves a team visibility workspace when editing without a visibility change', async () => {
    server.workspaces = [makeWorkspace({ visibility: 'team', owner_team_id: 'team-2' })]
    server.counts = { 'ws-1': 0 }
    server.teams = [{ id: 'team-2', name: 'Growth' }]
    server.myTeams = [{ team_id: 'team-1', team_name: 'Platform', role: 'operator' }]
    const view = mountView()
    await settle()

    await view.get('[data-testid="workspaces-edit-ws-1"]').trigger('click')
    await settle()
    const group = view.get('[data-testid="workspaces-visibility"]')
    const teamRadio = group.get('input[value="team"]')
    expect((teamRadio.element as HTMLInputElement).checked).toBe(true)
    await view.get('[data-testid="workspaces-form-name"]').setValue('Team workspace')
    await view.get('[data-testid="workspaces-form-submit"]').trigger('click')
    await settle()

    expect(mockPatch).toHaveBeenCalledWith('/api/v1/workspaces/{workspace_id}', {
      params: { path: { workspace_id: 'ws-1' } },
      body: { name: 'Team workspace', description: 'Default workspace' },
    })
    expect(view.get('[data-testid="workspaces-status"]').text()).toContain('Workspace Team workspace updated.')
    expect(view.text()).toContain('Only Growth')
  })

  it('shows a form error when creating a workspace fails', async () => {
    server.createError = { detail: 'A workspace with this name already exists' }
    const view = mountView()
    await settle()

    await view.get('[data-testid="workspaces-create"]').trigger('click')
    await settle()
    await view.get('[data-testid="workspaces-form-name"]').setValue('Docs')
    await view.get('[data-testid="workspaces-form-submit"]').trigger('click')
    await settle()

    expect(view.get('[data-testid="workspaces-form-error"]').text()).toContain('already exists')
    expect(view.find('[data-testid="workspaces-form-name"]').exists()).toBe(true)
  })

  it('shows a form error when the create request throws', async () => {
    const view = mountView()
    await settle()

    await view.get('[data-testid="workspaces-create"]').trigger('click')
    await settle()
    await view.get('[data-testid="workspaces-form-name"]').setValue('Docs')
    mockPost.mockImplementationOnce(() => Promise.reject(new Error('network offline')))
    await view.get('[data-testid="workspaces-form-submit"]').trigger('click')
    await settle()

    expect(view.get('[data-testid="workspaces-form-error"]').text()).toContain('network offline')
  })

  it('states visibility consequences and disables the team-private option', async () => {
    const view = mountView()
    await settle()
    await view.get('[data-testid="workspaces-create"]').trigger('click')
    await settle()

    const group = view.get('[data-testid="workspaces-visibility"]')
    expect(group.attributes('role')).toBe('radiogroup')
    const labelledBy = group.attributes('aria-labelledby')
    expect(labelledBy).toBeTruthy()
    expect(view.get(`#${labelledBy}`).text()).toContain('Who can open this workspace')
    expect(group.text()).toContain('Everyone in the organisation')
    expect(group.text()).toContain('Any member of the organisation can open this workspace.')
    expect(group.text()).toContain('Only one team')
    expect(group.text()).toContain('Not available yet')
    expect(group.text()).toContain('later phase')
    const orgRadio = group.get('input[value="org"]')
    const teamRadio = group.get('input[value="team"]')
    expect(orgRadio.attributes('disabled')).toBeUndefined()
    expect(teamRadio.attributes('disabled')).toBeDefined()
    expect((orgRadio.element as HTMLInputElement).checked).toBe(true)
    await view.findComponent(RadioGroup).vm.$emit('update:modelValue', 'org')
    await settle()
    expect((orgRadio.element as HTMLInputElement).checked).toBe(true)
  })

  it('groups the list and filters it once more than eight workspaces exist', async () => {
    server.workspaces = [
      makeWorkspace({ id: 'ws-1', name: 'Alpha', owner_team_id: 'team-1', description: null }),
      makeWorkspace({ id: 'ws-2', name: 'Beta', owner_team_id: 'team-1' }),
      makeWorkspace({ id: 'ws-3', name: 'Gamma', owner_team_id: 'team-1' }),
      makeWorkspace({ id: 'ws-4', name: 'Delta', owner_team_id: 'team-1' }),
      makeWorkspace({ id: 'ws-5', name: 'Epsilon', owner_team_id: 'team-1' }),
      makeWorkspace({ id: 'ws-6', name: 'Zeta', owner_team_id: null }),
      makeWorkspace({ id: 'ws-7', name: 'Eta', owner_team_id: null }),
      makeWorkspace({ id: 'ws-8', name: 'Theta', owner_team_id: null }),
      makeWorkspace({ id: 'ws-9', name: 'Iota', owner_team_id: null }),
    ]
    server.counts = Object.fromEntries(server.workspaces.map((item) => [item.id, 0]))
    server.teams = [{ id: 'team-1', name: 'Platform' }]
    server.myTeams = [{ team_id: 'team-1', team_name: 'Platform', role: 'operator' }]

    const view = mountView()
    await settle()

    expect(view.text()).toContain('Owner team: Platform (5)')
    expect(view.text()).toContain('No owner team (4)')
    const filter = view.get('[data-testid="workspaces-filter-input"]')
    await filter.setValue('theta')
    await settle()
    expect(view.findAll('[data-testid^="workspaces-row-"]')).toHaveLength(1)
    expect(view.find('[data-testid="workspaces-row-ws-8"]').exists()).toBe(true)
    await filter.setValue('no-such-workspace')
    await settle()
    expect(view.find('[data-testid="workspaces-filter-empty"]').exists()).toBe(true)
  })

  it('loads every page of workspaces', async () => {
    mockGet.mockImplementation((url: string, init?: { params?: { query?: Record<string, unknown> } }) => {
      if (url === '/api/v1/workspaces') {
        const page = Number(init?.params?.query?.page ?? 1)
        if (page === 1) return Promise.resolve(pageResponse([makeWorkspace({ id: 'ws-1', name: 'One' })], 2))
        return Promise.resolve(pageResponse([makeWorkspace({ id: 'ws-2', name: 'Two' })], 2))
      }
      return handleGet(url, init)
    })
    server.counts = { 'ws-1': 0, 'ws-2': 0 }

    const view = mountView()
    await settle()

    expect(view.find('[data-testid="workspaces-row-ws-1"]').exists()).toBe(true)
    expect(view.find('[data-testid="workspaces-row-ws-2"]').exists()).toBe(true)
  })

  it('stops paging when a page returns no rows', async () => {
    let workspaceCalls = 0
    mockGet.mockImplementation((url: string, init?: { params?: { query?: Record<string, unknown> } }) => {
      if (url === '/api/v1/workspaces') {
        workspaceCalls += 1
        if (workspaceCalls === 1) return Promise.resolve(pageResponse([makeWorkspace({ id: 'ws-1', name: 'One' })], 5))
        return Promise.resolve(pageResponse([], 5))
      }
      return handleGet(url, init)
    })
    server.counts = { 'ws-1': 0 }

    const view = mountView()
    await settle()

    expect(workspaceCalls).toBe(2)
    expect(view.findAll('[data-testid^="workspaces-row-"]')).toHaveLength(1)
  })

  it('tolerates a workspace response without items', async () => {
    mockGet.mockImplementation((url: string, init?: { params?: { query?: Record<string, unknown> } }) => {
      if (url === '/api/v1/workspaces') {
        return Promise.resolve({ data: { total: 0, page: 1, page_size: 100 }, error: undefined })
      }
      return handleGet(url, init)
    })

    const view = mountView()
    await settle()

    expect(view.find('[data-testid="workspaces-empty"]').exists()).toBe(true)
  })

  it('falls back to a dash when a pipeline count is unavailable', async () => {
    server.workspaces = [
      makeWorkspace({ id: 'ws-a', name: 'A' }),
      makeWorkspace({ id: 'ws-b', name: 'B' }),
      makeWorkspace({ id: 'ws-c', name: 'C' }),
    ]
    mockGet.mockImplementation((url: string, init?: { params?: { query?: Record<string, unknown> } }) => {
      if (url === '/api/v1/pipelines') {
        const workspaceId = String(init?.params?.query?.workspace_id ?? '')
        if (workspaceId === 'ws-a') return Promise.resolve({ data: { items: [], total: 'unknown', page: 1, page_size: 1 }, error: undefined })
        if (workspaceId === 'ws-b') return Promise.reject(new Error('count lookup failed'))
        return Promise.resolve({ data: undefined, error: { detail: 'forbidden' } })
      }
      return handleGet(url, init)
    })

    const view = mountView()
    await settle()

    const rows = view.findAll('[data-testid^="workspaces-row-"]')
    expect(rows).toHaveLength(3)
    for (const row of rows) expect(row.text()).toContain('Unavailable')
    expect(view.find('[data-testid="workspaces-lookup-notice"]').exists()).toBe(true)
    expect(mockGet).toHaveBeenCalledWith('/api/v1/pipelines', {
      params: { query: { workspace_id: 'ws-a', page_size: 1, include_archived: true } },
    })
  })

  it('ignores a stale workspace response that resolves after a newer load', async () => {
    const first = deferred<unknown>()
    let workspaceCalls = 0
    mockGet.mockImplementation((url: string, init?: { params?: { query?: Record<string, unknown> } }) => {
      if (url === '/api/v1/workspaces') {
        workspaceCalls += 1
        if (workspaceCalls === 1) return first.promise
        return Promise.resolve(pageResponse([makeWorkspace({ id: 'ws-2', name: 'Fresh' })]))
      }
      return handleGet(url, init)
    })
    server.counts = { 'ws-2': 1, 'ws-stale': 1 }

    const view = mountView()
    await settle()
    await view.get('[data-testid="workspaces-create"]').trigger('click')
    await settle()
    await view.get('[data-testid="workspaces-form-name"]').setValue('New')
    await view.get('[data-testid="workspaces-form-submit"]').trigger('click')
    await settle()
    expect(view.find('[data-testid="workspaces-row-ws-2"]').exists()).toBe(true)

    first.resolve(pageResponse([makeWorkspace({ id: 'ws-stale', name: 'Stale' })]))
    await settle()

    expect(view.find('[data-testid="workspaces-row-ws-stale"]').exists()).toBe(false)
    expect(view.find('[data-testid="workspaces-row-ws-2"]').exists()).toBe(true)
  })

  it('ignores a stale workspace failure that arrives after a newer load', async () => {
    const first = deferred<unknown>()
    let workspaceCalls = 0
    mockGet.mockImplementation((url: string, init?: { params?: { query?: Record<string, unknown> } }) => {
      if (url === '/api/v1/workspaces') {
        workspaceCalls += 1
        if (workspaceCalls === 1) return first.promise
        return Promise.resolve(pageResponse([makeWorkspace({ id: 'ws-2', name: 'Fresh' })]))
      }
      return handleGet(url, init)
    })
    server.counts = { 'ws-2': 1 }

    const view = mountView()
    await settle()
    await view.get('[data-testid="workspaces-create"]').trigger('click')
    await settle()
    await view.get('[data-testid="workspaces-form-name"]').setValue('New')
    await view.get('[data-testid="workspaces-form-submit"]').trigger('click')
    await settle()
    expect(view.find('[data-testid="workspaces-row-ws-2"]').exists()).toBe(true)

    first.reject(new Error('stale failure'))
    await settle()

    expect(view.find('[data-testid="workspaces-load-error"]').exists()).toBe(false)
    expect(view.find('[data-testid="workspaces-row-ws-2"]').exists()).toBe(true)
  })

  it('still renders the list when the team lookups reject or return no data', async () => {
    server.workspaces = [makeWorkspace({ owner_team_id: 'team-1' })]
    server.counts = { 'ws-1': 0 }
    mockGet.mockImplementation((url: string, init?: { params?: { query?: Record<string, unknown> } }) => {
      if (url === '/api/v1/teams') return Promise.reject(new Error('teams unavailable'))
      if (url === '/api/v1/teams/my') return Promise.resolve({ data: undefined, error: { detail: 'not entitled' } })
      return handleGet(url, init)
    })

    const view = mountView()
    await settle()

    expect(view.find('[data-testid="workspaces-row-ws-1"]').exists()).toBe(true)
    expect(view.find('[data-testid="workspaces-admin-view-marker-ws-1"]').exists()).toBe(false)
    expect(view.text()).toContain('Team team-1')
    expect(view.get('[data-testid="workspaces-lookup-notice"]').text()).toContain('could not be loaded')
  })

  it('ignores team responses without items or a membership array', async () => {
    server.workspaces = [makeWorkspace({ owner_team_id: 'team-1' })]
    server.counts = { 'ws-1': 0 }
    mockGet.mockImplementation((url: string, init?: { params?: { query?: Record<string, unknown> } }) => {
      if (url === '/api/v1/teams') return Promise.resolve({ data: { total: 0 }, error: undefined })
      if (url === '/api/v1/teams/my') return Promise.reject(new Error('my teams unavailable'))
      return handleGet(url, init)
    })

    const view = mountView()
    await settle()

    expect(view.find('[data-testid="workspaces-row-ws-1"]').exists()).toBe(true)
    expect(view.find('[data-testid="workspaces-admin-view-marker-ws-1"]').exists()).toBe(false)
  })

  it('renders the list when the teams response carries no data', async () => {
    server.workspaces = [makeWorkspace({ owner_team_id: 'team-1' })]
    server.counts = { 'ws-1': 0 }
    mockGet.mockImplementation((url: string, init?: { params?: { query?: Record<string, unknown> } }) => {
      if (url === '/api/v1/teams') return Promise.resolve({ data: undefined, error: { detail: 'not entitled' } })
      if (url === '/api/v1/teams/my') return Promise.resolve({ data: [], error: undefined })
      return handleGet(url, init)
    })

    const view = mountView()
    await settle()

    expect(view.find('[data-testid="workspaces-row-ws-1"]').exists()).toBe(true)
    expect(view.find('[data-testid="workspaces-admin-view-marker-ws-1"]').exists()).toBe(true)
  })

  it('shows the admin view marker for a workspace whose owner team the admin does not belong to', async () => {
    server.workspaces = [makeWorkspace({ owner_team_id: 'team-2' })]
    server.counts = { 'ws-1': 0 }
    server.teams = [{ id: 'team-2', name: 'Growth' }]
    server.myTeams = [{ team_id: 'team-1', team_name: 'Platform', role: 'operator' }]

    const view = mountView()
    await settle()

    const marker = view.find('[data-testid="workspaces-admin-view-marker-ws-1"]')
    expect(marker.exists()).toBe(true)
    expect(marker.text()).toContain('Growth')
  })

  it('omits the admin view marker when the admin belongs to the owner team', async () => {
    server.workspaces = [makeWorkspace({ owner_team_id: 'team-1' })]
    server.counts = { 'ws-1': 0 }
    server.teams = [{ id: 'team-1', name: 'Platform' }]
    server.myTeams = [{ team_id: 'team-1', team_name: 'Platform', role: 'operator' }]

    const view = mountView()
    await settle()

    expect(view.find('[data-testid="workspaces-admin-view-marker-ws-1"]').exists()).toBe(false)
  })

  it('blocks delete with the referenced pipeline count and a pipelines link', async () => {
    server.workspaces = [makeWorkspace()]
    server.counts = { 'ws-1': 2 }
    server.deleteError = {
      type: 'urn:problem:modulo:conflict',
      title: 'Conflict',
      status: 409,
      detail: 'Workspace cannot be deleted while 2 pipeline(s) reference it',
      code: 'workspace_has_pipelines',
    }
    const view = mountView()
    await settle()

    await view.get('[data-testid="workspaces-delete-ws-1"]').trigger('click')
    await settle()
    await view.get('[data-testid="workspaces-delete-submit"]').trigger('click')
    await settle()

    expect(mockDelete).toHaveBeenCalledWith('/api/v1/workspaces/{workspace_id}', {
      params: { path: { workspace_id: 'ws-1' } },
    })
    const blocked = view.get('[data-testid="workspaces-delete-blocked"]')
    expect(view.findComponent(Notice).exists()).toBe(true)
    expect(blocked.text()).toContain('2 pipelines still reference it')
    const link = view.get('[data-testid="workspaces-delete-blocked-link"]')
    expect(link.attributes('href')).toBe('/pipelines?workspace_id=ws-1')
    expect(view.find('[data-testid="workspaces-row-ws-1"]').exists()).toBe(true)
  })

  it('shows unknown count wording when a blocked delete has no derivable count', async () => {
    server.workspaces = [makeWorkspace()]
    server.deleteError = {
      type: 'urn:problem:conflict',
      title: 'Conflict',
      status: 409,
      detail: 'Workspace cannot be deleted while pipelines still reference it',
      code: 'workspace_has_pipelines',
    }
    const view = mountView()
    await settle()

    await view.get('[data-testid="workspaces-delete-ws-1"]').trigger('click')
    await settle()
    await view.get('[data-testid="workspaces-delete-submit"]').trigger('click')
    await settle()

    expect(view.get('[data-testid="workspaces-delete-blocked"]').text()).toContain('could not be determined')
    expect(view.get('[data-testid="workspaces-delete-blocked-link"]').attributes('href')).toBe('/pipelines?workspace_id=ws-1')
  })

  it('shows the server error when deleting is refused for another reason', async () => {
    server.workspaces = [makeWorkspace()]
    server.counts = { 'ws-1': 0 }
    server.deleteError = {
      type: 'urn:problem:modulo:forbidden',
      title: 'Forbidden',
      status: 403,
      detail: 'Only organisation admins can delete workspaces',
      code: 'forbidden',
    }
    const view = mountView()
    await settle()

    await view.get('[data-testid="workspaces-delete-ws-1"]').trigger('click')
    await settle()
    await view.get('[data-testid="workspaces-delete-submit"]').trigger('click')
    await settle()

    expect(view.get('[data-testid="workspaces-delete-error"]').text()).toContain('Only organisation admins can delete workspaces')
    expect(view.find('[data-testid="workspaces-delete-blocked"]').exists()).toBe(false)
    expect(view.find('[data-testid="workspaces-row-ws-1"]').exists()).toBe(true)
  })

  it('shows a delete error when the delete request throws', async () => {
    server.workspaces = [makeWorkspace()]
    server.counts = { 'ws-1': 0 }
    const view = mountView()
    await settle()

    await view.get('[data-testid="workspaces-delete-ws-1"]').trigger('click')
    await settle()
    mockDelete.mockImplementationOnce(() => Promise.reject(new Error('network down')))
    await view.get('[data-testid="workspaces-delete-submit"]').trigger('click')
    await settle()

    expect(view.get('[data-testid="workspaces-delete-error"]').text()).toContain('network down')
    expect(view.find('[data-testid="workspaces-row-ws-1"]').exists()).toBe(true)
  })

  it('submits a delete request only once while it is in flight', async () => {
    server.workspaces = [makeWorkspace()]
    server.counts = { 'ws-1': 0 }
    const view = mountView()
    await settle()

    await view.get('[data-testid="workspaces-delete-ws-1"]').trigger('click')
    await settle()
    const pending = deferred<unknown>()
    mockDelete.mockImplementationOnce(() => pending.promise)
    const dialog = view.findComponent(FormDialog)
    dialog.vm.$emit('confirm')
    dialog.vm.$emit('confirm')
    await nextTick()
    expect(mockDelete).toHaveBeenCalledTimes(1)

    pending.resolve({ data: undefined, error: undefined })
    await settle()
    expect(view.get('[data-testid="workspaces-status"]').text()).toContain('Workspace Default deleted.')
  })

  it('deletes an unreferenced workspace and announces it', async () => {
    server.workspaces = [makeWorkspace()]
    server.counts = { 'ws-1': 0 }
    const view = mountView()
    await settle()

    await view.get('[data-testid="workspaces-delete-ws-1"]').trigger('click')
    await settle()
    await view.get('[data-testid="workspaces-delete-submit"]').trigger('click')
    await settle()

    expect(mockDelete).toHaveBeenCalledWith('/api/v1/workspaces/{workspace_id}', {
      params: { path: { workspace_id: 'ws-1' } },
    })
    expect(view.get('[data-testid="workspaces-status"]').text()).toContain('Workspace Default deleted.')
    expect(view.find('[data-testid="workspaces-row-ws-1"]').exists()).toBe(false)
    expect(view.find('[data-testid="workspaces-empty"]').exists()).toBe(true)
  })

  it('restores focus to the create trigger when a dialog is cancelled', async () => {
    const view = mountView()
    await settle()

    const create = view.get('[data-testid="workspaces-create"]')
    ;(create.element as HTMLElement).focus()
    await create.trigger('click')
    await settle()
    expect(view.find('[data-testid="workspaces-form-cancel"]').exists()).toBe(true)
    await view.get('[data-testid="workspaces-form-cancel"]').trigger('click')
    await settle()
    await nextTick()

    expect(document.activeElement).toBe(create.element)
  })

  it('restores focus to the edit trigger when the edit dialog is cancelled', async () => {
    server.workspaces = [makeWorkspace()]
    server.counts = { 'ws-1': 0 }
    const view = mountView()
    await settle()

    const edit = view.get('[data-testid="workspaces-edit-ws-1"]')
    ;(edit.element as HTMLElement).focus()
    await edit.trigger('click')
    await settle()
    await view.get('[data-testid="workspaces-form-cancel"]').trigger('click')
    await settle()
    await nextTick()

    expect(document.activeElement).toBe(edit.element)
  })

  it('restores focus to the delete trigger when the delete dialog is cancelled', async () => {
    server.workspaces = [makeWorkspace()]
    server.counts = { 'ws-1': 0 }
    const view = mountView()
    await settle()

    const remove = view.get('[data-testid="workspaces-delete-ws-1"]')
    ;(remove.element as HTMLElement).focus()
    await remove.trigger('click')
    await settle()
    await view.get('[data-testid="workspaces-delete-cancel"]').trigger('click')
    await settle()
    await nextTick()

    expect(document.activeElement).toBe(remove.element)
  })

  it('exposes accessible table headers, radiogroup name and live status region', async () => {
    server.workspaces = [makeWorkspace()]
    server.counts = { 'ws-1': 0 }
    const view = mountView()
    await settle()

    const headers = view.findAll('thead th')
    expect(headers.length).toBeGreaterThan(0)
    for (const header of headers) expect(header.attributes('scope')).toBe('col')
    await view.get('[data-testid="workspaces-create"]').trigger('click')
    await settle()
    await view.get('[data-testid="workspaces-form-name"]').setValue('Accessible')
    await view.get('[data-testid="workspaces-form-submit"]').trigger('click')
    await settle()
    const status = view.get('[data-testid="workspaces-status"]')
    expect(status.attributes('aria-live')).toBe('polite')
    await view.get('[data-testid="workspaces-create"]').trigger('click')
    await settle()
    const group = view.get('[data-testid="workspaces-visibility"]')
    expect(group.attributes('role')).toBe('radiogroup')
    const labelledBy = group.attributes('aria-labelledby')
    expect(view.get(`#${labelledBy}`).text()).toBe('Who can open this workspace')
    for (const button of view.findAll('button')) {
      expect(button.text().trim().length > 0 || Boolean(button.attributes('aria-label'))).toBe(true)
    }
  })
})
