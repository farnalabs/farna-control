import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { computed, defineComponent, h, ref } from 'vue'
import { flushPromises, mount } from '@vue/test-utils'
import type { FitViewParams } from '@vue-flow/core'
import { usePipelineEditorViewportFit } from '../composables/usePipelineEditorViewportFit'
import type { CanvasNodeProjection } from '../types/pipeline-graph-projection'

function canvasNode(id: string): CanvasNodeProjection {
  return {
    id,
    type: 'agent',
    position: { x: 0, y: 0 },
    data: {
      label: id,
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

function fakeRect(top: number): DOMRect {
  return {
    top,
    left: 0,
    right: 0,
    bottom: top,
    width: 0,
    height: 0,
    x: 0,
    y: top,
    toJSON: () => ({}),
  } as DOMRect
}

function stubRect(el: HTMLElement, top: number) {
  el.getBoundingClientRect = () => fakeRect(top)
}

function setViewport(innerHeight: number, scrollY = 0) {
  Object.defineProperty(window, 'innerHeight', { value: innerHeight, configurable: true, writable: true })
  Object.defineProperty(window, 'scrollY', { value: scrollY, configurable: true, writable: true })
}

function flushMutations(): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, 0))
}

type ViewportFit = ReturnType<typeof usePipelineEditorViewportFit>

const originalInnerHeight = Object.getOwnPropertyDescriptor(window, 'innerHeight')
const originalScrollY = Object.getOwnPropertyDescriptor(window, 'scrollY')

interface HarnessOptions {
  bindRoot?: boolean
}

const mounted: Array<{ unmount: () => void }> = []

let rafCallbacks: FrameRequestCallback[] = []
function runFrames() {
  const callbacks = rafCallbacks.splice(0)
  for (const cb of callbacks) cb(0)
}
function queueFrame(cb: FrameRequestCallback): number {
  rafCallbacks.push(cb)
  return rafCallbacks.length
}

function makeHarness(options: HarnessOptions = {}) {
  const bindRoot = options.bindRoot ?? true
  const flowNodes = ref<CanvasNodeProjection[]>([])
  const displayNodes = computed(() => flowNodes.value)
  const canvasRef = ref<HTMLElement | null>(null)
  const paneReadyHandlers: Array<() => void> = []
  const onPaneReady = (callback: () => void) => {
    paneReadyHandlers.push(callback)
  }
  const fitView = vi.fn(async (_options?: FitViewParams) => true)
  let fit!: ViewportFit

  const Host = defineComponent({
    setup() {
      fit = usePipelineEditorViewportFit({
        fitView,
        onPaneReady,
        flowNodes,
        displayNodes,
        canvasRef,
      })
      return () => h('div', { ref: bindRoot ? fit.editorRootRef : undefined }, [
        h('div', { ref: canvasRef }, [h('div', { class: 'vue-flow__edge-labels' })]),
      ])
    },
  })

  const wrapper = mount(Host)
  mounted.push(wrapper)

  function firePaneReady() {
    const handler = paneReadyHandlers[paneReadyHandlers.length - 1]
    expect(handler).toBeTypeOf('function')
    handler?.()
  }

  return { wrapper, fit, fitView, flowNodes, canvasRef, firePaneReady }
}

// Drive a pending initial fit through its two nested animation frames and the
// resolved fitView promise.
async function settleInitialFit() {
  await flushPromises()
  runFrames()
  runFrames()
  await flushPromises()
}

beforeEach(() => {
  rafCallbacks = []
  vi.stubGlobal('requestAnimationFrame', queueFrame)
})

afterEach(() => {
  while (mounted.length > 0) mounted.pop()?.unmount()
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
  rafCallbacks = []
  document.body.innerHTML = ''
  if (originalInnerHeight) Object.defineProperty(window, 'innerHeight', originalInnerHeight)
  if (originalScrollY) Object.defineProperty(window, 'scrollY', originalScrollY)
})

describe('usePipelineEditorViewportFit — initial fit and edge-label lift', () => {
  it('does nothing while the graph is empty and fits once nodes exist', async () => {
    const { fitView, flowNodes, firePaneReady } = makeHarness()
    await flushPromises()

    // Pane ready with no nodes is the displayNodes.length === 0 guard.
    firePaneReady()
    await flushPromises()
    expect(fitView).not.toHaveBeenCalled()

    flowNodes.value = [canvasNode('a')]
    await settleInitialFit()

    expect(fitView).toHaveBeenCalledTimes(1)
    expect(fitView).toHaveBeenCalledWith({ padding: 0.1 })
  })

  it('latches only on a truthy fit result and keeps retrying until a fit succeeds', async () => {
    const { fitView, flowNodes, firePaneReady } = makeHarness()
    fitView.mockResolvedValueOnce(false)
    await flushPromises()

    flowNodes.value = [canvasNode('a')]
    await settleInitialFit()
    expect(fitView).toHaveBeenCalledTimes(1)

    // The failed attempt left the latch unset, so pane-ready retries and the
    // truthy result latches the guard.
    firePaneReady()
    await settleInitialFit()
    expect(fitView).toHaveBeenCalledTimes(2)

    // A latched guard makes later pane-ready and node changes no-ops.
    firePaneReady()
    await flushPromises()
    runFrames()
    await flushPromises()
    expect(fitView).toHaveBeenCalledTimes(2)

    flowNodes.value = [canvasNode('a'), canvasNode('b')]
    await flushPromises()
    expect(fitView).toHaveBeenCalledTimes(2)

    // A node-count drop to zero is the len > 0 false arm: nothing queued.
    rafCallbacks = []
    flowNodes.value = []
    await flushPromises()
    expect(rafCallbacks).toHaveLength(0)
    expect(fitView).toHaveBeenCalledTimes(2)
  })

  it('warns when fitView rejects and leaves the retry paths armed', async () => {
    const { fitView, flowNodes, firePaneReady } = makeHarness()
    const failure = new Error('viewport missing')
    fitView.mockRejectedValueOnce(failure)
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {})
    await flushPromises()

    flowNodes.value = [canvasNode('a')]
    await settleInitialFit()

    expect(warn).toHaveBeenCalledWith(
      '[PipelineEditorView] initial fitView failed; retry paths remain armed',
      failure,
    )

    firePaneReady()
    await settleInitialFit()
    expect(fitView).toHaveBeenCalledTimes(2)
  })

  it('re-fits a new graph source after resetInitialFit clears the latch', async () => {
    const { fit, fitView, flowNodes, firePaneReady } = makeHarness()
    await flushPromises()
    flowNodes.value = [canvasNode('a')]
    await settleInitialFit()
    expect(fitView).toHaveBeenCalledTimes(1)

    firePaneReady()
    await flushPromises()
    runFrames()
    await flushPromises()
    expect(fitView).toHaveBeenCalledTimes(1)

    fit.resetInitialFit()
    firePaneReady()
    await settleInitialFit()
    expect(fitView).toHaveBeenCalledTimes(2)
  })

  it('fits without waiting on frames when requestAnimationFrame is unavailable', async () => {
    vi.stubGlobal('requestAnimationFrame', undefined)
    const { fitView, flowNodes } = makeHarness()
    await flushPromises()

    flowNodes.value = [canvasNode('a')]
    await flushPromises()
    await flushPromises()

    expect(fitView).toHaveBeenCalledTimes(1)
    expect(rafCallbacks).toHaveLength(0)
  })

  it('lifts the edge label layer above node cards and tolerates a missing layer or canvas', async () => {
    const { canvasRef, firePaneReady } = makeHarness()
    await flushPromises()

    const labels = canvasRef.value?.querySelector<HTMLElement>('.vue-flow__edge-labels')
    expect(labels).toBeTruthy()
    firePaneReady()
    await flushPromises()
    expect(labels?.style.zIndex).toBe('1001')

    labels?.remove()
    expect(() => firePaneReady()).not.toThrow()

    canvasRef.value = null
    expect(() => firePaneReady()).not.toThrow()
  })
})

describe('usePipelineEditorViewportFit — editor fit height', () => {
  it('pins the editor height from its document-relative top and clears it for unusable layouts', async () => {
    const { fit } = makeHarness()
    await flushPromises()
    const root = fit.editorRootRef.value
    expect(root).toBeTruthy()
    if (!root) return

    // The jsdom mount has an all-zero rect (top <= 0): no height is pinned.
    expect(fit.editorFitHeightPx.value).toBeNull()
    expect(fit.editorFitStyle.value).toBeUndefined()

    setViewport(800, 0)
    stubRect(root, 180)
    fit.refitEditorFit()
    expect(fit.editorFitHeightPx.value).toBe(620)
    expect(fit.editorFitStyle.value).toEqual({ height: '620px' })

    // Same layout again: the reactive height is not rewritten.
    fit.refitEditorFit()
    expect(fit.editorFitHeightPx.value).toBe(620)

    // Scroll position is added back so the measurement stays document-relative.
    setViewport(800, 50)
    stubRect(root, 130)
    fit.refitEditorFit()
    expect(fit.editorFitHeightPx.value).toBe(620)

    // A sliver of viewport still yields to the viewport (no 240px floor).
    setViewport(800, 0)
    stubRect(root, 770)
    fit.refitEditorFit()
    expect(fit.editorFitHeightPx.value).toBe(30)

    // Chrome taller than the viewport (available <= 0) falls back to null.
    setViewport(500, 0)
    stubRect(root, 600)
    fit.refitEditorFit()
    expect(fit.editorFitHeightPx.value).toBeNull()
    expect(fit.editorFitStyle.value).toBeUndefined()

    // top <= 0 clears a stale pin instead of leaving it in place.
    fit.editorFitHeightPx.value = 321
    stubRect(root, 0)
    fit.refitEditorFit()
    expect(fit.editorFitHeightPx.value).toBeNull()

    // A null root early-returns without disturbing the pin.
    fit.editorRootRef.value = null
    fit.editorFitHeightPx.value = 800
    fit.refitEditorFit()
    expect(fit.editorFitHeightPx.value).toBe(800)
  })

  it('measures once on mount and coalesces resize requests into one animation frame', async () => {
    setViewport(800, 0)
    const rectSpy = vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockReturnValue(fakeRect(180))
    vi.spyOn(window, 'requestAnimationFrame').mockImplementation(queueFrame)
    const cancel = vi.spyOn(window, 'cancelAnimationFrame').mockImplementation(() => {})
    const { wrapper, fit } = makeHarness()
    await flushPromises()
    expect(fit.editorFitHeightPx.value).toBe(620)

    rectSpy.mockRestore()
    const root = fit.editorRootRef.value
    expect(root).toBeTruthy()
    if (!root) return
    stubRect(root, 200)

    fit.refitEditorFit()
    expect(fit.editorFitHeightPx.value).toBe(600)

    // Two requests before the frame runs coalesce into one callback.
    rafCallbacks = []
    fit.scheduleEditorRefit()
    fit.scheduleEditorRefit()
    expect(rafCallbacks).toHaveLength(1)
    runFrames()
    expect(fit.editorFitHeightPx.value).toBe(600)

    // The resize listener is wired to the same coalesced refit.
    window.dispatchEvent(new Event('resize'))
    expect(rafCallbacks).toHaveLength(1)
    stubRect(root, 300)
    runFrames()
    expect(fit.editorFitHeightPx.value).toBe(500)

    // A pending frame is cancelled and the resize listener removed on unmount.
    fit.scheduleEditorRefit()
    expect(rafCallbacks).toHaveLength(1)
    wrapper.unmount()
    expect(cancel).toHaveBeenCalledWith(1)
    rafCallbacks = []
    window.dispatchEvent(new Event('resize'))
    expect(rafCallbacks).toHaveLength(0)
  })

  it('disconnects the chrome observer on unmount', async () => {
    const observe = vi.spyOn(MutationObserver.prototype, 'observe')
    const disconnect = vi.spyOn(MutationObserver.prototype, 'disconnect')
    const { wrapper, fit } = makeHarness()
    await flushPromises()
    const root = fit.editorRootRef.value
    expect(root).toBeTruthy()
    if (!root) return

    expect(observe).toHaveBeenCalledWith(root.parentElement, {
      childList: true,
      attributes: true,
      attributeFilter: ['class'],
    })
    wrapper.unmount()
    expect(disconnect).toHaveBeenCalledTimes(1)
  })

  it('wires nothing when the editor root is not bound and cleans up empty state', async () => {
    const disconnect = vi.spyOn(MutationObserver.prototype, 'disconnect')
    const cancel = vi.spyOn(window, 'cancelAnimationFrame').mockImplementation(() => {})
    const { wrapper, fit, firePaneReady } = makeHarness({ bindRoot: false })
    await flushPromises()
    // No root ref at mount: refit early-returns and no observer is created.
    expect(fit.editorRootRef.value).toBeNull()
    expect(fit.editorFitHeightPx.value).toBeNull()
    expect(disconnect).not.toHaveBeenCalled()

    wrapper.unmount()
    // No observer and no pending frame: cleanup is a safe no-op.
    expect(disconnect).not.toHaveBeenCalled()
    expect(cancel).not.toHaveBeenCalled()
    firePaneReady()
  })
})

describe('usePipelineEditorViewportFit — chrome observer', () => {
  it('re-fits only for chrome above the editor and observes newly inserted chrome', async () => {
    const { fit } = makeHarness()
    await flushPromises()
    fit.editorRootRef.value = document.createElement('div')
    setViewport(800, 0)
    stubRect(fit.editorRootRef.value, 100)

    const parent = document.createElement('div')
    const banner = document.createElement('div')
    banner.className = 'banner'
    parent.appendChild(banner)
    const syntheticRoot = document.createElement('div')
    parent.appendChild(syntheticRoot)
    document.body.appendChild(parent)

    fit.setupEditorFitObserver(syntheticRoot)
    rafCallbacks = []

    // Chrome attribute mutation: re-fits (m.type is not childList).
    banner.className = 'banner changed'
    await flushMutations()
    expect(rafCallbacks).toHaveLength(1)
    runFrames()

    // Chrome childList mutation inside a sibling: re-fits, not a parent mutation.
    banner.appendChild(document.createElement('i'))
    await flushMutations()
    expect(rafCallbacks).toHaveLength(1)
    runFrames()

    // A new chrome block on the parent re-observes siblings and re-fits.
    parent.appendChild(document.createElement('span'))
    await flushMutations()
    expect(rafCallbacks).toHaveLength(1)
    runFrames()

    // The editor subtree itself is never observed.
    rafCallbacks = []
    syntheticRoot.appendChild(document.createElement('i'))
    await flushMutations()
    expect(rafCallbacks).toHaveLength(0)

    // The editor root removed from the parent: the sibling scan walks to the
    // end without containing the (now detached) root.
    parent.removeChild(syntheticRoot)
    parent.appendChild(document.createElement('b'))
    await flushMutations()
    expect(rafCallbacks).toHaveLength(1)
    runFrames()

    document.body.removeChild(parent)
  })

  it('stops observing chrome siblings at the editor root when it is the first child', async () => {
    const { fit } = makeHarness()
    await flushPromises()

    const parent = document.createElement('div')
    const syntheticRoot = document.createElement('div')
    parent.appendChild(syntheticRoot)
    document.body.appendChild(parent)

    fit.setupEditorFitObserver(syntheticRoot)
    rafCallbacks = []

    // Chrome inserted after the root: parent childList mutation re-fits.
    parent.appendChild(document.createElement('span'))
    await flushMutations()
    expect(rafCallbacks).toHaveLength(1)
    runFrames()

    document.body.removeChild(parent)
  })

  it('tolerates a detached or absent editor root', async () => {
    const { fit } = makeHarness()
    await flushPromises()

    expect(() => fit.setupEditorFitObserver(document.createElement('div'))).not.toThrow()
    expect(() => fit.setupEditorFitObserver(null)).not.toThrow()
  })
})
