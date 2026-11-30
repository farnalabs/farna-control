/**
 * Shared router, route stub and mount host for the PipelineEditorView specs.
 *
 * Every PipelineEditorView spec carried its own copy of this router and mount
 * host. The module doubles live in ./pipelineEditorViewApi (they must be
 * loadable from a hoisted `vi.mock` factory); the `beforeEach` bodies stay in
 * the specs because they differ: the sweeps stub the folder lookups inside each
 * describe, the mobile-fit sweep also drives requestAnimationFrame, and a few
 * specs seed a route/API fixture before every mount.
 */
import { mount } from '@vue/test-utils'
import { createRouter, createWebHistory, useRoute } from 'vue-router'
import { createPinia, setActivePinia } from 'pinia'

import PipelineEditorView from '../../views/PipelineEditorView.vue'
import { usePlanStore } from '../../stores/planStore'

/** The router every spec mounts the view against. */
export const pipelineEditorRouter = createRouter({
  history: createWebHistory(),
  routes: [
    { path: '/pipelines/:id/editor', name: 'pipeline-editor', component: PipelineEditorView },
    { path: '/runs/:id', name: 'run-detail', component: { template: '<div />' } },
    { path: '/library', name: 'library', component: { template: '<div />' } },
  ],
})

/**
 * Point the shared route stub at the pipeline under test. The query is left
 * alone unless one is passed — a spec that drives compare/historic mode seeds
 * it first and must not have it cleared underneath it.
 */
export function setPipelineEditorRoute(options: { query?: Record<string, string> } = {}) {
  const route = useRoute() as unknown as {
    params: Record<string, string>
    query: Record<string, string>
  }
  route.params = { id: 'test-pipeline-id' }
  if (options.query) route.query = options.query
}

/** The geometry Vue Flow hands an edge slot. These stubs call the slot by name;
 *  PipelineEditorViewEdgeRendering.spec.ts proves the real Vue Flow picks it. */
export const EDGE_GEOMETRY = {
  id: 'edge-1',
  sourceX: 0,
  sourceY: 0,
  targetX: 0,
  targetY: 100,
  sourcePosition: 'bottom',
  targetPosition: 'top',
}

/**
 * Mount the editor on a fresh Pinia.
 *
 * Defaults match the common case (team tier, `pipeline_delete` on); a spec that
 * wants the plan store's own defaults passes `tier: null` / `features: null`,
 * and one that mounts the REAL @vue-flow/core passes `stubs: { VueFlow: false }`
 * (a `false` stub opts out of the default for that component only).
 */
export function mountPipelineEditor(
  options: {
    attachTo?: HTMLElement
    /** Plan tier written to the fresh store; `null` leaves the store's default. */
    tier?: string | null
    /** Plan features written to the fresh store; `null` leaves the store's default. */
    features?: Record<string, boolean> | null
    /** Extra stubs merged over the VueFlow/Background/Controls defaults. */
    stubs?: Record<string, unknown>
  } = {},
) {
  const pinia = createPinia()
  setActivePinia(pinia)
  const store = usePlanStore()
  if (options.tier !== null) store.currentTier = options.tier ?? 'team'
  if (options.features !== null) store.features = options.features ?? { pipeline_delete: true }
  return mount(PipelineEditorView, {
    attachTo: options.attachTo,
    global: {
      plugins: [pinia, pipelineEditorRouter],
      stubs: {
        VueFlow: { template: '<div><slot /></div>' },
        Background: true,
        Controls: true,
        ...options.stubs,
      },
    },
  })
}
