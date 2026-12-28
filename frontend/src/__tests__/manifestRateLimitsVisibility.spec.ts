import { describe, it, expect } from 'vitest'
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import yaml from 'js-yaml'
import { hydrateManifestMeta } from '../router'
import {
  getNavGroups,
  getVisibleNavGroups,
  isNavItemVisible,
  type NavItem,
  type NavVisibilityContext,
} from '../config/navigation'

const MANIFEST_PATH = resolve(__dirname, '../manifest.yaml')
const ROUTE_PATH = '/settings/rate-limits'

interface ManifestRoute {
  name?: string | null
  visibility?: string | null
  sidebar_group?: string | null
  required_roles?: string[] | null
  [key: string]: unknown
}

interface Manifest {
  routes: Record<string, ManifestRoute>
}

function loadManifest(): Manifest {
  return yaml.load(readFileSync(MANIFEST_PATH, 'utf-8')) as Manifest
}

function navItemFor(path: string): NavItem | undefined {
  for (const group of getNavGroups()) {
    const item = group.items.find((candidate) => candidate.to === path)
    if (item) return item
  }
  return undefined
}

function visibilityContext(overrides: Partial<NavVisibilityContext> = {}): NavVisibilityContext {
  return {
    isSystemAdmin: true,
    userRole: 'admin',
    userPermissions: [],
    devMode: false,
    tierInfoLoaded: true,
    planLoaded: true,
    isEntitlementGranted: () => true,
    isDemoSession: false,
    isFeatureEnabled: () => true,
    ...overrides,
  }
}

describe('Rate Limits route visibility (FAR-550)', () => {
  const manifest = loadManifest()

  it('declares no unreleased visibility gate on the rate limits manifest route', () => {
    const route = manifest.routes[ROUTE_PATH]
    expect(route, `${ROUTE_PATH} must exist in the manifest`).toBeDefined()
    expect(route.visibility).toBeUndefined()
  })

  it('is visible to a system admin in the sidebar with developer mode off', () => {
    const item = navItemFor(ROUTE_PATH)
    if (!item) throw new Error(`${ROUTE_PATH} must contribute a sidebar item`)
    expect(item.visibility).toBeUndefined()
    expect(isNavItemVisible(item, visibilityContext())).toBe(true)
    const visibleItems = getVisibleNavGroups(visibilityContext()).flatMap((group) => group.items)
    expect(visibleItems.some((candidate) => candidate.to === ROUTE_PATH)).toBe(true)
  })

  it('keeps the system admin and admin role gates', () => {
    const item = navItemFor(ROUTE_PATH)
    if (!item) throw new Error(`${ROUTE_PATH} must contribute a sidebar item`)
    const nonSystemAdminItems = getVisibleNavGroups(
      visibilityContext({ isSystemAdmin: false }),
    ).flatMap((group) => group.items)
    expect(nonSystemAdminItems.some((candidate) => candidate.to === ROUTE_PATH)).toBe(false)
    expect(isNavItemVisible(item, visibilityContext({ isSystemAdmin: false, devMode: true }))).toBe(false)
    expect(manifest.routes[ROUTE_PATH].required_roles).toContain('admin')
    expect(isNavItemVisible(item, visibilityContext({ userRole: 'viewer' }))).toBe(false)
  })

  it('hydrates the router route without an unreleased bounce', () => {
    const routeName = manifest.routes[ROUTE_PATH].name
    expect(typeof routeName).toBe('string')
    const route = { name: routeName, meta: {} as Record<string, unknown> }
    hydrateManifestMeta(route as never)
    expect(route.meta.visibility).toBeUndefined()
    expect(route.meta.requiresSystemAdmin).toBe(true)
    expect(route.meta.requiredRoles).toContain('admin')
  })
})
