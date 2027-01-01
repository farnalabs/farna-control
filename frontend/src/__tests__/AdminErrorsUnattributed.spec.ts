import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { nextTick, reactive } from 'vue'

const authState = vi.hoisted(() => ({ isSystemAdmin: false }))
const routerPush = vi.hoisted(() => vi.fn())
const routeState = vi.hoisted(() => ({
  query: {} as Record<string, unknown>,
  params: { id: 'agg-1' } as Record<string, string>,
}))

vi.mock('../composables/useCurrentUser', async () => {
  const { ref } = await import('vue')
  return {
    useCurrentUser: () => ({ isSystemAdmin: ref(authState.isSystemAdmin) }),
  }
})

vi.mock('vue-router', async () => {
  const query = reactive<Record<string, unknown>>({})
  routeState.query = query as Record<string, unknown>
  return {
    useRoute: vi.fn(() => ({
      path: '/admin/errors',
      fullPath: '/admin/errors',
      params: routeState.params,
      query,
      hash: '',
      matched: [],
      name: 'admin-errors',
      redirectedFrom: undefined,
      meta: {},
    })),
    useRouter: vi.fn(() => ({
      push: routerPush,
      replace: vi.fn(),
      resolve: vi.fn(),
      go: vi.fn(),
      back: vi.fn(),
      forward: vi.fn(),
    })),
  }
})

const getMock = vi.hoisted(() => vi.fn())

vi.mock('../lib/api/client', () => ({
  api: {
    GET: getMock,
    POST: vi.fn(),
    PUT: vi.fn(),
    PATCH: vi.fn(),
    DELETE: vi.fn(),
  },
  getAccessToken: vi.fn().mockReturnValue('mock-token'),
}))

vi.mock('../lib/api/schema', () => ({}))

import AdminErrorsView from '../views/AdminErrorsView.vue'
import AdminErrorDetailView from '../views/AdminErrorDetailView.vue'

const UNATTRIBUTED_RECORD = {
  id: 'agg-1',
  attribution: 'unattributed',
  route: '/api/v1/auth/login',
  method: 'POST',
  status_code: 401,
  error_class: 'Unauthenticated',
  level: 'error',
  message: 'Authentication required',
  stacktrace: null,
  context_json: null,
  source: 'backend',
  environment: 'production',
  version: '1.0.0',
  correlation_id: 'corr-123',
  occurrence_count: 7,
  first_seen: '2027-01-01T00:00:00Z',
  last_seen: '2027-01-01T01:00:00Z',
  created_at: '2027-01-01T01:00:00Z',
}

const UNCONFIGURED_503 = {
  data: undefined,
  error: { detail: 'System database role is not configured; unattributed error reads unavailable.' },
  response: { status: 503 },
}

function mountList() {
  return mount(AdminErrorsView, {
    global: {
      stubs: {
        FeatureGate: { template: '<div><slot /></div>' },
      },
    },
  })
}

function mountDetail() {
  return mount(AdminErrorDetailView, {
    global: {
      stubs: {
        LoadingSpinner: true,
        JsonViewer: true,
      },
    },
  })
}

function answerWith(handler: (path: string, init?: Record<string, unknown>) => unknown) {
  getMock.mockImplementation(async (path: string, init?: Record<string, unknown>) => {
    if (path === '/api/v1/auth/permissions') {
      return { data: { permissions: ['errors.resolve'] }, error: undefined }
    }
    const value = handler(path, init)
    return value
  })
}

beforeEach(() => {
  vi.clearAllMocks()
  setActivePinia(createPinia())
  authState.isSystemAdmin = false
  routeState.params = { id: 'agg-1' }
  if (routeState.query) delete routeState.query.scope
  answerWith(() => ({ data: { items: [], total: 0 }, error: undefined }))
})

describe('AdminErrorsView unattributed scope (FAR-3815)', () => {
  it('renders the unattributed scope option for a system administrator and hides it for a plain admin', async () => {
    authState.isSystemAdmin = true
    const adminWrapper = mountList()
    await flushPromises()
    await nextTick()
    expect(adminWrapper.find('[data-testid="admin-errors-scope-unattributed"]').exists()).toBe(true)
    adminWrapper.unmount()

    authState.isSystemAdmin = false
    const plainWrapper = mountList()
    await flushPromises()
    await nextTick()
    expect(plainWrapper.find('[data-testid="admin-errors-scope"]').exists()).toBe(false)
    expect(plainWrapper.find('[data-testid="admin-errors-scope-unattributed"]').exists()).toBe(false)
    plainWrapper.unmount()
  })

  it('requests the unattributed scope the backend accepts and renders the grouped record facts', async () => {
    authState.isSystemAdmin = true
    routeState.query!.scope = 'unattributed'
    answerWith((path) => {
      if (path === '/api/v1/errors/instance') {
        return { data: { items: [UNATTRIBUTED_RECORD], total: 1, limit: 20, offset: 0 }, error: undefined }
      }
      return { data: { items: [], total: 0 }, error: undefined }
    })
    const wrapper = mountList()
    await flushPromises()
    await nextTick()

    expect(getMock).toHaveBeenCalledWith('/api/v1/errors/instance', {
      params: { query: { scope: 'unattributed', limit: 20, offset: 0 } },
    })
    expect(wrapper.find('[data-testid="admin-errors-unattributed-label"]').exists()).toBe(true)
    expect(wrapper.text()).toContain('/api/v1/auth/login')
    expect(wrapper.text()).toContain('401')
    expect(wrapper.text()).toContain('corr-123')
    expect(wrapper.text()).toContain('7')
    expect(wrapper.text()).toContain('Authentication required')
    wrapper.unmount()
  })

  it('renders an explained empty state naming the missing configuration when the system role read returns 503', async () => {
    authState.isSystemAdmin = true
    routeState.query!.scope = 'unattributed'
    answerWith((path) => (path === '/api/v1/errors/instance' ? UNCONFIGURED_503 : { data: { items: [], total: 0 }, error: undefined }))
    const wrapper = mountList()
    await flushPromises()
    await nextTick()

    const state = wrapper.find('[data-testid="admin-errors-unattributed-unconfigured"]')
    expect(state.exists()).toBe(true)
    expect(state.text()).toContain('FARNA_CONTROL_SYSTEM_DATABASE_URL')
    expect(wrapper.find('[data-testid="admin-errors-unattributed-label"]').exists()).toBe(true)
    expect(wrapper.text()).not.toContain('Failed to load error groups')
    wrapper.unmount()
  })

  it('leaves the organisation error list unchanged when no scope is selected', async () => {
    answerWith(() => ({ data: { items: [], total: 0 }, error: undefined }))
    const wrapper = mountList()
    await flushPromises()
    await nextTick()

    expect(getMock).toHaveBeenCalledWith('/api/v1/errors', {
      params: { query: { limit: 20, offset: 0 } },
    })
    expect(getMock).not.toHaveBeenCalledWith('/api/v1/errors/instance', expect.anything())
    expect(wrapper.find('[data-testid="admin-errors-unattributed-label"]').exists()).toBe(false)
    expect(wrapper.text()).toContain('No error groups found')
    wrapper.unmount()
  })
})

describe('AdminErrorDetailView unattributed scope (FAR-3815)', () => {
  it('reads one unattributed record with the accepted scope and renders it read-only', async () => {
    authState.isSystemAdmin = true
    routeState.query!.scope = 'unattributed'
    answerWith((path) => {
      if (path === '/api/v1/errors/instance/{error_id}') {
        return { data: UNATTRIBUTED_RECORD, error: undefined }
      }
      return { data: { items: [], total: 0 }, error: undefined }
    })
    const wrapper = mountDetail()
    await flushPromises()
    await nextTick()

    expect(getMock).toHaveBeenCalledWith('/api/v1/errors/instance/{error_id}', {
      params: { path: { error_id: 'agg-1' }, query: { scope: 'unattributed' } },
    })
    expect(wrapper.find('[data-testid="admin-error-detail-unattributed-readonly"]').exists()).toBe(true)
    expect(wrapper.text()).toContain('/api/v1/auth/login')
    expect(wrapper.text()).toContain('401')
    expect(wrapper.text()).toContain('corr-123')
    expect(wrapper.text()).toContain('7')
    expect(wrapper.find('[data-testid="admin-error-detail-acknowledge"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('renders an explained empty state naming the missing configuration when the detail read returns 503', async () => {
    authState.isSystemAdmin = true
    routeState.query!.scope = 'unattributed'
    answerWith((path) => {
      if (path === '/api/v1/errors/instance/{error_id}') return UNCONFIGURED_503
      return { data: { items: [], total: 0 }, error: undefined }
    })
    const wrapper = mountDetail()
    await flushPromises()
    await nextTick()

    const state = wrapper.find('[data-testid="admin-error-detail-unattributed-unconfigured"]')
    expect(state.exists()).toBe(true)
    expect(state.text()).toContain('FARNA_CONTROL_SYSTEM_DATABASE_URL')
    expect(wrapper.find('[data-testid="error-alert-retry"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('keeps the retryable error alert for a transient 503 that is not the unconfigured system role', async () => {
    authState.isSystemAdmin = true
    routeState.query!.scope = 'unattributed'
    answerWith((path) => {
      if (path === '/api/v1/errors/instance/{error_id}') {
        return {
          data: undefined,
          error: { detail: 'Error tracking temporarily unavailable.' },
          response: { status: 503 },
        }
      }
      return { data: { items: [], total: 0 }, error: undefined }
    })
    const wrapper = mountDetail()
    await flushPromises()
    await nextTick()

    expect(wrapper.find('[data-testid="admin-error-detail-unattributed-unconfigured"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="error-alert-retry"]').exists()).toBe(true)
    wrapper.unmount()
  })
})
