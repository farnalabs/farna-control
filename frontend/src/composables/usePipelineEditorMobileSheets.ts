import { computed, ref, watch, type Ref } from 'vue'
import { useMediaQuery } from '@vueuse/core'
import { FOCUSABLE_SELECTOR, trapTabInElement } from './useFocusTrap'
import type { EditorEdge, EditorNode } from '../views/pipelineEditorTypes'

export interface UsePipelineEditorMobileSheetsOptions {
  selectedNodeData: Ref<EditorNode | null>
  selectedEdgeData: Ref<EditorEdge | null>
  canvasRef: Ref<HTMLElement | null>
  canvasNodeElement: (id: string) => HTMLElement | null
  onPaneClick: () => void
}

export function usePipelineEditorMobileSheets({
  selectedNodeData,
  selectedEdgeData,
  canvasRef,
  canvasNodeElement,
  onPaneClick,
}: UsePipelineEditorMobileSheetsOptions) {
  // --- Mobile properties sheets as modal dialogs ----------------------------
  // Below the desktop breakpoint each properties aside renders as a full-screen
  // overlay sheet, and must behave as a modal dialog for keyboard/AT users
  // (ux-conformance A11Y): exposed as a labelled `role="dialog"` with
  // `aria-modal`, Escape closes it, focus moves into it on open and returns to
  // the trigger on close, and Tab is trapped inside so it can never reach the
  // content behind it. On desktop the identical element is a docked, non-modal
  // side panel, so none of the dialog semantics apply. `useMediaQuery` keeps the
  // breakpoint reactive so a resize/rotation across 768px re-applies the right
  // semantics.
  const DESKTOP_MEDIA_QUERY = '(min-width: 768px)'
  const isDesktopViewport = useMediaQuery(DESKTOP_MEDIA_QUERY)
  const isMobileSheet = computed(() => !isDesktopViewport.value)

  const NODE_SHEET_TITLE_ID = 'pipeline-editor-node-sheet-title'
  const EDGE_SHEET_TITLE_ID = 'pipeline-editor-edge-sheet-title'

  const nodePanelRef = ref<HTMLElement | null>(null)
  const edgePanelRef = ref<HTMLElement | null>(null)
  // The element focus is returned to when the sheet closes — captured at open.
  let sheetReturnFocus: HTMLElement | null = null
  // FAR-2464: the graph node the sheet was opened from, so Escape/close returns
  // keyboard focus to that node rather than to the canvas container.
  let sheetReturnNodeId: string | null = null

  // Spread onto a properties aside: the mobile sheet is a labelled modal dialog;
  // the desktop docked panel gets no dialog attrs (and stays out of the tab
  // order's focus entry points, hence tabindex only on the sheet).
  function sheetDialogAttrs(titleId: string): Record<string, string> {
    return isMobileSheet.value
      ? { role: 'dialog', 'aria-modal': 'true', 'aria-labelledby': titleId, tabindex: '-1' }
      : {}
  }

  // The properties sheet currently rendered — edge wins when both are set (the
  // node aside is `selectedNodeData && !selectedEdgeData`); null when neither pane
  // is open.
  function activeSheetElement(): HTMLElement | null {
    return selectedEdgeData.value ? edgePanelRef.value : nodePanelRef.value
  }

  function onSheetKeydown(event: KeyboardEvent) {
    if (!isMobileSheet.value) return
    if (event.key === 'Escape') {
      event.preventDefault()
      onPaneClick()
      return
    }
    if (event.key !== 'Tab') return
    const panel = activeSheetElement()
    if (!panel) return
    // The Tab-cycle (including the freshly-opened panel-container case and the
    // zero-focusable guard) lives in the shared helper so the algorithm and its
    // selector have a single owner — see `src/composables/useFocusTrap.ts`.
    trapTabInElement(event, panel)
  }

  // Move focus into a sheet when it opens and return it to the trigger when it
  // closes. Skipped entirely on desktop (docked panels keep the normal tab flow).
  // `flush: 'post'` matters: the sheet's template ref only points at the rendered
  // element after the DOM update, so a default (pre) flush would read a stale ref
  // and miss the open.
  watch([selectedNodeData, selectedEdgeData, isMobileSheet], () => {
    if (!isMobileSheet.value) return
    const panel = activeSheetElement()
    if (!panel) {
      // FAR-2464: return focus to the graph node the sheet was opened from when
      // the keyboard was driving the canvas — a canvas-node trigger is the
      // desktop/mobile equivalent of the pointer trigger the sheet remembers.
      const nodeId = sheetReturnNodeId
      const nodeEl = nodeId ? canvasNodeElement(nodeId) : null
      if (nodeEl?.isConnected) {
        nodeEl.focus({ preventScroll: true })
      } else {
        sheetReturnFocus?.focus()
      }
      sheetReturnFocus = null
      sheetReturnNodeId = null
      return
    }
    // Focus already inside the sheet (e.g. the selection changed while it was
    // open) — nothing to move or to remember.
    if (!panel.contains(document.activeElement)) {
      // The real triggers (VueFlow node/edge wrappers) carry no tabindex, so a
      // canvas click leaves `document.activeElement` on <body>; restoring <body>
      // is a no-op. Fall back to the focusable canvas so focus actually returns
      // somewhere sensible when the sheet closes.
      const active = document.activeElement as HTMLElement | null
      sheetReturnFocus = active && active !== document.body ? active : canvasRef.value
      sheetReturnNodeId = selectedNodeData.value?.id ?? null
      // far-2464: the modal sheet's first interactive control is its focus entry
      // point, so a keyboard user lands inside the form rather than on the
      // dialog's own container with nothing announced.
      const firstControl = panel.querySelector<HTMLElement>(FOCUSABLE_SELECTOR)
      ;(firstControl ?? panel).focus()
    }
  }, { flush: 'post' })

  return {
    isMobileSheet,
    NODE_SHEET_TITLE_ID,
    EDGE_SHEET_TITLE_ID,
    nodePanelRef,
    edgePanelRef,
    sheetDialogAttrs,
    activeSheetElement,
    onSheetKeydown,
  }
}
