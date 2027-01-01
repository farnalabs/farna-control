import { afterEach, beforeEach, describe, it, expect, vi } from 'vitest'
import { enableAutoUnmount, mount, flushPromises } from '@vue/test-utils'
import { createRouter, createWebHistory, useRoute } from 'vue-router'
import { nextTick, reactive } from 'vue'
import { createPinia, setActivePinia } from 'pinia'

// FAR-3223: the create action is gated on the org role. The permissions
// composable reads `useCurrentUser().orgRole.value`, so a mutable plain object
// stands in for the computed and each test sets the role it needs.
const { roleMock } = vi.hoisted(() => ({ roleMock: { value: 'operator' as string | null } }))

vi.mock('../composables/useCurrentUser', () => ({
  useCurrentUser: () => ({ orgRole: roleMock }),
}))

const mockResponses: Record<string, unknown> = {
  default: { items: [], total: 0, page: 1, page_size: 100 },
}

const { patchMock, useApiGetMock } = vi.hoisted(() => ({
  patchMock: vi.fn(),
  // Shared so a test can count folder-endpoint fetch calls (retry re-fetches).
  useApiGetMock: vi.fn(),
}))

// FAR-3292: the create action emits the onboarding `pipeline_created` event.
// The composable itself is covered by its own spec; here it is a spy so the
// create action's calls can be counted.
const { trackMock } = vi.hoisted(() => ({ trackMock: vi.fn() }))

vi.mock('../composables/useProductAnalytics', () => ({
  useProductAnalytics: () => ({ track: trackMock }),
}))

vi.mock('../lib/api/client', () => {
  const mockGet = vi.fn((url: string, options?: { params?: { query?: { page_size?: number; include_archived?: boolean; workspace_id?: string } } }) => {
    if (url === '/api/v1/workspaces') {
      return Promise.resolve({
        data: {
          items: [
            {
              id: 'ws-default',
              organisation_id: 'org1',
              name: 'Default',
              description: 'Default workspace',
              owner_team_id: null,
              visibility: 'org',
              created_by: null,
              created_at: '2025-01-01T00:00:00Z',
              updated_at: '2025-01-01T00:00:00Z',
            },
          ],
          total: 1,
          page: 1,
          page_size: 100,
        },
        error: undefined,
      })
    }
    if (url === '/api/v1/pipeline-folders') {
      return Promise.resolve({ data: mockResponses['/api/v1/pipeline-folders'] ?? [], error: undefined })
    }
    if (url === '/api/v1/pipelines') {
      const query = options?.params?.query ?? {}
      const pageSize = query.page_size ?? 100
      // FAR-3647: the default key carries no include_archived, so every
      // existing fixture keeps matching the default (archived-hidden) request.
      // Only an explicit include_archived=true looks up the archived-inclusive
      // fixture under its own key.
      const workspaceQuery = typeof query.workspace_id === 'string' && query.workspace_id ? `&workspace_id=${query.workspace_id}` : ''
      const key = query.include_archived === true
        ? `/api/v1/pipelines?page_size=${pageSize}&include_archived=true${workspaceQuery}`
        : `/api/v1/pipelines?page_size=${pageSize}${workspaceQuery}`
      return Promise.resolve({
        data: mockResponses[key] ?? mockResponses.default,
        error: undefined,
      })
    }
    return Promise.resolve({ data: mockResponses[url] ?? mockResponses.default, error: undefined })
  })
  return {
    api: {
      GET: mockGet,
      PUT: vi.fn().mockResolvedValue({ data: null, error: undefined }),
      POST: vi.fn().mockResolvedValue({ data: null, error: undefined }),
      PATCH: vi.fn().mockResolvedValue({ data: null, error: undefined }),
      DELETE: vi.fn().mockResolvedValue({ data: null, error: undefined }),
    },
    getAccessToken: vi.fn().mockReturnValue('mock-token'),
  }
})

vi.mock('../composables/useApi', () => ({
  useApi: () => ({
    // hasOwnProperty (not ??) so a test can explicitly set an entry to
    // undefined and have the mock return undefined — the empty-body shape the
    // folder-list guard must reject — instead of coalescing it to [].
    get: useApiGetMock,
    patch: patchMock,
  }),
}))

// The implementation is set here rather than inline in the factory so the
// hoisted mock stays addressable from tests while keeping the mockResponses
// lookup identical to the previous inline vi.fn (clearAllMocks in beforeEach
// clears calls but not this implementation).
useApiGetMock.mockImplementation((url: string) =>
  Promise.resolve(Object.prototype.hasOwnProperty.call(mockResponses, url) ? mockResponses[url] : []),
)

import PipelineListView from '../views/PipelineListView.vue'
import { api } from '../lib/api/client'
import { ANALYTICS_EVENTS } from '../composables/productAnalyticsEvents'
import { usePlanStore } from '../stores/planStore'

// FAR-1588: the archive/pause/resume toggles moved off the legacy untyped
// `useApi().post` helper onto the typed client, so the spy lives on api.POST.
const postMock = api.POST as unknown as ReturnType<typeof vi.fn>

// localStorage key the view uses for expanded folders. Defined once so the
// retired-brand-name architecture baseline does not count four repeated
// occurrences across this spec.
const EXPANDED_FOLDERS_STORAGE_KEY = 'modulo.pipelines.expandedFolders'


/** PrimeVue's FormDialog teleports to <body>; find the newest dialog by title. */
function lastDialogByText(text: string): HTMLElement | null {
  const dialogs = Array.from(document.body.querySelectorAll<HTMLElement>('[role="dialog"]'))
  return dialogs.filter((el) => el.textContent?.includes(text)).pop() ?? null
}

function buttonIn(root: ParentNode, text: string): HTMLButtonElement | null {
  return Array.from(root.querySelectorAll<HTMLButtonElement>('button'))
    .find((b) => b.textContent?.trim() === text) ?? null
}

function buttonByTestId(root: ParentNode, testid: string): HTMLButtonElement | null {
  return root.querySelector<HTMLButtonElement>(`[data-testid="${testid}"]`)
}

/** PrimeVue runs its enter/leave transition hooks on rAF; give them a tick. */
function settle(): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, 50))
}

const router = createRouter({
  history: createWebHistory(),
  routes: [
    { path: '/pipelines', name: 'pipeline-list', component: PipelineListView },
    { path: '/pipelines/:id/editor', name: 'pipeline-editor', component: { template: '<div>editor</div>' } },
    { path: '/library', name: 'library', component: { template: '<div>library</div>' } },
  ],
})

// Mounted views schedule router navigations and async reads; tear every
// wrapper down after each test so pending work cannot leak into a later spec.
enableAutoUnmount(afterEach)

beforeEach(() => {
  vi.clearAllMocks()
  postMock.mockReset()
  postMock.mockResolvedValue({ data: null, error: undefined })
  ;(api.PATCH as unknown as ReturnType<typeof vi.fn>).mockReset()
  ;(api.PATCH as unknown as ReturnType<typeof vi.fn>).mockResolvedValue({ data: null, error: undefined })
  ;(api.DELETE as unknown as ReturnType<typeof vi.fn>).mockReset()
  ;(api.DELETE as unknown as ReturnType<typeof vi.fn>).mockResolvedValue({ data: null, error: undefined })
  ;(api.PUT as unknown as ReturnType<typeof vi.fn>).mockReset()
  ;(api.PUT as unknown as ReturnType<typeof vi.fn>).mockResolvedValue({ data: null, error: undefined })
  setActivePinia(createPinia())
  localStorage.clear()
  roleMock.value = 'operator'
  // Start every test from only the default fixture so one test's endpoint
  // responses cannot leak into the next.
  for (const key of Object.keys(mockResponses)) {
    if (key !== 'default') delete mockResponses[key]
  }
  mockResponses['/api/v1/pipelines?page_size=100'] = { items: [], total: 0, page: 1, page_size: 100 }
})

describe('PipelineListView failure and retry', () => {
  it('announces a list-load failure and retries the same request to recover the table', async () => {
    const pipeline = { id: 'p1', organisation_id: 'org1', name: 'Retry Me', description: null, visibility: 'org', created_at: '2025-01-01T00:00:00Z', updated_at: '2025-01-01T00:00:00Z' }
    mockResponses['/api/v1/pipelines?page_size=100'] = { items: [pipeline], total: 1, page: 1, page_size: 100 }
    // The mocked client is a plain vi.fn here; its stored implementation is re-used verbatim.
    const getMock: any = api.GET
    const original = getMock.getMockImplementation()
    let fail = true
    getMock.mockImplementation((url: string, options?: unknown) => {
      if (url === '/api/v1/pipelines' && fail) return Promise.reject(new Error('pipelines down'))
      return original ? original(url, options) : Promise.resolve({ data: mockResponses.default, error: undefined })
    })
    try {
      await router.push('/pipelines')
      await router.isReady()
      const wrapper = mount(PipelineListView, {
        global: { plugins: [router], stubs: { FolderTree: true } },
      })
      await flushPromises()
      await nextTick()

      // The failure is an announced inline alert; no rows are shown.
      const alert = wrapper.find('[role="alert"]')
      expect(alert.exists()).toBe(true)
      expect(alert.text()).toContain('pipelines down')
      expect(wrapper.find('[data-testid="pipeline-tree-row-p1"]').exists()).toBe(false)

      const pipelineCalls = () =>
        getMock.mock.calls.filter((c: unknown[]) => c[0] === '/api/v1/pipelines').length
      const before = pipelineCalls()
      fail = false
      await alert.find('[data-testid="error-alert-retry"]').trigger('click')
      await flushPromises()
      await nextTick()

      // Recovery: the retry re-issued the list request and the table is back.
      expect(pipelineCalls()).toBeGreaterThan(before)
      expect(wrapper.find('[role="alert"]').exists()).toBe(false)
      expect(wrapper.find('[data-testid="pipeline-tree-row-p1"]').exists()).toBe(true)
      wrapper.unmount()
    } finally {
      getMock.mockImplementation(original)
    }
  })

  it('keeps the table rendered when a row action (pause) fails, showing an inline banner', async () => {
    // Before the fix a failed pause wrote the message into the LIST-LOAD
    // `error`, whose v-else-if replaced the whole table with an error box —
    // a row action took the user's list away. The banner is now separate.
    const running = { id: 'p1', organisation_id: 'org1', name: 'Pause Me', description: null, visibility: 'org', created_at: '2025-01-01T00:00:00Z', updated_at: '2025-01-01T00:00:00Z', archived_at: null, run_enabled: true }
    mockResponses['/api/v1/pipelines?page_size=100'] = { items: [running], total: 1, page: 1, page_size: 100 }
    await router.push('/pipelines')
    await router.isReady()
    const wrapper = mount(PipelineListView, {
      global: { plugins: [router], stubs: { FolderTree: true } },
    })
    await flushPromises()
    await nextTick()

    const vm = wrapper.vm as unknown as { openActionMenu: (e: MouseEvent, p: unknown) => void; actionMenuItems: Array<{ label: string; command: () => void }> }
    vm.openActionMenu({} as MouseEvent, running)
    await nextTick()

    postMock.mockResolvedValueOnce({ data: undefined, error: { detail: 'Pause failed' } })
    vm.actionMenuItems.find(i => i.label === 'Pause')!.command()
    await flushPromises()
    await nextTick()

    const banner = wrapper.find('[role="alert"]')
    expect(banner.exists()).toBe(true)
    expect(banner.text()).toContain('Pause failed')
    // The list is untouched: the row is still on screen and the list-load
    // error state was not entered.
    expect(wrapper.find('[data-testid="pipeline-tree-row-p1"]').exists()).toBe(true)
    expect(wrapper.text()).not.toContain('No pipelines yet')

    // Dismissing the banner restores the clean list surface.
    await banner.find('[data-testid="error-alert-dismiss"]').trigger('click')
    await nextTick()
    expect(wrapper.find('[role="alert"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="pipeline-tree-row-p1"]').exists()).toBe(true)
    wrapper.unmount()
  })

  it.each([
    { label: 'Archive', archived_at: null, message: 'Archive failed' },
    { label: 'Unarchive', archived_at: '2025-02-01T00:00:00Z', message: 'Unarchive failed' },
  ])('keeps the table rendered when $label fails, showing an inline banner', async ({ label, archived_at, message }) => {
    // Every row action shares the separate `actionError` surface: an archive
    // or unarchive failure must not write into the list-load `error` that
    // replaces the whole table with an error box.
    const row = { id: 'p1', organisation_id: 'org1', name: `${label} Me`, description: null, visibility: 'org', created_at: '2025-01-01T00:00:00Z', updated_at: '2025-01-01T00:00:00Z', archived_at, run_enabled: true }
    mockResponses['/api/v1/pipelines?page_size=100'] = { items: [row], total: 1, page: 1, page_size: 100 }
    await router.push('/pipelines')
    await router.isReady()
    const wrapper = mount(PipelineListView, {
      global: { plugins: [router], stubs: { FolderTree: true } },
    })
    await flushPromises()
    await nextTick()

    const vm = wrapper.vm as unknown as { openActionMenu: (e: MouseEvent, p: unknown) => void; actionMenuItems: Array<{ label: string; command: () => void }> }
    vm.openActionMenu({} as MouseEvent, row)
    await nextTick()

    postMock.mockResolvedValueOnce({ data: undefined, error: { detail: message } })
    vm.actionMenuItems.find(i => i.label === label)!.command()
    await flushPromises()
    await nextTick()

    const banner = wrapper.find('[role="alert"]')
    expect(banner.exists()).toBe(true)
    expect(banner.text()).toContain(message)
    // The list is untouched: the row is still on screen and the list-load
    // error state was not entered.
    expect(wrapper.find('[data-testid="pipeline-tree-row-p1"]').exists()).toBe(true)
    expect(wrapper.text()).not.toContain('No pipelines yet')
    wrapper.unmount()
  })
})

// Shared create-action fixtures for the FAR-3223 and FAR-3291 describe blocks.
const createTestId = '[data-testid="pipeline-list-new-pipeline"]'
// setup.ts mocks vue-router globally, so `currentRoute` never moves; the
// navigation is asserted on the router's own push spy instead.
const pushMock = router.push as unknown as ReturnType<typeof vi.fn>
const editorNavigations = () =>
  pushMock.mock.calls.filter(([to]) => typeof to === 'string' && to.endsWith('/editor'))

async function mountList() {
  await router.push('/pipelines')
  await router.isReady()
  const wrapper = mount(PipelineListView, {
    global: { plugins: [router], stubs: { FolderTree: true } },
  })
  await flushPromises()
  await nextTick()
  return wrapper
}

const created = (id = 'created-1', name = 'Untitled pipeline') => ({
  data: { id, name },
  error: undefined,
  response: new Response(null, { status: 201 }),
})

const conflict = () => ({
  data: undefined,
  error: { status: 409, title: 'Conflict', detail: 'Pipeline name already exists', code: 'pipeline_name_conflict' },
  response: new Response(null, { status: 409 }),
})

describe('PipelineListView create action (FAR-3223)', () => {
  // A typed-client error can arrive without a `Response` object; the conflict
  // is then recognised from the problem detail's code alone.
  const conflictWithoutResponse = () => ({
    data: undefined,
    error: { status: 409, title: 'Conflict', detail: 'Pipeline name already exists', code: 'pipeline_name_conflict' },
    response: undefined,
  })

  it('renders exactly one create action in the empty state when the list is empty', async () => {
    const wrapper = await mountList()

    expect(wrapper.findAll(createTestId)).toHaveLength(1)
    // The empty state renders the one create action; the header does not also
    // render one while the loaded list is empty.
    expect(wrapper.find(`header ${createTestId}`).exists()).toBe(false)
    expect(wrapper.find('[data-testid="pipeline-list-browse-library"]').exists()).toBe(true)

    wrapper.unmount()
  })

  it('renders exactly one create action in the header when pipelines exist', async () => {
    mockResponses['/api/v1/pipelines?page_size=100'] = {
      items: [{ id: 'p1', organisation_id: 'org1', name: 'Existing', description: null, visibility: 'org', created_at: '2025-01-01T00:00:00Z', updated_at: '2025-01-01T00:00:00Z', archived_at: null }],
      total: 1,
      page: 1,
      page_size: 100,
    }
    const wrapper = await mountList()

    expect(wrapper.findAll(createTestId)).toHaveLength(1)
    expect(wrapper.find(`header ${createTestId}`).exists()).toBe(true)
    expect(wrapper.text()).not.toContain('No pipelines yet')

    wrapper.unmount()
  })

  it('renders exactly one create action when the pipeline list fails to load', async () => {
    // A failed list load renders the load-error alert instead of the empty
    // state, so the empty-state create action is not in the DOM; the header
    // action must still be there or the page would offer create nowhere.
    // Structurally typed (no `any`): the mocked client is a plain vi.fn.
    const getMock = api.GET as unknown as {
      getMockImplementation: () => ((url: string, options?: unknown) => Promise<unknown>) | undefined
      mockImplementation: (fn: (url: string, options?: unknown) => Promise<unknown>) => void
    }
    const original = getMock.getMockImplementation()
    getMock.mockImplementation((url: string) =>
      url === '/api/v1/pipelines'
        ? Promise.reject(new Error('pipelines down'))
        : original
          ? original(url)
          : Promise.resolve({ data: mockResponses.default, error: undefined }),
    )
    try {
      const wrapper = await mountList()

      expect(wrapper.findAll(createTestId)).toHaveLength(1)
      expect(wrapper.find(`header ${createTestId}`).exists()).toBe(true)
      const loadError = wrapper.find('[role="alert"]')
      expect(loadError.exists()).toBe(true)
      expect(loadError.text()).toContain('pipelines down')

      wrapper.unmount()
    } finally {
      if (original) getMock.mockImplementation(original)
    }
  })

  it('renders no create action when the role may not create, keeping Browse Library', async () => {
    roleMock.value = 'viewer'
    const wrapper = await mountList()

    expect(wrapper.findAll(createTestId)).toHaveLength(0)
    const browse = wrapper.find('[data-testid="pipeline-list-browse-library"]')
    expect(browse.exists()).toBe(true)
    expect(browse.attributes('href')).toBe('/library')

    // Even a direct call is a no-op for a role the backend would refuse.
    const vm = wrapper.vm as unknown as { createPipeline: () => Promise<void> }
    await vm.createPipeline()
    await flushPromises()
    expect(postMock).not.toHaveBeenCalled()

    wrapper.unmount()
  })

  it('creates an untitled pipeline and opens its editor', async () => {
    postMock.mockResolvedValueOnce(created())
    const wrapper = await mountList()

    await wrapper.find(createTestId).trigger('click')
    await flushPromises()
    await nextTick()

    expect(postMock).toHaveBeenCalledWith('/api/v1/pipelines', expect.objectContaining({
      body: expect.objectContaining({ name: 'Untitled pipeline', workspace_id: 'ws-default' }),
    }))
    expect(editorNavigations()).toHaveLength(1)
    expect(pushMock).toHaveBeenCalledWith('/pipelines/created-1/editor')
    expect(wrapper.find('[data-testid="pipeline-list-create-error"]').exists()).toBe(false)

    wrapper.unmount()
  })

  it('emits PIPELINE_CREATED once on a successful create', async () => {
    postMock.mockResolvedValueOnce(created())
    const wrapper = await mountList()

    await wrapper.find(createTestId).trigger('click')
    await flushPromises()
    await nextTick()

    // Exactly one event, with the onboarding payload shape.
    expect(trackMock).toHaveBeenCalledTimes(1)
    expect(trackMock).toHaveBeenCalledWith(ANALYTICS_EVENTS.PIPELINE_CREATED, { pipeline_id: 'created-1' })
    // Onboarding emits before navigating; so does this action.
    const editorCall = pushMock.mock.calls.findIndex(([to]) => to === '/pipelines/created-1/editor')
    expect(editorCall).toBeGreaterThanOrEqual(0)
    expect(trackMock.mock.invocationCallOrder[0]).toBeLessThan(pushMock.mock.invocationCallOrder[editorCall])

    wrapper.unmount()
  })

  it('emits PIPELINE_CREATED once after a conflict retry creates the pipeline', async () => {
    // The retry loop POSTs twice; only the successful create may be counted.
    postMock.mockResolvedValueOnce(conflict()).mockResolvedValueOnce(created('created-2', 'Untitled pipeline (2)'))
    const wrapper = await mountList()

    await wrapper.find(createTestId).trigger('click')
    await flushPromises()
    await nextTick()

    expect(postMock).toHaveBeenCalledTimes(2)
    expect(trackMock).toHaveBeenCalledTimes(1)
    expect(trackMock).toHaveBeenCalledWith(ANALYTICS_EVENTS.PIPELINE_CREATED, { pipeline_id: 'created-2' })

    wrapper.unmount()
  })

  it('does not emit PIPELINE_CREATED when the create fails', async () => {
    postMock.mockResolvedValueOnce({
      data: undefined,
      error: { status: 500, title: 'Internal Server Error', detail: 'Boom' },
      response: new Response(null, { status: 500 }),
    })
    const wrapper = await mountList()

    await wrapper.find(createTestId).trigger('click')
    await flushPromises()
    await nextTick()

    expect(wrapper.find('[data-testid="pipeline-list-create-error"]').exists()).toBe(true)
    expect(trackMock).not.toHaveBeenCalled()

    wrapper.unmount()
  })

  it('does not emit PIPELINE_CREATED when the role may not create', async () => {
    roleMock.value = 'viewer'
    const wrapper = await mountList()

    const vm = wrapper.vm as unknown as { createPipeline: () => Promise<void> }
    await vm.createPipeline()
    await flushPromises()

    expect(postMock).not.toHaveBeenCalled()
    expect(trackMock).not.toHaveBeenCalled()

    wrapper.unmount()
  })

  it('retries with a numbered name on a conflict and still opens the editor', async () => {
    postMock.mockResolvedValueOnce(conflict()).mockResolvedValueOnce(created('created-2', 'Untitled pipeline (2)'))
    const wrapper = await mountList()

    await wrapper.find(createTestId).trigger('click')
    await flushPromises()
    await nextTick()

    expect(postMock).toHaveBeenCalledTimes(2)
    const names = postMock.mock.calls.map((call) => (call[1] as { body: { name: string } }).body.name)
    expect(names).toEqual(['Untitled pipeline', 'Untitled pipeline (2)'])
    expect(pushMock).toHaveBeenCalledWith('/pipelines/created-2/editor')
    expect(wrapper.find('[data-testid="pipeline-list-create-error"]').exists()).toBe(false)

    wrapper.unmount()
  })

  it('shows an inline error and keeps the list when the create fails', async () => {
    mockResponses['/api/v1/pipelines?page_size=100'] = {
      items: [{ id: 'p1', organisation_id: 'org1', name: 'Existing', description: null, visibility: 'org', created_at: '2025-01-01T00:00:00Z', updated_at: '2025-01-01T00:00:00Z', archived_at: null }],
      total: 1,
      page: 1,
      page_size: 100,
    }
    postMock.mockResolvedValueOnce({
      data: undefined,
      error: { status: 500, title: 'Internal Server Error', detail: 'Boom' },
      response: new Response(null, { status: 500 }),
    })
    const wrapper = await mountList()

    await wrapper.find(createTestId).trigger('click')
    await flushPromises()
    await nextTick()

    const errorAlert = wrapper.find('[data-testid="pipeline-list-create-error"]')
    expect(errorAlert.exists()).toBe(true)
    expect(errorAlert.text()).toContain('Failed to create pipeline:')
    // The retry affordance re-runs the create (never a dead banner).
    expect(wrapper.find('[data-testid="pipeline-list-create-error"] [data-testid="error-alert-retry"]').exists()).toBe(true)
    // The list stays put: no editor navigation happened and the seeded row is
    // still rendered.
    expect(editorNavigations()).toHaveLength(0)
    expect(wrapper.find('[data-testid="pipeline-tree-row-p1"]').exists()).toBe(true)

    wrapper.unmount()
  })

  it('disables the create action while the request is in flight', async () => {
    let resolvePost: ((value: unknown) => void) | undefined
    postMock.mockImplementationOnce(() => new Promise((resolve) => { resolvePost = resolve }))
    const wrapper = await mountList()

    await wrapper.find(createTestId).trigger('click')
    await nextTick()

    const button = wrapper.find(createTestId)
    expect(button.attributes('disabled')).toBeDefined()
    expect(button.text()).toContain('Creating...')

    // A second invocation while the first is in flight is a no-op.
    const vm = wrapper.vm as unknown as { createPipeline: () => Promise<void> }
    await vm.createPipeline()
    expect(postMock).toHaveBeenCalledTimes(1)

    resolvePost?.(created())
    await flushPromises()
    await nextTick()
    expect(pushMock).toHaveBeenCalledWith('/pipelines/created-1/editor')

    wrapper.unmount()
  })

  it('surfaces a thrown create failure without navigating', async () => {
    postMock.mockRejectedValueOnce(new Error('network down'))
    const wrapper = await mountList()

    await wrapper.find(createTestId).trigger('click')
    await flushPromises()
    await nextTick()

    expect(editorNavigations()).toHaveLength(0)
    const errorAlert = wrapper.find('[data-testid="pipeline-list-create-error"]')
    expect(errorAlert.exists()).toBe(true)
    expect(errorAlert.text()).toContain('Failed to create pipeline:')
    expect(trackMock).not.toHaveBeenCalled()

    wrapper.unmount()
  })

  it('surfaces the collision once every generated name is taken', async () => {
    postMock.mockResolvedValueOnce(conflictWithoutResponse())
    for (let attempt = 2; attempt <= 5; attempt += 1) {
      postMock.mockResolvedValueOnce(conflict())
    }
    const wrapper = await mountList()

    await wrapper.find(createTestId).trigger('click')
    await flushPromises()
    await nextTick()

    expect(postMock).toHaveBeenCalledTimes(5)
    const names = postMock.mock.calls.map((call) => (call[1] as { body: { name: string } }).body.name)
    expect(names[names.length - 1]).toBe('Untitled pipeline (5)')
    expect(editorNavigations()).toHaveLength(0)
    expect(wrapper.find('[data-testid="pipeline-list-create-error"]').exists()).toBe(true)
    // Retrying the same five names cannot succeed, so no retry is offered.
    expect(wrapper.find('[data-testid="pipeline-list-create-error"] [data-testid="error-alert-retry"]').exists()).toBe(false)

    wrapper.unmount()
  })

  it('surfaces a generic 409 without retrying or navigating', async () => {
    mockResponses['/api/v1/pipelines?page_size=100'] = {
      items: [{ id: 'p1', organisation_id: 'org1', name: 'Existing', description: null, visibility: 'org', created_at: '2025-01-01T00:00:00Z', updated_at: '2025-01-01T00:00:00Z', archived_at: null }],
      total: 1,
      page: 1,
      page_size: 100,
    }
    postMock.mockResolvedValueOnce({
      data: undefined,
      error: { status: 409, title: 'Conflict', detail: 'Resource conflict. The operation could not be completed.' },
      response: new Response(null, { status: 409 }),
    })
    const wrapper = await mountList()

    await wrapper.find(createTestId).trigger('click')
    await flushPromises()
    await nextTick()

    expect(postMock).toHaveBeenCalledTimes(1)
    expect(editorNavigations()).toHaveLength(0)
    const errorAlert = wrapper.find('[data-testid="pipeline-list-create-error"]')
    expect(errorAlert.exists()).toBe(true)
    expect(errorAlert.text()).toContain('Resource conflict. The operation could not be completed.')
    // A generic 409 is still manually retryable; the list stays put.
    expect(wrapper.find('[data-testid="pipeline-list-create-error"] [data-testid="error-alert-retry"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="pipeline-tree-row-p1"]').exists()).toBe(true)

    wrapper.unmount()
  })

  it('passes the active folder to the create', async () => {
    mockResponses['/api/v1/pipeline-folders'] = [
      { id: 'f1', organisation_id: 'org1', name: 'Folder One', parent_id: null, sort_order: 0 },
    ]
    try {
      postMock.mockResolvedValueOnce(created())
      const wrapper = await mountList()

      wrapper.findComponent({ name: 'FolderTree' }).vm.$emit('select-folder', 'f1')
      await flushPromises()
      await nextTick()

      await wrapper.find(createTestId).trigger('click')
      await flushPromises()
      await nextTick()

      expect(postMock).toHaveBeenCalledWith('/api/v1/pipelines', expect.objectContaining({
        body: expect.objectContaining({ folder_id: 'f1' }),
      }))

      wrapper.unmount()
    } finally {
      delete mockResponses['/api/v1/pipeline-folders']
    }
  })

  it('reports a created pipeline that could not be opened without re-creating it', async () => {
    postMock.mockResolvedValueOnce(created())
    const wrapper = await mountList()

    // The create succeeds; the navigation afterwards fails.
    pushMock.mockRejectedValueOnce(new Error('navigation blocked'))
    await wrapper.find(createTestId).trigger('click')
    await flushPromises()
    await nextTick()

    expect(postMock).toHaveBeenCalledTimes(1)
    const errorAlert = wrapper.find('[data-testid="pipeline-list-create-error"]')
    expect(errorAlert.exists()).toBe(true)
    expect(errorAlert.text()).toContain('could not be opened')
    // Retrying would create a duplicate pipeline, so the control is hidden.
    expect(wrapper.find('[data-testid="pipeline-list-create-error"] [data-testid="error-alert-retry"]').exists()).toBe(false)

    wrapper.unmount()
  })

  it('renders exactly one create action when a search matches nothing', async () => {
    mockResponses['/api/v1/pipelines?page_size=100'] = {
      items: [{ id: 'p1', organisation_id: 'org1', name: 'Existing', description: null, visibility: 'org', created_at: '2025-01-01T00:00:00Z', updated_at: '2025-01-01T00:00:00Z', archived_at: null }],
      total: 1,
      page: 1,
      page_size: 100,
    }
    const wrapper = await mountList()

    await wrapper.find('[data-testid="filter-bar-search"]').setValue('no-such-pipeline')
    await nextTick()

    expect(wrapper.findAll(createTestId)).toHaveLength(1)
    expect(wrapper.find(`header ${createTestId}`).exists()).toBe(true)
    expect(wrapper.text()).toContain('No pipelines match your search')

    wrapper.unmount()
  })
})


describe('PipelineListView create idempotency (FAR-3291)', () => {
  const uuid = (value: string) => value as ReturnType<typeof crypto.randomUUID>
  const UUID_V4 = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/

  // The POST mock receives the typed-client options as its second argument;
  // the create sends one Idempotency-Key per user action.
  const idempotencyKeys = () =>
    postMock.mock.calls.map(
      (call) =>
        (call[1] as { params?: { header?: Record<string, string | null | undefined> } }).params?.header?.['Idempotency-Key'],
    )

  it('sends an Idempotency-Key and reuses it on the inline retry', async () => {
    const randomUUIDSpy = vi
      .spyOn(crypto, 'randomUUID')
      .mockReturnValue(uuid('11111111-1111-4111-8111-111111111111'))
    try {
      postMock
        .mockResolvedValueOnce({
          data: undefined,
          error: { status: 500, title: 'Internal Server Error', detail: 'Boom' },
          response: new Response(null, { status: 500 }),
        })
        .mockResolvedValueOnce(created())
      const wrapper = await mountList()

      await wrapper.find(createTestId).trigger('click')
      await flushPromises()
      await nextTick()

      const retry = wrapper.find('[data-testid="pipeline-list-create-error"] [data-testid="error-alert-retry"]')
      expect(retry.exists()).toBe(true)
      await retry.trigger('click')
      await flushPromises()
      await nextTick()

      expect(postMock).toHaveBeenCalledTimes(2)
      expect(idempotencyKeys()).toEqual([
        '11111111-1111-4111-8111-111111111111',
        '11111111-1111-4111-8111-111111111111',
      ])
      expect(randomUUIDSpy).toHaveBeenCalledTimes(1)

      wrapper.unmount()
    } finally {
      randomUUIDSpy.mockRestore()
    }
  })

  it('reuses the same Idempotency-Key across the numbered-name conflict retry', async () => {
    const randomUUIDSpy = vi
      .spyOn(crypto, 'randomUUID')
      .mockReturnValue(uuid('33333333-3333-4333-8333-333333333333'))
    try {
      postMock.mockResolvedValueOnce(conflict()).mockResolvedValueOnce(created('created-2', 'Untitled pipeline (2)'))
      const wrapper = await mountList()

      await wrapper.find(createTestId).trigger('click')
      await flushPromises()
      await nextTick()

      expect(postMock).toHaveBeenCalledTimes(2)
      expect(idempotencyKeys()).toEqual([
        '33333333-3333-4333-8333-333333333333',
        '33333333-3333-4333-8333-333333333333',
      ])
      expect(randomUUIDSpy).toHaveBeenCalledTimes(1)

      wrapper.unmount()
    } finally {
      randomUUIDSpy.mockRestore()
    }
  })

  it('uses a fresh Idempotency-Key for a create after a successful one', async () => {
    const randomUUIDSpy = vi
      .spyOn(crypto, 'randomUUID')
      .mockReturnValueOnce(uuid('aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa'))
      .mockReturnValueOnce(uuid('bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb'))
    try {
      postMock.mockResolvedValueOnce(created()).mockResolvedValueOnce(created('created-2'))
      const wrapper = await mountList()

      await wrapper.find(createTestId).trigger('click')
      await flushPromises()
      await nextTick()

      const vm = wrapper.vm as unknown as { createPipeline: () => Promise<void> }
      await vm.createPipeline()
      await flushPromises()
      await nextTick()

      expect(postMock).toHaveBeenCalledTimes(2)
      const keys = idempotencyKeys()
      expect(keys[0]).toBe('aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa')
      expect(keys[1]).toBe('bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb')
      expect(randomUUIDSpy).toHaveBeenCalledTimes(2)

      wrapper.unmount()
    } finally {
      randomUUIDSpy.mockRestore()
    }
  })

  it('sends a UUID Idempotency-Key when crypto.randomUUID is unavailable', async () => {
    const realCrypto = globalThis.crypto
    vi.stubGlobal('crypto', { getRandomValues: realCrypto.getRandomValues.bind(realCrypto) })
    try {
      postMock.mockResolvedValueOnce(created())
      const wrapper = await mountList()

      await wrapper.find(createTestId).trigger('click')
      await flushPromises()
      await nextTick()

      expect(postMock).toHaveBeenCalledTimes(1)
      const keys = idempotencyKeys()
      expect(keys[0]).toMatch(UUID_V4)

      wrapper.unmount()
    } finally {
      vi.unstubAllGlobals()
    }
  })

  it('mints a fresh Idempotency-Key after an exhausted name-conflict run', async () => {
    const randomUUIDSpy = vi
      .spyOn(crypto, 'randomUUID')
      .mockReturnValueOnce(uuid('44444444-4444-4444-8444-444444444444'))
      .mockReturnValueOnce(uuid('55555555-5555-4555-8555-555555555555'))
    try {
      for (let attempt = 1; attempt <= 5; attempt += 1) {
        postMock.mockResolvedValueOnce(conflict())
      }
      postMock.mockResolvedValueOnce(created('created-2'))
      const wrapper = await mountList()

      await wrapper.find(createTestId).trigger('click')
      await flushPromises()
      await nextTick()

      expect(postMock).toHaveBeenCalledTimes(5)
      const errorAlert = wrapper.find('[data-testid="pipeline-list-create-error"]')
      expect(errorAlert.exists()).toBe(true)
      expect(errorAlert.find('[data-testid="error-alert-retry"]').exists()).toBe(false)

      await wrapper.find(createTestId).trigger('click')
      await flushPromises()
      await nextTick()

      expect(postMock).toHaveBeenCalledTimes(6)
      const keys = idempotencyKeys()
      expect(keys[0]).toBe('44444444-4444-4444-8444-444444444444')
      expect(keys[4]).toBe('44444444-4444-4444-8444-444444444444')
      expect(keys[5]).toBe('55555555-5555-4555-8555-555555555555')
      expect(randomUUIDSpy).toHaveBeenCalledTimes(2)

      wrapper.unmount()
    } finally {
      randomUUIDSpy.mockRestore()
    }
  })

  it('does not mint an Idempotency-Key when the role may not create', async () => {
    roleMock.value = 'viewer'
    const randomUUIDSpy = vi
      .spyOn(crypto, 'randomUUID')
      .mockReturnValue(uuid('66666666-6666-4666-8666-666666666666'))
    try {
      const wrapper = await mountList()

      expect(wrapper.findAll(createTestId)).toHaveLength(0)
      const vm = wrapper.vm as unknown as { createPipeline: () => Promise<void> }
      await vm.createPipeline()
      await flushPromises()

      expect(postMock).not.toHaveBeenCalled()
      expect(randomUUIDSpy).not.toHaveBeenCalled()

      wrapper.unmount()
    } finally {
      randomUUIDSpy.mockRestore()
    }
  })
})

describe('PipelineListView', () => {
  it('renders without crashing', async () => {
    await router.push('/pipelines')
    await router.isReady()
    const wrapper = mount(PipelineListView, {
      global: {
        plugins: [router],
        stubs: { ErrorAlert: true, FolderTree: true },
      },
    })
    expect(wrapper.exists()).toBe(true)
  })

  it('renders the pipeline name as a keyboard-accessible native link', async () => {
    await router.push('/pipelines')
    await router.isReady()
    mockResponses['/api/v1/pipelines?page_size=100'] = {
      items: [{ id: 'pipe-1', name: 'Demo Pipeline', archived_at: null }],
      total: 1,
      page: 1,
      page_size: 100,
    }
    const wrapper = mount(PipelineListView, {
      global: {
        plugins: [router],
        stubs: { ErrorAlert: true, FolderTree: true },
      },
    })
    await flushPromises()
    await nextTick()

    const row = wrapper.find('[data-testid="pipeline-tree-row-pipe-1"]')
    expect(row.exists()).toBe(true)
    const link = row.find('[data-testid="pipeline-tree-link"]')
    expect(link.exists()).toBe(true)
    expect(link.text()).toContain('Demo Pipeline')
    expect(link.attributes('href')).toBe('/pipelines/pipe-1/editor')
  })

  it('sizes the page to the viewport minus the AppLayout chrome (sibling calc convention, never bare h-screen)', async () => {
    // PipelineEditorView/SchemaEditorView/CompositeEditorView all use
    // h-[calc(100vh-3.5rem)] because /pipelines renders below AppLayout's
    // breadcrumb/banner chrome — a bare h-screen root pushes the bottom of
    // the folder tree and table below the fold. FAR-2547 adds h-chrome-dvh as
    // the dynamic-viewport companion so mobile browser chrome does not hide the
    // bottom; the vh calc stays as the fallback.
    await router.push('/pipelines')
    await router.isReady()
    const wrapper = mount(PipelineListView, {
      global: {
        plugins: [router],
        stubs: { ErrorAlert: true, FolderTree: true },
      },
    })
    const classes = (wrapper.element as HTMLElement).className.split(/\s+/)
    expect(classes).toContain('h-[calc(100vh-3.5rem)]')
    expect(classes).toContain('h-chrome-dvh')
    expect(classes).not.toContain('h-screen')
  })

  it('leaves intentional whitespace below the centralized page header before the content (FAR-2364)', async () => {
    await router.push('/pipelines')
    await router.isReady()
    const wrapper = mount(PipelineListView, {
      global: {
        plugins: [router],
        stubs: { ErrorAlert: true, FolderTree: true },
      },
    })

    // The header is the flex sibling above the folder/content row and does not
    // sit inside a `.page-wide` container, so it owns its own bottom padding.
    // Without it the folder tree and table butted straight against the subtitle.
    const header = wrapper.get('header.page-header')
    expect(header.classes()).toContain('pb-6')
    expect(header.classes()).toContain('pt-6')
  })

  it('renders the search bar with correct testid', async () => {
    await router.push('/pipelines')
    await router.isReady()
    const wrapper = mount(PipelineListView, {
      global: {
        plugins: [router],
        stubs: { ErrorAlert: true, FolderTree: true },
      },
    })
    expect(wrapper.find('[data-testid="filter-bar-search"]').exists()).toBe(true)
  })

  it('renders empty state when no pipelines exist', async () => {
    await router.push('/pipelines')
    await router.isReady()
    const wrapper = mount(PipelineListView, {
      global: {
        plugins: [router],
        stubs: { ErrorAlert: true, FolderTree: true },
      },
    })
    await flushPromises()
    await nextTick()
    expect(wrapper.text()).toContain('No pipelines yet')
  })

  it('renders pipelines when data is returned', async () => {
    mockResponses['/api/v1/pipelines?page_size=100'] = {
      items: [
        { id: 'p1', organisation_id: 'org1', name: 'Test Pipeline', description: 'A test', visibility: 'org', created_at: '2025-01-01T00:00:00Z', updated_at: '2025-01-01T00:00:00Z' },
      ],
      total: 1,
      page: 1,
      page_size: 100,
    }
    await router.push('/pipelines')
    await router.isReady()
    const wrapper = mount(PipelineListView, {
      global: {
        plugins: [router],
        stubs: { ErrorAlert: true, FolderTree: true },
      },
    })
    await flushPromises()
    await nextTick()
    expect(wrapper.text()).toContain('Test Pipeline')
  })

  it('renders many pipelines on mount', async () => {
    const manyPipelines = Array.from({ length: 15 }, (_, i) => ({
      id: `p${i}`, organisation_id: 'org1', name: `Pipeline ${i}`, description: null, visibility: 'org', created_at: '2025-01-01T00:00:00Z', updated_at: '2025-01-01T00:00:00Z',
    }))
    mockResponses['/api/v1/pipelines?page_size=100'] = {
      items: manyPipelines,
      total: 15,
      page: 1,
      page_size: 100,
    }
    await router.push('/pipelines')
    await router.isReady()
    const wrapper = mount(PipelineListView, {
      global: {
        plugins: [router],
        stubs: { ErrorAlert: true, FolderTree: true },
      },
    })
    expect(wrapper.exists()).toBe(true)
  })

  it('skips the PATCH when dropping a pipeline onto another in the same folder', async () => {
    mockResponses['/api/v1/pipelines?page_size=100'] = {
      items: [
        { id: 'p1', organisation_id: 'org1', name: 'Pipeline One', description: null, visibility: 'org', created_at: '2025-01-01T00:00:00Z', updated_at: '2025-01-01T00:00:00Z', folder_id: 'f1' },
        { id: 'p2', organisation_id: 'org1', name: 'Pipeline Two', description: null, visibility: 'org', created_at: '2025-01-01T00:00:00Z', updated_at: '2025-01-01T00:00:00Z', folder_id: 'f1' },
      ],
      total: 2,
      page: 1,
      page_size: 100,
    }
    await router.push('/pipelines')
    await router.isReady()
    const wrapper = mount(PipelineListView, {
      global: {
        plugins: [router],
        stubs: { ErrorAlert: true, FolderTree: true },
      },
    })
    await flushPromises()
    await nextTick()
    const folderTree = wrapper.findComponent({ name: 'FolderTree' })
    folderTree.vm.$emit('move-pipeline', { pipelineId: 'p1', folderId: 'f1' })
    await flushPromises()
    expect(patchMock).not.toHaveBeenCalled()
  })

  it('shows an error banner when a drop-move fails', async () => {
    patchMock.mockRejectedValueOnce(new Error('Move failed'))
    mockResponses['/api/v1/pipelines?page_size=100'] = {
      items: [
        { id: 'p1', organisation_id: 'org1', name: 'Pipeline One', description: null, visibility: 'org', created_at: '2025-01-01T00:00:00Z', updated_at: '2025-01-01T00:00:00Z', folder_id: 'f1' },
        { id: 'p2', organisation_id: 'org1', name: 'Pipeline Two', description: null, visibility: 'org', created_at: '2025-01-01T00:00:00Z', updated_at: '2025-01-01T00:00:00Z', folder_id: null },
      ],
      total: 2,
      page: 1,
      page_size: 100,
    }
    await router.push('/pipelines')
    await router.isReady()
    const wrapper = mount(PipelineListView, {
      global: {
        plugins: [router],
        // ErrorAlert NOT stubbed here: the drop-move banner is a real
        // ErrorAlert now, and the test asserts its rendered message + dismiss.
        stubs: { FolderTree: true },
      },
    })
    await flushPromises()
    await nextTick()
    const folderTree = wrapper.findComponent({ name: 'FolderTree' })
    folderTree.vm.$emit('move-pipeline', { pipelineId: 'p2', folderId: 'f1' })
    await flushPromises()
    expect(patchMock).toHaveBeenCalled()
    const banner = wrapper.find('[data-testid="pipeline-list-move-error"]')
    expect(banner.exists()).toBe(true)
    expect(banner.text()).toContain('Move failed')

    // The banner's dismiss control clears the move error and hides the banner.
    // The top-level banner uses the icon-only dismiss (dismissIcon): the
    // accessible name comes from aria-label, not a visible text label.
    const closeButton = banner.find('[data-testid="error-alert-dismiss"]')
    expect(closeButton.exists()).toBe(true)
    expect(closeButton.attributes('aria-label')).toBe('Close')
    expect(closeButton.text()).toBe('')
    expect(closeButton.find('svg').exists()).toBe(true)
    await closeButton.trigger('click')
    await nextTick()
    expect(wrapper.find('[data-testid="pipeline-list-move-error"]').exists()).toBe(false)
  })

  it('persists folder expansion state across remounts', async () => {
    mockResponses['/api/v1/pipeline-folders'] = [
      { id: 'f1', organisation_id: 'org1', name: 'Folder One', parent_id: null, sort_order: 0 },
    ]
    mockResponses['/api/v1/pipelines?page_size=100'] = {
      items: [
        { id: 'p1', organisation_id: 'org1', name: 'Pipeline A', description: null, visibility: 'org', created_at: '2025-01-01T00:00:00Z', updated_at: '2025-01-01T00:00:00Z', folder_id: 'f1' },
      ],
      total: 1,
      page: 1,
      page_size: 100,
    }
    await router.push('/pipelines')
    await router.isReady()
    const wrapper = mount(PipelineListView, {
      global: {
        plugins: [router],
        stubs: { ErrorAlert: true, FolderTree: true },
      },
    })
    await flushPromises()
    await nextTick()

    // Folder is collapsed initially — children are not rendered
    const toggle = wrapper.find('[data-testid="pipeline-tree-folder-toggle"]')
    expect(toggle.exists()).toBe(true)
    expect(toggle.attributes('aria-expanded')).toBe('false')
    expect(wrapper.find('[data-testid="pipeline-tree-row-p1"]').exists()).toBe(false)

    // Toggle expands the folder and persists the set to localStorage
    await toggle.trigger('click')
    await nextTick()
    expect(wrapper.find('[data-testid="pipeline-tree-row-p1"]').exists()).toBe(true)
    expect(JSON.parse(localStorage.getItem(EXPANDED_FOLDERS_STORAGE_KEY) || '[]')).toContain('f1')

    // Unmount and remount: the expanded set survives via localStorage
    wrapper.unmount()
    const wrapper2 = mount(PipelineListView, {
      global: {
        plugins: [router],
        stubs: { ErrorAlert: true, FolderTree: true },
      },
    })
    await flushPromises()
    await nextTick()
    expect(wrapper2.find('[data-testid="pipeline-tree-row-p1"]').exists()).toBe(true)
  })

  it('offers a "Run as variant" action that deep-links to the variant compare page with the pipeline id', async () => {
    mockResponses['/api/v1/pipelines?page_size=100'] = {
      items: [
        { id: 'p1', organisation_id: 'org1', name: 'Deep Link Pipe', description: null, visibility: 'org', created_at: '2025-01-01T00:00:00Z', updated_at: '2025-01-01T00:00:00Z' },
      ],
      total: 1,
      page: 1,
      page_size: 100,
    }
    await router.push('/pipelines')
    await router.isReady()
    const wrapper = mount(PipelineListView, {
      global: {
        plugins: [router],
        stubs: {
          ErrorAlert: true,
          FolderTree: true,
          Menu: {
            props: ['model', 'popup'],
            template: '<div />',
            methods: { toggle: () => false },
          },
        },
      },
    })
    await flushPromises()
    await nextTick()

    const vm = wrapper.vm as unknown as {
      openActionMenu: (event: MouseEvent, p: unknown) => void
      actionMenuItems: Array<{ label: string; command: () => void }>
    }
    vm.openActionMenu({} as MouseEvent, { id: 'p1' })
    await nextTick()

    const runAsVariant = vm.actionMenuItems.find(i => i.label === 'Run as variant')
    expect(runAsVariant).toBeDefined()
    runAsVariant!.command()
    expect(router.push).toHaveBeenCalledWith({ path: '/variants/compare', query: { pipeline_id: 'p1' } })
  })

  it('auto-expands the selected folder and reflects expanded state in the toggle', async () => {
    mockResponses['/api/v1/pipeline-folders'] = [
      { id: 'f1', organisation_id: 'org1', name: 'Folder One', parent_id: null, sort_order: 0 },
    ]
    mockResponses['/api/v1/pipelines?page_size=100'] = {
      items: [
        { id: 'p1', organisation_id: 'org1', name: 'Pipeline A', description: null, visibility: 'org', created_at: '2025-01-01T00:00:00Z', updated_at: '2025-01-01T00:00:00Z', folder_id: 'f1' },
      ],
      total: 1,
      page: 1,
      page_size: 100,
    }
    await router.push('/pipelines')
    await router.isReady()
    const wrapper = mount(PipelineListView, {
      global: {
        plugins: [router],
        stubs: { ErrorAlert: true, FolderTree: true },
      },
    })
    await flushPromises()
    await nextTick()

    // Selecting the folder auto-expands its children even when not in expandedFolders
    wrapper.findComponent({ name: 'FolderTree' }).vm.$emit('select-folder', 'f1')
    await flushPromises()
    await nextTick()

    expect(wrapper.find('[data-testid="pipeline-tree-row-p1"]').exists()).toBe(true)
    const toggle = wrapper.find('[data-testid="pipeline-tree-folder-toggle"]')
    expect(toggle.attributes('aria-expanded')).toBe('true')
  })

  it('navigates back to the pipeline root from the folder breadcrumb', async () => {
    mockResponses['/api/v1/pipeline-folders'] = [
      { id: 'f1', organisation_id: 'org1', name: 'Folder One', parent_id: null, sort_order: 0 },
    ]
    mockResponses['/api/v1/pipelines?page_size=100'] = {
      items: [
        { id: 'p1', organisation_id: 'org1', name: 'Pipeline A', description: null, visibility: 'org', created_at: '2025-01-01T00:00:00Z', updated_at: '2025-01-01T00:00:00Z', folder_id: 'f1' },
      ],
      total: 1,
      page: 1,
      page_size: 100,
    }
    await router.push('/pipelines')
    await router.isReady()
    const wrapper = mount(PipelineListView, {
      global: {
        plugins: [router],
        stubs: { ErrorAlert: true, FolderTree: true },
      },
    })
    await flushPromises()
    await nextTick()

    wrapper.findComponent({ name: 'FolderTree' }).vm.$emit('select-folder', 'f1')
    await flushPromises()
    await nextTick()

    const breadcrumbRoot = wrapper.find('[data-testid="pipeline-list-breadcrumb-root"]')
    expect(breadcrumbRoot.exists()).toBe(true)

    // Clicking the root crumb resets the folder selection back to "all".
    await breadcrumbRoot.trigger('click')
    await flushPromises()
    await nextTick()
    expect(wrapper.find('[data-testid="pipeline-list-breadcrumb-root"]').exists()).toBe(false)
  })

  it('renders an accessible modal dialog', async () => {
    const pipeline = { id: 'p1', organisation_id: 'org1', name: 'Rename Me', description: null, visibility: 'org', created_at: '2025-01-01T00:00:00Z', updated_at: '2025-01-01T00:00:00Z' }
    mockResponses['/api/v1/pipelines?page_size=100'] = { items: [pipeline], total: 1, page: 1, page_size: 100 }
    await router.push('/pipelines')
    await router.isReady()
    // Attach to the document: @vue/test-utils mounts detached by default, but
    // PrimeVue teleports the dialog to <body> and focus/escape assertions rely
    // on the live document (and on PrimeVue's real enter/leave transition hooks,
    // which bind the document-level Escape listener — so the transition stub
    // that the test harness normally applies is disabled here).
    const wrapper = mount(PipelineListView, {
      attachTo: document.body,
      global: { plugins: [router], stubs: { ErrorAlert: true, FolderTree: true, transition: false } },
    })
    await flushPromises()
    await nextTick()

    const vm = wrapper.vm as unknown as { openRename: (p: typeof pipeline) => void; showRenameDialog: boolean }
    vm.openRename(pipeline)
    await nextTick()
    await settle()

    // FormDialog wraps PrimeVue's Dialog, which owns the modal semantics:
    // role=dialog, aria-modal, a labelled header, focus trapping and Escape.
    const dialog = lastDialogByText('Rename Pipeline')
    expect(dialog).not.toBeNull()
    expect(dialog!.getAttribute('role')).toBe('dialog')
    expect(dialog!.getAttribute('aria-modal')).toBe('true')
    expect(dialog!.getAttribute('aria-labelledby')).toBeTruthy()
    expect(dialog!.querySelector('[data-testid="pipeline-list-rename-cancel"]')).not.toBeNull()
    expect(dialog!.querySelector('[data-testid="pipeline-list-rename-save"]')).not.toBeNull()

    // Focus trap: PrimeVue brackets the modal with hidden focusable sentinels at
    // each edge; focusing an edge sentinel wraps focus back to the opposite
    // control inside the dialog, so Tab can never leave it.
    const firstSentinel = dialog!.querySelector<HTMLElement>('[data-pc-section="firstfocusableelement"]')
    const lastSentinel = dialog!.querySelector<HTMLElement>('[data-pc-section="lastfocusableelement"]')
    expect(firstSentinel).not.toBeNull()
    expect(lastSentinel).not.toBeNull()

    const focusables = Array.from(
      dialog!.querySelectorAll<HTMLElement>('a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])'),
    ).filter((el) => !el.classList.contains('p-hidden-focusable'))
    expect(focusables.length).toBeGreaterThan(1)
    const firstControl = focusables[0]
    const lastControl = focusables[focusables.length - 1]

    // Tab from the last control reaches the trailing sentinel and wraps to the
    // first control; Shift+Tab from the first control wraps to the last.
    lastControl.focus()
    expect(document.activeElement).toBe(lastControl)
    lastSentinel!.focus()
    await nextTick()
    expect(document.activeElement).toBe(firstControl)

    firstControl.focus()
    expect(document.activeElement).toBe(firstControl)
    firstSentinel!.focus()
    await nextTick()
    expect(document.activeElement).toBe(lastControl)

    // Escape closes the dialog (PrimeVue listens for Escape on the document
    // and matches event.code, not event.key).
    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', code: 'Escape' }))
    await nextTick()
    await settle()
    expect(vm.showRenameDialog).toBe(false)
    wrapper.unmount()
  })

  it('renders a Nodes column showing each pipeline node_count from the list response', async () => {
    mockResponses['/api/v1/pipelines?page_size=100'] = {
      items: [
        { id: 'p1', organisation_id: 'org1', name: 'Three Nodes', description: null, visibility: 'org', created_at: '2025-01-01T00:00:00Z', updated_at: '2025-01-01T00:00:00Z', node_count: 3 },
        { id: 'p2', organisation_id: 'org1', name: 'No Count Yet', description: null, visibility: 'org', created_at: '2025-01-01T00:00:00Z', updated_at: '2025-01-01T00:00:00Z' },
      ],
      total: 2,
      page: 1,
      page_size: 100,
    }
    await router.push('/pipelines')
    await router.isReady()
    const wrapper = mount(PipelineListView, {
      global: {
        plugins: [router],
        stubs: { ErrorAlert: true, FolderTree: true },
      },
    })
    await flushPromises()
    await nextTick()

    const headers = wrapper.findAll('th')
    const nodesHeader = headers.find(h => h.text() === 'Nodes')
    expect(nodesHeader).toBeDefined()
    expect(nodesHeader!.attributes('scope')).toBe('col')
    // Backend always sends node_count (additive default 0) — a missing value
    // still renders the sensible 0, never "undefined".
    expect(wrapper.text()).toContain('Three Nodes')
    const rowCells = wrapper.findAll('td').map(td => td.text())
    expect(rowCells).toContain('3')
    expect(rowCells).toContain('0')
  })

  it('caps page_size at the backend maximum of 100 for runs and triggers fetches (no 422s)', async () => {
    // Backend caps page_size at le=100 on /api/v1/runs and /api/v1/triggers;
    // requesting 500 logs a 422 in the console on every page visit.
    mockResponses['/api/v1/pipelines?page_size=100'] = {
      items: [
        { id: 'p1', organisation_id: 'org1', name: 'Test Pipeline', description: null, visibility: 'org', created_at: '2025-01-01T00:00:00Z', updated_at: '2025-01-01T00:00:00Z' },
      ],
      total: 1,
      page: 1,
      page_size: 100,
    }
    await router.push('/pipelines')
    await router.isReady()
    mount(PipelineListView, {
      global: {
        plugins: [router],
        stubs: { ErrorAlert: true, FolderTree: true },
      },
    })
    await flushPromises()
    await nextTick()

    const calls = (api.GET as unknown as ReturnType<typeof vi.fn>).mock.calls as Array<[string, { params?: { query?: { page_size?: number } } }]>
    const fetchCalls = calls.filter(([url]) => url === '/api/v1/runs' || url === '/api/v1/triggers')
    expect(fetchCalls.length).toBeGreaterThan(0)
    for (const [url, options] of fetchCalls) {
      expect(options?.params?.query?.page_size, `${url} page_size must be clamped to the backend max`).toBeLessThanOrEqual(100)
    }
  })

  it('sends only declared query parameters on the last-run fetch (FAR-2957)', async () => {
    // `sort_by`/`sort_order` are not declared on GET /api/v1/runs and the list
    // is always newest-first, so the API now rejects them as undeclared (422).
    mockResponses['/api/v1/pipelines?page_size=100'] = { items: [], total: 0, page: 1, page_size: 100 }
    await router.push('/pipelines')
    await router.isReady()
    mount(PipelineListView, {
      global: {
        plugins: [router],
        stubs: { ErrorAlert: true, FolderTree: true },
      },
    })
    await flushPromises()
    await nextTick()

    const calls = (api.GET as unknown as ReturnType<typeof vi.fn>).mock.calls as Array<[string, { params?: { query?: Record<string, unknown> } }]>
    const runsCalls = calls.filter(([url]) => url === '/api/v1/runs')
    expect(runsCalls.length).toBeGreaterThan(0)
    for (const [, options] of runsCalls) {
      expect(Object.keys(options?.params?.query ?? {}).sort()).toEqual(['page_size'])
    }
  })

  it('opens the delete confirmation dialog and renders its i18n copy', async () => {
    const pipeline = { id: 'p1', organisation_id: 'org1', name: 'Delete Me', description: null, visibility: 'org', created_at: '2025-01-01T00:00:00Z', updated_at: '2025-01-01T00:00:00Z' }
    mockResponses['/api/v1/pipelines?page_size=100'] = { items: [pipeline], total: 1, page: 1, page_size: 100 }
    await router.push('/pipelines')
    await router.isReady()
    const wrapper = mount(PipelineListView, {
      global: { plugins: [router], stubs: { ErrorAlert: true, FolderTree: true } },
    })
    await flushPromises()
    await nextTick()

    const vm = wrapper.vm as unknown as { openDelete: (p: typeof pipeline) => void }
    vm.openDelete(pipeline)
    await nextTick()

    const dialog = lastDialogByText('Delete Pipeline')
    expect(dialog).not.toBeNull()
    // The UX-sweep i18n strings for the delete confirm dialog must render.
    expect(dialog!.textContent).toContain('Are you sure? This permanently deletes the pipeline and all its runs.')
    expect(dialog!.querySelector('[data-testid="pipeline-list-delete-cancel"]')).not.toBeNull()
    expect(dialog!.querySelector('[data-testid="pipeline-list-delete-confirm"]')).not.toBeNull()
    wrapper.unmount()
  })

  it('opens the move-to-folder dialog and renders the folder choices with icons', async () => {
    mockResponses['/api/v1/pipeline-folders'] = [
      { id: 'f1', organisation_id: 'org1', name: 'Folder One', parent_id: null, sort_order: 0 },
    ]
    const pipeline = { id: 'p1', organisation_id: 'org1', name: 'Move Me', description: null, visibility: 'org', created_at: '2025-01-01T00:00:00Z', updated_at: '2025-01-01T00:00:00Z', folder_id: null }
    mockResponses['/api/v1/pipelines?page_size=100'] = { items: [pipeline], total: 1, page: 1, page_size: 100 }
    await router.push('/pipelines')
    await router.isReady()
    const wrapper = mount(PipelineListView, {
      global: { plugins: [router], stubs: { ErrorAlert: true, FolderTree: true } },
    })
    await flushPromises()
    await nextTick()

    const vm = wrapper.vm as unknown as { openMoveToFolder: (p: typeof pipeline) => void }
    vm.openMoveToFolder(pipeline)
    await flushPromises()
    await nextTick()

    const dialog = lastDialogByText('Move to Folder')
    expect(dialog).not.toBeNull()
    // The folder choices (with their lucide icons) and the "No folder" option
    // introduced by the UX sweep must render.
    expect(dialog!.textContent).toContain('Folder One')
    expect(dialog!.textContent).toContain('No folder')
    expect(dialog!.querySelector('[data-testid="pipeline-list-move-cancel"]')).not.toBeNull()
    expect(dialog!.querySelector('[data-testid="pipeline-list-move-save"]')).not.toBeNull()
    wrapper.unmount()
  })

  it('resolves the Last Run and Trigger columns from the runs/triggers APIs', async () => {
    const pipeline = { id: 'p1', organisation_id: 'org1', name: 'Dated Pipe', description: null, visibility: 'org', created_at: '2025-01-01T00:00:00Z', updated_at: '2025-01-01T00:00:00Z' }
    mockResponses['/api/v1/pipelines?page_size=100'] = { items: [pipeline], total: 1, page: 1, page_size: 100 }
    mockResponses['/api/v1/runs'] = { items: [{ id: 'r1', pipeline_id: 'p1', created_at: '2025-03-04T05:06:07Z' }], total: 1, page: 1, page_size: 100 }
    mockResponses['/api/v1/triggers'] = { items: [{ id: 't1', pipeline_id: 'p1', trigger_type: 'webhook' }], total: 1, page: 1, page_size: 100 }
    await router.push('/pipelines')
    await router.isReady()
    const wrapper = mount(PipelineListView, {
      global: { plugins: [router], stubs: { ErrorAlert: true, FolderTree: true } },
    })
    await flushPromises()
    await nextTick()
    await flushPromises()
    await nextTick()
    // Last Run column must resolve from the newest run for the pipeline.
    expect(wrapper.text()).toContain('2025')
    // Trigger column must resolve from the newest trigger for the pipeline.
    expect(wrapper.text()).toContain('webhook')
  })

  it('filters the table by search term and shows the no-match state', async () => {
    mockResponses['/api/v1/pipelines?page_size=100'] = {
      items: [
        { id: 'p1', organisation_id: 'org1', name: 'Alpha Pipeline', description: 'first', visibility: 'org', created_at: '2025-01-01T00:00:00Z', updated_at: '2025-01-01T00:00:00Z' },
        { id: 'p2', organisation_id: 'org1', name: 'Beta Pipeline', description: 'second', visibility: 'org', created_at: '2025-01-01T00:00:00Z', updated_at: '2025-01-01T00:00:00Z' },
      ],
      total: 2,
      page: 1,
      page_size: 100,
    }
    await router.push('/pipelines')
    await router.isReady()
    const wrapper = mount(PipelineListView, {
      global: { plugins: [router], stubs: { ErrorAlert: true, FolderTree: true } },
    })
    await flushPromises()
    await nextTick()

    const vm = wrapper.vm as unknown as { search: string }
    vm.search = 'alpha'
    await nextTick()
    expect(wrapper.text()).toContain('Alpha Pipeline')
    expect(wrapper.text()).not.toContain('Beta Pipeline')

    // A search with no matches swaps the table for the empty-search state.
    vm.search = 'zzz-no-match'
    await nextTick()
    expect(wrapper.text()).toContain('No pipelines match your search')
  })

  it('keeps the row action menu separate from the pipeline navigation link', async () => {
    const pipeline = { id: 'p1', organisation_id: 'org1', name: 'Click Me', description: null, visibility: 'org', created_at: '2025-01-01T00:00:00Z', updated_at: '2025-01-01T00:00:00Z' }
    mockResponses['/api/v1/pipelines?page_size=100'] = { items: [pipeline], total: 1, page: 1, page_size: 100 }
    await router.push('/pipelines')
    await router.isReady()
    const wrapper = mount(PipelineListView, {
      global: { plugins: [router], stubs: { ErrorAlert: true, FolderTree: true } },
    })
    await flushPromises()
    await nextTick()
    const row = wrapper.find('[data-testid="pipeline-tree-row-p1"]')
    expect(row.find('a').attributes('href')).toBe('/pipelines/p1/editor')
    expect(row.find('[data-testid="pipeline-list-action-menu"]').exists()).toBe(true)
    expect(row.attributes('tabindex')).toBeUndefined()
  })

  it('drops a pipeline onto a folder row in the table to move it', async () => {
    mockResponses['/api/v1/pipeline-folders'] = [
      { id: 'f1', organisation_id: 'org1', name: 'Folder One', parent_id: null, sort_order: 0 },
      { id: 'f2', organisation_id: 'org1', name: 'Folder Two', parent_id: null, sort_order: 1 },
    ]
    mockResponses['/api/v1/pipelines?page_size=100'] = {
      items: [
        { id: 'p1', organisation_id: 'org1', name: 'Drag Pipe', description: null, visibility: 'org', created_at: '2025-01-01T00:00:00Z', updated_at: '2025-01-01T00:00:00Z', folder_id: 'f1' },
        { id: 'p2', organisation_id: 'org1', name: 'Other Pipe', description: null, visibility: 'org', created_at: '2025-01-01T00:00:00Z', updated_at: '2025-01-01T00:00:00Z', folder_id: 'f2' },
      ],
      total: 2,
      page: 1,
      page_size: 100,
    }
    // Expand both folders so their rows render for the drag interaction.
    localStorage.setItem(EXPANDED_FOLDERS_STORAGE_KEY, JSON.stringify(['f1', 'f2']))
    await router.push('/pipelines')
    await router.isReady()
    const wrapper = mount(PipelineListView, {
      global: { plugins: [router], stubs: { ErrorAlert: true, FolderTree: true } },
    })
    await flushPromises()
    await nextTick()

    const dataTransfer = {
      store: {} as Record<string, string>,
      setData(k: string, v: string) { this.store[k] = v },
      getData(k: string) { return this.store[k] },
      effectAllowed: '',
    }
    const row = wrapper.find('[data-testid="pipeline-tree-row-p1"]')
    const ds = new Event('dragstart') as unknown as DragEvent
    ;(ds as unknown as { dataTransfer: unknown }).dataTransfer = dataTransfer
    row.element.dispatchEvent(ds)

    const folderRows = wrapper.findAll('[data-testid="pipeline-tree-folder-row"]')
    const targetFolderRow = folderRows.find(r => r.text().includes('Folder Two'))
    expect(targetFolderRow).toBeDefined()
    const drop = new Event('drop') as unknown as DragEvent
    ;(drop as unknown as { dataTransfer: unknown }).dataTransfer = dataTransfer
    targetFolderRow!.element.dispatchEvent(drop)
    await flushPromises()
    expect(patchMock).toHaveBeenCalled()
  })

  it('drops a pipeline onto another pipeline row to move it, and ignores a self-drop', async () => {
    mockResponses['/api/v1/pipeline-folders'] = [
      { id: 'f1', organisation_id: 'org1', name: 'Folder One', parent_id: null, sort_order: 0 },
      { id: 'f2', organisation_id: 'org1', name: 'Folder Two', parent_id: null, sort_order: 1 },
    ]
    localStorage.setItem(EXPANDED_FOLDERS_STORAGE_KEY, JSON.stringify(['f1', 'f2']))
    mockResponses['/api/v1/pipelines?page_size=100'] = {
      items: [
        { id: 'p1', organisation_id: 'org1', name: 'Dragged', description: null, visibility: 'org', created_at: '2025-01-01T00:00:00Z', updated_at: '2025-01-01T00:00:00Z', folder_id: 'f1' },
        { id: 'p2', organisation_id: 'org1', name: 'Target', description: null, visibility: 'org', created_at: '2025-01-01T00:00:00Z', updated_at: '2025-01-01T00:00:00Z', folder_id: 'f2' },
        { id: 'p3', organisation_id: 'org1', name: 'Rootless', description: null, visibility: 'org', created_at: '2025-01-01T00:00:00Z', updated_at: '2025-01-01T00:00:00Z', folder_id: null },
      ],
      total: 3,
      page: 1,
      page_size: 100,
    }
    await router.push('/pipelines')
    await router.isReady()
    const wrapper = mount(PipelineListView, {
      global: { plugins: [router], stubs: { ErrorAlert: true, FolderTree: true } },
    })
    await flushPromises()
    await nextTick()

    const dataTransfer = {
      store: { 'text/plain': 'p1' } as Record<string, string>,
      setData(k: string, v: string) { this.store[k] = v },
      getData(k: string) { return this.store[k] },
      effectAllowed: '',
    }
    const dispatchDrop = (row: ReturnType<typeof wrapper.find>) => {
      const drop = new Event('drop') as unknown as DragEvent
      ;(drop as unknown as { dataTransfer: unknown }).dataTransfer = dataTransfer
      row.element.dispatchEvent(drop)
    }

    // A drop carrying no pipeline id is a no-op (left operand short-circuits).
    const emptyTransfer = { getData: () => '', setData: () => {}, effectAllowed: '' }
    const emptyDrop = new Event('drop') as unknown as DragEvent
    ;(emptyDrop as unknown as { dataTransfer: unknown }).dataTransfer = emptyTransfer
    wrapper.find('[data-testid="pipeline-tree-row-p2"]').element.dispatchEvent(emptyDrop)
    await flushPromises()
    expect(patchMock).not.toHaveBeenCalled()

    // Dropping onto itself is a no-op: the handler's guard must skip the move.
    dispatchDrop(wrapper.find('[data-testid="pipeline-tree-row-p1"]'))
    await flushPromises()
    expect(patchMock).not.toHaveBeenCalled()

    // Dropping onto a pipeline with no folder moves it back to the root.
    dispatchDrop(wrapper.find('[data-testid="pipeline-tree-row-p3"]'))
    await flushPromises()
    expect(patchMock).toHaveBeenCalled()

    // Dropping onto a different pipeline row moves it into that row's folder.
    patchMock.mockClear()
    dispatchDrop(wrapper.find('[data-testid="pipeline-tree-row-p2"]'))
    await flushPromises()
    expect(patchMock).toHaveBeenCalled()
    wrapper.unmount()
  })

  it('renames a pipeline via the action menu and persists the new name', async () => {
    const pipeline = { id: 'p1', organisation_id: 'org1', name: 'Old Name', description: null, visibility: 'org', created_at: '2025-01-01T00:00:00Z', updated_at: '2025-01-01T00:00:00Z' }
    mockResponses['/api/v1/pipelines?page_size=100'] = { items: [pipeline], total: 1, page: 1, page_size: 100 }
    await router.push('/pipelines')
    await router.isReady()
    const wrapper = mount(PipelineListView, {
      global: { plugins: [router], stubs: { ErrorAlert: true, FolderTree: true } },
    })
    await flushPromises()
    await nextTick()

    const vm = wrapper.vm as unknown as { openActionMenu: (e: MouseEvent, p: unknown) => void; actionMenuItems: Array<{ label: string; command: () => void }> }
    vm.openActionMenu({} as MouseEvent, pipeline)
    await nextTick()
    const rename = vm.actionMenuItems.find(i => i.label === 'Rename')
    expect(rename).toBeDefined()
    rename!.command()
    await nextTick()

    const dialog = lastDialogByText('Rename Pipeline')
    expect(dialog).not.toBeNull()
    const input = dialog!.querySelector('#pipelinelistview-field-1') as HTMLInputElement
    expect(input).not.toBeNull()
    input.value = 'New Name'
    input.dispatchEvent(new Event('input'))
    await nextTick()
    buttonByTestId(dialog!, 'pipeline-list-rename-save')!.click()
    await flushPromises()
    expect((api.PATCH as unknown as ReturnType<typeof vi.fn>).mock.calls.length).toBeGreaterThan(0)
  })

  it('archives and unarchives a pipeline via the action menu', async () => {
    const pipeline = { id: 'p1', organisation_id: 'org1', name: 'Archive Me', description: null, visibility: 'org', created_at: '2025-01-01T00:00:00Z', updated_at: '2025-01-01T00:00:00Z' }
    mockResponses['/api/v1/pipelines?page_size=100'] = { items: [pipeline], total: 1, page: 1, page_size: 100 }
    await router.push('/pipelines')
    await router.isReady()
    const wrapper = mount(PipelineListView, {
      global: { plugins: [router], stubs: { ErrorAlert: true, FolderTree: true } },
    })
    await flushPromises()
    await nextTick()

    const vm = wrapper.vm as unknown as { openActionMenu: (e: MouseEvent, p: unknown) => void; actionMenuItems: Array<{ label: string; command: () => void }> }
    vm.openActionMenu({} as MouseEvent, pipeline)
    await nextTick()
    const archive = vm.actionMenuItems.find(i => i.label === 'Archive')
    expect(archive).toBeDefined()
    archive!.command()
    await flushPromises()
    expect(postMock).toHaveBeenCalledWith('/api/v1/pipelines/{pipeline_id}/archive', expect.objectContaining({ params: { path: { pipeline_id: 'p1' } } }))

    // Exercise the Unarchive branch by selecting an already-archived pipeline.
    vm.openActionMenu({} as MouseEvent, { ...pipeline, archived_at: '2025-02-02T00:00:00Z' })
    await nextTick()
    const unarchive = vm.actionMenuItems.find(i => i.label === 'Unarchive')
    expect(unarchive).toBeDefined()
    unarchive!.command()
    await flushPromises()
    expect(postMock).toHaveBeenCalledWith('/api/v1/pipelines/{pipeline_id}/unarchive', expect.objectContaining({ params: { path: { pipeline_id: 'p1' } } }))
  })

  // FAR-1530: per-pipeline Paused execution state (list half).
  it('pauses a running pipeline from the action menu', async () => {
    const running = { id: 'p1', organisation_id: 'org1', name: 'Pause Me', description: null, visibility: 'org', created_at: '2025-01-01T00:00:00Z', updated_at: '2025-01-01T00:00:00Z', archived_at: null, run_enabled: true }
    mockResponses['/api/v1/pipelines?page_size=100'] = { items: [running], total: 1, page: 1, page_size: 100 }
    await router.push('/pipelines')
    await router.isReady()
    const wrapper = mount(PipelineListView, {
      global: { plugins: [router], stubs: { ErrorAlert: true, FolderTree: true } },
    })
    await flushPromises()
    await nextTick()

    const vm = wrapper.vm as unknown as { openActionMenu: (e: MouseEvent, p: unknown) => void; actionMenuItems: Array<{ label: string; command: () => void }> }
    vm.openActionMenu({} as MouseEvent, running)
    await nextTick()

    const pause = vm.actionMenuItems.find(i => i.label === 'Pause')
    expect(pause).toBeDefined()
    // A running pipeline must not offer Resume.
    expect(vm.actionMenuItems.find(i => i.label === 'Resume')).toBeUndefined()
    pause!.command()
    await flushPromises()
    expect(postMock).toHaveBeenCalledWith('/api/v1/pipelines/{pipeline_id}/pause', expect.objectContaining({ params: { path: { pipeline_id: 'p1' } } }))

    // The row must not claim the pipeline is paused before the state changes.
    expect(wrapper.find('[data-testid="pipeline-list-paused-badge"]').exists()).toBe(false)
  })

  it('badges a paused row and flips the action to Resume, blocked while the circuit breaker is tripped', async () => {
    const paused = { id: 'p1', organisation_id: 'org1', name: 'Paused', description: null, visibility: 'org', created_at: '2025-01-01T00:00:00Z', updated_at: '2025-01-01T00:00:00Z', archived_at: null, run_enabled: false, run_disabled_reason: 'operator' }
    mockResponses['/api/v1/pipelines?page_size=100'] = { items: [paused], total: 1, page: 1, page_size: 100 }
    await router.push('/pipelines')
    await router.isReady()
    const wrapper = mount(PipelineListView, {
      global: { plugins: [router], stubs: { ErrorAlert: true, FolderTree: true } },
    })
    await flushPromises()
    await nextTick()

    expect(wrapper.find('[data-testid="pipeline-list-paused-badge"]').exists()).toBe(true)

    const vm = wrapper.vm as unknown as { openActionMenu: (e: MouseEvent, p: unknown) => void; actionMenuItems: Array<{ label: string; command: () => void; disabled?: boolean; tooltip?: string }> }
    vm.openActionMenu({} as MouseEvent, paused)
    await nextTick()

    const resume = vm.actionMenuItems.find(i => i.label === 'Resume')
    expect(resume).toBeDefined()
    expect(vm.actionMenuItems.find(i => i.label === 'Pause')).toBeUndefined()
    expect(resume!.disabled).toBe(false)
    resume!.command()
    await flushPromises()
    expect(postMock).toHaveBeenCalledWith('/api/v1/pipelines/{pipeline_id}/resume', expect.objectContaining({ params: { path: { pipeline_id: 'p1' } } }))

    // A circuit-breaker pause can only be cleared by an org admin, so the
    // menu must block Resume (PrimeVue's Menuitem refuses the click on a
    // `disabled` item) and carry a tooltip explaining why.
    const tripped = { ...paused, run_disabled_reason: 'circuit_breaker' }
    vm.openActionMenu({} as MouseEvent, tripped)
    await nextTick()
    const blocked = vm.actionMenuItems.find(i => i.label === 'Resume')
    expect(blocked?.disabled).toBe(true)
    expect(blocked?.tooltip).toBeTruthy()
  })

  // A11Y-3 (PR #2905 review): the action-menu item root must stay an <a>.
  // PrimeVue 4.5.5's Menu.onEnterKey activates the focused item by finding
  // `a[data-pc-section="itemlink"]` inside the focused `li` and clicking it;
  // with a <button> that selector misses and the fallback click lands on the
  // `li`, so list-focus -> ArrowDown -> Enter never runs the command. The
  // stub renders the `item` slot exactly as PrimeVue's Menuitem does, so a
  // future tag swap fails here rather than only in a real browser.
  it('renders action menu items as the anchor PrimeVue keyboard activation requires', async () => {
    const pipeline = { id: 'p1', organisation_id: 'org1', name: 'Anchor Me', description: null, visibility: 'org', created_at: '2025-01-01T00:00:00Z', updated_at: '2025-01-01T00:00:00Z', archived_at: null, run_enabled: true }
    mockResponses['/api/v1/pipelines?page_size=100'] = { items: [pipeline], total: 1, page: 1, page_size: 100 }
    await router.push('/pipelines')
    await router.isReady()
    const wrapper = mount(PipelineListView, {
      global: {
        plugins: [router],
        stubs: {
          ErrorAlert: true,
          FolderTree: true,
          Menu: {
            props: ['model', 'popup'],
            template: `<div><template v-for="item in model" :key="item.label"><slot name="item" :item="item" :label="item.label" :props="{ action: { tabindex: -1, 'data-pc-section': 'itemlink' }, label: {} }" /></template></div>`,
            methods: { toggle: () => false },
          },
        },
      },
    })
    await flushPromises()
    await nextTick()

    const vm = wrapper.vm as unknown as { openActionMenu: (e: MouseEvent, p: unknown) => void }
    vm.openActionMenu({} as MouseEvent, pipeline)
    await nextTick()

    const itemLink = wrapper.find('[data-pc-section="itemlink"]')
    expect(itemLink.exists()).toBe(true)
    expect(itemLink.element.tagName).toBe('A')
    wrapper.unmount()
  })

  // The wide pipeline table scrolls horizontally, so the scroll viewport must
  // be keyboard-reachable (WCAG 2.1.1; axe `scrollable-region-focusable`) and
  // announced by its sr-only scroll instruction. Web:S6845 is scoped-ignored
  // for this file because the rule does not model scrollable containers.
  it('keeps the table scroll region keyboard-focusable and described', async () => {
    const pipeline = { id: 'p1', organisation_id: 'org1', name: 'Scroll Me', description: null, visibility: 'org', created_at: '2025-01-01T00:00:00Z', updated_at: '2025-01-01T00:00:00Z', archived_at: null, run_enabled: true }
    mockResponses['/api/v1/pipelines?page_size=100'] = { items: [pipeline], total: 1, page: 1, page_size: 100 }
    await router.push('/pipelines')
    await router.isReady()
    const wrapper = mount(PipelineListView, {
      global: { plugins: [router], stubs: { ErrorAlert: true, FolderTree: true } },
    })
    await flushPromises()
    await nextTick()

    const scrollRegion = wrapper.find('[aria-describedby="pipeline-list-table-scroll-instructions"]')
    expect(scrollRegion.exists()).toBe(true)
    expect(scrollRegion.attributes('tabindex')).toBe('0')
    // The shared CardTable primitive owns the scroll region, so the table shell
    // class must sit on THAT focusable container, not on a wrapper above it.
    expect(scrollRegion.classes()).toContain('table-wrapper')
    expect(wrapper.find('#pipeline-list-table-scroll-instructions').exists()).toBe(true)
    wrapper.unmount()
  })

  // FAR-1530: the badge help is reason-aware - a breaker trip is NOT
  // resumable by the reader, so a generic "paused until resumed" would be
  // misleading. The help is also mirrored sr-only: `title` alone reaches
  // neither screen readers nor touch.
  it('names the circuit breaker in the paused badge help when that is why it is paused', async () => {
    const tripped = { id: 'p1', organisation_id: 'org1', name: 'Tripped', description: null, visibility: 'org', created_at: '2025-01-01T00:00:00Z', updated_at: '2025-01-01T00:00:00Z', archived_at: null, run_enabled: false, run_disabled_reason: 'circuit_breaker' }
    mockResponses['/api/v1/pipelines?page_size=100'] = { items: [tripped], total: 1, page: 1, page_size: 100 }
    await router.push('/pipelines')
    await router.isReady()
    const wrapper = mount(PipelineListView, {
      global: { plugins: [router], stubs: { ErrorAlert: true, FolderTree: true } },
    })
    await flushPromises()
    await nextTick()

    const badge = wrapper.find('[data-testid="pipeline-list-paused-badge"]')
    expect(badge.exists()).toBe(true)
    expect(badge.attributes('title')).toContain('circuit breaker')
    expect(badge.find('.sr-only').text()).toContain('circuit breaker')
  })

  // FAR-1530: a failed pause/resume must surface the API error in the list's
  // error banner (the same `error` ref the initial load uses), not be swallowed.
  it('shows the error banner when pausing fails', async () => {
    const running = { id: 'p1', organisation_id: 'org1', name: 'Pause Me', description: null, visibility: 'org', created_at: '2025-01-01T00:00:00Z', updated_at: '2025-01-01T00:00:00Z', archived_at: null, run_enabled: true }
    mockResponses['/api/v1/pipelines?page_size=100'] = { items: [running], total: 1, page: 1, page_size: 100 }
    await router.push('/pipelines')
    await router.isReady()
    const wrapper = mount(PipelineListView, {
      global: { plugins: [router], stubs: { ErrorAlert: true, FolderTree: true } },
    })
    await flushPromises()
    await nextTick()

    const vm = wrapper.vm as unknown as { openActionMenu: (e: MouseEvent, p: unknown) => void; actionMenuItems: Array<{ label: string; command: () => void }> }
    vm.openActionMenu({} as MouseEvent, running)
    await nextTick()

    postMock.mockResolvedValueOnce({ data: undefined, error: { detail: 'Pause failed' } })
    vm.actionMenuItems.find(i => i.label === 'Pause')!.command()
    await flushPromises()

    const alert = wrapper.findComponent({ name: 'ErrorAlert' })
    expect(alert.exists()).toBe(true)
    expect(String(alert.props('message'))).toContain('Pause failed')
    wrapper.unmount()
  })

  it('shows the error banner when resuming fails', async () => {
    const paused = { id: 'p1', organisation_id: 'org1', name: 'Resume Me', description: null, visibility: 'org', created_at: '2025-01-01T00:00:00Z', updated_at: '2025-01-01T00:00:00Z', archived_at: null, run_enabled: false, run_disabled_reason: 'operator' }
    mockResponses['/api/v1/pipelines?page_size=100'] = { items: [paused], total: 1, page: 1, page_size: 100 }
    await router.push('/pipelines')
    await router.isReady()
    const wrapper = mount(PipelineListView, {
      global: { plugins: [router], stubs: { ErrorAlert: true, FolderTree: true } },
    })
    await flushPromises()
    await nextTick()

    const vm = wrapper.vm as unknown as { openActionMenu: (e: MouseEvent, p: unknown) => void; actionMenuItems: Array<{ label: string; command: () => void }> }
    vm.openActionMenu({} as MouseEvent, paused)
    await nextTick()

    postMock.mockResolvedValueOnce({ data: undefined, error: { detail: 'Resume failed' } })
    vm.actionMenuItems.find(i => i.label === 'Resume')!.command()
    await flushPromises()

    const alert = wrapper.findComponent({ name: 'ErrorAlert' })
    expect(alert.exists()).toBe(true)
    expect(String(alert.props('message'))).toContain('Resume failed')
    wrapper.unmount()
  })

  it('deletes a pipeline via the action menu when the delete feature is enabled', async () => {
    const plan = usePlanStore()
    plan.features.pipeline_delete = true
    const pipeline = { id: 'p1', organisation_id: 'org1', name: 'Delete Me', description: null, visibility: 'org', created_at: '2025-01-01T00:00:00Z', updated_at: '2025-01-01T00:00:00Z' }
    mockResponses['/api/v1/pipelines?page_size=100'] = { items: [pipeline], total: 1, page: 1, page_size: 100 }
    await router.push('/pipelines')
    await router.isReady()
    const wrapper = mount(PipelineListView, {
      global: { plugins: [router], stubs: { ErrorAlert: true, FolderTree: true } },
    })
    await flushPromises()
    await nextTick()

    const vm = wrapper.vm as unknown as { openActionMenu: (e: MouseEvent, p: unknown) => void; actionMenuItems: Array<{ label: string; command: () => void }> }
    vm.openActionMenu({} as MouseEvent, pipeline)
    await nextTick()
    const del = vm.actionMenuItems.find(i => i.label === 'Delete')
    expect(del).toBeDefined()
    del!.command()
    await nextTick()

    const dialog = lastDialogByText('Delete Pipeline')
    expect(dialog).not.toBeNull()
    buttonByTestId(dialog!, 'pipeline-list-delete-confirm')!.click()
    await flushPromises()
    expect((api.DELETE as unknown as ReturnType<typeof vi.fn>).mock.calls.length).toBeGreaterThan(0)
  })

  it('saves a move-to-folder selection and refreshes the list', async () => {
    const pipeline = { id: 'p1', organisation_id: 'org1', name: 'Move Me', description: null, visibility: 'org', created_at: '2025-01-01T00:00:00Z', updated_at: '2025-01-01T00:00:00Z', folder_id: null }
    mockResponses['/api/v1/pipeline-folders'] = [
      { id: 'f1', organisation_id: 'org1', name: 'Folder One', parent_id: null, sort_order: 0 },
    ]
    mockResponses['/api/v1/pipelines?page_size=100'] = { items: [pipeline], total: 1, page: 1, page_size: 100 }
    await router.push('/pipelines')
    await router.isReady()
    const wrapper = mount(PipelineListView, {
      global: { plugins: [router], stubs: { ErrorAlert: true, FolderTree: true } },
    })
    await flushPromises()
    await nextTick()

    const vm = wrapper.vm as unknown as { openMoveToFolder: (p: typeof pipeline) => void }
    vm.openMoveToFolder(pipeline)
    await flushPromises()
    await nextTick()
    // Select the folder choice, then save.
    const dialog = lastDialogByText('Move to Folder')
    expect(dialog).not.toBeNull()
    buttonIn(dialog!, 'Folder One')!.click()
    await nextTick()
    buttonByTestId(dialog!, 'pipeline-list-move-save')!.click()
    await flushPromises()
    expect(patchMock).toHaveBeenCalled()
    // The move error banner is not shown on success.
    expect(wrapper.find('[data-testid="pipeline-list-move-error"]').exists()).toBe(false)
  })

  it('sorts the mobile folder select options alphabetically when API returns unsorted folders', async () => {
    mockResponses['/api/v1/pipeline-folders'] = [
      { id: 'f3', organisation_id: 'org1', name: 'Zeta', parent_id: null, sort_order: 2 },
      { id: 'f1', organisation_id: 'org1', name: 'alpha', parent_id: null, sort_order: 0 },
      { id: 'f2', organisation_id: 'org1', name: 'Beta', parent_id: null, sort_order: 1 },
    ]
    mockResponses['/api/v1/pipelines?page_size=100'] = {
      items: [
        { id: 'p1', organisation_id: 'org1', name: 'Pipeline One', description: null, visibility: 'org', created_at: '2025-01-01T00:00:00Z', updated_at: '2025-01-01T00:00:00Z' },
      ],
      total: 1,
      page: 1,
      page_size: 100,
    }
    await router.push('/pipelines')
    await router.isReady()
    const wrapper = mount(PipelineListView, {
      global: {
        plugins: [router],
        stubs: { ErrorAlert: true, FolderTree: true },
      },
    })
    await flushPromises()
    await nextTick()

    const select = wrapper.find('[data-testid="pipeline-list-mobile-folder-select"]')
    expect(select.exists()).toBe(true)
    // PrimeVue Select renders options in its props, not as native <option> elements
    const selectComponent = select.findComponent({ name: 'Select' })
    const options = selectComponent.props('options') as Array<{ value: string; label: string }>
    expect(options.map(o => o.label)).toEqual(['All Pipelines', 'alpha', 'Beta', 'Zeta'])
  })

  it('sorts the move-to-folder dialog folder choices alphabetically', async () => {
    mockResponses['/api/v1/pipeline-folders'] = [
      { id: 'f3', organisation_id: 'org1', name: 'Zeta', parent_id: null, sort_order: 2 },
      { id: 'f1', organisation_id: 'org1', name: 'alpha', parent_id: null, sort_order: 0 },
      { id: 'f2', organisation_id: 'org1', name: 'Beta', parent_id: null, sort_order: 1 },
    ]
    const pipeline = { id: 'p1', organisation_id: 'org1', name: 'Move Me', description: null, visibility: 'org', created_at: '2025-01-01T00:00:00Z', updated_at: '2025-01-01T00:00:00Z', folder_id: null }
    mockResponses['/api/v1/pipelines?page_size=100'] = { items: [pipeline], total: 1, page: 1, page_size: 100 }
    await router.push('/pipelines')
    await router.isReady()
    const wrapper = mount(PipelineListView, {
      global: { plugins: [router], stubs: { ErrorAlert: true, FolderTree: true } },
    })
    await flushPromises()
    await nextTick()

    const vm = wrapper.vm as unknown as { openMoveToFolder: (p: typeof pipeline) => void }
    vm.openMoveToFolder(pipeline)
    await flushPromises()
    await nextTick()

    const dialog = lastDialogByText('Move to Folder')
    expect(dialog).not.toBeNull()
    // Folder buttons inside the dialog (excluding "No folder") should be alphabetically sorted
    const folderButtons = Array.from(dialog!.querySelectorAll('button'))
      .filter(b => {
        const label = b.textContent?.trim()
        return label !== '' && label !== 'Cancel' && label !== 'Save' && label !== 'No folder'
      })
    expect(folderButtons.map(b => b.textContent?.trim())).toEqual(['alpha', 'Beta', 'Zeta'])
    wrapper.unmount()
  })

  it('exposes the pipeline editor link without making the whole row a control (FAR-821)', async () => {
    const pipeline = { id: 'p1', organisation_id: 'org1', name: 'Keyboard Pipeline', description: null, visibility: 'org', created_at: '2025-01-01T00:00:00Z', updated_at: '2025-01-01T00:00:00Z' }
    mockResponses['/api/v1/pipelines?page_size=100'] = { items: [pipeline], total: 1, page: 1, page_size: 100 }
    await router.push('/pipelines')
    await router.isReady()
    const wrapper = mount(PipelineListView, {
      global: { plugins: [router], stubs: { ErrorAlert: true, FolderTree: true } },
    })
    await flushPromises()
    await nextTick()

    const row = wrapper.find('[data-testid="pipeline-tree-row-p1"]')
    expect(row.exists()).toBe(true)
    const link = row.find('a')
    expect(link.exists()).toBe(true)
    expect(link.attributes('href')).toBe('/pipelines/p1/editor')
    expect(row.attributes('tabindex')).toBeUndefined()
  })

  it('remounts the row-action Menu on every open so its item-click handler is fresh (staging @regression)', async () => {
    // Regression pin for the staging @regression row-action no-op. PrimeVue's
    // Menu caches its item `onClick` handler and carries an internal
    // `overlayVisible` state machine; re-using the SAME Menu instance across
    // opens left that cached handler observing a stale (already-hidden) overlay,
    // so clicking Archive/Rename called `item.command()` then `this.hide()`
    // against a closed overlay and silently did nothing. The view must bump the
    // Menu's vnode key on every open so Vue remounts it with a fresh handler.
    const pipeline = { id: 'p1', organisation_id: 'org1', name: 'Key Me', description: null, visibility: 'org', created_at: '2025-01-01T00:00:00Z', updated_at: '2025-01-01T00:00:00Z' }
    mockResponses['/api/v1/pipelines?page_size=100'] = { items: [pipeline], total: 1, page: 1, page_size: 100 }
    await router.push('/pipelines')
    await router.isReady()
    const wrapper = mount(PipelineListView, {
      global: { plugins: [router], stubs: { ErrorAlert: true, FolderTree: true } },
    })
    await flushPromises()
    await nextTick()

    const vm = wrapper.vm as unknown as {
      openActionMenu: (e: MouseEvent, p: unknown) => void
      actionMenuKey: number
    }
    // The second open must produce a different key than the first (and the
    // first must differ from the initial value) — proof the Menu is remounted.
    const initialKey = vm.actionMenuKey
    vm.openActionMenu({ currentTarget: document.createElement('button') } as unknown as MouseEvent, pipeline)
    await nextTick()
    const firstKey = vm.actionMenuKey
    vm.openActionMenu({ currentTarget: document.createElement('button') } as unknown as MouseEvent, pipeline)
    await nextTick()
    const secondKey = vm.actionMenuKey

    expect(firstKey).not.toBe(initialKey)
    expect(secondKey).not.toBe(firstKey)
  })

  // FAR-1669: the move/rename/delete dialogs surface their in-place failure via
  // the shared ErrorAlert (retryable=false — retry is clicking Save/Delete
  // again). These error branches were uncovered, so the changed-lines coverage
  // gate failed on the swapped-in component lines.
  it('renders the in-dialog ErrorAlert when a move-to-folder save fails', async () => {
    mockResponses['/api/v1/pipeline-folders'] = [
      { id: 'f1', organisation_id: 'org1', name: 'Folder One', parent_id: null, sort_order: 0 },
    ]
    const pipeline = { id: 'p1', organisation_id: 'org1', name: 'Move Me', description: null, visibility: 'org', created_at: '2025-01-01T00:00:00Z', updated_at: '2025-01-01T00:00:00Z', folder_id: null }
    mockResponses['/api/v1/pipelines?page_size=100'] = { items: [pipeline], total: 1, page: 1, page_size: 100 }
    await router.push('/pipelines')
    await router.isReady()
    const wrapper = mount(PipelineListView, {
      global: { plugins: [router], stubs: { FolderTree: true } },
    })
    await flushPromises()
    await nextTick()

    const vm = wrapper.vm as unknown as { openMoveToFolder: (p: typeof pipeline) => void }
    patchMock.mockRejectedValueOnce(new Error('Move failed'))
    vm.openMoveToFolder(pipeline)
    await flushPromises()
    await nextTick()

    const dialog = lastDialogByText('Move to Folder')
    expect(dialog).not.toBeNull()
    buttonByTestId(dialog!, 'pipeline-list-move-save')!.click()
    await flushPromises()
    await nextTick()

    const alert = wrapper.findComponent({ name: 'ErrorAlert' })
    expect(alert.exists()).toBe(true)
    expect(String(alert.props('message'))).toContain('Move failed')
    // Dense dialog context: the shared alert renders in its compact density.
    expect(alert.props('compact')).toBe(true)
    wrapper.unmount()
  })

  it('renders the in-dialog ErrorAlert when a rename save fails', async () => {
    const pipeline = { id: 'p1', organisation_id: 'org1', name: 'Rename Me', description: null, visibility: 'org', created_at: '2025-01-01T00:00:00Z', updated_at: '2025-01-01T00:00:00Z' }
    mockResponses['/api/v1/pipelines?page_size=100'] = { items: [pipeline], total: 1, page: 1, page_size: 100 }
    await router.push('/pipelines')
    await router.isReady()
    const wrapper = mount(PipelineListView, {
      global: { plugins: [router], stubs: { FolderTree: true } },
    })
    await flushPromises()
    await nextTick()

    const vm = wrapper.vm as unknown as { openRename: (p: typeof pipeline) => void }
    ;(api.PATCH as unknown as ReturnType<typeof vi.fn>).mockRejectedValueOnce(new Error('Rename failed'))
    vm.openRename(pipeline)
    await nextTick()

    const dialog = lastDialogByText('Rename Pipeline')
    expect(dialog).not.toBeNull()
    buttonByTestId(dialog!, 'pipeline-list-rename-save')!.click()
    await flushPromises()
    await nextTick()

    const alert = wrapper.findComponent({ name: 'ErrorAlert' })
    expect(alert.exists()).toBe(true)
    expect(String(alert.props('message'))).toContain('Rename failed')
    // Dense dialog context: the shared alert renders in its compact density.
    expect(alert.props('compact')).toBe(true)
    wrapper.unmount()
  })

  it('renders the in-dialog ErrorAlert when a rename save resolves an error envelope', async () => {
    const pipeline = { id: 'p1', organisation_id: 'org1', name: 'Rename Me', description: null, visibility: 'org', created_at: '2025-01-01T00:00:00Z', updated_at: '2025-01-01T00:00:00Z' }
    mockResponses['/api/v1/pipelines?page_size=100'] = { items: [pipeline], total: 1, page: 1, page_size: 100 }
    await router.push('/pipelines')
    await router.isReady()
    const wrapper = mount(PipelineListView, {
      global: { plugins: [router], stubs: { FolderTree: true } },
    })
    await flushPromises()
    await nextTick()

    const vm = wrapper.vm as unknown as { openRename: (p: typeof pipeline) => void }
    ;(api.PATCH as unknown as ReturnType<typeof vi.fn>).mockResolvedValueOnce({
      data: undefined,
      error: { detail: 'Rename rejected' },
      response: { status: 400 },
    })
    vm.openRename(pipeline)
    await nextTick()

    const dialog = lastDialogByText('Rename Pipeline')
    expect(dialog).not.toBeNull()
    buttonByTestId(dialog!, 'pipeline-list-rename-save')!.click()
    await flushPromises()
    await nextTick()

    const alert = wrapper.findComponent({ name: 'ErrorAlert' })
    expect(alert.exists()).toBe(true)
    expect(String(alert.props('message'))).toContain('Rename rejected')
    expect(lastDialogByText('Rename Pipeline')).not.toBeNull()
    wrapper.unmount()
  })

  it('renders the in-dialog ErrorAlert when a delete fails', async () => {
    const plan = usePlanStore()
    plan.features.pipeline_delete = true
    const pipeline = { id: 'p1', organisation_id: 'org1', name: 'Delete Me', description: null, visibility: 'org', created_at: '2025-01-01T00:00:00Z', updated_at: '2025-01-01T00:00:00Z' }
    mockResponses['/api/v1/pipelines?page_size=100'] = { items: [pipeline], total: 1, page: 1, page_size: 100 }
    await router.push('/pipelines')
    await router.isReady()
    const wrapper = mount(PipelineListView, {
      global: { plugins: [router], stubs: { FolderTree: true } },
    })
    await flushPromises()
    await nextTick()

    const vm = wrapper.vm as unknown as { openDelete: (p: typeof pipeline) => void }
    ;(api.DELETE as unknown as ReturnType<typeof vi.fn>).mockRejectedValueOnce(new Error('Delete failed'))
    vm.openDelete(pipeline)
    await nextTick()

    const dialog = lastDialogByText('Delete Pipeline')
    expect(dialog).not.toBeNull()
    buttonByTestId(dialog!, 'pipeline-list-delete-confirm')!.click()
    await flushPromises()
    await nextTick()

    const alert = wrapper.findComponent({ name: 'ErrorAlert' })
    expect(alert.exists()).toBe(true)
    expect(String(alert.props('message'))).toContain('Delete failed')
    // Dense dialog context: the shared alert renders in its compact density.
    expect(alert.props('compact')).toBe(true)
    wrapper.unmount()
  })

  it('renders the in-dialog ErrorAlert when a delete resolves an error envelope', async () => {
    const plan = usePlanStore()
    plan.features.pipeline_delete = true
    const pipeline = { id: 'p1', organisation_id: 'org1', name: 'Delete Me', description: null, visibility: 'org', created_at: '2025-01-01T00:00:00Z', updated_at: '2025-01-01T00:00:00Z' }
    mockResponses['/api/v1/pipelines?page_size=100'] = { items: [pipeline], total: 1, page: 1, page_size: 100 }
    await router.push('/pipelines')
    await router.isReady()
    const wrapper = mount(PipelineListView, {
      global: { plugins: [router], stubs: { FolderTree: true } },
    })
    await flushPromises()
    await nextTick()

    const vm = wrapper.vm as unknown as { openDelete: (p: typeof pipeline) => void }
    ;(api.DELETE as unknown as ReturnType<typeof vi.fn>).mockResolvedValueOnce({
      data: undefined,
      error: { detail: 'Delete rejected' },
      response: { status: 400 },
    })
    vm.openDelete(pipeline)
    await nextTick()

    const dialog = lastDialogByText('Delete Pipeline')
    expect(dialog).not.toBeNull()
    buttonByTestId(dialog!, 'pipeline-list-delete-confirm')!.click()
    await flushPromises()
    await nextTick()

    const alert = wrapper.findComponent({ name: 'ErrorAlert' })
    expect(alert.exists()).toBe(true)
    expect(String(alert.props('message'))).toContain('Delete rejected')
    expect(lastDialogByText('Delete Pipeline')).not.toBeNull()
    wrapper.unmount()
  })

  it('logs a warning when the optional run/trigger/count reads resolve an error envelope', async () => {
    const getMock = api.GET as unknown as ReturnType<typeof vi.fn>
    const original = getMock.getMockImplementation() as
      | ((...args: unknown[]) => unknown)
      | undefined
    getMock.mockImplementation((url: string, options?: unknown) => {
      if (url === '/api/v1/runs' || url === '/api/v1/triggers') {
        return Promise.resolve({ data: undefined, error: { detail: `${url} rejected` } })
      }
      if (
        url === '/api/v1/pipelines'
        && (options as { params?: { query?: { page_size?: number } } })?.params?.query?.page_size === 1
      ) {
        return Promise.resolve({ data: undefined, error: { detail: 'count rejected' } })
      }
      return original
        ? original(url, options)
        : Promise.resolve({ data: mockResponses.default, error: undefined })
    })
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {})
    try {
      await router.push('/pipelines')
      await router.isReady()
      const wrapper = mount(PipelineListView, {
        global: { plugins: [router], stubs: { FolderTree: true } },
      })
      await flushPromises()
      await nextTick()
      const messages = warn.mock.calls.map((call) => String(call[0]))
      expect(messages).toContainEqual(expect.stringContaining('Failed to load last run dates'))
      expect(messages).toContainEqual(expect.stringContaining('Failed to load triggers'))
      expect(messages).toContainEqual(expect.stringContaining('Failed to load the total pipeline count'))
      wrapper.unmount()
    } finally {
      warn.mockRestore()
      if (original) getMock.mockImplementation(original)
    }
  })

  it('shows the folder load error and no folder rows when the folder endpoint returns a non-array', async () => {
    const consoleError = vi.spyOn(console, 'error').mockImplementation(() => {})
    try {
      // useApi.get is an unchecked `get<T>()` cast and returns `undefined as T` on
      // a 204; foldersList is dereferenced (foldersList.length / spread iteration)
      // on every render, so a non-array must be rejected, not assigned.
      mockResponses['/api/v1/pipeline-folders'] = undefined
      mockResponses['/api/v1/pipelines?page_size=100'] = {
        items: [{ id: 'p1', organisation_id: 'org1', name: 'Pipeline A', description: null, visibility: 'org', created_at: '2025-01-01T00:00:00Z', updated_at: '2025-01-01T00:00:00Z' }],
        total: 1,
        page: 1,
        page_size: 100,
      }
      await router.push('/pipelines')
      await router.isReady()
      const wrapper = mount(PipelineListView, {
        // ErrorAlert NOT stubbed: the folder-list failure now renders through
        // the shared alert (message prop), so the text assertion below requires
        // the real component rather than a stub with no text content.
        global: { plugins: [router], stubs: { FolderTree: true } },
      })
      await flushPromises()
      await nextTick()
      expect(wrapper.exists()).toBe(true)
      expect(wrapper.findAll('[data-testid="pipeline-tree-folder-row"]')).toHaveLength(0)
      expect(wrapper.text()).toContain('The server returned an invalid folder list.')
      expect(consoleError).toHaveBeenCalled()
    } finally {
      delete mockResponses['/api/v1/pipeline-folders']
      consoleError.mockRestore()
    }
  })

  it('renders the folder-list failure alert inside the single page landmark, never as a flex sibling of the sidebar', async () => {
    const consoleError = vi.spyOn(console, 'error').mockImplementation(() => {})
    try {
      mockResponses['/api/v1/pipeline-folders'] = undefined
      await router.push('/pipelines')
      await router.isReady()
      const wrapper = mount(PipelineListView, {
        global: { plugins: [router], stubs: { FolderTree: true } },
      })
      await flushPromises()
      await nextTick()

      const alert = wrapper.find('[data-testid="pipeline-list-folder-error"]')
      expect(alert.exists()).toBe(true)
      // It lives inside the page's single content landmark ...
      const contentColumn = wrapper.find('.page-wide.min-w-0')
      expect(contentColumn.find('[data-testid="pipeline-list-folder-error"]').exists()).toBe(true)
      // ... and never as a direct flex child of the sidebar/table row. The old
      // mis-placed <p> was a sibling there, squeezing a vertical column between
      // the tree and the table instead of alerting above the content.
      expect(
        wrapper.find('div.flex.flex-1.min-h-0 > [data-testid="pipeline-list-folder-error"]').exists(),
      ).toBe(false)
      expect(wrapper.find('main + [data-testid="pipeline-list-folder-error"]').exists()).toBe(false)
      wrapper.unmount()
    } finally {
      delete mockResponses['/api/v1/pipeline-folders']
      consoleError.mockRestore()
    }
  })

  it('shows the invalid-list text in the folder-list failure alert', async () => {
    const consoleError = vi.spyOn(console, 'error').mockImplementation(() => {})
    try {
      mockResponses['/api/v1/pipeline-folders'] = undefined
      await router.push('/pipelines')
      await router.isReady()
      const wrapper = mount(PipelineListView, {
        global: { plugins: [router], stubs: { FolderTree: true } },
      })
      await flushPromises()
      await nextTick()

      const alert = wrapper.find('[data-testid="pipeline-list-folder-error"]')
      expect(alert.exists()).toBe(true)
      expect(alert.text()).toContain('Failed to load folders:')
      expect(alert.text()).toContain('The server returned an invalid folder list.')
      // The mobile folder-error surface: a live region that is hidden at >=md
      // (the sidebar's FolderTree alert owns desktop) and is NOT dismissible.
      expect(alert.attributes('role')).toBe('alert')
      expect(alert.classes()).toContain('md:hidden')
      expect(alert.find('[data-testid="error-alert-dismiss"]').exists()).toBe(false)
      wrapper.unmount()
    } finally {
      delete mockResponses['/api/v1/pipeline-folders']
      consoleError.mockRestore()
    }
  })

  it('re-fetches the folder list when the folder-list failure alert retry is clicked', async () => {
    const consoleError = vi.spyOn(console, 'error').mockImplementation(() => {})
    try {
      mockResponses['/api/v1/pipeline-folders'] = undefined
      await router.push('/pipelines')
      await router.isReady()
      const wrapper = mount(PipelineListView, {
        global: { plugins: [router], stubs: { FolderTree: true } },
      })
      await flushPromises()
      await nextTick()

      const folderCalls = () =>
        useApiGetMock.mock.calls.filter(c => c[0] === '/api/v1/pipeline-folders').length
      const before = folderCalls()
      expect(wrapper.find('[data-testid="pipeline-list-folder-error"]').exists()).toBe(true)

      // Retry now succeeds — the fetch is re-invoked and the alert clears.
      mockResponses['/api/v1/pipeline-folders'] = [
        { id: 'f1', organisation_id: 'org1', name: 'Folder One', parent_id: null, sort_order: 0 },
      ]
      await wrapper
        .find('[data-testid="pipeline-list-folder-error"] [data-testid="error-alert-retry"]')
        .trigger('click')
      await flushPromises()
      await nextTick()

      expect(folderCalls()).toBe(before + 1)
      expect(wrapper.find('[data-testid="pipeline-list-folder-error"]').exists()).toBe(false)
      wrapper.unmount()
    } finally {
      delete mockResponses['/api/v1/pipeline-folders']
      consoleError.mockRestore()
    }
  })

  it('splits the folder-error live region by breakpoint: main-panel alert is md:hidden, the sidebar alert is not', async () => {
    // jsdom applies no CSS, so class presence is the testable proxy for the
    // breakpoint contract. The main-panel alert is the complement of
    // FolderTree's `hidden md:flex`: below md the sidebar is out of the a11y
    // tree and this is the only folder-error surface; at >=md the sidebar owns
    // it. Exactly one is ever visible/announced — never both, never neither.
    const consoleError = vi.spyOn(console, 'error').mockImplementation(() => {})
    try {
      mockResponses['/api/v1/pipeline-folders'] = undefined
      await router.push('/pipelines')
      await router.isReady()
      const wrapper = mount(PipelineListView, {
        global: { plugins: [router] },
      })
      await flushPromises()
      await nextTick()

      const mainAlert = wrapper.find('[data-testid="pipeline-list-folder-error"]')
      expect(mainAlert.exists()).toBe(true)
      expect(mainAlert.attributes('role')).toBe('alert')
      expect(mainAlert.classes()).toContain('md:hidden')
      // Not dismissible — dismissing the first load failure would strand the
      // folder list with no retry until reload.
      expect(mainAlert.find('[data-testid="error-alert-dismiss"]').exists()).toBe(false)

      const sidebarAlert = wrapper.find('[data-testid="folder-tree-error"]')
      expect(sidebarAlert.exists()).toBe(true)
      expect(sidebarAlert.attributes('role')).toBe('alert')
      // The complement: the sidebar owns >=md, so it must NOT be md:hidden.
      // If both gained md:hidden the pair would collapse to "both hidden".
      expect(sidebarAlert.classes()).not.toContain('md:hidden')
      wrapper.unmount()
    } finally {
      delete mockResponses['/api/v1/pipeline-folders']
      consoleError.mockRestore()
    }
  })
})

describe('PipelineListView archived pipelines (FAR-3647)', () => {
  const activeRow = {
    id: 'p1',
    organisation_id: 'org1',
    name: 'Active Pipeline',
    description: null,
    visibility: 'org',
    created_at: '2025-01-01T00:00:00Z',
    updated_at: '2025-01-01T00:00:00Z',
    archived_at: null,
    run_enabled: true,
    folder_id: null,
  }
  const archivedRow = {
    id: 'a1',
    organisation_id: 'org1',
    name: 'Archived Pipeline',
    description: null,
    visibility: 'org',
    created_at: '2025-01-01T00:00:00Z',
    updated_at: '2025-01-01T00:00:00Z',
    archived_at: '2025-02-01T00:00:00Z',
    run_enabled: false,
    run_disabled_reason: 'operator',
    folder_id: null,
  }

  function pipelineListCalls(): Array<Record<string, unknown>> {
    const calls = (api.GET as unknown as ReturnType<typeof vi.fn>).mock.calls as Array<[string, { params?: { query?: Record<string, unknown> } }]>
    return calls.filter(([url]) => url === '/api/v1/pipelines').map(([, options]) => options?.params?.query ?? {})
  }

  it('leaves the default list request without include_archived and shows the active-only total', async () => {
    mockResponses['/api/v1/pipeline-folders'] = []
    mockResponses['/api/v1/pipelines?page_size=100'] = { items: [activeRow], total: 1, page: 1, page_size: 100 }
    mockResponses['/api/v1/pipelines?page_size=1'] = { items: [], total: 3, page: 1, page_size: 1 }
    try {
      await router.push('/pipelines')
      await router.isReady()
      const wrapper = mount(PipelineListView, { global: { plugins: [router] } })
      await flushPromises()
      await nextTick()

      const toggle = wrapper.find('[data-testid="pipeline-list-show-archived"]')
      expect(toggle.exists()).toBe(true)
      expect((toggle.element as HTMLInputElement).checked).toBe(false)
      expect(wrapper.text()).toContain('Show archived')

      // Toggle off is exactly today: no pipeline request (neither the
      // page_size=100 list nor the page_size=1 total) carries include_archived.
      const queries = pipelineListCalls()
      expect(queries.length).toBeGreaterThan(0)
      for (const query of queries) {
        expect(Object.keys(query)).not.toContain('include_archived')
      }
      // The sidebar All-pipelines badge shows the active-only server total.
      expect(wrapper.find('[data-testid="folder-tree-all-pipelines"]').text()).toContain('3')
      expect(wrapper.find('[data-testid="pipeline-list-archived-badge"]').exists()).toBe(false)
      wrapper.unmount()
    } finally {
      delete mockResponses['/api/v1/pipeline-folders']
      delete mockResponses['/api/v1/pipelines?page_size=1']
    }
  })

  it('sends include_archived=true and badges archived rows when Show archived is checked', async () => {
    // Archived row in a different folder, so an unguarded drop would PATCH a move.
    const archivedInFolder = { ...archivedRow, folder_id: 'f9' }
    mockResponses['/api/v1/pipelines?page_size=100'] = { items: [activeRow], total: 1, page: 1, page_size: 100 }
    mockResponses['/api/v1/pipelines?page_size=100&include_archived=true'] = { items: [activeRow, archivedInFolder], total: 2, page: 1, page_size: 100 }
    mockResponses['/api/v1/pipelines?page_size=1&include_archived=true'] = { items: [], total: 2, page: 1, page_size: 1 }
    await router.push('/pipelines')
    await router.isReady()
    const wrapper = mount(PipelineListView, {
      global: { plugins: [router], stubs: { ErrorAlert: true, FolderTree: true } },
    })
    await flushPromises()
    await nextTick()

    await wrapper.find('[data-testid="pipeline-list-show-archived"]').setValue(true)
    await flushPromises()
    await nextTick()

    const queries = pipelineListCalls()
    expect(queries).toContainEqual({ page_size: 100, include_archived: true })
    expect(queries).toContainEqual({ page_size: 1, include_archived: true })

    const archivedRowEl = wrapper.find('[data-testid="pipeline-tree-row-a1"]')
    expect(archivedRowEl.exists()).toBe(true)
    const badge = archivedRowEl.find('[data-testid="pipeline-list-archived-badge"]')
    expect(badge.exists()).toBe(true)
    expect(badge.text()).toBe('Archived')
    // Distinct visual state: muted row tint and no drag-move affordance.
    expect(archivedRowEl.classes()).toContain('bg-muted/10')
    expect(archivedRowEl.attributes('draggable')).toBe('false')

    // An archived row is not a drop target: dragging the active row onto it
    // is not accepted (dragover default not prevented) and the drop is a no-op.
    const dataTransfer = {
      getData: () => 'p1',
      setData: () => {},
      effectAllowed: 'move',
    }
    const archivedDragOver = new Event('dragover', { cancelable: true }) as unknown as DragEvent
    ;(archivedDragOver as unknown as { dataTransfer: unknown }).dataTransfer = dataTransfer
    archivedRowEl.element.dispatchEvent(archivedDragOver)
    expect(archivedDragOver.defaultPrevented).toBe(false)
    const archivedDrop = new Event('drop', { cancelable: true }) as unknown as DragEvent
    ;(archivedDrop as unknown as { dataTransfer: unknown }).dataTransfer = dataTransfer
    archivedRowEl.element.dispatchEvent(archivedDrop)
    await flushPromises()
    expect(patchMock).not.toHaveBeenCalled()

    // The active row stays unbadged, draggable, and accepts the dragover.
    const activeRowEl = wrapper.find('[data-testid="pipeline-tree-row-p1"]')
    expect(activeRowEl.find('[data-testid="pipeline-list-archived-badge"]').exists()).toBe(false)
    expect(activeRowEl.attributes('draggable')).toBe('true')
    const activeDragOver = new Event('dragover', { cancelable: true }) as unknown as DragEvent
    ;(activeDragOver as unknown as { dataTransfer: unknown }).dataTransfer = dataTransfer
    activeRowEl.element.dispatchEvent(activeDragOver)
    expect(activeDragOver.defaultPrevented).toBe(true)
    wrapper.unmount()
  })

  it('restores the active-only scope when Show archived is toggled on then off', async () => {
    mockResponses['/api/v1/pipelines?page_size=100'] = { items: [activeRow], total: 1, page: 1, page_size: 100 }
    mockResponses['/api/v1/pipelines?page_size=100&include_archived=true'] = { items: [activeRow, archivedRow], total: 2, page: 1, page_size: 100 }
    mockResponses['/api/v1/pipelines?page_size=1'] = { items: [], total: 1, page: 1, page_size: 1 }
    mockResponses['/api/v1/pipelines?page_size=1&include_archived=true'] = { items: [], total: 2, page: 1, page_size: 1 }
    try {
      await router.push('/pipelines')
      await router.isReady()
      const wrapper = mount(PipelineListView, {
        global: { plugins: [router], stubs: { ErrorAlert: true, FolderTree: true } },
      })
      await flushPromises()
      await nextTick()

      const toggle = wrapper.find('[data-testid="pipeline-list-show-archived"]')
      await toggle.setValue(true)
      await flushPromises()
      await nextTick()
      expect(wrapper.find('[data-testid="pipeline-tree-row-a1"]').exists()).toBe(true)
      expect(wrapper.find('[data-testid="pipeline-list-archived-badge"]').exists()).toBe(true)

      await toggle.setValue(false)
      await flushPromises()
      await nextTick()

      // The latest list and total requests both omit include_archived again.
      const queries = pipelineListCalls()
      const listRequests = queries.filter(q => q.page_size === 100)
      const countRequests = queries.filter(q => q.page_size === 1)
      expect(listRequests.length).toBeGreaterThan(0)
      expect(countRequests.length).toBeGreaterThan(0)
      expect(listRequests[listRequests.length - 1]).toEqual({ page_size: 100 })
      expect(countRequests[countRequests.length - 1]).toEqual({ page_size: 1 })
      expect(Object.keys(listRequests[listRequests.length - 1])).not.toContain('include_archived')
      expect(Object.keys(countRequests[countRequests.length - 1])).not.toContain('include_archived')

      // Archived rows and their badge are gone again; the active row remains.
      expect(wrapper.find('[data-testid="pipeline-tree-row-a1"]').exists()).toBe(false)
      expect(wrapper.find('[data-testid="pipeline-list-archived-badge"]').exists()).toBe(false)
      expect(wrapper.find('[data-testid="pipeline-tree-row-p1"]').exists()).toBe(true)
      wrapper.unmount()
    } finally {
      delete mockResponses['/api/v1/pipelines?page_size=1']
    }
  })

  it('offers only Open in Editor and Unarchive on an archived row menu', async () => {
    mockResponses['/api/v1/pipelines?page_size=100'] = { items: [activeRow], total: 1, page: 1, page_size: 100 }
    mockResponses['/api/v1/pipelines?page_size=100&include_archived=true'] = { items: [activeRow, archivedRow], total: 2, page: 1, page_size: 100 }
    await router.push('/pipelines')
    await router.isReady()
    const wrapper = mount(PipelineListView, {
      global: { plugins: [router], stubs: { ErrorAlert: true, FolderTree: true } },
    })
    await flushPromises()
    await nextTick()
    await wrapper.find('[data-testid="pipeline-list-show-archived"]').setValue(true)
    await flushPromises()
    await nextTick()

    const vm = wrapper.vm as unknown as {
      openActionMenu: (e: MouseEvent, p: unknown) => void
      actionMenuItems: Array<{ label: string; command: () => void }>
    }

    // An active row keeps the full action set.
    vm.openActionMenu({} as MouseEvent, activeRow)
    await nextTick()
    expect(vm.actionMenuItems.map(i => i.label)).toEqual(
      expect.arrayContaining(['Runs', 'Run as variant', 'Rename', 'Archive', 'Pause', 'Move to Folder', 'Delete']),
    )

    // An archived row offers only Open in Editor and Unarchive.
    vm.openActionMenu({} as MouseEvent, archivedRow)
    await nextTick()
    expect(vm.actionMenuItems.map(i => i.label)).toEqual(['Open in Editor', 'Unarchive'])

    // Open navigates to the editor, which still loads an archived pipeline.
    vm.actionMenuItems[0].command()
    await flushPromises()
    expect(pushMock).toHaveBeenCalledWith('/pipelines/a1/editor')
    wrapper.unmount()
  })

  it('unarchives an archived row and shows the returned pipeline as Paused after reloading', async () => {
    mockResponses['/api/v1/pipelines?page_size=100'] = { items: [activeRow], total: 1, page: 1, page_size: 100 }
    mockResponses['/api/v1/pipelines?page_size=100&include_archived=true'] = { items: [activeRow, archivedRow], total: 2, page: 1, page_size: 100 }
    await router.push('/pipelines')
    await router.isReady()
    const wrapper = mount(PipelineListView, {
      global: { plugins: [router], stubs: { ErrorAlert: true, FolderTree: true } },
    })
    await flushPromises()
    await nextTick()
    await wrapper.find('[data-testid="pipeline-list-show-archived"]').setValue(true)
    await flushPromises()
    await nextTick()

    const listCallsBefore = pipelineListCalls().length
    // Unarchive returns the pipeline in the state the backend lands it in:
    // archived_at cleared and Paused (never Active).
    const paused = { ...archivedRow, archived_at: null, run_enabled: false, run_disabled_reason: 'operator' }
    postMock.mockResolvedValueOnce({ data: paused, error: undefined })

    const vm = wrapper.vm as unknown as {
      openActionMenu: (e: MouseEvent, p: unknown) => void
      actionMenuItems: Array<{ label: string; command: () => void }>
    }
    vm.openActionMenu({} as MouseEvent, archivedRow)
    await nextTick()
    vm.actionMenuItems.find(i => i.label === 'Unarchive')!.command()
    await flushPromises()
    await nextTick()

    expect(postMock).toHaveBeenCalledWith(
      '/api/v1/pipelines/{pipeline_id}/unarchive',
      expect.objectContaining({ params: { path: { pipeline_id: 'a1' } } }),
    )
    // The list reloaded, still under the archived-inclusive scope.
    const queries = pipelineListCalls()
    expect(queries.length).toBeGreaterThan(listCallsBefore)
    expect(queries[queries.length - 1]).toEqual({ page_size: 100, include_archived: true })

    // The returned pipeline is shown as Paused and no longer archived. The
    // reload above still returned the stale archived list, so the returned
    // pipeline overlay is what puts the row in its unarchived Paused state.
    const row = wrapper.find('[data-testid="pipeline-tree-row-a1"]')
    expect(row.find('[data-testid="pipeline-list-archived-badge"]').exists()).toBe(false)
    expect(row.find('[data-testid="pipeline-list-paused-badge"]').exists()).toBe(true)
    wrapper.unmount()
  })

  it('keeps folder counts active-only while the total badge matches the archived-inclusive response', async () => {
    const folderActive = { ...activeRow, folder_id: 'f1' }
    const folderArchived = { ...archivedRow, folder_id: 'f1' }
    const archivedOnlyFolder = { ...archivedRow, id: 'a2', name: 'Archived Only Row', folder_id: 'f2' }
    mockResponses['/api/v1/pipeline-folders'] = [
      { id: 'f1', name: 'Active Folder', parent_id: null },
      { id: 'f2', name: 'Archived Folder', parent_id: null },
    ]
    mockResponses['/api/v1/pipelines?page_size=100'] = { items: [folderActive], total: 1, page: 1, page_size: 100 }
    mockResponses['/api/v1/pipelines?page_size=100&include_archived=true'] = {
      items: [folderActive, folderArchived, archivedOnlyFolder],
      total: 5,
      page: 1,
      page_size: 100,
    }
    mockResponses['/api/v1/pipelines?page_size=1&include_archived=true'] = { items: [], total: 5, page: 1, page_size: 1 }
    localStorage.setItem(EXPANDED_FOLDERS_STORAGE_KEY, JSON.stringify(['f1', 'f2']))
    try {
      await router.push('/pipelines')
      await router.isReady()
      const wrapper = mount(PipelineListView, { global: { plugins: [router] } })
      await flushPromises()
      await nextTick()

      await wrapper.find('[data-testid="pipeline-list-show-archived"]').setValue(true)
      await flushPromises()
      await nextTick()

      const folderRows = wrapper.findAll('[data-testid="pipeline-tree-folder-row"]')
      const activeFolderRow = folderRows.find(r => r.text().includes('Active Folder'))
      expect(activeFolderRow).toBeDefined()
      // 1 active + 1 archived in f1 — the badge stays the active count only.
      expect(activeFolderRow!.text()).toContain('1 pipelines')
      // An archived-only folder still renders so its rows are reachable, with
      // a zero active count.
      const archivedFolderRow = folderRows.find(r => r.text().includes('Archived Folder'))
      expect(archivedFolderRow).toBeDefined()
      expect(archivedFolderRow!.text()).toContain('0 pipelines')
      expect(wrapper.find('[data-testid="pipeline-tree-row-a2"]').exists()).toBe(true)
      // The All-pipelines badge follows the archived-inclusive server total.
      expect(wrapper.find('[data-testid="folder-tree-all-pipelines"]').text()).toContain('5')
      // The page cap is stated, not hidden: 3 loaded rows of a 5-row total.
      // The note is announced from inside the persistent live region, never
      // as a sibling of it, or the region would have nothing to announce.
      const note = wrapper.find('[data-testid="pipeline-list-truncated-note"]')
      expect(note.text()).toContain('Showing 3 of 5 pipelines')
      const liveRegion = wrapper.find('[aria-live="polite"][aria-atomic="true"]')
      expect(liveRegion.find('[data-testid="pipeline-list-truncated-note"]').exists()).toBe(true)
      expect(note.element.closest('[aria-live="polite"][aria-atomic="true"]')).toBe(liveRegion.element)
      wrapper.unmount()
    } finally {
      delete mockResponses['/api/v1/pipeline-folders']
    }
  })

  it('does not show the truncation note while the archived toggle is off', async () => {
    mockResponses['/api/v1/pipelines?page_size=100'] = { items: [activeRow], total: 150, page: 1, page_size: 100 }
    await router.push('/pipelines')
    await router.isReady()
    const wrapper = mount(PipelineListView, {
      global: { plugins: [router], stubs: { ErrorAlert: true, FolderTree: true } },
    })
    await flushPromises()
    await nextTick()
    expect(wrapper.find('[data-testid="pipeline-list-truncated-note"]').exists()).toBe(false)
    // The live region that will announce the note is mounted but silent.
    const liveRegion = wrapper.find('[aria-live="polite"][aria-atomic="true"]')
    expect(liveRegion.exists()).toBe(true)
    expect(liveRegion.text()).toBe('')
    wrapper.unmount()
  })

  it('keeps the aria-live region mounted across the Show archived refetch', async () => {
    mockResponses['/api/v1/pipelines?page_size=100'] = { items: [activeRow], total: 1, page: 1, page_size: 100 }
    mockResponses['/api/v1/pipelines?page_size=100&include_archived=true'] = {
      items: [activeRow, archivedRow],
      total: 5,
      page: 1,
      page_size: 100,
    }
    mockResponses['/api/v1/pipelines?page_size=1&include_archived=true'] = { items: [], total: 5, page: 1, page_size: 1 }
    // Hold the archived-inclusive list request pending so the loading branch
    // (and the live region during it) is observable. Structurally typed (no
    // `any`): the mocked client is a plain vi.fn.
    const getMock = api.GET as unknown as {
      getMockImplementation: () => ((url: string, options?: unknown) => Promise<unknown>) | undefined
      mockImplementation: (fn: (url: string, options?: unknown) => Promise<unknown>) => void
    }
    const original = getMock.getMockImplementation()
    let releaseArchived: (() => void) | undefined
    getMock.mockImplementation((url: string, options?: unknown) => {
      const query = (options as { params?: { query?: { include_archived?: boolean; page_size?: number } } } | undefined)?.params?.query ?? {}
      if (url === '/api/v1/pipelines' && query.include_archived === true && query.page_size === 100) {
        return new Promise((resolve) => {
          releaseArchived = () => resolve({
            data: mockResponses['/api/v1/pipelines?page_size=100&include_archived=true'],
            error: undefined,
          })
        })
      }
      return original ? original(url, options) : Promise.resolve({ data: mockResponses.default, error: undefined })
    })
    try {
      await router.push('/pipelines')
      await router.isReady()
      const wrapper = mount(PipelineListView, {
        global: { plugins: [router], stubs: { ErrorAlert: true, FolderTree: true } },
      })
      await flushPromises()
      await nextTick()

      const regionBefore = wrapper.find('[aria-live="polite"][aria-atomic="true"]')
      expect(regionBefore.exists()).toBe(true)
      const regionElement = regionBefore.element

      await wrapper.find('[data-testid="pipeline-list-show-archived"]').setValue(true)
      await flushPromises()
      await nextTick()

      // The refetch has flipped `loading` (the skeleton table is showing) and
      // the same live-region DOM node is still mounted.
      expect(wrapper.find('table[aria-busy="true"]').exists()).toBe(true)
      const regionDuring = wrapper.find('[aria-live="polite"][aria-atomic="true"]')
      expect(regionDuring.exists()).toBe(true)
      expect(regionDuring.element).toBe(regionElement)

      expect(releaseArchived).toBeDefined()
      releaseArchived!()
      await flushPromises()
      await nextTick()

      const regionAfter = wrapper.find('[aria-live="polite"][aria-atomic="true"]')
      expect(regionAfter.exists()).toBe(true)
      expect(regionAfter.element).toBe(regionElement)
      const note = regionAfter.find('[data-testid="pipeline-list-truncated-note"]')
      expect(note.exists()).toBe(true)
      expect(note.text()).toContain('Showing 2 of 5 pipelines')
      wrapper.unmount()
    } finally {
      if (original) getMock.mockImplementation(original)
    }
  })
})

describe('PipelineListView — defensive payload edges', () => {
  it('falls back to a zero total count when the count response omits total', async () => {
    // loadTotalCount reads `total` off the page_size=1 pipelines envelope. A
    // payload that omits it must resolve to 0 (never leave the ref undefined,
    // which would break the folder "All" count), rather than crashing.
    mockResponses['/api/v1/pipelines?page_size=1'] = { items: [] }
    try {
      await router.push('/pipelines')
      await router.isReady()
      const wrapper = mount(PipelineListView, {
        global: { plugins: [router], stubs: { ErrorAlert: true, FolderTree: true } },
      })
      await flushPromises()
      await nextTick()
      const vm = wrapper.vm as unknown as { totalPipelineCount: number }
      expect(vm.totalPipelineCount).toBe(0)
      wrapper.unmount()
    } finally {
      delete mockResponses['/api/v1/pipelines?page_size=1']
    }
  })
})

describe('PipelineListView — workspace filter query parameter', () => {
  it('passes workspace_id from the URL to the list and total requests', async () => {
    const inWorkspace = {
      id: 'p1', organisation_id: 'org1', name: 'Workspace Pipeline', description: null, visibility: 'org',
      created_at: '2025-01-01T00:00:00Z', updated_at: '2025-01-01T00:00:00Z', archived_at: null,
    }
    mockResponses['/api/v1/pipelines?page_size=100&workspace_id=ws-1'] = { items: [inWorkspace], total: 1, page: 1, page_size: 100 }
    mockResponses['/api/v1/pipelines?page_size=1&workspace_id=ws-1'] = { items: [], total: 1, page: 1, page_size: 1 }
    const routeState = reactive({ query: { workspace_id: 'ws-1' } as Record<string, string> })
    const useRouteMock = vi.mocked(useRoute)
    const originalUseRoute = useRouteMock.getMockImplementation()
    useRouteMock.mockReturnValue(routeState as unknown as ReturnType<typeof useRoute>)
    try {
      const wrapper = mount(PipelineListView, {
        global: { plugins: [router], stubs: { FolderTree: true } },
      })
      await flushPromises()
      await nextTick()
      const getMock = api.GET as unknown as ReturnType<typeof vi.fn>

      expect(getMock).toHaveBeenCalledWith('/api/v1/pipelines', {
        params: { query: { page_size: 100, workspace_id: 'ws-1' } },
      })
      expect(getMock).toHaveBeenCalledWith('/api/v1/pipelines', {
        params: { query: { page_size: 1, workspace_id: 'ws-1' } },
      })
      expect(wrapper.find('[data-testid="pipeline-tree-row-p1"]').exists()).toBe(true)
      expect(wrapper.text()).toContain('Showing pipelines in the selected workspace.')
      expect(wrapper.text()).toContain('Show all pipelines')
      const clearFilter = wrapper.find('[data-testid="pipeline-list-clear-workspace-filter"]')
      expect(clearFilter.exists()).toBe(true)
      expect(clearFilter.attributes('href')).toBe('/pipelines')

      routeState.query = {}
      await flushPromises()
      await nextTick()
      expect(getMock).toHaveBeenCalledWith('/api/v1/pipelines', {
        params: { query: { page_size: 100 } },
      })
      expect(wrapper.text()).not.toContain('Showing pipelines in the selected workspace.')
      wrapper.unmount()
    } finally {
      delete mockResponses['/api/v1/pipelines?page_size=100&workspace_id=ws-1']
      delete mockResponses['/api/v1/pipelines?page_size=1&workspace_id=ws-1']
      if (originalUseRoute) {
        useRouteMock.mockImplementation(originalUseRoute)
      } else {
        useRouteMock.mockReset()
      }
    }
  })
})
