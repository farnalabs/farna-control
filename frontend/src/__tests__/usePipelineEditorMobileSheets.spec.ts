import { afterEach, describe, expect, it, vi } from 'vitest'
import { effectScope, nextTick, ref, type EffectScope } from 'vue'
import { usePipelineEditorMobileSheets } from '../composables/usePipelineEditorMobileSheets'
import type { EditorEdge, EditorNode } from '../views/pipelineEditorTypes'

// Behavioural coverage for the extracted mobile properties-sheet composable:
// the responsive dialog semantics (FAR-1861) and the open/close focus
// handoff (FAR-2464). The view-level spec (PipelineEditorViewMobileFit.spec.ts)
// drives the same paths through the mounted editor; this file pins the
// composable's own branches directly.

const originalMatchMedia = window.matchMedia

const DESKTOP_MEDIA_QUERY = '(min-width: 768px)'

/**
 * A controllable MediaQueryList. jsdom's matchMedia is a no-op stub, and
 * `@vueuse/core`'s useMediaQuery attaches a real `change` listener on the
 * returned list, so the fake is an EventTarget (the list is one in the DOM).
 */
class FakeMediaQueryList extends EventTarget {
  onchange: ((this: MediaQueryList, ev: MediaQueryListEvent) => unknown) | null = null
  matches: boolean
  constructor(readonly media: string, initialMatches: boolean) {
    super()
    this.matches = initialMatches
  }
  addListener(): void {}
  removeListener(): void {}
  /** Flip the match state and notify the registered `change` listeners. */
  set(next: boolean): void {
    this.matches = next
    const event = new Event('change')
    Object.defineProperty(event, 'matches', { value: next })
    this.dispatchEvent(event)
  }
}

function installMatchMedia(desktop: boolean) {
  const mediaQuery = new FakeMediaQueryList(DESKTOP_MEDIA_QUERY, desktop)
  const matchMedia = vi.fn((_query: string): MediaQueryList => mediaQuery)
  window.matchMedia = matchMedia
  return { mediaQuery, matchMedia }
}

function makeNode(id: string, label = id): EditorNode {
  return { id, label }
}

function makeEdge(id: string): EditorEdge {
  return {
    id,
    source_node_id: 'n1',
    target_node_id: 'n2',
    edge_type: 'normal',
    source_port: 'out',
    target_port: 'in',
    hitl_review_config: null,
    condition_expression: null,
  }
}

function attachTrigger(): HTMLButtonElement {
  const trigger = document.createElement('button')
  trigger.type = 'button'
  trigger.textContent = 'trigger'
  document.body.appendChild(trigger)
  return trigger
}

function attachCanvas(): HTMLDivElement {
  const canvas = document.createElement('div')
  canvas.tabIndex = -1
  document.body.appendChild(canvas)
  return canvas
}

function attachPanel(options: { withControls?: boolean } = {}) {
  const panel = document.createElement('div')
  panel.tabIndex = -1
  document.body.appendChild(panel)
  let firstControl: HTMLButtonElement | null = null
  let lastControl: HTMLButtonElement | null = null
  if (options.withControls ?? true) {
    firstControl = document.createElement('button')
    firstControl.type = 'button'
    firstControl.textContent = 'first'
    lastControl = document.createElement('button')
    lastControl.type = 'button'
    lastControl.textContent = 'last'
    panel.appendChild(firstControl)
    panel.appendChild(lastControl)
  }
  return { panel, firstControl, lastControl }
}

function pressKey(key: string, init: KeyboardEventInit = {}): KeyboardEvent {
  return new KeyboardEvent('keydown', { key, bubbles: true, cancelable: true, ...init })
}

const scopes: Array<EffectScope> = []

type MobileSheets = ReturnType<typeof usePipelineEditorMobileSheets>

function makeHarness(options: { desktop?: boolean } = {}) {
  const media = installMatchMedia(options.desktop ?? false)
  const selectedNodeData = ref<EditorNode | null>(null)
  const selectedEdgeData = ref<EditorEdge | null>(null)
  const canvasRef = ref<HTMLElement | null>(null)
  const canvasNodeElement = vi.fn((_id: string): HTMLElement | null => null)
  const onPaneClick = vi.fn()
  const scope = effectScope()
  scopes.push(scope)
  let sheets!: MobileSheets
  scope.run(() => {
    sheets = usePipelineEditorMobileSheets({
      selectedNodeData,
      selectedEdgeData,
      canvasRef,
      canvasNodeElement,
      onPaneClick,
    })
  })
  return { sheets, media, selectedNodeData, selectedEdgeData, canvasRef, canvasNodeElement, onPaneClick }
}

afterEach(() => {
  for (const scope of scopes.splice(0)) scope.stop()
  window.matchMedia = originalMatchMedia
  vi.restoreAllMocks()
  document.body.innerHTML = ''
})

describe('usePipelineEditorMobileSheets — breakpoint and dialog attributes', () => {
  it('reacts to the desktop media query', async () => {
    const { sheets, media } = makeHarness({ desktop: true })
    // useMediaQuery attaches its change listener in a post flush.
    await nextTick()
    expect(media.matchMedia).toHaveBeenCalledWith('(min-width: 768px)')
    expect(sheets.isMobileSheet.value).toBe(false)

    media.mediaQuery.set(false)
    expect(sheets.isMobileSheet.value).toBe(true)

    media.mediaQuery.set(true)
    expect(sheets.isMobileSheet.value).toBe(false)
  })

  it('exposes the labelled modal dialog attributes only on mobile', () => {
    const mobile = makeHarness()
    expect(mobile.sheets.NODE_SHEET_TITLE_ID).toBe('pipeline-editor-node-sheet-title')
    expect(mobile.sheets.EDGE_SHEET_TITLE_ID).toBe('pipeline-editor-edge-sheet-title')
    expect(mobile.sheets.sheetDialogAttrs(mobile.sheets.NODE_SHEET_TITLE_ID)).toEqual({
      role: 'dialog',
      'aria-modal': 'true',
      'aria-labelledby': 'pipeline-editor-node-sheet-title',
      tabindex: '-1',
    })
    expect(mobile.sheets.sheetDialogAttrs(mobile.sheets.EDGE_SHEET_TITLE_ID)).toEqual({
      role: 'dialog',
      'aria-modal': 'true',
      'aria-labelledby': 'pipeline-editor-edge-sheet-title',
      tabindex: '-1',
    })

    const desktop = makeHarness({ desktop: true })
    expect(desktop.sheets.sheetDialogAttrs(desktop.sheets.NODE_SHEET_TITLE_ID)).toEqual({})
  })
})

describe('usePipelineEditorMobileSheets — activeSheetElement', () => {
  it('prefers the edge panel when an edge is selected and falls back to the node panel', () => {
    const { sheets, selectedEdgeData } = makeHarness()
    expect(sheets.activeSheetElement()).toBeNull()

    const nodePanel = document.createElement('aside')
    const edgePanel = document.createElement('aside')
    sheets.nodePanelRef.value = nodePanel
    expect(sheets.activeSheetElement()).toBe(nodePanel)

    sheets.edgePanelRef.value = edgePanel
    selectedEdgeData.value = makeEdge('e1')
    expect(sheets.activeSheetElement()).toBe(edgePanel)

    selectedEdgeData.value = null
    expect(sheets.activeSheetElement()).toBe(nodePanel)
  })
})

describe('usePipelineEditorMobileSheets — onSheetKeydown', () => {
  it('is a no-op on desktop', () => {
    const { sheets, selectedNodeData, onPaneClick } = makeHarness({ desktop: true })
    const { panel } = attachPanel()
    sheets.nodePanelRef.value = panel
    selectedNodeData.value = makeNode('n1')

    const escape = pressKey('Escape')
    sheets.onSheetKeydown(escape)
    expect(escape.defaultPrevented).toBe(false)
    expect(onPaneClick).not.toHaveBeenCalled()

    const tab = pressKey('Tab')
    sheets.onSheetKeydown(tab)
    expect(tab.defaultPrevented).toBe(false)
  })

  it('closes the mobile sheet on Escape and prevents the default', () => {
    const { sheets, selectedNodeData, onPaneClick } = makeHarness()
    const { panel } = attachPanel()
    sheets.nodePanelRef.value = panel
    selectedNodeData.value = makeNode('n1')

    const event = pressKey('Escape')
    sheets.onSheetKeydown(event)
    expect(event.defaultPrevented).toBe(true)
    expect(onPaneClick).toHaveBeenCalledTimes(1)
  })

  it('ignores non-Tab keys on mobile', () => {
    const { sheets, selectedNodeData, onPaneClick } = makeHarness()
    const { panel } = attachPanel()
    sheets.nodePanelRef.value = panel
    selectedNodeData.value = makeNode('n1')

    const event = pressKey('a')
    sheets.onSheetKeydown(event)
    expect(event.defaultPrevented).toBe(false)
    expect(onPaneClick).not.toHaveBeenCalled()
  })

  it('traps Tab inside the node panel on mobile', async () => {
    const { sheets, selectedNodeData } = makeHarness()
    const { panel, firstControl, lastControl } = attachPanel()
    sheets.nodePanelRef.value = panel
    selectedNodeData.value = makeNode('n1')
    // Let the open watcher settle so it does not race the focus assertion.
    await nextTick()
    expect(firstControl).not.toBeNull()
    expect(lastControl).not.toBeNull()

    lastControl?.focus()
    const forward = pressKey('Tab')
    sheets.onSheetKeydown(forward)
    expect(forward.defaultPrevented).toBe(true)
    expect(document.activeElement).toBe(firstControl)

    firstControl?.focus()
    const backward = pressKey('Tab', { shiftKey: true })
    sheets.onSheetKeydown(backward)
    expect(backward.defaultPrevented).toBe(true)
    expect(document.activeElement).toBe(lastControl)
  })

  it('traps Tab inside the edge panel when an edge is selected', async () => {
    const { sheets, selectedEdgeData } = makeHarness()
    const { panel, firstControl, lastControl } = attachPanel()
    sheets.edgePanelRef.value = panel
    selectedEdgeData.value = makeEdge('e1')
    await nextTick()

    lastControl?.focus()
    const event = pressKey('Tab')
    sheets.onSheetKeydown(event)
    expect(event.defaultPrevented).toBe(true)
    expect(document.activeElement).toBe(firstControl)
  })

  it('does nothing when no panel is open', () => {
    const { sheets, onPaneClick } = makeHarness()
    const event = pressKey('Tab')
    expect(() => sheets.onSheetKeydown(event)).not.toThrow()
    expect(event.defaultPrevented).toBe(false)
    expect(onPaneClick).not.toHaveBeenCalled()
  })
})

describe('usePipelineEditorMobileSheets — focus management on open and close', () => {
  it('moves focus to the first focusable control when the node sheet opens', async () => {
    const { sheets, selectedNodeData } = makeHarness()
    const trigger = attachTrigger()
    trigger.focus()
    const { panel, firstControl } = attachPanel()
    sheets.nodePanelRef.value = panel

    selectedNodeData.value = makeNode('n1')
    await nextTick()
    expect(document.activeElement).toBe(firstControl)
  })

  it('focuses the panel itself when it has no focusable control', async () => {
    const { sheets, selectedNodeData } = makeHarness()
    const trigger = attachTrigger()
    trigger.focus()
    const { panel } = attachPanel({ withControls: false })
    sheets.nodePanelRef.value = panel

    selectedNodeData.value = makeNode('n1')
    await nextTick()
    expect(document.activeElement).toBe(panel)
  })

  it('does not re-move focus that is already inside the sheet', async () => {
    const { sheets, selectedNodeData } = makeHarness()
    const trigger = attachTrigger()
    trigger.focus()
    const { panel, firstControl, lastControl } = attachPanel()
    sheets.nodePanelRef.value = panel

    selectedNodeData.value = makeNode('n1')
    await nextTick()
    expect(document.activeElement).toBe(firstControl)

    lastControl?.focus()
    selectedNodeData.value = makeNode('n1', 'changed')
    await nextTick()
    expect(document.activeElement).toBe(lastControl)
  })

  it('moves focus into an open sheet when crossing into the mobile breakpoint', async () => {
    const { sheets, media, selectedNodeData } = makeHarness({ desktop: true })
    await nextTick()
    const trigger = attachTrigger()
    trigger.focus()
    const { panel, firstControl } = attachPanel()
    sheets.nodePanelRef.value = panel

    selectedNodeData.value = makeNode('n1')
    await nextTick()
    // Desktop keeps the normal tab flow (docked panel).
    expect(document.activeElement).toBe(trigger)

    media.mediaQuery.set(false)
    await nextTick()
    expect(document.activeElement).toBe(firstControl)
  })

  it('returns focus to the remembered trigger when the sheet closes', async () => {
    const { sheets, selectedNodeData, canvasNodeElement } = makeHarness()
    const trigger = attachTrigger()
    trigger.focus()
    const { panel, firstControl } = attachPanel()
    sheets.nodePanelRef.value = panel

    selectedNodeData.value = makeNode('n1')
    await nextTick()
    expect(document.activeElement).toBe(firstControl)

    // Closing hides the v-if'd aside (the template ref nulls) and clears the
    // selection.
    sheets.nodePanelRef.value = null
    selectedNodeData.value = null
    await nextTick()
    expect(document.activeElement).toBe(trigger)
    // The remembered node id was looked up but the graph node was not found.
    expect(canvasNodeElement).toHaveBeenCalledWith('n1')
  })

  it('returns focus to the canvas when the sheet opened from the page body', async () => {
    const { sheets, selectedNodeData, canvasRef, canvasNodeElement } = makeHarness()
    const canvas = attachCanvas()
    canvasRef.value = canvas
    ;(document.activeElement as HTMLElement | null)?.blur()
    expect(document.activeElement).toBe(document.body)
    const { panel, firstControl } = attachPanel()
    sheets.nodePanelRef.value = panel

    selectedNodeData.value = makeNode('n1')
    await nextTick()
    expect(document.activeElement).toBe(firstControl)

    sheets.nodePanelRef.value = null
    selectedNodeData.value = null
    await nextTick()
    expect(document.activeElement).toBe(canvas)
    expect(canvasNodeElement).toHaveBeenCalledWith('n1')
  })

  it('returns focus to the remembered graph node when it is still connected', async () => {
    const { sheets, selectedNodeData, canvasNodeElement } = makeHarness()
    const trigger = attachTrigger()
    trigger.focus()
    const graphNode = document.createElement('div')
    graphNode.tabIndex = -1
    document.body.appendChild(graphNode)
    canvasNodeElement.mockImplementation((id: string) => (id === 'n1' ? graphNode : null))
    const graphNodeFocus = vi.spyOn(graphNode, 'focus')
    const { panel, firstControl } = attachPanel()
    sheets.nodePanelRef.value = panel

    selectedNodeData.value = makeNode('n1')
    await nextTick()
    expect(document.activeElement).toBe(firstControl)

    sheets.nodePanelRef.value = null
    selectedNodeData.value = null
    await nextTick()
    expect(canvasNodeElement).toHaveBeenCalledWith('n1')
    expect(graphNodeFocus).toHaveBeenCalledWith({ preventScroll: true })
    expect(document.activeElement).toBe(graphNode)
  })

  it('falls back to the remembered trigger when the remembered graph node is detached', async () => {
    const { sheets, selectedNodeData, canvasNodeElement } = makeHarness()
    const trigger = attachTrigger()
    trigger.focus()
    const detachedNode = document.createElement('div')
    detachedNode.tabIndex = -1
    canvasNodeElement.mockImplementation((id: string) => (id === 'n1' ? detachedNode : null))
    const { panel, firstControl } = attachPanel()
    sheets.nodePanelRef.value = panel

    selectedNodeData.value = makeNode('n1')
    await nextTick()
    expect(document.activeElement).toBe(firstControl)

    sheets.nodePanelRef.value = null
    selectedNodeData.value = null
    await nextTick()
    expect(document.activeElement).toBe(trigger)
  })

  it('uses the edge panel when an edge is selected and remembers no node id', async () => {
    const { sheets, selectedEdgeData, canvasNodeElement } = makeHarness()
    const trigger = attachTrigger()
    trigger.focus()
    const { panel, firstControl } = attachPanel()
    sheets.edgePanelRef.value = panel

    selectedEdgeData.value = makeEdge('e1')
    await nextTick()
    expect(document.activeElement).toBe(firstControl)

    sheets.edgePanelRef.value = null
    selectedEdgeData.value = null
    await nextTick()
    expect(canvasNodeElement).not.toHaveBeenCalled()
    expect(document.activeElement).toBe(trigger)
  })

  it('skips focus management on desktop', async () => {
    const { sheets, selectedNodeData, canvasNodeElement } = makeHarness({ desktop: true })
    const trigger = attachTrigger()
    trigger.focus()
    const { panel } = attachPanel()
    sheets.nodePanelRef.value = panel

    selectedNodeData.value = makeNode('n1')
    await nextTick()
    expect(document.activeElement).toBe(trigger)

    sheets.nodePanelRef.value = null
    selectedNodeData.value = null
    await nextTick()
    expect(document.activeElement).toBe(trigger)
    expect(canvasNodeElement).not.toHaveBeenCalled()
  })

  it('does nothing when no panel is bound', async () => {
    const { sheets, selectedNodeData, canvasNodeElement } = makeHarness()
    const trigger = attachTrigger()
    trigger.focus()
    expect(sheets.nodePanelRef.value).toBeNull()

    selectedNodeData.value = makeNode('n1')
    await nextTick()
    expect(document.activeElement).toBe(trigger)
    expect(canvasNodeElement).not.toHaveBeenCalled()

    // Closing with nothing remembered is also a no-op.
    selectedNodeData.value = null
    await nextTick()
    expect(document.activeElement).toBe(trigger)
    expect(canvasNodeElement).not.toHaveBeenCalled()
  })

  it('falls back to the canvas when there is no active element to remember', async () => {
    const { sheets, selectedNodeData, canvasRef } = makeHarness()
    const canvas = attachCanvas()
    canvasRef.value = canvas
    const { panel, firstControl } = attachPanel()
    sheets.nodePanelRef.value = panel

    const activeElementSpy = vi.spyOn(document, 'activeElement', 'get').mockReturnValue(null)
    selectedNodeData.value = makeNode('n1')
    await nextTick()
    activeElementSpy.mockRestore()

    sheets.nodePanelRef.value = null
    selectedNodeData.value = null
    await nextTick()
    expect(document.activeElement).toBe(canvas)
    expect(firstControl).not.toBeNull()
  })
})
