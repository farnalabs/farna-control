import { describe, it, expect, vi, beforeEach } from 'vitest'
import { flushPromises, type VueWrapper } from '@vue/test-utils'
import { nextTick } from 'vue'
import type { CanvasNodeProjection } from '../types/pipeline-graph-projection'
import type { EditorEdge, EditorNode, PipelineRecord } from '../views/pipelineEditorTypes'

// Spies for the VueFlow store surface the editor consumes. The editor must
// call fitView automatically once the pane is ready and nodes exist (Fix:
// fit the view before first render), latch its guard only on a SUCCESSFUL
// fit, and keep re-attempting on pane-ready / node changes while fitView
// keeps resolving false — these mocks prove it.
const { fitViewSpy, paneReadyHandlers, findNodeSpy } = vi.hoisted(() => ({
  fitViewSpy: vi.fn<(options?: { padding?: number }) => Promise<boolean>>(),
  paneReadyHandlers: [] as Array<() => void>,
  // The stubbed VueFlow never measures a node, so Arrange sees no canvas size
  // and falls back to the layout's default dimensions (FAR-2815).
  findNodeSpy: vi.fn<(id: string) => undefined>(() => undefined),
}))

vi.mock('@vue-flow/core', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@vue-flow/core')>()
  return {
    ...actual,
    useVueFlow: () => ({
      fitView: fitViewSpy,
      findNode: findNodeSpy,
      onPaneReady: (cb: () => void) => {
        paneReadyHandlers.push(cb)
      },
    }),
  }
})

vi.mock('../composables/useApi', async () =>
  (await import('./helpers/pipelineEditorViewApi')).useApiMock(),
)

vi.mock('../lib/api/client', async () =>
  (await import('./helpers/pipelineEditorViewApi')).apiClientMock({
    // This suite only cares about the toolbar, so every GET answers an empty
    // collection and every write is a no-op.
    GET: vi.fn().mockResolvedValue({ data: { items: [] }, error: undefined }),
  }),
)

vi.mock('../composables/useDataFetch', async () =>
  (await import('./helpers/pipelineEditorViewApi')).useDataFetchMock(),
)

import { useApiFns } from './helpers/pipelineEditorViewApi'
import { mountPipelineEditor } from './helpers/pipelineEditorViewHarness'

/** A canvas node as this suite seeds it: a complete projection. */
function flowNode(
  id: string,
  label: string,
  position: { x: number; y: number } = { x: 0, y: 0 },
): CanvasNodeProjection {
  return {
    id,
    type: 'agent',
    position,
    data: {
      label,
      description: '',
      node_type: 'agent',
      hitl_config: null,
      policy_gate: null,
      parameter_set_id: null,
      parameter_overrides: null,
      hasCapabilityScope: false,
      connector_binding: null,
      router_config: null,
    },
  }
}

const seededFlowNodes: CanvasNodeProjection[] = [flowNode('node-1', 'Agent Node')]

/** The pipeline is a partial fixture; the view's loader supplies the rest. */
type PipelineFixture = Partial<PipelineRecord>

/**
 * The view's setup bindings, declared for the specs.
 *
 * `PipelineEditorView` is a `<script setup>` component that calls
 * `defineExpose`, so the generated instance type carries only the exposed
 * helpers while `wrapper.vm` really is the whole setup proxy. This suite drives
 * that proxy directly, so the bindings it touches are declared here and
 * `editorVm` checks the instance carries them before handing it back.
 */
interface ToolbarEditorVm {
  rawNodes: EditorNode[]
  rawEdges: EditorEdge[]
  flowNodes: CanvasNodeProjection[]
  pipeline: PipelineFixture | null | undefined
  showAgentPicker: boolean
  closeSettingsDisclosure: () => void
  toggleSettingsDisclosure: (event: MouseEvent) => void
  onSettingsControlsKeydown: (event: KeyboardEvent) => void
  toggleRetryPolicy: () => void
  toggleAutonomyPanel: () => void
  arrangeGraph: () => void
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null
}

function isToolbarEditorVm(value: unknown): value is ToolbarEditorVm {
  if (!isRecord(value)) return false
  return (
    Array.isArray(value.rawNodes) &&
    Array.isArray(value.rawEdges) &&
    Array.isArray(value.flowNodes) &&
    'pipeline' in value &&
    'showAgentPicker' in value &&
    typeof value.closeSettingsDisclosure === 'function' &&
    typeof value.toggleSettingsDisclosure === 'function' &&
    typeof value.onSettingsControlsKeydown === 'function' &&
    typeof value.toggleRetryPolicy === 'function' &&
    typeof value.toggleAutonomyPanel === 'function' &&
    typeof value.arrangeGraph === 'function'
  )
}

/** The mounted component instance, typed as the bindings this suite drives. */
function editorVm(wrapper: { vm: unknown }): ToolbarEditorVm {
  const vm = wrapper.vm
  if (!isToolbarEditorVm(vm)) {
    throw new Error('mounted instance does not expose the PipelineEditorView bindings')
  }
  return vm
}

function mountEditor(attachTo?: HTMLElement) {
  return mountPipelineEditor({ attachTo, tier: null, features: null })
}

/** The inner PrimeVue Select props this suite reads. */
interface SelectPropsProbe {
  props: (name: 'appendTo' | 'ariaLabel') => unknown
}

function isSelectPropsProbe(value: unknown): value is SelectPropsProbe {
  return (
    isRecord(value) &&
    typeof Reflect.get(value, 'props') === 'function' &&
    typeof Reflect.get(value, 'exists') === 'function'
  )
}

// The shared AppSelect wrapper forwards its data-testid attribute to the
// PrimeVue Select it renders, so an attribute selector resolves to the Select
// wrapper; drill in by name to assert the props that actually drive the
// dropdown (appendTo anchoring, ariaLabel). The shared WrapperLike type omits
// props(), so narrow to the props() probe this suite needs.
function componentByTestid(wrapper: VueWrapper, testid: string): SelectPropsProbe {
  const outer = wrapper.findComponent(`[data-testid="${testid}"]`)
  const inner = outer.findComponent({ name: 'Select' })
  if (!isSelectPropsProbe(inner)) {
    throw new Error(`Select inside [data-testid="${testid}"] does not expose props()`)
  }
  return inner
}

describe('PipelineEditorView toolbar & fit-on-load', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    useApiFns.get.mockResolvedValue([])
    useApiFns.post.mockResolvedValue({})
    // clearAllMocks keeps implementations, so reset the spy fully and restore
    // the real contract: fitView resolves true on a successful fit.
    fitViewSpy.mockReset()
    fitViewSpy.mockResolvedValue(true)
    paneReadyHandlers.length = 0
  })

  it('fits the view automatically once nodes exist after mount', async () => {
    const wrapper = mountEditor()
    await flushPromises()

    // No nodes yet — the initial fit must not fire on an empty graph.
    expect(fitViewSpy).not.toHaveBeenCalled()

    // Simulate the async graph load delivering nodes.
    editorVm(wrapper).flowNodes = seededFlowNodes
    await nextTick()

    // runInitialFitView awaits nextTick + animation frames before fitting.
    await vi.waitFor(() => expect(fitViewSpy).toHaveBeenCalledTimes(1))
  })

  it('fits the view when the pane becomes ready with nodes already present', async () => {
    const wrapper = mountEditor()
    await flushPromises()

    editorVm(wrapper).flowNodes = seededFlowNodes
    await nextTick()
    expect(paneReadyHandlers.length).toBeGreaterThan(0)

    // Simulate VueFlow emitting its paneReady lifecycle hook.
    paneReadyHandlers[paneReadyHandlers.length - 1]()
    await vi.waitFor(() => expect(fitViewSpy).toHaveBeenCalled())
  })

  it('re-attempts the fit on pane-ready when the first attempt resolves false', async () => {
    // First (nodes-watch) attempt fails per VueFlow's contract: fitView
    // resolves false when the viewport has nothing measurable to fit.
    fitViewSpy.mockResolvedValueOnce(false)
    const wrapper = mountEditor()
    await flushPromises()

    editorVm(wrapper).flowNodes = seededFlowNodes
    await vi.waitFor(() => expect(fitViewSpy).toHaveBeenCalledTimes(1))

    // A failed attempt must NOT latch the guard — pane-ready re-attempts.
    paneReadyHandlers[paneReadyHandlers.length - 1]()
    await vi.waitFor(() => expect(fitViewSpy).toHaveBeenCalledTimes(2))

    // The retry succeeds and latches: further triggers stay no-ops.
    paneReadyHandlers[paneReadyHandlers.length - 1]()
    await new Promise((resolve) => setTimeout(resolve, 50))
    expect(fitViewSpy).toHaveBeenCalledTimes(2)
  })

  it('does not re-attempt the fit once a successful fit has latched', async () => {
    const wrapper = mountEditor()
    await flushPromises()

    const vm = editorVm(wrapper)
    vm.flowNodes = seededFlowNodes
    await vi.waitFor(() => expect(fitViewSpy).toHaveBeenCalledTimes(1))
    // waitFor observes the call; give the resolved true a tick to latch.
    await nextTick()

    // Later pane-ready emissions and node-count changes must be no-ops now.
    paneReadyHandlers[paneReadyHandlers.length - 1]()
    vm.flowNodes = [...seededFlowNodes, flowNode('node-2', 'Second', { x: 10, y: 10 })]
    // A duplicate attempt would fire after nextTick + two animation frames.
    await new Promise((resolve) => setTimeout(resolve, 50))
    expect(fitViewSpy).toHaveBeenCalledTimes(1)
  })

  it('renders the docked toolbar with grouped controls and the Fit to View label', async () => {
    const wrapper = mountEditor()
    await flushPromises()

    const toolbar = wrapper.find('[data-testid="pipeline-editor-toolbar"]')
    expect(toolbar.exists()).toBe(true)
    // The docked bar must be in-flow (no absolute overlay classes) so it never
    // covers the canvas or node details.
    expect(toolbar.classes()).not.toContain('absolute')

    expect(toolbar.attributes('role')).toBeUndefined()
    expect(toolbar.attributes('aria-label')).toBe('Pipeline editor actions')
    // Each group is a native named group (fieldset + legend), not an ARIA
    // role="group": the legend supplies the accessible name the aria-label
    // used to, and native grouping semantics replace the ARIA role.
    const groupLegends: Record<string, string> = {
      identity: 'Pipeline identity',
      file: 'Primary actions',
      run: 'Run actions',
      settings: 'Pipeline settings',
      canvas: 'Canvas actions',
    }
    for (const [group, legend] of Object.entries(groupLegends)) {
      const groupElement = wrapper.find(`[data-testid="pipeline-editor-toolbar-group-${group}"]`)
      expect(groupElement.exists(), `toolbar group ${group}`).toBe(true)
      expect(groupElement.element.tagName, `toolbar group ${group}`).toBe('FIELDSET')
      expect(groupElement.get('legend').text(), `toolbar group ${group}`).toBe(legend)
    }
    expect(wrapper.find('[data-testid="pipeline-editor-settings-toggle"]').exists()).toBe(true)

    const fitButton = wrapper.find('[data-testid="pipeline-editor-fit-view"]')
    expect(fitButton.exists()).toBe(true)
    expect(fitButton.text()).toContain('Fit to View')

    // FAR-2410: the explicit layout action lives in the editable canvas group.
    const arrangeButton = wrapper.find('[data-testid="pipeline-editor-arrange-graph"]')
    expect(arrangeButton.exists()).toBe(true)
    expect(arrangeButton.text()).toContain('Arrange graph')
    // No layout action has run yet, so the one-step undo stays unmounted.
    expect(wrapper.find('[data-testid="pipeline-editor-undo-arrange"]').exists()).toBe(false)
  })

  it('renders every toolbar control through the shared Button at the compact size', async () => {
    const wrapper = mountEditor()
    await flushPromises()

    // FAR-2825: the hand-written `btnToolbar*` classes are gone. Each control is
    // the shared Button, and `size="xs"` is what pins the toolbar's 1.75rem row
    // and padding (a raw <button> would carry neither `p-button` nor the class).
    const run = wrapper.find('[data-testid="pipeline-editor-run"]')
    expect(run.classes()).toContain('p-button')
    expect(run.classes()).toContain('ui-button-action')
    expect(run.classes()).toContain('ui-button-xs')

    const save = wrapper.find('[data-testid="pipeline-editor-save"]')
    expect(save.classes()).toContain('p-button-secondary')
    expect(save.classes()).toContain('p-button-outlined')
    expect(save.classes()).toContain('ui-button-xs')

    // The icon-only form needs no hand-written padding/box at the call site.
    const rename = wrapper.find('[data-testid="pipeline-editor-rename"]')
    expect(rename.classes()).toContain('p-button-icon-only')
    expect(rename.classes()).toContain('ui-button-xs')
    expect(rename.classes()).not.toContain('p-1')
    expect(rename.classes()).not.toContain('h-7')
    expect(rename.attributes('aria-label')).toBeTruthy()

    // The destructive toolbar action uses the AA-safe text-ink treatment: Aura's
    // outlined red-500 label is 3.76:1 in light mode, below WCAG AA.
    const remove = wrapper.find('[data-testid="pipeline-editor-delete"]')
    expect(remove.classes()).toContain('ui-button-danger-text')
    expect(remove.classes()).not.toContain('p-button-outlined')

    // The keyboard-owned disclosure still lives on the shared Button.
    const toggle = wrapper.find('[data-testid="pipeline-editor-settings-toggle"]')
    expect(toggle.classes()).toContain('p-button')
    expect(toggle.classes()).toContain('md:hidden')
  })

  it('progressively discloses secondary settings on narrow layouts', async () => {
    const wrapper = mountEditor()
    await flushPromises()
    const vm = editorVm(wrapper)
    const focusSpy = vi.spyOn(HTMLElement.prototype, 'focus')

    const settings = wrapper.find('[data-testid="pipeline-editor-toolbar-group-settings"]')
    const toggle = wrapper.find('[data-testid="pipeline-editor-settings-toggle"]')
    expect(toggle.attributes('aria-expanded')).toBe('false')
    const controls = settings.find('#pipeline-editor-settings-controls')
    expect(controls.classes()).toContain('max-md:hidden')

    toggle.element.dispatchEvent(new MouseEvent('click', { bubbles: true, detail: 1 }))
    await nextTick()
    expect(toggle.attributes('aria-expanded')).toBe('true')
    expect(controls.classes()).not.toContain('max-md:hidden')
    expect(document.activeElement).not.toBe(wrapper.find('[data-testid="pipeline-editor-archive"]').element)

    vm.closeSettingsDisclosure()
    await nextTick()
    vm.toggleSettingsDisclosure(new MouseEvent('click', { detail: 0 }))
    await nextTick()
    await vi.waitFor(() => expect(focusSpy).toHaveBeenCalledWith({ preventScroll: true }))
    expect(
      focusSpy.mock.instances.some(
        (element) => element instanceof HTMLElement && element.dataset.testid === 'pipeline-editor-archive',
      ),
    ).toBe(true)

    vm.toggleSettingsDisclosure(new MouseEvent('click', { detail: 0 }))
    await nextTick()
    vm.onSettingsControlsKeydown(new KeyboardEvent('keydown', { key: 'Escape' }))
    await nextTick()
    expect(toggle.attributes('aria-expanded')).toBe('false')
    expect(focusSpy).toHaveBeenCalled()
    focusSpy.mockRestore()
  })

  it('falls back to the controls container and ignores non-Escape keys in the settings disclosure', async () => {
    const wrapper = mountEditor()
    await flushPromises()
    const vm = editorVm(wrapper)
    const focusSpy = vi.spyOn(HTMLElement.prototype, 'focus')

    // An archived pipeline renders the unarchive button instead of the archive
    // button that carries firstSettingsControlRef, so the disclosure falls back
    // to querying the controls container for the first focusable element.
    vm.pipeline = { id: 'test-pipeline-id', name: 'Archived Pipeline', archived_at: '2026-01-01T00:00:00Z' }
    await nextTick()

    vm.toggleSettingsDisclosure(new MouseEvent('click', { detail: 0 }))
    await nextTick()
    await vi.waitFor(() => expect(focusSpy).toHaveBeenCalledWith({ preventScroll: true }))
    expect(
      focusSpy.mock.instances.some(
        (element) => element instanceof HTMLElement && element.dataset.testid === 'pipeline-editor-unarchive',
      ),
    ).toBe(true)

    // Only Escape closes the disclosure; other keys leave it open.
    vm.onSettingsControlsKeydown(new KeyboardEvent('keydown', { key: 'Tab' }))
    await nextTick()
    expect(wrapper.find('[data-testid="pipeline-editor-settings-toggle"]').attributes('aria-expanded')).toBe('true')
    focusSpy.mockRestore()
  })

  it('keeps the settings disclosure open when Escape closes a nested retry-policy panel', async () => {
    // attachTo is required: the nested panel's Escape handler is a document-level
    // listener, so the keydown must bubble to the real document.
    const wrapper = mountEditor(document.body)
    await flushPromises()
    const vm = editorVm(wrapper)

    // Mobile-style disclosure is open, and the retry-policy panel (a descendant
    // <dialog open>) is also open.
    vm.toggleSettingsDisclosure(new MouseEvent('click', { detail: 0 }))
    await nextTick()
    const settingsToggle = wrapper.find('[data-testid="pipeline-editor-settings-toggle"]')
    expect(settingsToggle.attributes('aria-expanded')).toBe('true')

    vm.toggleRetryPolicy()
    await nextTick()
    const panel = wrapper.find('[data-testid="pipeline-editor-retry-policy-panel"]')
    expect(panel.exists()).toBe(true)

    // Escape originates inside the nested dialog: it must close the panel and
    // return focus to the panel toggle, NOT collapse the settings disclosure or
    // steal focus back to the settings toggle.
    panel.element.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }))
    await nextTick()

    expect(wrapper.find('[data-testid="pipeline-editor-retry-policy-panel"]').exists()).toBe(false)
    expect(settingsToggle.attributes('aria-expanded')).toBe('true')
    expect(document.activeElement).toBe(wrapper.find('[data-testid="pipeline-editor-retry-policy-toggle"]').element)
    wrapper.unmount()
  })

  it('keeps the settings disclosure open when Escape closes a nested autonomy panel', async () => {
    const wrapper = mountEditor(document.body)
    await flushPromises()
    const vm = editorVm(wrapper)

    vm.toggleSettingsDisclosure(new MouseEvent('click', { detail: 0 }))
    await nextTick()
    const settingsToggle = wrapper.find('[data-testid="pipeline-editor-settings-toggle"]')
    expect(settingsToggle.attributes('aria-expanded')).toBe('true')

    vm.toggleAutonomyPanel()
    await nextTick()
    const panel = wrapper.find('[data-testid="pipeline-editor-autonomy-panel-dialog"]')
    expect(panel.exists()).toBe(true)

    panel.element.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }))
    await nextTick()

    expect(wrapper.find('[data-testid="pipeline-editor-autonomy-panel-dialog"]').exists()).toBe(false)
    expect(settingsToggle.attributes('aria-expanded')).toBe('true')
    expect(document.activeElement).toBe(wrapper.find('[data-testid="pipeline-editor-autonomy-panel-toggle"]').element)
    wrapper.unmount()
  })

  it('surfaces an Arrange graph fit failure without breaking the layout action', async () => {
    const wrapper = mountEditor()
    await flushPromises()
    const vm = editorVm(wrapper)
    vm.rawNodes = [{ id: 'a', node_type: 'agent', label: 'A', position: { x: 9, y: 9 } }]
    vm.flowNodes = [flowNode('a', 'A', { x: 9, y: 9 })]
    vm.rawEdges = []

    fitViewSpy.mockRejectedValueOnce(new Error('viewport missing'))
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {})
    vm.arrangeGraph()
    await flushPromises()

    expect(vm.rawNodes[0].position).toEqual({ x: 0, y: 0 })
    expect(warn).toHaveBeenCalledWith(
      '[PipelineEditorView] Arrange graph fitView failed',
      expect.any(Error),
    )
    warn.mockRestore()
  })

  it('sizes the toolbar node-type Select to the uniform h-7 row height', async () => {
    const wrapper = mountEditor()
    await flushPromises()

    // PrimeVue's Select keeps its default ~2.5rem height inside the h-7
    // toolbar row; the toolbar-select class (scoped style) is what sizes it
    // back to 1.75rem. Both the canvas-tools Select and the empty-state
    // Select (which share the visual row) must carry it — dialog/aside
    // Selects must not.
    const toolbarSelect = wrapper.find('[data-testid="pipeline-editor-node-type-select"]')
    expect(toolbarSelect.exists()).toBe(true)
    expect(toolbarSelect.classes()).toContain('toolbar-select')
    // w-40 (10rem) is wide enough for "Inline Prompt" with the chevron and
    // .p-select-label padding — the longest option must not truncate.
    expect(toolbarSelect.classes()).toContain('w-40')

    // flowNodes is empty at mount, so the empty-state overlay renders its own
    // node-type picker for the same row.
    expect(wrapper.findAll('.toolbar-select').length).toBeGreaterThanOrEqual(2)
  })

  it('teleports the node-type dropdown overlay out of the clipped editor column', async () => {
    const wrapper = mountEditor()
    await flushPromises()

    const select = componentByTestid(wrapper, 'pipeline-editor-node-type-select')
    // FAR-1899: the docked toolbar lives inside the editor content column,
    // which FAR-1861 made the internal scroll container (overflow-y-auto). An
    // in-tree (append-to="self") overlay is clipped to that column, which in
    // the sub-fit band is shorter than the wrapped toolbar — so the dropdown
    // overlay is teleported to <body>. PrimeVue's absolutePosition then anchors
    // it to the trigger's viewport rect (pinned by the 640x360 e2e case in
    // tests/e2e/pipeline-editor.spec.ts).
    expect(select.props('appendTo')).toBe('body')
    // PrimeVue v5 consumes aria-label as the ariaLabel prop.
    expect(select.props('ariaLabel')).toBe('New node type')
  })

  it('teleports the empty-state node-type dropdown out of the clipped canvas too', async () => {
    const wrapper = mountEditor()
    await flushPromises()

    // Empty graph → the canvas empty-state overlay renders its own node-type
    // Select (a distinct in-tree instance from the toolbar one), also inside
    // the clipped editor column, so it must teleport to <body> as well.
    const select = componentByTestid(wrapper, 'pipeline-editor-empty-node-type-select')
    expect(select.props('appendTo')).toBe('body')
  })

  it('labels and teleports the convert-to-agent dropdown', async () => {
    const wrapper = mountEditor()
    await flushPromises()

    editorVm(wrapper).showAgentPicker = true
    await nextTick()
    await nextTick()

    // PrimeVue Dialog teleports to document.body — search the whole document.
    const el = document.querySelector('[data-testid="pipeline-editor-agent-select"]')
    expect(el).not.toBeNull()

    const select = componentByTestid(wrapper, 'pipeline-editor-agent-select')
    // FAR-1908: this Select lives inside a dialog's scrollable content box, so
    // AppSelect derives appendTo="body" to escape the container that would
    // clip the overlay and hide its lower options behind the footer.
    expect(select.props('appendTo')).toBe('body')
    // PrimeVue v5 consumes aria-label as the ariaLabel prop.
    expect(select.props('ariaLabel')).toBe('Agent to convert to')
  })
})
