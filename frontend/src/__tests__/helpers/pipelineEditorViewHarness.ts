/**
 * Shared router, route stub and mount host for the PipelineEditorView specs.
 *
 * The coverage, branch, worst-case and mobile-fit sweeps each carried a copy of
 * this router and mount host. The module doubles live in
 * ./pipelineEditorViewApi (they must be loadable from a hoisted `vi.mock`
 * factory); the `beforeEach` bodies stay in the specs because they differ: the
 * coverage/branch sweeps stub the folder lookups inside each describe, and the
 * mobile-fit sweep also drives requestAnimationFrame.
 */
import { mount } from '@vue/test-utils'
import { createRouter, createWebHistory, useRoute } from 'vue-router'
import { createPinia, setActivePinia } from 'pinia'

import PipelineEditorView from '../../views/PipelineEditorView.vue'
import { usePlanStore } from '../../stores/planStore'

/** The router every sweep mounts the view against. */
export const pipelineEditorRouter = createRouter({
  history: createWebHistory(),
  routes: [
    { path: '/pipelines/:id/editor', name: 'pipeline-editor', component: PipelineEditorView },
    { path: '/runs/:id', name: 'run-detail', component: { template: '<div />' } },
    { path: '/library', name: 'library', component: { template: '<div />' } },
  ],
})

/** Point the shared route stub at the pipeline under test. */
export function setPipelineEditorRoute() {
  const route = useRoute() as unknown as { params: Record<string, string> }
  route.params = { id: 'test-pipeline-id' }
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

/** Mount the editor on a fresh Pinia with the plan tier/features the sweeps expect. */
export function mountPipelineEditor(options: {
  attachTo?: HTMLElement
  features?: Record<string, boolean>
} = {}) {
  const pinia = createPinia()
  setActivePinia(pinia)
  const store = usePlanStore()
  store.currentTier = 'team'
  store.features = options.features ?? { pipeline_delete: true }
  return mount(PipelineEditorView, {
    attachTo: options.attachTo,
    global: {
      plugins: [pinia, pipelineEditorRouter],
      stubs: {
        VueFlow: { template: '<div><slot /></div>' },
        Background: true,
        Controls: true,
      },
    },
  })
}
