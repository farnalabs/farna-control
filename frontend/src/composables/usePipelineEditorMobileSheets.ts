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
  const DESKTOP_MEDIA_QUERY = '(min-width: 768px)'
  const isDesktopViewport = useMediaQuery(DESKTOP_MEDIA_QUERY)
  const isMobileSheet = computed(() => !isDesktopViewport.value)

  const NODE_SHEET_TITLE_ID = 'pipeline-editor-node-sheet-title'
  const EDGE_SHEET_TITLE_ID = 'pipeline-editor-edge-sheet-title'

  const nodePanelRef = ref<HTMLElement | null>(null)
  const edgePanelRef = ref<HTMLElement | null>(null)
  let sheetReturnFocus: HTMLElement | null = null
  let sheetReturnNodeId: string | null = null

  function sheetDialogAttrs(titleId: string): Record<string, string> {
    return isMobileSheet.value
      ? { role: 'dialog', 'aria-modal': 'true', 'aria-labelledby': titleId, tabindex: '-1' }
      : {}
  }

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
    trapTabInElement(event, panel)
  }

  watch([selectedNodeData, selectedEdgeData, isMobileSheet], () => {
    if (!isMobileSheet.value) return
    const panel = activeSheetElement()
    if (!panel) {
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
    if (!panel.contains(document.activeElement)) {
      const active = document.activeElement as HTMLElement | null
      sheetReturnFocus = active && active !== document.body ? active : canvasRef.value
      sheetReturnNodeId = selectedNodeData.value?.id ?? null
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
