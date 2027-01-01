import { beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { defineComponent, nextTick } from 'vue'

const { mockGet, mockPost, mockPatch, mockPut, mockDelete } = vi.hoisted(() => ({
  mockGet: vi.fn(),
  mockPost: vi.fn(),
  mockPatch: vi.fn(),
  mockPut: vi.fn(),
  mockDelete: vi.fn(),
}))

vi.mock('../lib/api/client', () => ({
  api: {
    GET: mockGet,
    POST: mockPost,
    PATCH: mockPatch,
    PUT: mockPut,
    DELETE: mockDelete,
  },
}))

import AdminSystemOrgsView from '../views/AdminSystemOrgsView.vue'
import FormDialog from '../components/shared/FormDialog.vue'
import AppSelect from '../components/shared/AppSelect.vue'
import { orgErrorMessage } from '../components/admin/orgs/types'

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
      deactivated_at: null,
    },
    {
      account_id: 'acct-2',
      email: 'bob@acme.test',
      display_name: 'Bob Runner',
      role: 'runner',
      is_active: true,
      deactivated_at: null,
    },
    {
      account_id: 'acct-3',
      email: 'dee@acme.test',
      display_name: 'Dee Removed',
      role: 'viewer',
      is_active: false,
      deactivated_at: '2026-02-01T00:00:00Z',
    },
    {
      account_id: 'acct-4',
      email: null,
      display_name: 'No Mail User',
      role: 'viewer',
      is_active: true,
      deactivated_at: null,
    },
  ],
  total: 4,
  page: 1,
  page_size: 20,
}

const VIEW_PAGE_SIZE = 10

interface OrgsPageResponse {
  data: {
    items: OrgFixture[]
    total: number
    page: number
    page_size: number
  }
}

function orgsPage(items: OrgFixture[], total = items.length, page = 1): OrgsPageResponse {
  return { data: { items, total, page, page_size: VIEW_PAGE_SIZE } }
}

function cloneOrgs(): OrgFixture[] {
  return ORGS.map((org) => ({ ...org }))
}

function cloneMembers(): typeof MEMBERS_RESPONSE {
  return { ...MEMBERS_RESPONSE, items: MEMBERS_RESPONSE.items.map((item) => ({ ...item })) }
}

const DialogStub = defineComponent({
  props: { visible: { type: Boolean, default: true } },
  emits: ['update:visible'],
  template:
    '<div v-if="visible" class="p-dialog"><button type="button" data-dialog-close @click="$emit(\'update:visible\', false)">close</button><slot name="header" /><slot /><slot name="footer" /></div>',
})

const SelectStub = defineComponent({
  props: {
    modelValue: { type: [String, Number], default: '' },
    options: { type: Array, default: () => [] },
    optionLabel: { type: String, default: '' },
    optionValue: { type: String, default: '' },
  },
  emits: ['update:modelValue'],
  methods: {
    onChange(event: Event) {
      this.$emit('update:modelValue', (event.target as HTMLSelectElement).value)
    },
  },
  template:
    '<select :value="modelValue" @change="onChange"><option v-for="option in options" :key="option.value" :value="option.value">{{ option.label }}</option></select>',
})

function mountView() {
  return mount(AdminSystemOrgsView, {
    global: {
      stubs: {
        Dialog: DialogStub,
        Select: SelectStub,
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
  mockGet.mockImplementation((url: string, options?: { params?: { path?: { org_id?: string } } }) => {
    if (url === '/api/v1/admin/orgs') {
      return Promise.resolve(orgsPage(cloneOrgs()))
    }
    if (url === '/api/v1/admin/orgs/{org_id}/members' && options?.params?.path?.org_id) {
      return Promise.resolve({ data: cloneMembers() })
    }
    return Promise.reject(new Error(`unexpected GET ${url}`))
  })
})

describe('orgErrorMessage', () => {
  it('prefers an Error message and falls back otherwise', () => {
    expect(orgErrorMessage(new Error('boom'), 'fallback')).toBe('boom')
    expect(orgErrorMessage(new Error(''), 'fallback')).toBe('fallback')
    expect(orgErrorMessage('bad', 'fallback')).toBe('fallback')
  })
})

describe('AdminSystemOrgsView list', () => {
  it('shows the loading state then the organisation table', async () => {
    let resolveOrgs: (value: OrgsPageResponse) => void = () => {}
    mockGet.mockImplementationOnce(
      () =>
        new Promise<OrgsPageResponse>((resolve) => {
          resolveOrgs = resolve
        }),
    )

    const wrapper = mountView()
    await nextTick()
    expect(wrapper.find('[data-testid="admin-system-orgs-loading"]').exists()).toBe(true)

    resolveOrgs(orgsPage(cloneOrgs()))
    await settle()

    expect(wrapper.find('[data-testid="admin-system-orgs-loading"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="admin-system-orgs-table"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="admin-system-orgs-row-org-1"]').text()).toContain('Acme')
    expect(wrapper.find('[data-testid="admin-system-orgs-row-org-1"]').text()).toContain('acme')
    expect(wrapper.find('[data-testid="admin-system-orgs-row-org-1"]').text()).toContain('team')
    expect(wrapper.find('[data-testid="admin-system-orgs-row-org-2"]').text()).toContain('Beta')
    expect(mockGet).toHaveBeenCalledWith('/api/v1/admin/orgs', {
      params: { query: { page: 1, page_size: VIEW_PAGE_SIZE } },
    })
  })

  it('shows the error state and retries the list fetch', async () => {
    mockGet.mockResolvedValueOnce({ error: { detail: 'Database unavailable' } })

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
    mockGet.mockResolvedValueOnce(orgsPage([]))

    const wrapper = mountView()
    await settle()

    expect(wrapper.find('[data-testid="admin-system-orgs-empty"]').exists()).toBe(true)
    expect(wrapper.text()).toContain('No organizations yet')
    expect(wrapper.find('[data-testid="admin-system-orgs-table"]').exists()).toBe(false)
  })

  it('paginates the organisation table against the server', async () => {
    const manyOrgs: OrgFixture[] = Array.from({ length: 11 }, (_, index) => ({
      id: `org-${index + 1}`,
      name: `Org ${index + 1}`,
      slug: `org-${index + 1}`,
      plan_id: null,
      status: 'active',
      created_at: '2026-01-01T00:00:00Z',
      member_count: index,
    }))
    mockGet.mockImplementation((url: string, options?: { params?: { query?: { page?: number } } }) => {
      if (url !== '/api/v1/admin/orgs') return Promise.reject(new Error(`unexpected GET ${url}`))
      const requestedPage = options?.params?.query?.page ?? 1
      const start = (requestedPage - 1) * VIEW_PAGE_SIZE
      return Promise.resolve(orgsPage(manyOrgs.slice(start, start + VIEW_PAGE_SIZE), manyOrgs.length, requestedPage))
    })

    const wrapper = mountView()
    await settle()

    expect(wrapper.find('[data-testid="admin-system-orgs-page-status"]').text()).toContain('Page 1 of 2')
    expect(wrapper.find('[data-testid="admin-system-orgs-row-org-11"]').exists()).toBe(false)

    await wrapper.find('[data-testid="admin-system-orgs-next"]').trigger('click')
    await settle()

    expect(mockGet).toHaveBeenCalledWith('/api/v1/admin/orgs', {
      params: { query: { page: 2, page_size: VIEW_PAGE_SIZE } },
    })
    expect(wrapper.find('[data-testid="admin-system-orgs-page-status"]').text()).toContain('Page 2 of 2')
    expect(wrapper.find('[data-testid="admin-system-orgs-row-org-11"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="admin-system-orgs-row-org-1"]').exists()).toBe(false)

    await wrapper.find('[data-testid="admin-system-orgs-prev"]').trigger('click')
    await settle()

    expect(wrapper.find('[data-testid="admin-system-orgs-page-status"]').text()).toContain('Page 1 of 2')
    expect(wrapper.find('[data-testid="admin-system-orgs-row-org-1"]').exists()).toBe(true)
  })

  it('clamps the page when the last page empties', async () => {
    const manyOrgs: OrgFixture[] = Array.from({ length: 11 }, (_, index) => ({
      id: `org-${index + 1}`,
      name: `Org ${index + 1}`,
      slug: `org-${index + 1}`,
      plan_id: null,
      status: 'active',
      created_at: '2026-01-01T00:00:00Z',
      member_count: index,
    }))
    let currentOrgs = manyOrgs
    mockGet.mockImplementation((url: string, options?: { params?: { query?: { page?: number } } }) => {
      if (url !== '/api/v1/admin/orgs') return Promise.reject(new Error(`unexpected GET ${url}`))
      const requestedPage = options?.params?.query?.page ?? 1
      const start = (requestedPage - 1) * VIEW_PAGE_SIZE
      return Promise.resolve(
        orgsPage(currentOrgs.slice(start, start + VIEW_PAGE_SIZE), currentOrgs.length, requestedPage),
      )
    })
    mockDelete.mockImplementationOnce(() => {
      currentOrgs = manyOrgs.slice(0, 10)
      return Promise.resolve({})
    })

    const wrapper = mountView()
    await settle()
    await wrapper.find('[data-testid="admin-system-orgs-next"]').trigger('click')
    await settle()

    await wrapper.find('[data-testid="admin-system-orgs-delete-org-11"]').trigger('click')
    await nextTick()
    await wrapper.find('[data-testid="admin-system-orgs-delete-slug-input"]').setValue('org-11')
    await wrapper.find('[data-testid="admin-system-orgs-delete-submit"]').trigger('click')
    await settle()

    expect(wrapper.find('[data-testid="admin-system-orgs-page-status"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="admin-system-orgs-row-org-1"]').exists()).toBe(true)
  })

  it('ignores a stale organisations load that resolves after a newer request', async () => {
    let resolveFirst: (value: OrgsPageResponse) => void = () => {}
    let firstCall = true
    mockGet.mockImplementation((url: string) => {
      if (url !== '/api/v1/admin/orgs') return Promise.reject(new Error(`unexpected GET ${url}`))
      if (firstCall) {
        firstCall = false
        return new Promise<OrgsPageResponse>((resolve) => {
          resolveFirst = resolve
        })
      }
      return Promise.resolve(orgsPage(cloneOrgs()))
    })
    mockPost.mockResolvedValueOnce({ data: { id: 'org-3' } })

    const wrapper = mountView()
    await nextTick()
    await wrapper.find('[data-testid="admin-system-orgs-create"]').trigger('click')
    await nextTick()
    await wrapper.find('[data-testid="admin-system-orgs-create-name"]').setValue('Gamma')
    await wrapper.find('[data-testid="admin-system-orgs-create-slug"]').setValue('gamma')
    await wrapper.find('[data-testid="admin-system-orgs-create-submit"]').trigger('click')
    await settle()
    expect(wrapper.find('[data-testid="admin-system-orgs-row-org-1"]').exists()).toBe(true)

    resolveFirst(orgsPage([]))
    await settle()

    expect(wrapper.find('[data-testid="admin-system-orgs-row-org-1"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="admin-system-orgs-empty"]').exists()).toBe(false)
  })

  it('ignores a stale organisations load error that arrives after a newer request', async () => {
    let resolveFirst: (value: { error: { detail: string } }) => void = () => {}
    let firstCall = true
    mockGet.mockImplementation((url: string) => {
      if (url !== '/api/v1/admin/orgs') return Promise.reject(new Error(`unexpected GET ${url}`))
      if (firstCall) {
        firstCall = false
        return new Promise<{ error: { detail: string } }>((resolve) => {
          resolveFirst = resolve
        })
      }
      return Promise.resolve(orgsPage(cloneOrgs()))
    })
    mockPost.mockResolvedValueOnce({ data: { id: 'org-3' } })

    const wrapper = mountView()
    await nextTick()
    await wrapper.find('[data-testid="admin-system-orgs-create"]').trigger('click')
    await nextTick()
    await wrapper.find('[data-testid="admin-system-orgs-create-name"]').setValue('Gamma')
    await wrapper.find('[data-testid="admin-system-orgs-create-slug"]').setValue('gamma')
    await wrapper.find('[data-testid="admin-system-orgs-create-submit"]').trigger('click')
    await settle()
    expect(wrapper.find('[data-testid="admin-system-orgs-table"]').exists()).toBe(true)

    resolveFirst({ error: { detail: 'stale failure' } })
    await settle()

    expect(wrapper.find('[data-testid="admin-system-orgs-load-error"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="admin-system-orgs-table"]').exists()).toBe(true)
  })
})

describe('AdminSystemOrgsView create', () => {
  it('creates an organisation from the dialog and reloads the list', async () => {
    mockPost.mockResolvedValueOnce({ data: { id: 'org-3' } })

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
      body: { name: 'Gamma', slug: 'gamma', plan_id: 'enterprise' },
    })
    expect(wrapper.find('[data-testid="admin-system-orgs-create-submit"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="admin-system-orgs-status"]').text()).toContain('Organization created')
    expect(mockGet).toHaveBeenCalledTimes(2)
  })

  it('keeps the create dialog open and shows the error when the API rejects', async () => {
    mockPost.mockResolvedValueOnce({ error: { detail: "An organisation with slug 'acme' already exists" } })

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

  it('closes the create dialog on cancel without posting', async () => {
    const wrapper = mountView()
    await settle()

    await wrapper.find('[data-testid="admin-system-orgs-create"]').trigger('click')
    await nextTick()
    await wrapper.find('[data-testid="admin-system-orgs-create-cancel"]').trigger('click')
    await nextTick()

    expect(wrapper.find('[data-testid="admin-system-orgs-create-submit"]').exists()).toBe(false)
    expect(mockPost).not.toHaveBeenCalled()
  })

  it('closes the create dialog from the dialog close control', async () => {
    const wrapper = mountView()
    await settle()

    await wrapper.find('[data-testid="admin-system-orgs-create"]').trigger('click')
    await nextTick()
    await wrapper.find('[data-dialog-close]').trigger('click')
    await nextTick()

    expect(wrapper.find('[data-testid="admin-system-orgs-create-submit"]').exists()).toBe(false)
  })

  it('disables cancel while the create request is in flight', async () => {
    let resolvePost: (value: { data: object }) => void = () => {}
    mockPost.mockImplementationOnce(
      () =>
        new Promise<{ data: object }>((resolve) => {
          resolvePost = resolve
        }),
    )

    const wrapper = mountView()
    await settle()

    await wrapper.find('[data-testid="admin-system-orgs-create"]').trigger('click')
    await nextTick()
    await wrapper.find('[data-testid="admin-system-orgs-create-name"]').setValue('Gamma')
    await wrapper.find('[data-testid="admin-system-orgs-create-slug"]').setValue('gamma')
    await wrapper.find('[data-testid="admin-system-orgs-create-submit"]').trigger('click')
    await nextTick()

    const cancel = wrapper.find('[data-testid="admin-system-orgs-create-cancel"]')
    expect((cancel.element as HTMLButtonElement).disabled).toBe(true)

    await wrapper.find('[data-dialog-close]').trigger('click')
    const formDialog = wrapper.findComponent(FormDialog)
    formDialog.vm.$emit('update:open', false)
    formDialog.vm.$emit('confirm')
    await nextTick()
    expect(wrapper.find('[data-testid="admin-system-orgs-create-submit"]').exists()).toBe(true)
    expect(mockPost).toHaveBeenCalledTimes(1)

    resolvePost({ data: { id: 'org-3' } })
    await settle()
    expect(wrapper.find('[data-testid="admin-system-orgs-create-submit"]').exists()).toBe(false)
  })
})

describe('AdminSystemOrgsView rename', () => {
  it('renames an organisation and reloads the list', async () => {
    mockPatch.mockResolvedValueOnce({ data: { id: 'org-1', name: 'Acme Two', slug: 'acme-two' } })

    const wrapper = mountView()
    await settle()

    await wrapper.find('[data-testid="admin-system-orgs-rename-org-1"]').trigger('click')
    await nextTick()

    const nameInput = wrapper.find('[data-testid="admin-system-orgs-rename-name"]')
    const slugInput = wrapper.find('[data-testid="admin-system-orgs-rename-slug"]')
    expect((nameInput.element as HTMLInputElement).value).toBe('Acme')
    expect((slugInput.element as HTMLInputElement).value).toBe('acme')
    expect((wrapper.find('[data-testid="admin-system-orgs-rename-submit"]').element as HTMLButtonElement).disabled).toBe(true)

    await nameInput.setValue('Acme Two')
    await slugInput.setValue('acme-two')
    await wrapper.find('[data-testid="admin-system-orgs-rename-submit"]').trigger('click')
    await settle()

    expect(mockPatch).toHaveBeenCalledWith('/api/v1/admin/orgs/{org_id}', {
      params: { path: { org_id: 'org-1' } },
      body: { name: 'Acme Two', slug: 'acme-two' },
    })
    expect(wrapper.find('[data-testid="admin-system-orgs-rename-submit"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="admin-system-orgs-status"]').text()).toContain('Organization updated')
    expect(mockGet).toHaveBeenCalledTimes(2)
  })

  it('shows the slug conflict error inside the rename dialog', async () => {
    mockPatch.mockResolvedValueOnce({ error: { detail: "An organisation with slug 'beta' already exists" } })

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

  it('keeps save disabled while a changed field is blank', async () => {
    const wrapper = mountView()
    await settle()

    await wrapper.find('[data-testid="admin-system-orgs-rename-org-1"]').trigger('click')
    await nextTick()
    await wrapper.find('[data-testid="admin-system-orgs-rename-name"]').setValue('')

    const submit = wrapper.find('[data-testid="admin-system-orgs-rename-submit"]')
    expect((submit.element as HTMLButtonElement).disabled).toBe(true)

    await wrapper.find('[data-testid="admin-system-orgs-rename-slug"]').setValue('acme-two')
    expect((submit.element as HTMLButtonElement).disabled).toBe(true)
  })

  it('sends only the changed slug when the name is unchanged', async () => {
    mockPatch.mockResolvedValueOnce({ data: { id: 'org-1' } })

    const wrapper = mountView()
    await settle()

    await wrapper.find('[data-testid="admin-system-orgs-rename-org-1"]').trigger('click')
    await nextTick()
    await wrapper.find('[data-testid="admin-system-orgs-rename-slug"]').setValue('acme-two')
    await wrapper.find('[data-testid="admin-system-orgs-rename-submit"]').trigger('click')
    await settle()

    expect(mockPatch).toHaveBeenCalledWith('/api/v1/admin/orgs/{org_id}', {
      params: { path: { org_id: 'org-1' } },
      body: { name: undefined, slug: 'acme-two' },
    })
  })

  it('keeps save disabled when the slug is cleared', async () => {
    const wrapper = mountView()
    await settle()

    await wrapper.find('[data-testid="admin-system-orgs-rename-org-1"]').trigger('click')
    await nextTick()
    await wrapper.find('[data-testid="admin-system-orgs-rename-slug"]').setValue('')

    expect(
      (wrapper.find('[data-testid="admin-system-orgs-rename-submit"]').element as HTMLButtonElement).disabled,
    ).toBe(true)
  })

  it('ignores close and confirm while the rename request is in flight', async () => {
    let resolvePatch: (value: { error: { detail: string } }) => void = () => {}
    mockPatch.mockImplementationOnce(
      () =>
        new Promise<{ error: { detail: string } }>((resolve) => {
          resolvePatch = resolve
        }),
    )

    const wrapper = mountView()
    await settle()

    await wrapper.find('[data-testid="admin-system-orgs-rename-org-1"]').trigger('click')
    await nextTick()
    await wrapper.find('[data-testid="admin-system-orgs-rename-name"]').setValue('Acme Two')
    await wrapper.find('[data-testid="admin-system-orgs-rename-submit"]').trigger('click')
    await nextTick()

    const formDialog = wrapper.findComponent(FormDialog)
    formDialog.vm.$emit('update:open', false)
    formDialog.vm.$emit('confirm')
    await nextTick()
    expect(wrapper.find('[data-testid="admin-system-orgs-rename-submit"]').exists()).toBe(true)
    expect(mockPatch).toHaveBeenCalledTimes(1)

    resolvePatch({ error: { detail: 'conflict' } })
    await settle()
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
    mockDelete.mockResolvedValueOnce({})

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

    expect(mockDelete).toHaveBeenCalledWith('/api/v1/admin/orgs/{org_id}', {
      params: { path: { org_id: 'org-1' } },
    })
    expect(wrapper.find('[data-testid="admin-system-orgs-delete-submit"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="admin-system-orgs-status"]').text()).toContain('Organization deleted')
    expect(mockGet).toHaveBeenCalledTimes(2)
  })

  it('shows a delete failure and keeps the dialog open', async () => {
    mockDelete.mockResolvedValueOnce({ error: { detail: 'You cannot delete the organisation you are signed in to' } })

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

  it('ignores close and confirm while the delete request is in flight', async () => {
    let resolveDelete: (value: object) => void = () => {}
    mockDelete.mockImplementationOnce(
      () =>
        new Promise<object>((resolve) => {
          resolveDelete = resolve
        }),
    )

    const wrapper = mountView()
    await settle()

    await wrapper.find('[data-testid="admin-system-orgs-delete-org-1"]').trigger('click')
    await nextTick()
    await wrapper.find('[data-testid="admin-system-orgs-delete-slug-input"]').setValue('acme')
    await wrapper.find('[data-testid="admin-system-orgs-delete-submit"]').trigger('click')
    await nextTick()

    const formDialog = wrapper.findComponent(FormDialog)
    formDialog.vm.$emit('update:open', false)
    formDialog.vm.$emit('confirm')
    await nextTick()
    expect(wrapper.find('[data-testid="admin-system-orgs-delete-submit"]').exists()).toBe(true)
    expect(mockDelete).toHaveBeenCalledTimes(1)

    resolveDelete({})
    await settle()
  })

  it('closes the members panel when its organisation is deleted', async () => {
    mockDelete.mockResolvedValueOnce({})

    const wrapper = mountView()
    await settle()
    await wrapper.find('[data-testid="admin-system-orgs-members-org-1"]').trigger('click')
    await settle()
    expect(wrapper.find('[data-testid="admin-system-orgs-members-panel"]').exists()).toBe(true)
    mockGet.mockResolvedValueOnce(orgsPage(cloneOrgs().slice(1)))

    await wrapper.find('[data-testid="admin-system-orgs-delete-org-1"]').trigger('click')
    await nextTick()
    await wrapper.find('[data-testid="admin-system-orgs-delete-slug-input"]').setValue('acme')
    await wrapper.find('[data-testid="admin-system-orgs-delete-submit"]').trigger('click')
    await settle()

    expect(wrapper.find('[data-testid="admin-system-orgs-members-panel"]').exists()).toBe(false)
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
    expect(wrapper.find('[data-testid="admin-system-orgs-members-table"]').text()).toContain('Inactive')
    expect(wrapper.find('[data-testid="admin-system-orgs-member-acct-4"]').text()).toContain('—')
    expect(mockGet).toHaveBeenCalledWith('/api/v1/admin/orgs/{org_id}/members', {
      params: { path: { org_id: 'org-1' }, query: { page: 1, page_size: 20 } },
    })

    await wrapper.find('[data-testid="admin-system-orgs-members-close"]').trigger('click')
    await nextTick()
    expect(wrapper.find('[data-testid="admin-system-orgs-members-panel"]').exists()).toBe(false)
  })

  it('gates member actions on the membership tombstone not is_active', async () => {
    mockGet.mockImplementation((url: string) => {
      if (url === '/api/v1/admin/orgs') return Promise.resolve(orgsPage(cloneOrgs()))
      return Promise.resolve({
        data: {
          items: [
            {
              account_id: 'acct-off',
              email: 'off@acme.test',
              display_name: 'Off Account',
              role: 'viewer',
              is_active: false,
              deactivated_at: null,
            },
            {
              account_id: 'acct-tomb',
              email: 'tomb@acme.test',
              display_name: 'Tombstoned Member',
              role: 'runner',
              is_active: false,
              deactivated_at: '2026-02-01T00:00:00Z',
            },
          ],
          total: 2,
          page: 1,
          page_size: 20,
        },
      })
    })

    const wrapper = await openMembersPanel()

    const liveSelect = wrapper.find('[data-testid="admin-system-orgs-member-role-acct-off"]')
    expect((liveSelect.element as HTMLSelectElement).disabled).toBe(false)
    expect(wrapper.find('[data-testid="admin-system-orgs-member-remove-acct-off"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="admin-system-orgs-member-restore-acct-off"]').exists()).toBe(false)

    const tombSelect = wrapper.find('[data-testid="admin-system-orgs-member-role-acct-tomb"]')
    expect((tombSelect.element as HTMLSelectElement).disabled).toBe(true)
    expect(wrapper.find('[data-testid="admin-system-orgs-member-remove-acct-tomb"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="admin-system-orgs-member-restore-acct-tomb"]').exists()).toBe(true)
  })

  it('marks SCIM-managed members and disables remove and restore', async () => {
    mockGet.mockImplementation((url: string) => {
      if (url === '/api/v1/admin/orgs') return Promise.resolve(orgsPage(cloneOrgs()))
      return Promise.resolve({
        data: {
          items: [
            {
              account_id: 'acct-scim',
              email: 'scim@acme.test',
              display_name: 'Scim Member',
              role: 'runner',
              is_active: true,
              deactivated_at: null,
              scim_managed: true,
            },
            {
              account_id: 'acct-scim-tomb',
              email: 'scim-tomb@acme.test',
              display_name: 'Scim Tomb',
              role: 'runner',
              is_active: false,
              deactivated_at: '2026-02-01T00:00:00Z',
              scim_managed: true,
            },
            {
              account_id: 'acct-plain',
              email: 'plain@acme.test',
              display_name: 'Plain Member',
              role: 'runner',
              is_active: true,
              deactivated_at: null,
              scim_managed: false,
            },
          ],
          total: 3,
          page: 1,
          page_size: 20,
        },
      })
    })

    const wrapper = await openMembersPanel()

    expect(wrapper.find('[data-testid="admin-system-orgs-member-scim-managed-acct-scim"]').text()).toBe('Managed by SCIM')
    expect(wrapper.find('[data-testid="admin-system-orgs-member-scim-managed-acct-scim-tomb"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="admin-system-orgs-member-scim-managed-acct-plain"]').exists()).toBe(false)
    expect((wrapper.find('[data-testid="admin-system-orgs-member-remove-acct-scim"]').element as HTMLButtonElement).disabled).toBe(true)
    expect((wrapper.find('[data-testid="admin-system-orgs-member-restore-acct-scim-tomb"]').element as HTMLButtonElement).disabled).toBe(true)
    expect((wrapper.find('[data-testid="admin-system-orgs-member-remove-acct-plain"]').element as HTMLButtonElement).disabled).toBe(false)
  })

  it('shows the members empty state and members load error retry', async () => {
    mockGet.mockImplementation((url: string, options?: { params?: { path?: { org_id?: string } } }) => {
      if (url === '/api/v1/admin/orgs') return Promise.resolve(orgsPage(cloneOrgs()))
      if (url === '/api/v1/admin/orgs/{org_id}/members' && options?.params?.path?.org_id) {
        return Promise.resolve({ data: { items: [], total: 0, page: 1, page_size: 20 } })
      }
      return Promise.reject(new Error('unexpected'))
    })

    const wrapper = await openMembersPanel()
    expect(wrapper.find('[data-testid="admin-system-orgs-members-empty"]').exists()).toBe(true)

    mockGet.mockImplementation((url: string) => {
      if (url === '/api/v1/admin/orgs') return Promise.resolve(orgsPage(cloneOrgs()))
      return Promise.resolve({ error: { detail: 'members down' } })
    })
    await wrapper.find('[data-testid="admin-system-orgs-members-org-2"]').trigger('click')
    await settle()

    const error = wrapper.find('[data-testid="admin-system-orgs-members-load-error"]')
    expect(error.exists()).toBe(true)
    expect(error.text()).toContain('members down')

    mockGet.mockImplementation((url: string) => {
      if (url === '/api/v1/admin/orgs') return Promise.resolve(orgsPage(cloneOrgs()))
      return Promise.resolve({ data: cloneMembers() })
    })
    await error.find('[data-testid="error-alert-retry"]').trigger('click')
    await settle()

    expect(wrapper.find('[data-testid="admin-system-orgs-members-table"]').exists()).toBe(true)
  })

  it('changes a member role inline', async () => {
    mockPut.mockResolvedValueOnce({
      data: {
        account_id: 'acct-2',
        email: 'bob@acme.test',
        display_name: 'Bob Runner',
        role: 'operator',
        is_active: true,
        deactivated_at: null,
      },
    })

    const wrapper = await openMembersPanel()
    await wrapper.find('[data-testid="admin-system-orgs-member-role-acct-2"]').setValue('operator')
    await settle()

    expect(mockPut).toHaveBeenCalledWith('/api/v1/admin/orgs/{org_id}/members/{account_id}', {
      params: { path: { org_id: 'org-1', account_id: 'acct-2' } },
      body: { role: 'operator' },
    })
    expect(wrapper.find('[data-testid="admin-system-orgs-members-action-status"]').text()).toContain('Member role updated')
  })

  it('reverts the role select and shows the last-admin refusal', async () => {
    let resolvePut: (value: { error: { detail: string } }) => void = () => {}
    mockPut.mockImplementationOnce(
      () =>
        new Promise<{ error: { detail: string } }>((resolve) => {
          resolvePut = resolve
        }),
    )

    const wrapper = await openMembersPanel()
    const select = wrapper.find('[data-testid="admin-system-orgs-member-role-acct-1"]')
    await select.setValue('viewer')
    await nextTick()
    expect((select.element as HTMLSelectElement).value).toBe('viewer')

    resolvePut({
      error: { detail: 'Cannot remove the last admin. Promote another user to admin first.' },
    })
    await settle()

    const error = wrapper.find('[data-testid="admin-system-orgs-members-action-error"]')
    expect(error.exists()).toBe(true)
    expect(error.text()).toContain('last admin')
    expect((wrapper.find('[data-testid="admin-system-orgs-member-role-acct-1"]').element as HTMLSelectElement).value).toBe(
      'admin',
    )
  })

  it('rolls back a failed role change while a concurrent change on another member succeeds', async () => {
    let resolveFirst: (value: { error: { detail: string } }) => void = () => {}
    let resolveSecond: (value: { data: object }) => void = () => {}
    mockPut
      .mockImplementationOnce(
        () =>
          new Promise<{ error: { detail: string } }>((resolve) => {
            resolveFirst = resolve
          }),
      )
      .mockImplementationOnce(
        () =>
          new Promise<{ data: object }>((resolve) => {
            resolveSecond = resolve
          }),
      )

    const wrapper = await openMembersPanel()
    await wrapper.find('[data-testid="admin-system-orgs-member-role-acct-1"]').setValue('viewer')
    await nextTick()
    await wrapper.find('[data-testid="admin-system-orgs-member-role-acct-2"]').setValue('operator')
    await nextTick()

    resolveSecond({ data: { ...MEMBERS_RESPONSE.items[1], role: 'operator' } })
    await settle()
    resolveFirst({
      error: { detail: 'Cannot remove the last admin. Promote another user to admin first.' },
    })
    await settle()

    expect((wrapper.find('[data-testid="admin-system-orgs-member-role-acct-2"]').element as HTMLSelectElement).value).toBe(
      'operator',
    )
    expect((wrapper.find('[data-testid="admin-system-orgs-member-role-acct-1"]').element as HTMLSelectElement).value).toBe(
      'admin',
    )
    const error = wrapper.find('[data-testid="admin-system-orgs-members-action-error"]')
    expect(error.exists()).toBe(true)
    expect(error.text()).toContain('last admin')
  })

  it('completes a member removal while another member mutation is in flight', async () => {
    let resolveDelete: (value: object) => void = () => {}
    let resolvePut: (value: { data: object }) => void = () => {}
    mockDelete.mockImplementationOnce(
      () =>
        new Promise<object>((resolve) => {
          resolveDelete = resolve
        }),
    )
    mockPut.mockImplementationOnce(
      () =>
        new Promise<{ data: object }>((resolve) => {
          resolvePut = resolve
        }),
    )

    const wrapper = await openMembersPanel()
    await wrapper.find('[data-testid="admin-system-orgs-member-remove-acct-2"]').trigger('click')
    await nextTick()
    await wrapper.find('[data-testid="admin-system-orgs-member-remove-confirm-acct-2"]').trigger('click')
    await nextTick()
    await wrapper.find('[data-testid="admin-system-orgs-member-role-acct-1"]').setValue('viewer')
    await nextTick()

    resolveDelete({})
    await settle()

    expect(wrapper.find('[data-testid="admin-system-orgs-member-remove-confirm-acct-2"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="admin-system-orgs-members-action-status"]').text()).toContain('Member removed')
    expect(mockGet).toHaveBeenCalledWith('/api/v1/admin/orgs/{org_id}/members', {
      params: { path: { org_id: 'org-1' }, query: { page: 1, page_size: 20 } },
    })
    expect(mockGet).toHaveBeenCalledWith('/api/v1/admin/orgs', {
      params: { query: { page: 1, page_size: VIEW_PAGE_SIZE } },
    })

    resolvePut({ data: { ...MEMBERS_RESPONSE.items[0], role: 'viewer' } })
    await settle()
  })

  it('ignores a superseded role change when the same member is changed twice', async () => {
    let resolveFirst: (value: { data: object }) => void = () => {}
    let resolveSecond: (value: { data: object }) => void = () => {}
    mockPut
      .mockImplementationOnce(
        () =>
          new Promise<{ data: object }>((resolve) => {
            resolveFirst = resolve
          }),
      )
      .mockImplementationOnce(
        () =>
          new Promise<{ data: object }>((resolve) => {
            resolveSecond = resolve
          }),
      )

    const wrapper = await openMembersPanel()
    const selects = wrapper.findAllComponents(AppSelect)
    selects[1].vm.$emit('update:modelValue', 'operator')
    await nextTick()
    selects[1].vm.$emit('update:modelValue', 'viewer')
    await nextTick()

    resolveFirst({ data: { ...MEMBERS_RESPONSE.items[1], role: 'operator' } })
    await settle()
    resolveSecond({ data: { ...MEMBERS_RESPONSE.items[1], role: 'viewer' } })
    await settle()

    expect((wrapper.find('[data-testid="admin-system-orgs-member-role-acct-2"]').element as HTMLSelectElement).value).toBe(
      'viewer',
    )
    expect(wrapper.find('[data-testid="admin-system-orgs-members-action-status"]').text()).toContain('Member role updated')
  })

  it('asks for confirmation before removing a member', async () => {
    const wrapper = await openMembersPanel()
    await wrapper.find('[data-testid="admin-system-orgs-member-remove-acct-2"]').trigger('click')
    await nextTick()

    expect(wrapper.find('[data-testid="admin-system-orgs-member-remove-confirm-acct-2"]').exists()).toBe(true)
    expect(mockDelete).not.toHaveBeenCalled()

    await wrapper.find('[data-testid="admin-system-orgs-member-remove-cancel-acct-2"]').trigger('click')
    await nextTick()

    expect(wrapper.find('[data-testid="admin-system-orgs-member-remove-confirm-acct-2"]').exists()).toBe(false)
    expect(mockDelete).not.toHaveBeenCalled()
  })

  it('removes a member after confirmation and refreshes the org counts', async () => {
    mockDelete.mockResolvedValueOnce({})

    const wrapper = await openMembersPanel()
    const updatedOrgs = cloneOrgs()
    updatedOrgs[0].member_count = 1
    mockGet.mockImplementation((url: string) => {
      if (url === '/api/v1/admin/orgs') return Promise.resolve(orgsPage(updatedOrgs))
      return Promise.resolve({ data: cloneMembers() })
    })

    await wrapper.find('[data-testid="admin-system-orgs-member-remove-acct-2"]').trigger('click')
    await nextTick()
    await wrapper.find('[data-testid="admin-system-orgs-member-remove-confirm-acct-2"]').trigger('click')
    await settle()

    expect(mockDelete).toHaveBeenCalledWith('/api/v1/admin/orgs/{org_id}/members/{account_id}', {
      params: { path: { org_id: 'org-1', account_id: 'acct-2' } },
    })
    expect(wrapper.find('[data-testid="admin-system-orgs-members-action-status"]').text()).toContain('Member removed')
    expect(mockGet).toHaveBeenCalledWith('/api/v1/admin/orgs/{org_id}/members', {
      params: { path: { org_id: 'org-1' }, query: { page: 1, page_size: 20 } },
    })
    expect(mockGet).toHaveBeenCalledWith('/api/v1/admin/orgs', {
      params: { query: { page: 1, page_size: VIEW_PAGE_SIZE } },
    })
    const cells = wrapper.find('[data-testid="admin-system-orgs-row-org-1"]').findAll('td')
    expect(cells[4].text()).toBe('1')
  })

  it('shows the removal error and keeps the confirmation open when the API fails', async () => {
    mockDelete.mockResolvedValueOnce({ error: { detail: 'Cannot remove the last admin.' } })

    const wrapper = await openMembersPanel()
    await wrapper.find('[data-testid="admin-system-orgs-member-remove-acct-2"]').trigger('click')
    await nextTick()
    await wrapper.find('[data-testid="admin-system-orgs-member-remove-confirm-acct-2"]').trigger('click')
    await settle()

    const error = wrapper.find('[data-testid="admin-system-orgs-members-action-error"]')
    expect(error.exists()).toBe(true)
    expect(error.text()).toContain('last admin')
    expect(wrapper.find('[data-testid="admin-system-orgs-member-remove-confirm-acct-2"]').exists()).toBe(true)
  })

  it('adds a member through the existing provision endpoint', async () => {
    mockPost.mockResolvedValueOnce({ data: { id: 'acct-3' } })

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

    expect(mockPost).toHaveBeenCalledWith('/api/v1/admin/orgs/{org_id}/users', {
      params: { path: { org_id: 'org-1' } },
      body: {
        email: 'carol@acme.test',
        display_name: 'Carol New',
        password: 'Sup3rSecret!',
        org_role: 'operator',
      },
    })
    expect(wrapper.find('[data-testid="admin-system-orgs-add-member-submit"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="admin-system-orgs-members-action-status"]').text()).toContain('User added')
    expect(mockGet).toHaveBeenCalledWith('/api/v1/admin/orgs', {
      params: { query: { page: 1, page_size: VIEW_PAGE_SIZE } },
    })
  })

  it('shows the provision error (e.g. cross-tenant email conflict) in the add-user dialog', async () => {
    mockPost.mockResolvedValueOnce({
      error: { detail: 'A user with this email already exists in this organisation' },
    })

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

  it('cancels the add-user dialog without posting', async () => {
    const wrapper = await openMembersPanel()
    await wrapper.find('[data-testid="admin-system-orgs-members-add"]').trigger('click')
    await nextTick()
    await wrapper.find('[data-testid="admin-system-orgs-add-member-cancel"]').trigger('click')
    await nextTick()

    expect(wrapper.find('[data-testid="admin-system-orgs-add-member-submit"]').exists()).toBe(false)
    expect(mockPost).not.toHaveBeenCalled()
  })

  it('ignores close and confirm while the add-user request is in flight', async () => {
    let resolvePost: (value: { error: { detail: string } }) => void = () => {}
    mockPost.mockImplementationOnce(
      () =>
        new Promise<{ error: { detail: string } }>((resolve) => {
          resolvePost = resolve
        }),
    )

    const wrapper = await openMembersPanel()
    await wrapper.find('[data-testid="admin-system-orgs-members-add"]').trigger('click')
    await nextTick()
    await wrapper.find('[data-testid="admin-system-orgs-add-member-email"]').setValue('carol@acme.test')
    await wrapper.find('[data-testid="admin-system-orgs-add-member-display-name"]').setValue('Carol New')
    await wrapper.find('[data-testid="admin-system-orgs-add-member-password"]').setValue('Sup3rSecret!')
    await wrapper.find('[data-testid="admin-system-orgs-add-member-submit"]').trigger('click')
    await nextTick()

    const formDialog = wrapper.findComponent(FormDialog)
    formDialog.vm.$emit('update:open', false)
    formDialog.vm.$emit('confirm')
    await nextTick()
    expect(wrapper.find('[data-testid="admin-system-orgs-add-member-submit"]').exists()).toBe(true)
    expect(mockPost).toHaveBeenCalledTimes(1)

    resolvePost({ error: { detail: 'provision refused' } })
    await settle()
    expect(wrapper.find('[data-testid="admin-system-orgs-add-member-error"]').text()).toContain('provision refused')
  })

  it('paginates organisation members', async () => {
    mockGet.mockImplementation((url: string, options?: { params?: { query?: { page?: number } } }) => {
      if (url === '/api/v1/admin/orgs') return Promise.resolve(orgsPage(cloneOrgs()))
      const page = options?.params?.query?.page ?? 1
      const item = page === 2 ? MEMBERS_RESPONSE.items[1] : MEMBERS_RESPONSE.items[0]
      return Promise.resolve({ data: { items: [{ ...item }], total: 45, page, page_size: 20 } })
    })

    const wrapper = await openMembersPanel()
    expect(wrapper.find('[data-testid="admin-system-orgs-members-table"]').text()).toContain('admin@acme.test')

    await wrapper.find('[data-testid="admin-system-orgs-members-next"]').trigger('click')
    await settle()
    expect(wrapper.find('[data-testid="admin-system-orgs-members-table"]').text()).toContain('Bob Runner')
    expect(mockGet).toHaveBeenCalledWith('/api/v1/admin/orgs/{org_id}/members', {
      params: { path: { org_id: 'org-1' }, query: { page: 2, page_size: 20 } },
    })

    await wrapper.find('[data-testid="admin-system-orgs-members-prev"]').trigger('click')
    await settle()
    expect(wrapper.find('[data-testid="admin-system-orgs-members-table"]').text()).toContain('admin@acme.test')
  })

  it('keeps the current page after removing a member because the tombstoned row stays listed', async () => {
    let removed = false
    mockGet.mockImplementation((url: string, options?: { params?: { query?: { page?: number } } }) => {
      if (url === '/api/v1/admin/orgs') return Promise.resolve(orgsPage(cloneOrgs()))
      const page = options?.params?.query?.page ?? 1
      const item =
        page === 2
          ? {
              ...MEMBERS_RESPONSE.items[1],
              is_active: !removed,
              deactivated_at: removed ? '2026-02-02T00:00:00Z' : null,
            }
          : MEMBERS_RESPONSE.items[0]
      return Promise.resolve({
        data: { items: [{ ...item }], total: 21, page, page_size: 20 },
      })
    })
    mockDelete.mockImplementationOnce(() => {
      removed = true
      return Promise.resolve({})
    })

    const wrapper = await openMembersPanel()
    await wrapper.find('[data-testid="admin-system-orgs-members-next"]').trigger('click')
    await settle()
    await wrapper.find('[data-testid="admin-system-orgs-member-remove-acct-2"]').trigger('click')
    await nextTick()
    await wrapper.find('[data-testid="admin-system-orgs-member-remove-confirm-acct-2"]').trigger('click')
    await settle()

    const memberCalls = mockGet.mock.calls.filter(
      ([url]) => url === '/api/v1/admin/orgs/{org_id}/members',
    )
    const lastCall = memberCalls.at(-1)
    expect(lastCall?.[1]).toEqual({
      params: { path: { org_id: 'org-1' }, query: { page: 2, page_size: 20 } },
    })
    expect(wrapper.find('[data-testid="admin-system-orgs-member-restore-acct-2"]').exists()).toBe(true)
  })

  it('ignores a stale members load that resolves after switching organisations', async () => {
    let resolveFirst: (value: { data: typeof MEMBERS_RESPONSE }) => void = () => {}
    let firstCall = true
    mockGet.mockImplementation((url: string) => {
      if (url === '/api/v1/admin/orgs') return Promise.resolve(orgsPage(cloneOrgs()))
      if (firstCall) {
        firstCall = false
        return new Promise<{ data: typeof MEMBERS_RESPONSE }>((resolve) => {
          resolveFirst = resolve
        })
      }
      return Promise.resolve({
        data: { items: [{ ...MEMBERS_RESPONSE.items[1] }], total: 1, page: 1, page_size: 20 },
      })
    })

    const wrapper = mountView()
    await settle()
    await wrapper.find('[data-testid="admin-system-orgs-members-org-1"]').trigger('click')
    await nextTick()
    await wrapper.find('[data-testid="admin-system-orgs-members-org-2"]').trigger('click')
    await settle()

    resolveFirst({ data: cloneMembers() })
    await settle()

    expect(wrapper.find('[data-testid="admin-system-orgs-members-table"]').text()).toContain('Bob Runner')
    expect(wrapper.find('[data-testid="admin-system-orgs-members-table"]').text()).not.toContain('admin@acme.test')
  })

  it('ignores a stale members load error that arrives after switching organisations', async () => {
    let resolveFirst: (value: { error: { detail: string } }) => void = () => {}
    let firstCall = true
    mockGet.mockImplementation((url: string) => {
      if (url === '/api/v1/admin/orgs') return Promise.resolve(orgsPage(cloneOrgs()))
      if (firstCall) {
        firstCall = false
        return new Promise<{ error: { detail: string } }>((resolve) => {
          resolveFirst = resolve
        })
      }
      return Promise.resolve({ data: cloneMembers() })
    })

    const wrapper = mountView()
    await settle()
    await wrapper.find('[data-testid="admin-system-orgs-members-org-1"]').trigger('click')
    await nextTick()
    await wrapper.find('[data-testid="admin-system-orgs-members-org-2"]').trigger('click')
    await settle()

    resolveFirst({ error: { detail: 'stale members failure' } })
    await settle()

    expect(wrapper.find('[data-testid="admin-system-orgs-members-load-error"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="admin-system-orgs-members-table"]').exists()).toBe(true)
  })

  it('ignores unchanged or non-string role selections', async () => {
    const wrapper = await openMembersPanel()

    await wrapper.find('[data-testid="admin-system-orgs-member-role-acct-1"]').setValue('admin')
    await wrapper.findAllComponents(AppSelect)[0].vm.$emit('update:modelValue', 5)
    await settle()

    expect(mockPut).not.toHaveBeenCalled()
  })

  it('ignores a stale role update that succeeds after switching organisations', async () => {
    let resolvePut: (value: { data: object }) => void = () => {}
    mockPut.mockImplementationOnce(
      () =>
        new Promise<{ data: object }>((resolve) => {
          resolvePut = resolve
        }),
    )

    const wrapper = await openMembersPanel()
    await wrapper.find('[data-testid="admin-system-orgs-member-role-acct-2"]').setValue('operator')
    await nextTick()
    await wrapper.find('[data-testid="admin-system-orgs-members-org-2"]').trigger('click')
    await settle()

    resolvePut({ data: { ...MEMBERS_RESPONSE.items[1], role: 'operator' } })
    await settle()

    expect(wrapper.find('[data-testid="admin-system-orgs-members-action-status"]').exists()).toBe(false)
  })

  it('ignores a stale role update error that arrives after switching organisations', async () => {
    let resolvePut: (value: { error: { detail: string } }) => void = () => {}
    mockPut.mockImplementationOnce(
      () =>
        new Promise<{ error: { detail: string } }>((resolve) => {
          resolvePut = resolve
        }),
    )

    const wrapper = await openMembersPanel()
    await wrapper.find('[data-testid="admin-system-orgs-member-role-acct-2"]').setValue('operator')
    await nextTick()
    await wrapper.find('[data-testid="admin-system-orgs-members-org-2"]').trigger('click')
    await settle()

    resolvePut({ error: { detail: 'stale role failure' } })
    await settle()

    expect(wrapper.find('[data-testid="admin-system-orgs-members-action-error"]').exists()).toBe(false)
  })

  it('ignores a stale removal that succeeds after switching organisations', async () => {
    let resolveDelete: (value: object) => void = () => {}
    mockDelete.mockImplementationOnce(
      () =>
        new Promise<object>((resolve) => {
          resolveDelete = resolve
        }),
    )

    const wrapper = await openMembersPanel()
    await wrapper.find('[data-testid="admin-system-orgs-member-remove-acct-2"]').trigger('click')
    await nextTick()
    await wrapper.find('[data-testid="admin-system-orgs-member-remove-confirm-acct-2"]').trigger('click')
    await nextTick()
    await wrapper.find('[data-testid="admin-system-orgs-members-org-2"]').trigger('click')
    await settle()

    resolveDelete({})
    await settle()

    expect(wrapper.find('[data-testid="admin-system-orgs-members-action-status"]').exists()).toBe(false)
  })

  it('restores a removed member', async () => {
    mockPost.mockResolvedValueOnce({
      data: { ...MEMBERS_RESPONSE.items[2], is_active: true, deactivated_at: null },
    })

    const wrapper = await openMembersPanel()
    await wrapper.find('[data-testid="admin-system-orgs-member-restore-acct-3"]').trigger('click')
    await settle()

    expect(mockPost).toHaveBeenCalledWith('/api/v1/admin/orgs/{org_id}/members/{account_id}/restore', {
      params: { path: { org_id: 'org-1', account_id: 'acct-3' } },
    })
    expect(wrapper.find('[data-testid="admin-system-orgs-members-action-status"]').text()).toContain('Member restored')
    expect(mockGet).toHaveBeenCalledWith('/api/v1/admin/orgs', {
      params: { query: { page: 1, page_size: VIEW_PAGE_SIZE } },
    })
  })

  it('reports that membership is restored when the account itself is still inactive', async () => {
    mockPost.mockResolvedValueOnce({
      data: { ...MEMBERS_RESPONSE.items[2], is_active: false, deactivated_at: null },
    })

    const wrapper = await openMembersPanel()
    await wrapper.find('[data-testid="admin-system-orgs-member-restore-acct-3"]').trigger('click')
    await settle()

    const status = wrapper.find('[data-testid="admin-system-orgs-members-action-status"]')
    expect(status.text()).toContain('Membership restored')
    expect(status.text()).toContain('still inactive')
    expect(wrapper.find('[data-testid="admin-system-orgs-member-restore-acct-3"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="admin-system-orgs-member-remove-acct-3"]').exists()).toBe(true)
  })

  it('shows the restore error when the restore request fails', async () => {
    mockPost.mockResolvedValueOnce({ error: { detail: 'restore refused' } })

    const wrapper = await openMembersPanel()
    await wrapper.find('[data-testid="admin-system-orgs-member-restore-acct-3"]').trigger('click')
    await settle()

    expect(wrapper.find('[data-testid="admin-system-orgs-members-action-error"]').text()).toContain('restore refused')
  })

  it('ignores a stale restore that succeeds after switching organisations', async () => {
    let resolvePost: (value: { data: object }) => void = () => {}
    mockPost.mockImplementationOnce(
      () =>
        new Promise<{ data: object }>((resolve) => {
          resolvePost = resolve
        }),
    )

    const wrapper = await openMembersPanel()
    await wrapper.find('[data-testid="admin-system-orgs-member-restore-acct-3"]').trigger('click')
    await nextTick()
    await wrapper.find('[data-testid="admin-system-orgs-members-org-2"]').trigger('click')
    await settle()

    resolvePost({ data: { ...MEMBERS_RESPONSE.items[2], is_active: true, deactivated_at: null } })
    await settle()

    expect(wrapper.find('[data-testid="admin-system-orgs-members-action-status"]').exists()).toBe(false)
  })

  it('ignores a stale restore error that arrives after switching organisations', async () => {
    let resolvePost: (value: { error: { detail: string } }) => void = () => {}
    mockPost.mockImplementationOnce(
      () =>
        new Promise<{ error: { detail: string } }>((resolve) => {
          resolvePost = resolve
        }),
    )

    const wrapper = await openMembersPanel()
    await wrapper.find('[data-testid="admin-system-orgs-member-restore-acct-3"]').trigger('click')
    await nextTick()
    await wrapper.find('[data-testid="admin-system-orgs-members-org-2"]').trigger('click')
    await settle()

    resolvePost({ error: { detail: 'stale restore failure' } })
    await settle()

    expect(wrapper.find('[data-testid="admin-system-orgs-members-action-error"]').exists()).toBe(false)
  })

  it('ignores a stale removal error that arrives after switching organisations', async () => {
    let resolveDelete: (value: { error: { detail: string } }) => void = () => {}
    mockDelete.mockImplementationOnce(
      () =>
        new Promise<{ error: { detail: string } }>((resolve) => {
          resolveDelete = resolve
        }),
    )

    const wrapper = await openMembersPanel()
    await wrapper.find('[data-testid="admin-system-orgs-member-remove-acct-2"]').trigger('click')
    await nextTick()
    await wrapper.find('[data-testid="admin-system-orgs-member-remove-confirm-acct-2"]').trigger('click')
    await nextTick()
    await wrapper.find('[data-testid="admin-system-orgs-members-org-2"]').trigger('click')
    await settle()

    resolveDelete({ error: { detail: 'stale remove failure' } })
    await settle()

    expect(wrapper.find('[data-testid="admin-system-orgs-members-action-error"]').exists()).toBe(false)
  })
})
