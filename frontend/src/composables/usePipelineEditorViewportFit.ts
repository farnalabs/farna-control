import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch, type ComputedRef, type Ref } from 'vue'
import type { FitView } from '@vue-flow/core'
import type { CanvasNodeProjection } from '../types/pipeline-graph-projection'

export interface UsePipelineEditorViewportFitOptions {
  fitView: FitView
  onPaneReady: (callback: () => void) => void
  flowNodes: Ref<CanvasNodeProjection[]>
  displayNodes: Ref<CanvasNodeProjection[]> | ComputedRef<CanvasNodeProjection[]>
  canvasRef: Ref<HTMLElement | null>
}

export function usePipelineEditorViewportFit({
  fitView,
  onPaneReady,
  flowNodes,
  displayNodes,
  canvasRef,
}: UsePipelineEditorViewportFitOptions) {
  // --- Editor viewport fit — FAR-1841 mobile, FAR-1851 desktop --------------
  // The editor root is pinned to the space actually left in the viewport below
  // the app chrome (banners, breadcrumb, fixed mobile header) at EVERY
  // breakpoint, measured at runtime rather than guessed with a `100vh - fixed`
  // height. On mobile that stops the canvas hanging below the fold where VueFlow
  // captures wheel/touch FAR-1841; on desktop the same pin stops the editor
  // overflowing the fold by the height of the breadcrumb row above it FAR-1851
  // — the `h-[calc(100vh-3.5rem)]` / `h-chrome-dvh` fallback only ever accounted
  // for the mobile fixed header). The 240px usability floor the mobile fix
  // introduced yields to
  // the viewport FAR-1861: on a viewport shorter than the chrome stack the
  // editor shrinks to whatever is left instead of spilling below the fold and
  // re-introducing a trapped page scroll.
  const editorRootRef = ref<HTMLElement | null>(null)
  const editorFitHeightPx = ref<number | null>(null)
  const editorFitStyle = computed(() =>
    editorFitHeightPx.value != null ? { height: `${editorFitHeightPx.value}px` } : undefined,
  )

  function refitEditorFit() {
    const el = editorRootRef.value
    if (!el) return
    // Document-relative top so the measurement is stable regardless of the
    // current scroll position and cannot feed back through the height set here.
    // top <= 0 means the element is not laid out yet (jsdom mounts return an
    // all-zero rect) — skip the measure, but also clear any previously pinned
    // height: leaving it would keep a stale pin that no longer matches layout.
    const top = el.getBoundingClientRect().top + window.scrollY
    if (top <= 0) {
      editorFitHeightPx.value = null
      return
    }
    const available = Math.floor(window.innerHeight - top)
    // available <= 0 (chrome taller than the viewport) falls back to the height
    // class: there is no space to fit into and a zero-height editor would be
    // worse than a page that scrolls.
    const next = available > 0 ? available : null
    // The measurement above is the forced layout; skip the reactive write (and
    // the re-render it causes) when nothing changed.
    if (editorFitHeightPx.value !== next) editorFitHeightPx.value = next
  }

  let refitFrame = 0
  function scheduleEditorRefit() {
    if (refitFrame) return
    refitFrame = window.requestAnimationFrame(() => {
      refitFrame = 0
      refitEditorFit()
    })
  }

  let editorFitObserver: MutationObserver | null = null
  // Re-measure only when the CHROME ABOVE the editor changes — that is the
  // only thing that moves the editor's document-relative top. A body-wide
  // observer (childList+subtree+attributes:class/style) also fired on
  // VueFlow's viewport transform, which is written as an inline style on
  // every pointermove during pan/zoom/node-drag — turning the mobile hot
  // path into a forced synchronous layout (the getBoundingClientRect in
  // refitEditorFit) once per animation frame. Narrow targets instead:
  //  - the editor's parent (AppLayout's <main>): its `class` carries the
  //    padding-top offsets (fixed mobile header / onboarding banner) and its
  //    direct childList catches a new chrome block inserted above the editor,
  //    without ever descending into the editor where VueFlow lives;
  //  - each element ABOVE the editor root inside that parent (banner
  //    container, breadcrumb): subtree childList + class/style attributes
  //    catch those banners mounting, unmounting and toggling asynchronously —
  //    the behaviour the original body-wide observer existed for.
  // Extracted from onMounted so each guard (root / parent present) is
  // unit-testable; `root` is null only in the defensive detached case.
  function setupEditorFitObserver(root: HTMLElement | null) {
    const parent = root?.parentElement ?? null
    if (root && parent) {
      // Stop at the first element containing the root (the root itself when it
      // is a direct child of <main>): the editor subtree — and therefore
      // VueFlow's viewport — is never observed, however deeply the root nests.
      const observeChromeSiblings = () => {
        for (
          let sibling = parent.firstElementChild;
          sibling && !sibling.contains(root);
          sibling = sibling.nextElementSibling
        ) {
          editorFitObserver?.observe(sibling, {
            childList: true,
            subtree: true,
            attributes: true,
            attributeFilter: ['class', 'style'],
          })
        }
      }
      editorFitObserver = new MutationObserver((mutations) => {
        // A chrome block inserted above the editor is a new sibling — observe
        // it too, so mutations inside it keep re-fitting (observe() on an
        // already-observed node just refreshes its options, no duplicates).
        if (mutations.some((m) => m.type === 'childList' && m.target === parent)) {
          observeChromeSiblings()
        }
        scheduleEditorRefit()
      })
      editorFitObserver.observe(parent, {
        childList: true,
        attributes: true,
        attributeFilter: ['class'],
      })
      observeChromeSiblings()
    }
  }

  onMounted(() => {
    refitEditorFit()
    window.addEventListener('resize', scheduleEditorRefit)
    setupEditorFitObserver(editorRootRef.value)
  })
  onBeforeUnmount(() => {
    window.removeEventListener('resize', scheduleEditorRefit)
    editorFitObserver?.disconnect()
    if (refitFrame) window.cancelAnimationFrame(refitFrame)
  })

  // Fit the graph as soon as the canvas is ready and nodes exist, so the whole
  // graph is visible on load without user action. Runs after layout settles
  // (nextTick + two animation frames) so the docked toolbar's final height is
  // accounted for by the fit.
  let initialFitDone = false
  function nextFrame(): Promise<void> {
    return new Promise((resolve) => {
      if (typeof requestAnimationFrame === 'function') {
        requestAnimationFrame(() => requestAnimationFrame(() => resolve()))
      } else {
        resolve()
      }
    })
  }
  async function runInitialFitView() {
    if (initialFitDone || displayNodes.value.length === 0) return
    await nextTick()
    await nextFrame()
    try {
      // fitView resolves false when the viewport has nothing measurable to fit,
      // and is a noop resolving undefined before the viewport initialises, so
      // the guard latches only on a truthy result. Until a fit succeeds,
      // pane-ready and the nodes watch keep re-attempting.
      const ok = await fitView({ padding: 0.1 })
      if (ok) initialFitDone = true
    } catch (error) {
      // fitView signals an unmeasured pane via its resolved value, so a
      // rejection here is a genuine error — surface it instead of swallowing.
      console.warn('[PipelineEditorView] initial fitView failed; retry paths remain armed', error)
    }
  }
  /**
   * FAR-2815: keep edge badges visible over node cards.
   *
   * Vue Flow renders the edge-label layer BEFORE the nodes layer and gives
   * neither a z-index, so a label that lands over a card (a loop edge's midpoint
   * sits mid-graph) is painted underneath that card and disappears. The layer is
   * `pointer-events: none`, so raising it only changes paint order. Node cards
   * are elevated to z-index 1000 when selected (`elevateNodesOnSelect`), hence
   * 1001. Re-applied on pane-ready because Vue Flow remounts on pipeline switch.
   */
  function liftEdgeLabelsAboveNodes(): void {
    const labels = canvasRef.value?.querySelector<HTMLElement>('.vue-flow__edge-labels')
    if (labels) labels.style.zIndex = '1001'
  }

  onPaneReady(() => {
    void runInitialFitView()
    liftEdgeLabelsAboveNodes()
  })
  watch(() => flowNodes.value.length, (len) => {
    if (len > 0) {
      void runInitialFitView()
      liftEdgeLabelsAboveNodes()
    }
  })

  function resetInitialFit(): void {
    initialFitDone = false
  }

  return {
    editorRootRef,
    editorFitHeightPx,
    editorFitStyle,
    refitEditorFit,
    scheduleEditorRefit,
    setupEditorFitObserver,
    runInitialFitView,
    resetInitialFit,
  }
}
