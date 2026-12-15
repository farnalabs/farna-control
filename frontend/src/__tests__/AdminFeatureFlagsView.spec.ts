import { describe, it, expect, vi } from 'vitest'
import manifest from '../manifest.yaml'

vi.mock('vue-router', async () => {
  const actual = await vi.importActual<typeof import('vue-router')>('vue-router')
  return actual
})

import router from '../router'

interface RouteEntry {
  name?: string
  breadcrumb?: string
  product_map?: string[]
  sidebar_group?: string | null
  sidebar_order?: number | null
}

const routes = (manifest as { routes: Record<string, RouteEntry> }).routes

describe('AdminFeatureFlagsView retirement (FAR-3346)', () => {
  it('maps /admin/features and redirects the retired /admin/feature-flags path', () => {
    const routerRoutes = router.getRoutes()
    expect(routerRoutes.find((route) => route.path === '/admin/feature-flags')?.redirect).toBe('/admin/features')

    const featuresRoute = routerRoutes.find((route) => route.path === '/admin/features')
    expect(featuresRoute).toBeDefined()
    expect(featuresRoute?.name).toBe(routes['/admin/features'].name)
  })

  it('registers the Features page in the product map with a visible ADMINISTRATION sidebar row', () => {
    const entry = routes['/admin/features']
    expect(entry).toBeDefined()
    expect(entry.breadcrumb).toBe('Features')
    expect(entry.product_map).toContain('feat-org')
    expect(entry.sidebar_group).toBe('administration')
    expect(entry.sidebar_order).toBe(25)
    expect(routes['/admin/feature-flags']).toBeUndefined()
  })
})
