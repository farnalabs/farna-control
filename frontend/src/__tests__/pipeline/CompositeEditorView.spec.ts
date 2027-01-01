import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { FOCUSABLE_SELECTOR } from '../../composables/useFocusTrap'
import type { Node as FlowNode } from '@vue-flow/core'
import { enableAutoUnmount, mount, flushPromises } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { nextTick } from 'vue'

const { getMock, postMock, putMock, getAccessTokenMock, routerPush, routeState } = vi.hoisted(() => ({
  getMock: vi.fn(),
  postMock: vi.fn(),
  putMock: vi.fn(),
  getAccessTokenMock: vi.fn(),
  routerPush: vi.fn(),
  routeState: { params: { id: 'tpl-1' } as Record<string, string>, query: {} as Record<string, string> },
}))

// Heavy third-party widget: stub the real flow renderer but render each node's
// named slot (keyed by its node `type`) so the node-kind templates in
// CompositeEditorView are actually exercised. Without this the manual/agent/
// composite `<template #node-*>` divs never execute and the changed-lines
// coverage gate fails on them (FAR-1249).
vi.mock('@vue-flow/core', () => ({
  VueFlow: {
    name: 'VueFlow',
    props: ['nodes', 'edges'],
    template: `
      <div class="vue-flow-stub">
        <template v-for="n in (nodes || [])" :key="n.id">
          <slot v-if="n.type === 'manual'" name="node-manual" :id="n.id" :data="n.data" />
          <slot v-else-if="n.type === 'agent'" name="node-agent" :id="n.id" :data="n.data" />
          <slot v-else-if="n.type === 'composite'" name="node-composite" :id="n.id" :data="n.data" />
          <slot v-else-if="n.type === 'dispatch'" name="node-dispatch" :id="n.id" :data="n.data" />
        </template>
      </div>`,
  },
}))
vi.mock('@vue-flow/background', () => ({ Background: { template: '<div />' } }))
vi.mock('@vue-flow/controls', () => ({ Controls: { template: '<div />' } }))

vi.mock('../../components/pipeline/composite/PortDefinitionPanel.vue', () => ({
  default: {
    name: 'PortDefinitionPanelStub',
    props: ['ports', 'nodeIds', 'nodes'],
    emits: ['update:ports'],
    template: '<div data-testid="port-panel" />',
  },
}))

vi.mock('../../components/pipeline/composite/PublishCompositeFlow.vue', () => ({
  default: {
    name: 'PublishCompositeFlowStub',
    props: ['compositeId', 'ports'],
    emits: ['close', 'published'],
    template: '<div data-testid="publish-flow" />',
  },
}))

vi.mock('../../lib/api/client', () => ({
  api: { GET: getMock, POST: postMock, PUT: putMock, PATCH: vi.fn(), DELETE: vi.fn() },
  getAccessToken: getAccessTokenMock,
}))

vi.mock('../../composables/useApi', async () =>
  (await import('../helpers/pipelineEditorViewApi')).useApiMock(),
)

vi.mock('vue-router', () => ({
  useRoute: vi.fn(() => ({
    path: '/library/tpl-1/edit',
    fullPath: '/library/tpl-1/edit',
    params: routeState.params,
    query: routeState.query,
    hash: '',
    matched: [],
    name: null,
    redirectedFrom: undefined,
    meta: {},
  })),
  useRouter: vi.fn(() => ({ push: routerPush, replace: vi.fn() })),
  createRouter: vi.fn(),
  createWebHistory: vi.fn(() => ({})),
}))

import CompositeEditorView from '../../views/pipeline/CompositeEditorView.vue'
import { usePlanStore } from '../../stores/planStore'
import { useApiFns } from '../helpers/pipelineEditorViewApi'

// Every test mounts the full editor view, which starts fetches and may leave
// pending work behind; tear wrappers down after each test so a failed
// assertion cannot leak a mounted view into a later spec in the same worker.
enableAutoUnmount(afterEach)

function fakeJwt(orgRole: string): string {
  const header = btoa(JSON.stringify({ alg: 'HS256', typ: 'JWT' }))
  const payload = btoa(JSON.stringify({ sub: 'test@example.com', org_role: orgRole }))
  return `${header}.${payload}.signature`
}

const originalMatchMedia = window.matchMedia

function setMatchMedia(matches: boolean) {
  window.matchMedia = vi.fn().mockImplementation((query: string) => ({
    matches,
    media: query,
    onchange: null,
    addListener: vi.fn(),
    removeListener: vi.fn(),
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
    dispatchEvent: vi.fn(),
  })) as unknown as typeof window.matchMedia
}

function setMatchMediaController(initial: boolean) {
  const listeners = new Set<(event: MediaQueryListEvent) => void>()
  let matches = initial
  const mediaQuery = {
    get matches() {
      return matches
    },
    media: '(min-width: 768px)',
    onchange: null,
    addListener: vi.fn(),
    removeListener: vi.fn(),
    addEventListener: vi.fn((_event: string, listener: (event: MediaQueryListEvent) => void) => {
      listeners.add(listener)
    }),
    removeEventListener: vi.fn((_event: string, listener: (event: MediaQueryListEvent) => void) => {
      listeners.delete(listener)
    }),
    dispatchEvent: vi.fn(),
  } as unknown as MediaQueryList
  window.matchMedia = vi.fn().mockImplementation(() => mediaQuery) as unknown as typeof window.matchMedia
  return {
    set(next: boolean) {
      matches = next
      listeners.forEach((listener) => listener({ matches } as MediaQueryListEvent))
    },
  }
}

function templatePayload() {
  return {
    id: 'tpl-1',
    name: 'My Composite',
    parameter_ports_json: [
      { id: 'port-1', name: 'topic', label: 'Topic', description: 'the topic', type: 'string', required: true, default_value: 'news' },
    ],
  }
}

function editorPayload() {
  return {
    nodes: [
      { id: 'n1', node_type: 'agent', label: 'Writer Agent', position: { x: 10, y: 20 } },
      { id: 'n2', node_type: 'manual', label: null, position: { x: 0, y: 0 } },
    ],
    edges: [{ id: 'e1', source_node_id: 'n1', target_node_id: 'n2', edge_type: 'normal' }],
  }
}

function mountView(attachToBody = false) {
  return mount(CompositeEditorView, {
    ...(attachToBody ? { attachTo: document.body } : {}),
    global: {
      stubs: {
        BackLink: { template: '<div />' },
        PageHeader: { template: '<div />' },
      },
    },
  })
}

/** FormDialog/PrimeVue teleports to <body>, outside the mounted wrapper. */
function saveAsDialog(): HTMLElement | null {
  return document.body.querySelector<HTMLElement>('[role="dialog"]')
}

function dialogButtonByTestId(testid: string): HTMLButtonElement {
  const button = saveAsDialog()?.querySelector<HTMLButtonElement>(`[data-testid="${testid}"]`)
  if (!button) throw new Error(`dialog button "${testid}" not found`)
  return button
}

/** PrimeVue runs its enter/leave transition hooks on rAF; give them a tick. */
function settle(): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, 50))
}

async function flush() {
  await flushPromises()
  await nextTick()
}

// The `<script setup>` binding this assertion drives — named here because a
// setup binding is not part of the component's public instance type.
interface CompositeEditorSetup {
  flowNodes: FlowNode[]
}

function isCompositeEditorSetup(value: unknown): value is CompositeEditorSetup {
  if (typeof value !== 'object' || value === null) return false
  return 'flowNodes' in value && Array.isArray(value.flowNodes)
}

describe('CompositeEditorView', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.clearAllMocks()
    routeState.params = { id: 'tpl-1' }
    routeState.query = {}
    routerPush.mockClear()
    putMock.mockResolvedValue({ data: undefined, error: undefined })
    useApiFns.get.mockResolvedValue({ items: [] })
    useApiFns.post.mockResolvedValue({})
    useApiFns.put.mockResolvedValue({})
    useApiFns.delete.mockResolvedValue({})
    getAccessTokenMock.mockReturnValue(fakeJwt('admin'))
    getMock.mockImplementation((url: string) => {
      if (url === '/api/v1/composite-templates/{template_id}') {
        return Promise.resolve({ data: templatePayload(), error: undefined })
      }
      if (url === '/api/v1/composite-templates/{template_id}/editor') {
        return Promise.resolve({ data: editorPayload(), error: undefined })
      }
      if (url === '/api/v1/workspaces') {
        return Promise.resolve({
          data: {
            items: [{ id: 'ws-default', organisation_id: 'org-1', name: 'Default', description: 'Default workspace', owner_team_id: null, visibility: 'org', created_by: null, created_at: '2026-01-01T00:00:00Z', updated_at: '2026-01-01T00:00:00Z' }],
            total: 1,
            page: 1,
            page_size: 100,
          },
          error: undefined,
        })
      }
      return Promise.resolve({ data: null, error: undefined })
    })
    postMock.mockResolvedValue({ data: { id: 'new-tpl' }, error: undefined })
  })

  it('loads the editor: fetcher resolves with data, both endpoints map into the canvas/ports state', async () => {
    // FAR-629 fix: the fetcher previously returned a bare `{}`, so
    // useDataFetch's queryFn resolved undefined and vue-query threw
    // "<queryHash> data is undefined" — the page was a permanent error box
    // for every load. It now resolves `{ data: {} }` and the editor renders.
    const wrapper = mountView()
    await flush()

    // Both endpoints were fetched and the fetcher's mapping ran (vm state).
    expect(getMock).toHaveBeenCalledWith('/api/v1/composite-templates/{template_id}', {
      params: { path: { template_id: 'tpl-1' } },
    })
    expect(getMock).toHaveBeenCalledWith('/api/v1/composite-templates/{template_id}/editor', {
      params: { path: { template_id: 'tpl-1' } },
    })
    const vm = wrapper.vm as unknown as Record<string, unknown>
    expect(vm.compositeName).toBe('My Composite')
    expect(vm.flowNodes).toEqual([
      { id: 'n1', type: 'agent', position: { x: 10, y: 20 }, data: { label: 'Writer Agent' } },
      { id: 'n2', type: 'manual', position: { x: 0, y: 0 }, data: { label: 'Node #n2' } },
    ])
    expect(vm.flowEdges).toEqual([
      { id: 'e1', source: 'n1', target: 'n2', type: 'smoothstep', data: { edge_type: 'normal' } },
    ])
    // ports keep the canonical ParameterPort field names (default_value — not
    // the old renamed `default`), so every stored field round-trips on save
    expect(vm.ports).toEqual([
      { id: 'port-1', name: 'topic', label: 'Topic', description: 'the topic', type: 'string', required: true, default_value: 'news', multiline: false, options: null },
    ])

    // ...and the template renders the canvas + toolbar, not the error box
    expect(wrapper.find('.vue-flow-stub').exists()).toBe(true)
    expect(wrapper.text()).not.toContain('data is undefined')
    expect(wrapper.text()).toContain('Save as composite')
    wrapper.unmount()
  })

  it('renders the node-kind templates for manual, agent and composite nodes with the brand-mono flavour (FAR-1249)', async () => {
    // FAR-1249 restyled the canvas node "kind" labels (manual / agent /
    // composite) to the lowercase brand monospace flavour from the product
    // video. The VueFlow stub renders each node's named slot by type, so all
    // three `<template #node-*>` blocks execute and their labels render.
    getMock.mockImplementation((url: string) => {
      if (url === '/api/v1/composite-templates/{template_id}') {
        return Promise.resolve({ data: templatePayload(), error: undefined })
      }
      if (url === '/api/v1/composite-templates/{template_id}/editor') {
        return Promise.resolve({
          data: {
            nodes: [
              { id: 'n1', node_type: 'manual', label: 'Manual Step', position: { x: 0, y: 0 } },
              { id: 'n2', node_type: 'agent', label: 'Writer Agent', position: { x: 0, y: 0 } },
              { id: 'n3', node_type: 'composite', label: 'Composite Step', position: { x: 0, y: 0 } },
            ],
            edges: [],
          },
          error: undefined,
        })
      }
      return Promise.resolve({ data: null, error: undefined })
    })
    const wrapper = mountView()
    await flush()

    const text = wrapper.text()
    expect(text).toContain('MANUAL')
    expect(text).toContain('AGENT')
    expect(text).toContain('COMPOSITE')
    expect(text).toContain('Manual Step')
    expect(text).toContain('Writer Agent')
    expect(text).toContain('Composite Step')

    // the kind labels carry the FAR-1249 brand-mono styling; the raw label
    // text stays uppercase in the DOM (lowercasing is CSS-only)
    const kindLabels = wrapper.findAll('.font-brand-mono')
    expect(kindLabels).toHaveLength(3)
    for (const label of kindLabels) {
      expect(label.classes()).toContain('lowercase')
      expect(label.classes()).toContain('tracking-wide')
    }
    wrapper.unmount()
  })

  it('renders the dispatch node-kind template and keeps its own canvas type (FAR-1141)', async () => {
    // A dispatch node inside a composite must render its own DISPATCH badge and
    // resolveNodeType must not collapse it into the generic `agent` node.
    getMock.mockImplementation((url: string) => {
      if (url === '/api/v1/composite-templates/{template_id}') {
        return Promise.resolve({ data: templatePayload(), error: undefined })
      }
      if (url === '/api/v1/composite-templates/{template_id}/editor') {
        return Promise.resolve({
          data: {
            nodes: [{ id: 'd1', node_type: 'dispatch', label: 'Fire job', position: { x: 0, y: 0 } }],
            edges: [],
          },
          error: undefined,
        })
      }
      return Promise.resolve({ data: null, error: undefined })
    })
    const wrapper = mountView()
    await flush()

    expect(wrapper.text()).toContain('DISPATCH')
    expect(wrapper.text()).toContain('Fire job')
    const vm: unknown = wrapper.vm
    if (!isCompositeEditorSetup(vm)) {
      throw new Error('CompositeEditorView setup bindings are not exposed on the instance')
    }
    expect(vm.flowNodes).toEqual([
      { id: 'd1', type: 'dispatch', position: { x: 0, y: 0 }, data: { label: 'Fire job' } },
    ])
    wrapper.unmount()
  })

  it('still renders the (empty) editor when both API calls fail — the GETs are catch-guarded to data:null', async () => {
    getMock.mockRejectedValue(new Error('network down'))
    const wrapper = mountView()
    await flush()

    // previously this same failure landed on the "data is undefined" error
    // page; the fetcher now always resolves with a data payload
    expect(wrapper.find('.vue-flow-stub').exists()).toBe(true)
    expect(wrapper.text()).not.toContain('data is undefined')
    expect((wrapper.vm as unknown as { compositeName: string }).compositeName).toBe('')
    wrapper.unmount()
  })

  it('renders the page-level ErrorAlert and its retry reloads the editor when the fetcher itself throws', async () => {
    // The fetcher catch-guards each GET, so the pageError branch only surfaces
    // when the call itself throws synchronously (before the `.catch` attaches).
    // That exercises the v-else-if="pageError" arm plus the ErrorAlert retry
    // wiring; retry clears the override and refetches into the canvas.
    getMock.mockImplementation(() => {
      throw new Error('client exploded')
    })
    const wrapper = mountView()
    await flush()

    expect(wrapper.text()).toContain('client exploded')
    expect(wrapper.find('.vue-flow-stub').exists()).toBe(false)

    const retryBtn = wrapper.findAll('button').find((b) => b.text().includes('Retry'))!
    expect(retryBtn).toBeTruthy()

    getMock.mockImplementation((url: string) => {
      if (url === '/api/v1/composite-templates/{template_id}') {
        return Promise.resolve({ data: templatePayload(), error: undefined })
      }
      if (url === '/api/v1/composite-templates/{template_id}/editor') {
        return Promise.resolve({ data: editorPayload(), error: undefined })
      }
      return Promise.resolve({ data: null, error: undefined })
    })
    await retryBtn.trigger('click')
    await flush()

    expect(wrapper.find('.vue-flow-stub').exists()).toBe(true)
    expect(wrapper.text()).not.toContain('client exploded')
    wrapper.unmount()
  })

  it('canManage: operator/admin JWTs grant manage rights; other roles do not', async () => {
    const wrapper = mountView()
    await flush()
    expect((wrapper.vm as unknown as { canManage: boolean }).canManage).toBe(true)
    wrapper.unmount()

    getAccessTokenMock.mockReturnValue(fakeJwt('viewer'))
    const viewer = mountView()
    await flush()
    expect((viewer.vm as unknown as { canManage: boolean }).canManage).toBe(false)
    viewer.unmount()
  })

  it('toolbar renders manage controls for managers and hides them for viewers; the ports panel toggles', async () => {
    // These branches were unreachable in production until the fetcher fix
    // (every load landed on the error page) — now covered.
    const wrapper = mountView()
    await flush()

    expect(wrapper.text()).toContain('My Composite')
    expect(wrapper.text()).toContain('Save as composite')
    expect(wrapper.text()).toContain('Publish')
    // port panel defaults to open
    expect(wrapper.find('[data-testid="port-panel"]').exists()).toBe(true)

    // the Ports button toggles the panel closed and back open
    const portsBtn = wrapper.findAll('button').find((b) => b.text().includes('Ports'))!
    await portsBtn.trigger('click')
    await nextTick()
    expect(wrapper.find('[data-testid="port-panel"]').exists()).toBe(false)
    await portsBtn.trigger('click')
    await nextTick()
    expect(wrapper.find('[data-testid="port-panel"]').exists()).toBe(true)

    // Publish mounts the publish flow with the composite id
    const publishBtn = wrapper.findAll('button').find((b) => b.text().trim() === 'Publish')!
    await publishBtn.trigger('click')
    await nextTick()
    expect(wrapper.find('[data-testid="publish-flow"]').exists()).toBe(true)

    // viewer JWT: manage controls hidden, read-only canvas stays
    getAccessTokenMock.mockReturnValue(fakeJwt('viewer'))
    const viewer = mountView()
    await flush()
    expect(viewer.text()).not.toContain('Save as composite')
    expect(viewer.text()).not.toContain('Publish')
    expect(viewer.find('.vue-flow-stub').exists()).toBe(true)
    viewer.unmount()
    wrapper.unmount()
  })

  it('save-as dialog opens from the toolbar, accepts a name, and closes on cancel', async () => {
    const wrapper = mountView()
    await flush()
    expect(saveAsDialog()).toBeNull()

    const saveAsBtn = wrapper.findAll('button').find((b) => b.text().trim() === 'Save as composite')!
    await saveAsBtn.trigger('click')
    await nextTick()
    await flush()
    const nameInput = document.body.querySelector<HTMLInputElement>('#compositeeditorview-field-2')
    expect(nameInput).not.toBeNull()
    expect(saveAsDialog()!.querySelector('[data-testid="composite-save-as-cancel"]')).not.toBeNull()

    nameInput!.value = 'Draft Composite'
    nameInput!.dispatchEvent(new Event('input'))
    await nextTick()
    dialogButtonByTestId('composite-save-as-cancel').click()
    await nextTick()
    await flush()
    expect(saveAsDialog()).toBeNull()
    expect(postMock).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('save-as dialog is a modal dialog with accessible labelling', async () => {
    const wrapper = mountView(true)
    await flush()

    const saveAsBtn = wrapper.findAll('button').find((b) => b.text().trim() === 'Save as composite')!
    await saveAsBtn.trigger('click')
    await nextTick()
    await flush()
    await settle()

    // FormDialog wraps PrimeVue's Dialog, which owns the modal semantics:
    // role=dialog, aria-modal, focus trapping and Escape.
    const dialog = saveAsDialog()
    expect(dialog).not.toBeNull()
    expect(dialog!.getAttribute('role')).toBe('dialog')
    expect(dialog!.getAttribute('aria-modal')).toBe('true')
    expect(dialog!.getAttribute('aria-labelledby')).toBeTruthy()

    dialogButtonByTestId('composite-save-as-cancel').click()
    await nextTick()
    await flush()
    await settle()

    expect(saveAsDialog()).toBeNull()
    wrapper.unmount()
  })

  it('open/close save-as dialog helpers are safe no-ops while the dialog is not rendered', async () => {
    const wrapper = mountView()
    await flush()
    expect(saveAsDialog()).toBeNull()

    const vm = wrapper.vm as unknown as {
      openSaveAsDialog: () => void
      closeSaveAsDialog: () => void
    }
    expect(() => vm.openSaveAsDialog()).not.toThrow()
    await nextTick()
    await flush()
    expect(saveAsDialog()).not.toBeNull()
    expect(() => vm.closeSaveAsDialog()).not.toThrow()
    await nextTick()
    await flush()
    expect(saveAsDialog()).toBeNull()
    wrapper.unmount()
  })

  it('re-opening an already-open save-as dialog is a guarded no-op', async () => {
    const wrapper = mountView()
    await flush()

    await wrapper.findAll('button').find((b) => b.text().trim() === 'Save as composite')!.trigger('click')
    await nextTick()
    await flush()
    expect(saveAsDialog()).not.toBeNull()

    const vm = wrapper.vm as unknown as { openSaveAsDialog: () => void }
    expect(() => vm.openSaveAsDialog()).not.toThrow()
    await nextTick()
    expect(document.body.querySelectorAll('[role="dialog"]')).toHaveLength(1)
    wrapper.unmount()
  })

  it('closes the save-as dialog on a backdrop click', async () => {
    const wrapper = mountView(true)
    await flush()

    await wrapper.findAll('button').find((b) => b.text().trim() === 'Save as composite')!.trigger('click')
    await nextTick()
    await flush()
    expect(saveAsDialog()).not.toBeNull()

    // PrimeVue dismisses on a mask mousedown+mouseup whose target is the mask.
    const mask = document.body.querySelector<HTMLElement>('.p-dialog-mask')
    expect(mask).not.toBeNull()
    mask!.dispatchEvent(new MouseEvent('mousedown', { bubbles: true }))
    mask!.dispatchEvent(new MouseEvent('mouseup', { bubbles: true }))
    await nextTick()
    await flush()

    expect(saveAsDialog()).toBeNull()
    wrapper.unmount()
  })

  it('returns focus to the Save as composite trigger after the dialog closes', async () => {
    const wrapper = mountView(true)
    await flush()

    const trigger = wrapper.findAll('button').find((b) => b.text().trim() === 'Save as composite')!
    ;(trigger.element as HTMLElement).focus()
    await trigger.trigger('click')
    await nextTick()
    await flush()
    await settle()

    dialogButtonByTestId('composite-save-as-cancel').click()
    await nextTick()
    await nextTick()
    await flush()
    await settle()

    expect(document.activeElement).toBe(trigger.element)
    wrapper.unmount()
  })

  it('unmounts safely while the save-as dialog is open and remounts cleanly', async () => {
    const wrapper = mountView(true)
    await flush()

    await wrapper.findAll('button').find((b) => b.text().trim() === 'Save as composite')!.trigger('click')
    await nextTick()
    await flush()
    expect(saveAsDialog()).not.toBeNull()
    expect(() => wrapper.unmount()).not.toThrow()
    await nextTick()
    expect(saveAsDialog()).toBeNull()

    // A fresh instance must still open its dialog — an unmount that left modal
    // state or a close handler behind would break this mount.
    const remounted = mountView(true)
    await flush()
    await remounted.findAll('button').find((b) => b.text().trim() === 'Save as composite')!.trigger('click')
    await nextTick()
    await flush()
    expect(saveAsDialog()).not.toBeNull()
    remounted.unmount()
  })

  it('save-as dialog renders a POST failure inline (role=alert) and stays open', async () => {
    // The saveAsError row only mounts when the dialog is open AND a save has
    // failed; handleSaveAs keeps the dialog open on error so the user can fix
    // the name.
    const wrapper = mountView()
    await flush()

    const saveAsBtn = wrapper.findAll('button').find((b) => b.text().trim() === 'Save as composite')!
    await saveAsBtn.trigger('click')
    await nextTick()
    await flush()
    const nameInput = document.body.querySelector<HTMLInputElement>('#compositeeditorview-field-2')!
    nameInput.value = 'Duplicate'
    nameInput.dispatchEvent(new Event('input'))
    await nextTick()

    postMock.mockRejectedValue(new Error('name already taken'))
    document.body.querySelector<HTMLButtonElement>('[data-testid="composite-save-as-submit"]')!.click()
    await flush()

    const alert = saveAsDialog()!.querySelector('[role="alert"]')
    expect(alert).not.toBeNull()
    expect(alert!.textContent).toContain('name already taken')
    // FAR-1669: the saveAsError box is the shared ErrorAlert (role="alert"
    // falls through to its root) carrying the message — a bespoke destructive
    // <div> (pre-conversion markup) would fail findComponent, so this proves
    // the conversion. In this test the page-level ErrorAlert is not rendered
    // (pageError is null), so the only match is the dialog's.
    const errorAlert = wrapper.findComponent({ name: 'ErrorAlert' })
    expect(errorAlert.exists()).toBe(true)
    expect(String(errorAlert.props('message'))).toContain('name already taken')
    // Retry = click Save again; no separate loader, so no in-place retry.
    expect(errorAlert.props('retryable')).toBe(false)
    expect(wrapper.find('[data-testid="error-alert-retry"]').exists()).toBe(false)
    expect(document.body.querySelector('#compositeeditorview-field-2')).not.toBeNull()
    expect(routerPush).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('flowNodeIds maps the converted nodes (used by the port panel node-ids prop)', async () => {
    const wrapper = mountView()
    await flush()
    expect((wrapper.vm as unknown as { flowNodeIds: string[] }).flowNodeIds).toEqual(['n1', 'n2'])
    wrapper.unmount()
  })

  it('handleSaveAs POSTs the composite payload (graph + mapped ports with target_injection) and navigates to the library', async () => {
    const wrapper = mountView()
    await flush()
    const vm = wrapper.vm as unknown as {
      saveAsName: string
      saveAsDescription: string
      saveAsError: string | null
      handleSaveAs: () => Promise<void>
    }

    vm.saveAsName = 'Cloned Composite'
    vm.saveAsDescription = 'a copy'
    await vm.handleSaveAs()
    await flush()

    expect(postMock).toHaveBeenCalledTimes(1)
    const [url, options] = postMock.mock.calls[0]
    expect(url).toBe('/api/v1/composite-templates')
    expect(options.body).toMatchObject({
      name: 'Cloned Composite',
      description: 'a copy',
      version: '1.0.0',
      workspace_id: 'ws-default',
      sub_pipeline_graph_json: { nodes: editorPayload().nodes, edges: editorPayload().edges },
    })
    expect(options.body.parameter_ports_json).toHaveLength(1)
    expect(options.body.parameter_ports_json[0]).toMatchObject({
      id: 'port-1',
      name: 'topic',
      type: 'string',
      required: true,
      // FAR-629 fix (save-as data loss): the stored default used to be
      // dropped — the load mapping renamed it to `default`, which
      // handleSaveAs never read, so every saved copy lost the port default.
      // The port object now keeps the canonical `default_value` field and
      // the value survives the load → save round-trip.
      default_value: 'news',
      multiline: false,
      options: null,
      target_injection: { mode: 'prompt_replace', injection_point: 'prompt_template' },
    })
    expect(vm.saveAsError).toBe(null)
    expect(routerPush).toHaveBeenCalledWith({ name: 'library' })
    wrapper.unmount()
  })

  it('handleSaveAs without a name is a no-op and a POST failure records the formatted error', async () => {
    const wrapper = mountView()
    await flush()
    const vm = wrapper.vm as unknown as {
      saveAsName: string
      saveAsError: string | null
      handleSaveAs: () => Promise<void>
    }

    vm.saveAsName = ''
    await vm.handleSaveAs()
    expect(postMock).not.toHaveBeenCalled()

    postMock.mockRejectedValue(new Error('name already taken'))
    vm.saveAsName = 'Dup'
    await vm.handleSaveAs()
    await flush()
    expect(vm.saveAsError).toContain('name already taken')
    expect(routerPush).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('handleSaveAs surfaces a resolved error envelope and does not navigate', async () => {
    const wrapper = mountView()
    await flush()
    const vm = wrapper.vm as unknown as {
      saveAsName: string
      saveAsError: string | null
      handleSaveAs: () => Promise<void>
    }

    postMock.mockResolvedValueOnce({
      data: undefined,
      error: { detail: 'duplicate composite name' },
      response: { status: 409 },
    })
    vm.saveAsName = 'Duplicate'
    await vm.handleSaveAs()
    await flush()
    expect(vm.saveAsError).toContain('duplicate composite name')
    expect(routerPush).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('handleSaveAs reports a workspace-resolution failure and does not POST', async () => {
    const wrapper = mountView()
    await flush()
    const vm = wrapper.vm as unknown as {
      saveAsName: string
      saveAsError: string | null
      handleSaveAs: () => Promise<void>
    }
    getMock.mockImplementation((url: string) => {
      if (url === '/api/v1/workspaces') return Promise.resolve({ data: undefined, error: { detail: 'down' } })
      return Promise.resolve({ data: null, error: undefined })
    })
    vm.saveAsName = 'No Workspace'
    await vm.handleSaveAs()
    await flush()
    expect(postMock).not.toHaveBeenCalled()
    expect(vm.saveAsError).toContain('Could not load workspaces to resolve the default workspace')
    expect(routerPush).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('onPortsUpdate stores the panel-emitted ports and onPublished closes the flow and navigates', async () => {
    const wrapper = mountView()
    await flush()
    const vm = wrapper.vm as unknown as {
      ports: Array<Record<string, unknown>>
      onPortsUpdate: (p: Array<Record<string, unknown>>) => void
      onPublished: () => void
    }

    const updated = [{ id: 'port-x', name: 'x', label: 'X', type: 'string', required: false }]
    vm.onPortsUpdate(updated)
    await nextTick()
    expect(vm.ports).toEqual(updated)

    vm.onPublished()
    await nextTick()
    expect(routerPush).toHaveBeenCalledWith({ name: 'library' })
    wrapper.unmount()
  })
})

describe('CompositeEditorView — defensive payload edges', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.clearAllMocks()
    routeState.params = { id: 'tpl-1' }
    routeState.query = {}
    routerPush.mockClear()
    getAccessTokenMock.mockReturnValue(fakeJwt('admin'))
    postMock.mockResolvedValue({ data: { id: 'new-tpl' }, error: undefined })
    putMock.mockResolvedValue({ data: undefined, error: undefined })
    useApiFns.get.mockResolvedValue({ items: [] })
    useApiFns.post.mockResolvedValue({})
    useApiFns.put.mockResolvedValue({})
    useApiFns.delete.mockResolvedValue({})
  })

  it('starts with empty ports and no name when the template payload is absent', async () => {
    // The template GET resolves with no data (an empty/failed envelope still
    // resolves rather than rejecting). The editor must not crash: it falls back
    // to an empty port list and blank name, and still renders the canvas from
    // the editor payload.
    getMock.mockImplementation((url: string) => {
      if (url === '/api/v1/composite-templates/{template_id}') {
        return Promise.resolve({ data: null, error: undefined })
      }
      if (url === '/api/v1/composite-templates/{template_id}/editor') {
        return Promise.resolve({ data: editorPayload(), error: undefined })
      }
      return Promise.resolve({ data: null, error: undefined })
    })
    const wrapper = mountView()
    await flush()
    const vm = wrapper.vm as unknown as { ports: unknown[]; compositeName: string; flowNodes: unknown[] }
    expect(vm.ports).toEqual([])
    expect(vm.compositeName).toBe('')
    expect(wrapper.find('.vue-flow-stub').exists()).toBe(true)
    expect(vm.flowNodes).toHaveLength(2)
    wrapper.unmount()
  })

  it('renders the page-level ErrorAlert when the template GET resolves an error envelope', async () => {
    getMock.mockImplementation((url: string) => {
      if (url === '/api/v1/composite-templates/{template_id}') {
        return Promise.resolve({ data: undefined, error: { detail: 'template missing' }, response: { status: 404 } })
      }
      if (url === '/api/v1/composite-templates/{template_id}/editor') {
        return Promise.resolve({ data: editorPayload(), error: undefined })
      }
      return Promise.resolve({ data: null, error: undefined })
    })
    const wrapper = mountView()
    await flush()
    expect(wrapper.text()).toContain('template missing')
    expect(wrapper.find('.vue-flow-stub').exists()).toBe(false)
    wrapper.unmount()
  })

  it('renders the page-level ErrorAlert when the editor GET resolves an error envelope', async () => {
    getMock.mockImplementation((url: string) => {
      if (url === '/api/v1/composite-templates/{template_id}') {
        return Promise.resolve({ data: templatePayload(), error: undefined })
      }
      if (url === '/api/v1/composite-templates/{template_id}/editor') {
        return Promise.resolve({ data: undefined, error: { detail: 'editor rejected' }, response: { status: 500 } })
      }
      return Promise.resolve({ data: null, error: undefined })
    })
    const wrapper = mountView()
    await flush()
    expect(wrapper.text()).toContain('editor rejected')
    expect(wrapper.find('.vue-flow-stub').exists()).toBe(false)
    wrapper.unmount()
  })
})


const RUNNER_PROFILES = [
  { id: 'prof-docker', name: 'Staging Docker', provider_type: 'runner_docker' },
  { id: 'prof-e2b', name: 'Cloud Sandbox', provider_type: 'e2b' },
]

function runnerLeafPayload() {
  return {
    nodes: [
      {
        id: 'leaf-1',
        node_type: 'sandbox_agent',
        label: 'Leaf Sandbox',
        position: { x: 20, y: 20 },
        template_id: 'opencode',
        agent_commands: ['echo hi'],
      },
      {
        id: 'comp-1',
        node_type: 'composite',
        label: 'Nested Composite',
        position: { x: 120, y: 20 },
        composite_ref: '00000000-0000-0000-0000-000000000002',
      },
    ],
    edges: [],
  }
}

describe('CompositeEditorView — template sub-node runner binding', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.clearAllMocks()
    routeState.params = { id: 'tpl-1' }
    routeState.query = {}
    getAccessTokenMock.mockReturnValue(fakeJwt('admin'))
    usePlanStore().features = {
      environment_profiles: true,
      node_environment_profile_binding: true,
    }
    useApiFns.get.mockImplementation((url: string) =>
      Promise.resolve(url.includes('/environment-profiles') ? { items: RUNNER_PROFILES } : { items: [] }),
    )
    useApiFns.post.mockResolvedValue({})
    useApiFns.put.mockResolvedValue({})
    useApiFns.delete.mockResolvedValue({})
    getMock.mockImplementation((url: string) => {
      if (url === '/api/v1/composite-templates/{template_id}') {
        return Promise.resolve({ data: templatePayload(), error: undefined })
      }
      if (url === '/api/v1/composite-templates/{template_id}/editor') {
        return Promise.resolve({ data: runnerLeafPayload(), error: undefined })
      }
      if (url === '/api/v1/workspaces') {
        return Promise.resolve({
          data: {
            items: [{ id: 'ws-default', organisation_id: 'org-1', name: 'Default', description: 'Default workspace', owner_team_id: null, visibility: 'org', created_by: null, created_at: '2026-01-01T00:00:00Z', updated_at: '2026-01-01T00:00:00Z' }],
            total: 1,
            page: 1,
            page_size: 100,
          },
          error: undefined,
        })
      }
      return Promise.resolve({ data: null, error: undefined })
    })
    postMock.mockResolvedValue({ data: { id: 'new-tpl' }, error: undefined })
    putMock.mockImplementation((url: string, init?: { body?: { nodes?: Array<Record<string, unknown>>; edges?: unknown[] } }) => {
      if (url !== '/api/v1/composite-templates/{template_id}/editor') {
        return Promise.resolve({ data: undefined, error: undefined })
      }
      return Promise.resolve({
        data: {
          nodes: JSON.parse(JSON.stringify(init?.body?.nodes ?? [])) as Array<Record<string, unknown>>,
          edges: JSON.parse(JSON.stringify(init?.body?.edges ?? [])) as unknown[],
        },
        error: undefined,
      })
    })
  })

  it('hides the runner selector when node_environment_profile_binding is disabled even with environment_profiles on', async () => {
    usePlanStore().features = { environment_profiles: true }
    const wrapper = mountView()
    await flush()
    await flush()
    const vm = wrapper.vm as unknown as { onNodeClick: (event: { node: { id: string } }) => void }
    vm.onNodeClick({ node: { id: 'leaf-1' } })
    await nextTick()
    await flush()

    expect(wrapper.find('[data-testid="pipeline-editor-node-runner-section"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('shows the enclosing composite scope on a template sub-node and saves overrides through the editor PUT', async () => {
    routeState.query = { composite_node_id: 'pipeline-composite-1', composite_profile_id: 'prof-docker' }
    const wrapper = mountView()
    await flush()
    await flush()

    const vm = wrapper.vm as unknown as { onNodeClick: (event: { node: { id: string } }) => void }
    vm.onNodeClick({ node: { id: 'leaf-1' } })
    await nextTick()
    await flush()

    expect(wrapper.find('[data-testid="composite-editor-node-panel"]').exists()).toBe(true)
    const select = wrapper
      .findAllComponents({ name: 'Select' })
      .find((component) => component.props('inputId') === 'pipeline-node-runner')
    expect(select, 'expected the template sub-node runner AppSelect').toBeDefined()
    expect(select!.props('disabled')).toBe(false)
    expect((select!.props('options') as Array<{ label: string }>)[0].label).toBe('Inherit composite scope')
    expect(wrapper.find('[data-testid="pipeline-editor-node-runner-effective"]').text()).toBe(
      'Staging Docker — Bundled Runner (Docker)',
    )
    expect(wrapper.find('[data-testid="pipeline-editor-node-runner-source"]').text()).toBe('Composite scope')

    select!.vm.$emit('update:modelValue', 'prof-e2b')
    await flush()

    expect(putMock).toHaveBeenCalledTimes(1)
    const [putUrl, putInit] = putMock.mock.calls[0]
    expect(putUrl).toBe('/api/v1/composite-templates/{template_id}/editor')
    expect((putInit as { params?: { path?: { template_id?: string } } }).params?.path?.template_id).toBe('tpl-1')
    const savedNode = (putInit as { body?: { nodes?: Array<Record<string, unknown>> } }).body?.nodes?.find(
      (node) => node.id === 'leaf-1',
    )
    expect(savedNode?.environment_profile_id).toBe('prof-e2b')
    expect(wrapper.find('[data-testid="pipeline-editor-node-runner-effective"]').text()).toBe(
      'Cloud Sandbox — External Runner (E2B)',
    )
    expect(wrapper.find('[data-testid="pipeline-editor-node-runner-source"]').text()).toBe('Node override')
    expect(wrapper.find('[data-testid="composite-editor-runner-status"]').text()).toContain('Cloud Sandbox')

    select!.vm.$emit('update:modelValue', '')
    await flush()
    expect(putMock).toHaveBeenCalledTimes(2)
    const [secondUrl, secondInit] = putMock.mock.calls[1]
    expect(secondUrl).toBe('/api/v1/composite-templates/{template_id}/editor')
    const clearedNode = (secondInit as { body?: { nodes?: Array<Record<string, unknown>> } }).body?.nodes?.find(
      (node) => node.id === 'leaf-1',
    )
    expect(clearedNode).toHaveProperty('environment_profile_id', null)
    expect(wrapper.find('[data-testid="pipeline-editor-node-runner-effective"]').text()).toBe(
      'Staging Docker — Bundled Runner (Docker)',
    )
    expect(wrapper.find('[data-testid="pipeline-editor-node-runner-source"]').text()).toBe('Composite scope')
    expect(wrapper.find('[data-testid="composite-editor-runner-status"]').text()).toBe('Runner cleared')
    wrapper.unmount()
  })

  it('lets a nested composite sub-node inherit the enclosing composite scope', async () => {
    routeState.query = { composite_node_id: 'pipeline-composite-1', composite_profile_id: 'prof-docker' }
    const wrapper = mountView()
    await flush()
    await flush()

    const vm = wrapper.vm as unknown as { onNodeClick: (event: { node: { id: string } }) => void }
    vm.onNodeClick({ node: { id: 'comp-1' } })
    await nextTick()
    await flush()

    const select = wrapper
      .findAllComponents({ name: 'Select' })
      .find((component) => component.props('inputId') === 'pipeline-node-runner')
    expect(select, 'expected the composite scope selector').toBeDefined()
    expect((select!.props('options') as Array<{ label: string }>)[0].label).toBe('Inherit composite scope')
    expect(wrapper.find('[data-testid="pipeline-editor-node-runner-effective"]').text()).toBe(
      'Staging Docker — Bundled Runner (Docker)',
    )
    expect(wrapper.find('[data-testid="pipeline-editor-node-runner-source"]').text()).toBe('Composite scope')
    wrapper.unmount()
  })

  it('inherits the live pipeline default passed from the pipeline editor', async () => {
    routeState.query = { composite_node_id: 'pipeline-composite-1', pipeline_default_profile_id: 'prof-e2b' }
    const wrapper = mountView()
    await flush()
    await flush()

    const vm = wrapper.vm as unknown as { onNodeClick: (event: { node: { id: string } }) => void }
    vm.onNodeClick({ node: { id: 'leaf-1' } })
    await nextTick()
    await flush()

    const select = wrapper
      .findAllComponents({ name: 'Select' })
      .find((component) => component.props('inputId') === 'pipeline-node-runner')
    expect(select, 'expected the template sub-node runner AppSelect').toBeDefined()
    expect((select!.props('options') as Array<{ label: string }>)[0].label).toBe('Inherit pipeline default')
    expect(wrapper.find('[data-testid="pipeline-editor-node-runner-effective"]').text()).toBe(
      'Cloud Sandbox — External Runner (E2B)',
    )
    expect(wrapper.find('[data-testid="pipeline-editor-node-runner-source"]').text()).toBe('Pipeline default')
    wrapper.unmount()
  })

  it('disables the selector for a viewer and does not write the template', async () => {
    getAccessTokenMock.mockReturnValue(fakeJwt('viewer'))
    routeState.query = { composite_node_id: 'pipeline-composite-1', composite_profile_id: 'prof-docker' }
    const wrapper = mountView()
    await flush()
    await flush()

    const vm = wrapper.vm as unknown as {
      onNodeClick: (event: { node: { id: string } }) => void
      updateSelectedNodeEnvironmentProfile: (value: string | null) => Promise<void>
    }
    vm.onNodeClick({ node: { id: 'leaf-1' } })
    await nextTick()
    await flush()

    const select = wrapper
      .findAllComponents({ name: 'Select' })
      .find((component) => component.props('inputId') === 'pipeline-node-runner')
    expect(select).toBeDefined()
    expect(select!.props('disabled')).toBe(true)
    select!.vm.$emit('update:modelValue', 'prof-e2b')
    await flush()
    expect(putMock).not.toHaveBeenCalled()
    await vm.updateSelectedNodeEnvironmentProfile('prof-e2b')
    await flush()
    expect(putMock).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('reverts the binding and surfaces a runner validation refusal from the editor PUT', async () => {
    routeState.query = { composite_node_id: 'pipeline-composite-1', composite_profile_id: 'prof-docker' }
    putMock.mockResolvedValueOnce({
      data: undefined,
      error: {
        detail:
          "node_environment_profile_invalid: node 'leaf-1' environment_profile_id 'prof-e2b' does not resolve to an environment profile in this organisation",
      },
    })
    const wrapper = mountView()
    await flush()
    await flush()

    const vm = wrapper.vm as unknown as { onNodeClick: (event: { node: { id: string } }) => void }
    vm.onNodeClick({ node: { id: 'leaf-1' } })
    await nextTick()
    await flush()

    const select = wrapper
      .findAllComponents({ name: 'Select' })
      .find((component) => component.props('inputId') === 'pipeline-node-runner')
    expect(select).toBeDefined()
    select!.vm.$emit('update:modelValue', 'prof-e2b')
    await flush()

    expect(wrapper.find('[data-testid="composite-editor-runner-error"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="pipeline-editor-node-runner-error"]').text()).toContain(
      "node_environment_profile_invalid: node 'leaf-1'",
    )
    expect(wrapper.find('[data-testid="pipeline-editor-node-runner-effective"]').text()).toBe(
      'Staging Docker — Bundled Runner (Docker)',
    )
    expect(wrapper.find('[data-testid="pipeline-editor-node-runner-source"]').text()).toBe('Composite scope')
    wrapper.unmount()
  })

  it('shows the aside error fallback when the runner PUT error names another template sub-node', async () => {
    routeState.query = { composite_node_id: 'pipeline-composite-1', composite_profile_id: 'prof-docker' }
    putMock.mockResolvedValueOnce({
      data: undefined,
      error: {
        detail:
          "node_environment_profile_invalid: node 'comp-1' environment_profile_id 'prof-e2b' does not resolve to an environment profile in this organisation",
      },
    })
    const wrapper = mountView()
    await flush()
    await flush()

    const vm = wrapper.vm as unknown as { onNodeClick: (event: { node: { id: string } }) => void }
    vm.onNodeClick({ node: { id: 'leaf-1' } })
    await nextTick()
    await flush()

    const select = wrapper
      .findAllComponents({ name: 'Select' })
      .find((component) => component.props('inputId') === 'pipeline-node-runner')
    expect(select).toBeDefined()
    select!.vm.$emit('update:modelValue', 'prof-e2b')
    await flush()

    expect(wrapper.find('[data-testid="pipeline-editor-node-runner-error"]').exists()).toBe(false)
    const fallbackError = wrapper.find('[data-testid="composite-editor-runner-error"]')
    expect(fallbackError.exists()).toBe(true)
    expect(fallbackError.text()).toContain("node 'comp-1'")
    expect(wrapper.find('[data-testid="pipeline-editor-node-runner-effective"]').text()).toBe(
      'Staging Docker — Bundled Runner (Docker)',
    )
    expect(wrapper.find('[data-testid="pipeline-editor-node-runner-source"]').text()).toBe('Composite scope')
    wrapper.unmount()
  })

  it('surfaces a profile load failure in the runner section and recovers on retry', async () => {
    let failProfiles = true
    useApiFns.get.mockImplementation((url: string) => {
      if (!url.includes('/environment-profiles')) return Promise.resolve({ items: [] })
      if (failProfiles) return Promise.reject(new Error('profiles endpoint down'))
      return Promise.resolve({ items: RUNNER_PROFILES })
    })
    routeState.query = { composite_node_id: 'pipeline-composite-1', composite_profile_id: 'prof-docker' }
    const wrapper = mountView()
    await flush()
    await flush()

    const vm = wrapper.vm as unknown as { onNodeClick: (event: { node: { id: string } }) => void }
    vm.onNodeClick({ node: { id: 'leaf-1' } })
    await nextTick()
    await flush()

    const error = wrapper.find('[data-testid="pipeline-editor-node-runner-error"]')
    expect(error.exists()).toBe(true)
    expect(error.text()).toContain('Failed to load environment profiles')
    expect(error.text()).toContain('profiles endpoint down')
    const retry = wrapper.find('[data-testid="pipeline-editor-node-runner-profiles-retry"]')
    expect(retry.exists()).toBe(true)

    failProfiles = false
    await retry.trigger('click')
    await flush()

    expect(wrapper.find('[data-testid="pipeline-editor-node-runner-error"]').exists()).toBe(false)
    const select = wrapper
      .findAllComponents({ name: 'Select' })
      .find((component) => component.props('inputId') === 'pipeline-node-runner')
    expect(select).toBeDefined()
    expect((select!.props('options') as Array<{ label: string }>).map((option) => option.label)).toContain(
      'Staging Docker — Bundled Runner (Docker)',
    )
    expect(wrapper.find('[data-testid="pipeline-editor-node-runner-effective"]').text()).toBe(
      'Staging Docker — Bundled Runner (Docker)',
    )
    wrapper.unmount()
  })

  it('falls back on non-string node metadata and clears selection through pane clicks and missing node ids', async () => {
    routeState.query = { composite_profile_id: 'prof-docker' }
    const wrapper = mountView()
    await flush()
    await flush()
    const vm = wrapper.vm as unknown as {
      rawNodes: Array<Record<string, unknown>>
      selectedNodeData: Record<string, unknown> | null
      selectedNodeId: string
      selectedNodeType: string
      enclosingCompositeScopes: Array<Record<string, unknown>>
      onNodeClick: (event?: { node?: { id?: string } | null }) => void
      onPaneClick: () => void
    }

    expect(vm.selectedNodeId).toBe('')
    expect(vm.selectedNodeType).toBe('')
    expect(vm.enclosingCompositeScopes).toEqual([{ nodeId: null, environmentProfileId: 'prof-docker' }])

    vm.selectedNodeData = { id: 123, node_type: 456 }
    await nextTick()
    expect(vm.selectedNodeId).toBe('')
    expect(vm.selectedNodeType).toBe('')

    vm.onNodeClick()
    await nextTick()
    expect(vm.selectedNodeData).toBeNull()

    vm.onNodeClick({ node: { id: 'not-a-node' } })
    await nextTick()
    expect(vm.selectedNodeData).toBeNull()

    vm.selectedNodeData = { id: 'n1' }
    vm.onPaneClick()
    await nextTick()
    expect(vm.selectedNodeData).toBeNull()
    wrapper.unmount()
  })

  it('shows inline runner errors for a composite sub-node and treats it as an inherited scope', async () => {
    routeState.query = { composite_node_id: 'pipeline-composite-1', composite_profile_id: 'prof-docker' }
    const wrapper = mountView()
    await flush()
    await flush()
    const vm = wrapper.vm as unknown as {
      runnerErrorShownInline: boolean
      onNodeClick: (event: { node: { id: string } }) => void
      updateSelectedNodeEnvironmentProfile: (value: string | null) => Promise<void>
    }
    vm.onNodeClick({ node: { id: 'comp-1' } })
    await nextTick()
    await flush()
    expect(vm.runnerErrorShownInline).toBe(false)

    putMock.mockResolvedValueOnce({
      data: undefined,
      error: {
        detail:
          "node_environment_profile_invalid: node 'comp-1' environment_profile_id 'prof-e2b' does not resolve to an environment profile in this organisation",
      },
    })
    await vm.updateSelectedNodeEnvironmentProfile('prof-e2b')
    await flush()

    expect(wrapper.find('[data-testid="pipeline-editor-node-runner-error"]').text()).toContain("node 'comp-1'")
    expect(wrapper.find('[data-testid="composite-editor-runner-error"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('keeps runner save errors out of the inline alert for unsupported node types and disabled features', async () => {
    const wrapper = mountView()
    await flush()
    await flush()
    const vm = wrapper.vm as unknown as {
      rawNodes: Array<Record<string, unknown>>
      onNodeClick: (event: { node: { id: string } }) => void
      updateSelectedNodeEnvironmentProfile: (value: string | null) => Promise<void>
    }
    const leaf = vm.rawNodes.find((node) => node.id === 'leaf-1')!
    leaf.node_type = 'agent'
    vm.onNodeClick({ node: { id: 'leaf-1' } })
    await nextTick()
    await flush()

    putMock.mockResolvedValueOnce({
      data: undefined,
      error: { detail: "node_environment_profile_invalid: node 'leaf-1' environment_profile_id 'prof-e2b' does not resolve" },
    })
    await vm.updateSelectedNodeEnvironmentProfile('prof-e2b')
    await flush()
    expect(wrapper.find('[data-testid="composite-editor-runner-error"]').exists()).toBe(true)
    wrapper.unmount()

    usePlanStore().features = {}
    const secondWrapper = mountView()
    await flush()
    await flush()
    const secondVm = secondWrapper.vm as unknown as {
      onNodeClick: (event: { node: { id: string } }) => void
      updateSelectedNodeEnvironmentProfile: (value: string | null) => Promise<void>
    }
    secondVm.onNodeClick({ node: { id: 'leaf-1' } })
    await nextTick()
    await flush()
    putMock.mockResolvedValueOnce({
      data: undefined,
      error: { detail: "node_environment_profile_invalid: node 'leaf-1' environment_profile_id 'prof-e2b' does not resolve" },
    })
    await secondVm.updateSelectedNodeEnvironmentProfile('prof-e2b')
    await flush()
    expect(secondWrapper.find('[data-testid="composite-editor-runner-error"]').exists()).toBe(true)
    secondWrapper.unmount()
  })

  it('resolves a missing effective profile name and tolerates an unresolvable stored profile name', async () => {
    routeState.query = {}
    const wrapper = mountView()
    await flush()
    await flush()
    const vm = wrapper.vm as unknown as {
      rawNodes: Array<Record<string, unknown>>
      onNodeClick: (event: { node: { id: string } }) => void
      updateSelectedNodeEnvironmentProfile: (value: string | null) => Promise<void>
    }
    const leaf = vm.rawNodes.find((node) => node.id === 'leaf-1')!
    vm.onNodeClick({ node: { id: 'leaf-1' } })
    await nextTick()
    await flush()

    putMock.mockResolvedValueOnce({
      data: undefined,
      error: { detail: "node_environment_profile_invalid: node 'leaf-1' environment_profile_id 'prof-e2b' does not resolve" },
    })
    await vm.updateSelectedNodeEnvironmentProfile('prof-e2b')
    await flush()
    expect(wrapper.find('[data-testid="pipeline-editor-node-runner-error"]').exists()).toBe(true)

    leaf.environment_profile_id = 'prof-missing'
    putMock.mockResolvedValueOnce({
      data: undefined,
      error: { detail: "node_environment_profile_invalid: node 'leaf-1' environment_profile_id 'prof-missing' does not resolve" },
    })
    await vm.updateSelectedNodeEnvironmentProfile('prof-missing')
    await flush()
    expect(wrapper.find('[data-testid="pipeline-editor-node-runner-error"]').exists()).toBe(true)
    wrapper.unmount()
  })

  it('restores an existing binding after PUT errors or rejections and labels unknown or untiered profiles', async () => {
    routeState.query = { composite_profile_id: 'prof-docker' }
    const wrapper = mountView()
    await flush()
    await flush()
    const vm = wrapper.vm as unknown as {
      rawNodes: Array<Record<string, unknown>>
      onNodeClick: (event: { node: { id: string } }) => void
      updateSelectedNodeEnvironmentProfile: (value: string | null) => Promise<void>
    }
    const leaf = vm.rawNodes.find((node) => node.id === 'leaf-1')!
    leaf.environment_profile_id = 'prof-docker'
    vm.onNodeClick({ node: { id: 'leaf-1' } })
    await nextTick()
    await flush()

    putMock.mockResolvedValueOnce({
      data: undefined,
      error: {
        detail:
          "node_environment_profile_invalid: node 'leaf-1' environment_profile_id 'prof-e2b' does not resolve to an environment profile in this organisation",
      },
    })
    await vm.updateSelectedNodeEnvironmentProfile('prof-e2b')
    await flush()
    expect(leaf.environment_profile_id).toBe('prof-docker')
    expect(wrapper.find('[data-testid="pipeline-editor-node-runner-effective"]').text()).toBe(
      'Staging Docker — Bundled Runner (Docker)',
    )

    putMock.mockRejectedValueOnce(new Error('network down'))
    await vm.updateSelectedNodeEnvironmentProfile('prof-e2b')
    await flush()
    expect(leaf.environment_profile_id).toBe('prof-docker')
    expect(wrapper.find('[data-testid="composite-editor-runner-error"]').text()).toContain('network down')

    await vm.updateSelectedNodeEnvironmentProfile('prof-unknown')
    await flush()
    expect(wrapper.find('[data-testid="composite-editor-runner-status"]').text()).toContain('prof-unknown')
    wrapper.unmount()
  })

  it('labels a profile whose provider has no runner tier', async () => {
    useApiFns.get.mockImplementation((url: string) =>
      Promise.resolve(
        url.includes('/environment-profiles')
          ? { items: [...RUNNER_PROFILES, { id: 'prof-bare', name: 'Bare Profile', provider_type: 'mystery' }] }
          : { items: [] },
      ),
    )
    const wrapper = mountView()
    await flush()
    await flush()
    const vm = wrapper.vm as unknown as {
      onNodeClick: (event: { node: { id: string } }) => void
      updateSelectedNodeEnvironmentProfile: (value: string | null) => Promise<void>
    }
    vm.onNodeClick({ node: { id: 'leaf-1' } })
    await nextTick()
    await flush()

    await vm.updateSelectedNodeEnvironmentProfile('prof-bare')
    await flush()
    expect(wrapper.find('[data-testid="composite-editor-runner-status"]').text()).toContain('Bare Profile')
    wrapper.unmount()
  })

  it('guards updates without a selected node and handles empty or missing saved editor payloads', async () => {
    const wrapper = mountView()
    await flush()
    await flush()
    const vm = wrapper.vm as unknown as {
      rawNodes: Array<Record<string, unknown>>
      selectedNodeData: Record<string, unknown> | null
      onNodeClick: (event: { node: { id: string } }) => void
      updateSelectedNodeEnvironmentProfile: (value: string | null) => Promise<void>
    }

    await vm.updateSelectedNodeEnvironmentProfile('prof-e2b')
    expect(putMock).not.toHaveBeenCalled()

    vm.onNodeClick({ node: { id: 'leaf-1' } })
    await nextTick()
    await flush()
    putMock.mockResolvedValueOnce({ data: undefined, error: undefined })
    await vm.updateSelectedNodeEnvironmentProfile('prof-e2b')
    await flush()
    expect(putMock).toHaveBeenCalledTimes(1)
    expect(wrapper.find('[data-testid="composite-editor-runner-status"]').text()).toContain('Cloud Sandbox')

    putMock.mockResolvedValueOnce({ data: { nodes: [], edges: [] }, error: undefined })
    await vm.updateSelectedNodeEnvironmentProfile('prof-e2b')
    await flush()
    expect(vm.rawNodes).toEqual([])
    expect(vm.selectedNodeData).toBeNull()
    wrapper.unmount()
  })

  it('preserves unsaved VueFlow drag positions when saving a runner binding', async () => {
    routeState.query = { composite_node_id: 'pipeline-composite-1', composite_profile_id: 'prof-docker' }
    let resolvePut: ((response: unknown) => void) | undefined
    putMock.mockImplementationOnce(
      (_url: string, init?: { body?: { nodes?: Array<Record<string, unknown>>; edges?: unknown[] } }) => {
        const bodyNodes = JSON.parse(JSON.stringify(init?.body?.nodes ?? [])) as Array<Record<string, unknown>>
        const staleNodes = bodyNodes.map((node) =>
          node.id === 'leaf-1' ? { ...node, position: { x: 20, y: 20 } } : node,
        )
        const edges = JSON.parse(JSON.stringify(init?.body?.edges ?? [])) as unknown[]
        return new Promise((resolve) => {
          resolvePut = () =>
            resolve({
              data: { nodes: staleNodes, edges },
              error: undefined,
            })
        })
      },
    )
    const wrapper = mountView()
    await flush()
    await flush()
    const vm = wrapper.vm as unknown as {
      flowNodes: FlowNode[]
      rawNodes: Array<Record<string, unknown>>
      onNodeClick: (event: { node: { id: string } }) => void
    }
    const flowLeaf = vm.flowNodes.find((node) => node.id === 'leaf-1')!
    flowLeaf.position = { x: 350, y: 450 }
    vm.rawNodes.push({ id: 123 })
    await nextTick()
    vm.onNodeClick({ node: { id: 'leaf-1' } })
    await nextTick()
    await flush()

    const select = wrapper
      .findAllComponents({ name: 'Select' })
      .find((component) => component.props('inputId') === 'pipeline-node-runner')
    expect(select).toBeDefined()
    select!.vm.$emit('update:modelValue', 'prof-e2b')
    await nextTick()
    expect(resolvePut).toBeDefined()
    flowLeaf.position = { x: 600, y: 700 }
    const compIndex = vm.flowNodes.findIndex((node) => node.id === 'comp-1')
    vm.flowNodes.splice(compIndex, 1)
    resolvePut!({})
    await flush()

    const [, putInit] = putMock.mock.calls[0]
    const sentLeaf = (putInit as { body?: { nodes?: Array<Record<string, unknown>> } }).body?.nodes?.find(
      (node) => node.id === 'leaf-1',
    )
    expect(sentLeaf?.position).toEqual({ x: 350, y: 450 })
    expect(vm.flowNodes.find((node) => node.id === 'leaf-1')?.position).toEqual({ x: 600, y: 700 })
    expect(vm.rawNodes.find((node) => node.id === 'leaf-1')?.position).toEqual({ x: 600, y: 700 })
    wrapper.unmount()
  })

  it('exposes the mobile node panel as a labelled modal dialog with Escape and focus trapping', async () => {
    setMatchMedia(false)
    routeState.query = { composite_node_id: 'pipeline-composite-1', composite_profile_id: 'prof-docker' }
    const trigger = document.createElement('button')
    trigger.textContent = 'node trigger'
    document.body.appendChild(trigger)
    trigger.focus()
    try {
      const wrapper = mountView(true)
      await flush()
      await flush()
      const vm = wrapper.vm as unknown as {
        selectedNodeData: Record<string, unknown> | null
        onNodeClick: (event?: { node?: { id: string } | null }) => void
        onSheetKeydown: (event: KeyboardEvent) => void
      }
      vm.onNodeClick({ node: { id: 'leaf-1' } })
      await nextTick()
      await flush()

      const panel = wrapper.find('[data-testid="composite-editor-node-panel"]').element as HTMLElement
      expect(panel.getAttribute('role')).toBe('dialog')
      expect(panel.getAttribute('aria-modal')).toBe('true')
      expect(panel.getAttribute('tabindex')).toBe('-1')
      const title = panel.querySelector('h2') as HTMLElement
      expect(title.id).toBe('composite-editor-node-sheet-title')
      expect(panel.getAttribute('aria-labelledby')).toBe('composite-editor-node-sheet-title')
      expect(panel.contains(document.activeElement as Node)).toBe(true)
      expect(document.activeElement).not.toBe(panel)

      const activeControl = panel.querySelector<HTMLElement>(FOCUSABLE_SELECTOR)!
      activeControl.focus()
      vm.onNodeClick({ node: { id: 'comp-1' } })
      await nextTick()
      await flush()
      expect(panel.contains(document.activeElement as Node)).toBe(true)

      const focusable = Array.from(panel.querySelectorAll<HTMLElement>(FOCUSABLE_SELECTOR))
      const first = focusable[0]
      const last = focusable[focusable.length - 1]
      expect(first).toBeTruthy()
      expect(last).toBeTruthy()
      first.focus()
      panel.dispatchEvent(new KeyboardEvent('keydown', { key: 'Tab', shiftKey: true, bubbles: true, cancelable: true }))
      expect(document.activeElement).toBe(last)
      last.focus()
      panel.dispatchEvent(new KeyboardEvent('keydown', { key: 'Tab', bubbles: true, cancelable: true }))
      expect(document.activeElement).toBe(first)
      const otherKey = new KeyboardEvent('keydown', { key: 'a', bubbles: true, cancelable: true })
      panel.dispatchEvent(otherKey)
      expect(otherKey.defaultPrevented).toBe(false)

      const closeControl = panel.querySelector<HTMLElement>('[data-testid="composite-editor-node-close"]')!
      closeControl.addEventListener('keydown', (event) => event.stopPropagation())
      closeControl.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true }))
      await nextTick()
      await flush()
      expect(vm.selectedNodeData).toBeNull()
      expect(document.activeElement).toBe(trigger)
      const tabWhenClosed = new KeyboardEvent('keydown', { key: 'Tab', bubbles: true, cancelable: true })
      expect(() => vm.onSheetKeydown(tabWhenClosed)).not.toThrow()
      expect(tabWhenClosed.defaultPrevented).toBe(false)
      wrapper.unmount()
    } finally {
      window.matchMedia = originalMatchMedia
      document.body.removeChild(trigger)
    }
  })

  it('falls back to canvas and panel focus when no trigger or focusable control exists', async () => {
    setMatchMedia(false)
    routeState.query = { composite_node_id: 'pipeline-composite-1', composite_profile_id: 'prof-docker' }
    ;(document.activeElement as HTMLElement | null)?.blur()
    try {
      const wrapper = mountView(true)
      await flush()
      await flush()
      const vm = wrapper.vm as unknown as {
        selectedNodeData: Record<string, unknown> | null
        onNodeClick: (event?: { node?: { id: string } | null }) => void
      }
      vm.onNodeClick({ node: { id: 'leaf-1' } })
      await nextTick()
      await flush()
      const panel = wrapper.find('[data-testid="composite-editor-node-panel"]').element as HTMLElement
      const focusables = panel.querySelectorAll<HTMLElement>(
        'a[href], button, input, select, textarea, [tabindex]',
      )
      focusables.forEach((element) => {
        element.setAttribute('disabled', 'disabled')
        if (element.hasAttribute('href')) element.removeAttribute('href')
        if (element.hasAttribute('tabindex')) element.setAttribute('tabindex', '-1')
      })
      ;(document.activeElement as HTMLElement | null)?.blur()
      expect(document.activeElement).toBe(document.body)

      vm.onNodeClick({ node: { id: 'comp-1' } })
      await nextTick()
      await flush()
      expect(document.activeElement).toBe(panel)

      vm.onNodeClick()
      await nextTick()
      await flush()
      expect(document.activeElement).toBe(wrapper.find('.relative.flex-1').element)
      wrapper.unmount()
    } finally {
      window.matchMedia = originalMatchMedia
    }
  })

  it('localizes every node type label and falls back to a generic label', async () => {
    const wrapper = mountView()
    await flush()
    await flush()
    const vm = wrapper.vm as unknown as { nodeTypeLabel: (nodeType: string) => string }
    expect(vm.nodeTypeLabel('manual')).toBe('Manual')
    expect(vm.nodeTypeLabel('sandbox_agent')).toBe('Runner')
    expect(vm.nodeTypeLabel('composite')).toBe('Composite')
    expect(vm.nodeTypeLabel('router')).toBe('Router')
    expect(vm.nodeTypeLabel('hitl')).toBe('Human-in-the-loop')
    expect(vm.nodeTypeLabel('dispatch')).toBe('Dispatch')
    expect(vm.nodeTypeLabel('connector')).toBe('Connector')
    expect(vm.nodeTypeLabel('agent')).toBe('Inline Prompt')
    expect(vm.nodeTypeLabel('mystery')).toBe('Node')
    wrapper.unmount()
  })

  it('embeds dialog focus semantics when crossing into the mobile breakpoint with the panel open', async () => {
    const media = setMatchMediaController(true)
    routeState.query = { composite_node_id: 'pipeline-composite-1', composite_profile_id: 'prof-docker' }
    const trigger = document.createElement('button')
    document.body.appendChild(trigger)
    trigger.focus()
    try {
      const wrapper = mountView(true)
      await flush()
      await flush()
      const vm = wrapper.vm as unknown as {
        onNodeClick: (event: { node: { id: string } }) => void
      }
      vm.onNodeClick({ node: { id: 'leaf-1' } })
      await nextTick()
      await flush()
      const panel = wrapper.find('[data-testid="composite-editor-node-panel"]').element as HTMLElement
      expect(panel.getAttribute('role')).toBeNull()
      expect(panel.contains(document.activeElement as Node)).toBe(false)

      trigger.focus()
      media.set(false)
      await nextTick()
      await flush()
      expect(panel.getAttribute('role')).toBe('dialog')
      expect(panel.contains(document.activeElement as Node)).toBe(true)
      expect(document.activeElement).not.toBe(panel)
      wrapper.unmount()
    } finally {
      window.matchMedia = originalMatchMedia
      document.body.removeChild(trigger)
    }
  })

  it('keeps the docked desktop node panel non-modal and ignores Escape', async () => {
    setMatchMedia(true)
    routeState.query = { composite_node_id: 'pipeline-composite-1', composite_profile_id: 'prof-docker' }
    try {
      const wrapper = mountView()
      await flush()
      await flush()
      const vm = wrapper.vm as unknown as {
        selectedNodeData: Record<string, unknown> | null
        onNodeClick: (event: { node: { id: string } }) => void
      }
      vm.onNodeClick({ node: { id: 'leaf-1' } })
      await nextTick()
      await flush()
      const panel = wrapper.find('[data-testid="composite-editor-node-panel"]').element as HTMLElement
      expect(panel.getAttribute('role')).toBeNull()
      expect(panel.getAttribute('aria-modal')).toBeNull()
      expect(panel.getAttribute('aria-labelledby')).toBeNull()
      expect(panel.getAttribute('tabindex')).toBeNull()
      panel.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true }))
      await nextTick()
      expect(vm.selectedNodeData).not.toBeNull()
      wrapper.unmount()
    } finally {
      window.matchMedia = originalMatchMedia
    }
  })

  it('shows the localized node-type value in the type field and restores live positions on Save as composite', async () => {
    routeState.query = { composite_node_id: 'pipeline-composite-1', composite_profile_id: 'prof-docker' }
    const wrapper = mountView()
    await flush()
    await flush()
    const vm = wrapper.vm as unknown as {
      flowNodes: FlowNode[]
      saveAsName: string
      onNodeClick: (event: { node: { id: string } }) => void
      handleSaveAs: () => Promise<void>
    }
    vm.onNodeClick({ node: { id: 'leaf-1' } })
    await nextTick()
    const panel = wrapper.find('[data-testid="composite-editor-node-panel"]')
    expect(panel.findAll('dd')[1].text()).toBe('Runner')
    vm.onNodeClick({ node: { id: 'comp-1' } })
    await nextTick()
    expect(panel.findAll('dd')[1].text()).toBe('Composite')

    const flowLeaf = vm.flowNodes.find((node) => node.id === 'leaf-1')!
    flowLeaf.position = { x: 510, y: 620 }
    await nextTick()
    vm.saveAsName = 'Positioned'
    await vm.handleSaveAs()
    await flush()
    expect(postMock).toHaveBeenCalled()
    const [, postInit] = postMock.mock.calls[0]
    const posted = (
      postInit as { body?: { sub_pipeline_graph_json?: { nodes?: Array<Record<string, unknown>> } } }
    ).body?.sub_pipeline_graph_json?.nodes?.find((node) => node.id === 'leaf-1')
    expect(posted?.position).toEqual({ x: 510, y: 620 })
    wrapper.unmount()
  })
})
