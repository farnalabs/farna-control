import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createMemoryHistory, createRouter } from 'vue-router'
import { createI18n } from 'vue-i18n'
import AgentSnippetsView from '../views/agents/AgentSnippetsView.vue'
import AppSelect from '../components/shared/AppSelect.vue'
import Input from '../components/ui/Input.vue'
import enUS from '../locales/en-US.js'

const i18n = createI18n({ legacy: false, locale: 'en-US', messages: { 'en-US': enUS } })
const tr = (key: string) => i18n.global.t(key)

const getMock = vi.fn()
const postMock = vi.fn()
const patchMock = vi.fn()
const putMock = vi.fn()
const deleteMock = vi.fn()
const tokenState = vi.hoisted(() => ({ role: 'operator' }))

vi.mock('vue-router', async () => {
  const actual = await vi.importActual<typeof import('vue-router')>('vue-router')
  return actual
})

vi.mock('../lib/api/workspaces', () => ({
  resolveDefaultWorkspaceId: vi.fn(async () => 'ws-1'),
}))

vi.mock('../lib/api/client', () => ({
  getAccessToken: () => `h.${btoa(JSON.stringify({ org_role: tokenState.role }))}.s`,
  api: {
    GET: (...args: unknown[]) => getMock(...args),
    POST: (...args: unknown[]) => postMock(...args),
    PATCH: (...args: unknown[]) => patchMock(...args),
    PUT: (...args: unknown[]) => putMock(...args),
    DELETE: (...args: unknown[]) => deleteMock(...args),
  },
}))

interface SnippetQuery {
  folder_id?: string | null
  search?: string | null
  tag?: string | null
  limit?: number
}

interface GetOptions {
  params?: { query?: SnippetQuery }
  signal?: AbortSignal
}

const SNIPPET = {
  id: 'snippet-1', organisation_id: 'org-1', folder_id: null, name: 'Review guide', slug: 'review-guide', kind: 'guidance', tags: ['review'],
  latest_version: { id: 'version-1', organisation_id: 'org-1', snippet_id: 'snippet-1', version_no: 1, body: '<b>not html</b>', body_sha256: 'hash', config_json: {}, created_at: '' }, created_at: '', updated_at: '',
}

const FOLDER = {
  id: 'folder-1', organisation_id: 'org-1', name: 'Guides', parent_id: null, created_at: '', updated_at: '',
}

const wrappers: Array<{ unmount: () => void }> = []

async function makeWrapper(path = '/agents/snippets') {
  const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/agents/snippets', component: AgentSnippetsView }] })
  await router.push(path)
  await router.isReady()
  const wrapper = mount(AgentSnippetsView, { global: { plugins: [router] } })
  wrappers.push(wrapper)
  await flushPromises()
  return { wrapper, router }
}

function snippetList(name: string) {
  return { data: { items: [{ ...SNIPPET, name }], total: 1, has_more: false }, error: undefined }
}

function setNativeValue(testid: string, value: string) {
  const element = document.querySelector(`[data-testid="${testid}"]`) as HTMLInputElement | HTMLTextAreaElement
  element.value = value
  element.dispatchEvent(new Event('input', { bubbles: true }))
}

function clickDialogButton(testid: string) {
  ;(document.querySelector(`[data-testid="${testid}"]`) as HTMLButtonElement).click()
}

function editorSelect(wrapper: ReturnType<typeof mount>, testid: string) {
  const found = wrapper.findAllComponents(AppSelect).find((component) => {
    const root = component.vm.$el as HTMLElement
    return root.querySelector(`[data-testid="${testid}"]`) !== null
  })
  expect(found, `expected the ${testid} AppSelect`).toBeDefined()
  return found!
}

describe('AgentSnippetsView', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    tokenState.role = 'operator'
    getMock.mockImplementation((path: string) => {
      if (path === '/api/v1/snippet-folders') return Promise.resolve({ data: [], error: undefined })
      return Promise.resolve({ data: { items: [SNIPPET], total: 1, has_more: false }, error: undefined })
    })
    postMock.mockResolvedValue({ data: SNIPPET, error: undefined })
    patchMock.mockResolvedValue({ data: SNIPPET, error: undefined })
    putMock.mockResolvedValue({ data: { snippet_id: SNIPPET.id, tags: [] }, error: undefined })
    deleteMock.mockResolvedValue({ data: undefined, error: undefined })
  })

  afterEach(() => {
    vi.useRealTimers()
    for (const wrapper of wrappers) wrapper.unmount()
    wrappers.length = 0
    document.body.innerHTML = ''
  })

  it('loads snippets and renders source as escaped plain text', async () => {
    const { wrapper } = await makeWrapper()
    expect(wrapper.get('[data-testid="snippet-item-snippet-1"]').text()).toContain('Review guide')
    expect(wrapper.get('[data-testid="snippet-item-snippet-1"]').text()).toContain('Guidance')
    const source = wrapper.get('[data-testid="snippet-source"]')
    expect((source.element as HTMLTextAreaElement).value).toContain('<b>not html</b>')
    expect(source.attributes('readonly')).toBeDefined()
    expect(source.attributes('aria-label')).toBe(tr('views.AgentSnippetsView.source'))
    expect(source.classes()).toContain('overflow-auto')
    expect(source.classes()).toContain('resize-none')
    expect(source.classes()).toContain('focus-visible:outline-none')
    expect(source.classes()).toContain('focus-visible:ring-2')
    expect(source.classes()).toContain('focus-visible:ring-ring')
    expect(wrapper.find('b').exists()).toBe(false)
  })

  it('keeps a single h1 heading for the snippet page', async () => {
    const { wrapper } = await makeWrapper()
    expect(wrapper.findAll('h1')).toHaveLength(1)
    expect(wrapper.findAll('[data-page-heading]')).toHaveLength(1)
  })

  it('renders pulse placeholders while the library request is pending', async () => {
    let resolveSnippets: ((value: unknown) => void) | undefined
    getMock.mockImplementation((path: string) => {
      if (path === '/api/v1/snippet-folders') return Promise.resolve({ data: [], error: undefined })
      return new Promise((resolve) => {
        resolveSnippets = (value: unknown) => resolve(value)
      })
    })
    const { wrapper } = await makeWrapper()
    expect(wrapper.find('[data-testid="snippet-loading"]').exists()).toBe(true)
    expect(wrapper.get('[data-testid="snippet-loading"]').find('.animate-pulse').exists()).toBe(true)
    resolveSnippets?.({ data: { items: [SNIPPET], total: 1, has_more: false }, error: undefined })
    await flushPromises()
    expect(wrapper.find('[data-testid="snippet-loading"]').exists()).toBe(false)
  })

  it('hides snippet mutation controls from a viewer while keeping the library readable', async () => {
    tokenState.role = 'viewer'
    const { wrapper } = await makeWrapper()
    expect(wrapper.find('[data-testid="snippet-item-snippet-1"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="snippet-new-button"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="snippet-new-folder-button"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="snippet-edit-button"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="snippet-delete-button"]').exists()).toBe(false)
  })

  it('renders translated accessible labels and grouped controls', async () => {
    const { wrapper } = await makeWrapper()
    expect(wrapper.get('[data-testid="snippet-library"] aside').attributes('aria-label')).toBe(tr('views.AgentSnippetsView.folders_aria_label'))
    const tagFilters = wrapper.get('[data-testid="snippet-tag-filters"]')
    expect(tagFilters.element.tagName).toBe('FIELDSET')
    expect(tagFilters.get('legend').text()).toBe(tr('views.AgentSnippetsView.tag_filters_aria_label'))
    const snippetList = wrapper.get('[data-testid="snippet-list"]')
    expect(snippetList.element.tagName).toBe('FIELDSET')
    expect(snippetList.get('legend').text()).toBe(tr('views.AgentSnippetsView.snippets_aria_label'))
    expect(wrapper.get('[data-testid="snippet-item-snippet-1"]').attributes('aria-pressed')).toBe('true')
    const searchField = wrapper.get('[data-testid="snippet-search"]')
    expect(searchField.classes()).not.toContain('outline-none')
    expect(searchField.classes()).toContain('focus-visible:outline-none')
    expect(searchField.element.closest('label')?.className).toContain('focus-within:ring-2')
    expect(searchField.element.closest('label')?.className).toContain('focus-within:ring-ring')
  })

  it('supports search query state and creates a snippet from the editor', async () => {
    const { wrapper } = await makeWrapper()
    await wrapper.get('[data-testid="snippet-new-button"]').trigger('click')
    await flushPromises()
    setNativeValue('snippet-editor-name', 'New guide')
    setNativeValue('snippet-editor-slug', 'new-guide')
    setNativeValue('snippet-editor-body', 'plain text')
    clickDialogButton('snippet-editor-save')
    await flushPromises()
    expect(postMock).toHaveBeenCalledWith('/api/v1/snippets', expect.objectContaining({ body: expect.objectContaining({ name: 'New guide', slug: 'new-guide', body: 'plain text' }) }))
    expect(wrapper.get('[data-testid="snippet-status"]').text()).toBe(tr('views.AgentSnippetsView.status_created'))
  })

  it('reloads when the route query changes externally without duplicating its own replace', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    const { wrapper, router } = await makeWrapper('/agents/snippets?search=alpha&folder=folder-1&tag=security')
    expect(getMock).toHaveBeenCalledWith('/api/v1/snippets', expect.objectContaining({
      params: { query: { folder_id: 'folder-1', search: 'alpha', tag: 'security', limit: 100 } },
    }))

    getMock.mockClear()
    await router.push({ path: '/agents/snippets', query: { search: 'external' } })
    await vi.advanceTimersByTimeAsync(250)
    await flushPromises()
    const externalRequests = getMock.mock.calls.filter((args) => args[0] === '/api/v1/snippets')
    expect(externalRequests).toHaveLength(1)
    expect(externalRequests[0][1]).toEqual(expect.objectContaining({
      params: { query: { folder_id: null, search: 'external', tag: null, limit: 100 } },
    }))

    getMock.mockClear()
    await wrapper.get('[data-testid="snippet-search"]').setValue('typed')
    await wrapper.get('[data-testid="snippet-search"]').trigger('input')
    await vi.advanceTimersByTimeAsync(250)
    await flushPromises()
    const ownRequests = getMock.mock.calls.filter((args) => args[0] === '/api/v1/snippets')
    expect(ownRequests).toHaveLength(1)
    expect(ownRequests[0][1]).toEqual(expect.objectContaining({
      params: { query: { folder_id: null, search: 'typed', tag: null, limit: 100 } },
    }))

    await wrapper.get('[data-testid="snippet-search"]').setValue('')
    await wrapper.get('[data-testid="snippet-search"]').trigger('input')
    await vi.advanceTimersByTimeAsync(250)
    await flushPromises()
    const clearedRequest = getMock.mock.calls.filter((args) => args[0] === '/api/v1/snippets').at(-1)
    expect(clearedRequest?.[1]).toEqual(expect.objectContaining({
      params: { query: { folder_id: null, search: null, tag: null, limit: 100 } },
    }))
  })

  it('clears the search query when the search input emits null', async () => {
    const { wrapper, router } = await makeWrapper('/agents/snippets?search=alpha')
    const searchInput = wrapper.findAllComponents(Input)
      .find((input) => input.find('[data-testid="snippet-search"]').exists())
    expect(searchInput).toBeTruthy()
    searchInput!.vm.$emit('update:modelValue', null)
    await flushPromises()
    expect(router.currentRoute.value.query.search).toBeUndefined()
  })

  it('debounces search input and ignores a stale response that resolves after a newer one', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    const { wrapper } = await makeWrapper()
    const pending: Array<{ search: string | null; resolve: (value: unknown) => void; reject: (reason?: unknown) => void }> = []
    getMock.mockImplementation((path: string, options?: GetOptions) => {
      if (path === '/api/v1/snippet-folders') return Promise.resolve({ data: [], error: undefined })
      return new Promise((resolve, reject) => {
        pending.push({ search: options?.params?.query?.search ?? null, resolve, reject })
      })
    })

    await wrapper.get('[data-testid="snippet-search"]').setValue('old')
    await wrapper.get('[data-testid="snippet-search"]').trigger('input')
    await vi.advanceTimersByTimeAsync(249)
    expect(pending).toHaveLength(0)
    await vi.advanceTimersByTimeAsync(1)
    expect(pending.map((entry) => entry.search)).toEqual(['old'])

    await wrapper.get('[data-testid="snippet-search"]').setValue('new')
    await wrapper.get('[data-testid="snippet-search"]').trigger('input')
    await vi.advanceTimersByTimeAsync(250)
    expect(pending.map((entry) => entry.search)).toEqual(['old', 'new'])

    pending[0].reject(new Error('stale request failed'))
    await flushPromises()
    expect(wrapper.find('[role="alert"]').exists()).toBe(false)

    pending[1].resolve(snippetList('Newest result'))
    await flushPromises()
    expect(wrapper.get('[data-testid="snippet-item-snippet-1"]').text()).toContain('Newest result')

    await wrapper.get('[data-testid="snippet-search"]').setValue('stale')
    await wrapper.get('[data-testid="snippet-search"]').trigger('input')
    await vi.advanceTimersByTimeAsync(250)
    await wrapper.get('[data-testid="snippet-search"]').setValue('latest')
    await wrapper.get('[data-testid="snippet-search"]').trigger('input')
    await vi.advanceTimersByTimeAsync(250)
    expect(pending.map((entry) => entry.search)).toEqual(['old', 'new', 'stale', 'latest'])

    pending[3].resolve(snippetList('Latest result'))
    await flushPromises()
    expect(wrapper.get('[data-testid="snippet-item-snippet-1"]').text()).toContain('Latest result')
    pending[2].resolve(snippetList('Stale result'))
    await flushPromises()
    expect(wrapper.get('[data-testid="snippet-item-snippet-1"]').text()).toContain('Latest result')
    expect(wrapper.text()).not.toContain('Stale result')
  })

  it('navigates folders and tag chips, selects snippets and renders folder options in the editor', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    const secondSnippet = { ...SNIPPET, id: 'snippet-2', name: 'Role guide', kind: 'role', tags: undefined }
    getMock.mockImplementation((path: string) => {
      if (path === '/api/v1/snippet-folders') return Promise.resolve({ data: [FOLDER], error: undefined })
      return Promise.resolve({ data: { items: [SNIPPET, secondSnippet], total: 2, has_more: false }, error: undefined })
    })
    const { wrapper } = await makeWrapper()
    await wrapper.get('[data-testid="snippet-item-snippet-2"]').trigger('click')
    expect(wrapper.get('[data-testid="snippet-viewer"]').text()).toContain('Role guide')
    expect(wrapper.get('[data-testid="snippet-item-snippet-2"]').attributes('aria-pressed')).toBe('true')
    expect(wrapper.get('[data-testid="snippet-item-snippet-1"]').attributes('aria-pressed')).toBe('false')

    getMock.mockClear()
    await wrapper.get('[data-testid="snippet-tag-review"]').trigger('click')
    await vi.advanceTimersByTimeAsync(250)
    await flushPromises()
    expect(getMock).toHaveBeenCalledWith('/api/v1/snippets', expect.objectContaining({
      params: { query: { folder_id: null, search: null, tag: 'review', limit: 100 } },
    }))
    await wrapper.get('[data-testid="snippet-clear-tag"]').trigger('click')
    await vi.advanceTimersByTimeAsync(250)
    await flushPromises()
    expect(getMock.mock.calls.at(-1)?.[1]).toEqual(expect.objectContaining({
      params: { query: { folder_id: null, search: null, tag: null, limit: 100 } },
    }))

    getMock.mockClear()
    await wrapper.get('[data-testid="snippet-folder-folder-1"]').trigger('click')
    await vi.advanceTimersByTimeAsync(250)
    await flushPromises()
    expect(getMock).toHaveBeenCalledWith('/api/v1/snippets', expect.objectContaining({
      params: { query: { folder_id: 'folder-1', search: null, tag: null, limit: 100 } },
    }))
    await wrapper.get('[data-testid="snippet-folder-all"]').trigger('click')
    await vi.advanceTimersByTimeAsync(250)
    await flushPromises()
    expect(getMock.mock.calls.at(-1)?.[1]).toEqual(expect.objectContaining({
      params: { query: { folder_id: null, search: null, tag: null, limit: 100 } },
    }))

    await wrapper.get('[data-testid="snippet-new-button"]').trigger('click')
    await flushPromises()
    const folderOptions = editorSelect(wrapper, 'snippet-editor-folder').props('options') as Array<{ value: string }>
    expect(folderOptions.map((option) => option.value)).toContain('folder-1')
    expect(wrapper.findAllComponents(AppSelect)).toHaveLength(2)
    expect(document.querySelectorAll('select')).toHaveLength(0)
  })

  it('sorts available tag filters using a deterministic comparator', async () => {
    getMock.mockImplementation((path: string) => {
      if (path === '/api/v1/snippet-folders') return Promise.resolve({ data: [], error: undefined })
      return Promise.resolve({
        data: {
          items: [
            { ...SNIPPET, id: 'snippet-1', tags: ['Zeta', 'alpha'] },
            { ...SNIPPET, id: 'snippet-2', name: 'Second guide', tags: ['middle'] },
          ],
          total: 2,
          has_more: false,
        },
        error: undefined,
      })
    })
    const { wrapper } = await makeWrapper()
    const tagTexts = wrapper.get('[data-testid="snippet-tag-filters"]').findAll('button').map((button) => button.text())
    expect(tagTexts).toEqual(['alpha', 'middle', 'Zeta'])
  })

  it('renders defaults for a snippet without a version, tags or folder and updates role snippets', async () => {
    const sparseSnippet = {
      ...SNIPPET, id: 'snippet-2', name: 'Role guide', slug: 'role-guide', kind: 'role', folder_id: 'folder-1', tags: undefined, latest_version: null,
    }
    getMock.mockImplementation((path: string) => {
      if (path === '/api/v1/snippet-folders') return Promise.resolve({ data: [FOLDER], error: undefined })
      return Promise.resolve({ data: { items: [sparseSnippet], total: 1, has_more: false }, error: undefined })
    })
    patchMock.mockResolvedValue({ data: sparseSnippet, error: undefined })
    const { wrapper } = await makeWrapper()
    expect((wrapper.get('[data-testid="snippet-source"]').element as HTMLTextAreaElement).value).toBe('')
    await wrapper.get('[data-testid="snippet-edit-button"]').trigger('click')
    await flushPromises()
    expect((document.querySelector('[data-testid="snippet-editor-tags"]') as HTMLInputElement).value).toBe('')
    expect((document.querySelector('[data-testid="snippet-editor-body"]') as HTMLTextAreaElement).value).toBe('')
    expect(editorSelect(wrapper, 'snippet-editor-folder').props('modelValue')).toBe('folder-1')
    clickDialogButton('snippet-editor-save')
    await flushPromises()
    expect(patchMock).toHaveBeenCalledWith('/api/v1/snippets/{snippet_id}', expect.objectContaining({
      params: { path: { snippet_id: 'snippet-2' } },
      body: { name: 'Role guide', folder_id: 'folder-1' },
    }))
    expect(putMock).toHaveBeenCalledWith('/api/v1/snippets/{snippet_id}/tags', expect.objectContaining({ body: { tags: [] } }))
    expect(postMock).not.toHaveBeenCalledWith('/api/v1/snippets/{snippet_id}/versions', expect.anything())
  })

  it('renders the empty library when response payloads are absent', async () => {
    getMock.mockImplementation(() => Promise.resolve({ data: undefined, error: undefined }))
    const { wrapper } = await makeWrapper()
    expect(wrapper.find('[data-testid="snippet-empty"]').exists()).toBe(true)
  })

  it('surfaces a folder-list error from the load', async () => {
    getMock.mockImplementation((path: string) => path === '/api/v1/snippet-folders'
      ? Promise.resolve({ data: undefined, error: { detail: 'Folders unavailable' } })
      : Promise.resolve({ data: { items: [SNIPPET], total: 1, has_more: false }, error: undefined }))
    const { wrapper } = await makeWrapper()
    expect(wrapper.get('[role="alert"]').text()).toContain('Folders unavailable')
  })

  it('keeps the editor open and announces an edit save error', async () => {
    patchMock.mockResolvedValue({ error: { detail: 'Snippet update denied' } })
    const { wrapper } = await makeWrapper()
    await wrapper.get('[data-testid="snippet-edit-button"]').trigger('click')
    await flushPromises()
    clickDialogButton('snippet-editor-save')
    await flushPromises()
    const error = document.querySelector('[data-testid="snippet-editor-error"]')
    expect(error?.textContent).toContain('Could not save the snippet: Snippet update denied')
    expect(document.querySelector('[data-testid="snippet-editor-dialog"]')).not.toBeNull()
  })

  it('shows the empty library state and create action when there are no snippets', async () => {
    getMock.mockImplementation((path: string) => path === '/api/v1/snippet-folders'
      ? Promise.resolve({ data: [], error: undefined })
      : Promise.resolve({ data: { items: [], total: 0, has_more: false }, error: undefined }))
    const { wrapper } = await makeWrapper()
    expect(wrapper.find('[data-testid="snippet-empty"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="snippet-empty-create"]').exists()).toBe(true)
  })

  it('shows the empty folder state when a folder filter matches no snippets', async () => {
    getMock.mockImplementation((path: string) => path === '/api/v1/snippet-folders'
      ? Promise.resolve({ data: [FOLDER], error: undefined })
      : Promise.resolve({ data: { items: [], total: 0, has_more: false }, error: undefined }))
    const { wrapper } = await makeWrapper('/agents/snippets?folder=folder-1')
    expect(wrapper.find('[data-testid="snippet-folder-empty"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="snippet-folder-empty-create"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="snippet-empty"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="snippet-no-matches"]').exists()).toBe(false)
  })

  it('shows the no-match state when filters return no snippets', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    getMock.mockImplementation((path: string, options?: GetOptions) => path === '/api/v1/snippet-folders'
      ? Promise.resolve({ data: [], error: undefined })
      : Promise.resolve(options?.params?.query?.search === 'missing'
        ? { data: { items: [], total: 0, has_more: false }, error: undefined }
        : { data: { items: [SNIPPET], total: 1, has_more: false }, error: undefined }))
    const { wrapper } = await makeWrapper()
    await wrapper.get('[data-testid="snippet-search"]').setValue('missing')
    await wrapper.get('[data-testid="snippet-search"]').trigger('input')
    await vi.advanceTimersByTimeAsync(250)
    await flushPromises()
    expect(wrapper.find('[data-testid="snippet-no-matches"]').exists()).toBe(true)
  })

  it('shows a retryable load error and recovers when the retry succeeds', async () => {
    let failSnippets = true
    getMock.mockImplementation((path: string) => {
      if (path === '/api/v1/snippet-folders') return Promise.resolve({ data: [], error: undefined })
      if (failSnippets) return Promise.resolve({ data: undefined, error: { detail: 'Snippet service unavailable' } })
      return Promise.resolve({ data: { items: [SNIPPET], total: 1, has_more: false }, error: undefined })
    })
    const { wrapper } = await makeWrapper()
    expect(wrapper.get('[role="alert"]').text()).toContain('Snippet service unavailable')
    failSnippets = false
    await wrapper.get('[data-testid="snippet-retry"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="snippet-item-snippet-1"]').exists()).toBe(true)
  })

  it('keeps the editor open and announces a save error when creation fails', async () => {
    postMock.mockResolvedValue({ error: { detail: 'Snippet slug already exists' } })
    const { wrapper } = await makeWrapper()
    await wrapper.get('[data-testid="snippet-new-button"]').trigger('click')
    await flushPromises()
    setNativeValue('snippet-editor-name', 'Duplicate')
    setNativeValue('snippet-editor-slug', 'duplicate')
    clickDialogButton('snippet-editor-save')
    await flushPromises()
    expect(document.querySelector('[data-testid="snippet-editor-dialog"]')).not.toBeNull()
    const error = document.querySelector('[data-testid="snippet-editor-error"]')
    expect(error?.textContent).toContain('Could not save the snippet: Snippet slug already exists')
    expect(error?.getAttribute('aria-live')).toBe('assertive')
  })

  it('closes the editor and reloads when a create response omits the snippet payload', async () => {
    postMock.mockResolvedValue({ data: undefined, error: undefined })
    const { wrapper } = await makeWrapper()
    await wrapper.get('[data-testid="snippet-new-button"]').trigger('click')
    await flushPromises()
    setNativeValue('snippet-editor-name', 'Fresh guide')
    setNativeValue('snippet-editor-slug', 'fresh-guide')
    clickDialogButton('snippet-editor-save')
    await flushPromises()
    expect(document.querySelector('[data-testid="snippet-editor-dialog"]')).toBeNull()
    expect(wrapper.get('[data-testid="snippet-status"]').text()).toBe(tr('views.AgentSnippetsView.status_created'))
    expect(wrapper.find('[data-testid="snippet-viewer"]').exists()).toBe(false)
  })

  it('edits a snippet, adding a version only when the body changed, and assigns tags', async () => {
    const { wrapper } = await makeWrapper()
    await wrapper.get('[data-testid="snippet-edit-button"]').trigger('click')
    await flushPromises()
    setNativeValue('snippet-editor-name', 'Review guide v2')
    setNativeValue('snippet-editor-body', 'updated body')
    setNativeValue('snippet-editor-tags', 'review, security')
    clickDialogButton('snippet-editor-save')
    await flushPromises()
    expect(patchMock).toHaveBeenCalledWith('/api/v1/snippets/{snippet_id}', expect.objectContaining({
      params: { path: { snippet_id: SNIPPET.id } },
      body: { name: 'Review guide v2', folder_id: null },
    }))
    expect(postMock).toHaveBeenCalledWith('/api/v1/snippets/{snippet_id}/versions', expect.objectContaining({
      params: { path: { snippet_id: SNIPPET.id } },
      body: { body: 'updated body' },
    }))
    expect(putMock).toHaveBeenCalledWith('/api/v1/snippets/{snippet_id}/tags', expect.objectContaining({
      params: { path: { snippet_id: SNIPPET.id } },
      body: { tags: ['review', 'security'] },
    }))
    expect(wrapper.get('[data-testid="snippet-status"]').text()).toBe(tr('views.AgentSnippetsView.status_saved'))
  })

  it('does not create a new version when the edited body is unchanged', async () => {
    const { wrapper } = await makeWrapper()
    await wrapper.get('[data-testid="snippet-edit-button"]').trigger('click')
    await flushPromises()
    setNativeValue('snippet-editor-name', 'Review guide renamed')
    clickDialogButton('snippet-editor-save')
    await flushPromises()
    expect(patchMock).toHaveBeenCalled()
    expect(postMock).not.toHaveBeenCalledWith('/api/v1/snippets/{snippet_id}/versions', expect.anything())
    expect(putMock).toHaveBeenCalled()
  })

  it('shows folder creation errors inside the folder dialog without replacing the page', async () => {
    postMock.mockResolvedValue({ error: { detail: 'Folder name already exists' } })
    const { wrapper } = await makeWrapper()
    await wrapper.get('[data-testid="snippet-new-folder-button"]').trigger('click')
    await flushPromises()
    setNativeValue('snippet-folder-name', 'Guides')
    clickDialogButton('snippet-folder-save')
    await flushPromises()
    expect(document.querySelector('[data-testid="snippet-folder-error"]')?.textContent).toContain('Could not create the folder: Folder name already exists')
    expect(wrapper.find('[data-testid="snippet-content"]').exists()).toBe(true)
  })

  it('blocks deletion with the server usage conflict and keeps the snippet', async () => {
    deleteMock.mockResolvedValue({ error: { detail: 'Snippet is referenced by an agent version and cannot be deleted' } })
    const { wrapper } = await makeWrapper()
    await wrapper.get('[data-testid="snippet-delete-button"]').trigger('click')
    await flushPromises()
    expect(document.body.textContent).toContain('A snippet referenced by an agent version cannot be deleted')
    clickDialogButton('snippet-delete-confirm')
    await flushPromises()
    expect(deleteMock).toHaveBeenCalledWith('/api/v1/snippets/{snippet_id}', { params: { path: { snippet_id: SNIPPET.id } } })
    const error = document.querySelector('[data-testid="snippet-delete-error"]')
    expect(error?.textContent).toContain('referenced by an agent version')
    expect(error?.getAttribute('aria-live')).toBe('assertive')
    expect(document.querySelector('[data-testid="snippet-delete-dialog"]')).not.toBeNull()
    expect(wrapper.find('[data-testid="snippet-item-snippet-1"]').exists()).toBe(true)
  })

  it('removes a deleted snippet and announces success', async () => {
    let deleted = false
    deleteMock.mockImplementation(() => {
      deleted = true
      return Promise.resolve({ data: undefined, error: undefined })
    })
    getMock.mockImplementation((path: string) => path === '/api/v1/snippet-folders'
      ? Promise.resolve({ data: [], error: undefined })
      : Promise.resolve({ data: { items: deleted ? [] : [SNIPPET], total: deleted ? 0 : 1, has_more: false }, error: undefined }))
    const { wrapper } = await makeWrapper()
    await wrapper.get('[data-testid="snippet-delete-button"]').trigger('click')
    await flushPromises()
    clickDialogButton('snippet-delete-confirm')
    await flushPromises()
    expect(deleteMock).toHaveBeenCalledWith('/api/v1/snippets/{snippet_id}', { params: { path: { snippet_id: SNIPPET.id } } })
    expect(wrapper.get('[data-testid="snippet-status"]').text()).toBe(tr('views.AgentSnippetsView.status_deleted'))
    expect(wrapper.find('[data-testid="snippet-empty"]').exists()).toBe(true)
  })

  it('submits the selected kind and folder when creating a snippet', async () => {
    getMock.mockImplementation((path: string) => path === '/api/v1/snippet-folders'
      ? Promise.resolve({ data: [FOLDER], error: undefined })
      : Promise.resolve({ data: { items: [SNIPPET], total: 1, has_more: false }, error: undefined }))
    const { wrapper } = await makeWrapper()
    await wrapper.get('[data-testid="snippet-new-button"]').trigger('click')
    await flushPromises()
    editorSelect(wrapper, 'snippet-editor-kind').vm.$emit('update:modelValue', 'role')
    editorSelect(wrapper, 'snippet-editor-folder').vm.$emit('update:modelValue', 'folder-1')
    await flushPromises()
    setNativeValue('snippet-editor-name', 'Role snippet')
    setNativeValue('snippet-editor-slug', 'role-snippet')
    setNativeValue('snippet-editor-body', 'role body')
    clickDialogButton('snippet-editor-save')
    await flushPromises()
    expect(postMock).toHaveBeenCalledWith('/api/v1/snippets', expect.objectContaining({
      body: expect.objectContaining({ kind: 'role', folder_id: 'folder-1' }),
    }))
  })

  it('surfaces a snippet version save error and keeps the editor open', async () => {
    postMock.mockResolvedValue({ error: { detail: 'Version denied' } })
    const { wrapper } = await makeWrapper()
    await wrapper.get('[data-testid="snippet-edit-button"]').trigger('click')
    await flushPromises()
    setNativeValue('snippet-editor-body', 'changed body')
    clickDialogButton('snippet-editor-save')
    await flushPromises()
    const error = document.querySelector('[data-testid="snippet-editor-error"]')
    expect(error?.textContent).toContain('Could not save the snippet: Version denied')
    expect(putMock).not.toHaveBeenCalled()
    expect(document.querySelector('[data-testid="snippet-editor-dialog"]')).not.toBeNull()
  })

  it('surfaces a snippet tag save error and keeps the editor open', async () => {
    putMock.mockResolvedValue({ error: { detail: 'Tag update denied' } })
    const { wrapper } = await makeWrapper()
    await wrapper.get('[data-testid="snippet-edit-button"]').trigger('click')
    await flushPromises()
    clickDialogButton('snippet-editor-save')
    await flushPromises()
    expect(patchMock).toHaveBeenCalled()
    const error = document.querySelector('[data-testid="snippet-editor-error"]')
    expect(error?.textContent).toContain('Could not save the snippet: Tag update denied')
    expect(document.querySelector('[data-testid="snippet-editor-dialog"]')).not.toBeNull()
  })

  it('creates a folder and refreshes the folder list', async () => {
    let folderList: Array<typeof FOLDER> = []
    postMock.mockImplementation(() => {
      folderList = [{ ...FOLDER, id: 'folder-2', name: 'Security' }]
      return Promise.resolve({ data: folderList[0], error: undefined })
    })
    getMock.mockImplementation((path: string) => path === '/api/v1/snippet-folders'
      ? Promise.resolve({ data: folderList, error: undefined })
      : Promise.resolve({ data: { items: [SNIPPET], total: 1, has_more: false }, error: undefined }))
    const { wrapper } = await makeWrapper()
    await wrapper.get('[data-testid="snippet-new-folder-button"]').trigger('click')
    await flushPromises()
    expect(document.querySelector('[data-testid="snippet-folder-save"]')?.textContent).toContain('Save folder')
    setNativeValue('snippet-folder-name', 'Security')
    clickDialogButton('snippet-folder-save')
    await flushPromises()
    expect(postMock).toHaveBeenCalledWith('/api/v1/snippet-folders', { body: { name: 'Security', workspace_id: 'ws-1' } })
    expect(wrapper.find('[data-testid="snippet-folder-folder-2"]').exists()).toBe(true)
    expect(wrapper.get('[data-testid="snippet-status"]').text()).toBe(tr('views.AgentSnippetsView.status_folder_created'))
  })

  it('keeps the created snippet selected when the reloaded list omits it', async () => {
    let created = false
    const createdSnippet = { ...SNIPPET, id: 'snippet-fresh', name: 'Fresh guide', slug: 'fresh-guide' }
    const otherSnippet = { ...SNIPPET, id: 'snippet-other', name: 'Other guide', slug: 'other-guide' }
    postMock.mockImplementation(() => {
      created = true
      return Promise.resolve({ data: createdSnippet, error: undefined })
    })
    getMock.mockImplementation((path: string) => path === '/api/v1/snippet-folders'
      ? Promise.resolve({ data: [], error: undefined })
      : Promise.resolve({ data: { items: created ? [otherSnippet] : [SNIPPET], total: 1, has_more: false }, error: undefined }))
    const { wrapper } = await makeWrapper()
    await wrapper.get('[data-testid="snippet-new-button"]').trigger('click')
    await flushPromises()
    setNativeValue('snippet-editor-name', 'Fresh guide')
    setNativeValue('snippet-editor-slug', 'fresh-guide')
    clickDialogButton('snippet-editor-save')
    await flushPromises()
    expect(wrapper.get('[data-testid="snippet-viewer"]').text()).toContain('Fresh guide')
  })

  it('saves the originally opened snippet when the selection disappears while the editor is open', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    const { wrapper, router } = await makeWrapper()
    await wrapper.get('[data-testid="snippet-edit-button"]').trigger('click')
    await flushPromises()
    getMock.mockImplementation((path: string) => path === '/api/v1/snippet-folders'
      ? Promise.resolve({ data: [], error: undefined })
      : Promise.resolve({ data: { items: [], total: 0, has_more: false }, error: undefined }))
    await router.push({ path: '/agents/snippets', query: { search: 'gone' } })
    await vi.advanceTimersByTimeAsync(250)
    await flushPromises()
    clickDialogButton('snippet-editor-save')
    await flushPromises()
    expect(patchMock).toHaveBeenCalledWith('/api/v1/snippets/{snippet_id}', expect.objectContaining({
      params: { path: { snippet_id: SNIPPET.id } },
    }))
  })

  it('edits the originally opened snippet when the selection switches while the editor is open', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    const secondSnippet = { ...SNIPPET, id: 'snippet-2', name: 'Second guide', slug: 'second-guide' }
    getMock.mockImplementation((path: string) => path === '/api/v1/snippet-folders'
      ? Promise.resolve({ data: [], error: undefined })
      : Promise.resolve({ data: { items: [SNIPPET, secondSnippet], total: 2, has_more: false }, error: undefined }))
    const { wrapper, router } = await makeWrapper()
    await wrapper.get('[data-testid="snippet-edit-button"]').trigger('click')
    await flushPromises()
    getMock.mockImplementation((path: string) => path === '/api/v1/snippet-folders'
      ? Promise.resolve({ data: [], error: undefined })
      : Promise.resolve({ data: { items: [secondSnippet], total: 1, has_more: false }, error: undefined }))
    await router.push({ path: '/agents/snippets', query: { search: 'second' } })
    await vi.advanceTimersByTimeAsync(250)
    await flushPromises()
    clickDialogButton('snippet-editor-save')
    await flushPromises()
    expect(patchMock).toHaveBeenCalledWith('/api/v1/snippets/{snippet_id}', expect.objectContaining({
      params: { path: { snippet_id: SNIPPET.id } },
    }))
  })

  it('deletes the originally opened snippet when the selection disappears before confirming', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    const { wrapper, router } = await makeWrapper()
    await wrapper.get('[data-testid="snippet-delete-button"]').trigger('click')
    await flushPromises()
    getMock.mockImplementation((path: string) => path === '/api/v1/snippet-folders'
      ? Promise.resolve({ data: [], error: undefined })
      : Promise.resolve({ data: { items: [], total: 0, has_more: false }, error: undefined }))
    await router.push({ path: '/agents/snippets', query: { search: 'gone' } })
    await vi.advanceTimersByTimeAsync(250)
    await flushPromises()
    clickDialogButton('snippet-delete-confirm')
    await flushPromises()
    expect(deleteMock).toHaveBeenCalledWith('/api/v1/snippets/{snippet_id}', { params: { path: { snippet_id: SNIPPET.id } } })
  })

  it('retries only the tags step after the version write already succeeded', async () => {
    putMock.mockResolvedValueOnce({ error: { detail: 'Tag store unavailable' } })
    const { wrapper } = await makeWrapper()
    await wrapper.get('[data-testid="snippet-edit-button"]').trigger('click')
    await flushPromises()
    setNativeValue('snippet-editor-body', 'changed body')
    clickDialogButton('snippet-editor-save')
    await flushPromises()
    expect(document.querySelector('[data-testid="snippet-editor-error"]')?.textContent).toContain('Tag store unavailable')
    clickDialogButton('snippet-editor-save')
    await flushPromises()
    const versionCalls = postMock.mock.calls.filter((args) => args[0] === '/api/v1/snippets/{snippet_id}/versions')
    expect(versionCalls).toHaveLength(1)
    expect(putMock).toHaveBeenCalledTimes(2)
    expect(wrapper.get('[data-testid="snippet-status"]').text()).toBe(tr('views.AgentSnippetsView.status_saved'))
  })

  it('normalises empty folder and tag query values before loading', async () => {
    const { wrapper } = await makeWrapper('/agents/snippets?folder=&tag=')
    expect(getMock).toHaveBeenCalledWith('/api/v1/snippets', expect.objectContaining({
      params: { query: { folder_id: null, search: null, tag: null, limit: 100 } },
    }))
    expect(wrapper.find('[data-testid="snippet-item-snippet-1"]').exists()).toBe(true)
  })
})
