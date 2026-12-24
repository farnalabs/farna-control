import { beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { nextTick } from 'vue'

const { mockGet, mockPost, mockPatch, mockPut, mockDelete } = vi.hoisted(() => ({
  mockGet: vi.fn(),
  mockPost: vi.fn(),
  mockPatch: vi.fn(),
  mockPut: vi.fn(),
  mockDelete: vi.fn(),
}))

vi.mock('../composables/useApi', () => ({
  useApi: () => ({ get: mockGet, post: mockPost, patch: mockPatch, put: mockPut, delete: mockDelete }),
}))

import AdminSystemOrgsView from '../views/AdminSystemOrgsView.vue'

interface OrgFixture {
  id: string
  name: string
  slug: string
  plan_id: string | null
  status: string
  created_at: string
  member_count: number
}

const ORGS: OrgFixture[] = [
  {
    id: 'org-1',
    name: 'Acme',
    slug: 'acme',
    plan_id: 'team',
    status: 'active',
    created_at: '2026-01-01T00:00:00Z',
    member_count: 2,
  },
  {
    id: 'org-2',
    name: 'Beta',
    slug: 'beta',
    plan_id: null,
    status: 'active',
    created_at: '2026-01-02T00:00:00Z',
    member_count: 0,
  },
]

const MEMBERS_RESPONSE = {
  items: [
    {
      account_id: 'acct-1',
      email: 'admin@acme.test',
      display_name: 'Ada Admin',
      role: 'admin',
      is_active: true,
    },
    {
      account_id: 'acct-2',
      email: 'bob@acme.test',
      display_name: 'Bob Runner',
      role: 'runner',
      is_active: true,
    },
  ],
  total: 2,
  page: 1,
  page_size: 20,
}

function cloneOrgs(): OrgFixture[] {
  return ORGS.map((org) => ({ ...org }))
}

function cloneMembers(): typeof MEMBERS_RESPONSE {
  return { ...MEMBERS_RESPONSE, items: MEMBERS_RESPONSE.items.map((item) => ({ ...item })) }
}

function mountView() {
  return mount(AdminSystemOrgsView, {
    global: {
      stubs: {
        // PrimeVue Dialog teleports to <body>; render it inline so dialog
        // content is reachable in jsdom (same stub AdminUsersView.spec.ts uses).
        Dialog: {
          template: '<div class="p-dialog"><slot name="header" /><slot /><slot name="footer" /></div>',
        },
      },
    },
  })
}

async function settle(): Promise<void> {
  await flushPromises()
  await nextTick()
  await flushPromises()
}

beforeEach(() => {
  vi.clearAllMocks()
  mockGet.mockImplementation((path: string) => {
    if (path === '/api/v1/admin/orgs') {
      return Promise.resolve(cloneOrgs())
    }
    if (path.startsWith('/api/v1/admin/orgs/') && path.includes('/members?')) {
      return Promise.resolve(cloneMembers())
    }
    return Promise.reject(new Error(`unexpected GET ${path}`))
  })
})

describe('AdminSystemOrgsView list', () => {
  it('shows the loading state then the organisation table', async () => {
    let resolveOrgs: (value: OrgFixture[]) => void = () => {}
    mockGet.mockImplementationOnce(
      () =>
        new Promise<OrgFixture[]>((resolve) => {
          resolveOrgs = resolve
        }),
    )

    const wrapper = mountView()
    await nextTick()
    expect(wrapper.find('[data-testid="admin-system-orgs-loading"]').exists()).toBe(true)

    resolveOrgs(cloneOrgs())
    await settle()

    expect(wrapper.find('[data-testid="admin-system-orgs-loading"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="admin-system-orgs-table"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="admin-system-orgs-row-org-1"]').text()).toContain('Acme')
    expect(wrapper.find('[data-testid="admin-system-orgs-row-org-1"]').text()).toContain('acme')
    expect(wrapper.find('[data-testid="admin-system-orgs-row-org-1"]').text()).toContain('team')
    expect(wrapper.find('[data-testid="admin-system-orgs-row-org-2"]').text()).toContain('Beta')
  })

  it('shows the error state and retries the list fetch', async () => {
    mockGet.mockRejectedValueOnce(new Error('Database unavailable'))

    const wrapper = mountView()
    await settle()

    const alert = wrapper.find('[data-testid="admin-system-orgs-load-error"]')
    expect(alert.exists()).toBe(true)
    expect(alert.text()).toContain('Database unavailable')

    await alert.find('[data-testid="error-alert-retry"]').trigger('click')
    await settle()

    expect(wrapper.find('[data-testid="admin-system-orgs-load-error"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="admin-system-orgs-table"]').exists()).toBe(true)
    expect(mockGet).toHaveBeenCalledTimes(2)
  })

  it('shows the empty state when there are no organisations', async () => {
    mockGet.mockResolvedValueOnce([])

    const wrapper = mountView()
    await settle()

    expect(wrapper.find('[data-testid="admin-system-orgs-empty"]').exists()).toBe(true)
    expect(wrapper.text()).toContain('No organizations yet')
    expect(wrapper.find('[data-testid="admin-system-orgs-table"]').exists()).toBe(false)
  })

  it('paginates the organisation table', async () => {
    const manyOrgs: OrgFixture[] = Array.from({ length: 11 }, (_, index) => ({
      id: `org-${index + 1}`,
      name: `Org ${index + 1}`,
      slug: `org-${index + 1}`,
      plan_id: null,
      status: 'active',
      created_at: '2026-01-01T00:00:00Z',
      member_count: index,
    }))
    mockGet.mockResolvedValueOnce(manyOrgs)

    const wrapper = mountView()
    await settle()

    expect(wrapper.find('[data-testid="admin-system-orgs-page-status"]').text()).toContain('Page 1 of 2')
    expect(wrapper.find('[data-testid="admin-system-orgs-row-org-11"]').exists()).toBe(false)

    await wrapper.find('[data-testid="admin-system-orgs-next"]').trigger('click')
    await nextTick()

    expect(wrapper.find('[data-testid="admin-system-orgs-page-status"]').text()).toContain('Page 2 of 2')
    expect(wrapper.find('[data-testid="admin-system-orgs-row-org-11"]').exists()).toBe(true)
  })
})

describe('AdminSystemOrgsView create', () => {
  it('creates an organisation from the dialog and reloads the list', async () => {
    mockPost.mockResolvedValueOnce({ id: 'org-3' })

    const wrapper = mountView()
    await settle()

    await wrapper.find('[data-testid="admin-system-orgs-create"]').trigger('click')
    await nextTick()

    await wrapper.find('[data-testid="admin-system-orgs-create-name"]').setValue('Gamma')
    await wrapper.find('[data-testid="admin-system-orgs-create-slug"]').setValue('gamma')
    await wrapper.find('[data-testid="admin-system-orgs-create-plan"]').setValue('enterprise')

    const submit = wrapper.find('[data-testid="admin-system-orgs-create-submit"]')
    expect((submit.element as HTMLButtonElement).disabled).toBe(false)
    await submit.trigger('click')
    await settle()

    expect(mockPost).toHaveBeenCalledWith('/api/v1/admin/orgs', {
      name: 'Gamma',
      slug: 'gamma',
      plan_id: 'enterprise',
    })
    expect(wrapper.find('[data-testid="admin-system-orgs-create-submit"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="admin-system-orgs-status"]').text()).toContain('Organization created')
    expect(mockGet).toHaveBeenCalledTimes(2)
  })

  it('keeps the create dialog open and shows the error when the API rejects', async () => {
    mockPost.mockRejectedValueOnce(new Error("An organisation with slug 'acme' already exists"))

    const wrapper = mountView()
    await settle()

    await wrapper.find('[data-testid="admin-system-orgs-create"]').trigger('click')
    await nextTick()
    await wrapper.find('[data-testid="admin-system-orgs-create-name"]').setValue('Acme Clone')
    await wrapper.find('[data-testid="admin-system-orgs-create-slug"]').setValue('acme')
    await wrapper.find('[data-testid="admin-system-orgs-create-submit"]').trigger('click')
    await settle()

    const error = wrapper.find('[data-testid="admin-system-orgs-create-error"]')
    expect(error.exists()).toBe(true)
    expect(error.text()).toContain("An organisation with slug 'acme' already exists")
    expect(wrapper.find('[data-testid="admin-system-orgs-create-submit"]').exists()).toBe(true)
    expect(mockGet).toHaveBeenCalledTimes(1)
  })

  it('disables create until name and slug are filled', async () => {
    const wrapper = mountView()
    await settle()

    await wrapper.find('[data-testid="admin-system-orgs-create"]').trigger('click')
    await nextTick()

    const submit = wrapper.find('[data-testid="admin-system-orgs-create-submit"]')
    expect((submit.element as HTMLButtonElement).disabled).toBe(true)

    await wrapper.find('[data-testid="admin-system-orgs-create-name"]').setValue('Only Name')
    expect((submit.element as HTMLButtonElement).disabled).toBe(true)

    await wrapper.find('[data-testid="admin-system-orgs-create-slug"]').setValue('only-name')
    expect((submit.element as HTMLButtonElement).disabled).toBe(false)
  })
})

describe('AdminSystemOrgsView rename', () => {
  it('renames an organisation and reloads the list', async () => {
    mockPatch.mockResolvedValueOnce({ id: 'org-1', name: 'Acme Two', slug: 'acme-two' })

    const wrapper = mountView()
    await settle()

    await wrapper.find('[data-testid="admin-system-orgs-rename-org-1"]').trigger('click')
    await nextTick()

    const nameInput = wrapper.find('[data-testid="admin-system-orgs-rename-name"]')
    const slugInput = wrapper.find('[data-testid="admin-system-orgs-rename-slug"]')
    expect((nameInput.element as HTMLInputElement).value).toBe('Acme')
    expect((slugInput.element as HTMLInputElement).value).toBe('acme')

    await nameInput.setValue('Acme Two')
    await slugInput.setValue('acme-two')
    await wrapper.find('[data-testid="admin-system-orgs-rename-submit"]').trigger('click')
    await settle()

    expect(mockPatch).toHaveBeenCalledWith('/api/v1/admin/orgs/org-1', {
      name: 'Acme Two',
      slug: 'acme-two',
    })
    expect(wrapper.find('[data-testid="admin-system-orgs-rename-submit"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="admin-system-orgs-status"]').text()).toContain('Organization updated')
    expect(mockGet).toHaveBeenCalledTimes(2)
  })

  it('shows the slug conflict error inside the rename dialog', async () => {
    mockPatch.mockRejectedValueOnce(new Error("An organisation with slug 'beta' already exists"))

    const wrapper = mountView()
    await settle()

    await wrapper.find('[data-testid="admin-system-orgs-rename-org-1"]').trigger('click')
    await nextTick()
    await wrapper.find('[data-testid="admin-system-orgs-rename-slug"]').setValue('beta')
    await wrapper.find('[data-testid="admin-system-orgs-rename-submit"]').trigger('click')
    await settle()

    const error = wrapper.find('[data-testid="admin-system-orgs-rename-error"]')
    expect(error.exists()).toBe(true)
    expect(error.text()).toContain('beta')
    expect(wrapper.find('[data-testid="admin-system-orgs-rename-submit"]').exists()).toBe(true)
  })

  it('cancels the rename dialog without saving', async () => {
    const wrapper = mountView()
    await settle()

    await wrapper.find('[data-testid="admin-system-orgs-rename-org-1"]').trigger('click')
    await nextTick()
    await wrapper.find('[data-testid="admin-system-orgs-rename-cancel"]').trigger('click')
    await nextTick()

    expect(wrapper.find('[data-testid="admin-system-orgs-rename-submit"]').exists()).toBe(false)
    expect(mockPatch).not.toHaveBeenCalled()
  })
})

describe('AdminSystemOrgsView delete', () => {
  it('requires the typed slug before deleting an organisation', async () => {
    mockDelete.mockResolvedValueOnce(undefined)

    const wrapper = mountView()
    await settle()

    await wrapper.find('[data-testid="admin-system-orgs-delete-org-1"]').trigger('click')
    await nextTick()

    expect(wrapper.find('[data-testid="admin-system-orgs-delete-warning"]').text()).toContain('irreversible')
    expect(wrapper.find('[data-testid="admin-system-orgs-delete-slug-value"]').text()).toBe('acme')

    const submit = wrapper.find('[data-testid="admin-system-orgs-delete-submit"]')
    expect((submit.element as HTMLButtonElement).disabled).toBe(true)

    await wrapper.find('[data-testid="admin-system-orgs-delete-slug-input"]').setValue('acm')
    expect((submit.element as HTMLButtonElement).disabled).toBe(true)

    await wrapper.find('[data-testid="admin-system-orgs-delete-slug-input"]').setValue('acme')
    expect((submit.element as HTMLButtonElement).disabled).toBe(false)

    await submit.trigger('click')
    await settle()

    expect(mockDelete).toHaveBeenCalledWith('/api/v1/admin/orgs/org-1')
    expect(wrapper.find('[data-testid="admin-system-orgs-delete-submit"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="admin-system-orgs-status"]').text()).toContain('Organization deleted')
    expect(mockGet).toHaveBeenCalledTimes(2)
  })

  it('shows a delete failure and keeps the dialog open', async () => {
    mockDelete.mockRejectedValueOnce(new Error('You cannot delete the organisation you are signed in to'))

    const wrapper = mountView()
    await settle()

    await wrapper.find('[data-testid="admin-system-orgs-delete-org-1"]').trigger('click')
    await nextTick()
    await wrapper.find('[data-testid="admin-system-orgs-delete-slug-input"]').setValue('acme')
    await wrapper.find('[data-testid="admin-system-orgs-delete-submit"]').trigger('click')
    await settle()

    const error = wrapper.find('[data-testid="admin-system-orgs-delete-error"]')
    expect(error.exists()).toBe(true)
    expect(error.text()).toContain('cannot delete')
    expect(wrapper.find('[data-testid="admin-system-orgs-delete-submit"]').exists()).toBe(true)
  })

  it('cancels without deleting when the slug does not match', async () => {
    const wrapper = mountView()
    await settle()

    await wrapper.find('[data-testid="admin-system-orgs-delete-org-1"]').trigger('click')
    await nextTick()
    await wrapper.find('[data-testid="admin-system-orgs-delete-slug-input"]').setValue('beta')
    await wrapper.find('[data-testid="admin-system-orgs-delete-cancel"]').trigger('click')
    await nextTick()

    expect(wrapper.find('[data-testid="admin-system-orgs-delete-submit"]').exists()).toBe(false)
    expect(mockDelete).not.toHaveBeenCalled()
  })
})

describe('AdminSystemOrgsView members panel', () => {
  async function openMembersPanel(): Promise<ReturnType<typeof mountView>> {
    const wrapper = mountView()
    await settle()
    await wrapper.find('[data-testid="admin-system-orgs-members-org-1"]').trigger('click')
    await settle()
    return wrapper
  }

  it('loads and lists the organisation members', async () => {
    const wrapper = await openMembersPanel()

    expect(wrapper.find('[data-testid="admin-system-orgs-members-panel"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="admin-system-orgs-members-table"]').text()).toContain('admin@acme.test')
    expect(wrapper.find('[data-testid="admin-system-orgs-members-table"]').text()).toContain('Bob Runner')
    expect(mockGet).toHaveBeenCalledWith('/api/v1/admin/orgs/org-1/members?page=1&page_size=20')

    await wrapper.find('[data-testid="admin-system-orgs-members-close"]').trigger('click')
    await nextTick()
    expect(wrapper.find('[data-testid="admin-system-orgs-members-panel"]').exists()).toBe(false)
  })

  it('shows the members empty state and members load error retry', async () => {
    mockGet.mockImplementation((path: string) => {
      if (path === '/api/v1/admin/orgs') return Promise.resolve(cloneOrgs())
      if (path.includes('/members?')) return Promise.resolve({ items: [], total: 0, page: 1, page_size: 20 })
      return Promise.reject(new Error('unexpected'))
    })

    const wrapper = await openMembersPanel()
    expect(wrapper.find('[data-testid="admin-system-orgs-members-empty"]').exists()).toBe(true)

    mockGet.mockImplementation((path: string) => {
      if (path === '/api/v1/admin/orgs') return Promise.resolve(cloneOrgs())
      if (path.includes('/members?')) return Promise.reject(new Error('members down'))
      return Promise.reject(new Error('unexpected'))
    })
    await wrapper.find('[data-testid="admin-system-orgs-members-org-2"]').trigger('click')
    await settle()

    const error = wrapper.find('[data-testid="admin-system-orgs-members-load-error"]')
    expect(error.exists()).toBe(true)
    expect(error.text()).toContain('members down')

    mockGet.mockImplementation((path: string) => {
      if (path === '/api/v1/admin/orgs') return Promise.resolve(cloneOrgs())
      if (path.includes('/members?')) return Promise.resolve(cloneMembers())
      return Promise.reject(new Error('unexpected'))
    })
    await error.find('[data-testid="error-alert-retry"]').trigger('click')
    await settle()

    expect(wrapper.find('[data-testid="admin-system-orgs-members-table"]').exists()).toBe(true)
  })

  it('changes a member role inline', async () => {
    mockPut.mockResolvedValueOnce({
      account_id: 'acct-2',
      email: 'bob@acme.test',
      display_name: 'Bob Runner',
      role: 'operator',
      is_active: true,
    })

    const wrapper = await openMembersPanel()
    await wrapper.find('[data-testid="admin-system-orgs-member-role-acct-2"]').setValue('operator')
    await settle()

    expect(mockPut).toHaveBeenCalledWith('/api/v1/admin/orgs/org-1/members/acct-2', { role: 'operator' })
    expect(wrapper.find('[data-testid="admin-system-orgs-members-action-status"]').text()).toContain('Member role updated')
  })

  it('reverts the role select and shows the last-admin refusal', async () => {
    mockPut.mockRejectedValueOnce(new Error('Cannot remove the last admin. Promote another user to admin first.'))

    const wrapper = await openMembersPanel()
    const select = wrapper.find('[data-testid="admin-system-orgs-member-role-acct-1"]')
    await select.setValue('viewer')
    await settle()

    const error = wrapper.find('[data-testid="admin-system-orgs-members-action-error"]')
    expect(error.exists()).toBe(true)
    expect(error.text()).toContain('last admin')
    expect((select.element as HTMLSelectElement).value).toBe('admin')
  })

  it('removes a member and refreshes the org counts', async () => {
    mockDelete.mockResolvedValueOnce(undefined)

    const wrapper = await openMembersPanel()
    await wrapper.find('[data-testid="admin-system-orgs-member-remove-acct-2"]').trigger('click')
    await settle()

    expect(mockDelete).toHaveBeenCalledWith('/api/v1/admin/orgs/org-1/members/acct-2')
    expect(wrapper.find('[data-testid="admin-system-orgs-members-action-status"]').text()).toContain('Member removed')
    expect(mockGet).toHaveBeenCalledWith('/api/v1/admin/orgs/org-1/members?page=1&page_size=20')
    // Parent reloads the org list so the member_count column updates.
    expect(mockGet).toHaveBeenCalledWith('/api/v1/admin/orgs')
  })

  it('adds a member through the existing provision endpoint', async () => {
    mockPost.mockResolvedValueOnce({ id: 'acct-3' })

    const wrapper = await openMembersPanel()
    await wrapper.find('[data-testid="admin-system-orgs-members-add"]').trigger('click')
    await nextTick()

    const submit = wrapper.find('[data-testid="admin-system-orgs-add-member-submit"]')
    expect((submit.element as HTMLButtonElement).disabled).toBe(true)

    await wrapper.find('[data-testid="admin-system-orgs-add-member-email"]').setValue('carol@acme.test')
    await wrapper.find('[data-testid="admin-system-orgs-add-member-display-name"]').setValue('Carol New')
    await wrapper.find('[data-testid="admin-system-orgs-add-member-password"]').setValue('Sup3rSecret!')
    await wrapper.find('[data-testid="admin-system-orgs-add-member-role"]').setValue('operator')

    expect((submit.element as HTMLButtonElement).disabled).toBe(false)
    await submit.trigger('click')
    await settle()

    expect(mockPost).toHaveBeenCalledWith('/api/v1/admin/orgs/org-1/users', {
      email: 'carol@acme.test',
      display_name: 'Carol New',
      password: 'Sup3rSecret!',
      org_role: 'operator',
    })
    expect(wrapper.find('[data-testid="admin-system-orgs-add-member-submit"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="admin-system-orgs-members-action-status"]').text()).toContain('User added')
    expect(mockGet).toHaveBeenCalledWith('/api/v1/admin/orgs')
  })

  it('shows the provision error (e.g. cross-tenant email conflict) in the add-user dialog', async () => {
    mockPost.mockRejectedValueOnce(
      new Error('A user with this email already exists in this organisation'),
    )

    const wrapper = await openMembersPanel()
    await wrapper.find('[data-testid="admin-system-orgs-members-add"]').trigger('click')
    await nextTick()
    await wrapper.find('[data-testid="admin-system-orgs-add-member-email"]').setValue('taken@acme.test')
    await wrapper.find('[data-testid="admin-system-orgs-add-member-display-name"]').setValue('Taken User')
    await wrapper.find('[data-testid="admin-system-orgs-add-member-password"]').setValue('Sup3rSecret!')
    await wrapper.find('[data-testid="admin-system-orgs-add-member-submit"]').trigger('click')
    await settle()

    const error = wrapper.find('[data-testid="admin-system-orgs-add-member-error"]')
    expect(error.exists()).toBe(true)
    expect(error.text()).toContain('already exists')
    expect(wrapper.find('[data-testid="admin-system-orgs-add-member-submit"]').exists()).toBe(true)
  })
})
