import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import type { Mock } from 'vitest'
import { flushPromises, mount, enableAutoUnmount } from '@vue/test-utils'
import { createRouter, createWebHistory } from 'vue-router'
import { nextTick as vueNextTick } from 'vue'

// Restore the REAL vue-router: the shared vitest setup (src/__tests__/setup.ts)
// mocks 'vue-router' with a stub router whose currentRoute is pinned to a
// no-match route. This spec asserts on the loaded collection and error state,
// which depend on the real useRoute()/navigation (same override pattern as
// routerFeatureFlagGuard.spec.ts / demo-handoff.spec.ts).
vi.mock('vue-router', async () => {
  const actual = await vi.importActual<typeof import('vue-router')>('vue-router')
  return actual
})

async function nextTick() {
  await vueNextTick()
  await flushPromises()
}

const getMock = vi.fn()
const postMock = vi.fn()

vi.mock('../lib/api/client', () => ({
  api: {
    GET: vi.fn(async (...args: unknown[]) => ({ data: await getMock(...args), error: undefined })),
    POST: vi.fn(async (...args: unknown[]) => ({ data: await postMock(...args), error: undefined })),
    PATCH: vi.fn().mockResolvedValue({ data: {}, error: undefined }),
  },
}))

import { api } from '../lib/api/client'
import CollectionDetailView from '../views/CollectionDetailView.vue'

// Every test mounts the view without unmounting; tear wrappers down so pending
// install reads cannot settle into the next spec's shared API mocks.
enableAutoUnmount(afterEach)

const router = createRouter({
  history: createWebHistory(),
  routes: [
    { path: '/library', name: 'library', component: { template: '<div/>' } },
    { path: '/library/collections/:id', name: 'library-collection-detail', component: CollectionDetailView },
  ],
})

function makeCollection(overrides: Record<string, unknown> = {}) {
  return {
    id: 'col-1',
    name: 'My Collection',
    slug: 'my-collection',
    status: 'draft',
    description: 'A bundle of primitives',
    manifest_pins: [{ slug: 'my-schema', version: '1.0' }],
    ...overrides,
  }
}

function makeInstall() {
  return {
    install_id: 'install-1',
    collection_id: 'col-1',
    collection_version: '1.0',
    organisation_id: 'org-1',
    status: 'installed',
    registry_sourced: false,
    agents_granted: false,
    resolved_manifest: null,
    connector_checklist: null,
    installed_entities: null,
    runnable: true,
    created_at: '2026-09-13T00:00:00Z',
  }
}

function mockPublishedCollection(installItems: unknown[] = []) {
  getMock.mockImplementation(async (path: string) => {
    if (String(path).includes('/installs')) return { items: installItems }
    return makeCollection({ status: 'published' })
  })
}

describe('CollectionDetailView (FAR-760)', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    getMock.mockResolvedValue(makeCollection())
    postMock.mockResolvedValue({ status: 'published' })
  })

  it('loads and renders a draft collection with its pins', async () => {
    router.push('/library/collections/col-1')
    await router.isReady()
    const wrapper = mount(CollectionDetailView, { global: { plugins: [router] } })

    // While loading, shows the loading state.
    await nextTick()
    await nextTick()

    expect(wrapper.text()).toContain('My Collection')
    expect(wrapper.text()).toContain('my-schema@1.0')
    // FAR-2941: the raw slug is an internal install key, not buyer-visible.
    expect(wrapper.text()).not.toContain('@my-collection')
    // Draft status exposes the publish action.
    expect(wrapper.find('[data-testid="collection-publish"]').exists()).toBe(true)
  })

  it('states the entry prerequisites on the detail page (FAR-2941)', async () => {
    getMock.mockResolvedValue(makeCollection({
      content_json: {
        prerequisites: [
          { kind: 'connector', label: 'GitHub token with review write' },
          { kind: 'model_backend', label: 'One model backend per review tier' },
        ],
      },
    }))
    router.push('/library/collections/col-1')
    await router.isReady()
    const wrapper = mount(CollectionDetailView, { global: { plugins: [router] } })
    await nextTick()
    await nextTick()

    const block = wrapper.find('[data-testid="collection-detail-prerequisites"]')
    expect(block.exists()).toBe(true)
    expect(block.text()).toContain('GitHub token with review write')
    expect(block.text()).toContain('One model backend per review tier')
  })

  it('renders an error when the collection cannot be loaded', async () => {
    getMock.mockResolvedValue(undefined)
    router.push('/library/collections/missing')
    await router.isReady()
    const wrapper = mount(CollectionDetailView, { global: { plugins: [router] } })
    await nextTick()
    await nextTick()
    expect(wrapper.find('[role="alert"]').exists()).toBe(true)
  })

  it('publishes a draft collection and reflects the published status', async () => {
    router.push('/library/collections/col-1')
    await router.isReady()
    const wrapper = mount(CollectionDetailView, { global: { plugins: [router] } })
    await nextTick()
    await nextTick()

    await wrapper.find('[data-testid="collection-publish"]').trigger('click')
    await nextTick()
    await flushPromises()
    await nextTick()

    expect(postMock).toHaveBeenCalledTimes(1)
    const [path] = postMock.mock.calls[0] as [string, ...unknown[]]
    expect(path).toContain('/publish')

    // Status flips to published: the publish action is only shown for drafts.
    await vi.waitFor(() => {
      expect(wrapper.find('[data-testid="collection-publish"]').exists()).toBe(false)
    })
  })

  it('shows a publish error when the API rejects', async () => {
    postMock.mockResolvedValue(undefined)
    router.push('/library/collections/col-1')
    await router.isReady()
    const wrapper = mount(CollectionDetailView, { global: { plugins: [router] } })
    await nextTick()
    await nextTick()

    await wrapper.find('[data-testid="collection-publish"]').trigger('click')
    await nextTick()
    await flushPromises()
    await nextTick()

    expect(wrapper.find('[data-testid="collection-publish"]').exists()).toBe(true)
    expect(wrapper.find('[role="alert"]').exists()).toBe(true)
  })

  it('handles publish catch path (exception from POST)', async () => {
    postMock.mockRejectedValue(new Error('network error'))
    router.push('/library/collections/col-1')
    await router.isReady()
    const wrapper = mount(CollectionDetailView, { global: { plugins: [router] } })
    await nextTick()
    await nextTick()

    await wrapper.find('[data-testid="collection-publish"]').trigger('click')
    await nextTick()
    await flushPromises()
    await nextTick()

    expect(wrapper.find('[role="alert"]').exists()).toBe(true)
    expect(wrapper.text()).toContain('network error')
  })
})

describe('CollectionDetailView install action (FAR-826)', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    getMock.mockImplementation(makeCollection)
    postMock.mockResolvedValue({ status: 'published' })
  })

  it('does not offer the Install action for a draft collection', async () => {
    router.push('/library/collections/col-1')
    await router.isReady()
    const wrapper = mount(CollectionDetailView, { global: { plugins: [router] } })
    await nextTick()
    await nextTick()
    expect(wrapper.find('[data-testid="collection-install"]').exists()).toBe(false)
  })

  it('offers the Install action for a published collection', async () => {
    mockPublishedCollection()
    router.push('/library/collections/col-1')
    await router.isReady()
    const wrapper = mount(CollectionDetailView, { global: { plugins: [router] } })
    await nextTick()
    await nextTick()
    const button = wrapper.find('[data-testid="collection-install"]')
    expect(button.exists()).toBe(true)
    expect(button.attributes('aria-label') || button.text()).toBeTruthy()
  })

  it('POSTs to the install endpoint with the primitive id and refetches installs', async () => {
    mockPublishedCollection([])
    router.push('/library/collections/col-1')
    await router.isReady()
    const wrapper = mount(CollectionDetailView, { global: { plugins: [router] } })
    await nextTick()
    await nextTick()

    // After install succeeds, the refetched installs list renders the record.
    getMock.mockImplementation(async (path: string) => {
      if (String(path).includes('/installs')) return { items: [makeInstall()] }
      return makeCollection({ status: 'published' })
    })

    await wrapper.find('[data-testid="collection-install"]').trigger('click')
    await nextTick()
    await flushPromises()
    await nextTick()

    expect(postMock).toHaveBeenCalledTimes(1)
    const [installPath, installOpts] = postMock.mock.calls[0] as [string, { params: { path: { primitive_id: string } } }]
    expect(installPath).toBe('/api/v1/libraries/collections/{primitive_id}/install')
    expect(installOpts.params.path.primitive_id).toBe('col-1')

    // Installs list was refetched and renders the new install.
    const installsGetCalls = getMock.mock.calls.filter((c: unknown[]) => String(c[0]).includes('/installs'))
    expect(installsGetCalls.length).toBeGreaterThanOrEqual(2)
    expect(wrapper.text()).toContain('v1.0')
    expect(wrapper.find('[data-testid="collection-install-warnings"]').exists()).toBe(false)
  })

  it('renders a placeholder version when the install record has no collection version', async () => {
    mockPublishedCollection([{ ...makeInstall(), collection_version: '' }])
    router.push('/library/collections/col-1')
    await router.isReady()
    const wrapper = mount(CollectionDetailView, { global: { plugins: [router] } })
    await nextTick()
    await nextTick()

    expect(wrapper.text()).toContain('v?')
  })

  it('renders re-provision warnings returned by a successful install', async () => {
    mockPublishedCollection([])
    const warning =
      '2 credential(s) were not exported with this bundle; re-provision them on this instance: node.env.API_KEY, node.env.OTHER_KEY.'
    postMock.mockResolvedValue({
      ...makeInstall(),
      resolved_manifest: { warnings: [warning] },
    })
    router.push('/library/collections/col-1')
    await router.isReady()
    const wrapper = mount(CollectionDetailView, { global: { plugins: [router] } })
    await nextTick()
    await nextTick()

    await wrapper.find('[data-testid="collection-install"]').trigger('click')
    await nextTick()
    await flushPromises()
    await nextTick()

    const region = wrapper.find('[data-testid="collection-install-warnings"]')
    expect(region.exists()).toBe(true)
    // The styled block now renders inside the always-mounted polite live
    // region, so its politeness is inherited from the container.
    expect(region.attributes('aria-live')).toBeUndefined()
    expect(region.attributes('role')).toBeUndefined()
    expect(
      wrapper
        .find('[data-testid="collection-install-warnings-live"]')
        .element.contains(region.element as HTMLElement),
    ).toBe(true)
    expect(region.text()).toContain('This collection installed with warnings')
    expect(region.text()).toContain('Review each warning below')
    expect(region.text()).toContain(warning)
  })

  it('renders warnings from the refetched install so a reload keeps them visible', async () => {
    const warning =
      "2 credential(s) were not exported with this bundle; re-provision them on this instance: node.env.API_KEY, node.env.OTHER_KEY."
    mockPublishedCollection([
      { ...makeInstall(), resolved_manifest: { warnings: [warning] } },
    ])
    router.push('/library/collections/col-1')
    await router.isReady()
    const wrapper = mount(CollectionDetailView, { global: { plugins: [router] } })
    await nextTick()
    await nextTick()

    const region = wrapper.find('[data-testid="collection-install-warnings"]')
    expect(postMock).not.toHaveBeenCalled()
    expect(region.exists()).toBe(true)
    expect(region.text()).toContain(warning)
  })

  it('keeps the standing install warnings when a later install attempt fails', async () => {
    const warning =
      "1 credential(s) were not exported with this bundle; re-provision them on this instance: node.env.API_KEY."
    mockPublishedCollection([
      { ...makeInstall(), resolved_manifest: { warnings: [warning] } },
    ])
    vi.mocked(api.POST).mockResolvedValueOnce({
      data: undefined,
      error: 'Forbidden',
    } as never)
    router.push('/library/collections/col-1')
    await router.isReady()
    const wrapper = mount(CollectionDetailView, { global: { plugins: [router] } })
    await nextTick()
    await nextTick()

    await wrapper.find('[data-testid="collection-install"]').trigger('click')
    await nextTick()
    await flushPromises()
    await nextTick()

    expect(wrapper.find('[data-testid="collection-install-error"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="collection-install-warnings"]').text()).toContain(warning)
  })

  it('does not render the warning region when warnings are empty', async () => {
    mockPublishedCollection([])
    postMock.mockResolvedValue({
      ...makeInstall(),
      resolved_manifest: { warnings: [] },
    })
    router.push('/library/collections/col-1')
    await router.isReady()
    const wrapper = mount(CollectionDetailView, { global: { plugins: [router] } })
    await nextTick()
    await nextTick()

    await wrapper.find('[data-testid="collection-install"]').trigger('click')
    await nextTick()
    await flushPromises()
    await nextTick()

    expect(wrapper.find('[data-testid="collection-install-warnings"]').exists()).toBe(false)
  })

  it.each([
    ['resolved_manifest is absent', undefined],
    ['resolved_manifest has no warnings key', {}],
    ['warnings is not an array', { warnings: 'credential(s) stripped' }],
    ['warnings holds no usable strings', { warnings: [42, null, '   '] }],
  ])('renders nothing when the install payload is malformed: %s', async (_label, resolved_manifest) => {
    mockPublishedCollection([{ ...makeInstall(), resolved_manifest }])
    router.push('/library/collections/col-1')
    await router.isReady()
    const wrapper = mount(CollectionDetailView, { global: { plugins: [router] } })
    await nextTick()
    await nextTick()

    expect(wrapper.find('[data-testid="collection-install-warnings"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="collection-install"]').exists()).toBe(true)
    expect(wrapper.find('[role="alert"]').exists()).toBe(false)
  })

  it('escapes warning markup instead of rendering it as HTML', async () => {
    const warning = '<img src=x onerror="alert(1)"> credential node.env.API_KEY was not exported.'
    mockPublishedCollection([
      { ...makeInstall(), resolved_manifest: { warnings: [warning] } },
    ])
    router.push('/library/collections/col-1')
    await router.isReady()
    const wrapper = mount(CollectionDetailView, { global: { plugins: [router] } })
    await nextTick()
    await nextTick()

    const region = wrapper.find('[data-testid="collection-install-warnings"]')
    expect(region.find('img').exists()).toBe(false)
    expect(region.text()).toContain(warning)
  })

  it('shows the newest install record warnings when the list carries more than one', async () => {
    const older = '1 credential(s) were not exported with this bundle; re-provision them on this instance: node.env.OLD_KEY.'
    const newer = '1 credential(s) were not exported with this bundle; re-provision them on this instance: node.env.NEW_KEY.'
    mockPublishedCollection([
      { ...makeInstall(), created_at: '2026-09-14T00:00:00Z', resolved_manifest: { warnings: [newer] } },
      { ...makeInstall(), created_at: '2026-09-13T00:00:00Z', resolved_manifest: { warnings: [older] } },
    ])
    router.push('/library/collections/col-1')
    await router.isReady()
    const wrapper = mount(CollectionDetailView, { global: { plugins: [router] } })
    await nextTick()
    await nextTick()

    const region = wrapper.find('[data-testid="collection-install-warnings"]')
    expect(region.text()).toContain(newer)
    expect(region.text()).not.toContain(older)
  })

  it('disables the Install button while the request is in flight', async () => {
    mockPublishedCollection([])
    router.push('/library/collections/col-1')
    await router.isReady()
    const wrapper = mount(CollectionDetailView, { global: { plugins: [router] } })
    await nextTick()
    await nextTick()

    let resolvePost: (value: { data: unknown; error: undefined }) => void = () => {}
    vi.mocked(api.POST).mockImplementationOnce(
      (() =>
        new Promise<{ data: unknown; error: undefined }>((resolve) => {
          resolvePost = resolve
        })) as never,
    )
    const click = wrapper.find('[data-testid="collection-install"]').trigger('click')
    await nextTick()
    expect(wrapper.find('[data-testid="collection-install"]').attributes('disabled')).toBeDefined()
    resolvePost({ data: { status: 'installed' }, error: undefined })
    await click
    await flushPromises()
  })

  it('renders an install error via the alert region when the API rejects', async () => {
    mockPublishedCollection([])
    vi.mocked(api.POST).mockResolvedValueOnce({
      data: undefined,
      error: 'Forbidden',
    } as never)
    router.push('/library/collections/col-1')
    await router.isReady()
    const wrapper = mount(CollectionDetailView, { global: { plugins: [router] } })
    await nextTick()
    await nextTick()

    await wrapper.find('[data-testid="collection-install"]').trigger('click')
    await nextTick()
    await flushPromises()
    await nextTick()

    expect(wrapper.find('[data-testid="collection-install-error"][role="alert"]').exists()).toBe(true)

    // FAR-1669: install is a non-idempotent POST, so the shared ErrorAlert
    // renders with retryable=false — no Retry button; the Install button is
    // the retry path.
    expect(vi.mocked(api.POST)).toHaveBeenCalledTimes(1)
    expect(wrapper.findAll('button').find((b) => b.text() === 'Retry')).toBeUndefined()
    expect(wrapper.find('[data-testid="error-alert-retry"]').exists()).toBe(false)
  })

  it('handles install catch path (exception from POST)', async () => {
    mockPublishedCollection([])
    vi.mocked(api.POST).mockRejectedValueOnce(new Error('network error'))
    router.push('/library/collections/col-1')
    await router.isReady()
    const wrapper = mount(CollectionDetailView, { global: { plugins: [router] } })
    await nextTick()
    await nextTick()

    await wrapper.find('[data-testid="collection-install"]').trigger('click')
    await nextTick()
    await flushPromises()
    await nextTick()

    expect(wrapper.find('[data-testid="collection-install-error"][role="alert"]').exists()).toBe(true)
    expect(wrapper.text()).toContain('network error')
  })
})

// WCAG 4.1.3 (Status Messages): a status message must be announced without
// moving focus. An aria-live region that enters the DOM in the same mutation
// as its own content is not reliably announced, so the announcing container
// has to pre-exist and stay empty while the install is still in flight — only
// then can the re-provision warning reach a screen-reader user who never looks
// at the top of the page.
describe('CollectionDetailView install warning announcement (FAR-1231)', () => {
  const LIVE_REGION = '[data-testid="collection-install-warnings-live"]'
  const WARNING_REGION = '[data-testid="collection-install-warnings"]'

  beforeEach(() => {
    vi.clearAllMocks()
    postMock.mockResolvedValue({ status: 'published' })
  })

  it('mounts the polite live region empty before an install is attempted', async () => {
    mockPublishedCollection([])
    router.push('/library/collections/col-1')
    await router.isReady()
    const wrapper = mount(CollectionDetailView, { global: { plugins: [router] } })
    await nextTick()
    await nextTick()

    const live = wrapper.find(LIVE_REGION)
    expect(live.exists()).toBe(true)
    expect(live.attributes('aria-live')).toBe('polite')
    // Nothing rendered yet, and nothing in the accessibility tree removed.
    expect(live.element.children.length).toBe(0)
    expect(live.text()).toBe('')
    expect(live.attributes('hidden')).toBeUndefined()
    expect(live.attributes('aria-hidden')).toBeUndefined()
    expect(wrapper.find(WARNING_REGION).exists()).toBe(false)
  })

  it('keeps the empty live region exposed to assistive tech', async () => {
    mockPublishedCollection([])
    router.push('/library/collections/col-1')
    await router.isReady()
    const wrapper = mount(CollectionDetailView, { global: { plugins: [router] } })
    await nextTick()
    await nextTick()

    // The empty container must be out of flow WITHOUT leaving the a11y tree.
    // `empty:hidden` compiles to `display: none`, and no screen reader
    // announces a live region that was display:none when it populated — which
    // would reinstate the exact bug this change exists to fix. `empty:sr-only`
    // is position:absolute (no phantom space-y-4 gap) but still exposed.
    //
    // Asserted on the class rather than computed style: vite.config.ts
    // deliberately injects only the two JsonViewer stylesheets into jsdom
    // (test.css.include), so Tailwind output is not available here.
    const live = wrapper.find(LIVE_REGION)
    expect(live.classes()).toContain('empty:sr-only')
    expect(live.classes()).not.toContain('empty:hidden')
    expect(live.classes()).not.toContain('hidden')
  })

  it('adds the warning text to the already-mounted live region after install', async () => {
    mockPublishedCollection([])
    const warning =
      '2 credential(s) were not exported with this bundle; re-provision them on this instance: node.env.API_KEY, node.env.OTHER_KEY.'
    postMock.mockResolvedValue({
      ...makeInstall(),
      resolved_manifest: { warnings: [warning] },
    })
    router.push('/library/collections/col-1')
    await router.isReady()
    const wrapper = mount(CollectionDetailView, { global: { plugins: [router] } })
    await nextTick()
    await nextTick()

    const live = wrapper.find(LIVE_REGION)
    expect(live.element.children.length).toBe(0)

    await wrapper.find('[data-testid="collection-install"]').trigger('click')
    await nextTick()
    await flushPromises()
    await nextTick()

    // Same DOM node throughout: content was inserted into a live region that
    // was already on the page, which is what gets announced.
    expect(wrapper.find(LIVE_REGION).element).toBe(live.element)
    expect(wrapper.find(WARNING_REGION).exists()).toBe(true)
    // The element is no longer `:empty`, so the sr-only rule stops matching
    // and the warning box lays out normally.
    expect(wrapper.find(LIVE_REGION).text()).toContain(warning)
  })

  it('leaves the live region empty when the installed bundle stripped nothing', async () => {
    mockPublishedCollection([])
    postMock.mockResolvedValue({ ...makeInstall(), resolved_manifest: { warnings: [] } })
    router.push('/library/collections/col-1')
    await router.isReady()
    const wrapper = mount(CollectionDetailView, { global: { plugins: [router] } })
    await nextTick()
    await nextTick()

    await wrapper.find('[data-testid="collection-install"]').trigger('click')
    await nextTick()
    await flushPromises()
    await nextTick()

    expect(wrapper.find(WARNING_REGION).exists()).toBe(false)
    expect(wrapper.find(LIVE_REGION).element.children.length).toBe(0)
  })

  it('does not report an install failure when only the follow-up refetch fails', async () => {
    const warning =
      '1 credential(s) were not exported with this bundle; re-provision them on this instance: node.env.API_KEY.'
    // The mount-time installs GET succeeds; the refetch after the install POST
    // rejects the way api.GET does on a transport failure.
    let installListCalls = 0
    getMock.mockImplementation(async (path: string) => {
      if (String(path).includes('/installs')) {
        installListCalls += 1
        if (installListCalls > 1) throw new Error('network down')
        return { items: [] }
      }
      return makeCollection({ status: 'published' })
    })
    postMock.mockResolvedValue({ ...makeInstall(), resolved_manifest: { warnings: [warning] } })
    router.push('/library/collections/col-1')
    await router.isReady()
    const wrapper = mount(CollectionDetailView, { global: { plugins: [router] } })
    await nextTick()
    await nextTick()

    await wrapper.find('[data-testid="collection-install"]').trigger('click')
    await nextTick()
    await flushPromises()
    await nextTick()

    // The install itself succeeded, so a red "install failed" would contradict
    // the re-provision warning sitting right above it.
    expect(wrapper.find('[data-testid="collection-install-error"]').exists()).toBe(false)
    expect(wrapper.find(WARNING_REGION).text()).toContain(warning)
  })
})

describe('CollectionDetailView update-available flow (FAR-759)', () => {
  function mockPublishedCollectionWithUpdate(updateAvailable: boolean) {
    getMock.mockImplementation(async (path: string) => {
      if (String(path).includes('/installs')) {
        return {
          items: [
            {
              ...makeInstall(),
              update_available: updateAvailable,
              available_version: updateAvailable ? '1.1' : null,
            },
          ],
        }
      }
      return makeCollection({ status: 'published' })
    })
  }

  beforeEach(() => {
    vi.clearAllMocks()
    getMock.mockResolvedValue(makeCollection())
    postMock.mockResolvedValue({ status: 'installed' })
  })

  it('surfaces the update-available badge and Upgrade action on an install with a newer version', async () => {
    mockPublishedCollectionWithUpdate(true)
    router.push('/library/collections/col-1')
    await router.isReady()
    const wrapper = mount(CollectionDetailView, { global: { plugins: [router] } })
    await nextTick()
    await nextTick()

    const badge = wrapper.find('[data-testid="collection-update-available"]')
    expect(badge.exists()).toBe(true)
    expect(badge.text()).toContain('1.1')
    expect(wrapper.find('[data-testid="collection-upgrade"]').exists()).toBe(true)
  })

  it('hides the badge and Upgrade action when the install is current', async () => {
    mockPublishedCollectionWithUpdate(false)
    router.push('/library/collections/col-1')
    await router.isReady()
    const wrapper = mount(CollectionDetailView, { global: { plugins: [router] } })
    await nextTick()
    await nextTick()

    expect(wrapper.find('[data-testid="collection-update-available"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="collection-upgrade"]').exists()).toBe(false)
  })

  it('POSTs to the upgrade endpoint and refetches installs', async () => {
    mockPublishedCollectionWithUpdate(true)
    router.push('/library/collections/col-1')
    await router.isReady()
    const wrapper = mount(CollectionDetailView, { global: { plugins: [router] } })
    await nextTick()
    await nextTick()

    await wrapper.find('[data-testid="collection-upgrade"]').trigger('click')
    await nextTick()
    await flushPromises()
    await nextTick()

    expect(postMock).toHaveBeenCalledTimes(1)
    const [path, init] = postMock.mock.calls[0] as [string, { params: { path: Record<string, string> } }]
    expect(path).toContain('/upgrade')
    expect(init.params.path.primitive_id).toBe('col-1')
    expect(init.params.path.install_id).toBe('install-1')
  })

  it('shows the upgrade error box when the upgrade API call fails', async () => {
    mockPublishedCollectionWithUpdate(true)
    postMock.mockRejectedValue(new Error('boom'))
    router.push('/library/collections/col-1')
    await router.isReady()
    const wrapper = mount(CollectionDetailView, { global: { plugins: [router] } })
    await nextTick()
    await nextTick()

    await wrapper.find('[data-testid="collection-upgrade"]').trigger('click')
    await nextTick()
    await flushPromises()
    await nextTick()

    expect(wrapper.find('[data-testid="collection-upgrade-error"]').exists()).toBe(true)
  })

  it('shows the upgrade error box when the upgrade API returns an error payload', async () => {
    mockPublishedCollectionWithUpdate(true)
    vi.mocked(api.POST).mockResolvedValueOnce({
      data: undefined,
      error: 'Forbidden',
    } as never)
    router.push('/library/collections/col-1')
    await router.isReady()
    const wrapper = mount(CollectionDetailView, { global: { plugins: [router] } })
    await nextTick()
    await nextTick()

    await wrapper.find('[data-testid="collection-upgrade"]').trigger('click')
    await nextTick()
    await flushPromises()
    await nextTick()

    expect(wrapper.find('[data-testid="collection-upgrade-error"]').exists()).toBe(true)
  })

  it('handles upgrade catch path (exception from POST)', async () => {
    mockPublishedCollectionWithUpdate(true)
    vi.mocked(api.POST).mockRejectedValueOnce(new Error('network error'))
    router.push('/library/collections/col-1')
    await router.isReady()
    const wrapper = mount(CollectionDetailView, { global: { plugins: [router] } })
    await nextTick()
    await nextTick()

    await wrapper.find('[data-testid="collection-upgrade"]').trigger('click')
    await nextTick()
    await flushPromises()
    await nextTick()

    expect(wrapper.find('[data-testid="collection-upgrade-error"]').exists()).toBe(true)
    expect(wrapper.text()).toContain('network error')
  })

  it('renders a placeholder version when the update has no available version', async () => {
    getMock.mockImplementation(async (path: string) => {
      if (String(path).includes('/installs')) {
        return {
          items: [
            {
              ...makeInstall(),
              update_available: true,
              available_version: null,
            },
          ],
        }
      }
      return makeCollection({ status: 'published' })
    })
    router.push('/library/collections/col-1')
    await router.isReady()
    const wrapper = mount(CollectionDetailView, { global: { plugins: [router] } })
    await nextTick()
    await nextTick()

    const badge = wrapper.find('[data-testid="collection-update-available"]')
    expect(badge.exists()).toBe(true)
    expect(badge.text()).toContain('?')
  })
})

describe('CollectionDetailView grantAgents flow', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    getMock.mockResolvedValue(makeCollection({ status: 'published' }))
    postMock.mockResolvedValue({ status: 'published' })
  })

  it('shows Grant Access button for registry-sourced install without agents granted', async () => {
    mockPublishedCollection([
      { ...makeInstall(), registry_sourced: true, agents_granted: false, install_id: 'install-1' },
    ])
    router.push('/library/collections/col-1')
    await router.isReady()
    const wrapper = mount(CollectionDetailView, { global: { plugins: [router] } })
    await nextTick()
    await nextTick()

    const grantBtn = wrapper.find('[data-testid="collection-grant-agents"]')
    expect(grantBtn.exists()).toBe(true)
    expect(grantBtn.text()).toContain('Grant Access')
  })

  it('calls grantAgents endpoint and updates the install', async () => {
    mockPublishedCollection([
      { ...makeInstall(), registry_sourced: true, agents_granted: false, install_id: 'install-1' },
    ])
    router.push('/library/collections/col-1')
    await router.isReady()
    const wrapper = mount(CollectionDetailView, { global: { plugins: [router] } })
    await nextTick()
    await nextTick()

    const updatedInstall = { ...makeInstall(), registry_sourced: true, agents_granted: true, install_id: 'install-1' }
    postMock.mockResolvedValueOnce(updatedInstall)

    await wrapper.find('[data-testid="collection-grant-agents"]').trigger('click')
    await nextTick()
    await flushPromises()
    await nextTick()

    expect(postMock).toHaveBeenCalledWith(
      '/api/v1/libraries/collections/{primitive_id}/installs/{install_id}/grant',
      expect.objectContaining({
        params: {
          path: { primitive_id: 'col-1', install_id: 'install-1' },
        },
      }),
    )
    expect(wrapper.text()).toContain('Granted')
  })

  it('handles grantAgents error', async () => {
    mockPublishedCollection([
      { ...makeInstall(), registry_sourced: true, agents_granted: false, install_id: 'install-1' },
    ])
    postMock.mockRejectedValueOnce(new Error('grant failed'))
    router.push('/library/collections/col-1')
    await router.isReady()
    const wrapper = mount(CollectionDetailView, { global: { plugins: [router] } })
    await nextTick()
    await nextTick()

    await wrapper.find('[data-testid="collection-grant-agents"]').trigger('click')
    await nextTick()
    await flushPromises()
    await nextTick()

    expect(wrapper.find('[role="alert"]').exists()).toBe(true)
    expect(wrapper.text()).toContain('grant failed')
  })
})

describe('CollectionDetailView connector checklist', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    postMock.mockResolvedValue({ status: 'published' })
  })

  it('renders connector checklist with status badges', async () => {
    mockPublishedCollection([
      {
        ...makeInstall(),
        connector_checklist: [
          { connector_type_id: 'github', status: 'configured+bound' },
          { connector_type_id: 'slack', status: 'configured' },
          { connector_type_id: 'jira', status: 'missing' },
        ],
      },
    ])
    router.push('/library/collections/col-1')
    await router.isReady()
    const wrapper = mount(CollectionDetailView, { global: { plugins: [router] } })
    await nextTick()
    await nextTick()

    expect(wrapper.text()).toContain('github')
    expect(wrapper.text()).toContain('slack')
    expect(wrapper.text()).toContain('jira')
    expect(wrapper.text()).toContain('configured+bound')
    expect(wrapper.text()).toContain('configured')
    expect(wrapper.text()).toContain('missing')
  })

  it('collapses alternative connector requirements into one grouped checklist row', async () => {
    mockPublishedCollection([
      {
        ...makeInstall(),
        connector_checklist: [
          { connector_type_id: 'github', status: 'configured+bound', requirement_group: 'code_source' },
          { connector_type_id: 'gitlab', status: 'missing', requirement_group: 'code_source' },
          { connector_type_id: 'slack', status: 'missing' },
        ],
      },
    ])
    router.push('/library/collections/col-1')
    await router.isReady()
    const wrapper = mount(CollectionDetailView, { global: { plugins: [router] } })
    await nextTick()
    await nextTick()

    expect(wrapper.text()).toContain('code_source: github')
    expect(wrapper.text()).toContain('configured+bound')
    expect(wrapper.text()).toContain('slack')
    expect(wrapper.text()).not.toContain('gitlab')
  })

  it('collapses alternative_group connector requirements into one grouped checklist row', async () => {
    mockPublishedCollection([
      {
        ...makeInstall(),
        connector_checklist: [
          { connector_type_id: 'github', status: 'configured+bound', alternative_group: 'code_source' },
          { connector_type_id: 'gitlab', status: 'missing', alternative_group: 'code_source' },
          { connector_type_id: 'slack', status: 'missing' },
        ],
      },
    ])
    router.push('/library/collections/col-1')
    await router.isReady()
    const wrapper = mount(CollectionDetailView, { global: { plugins: [router] } })
    await nextTick()
    await nextTick()

    expect(wrapper.text()).toContain('code_source: github')
    expect(wrapper.text()).toContain('configured+bound')
    expect(wrapper.text()).toContain('slack')
    expect(wrapper.text()).not.toContain('gitlab')
  })

  it('shows Create Connector link for unconfigured connectors', async () => {
    mockPublishedCollection([
      {
        ...makeInstall(),
        connector_checklist: [
          { connector_type_id: 'github', status: 'missing' },
        ],
      },
    ])
    router.push('/library/collections/col-1')
    await router.isReady()
    const wrapper = mount(CollectionDetailView, { global: { plugins: [router] } })
    await nextTick()
    await nextTick()

    const createLink = wrapper.find('[data-testid="collection-create-connector"]')
    expect(createLink.exists()).toBe(true)
  })

  it('renders runnable status', async () => {
    mockPublishedCollection([{ ...makeInstall(), runnable: true }])
    router.push('/library/collections/col-1')
    await router.isReady()
    const wrapper = mount(CollectionDetailView, { global: { plugins: [router] } })
    await nextTick()
    await nextTick()

    expect(wrapper.text()).toContain('Ready to run')
  })

  it('renders not runnable status', async () => {
    mockPublishedCollection([{ ...makeInstall(), runnable: false }])
    router.push('/library/collections/col-1')
    await router.isReady()
    const wrapper = mount(CollectionDetailView, { global: { plugins: [router] } })
    await nextTick()
    await nextTick()

    expect(wrapper.text()).toContain('Not ready to run')
  })
})

// FAR-2973: an install whose review tiers are not all bound is not ready, the
// readiness report names each unbound tier, and the fix is applied in place on
// the install record (no uninstall / reinstall).
const unmappedInstall = (over: Record<string, unknown> = {}) => ({
  ...makeInstall(),
  runnable: false,
  resolved_manifest: { tier_backend_mapping: { light: 'b1', standard: 'b1' } },
  readiness: {
    runnable: false,
    unmet: [
      { code: 'tier_backend.unmapped', detail: "Review tier 'deep' has no model backend bound on this install; bind one before running" },
    ],
  },
  ...over,
})

function mockWithBackends(installItems: unknown[]) {
  getMock.mockImplementation(async (path: string) => {
    if (String(path).includes('/installs')) return { items: installItems }
    if (String(path).includes('/model-backends')) {
      return {
        total: 2,
        items: [
          { id: 'b1', name: 'backend-one', display_name: 'Backend One' },
          { id: 'b2', name: 'backend-two', display_name: null },
        ],
      }
    }
    return makeCollection({ status: 'published' })
  })
}

describe('CollectionDetailView - review tier mapping (FAR-2973)', () => {
  it('names every unmet requirement with the backend, not a generic reason', async () => {
    mockPublishedCollection([unmappedInstall()])
    router.push('/library/collections/col-1')
    await router.isReady()
    const wrapper = mount(CollectionDetailView, { global: { plugins: [router] } })
    await nextTick()
    await nextTick()

    const unmet = wrapper.find('[data-testid="collection-install-unmet"]')
    expect(unmet.exists()).toBe(true)
    expect(unmet.text()).toContain("Review tier 'deep' has no model backend bound")
  })

  it('offers the completion action only when a review tier is unbound', async () => {
    mockPublishedCollection([
      unmappedInstall(),
      // An ordinary entry: no mapping key, so nothing is unbound for it.
      { ...makeInstall(), install_id: 'install-2', runnable: false, resolved_manifest: { warnings: [] } },
    ])
    router.push('/library/collections/col-1')
    await router.isReady()
    const wrapper = mount(CollectionDetailView, { global: { plugins: [router] } })
    await nextTick()
    await nextTick()

    expect(wrapper.findAll('[data-testid="collection-complete-tier-mapping"]')).toHaveLength(1)
  })

  it('saves the mapping in place and reflects the new readiness', async () => {
    mockWithBackends([unmappedInstall()])
    ;(api.PATCH as Mock).mockResolvedValue({
      data: {
        ...makeInstall(),
        runnable: true,
        resolved_manifest: { tier_backend_mapping: { light: 'b1', standard: 'b1', deep: 'b1' } },
        readiness: { runnable: true, unmet: [] },
      },
      error: undefined,
    })
    router.push('/library/collections/col-1')
    await router.isReady()
    const wrapper = mount(CollectionDetailView, {
      global: { plugins: [router], stubs: { teleport: true } },
    })
    await nextTick()
    await nextTick()

    await wrapper.find('[data-testid="collection-complete-tier-mapping"]').trigger('click')
    await nextTick()
    await nextTick()

    // The dialog seeds the tiers the install already binds and suggests the
    // first backend for the unbound one.
    expect(wrapper.find('[data-testid="tier-backend-mapping-light"]').exists()).toBe(true)

    await wrapper.find('[data-testid="collection-tier-mapping-save"]').trigger('click')
    await nextTick()
    await flushPromises()

    expect(api.PATCH).toHaveBeenCalledWith(
      '/api/v1/libraries/collections/{primitive_id}/installs/{install_id}/tier-backend-mapping',
      {
        params: { path: { primitive_id: 'col-1', install_id: 'install-1' } },
        body: { tier_backend_mapping: { light: 'b1', standard: 'b1', deep: 'b1' } },
      },
    )
    // The card now reads the install the PATCH returned.
    expect(wrapper.text()).toContain('Ready to run')
    expect(wrapper.find('[data-testid="collection-tier-mapping-saved"]').exists()).toBe(true)
  })

  it('surfaces a refused mapping and keeps the editor open', async () => {
    mockWithBackends([unmappedInstall()])
    ;(api.PATCH as Mock).mockResolvedValue({
      data: undefined,
      error: { detail: 'Collection does not declare a review-tier backend mapping' },
    })
    router.push('/library/collections/col-1')
    await router.isReady()
    const wrapper = mount(CollectionDetailView, {
      global: { plugins: [router], stubs: { teleport: true } },
    })
    await nextTick()
    await nextTick()

    await wrapper.find('[data-testid="collection-complete-tier-mapping"]').trigger('click')
    await nextTick()
    await nextTick()
    await wrapper.find('[data-testid="collection-tier-mapping-save"]').trigger('click')
    await nextTick()
    await flushPromises()

    expect(wrapper.text()).toContain('does not declare a review-tier backend mapping')
    expect(wrapper.find('[data-testid="collection-tier-mapping-saved"]').exists()).toBe(false)
  })

  it('loads every page of model backends for the tier picker', async () => {
    mockPublishedCollection([unmappedInstall()])
    const pages: number[] = []
    getMock.mockImplementation(async (path: string, init?: { params?: { query?: { page?: number } } }) => {
      if (String(path).includes('/installs')) return { items: [unmappedInstall()] }
      if (String(path).includes('/model-backends')) {
        const page = init?.params?.query?.page ?? 1
        pages.push(page)
        if (page === 1) {
          return {
            total: 101,
            items: Array.from({ length: 100 }, (_, index) => ({
              id: `b-${index}`,
              name: `backend-${index}`,
              display_name: null,
            })),
          }
        }
        return {
          total: 101,
          items: [{ id: 'b-100', name: 'backend-100', display_name: null }],
        }
      }
      return makeCollection({ status: 'published' })
    })
    router.push('/library/collections/col-1')
    await router.isReady()
    const wrapper = mount(CollectionDetailView, {
      global: { plugins: [router], stubs: { teleport: true } },
    })
    await nextTick()
    await nextTick()

    await wrapper.find('[data-testid="collection-complete-tier-mapping"]').trigger('click')
    await nextTick()
    await flushPromises()
    await nextTick()

    expect(pages).toEqual([1, 2])
    const vm = wrapper.vm as unknown as { tierMappingBackends: Array<{ id: string }> }
    expect(vm.tierMappingBackends).toHaveLength(101)
    expect(vm.tierMappingBackends.map((backend) => backend.id)).toContain('b-100')
  })
})
