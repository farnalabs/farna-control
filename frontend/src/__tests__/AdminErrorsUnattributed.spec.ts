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
import BackLink from '../components/BackLink.vue'
import { fetchInstanceErrorGroups, isUnconfiguredSystemDatabaseError } from '../lib/api/errors'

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

const UNATTRIBUTED_RECORD_NO_METHOD = {
  ...UNATTRIBUTED_RECORD,
  id: 'agg-2',
  route: '/api/v1/health',
  method: null,
  status_code: 503,
  correlation_id: null,
  occurrence_count: 2,
  message: 'Service unavailable',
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

async function rejectionOf(promise: Promise<unknown>): Promise<Error & { status?: number; detail?: string }> {
  try {
    await promise
  } catch (error) {
    return error as Error & { status?: number; detail?: string }
  }
  throw new Error('expected the promise to reject')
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
        return { data: { items: [UNATTRIBUTED_RECORD, UNATTRIBUTED_RECORD_NO_METHOD], total: 2, limit: 20, offset: 0 }, error: undefined }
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
    // A record without a method renders the route alone, and a missing
    // correlation id renders an em dash.
    expect(wrapper.text()).toContain('/api/v1/health')
    expect(wrapper.text()).toContain('—')
    wrapper.unmount()
  })

  it('shows the unattributed empty state when the scope has no retained records', async () => {
    authState.isSystemAdmin = true
    routeState.query!.scope = 'unattributed'
    answerWith((path) => {
      if (path === '/api/v1/errors/instance') {
        return { data: { items: [], total: 0, limit: 20, offset: 0 }, error: undefined }
      }
      return { data: { items: [], total: 0 }, error: undefined }
    })
    const wrapper = mountList()
    await flushPromises()
    await nextTick()

    expect(wrapper.text()).toContain('No unattributed errors found')
    wrapper.unmount()
  })

  it('selects the unattributed scope through the control and requests it on the switch', async () => {
    authState.isSystemAdmin = true
    const wrapper = mountList()
    await flushPromises()
    await nextTick()
    expect(getMock).toHaveBeenCalledWith('/api/v1/errors', {
      params: { query: { limit: 20, offset: 0 } },
    })

    await wrapper.find('[data-testid="admin-errors-scope-unattributed"]').trigger('click')
    expect(routerPush).toHaveBeenCalledWith({ path: '/admin/errors', query: { scope: 'unattributed' } })

    routeState.query!.scope = 'unattributed'
    await nextTick()
    await flushPromises()
    await nextTick()
    expect(getMock).toHaveBeenCalledWith('/api/v1/errors/instance', {
      params: { query: { scope: 'unattributed', limit: 20, offset: 0 } },
    })
    wrapper.unmount()
  })

  it('navigates from an unattributed list row to the detail route with the scope query', async () => {
    authState.isSystemAdmin = true
    routeState.query!.scope = 'unattributed'
    const wrapper = mountList()
    await flushPromises()
    await nextTick()

    const vm = wrapper.vm as unknown as { navigateToDetail: (id: string) => void }
    vm.navigateToDetail('agg-1')
    expect(routerPush).toHaveBeenCalledWith({ path: '/admin/errors/agg-1', query: { scope: 'unattributed' } })
    wrapper.unmount()
  })

  it('ignores a forged unattributed scope for a plain admin', async () => {
    authState.isSystemAdmin = false
    routeState.query!.scope = 'unattributed'
    const wrapper = mountList()
    await flushPromises()
    await nextTick()

    expect(getMock).toHaveBeenCalledWith('/api/v1/errors', {
      params: { query: { limit: 20, offset: 0 } },
    })
    expect(getMock).not.toHaveBeenCalledWith('/api/v1/errors/instance', expect.anything())
    expect(wrapper.find('[data-testid="admin-errors-unattributed-label"]').exists()).toBe(false)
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

describe('unattributed error API helpers (FAR-3815)', () => {
  it('classifies only the unconfigured system database 503 as an actionable configuration error', async () => {
    getMock.mockResolvedValue({ data: { items: [] }, error: undefined })
    await fetchInstanceErrorGroups({ scope: 'unattributed' })
    expect(isUnconfiguredSystemDatabaseError({ status: 503, detail: 'System database role is not configured; unattributed error reads unavailable.' })).toBe(true)
    expect(isUnconfiguredSystemDatabaseError({ status: 503, detail: 'Error tracking temporarily unavailable.' })).toBe(false)
    expect(isUnconfiguredSystemDatabaseError({ status: 500, detail: 'System database role is not configured' })).toBe(false)
    expect(isUnconfiguredSystemDatabaseError({ status: 503, detail: 7 })).toBe(false)
    expect(isUnconfiguredSystemDatabaseError(null)).toBe(false)
    expect(isUnconfiguredSystemDatabaseError('503')).toBe(false)
  })

  it('maps a 503 without a string detail to a Service unavailable error carrying the status', async () => {
    answerWith(() => ({ data: undefined, error: { title: 'down' }, response: { status: 503 } }))
    const failure = await rejectionOf(fetchInstanceErrorGroups({ scope: 'unattributed' }))
    expect(failure.message).toBe('Service unavailable')
    expect(failure.status).toBe(503)
    expect(failure.detail).toBe('Service unavailable')
  })

  it('maps a 503 with a non-string detail or string payload to a Service unavailable error', async () => {
    answerWith(() => ({ data: undefined, error: { detail: 123 }, response: { status: 503 } }))
    const first = await rejectionOf(fetchInstanceErrorGroups({ scope: 'unattributed' }))
    expect(first.message).toBe('Service unavailable')

    answerWith(() => ({ data: undefined, error: 'plain failure', response: { status: 503 } }))
    const second = await rejectionOf(fetchInstanceErrorGroups({ scope: 'unattributed' }))
    expect(second.message).toBe('Service unavailable')
  })

  it('keeps the backend detail on a 503 that names the missing system database role', async () => {
    answerWith(() => UNCONFIGURED_503)
    const failure = await rejectionOf(fetchInstanceErrorGroups({ scope: 'unattributed' }))
    expect(failure.detail).toBe('System database role is not configured; unattributed error reads unavailable.')
    expect(isUnconfiguredSystemDatabaseError(failure)).toBe(true)
  })

  it('keeps the standard thrown error for a non-503 failure with a response', async () => {
    answerWith(() => ({ data: undefined, error: { detail: 'boom' }, response: { status: 500 } }))
    await expect(fetchInstanceErrorGroups({ scope: 'unattributed' })).rejects.toThrow('boom')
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
    expect(wrapper.text()).toContain('POST /api/v1/auth/login')
    expect(wrapper.text()).toContain('401')
    expect(wrapper.text()).toContain('corr-123')
    expect(wrapper.text()).toContain('7')
    expect(wrapper.find('[data-testid="admin-error-detail-acknowledge"]').exists()).toBe(false)
    expect(wrapper.findComponent(BackLink).props('to')).toBe('/admin/errors?scope=unattributed')
    wrapper.unmount()
  })

  it('renders an unattributed record without method source or correlation id and toggles its sample sections', async () => {
    authState.isSystemAdmin = true
    routeState.query!.scope = 'unattributed'
    answerWith((path) => {
      if (path === '/api/v1/errors/instance/{error_id}') {
        return {
          data: {
            ...UNATTRIBUTED_RECORD_NO_METHOD,
            source: null,
            stacktrace: 'at handler (app.js:1)',
            context_json: { request_id: 'r-1' },
          },
          error: undefined,
        }
      }
      return { data: { items: [], total: 0 }, error: undefined }
    })
    const wrapper = mountDetail()
    await flushPromises()
    await nextTick()

    expect(wrapper.text()).toContain('/api/v1/health')
    expect(wrapper.text()).toContain('—')
    expect(wrapper.find('pre').exists()).toBe(false)
    const stackBtn = wrapper.findAll('button').find((b) => b.text().includes('Stacktrace'))!
    await stackBtn.trigger('click')
    await nextTick()
    expect(wrapper.find('pre').text()).toContain('at handler (app.js:1)')

    expect(wrapper.find('json-viewer-stub').exists()).toBe(false)
    const contextBtn = wrapper.findAll('button').find((b) => b.text().includes('Context'))!
    await contextBtn.trigger('click')
    await nextTick()
    expect(wrapper.find('json-viewer-stub').exists()).toBe(true)

    const vm = wrapper.vm as unknown as { goBack: () => void }
    vm.goBack()
    expect(routerPush).toHaveBeenCalledWith({ path: '/admin/errors', query: { scope: 'unattributed' } })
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
