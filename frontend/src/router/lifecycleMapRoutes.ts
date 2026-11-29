import type { RouteRecordRaw } from 'vue-router'

/**
 * Lifecycle-map routes (in_dev). Component imports stay lazy so the surface is
 * only bundled when navigated to.
 */
const lifecycleMapRoutes: RouteRecordRaw[] = [
  {
    path: '/lifecycle-maps',
    name: 'lifecycle-maps',
    component: () => import('../views/lifecycle-map/LifecycleMapList.vue'),
    meta: { visibility: 'in_dev' },
  },
  {
    path: '/lifecycle-maps/:id',
    name: 'lifecycle-map-detail',
    component: () => import('../views/lifecycle-map/LifecycleMapView.vue'),
    meta: { visibility: 'in_dev' },
  },
  {
    path: '/lifecycle-maps/:id/editor',
    name: 'lifecycle-map-editor',
    component: () => import('../views/lifecycle-map/LifecycleMapEditorView.vue'),
    meta: { breadcrumb: 'Lifecycle Map Editor', parent: 'lifecycle-maps', visibility: 'in_dev' },
  },
  {
    path: '/lifecycle-maps/new',
    name: 'lifecycle-map-new',
    redirect: '/lifecycle-maps',
    meta: { visibility: 'in_dev' },
  },
]

export default lifecycleMapRoutes
