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
  sidebar_group?: string | null
}

const routes = (manifest as { routes: Record<string, RouteEntry | undefined> }).routes

describe('AdminFeatureFlagsView retirement (FAR-3346)', () => {
  it('redirects the retired /admin/feature-flags path to the admin Features page', () => {
    const legacy = router.getRoutes().find((route) => route.path === '/admin/feature-flags')
    expect(legacy?.redirect).toBe('/admin/features')
  })

  it('replaces the old manifest route with the administration Features page', () => {
    expect(routes['/admin/feature-flags']).toBeUndefined()
    expect(routes['/admin/features']).toMatchObject({
      breadcrumb: 'Features',
      sidebar_group: 'administration',
    })
  })
})
