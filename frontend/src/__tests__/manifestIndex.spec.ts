/**
 * FAR-2943 - module-init branch coverage for the manifest lookup tables.
 *
 * `manifestRouteGateBranches.spec.ts` already drives the module with a crafted
 * manifest that has a null entry and a nameless entry, but it does so through
 * the router. This spec exercises the index construction directly so the file
 * carries its own coverage: the `?? {}` fallbacks taken when a manifest omits
 * `routes` or `sidebar_groups` entirely, and each arm of the loop that fills
 * the three lookup maps (a null entry, an entry with no name, and a named
 * entry).
 */
import { describe, it, expect, vi, afterEach } from 'vitest'

afterEach(() => {
  vi.doUnmock('@/manifest.yaml')
  vi.resetModules()
})

type MockEntry = Record<string, unknown>

/** A manifest route entry carrying every field the interface requires. */
function entry(over: MockEntry = {}): MockEntry {
  return {
    breadcrumb: 'Breadcrumb',
    parent: null,
    testid: 'some-testid',
    required_roles: null,
    required_entitlement: null,
    required_permissions: null,
    feature_flag: null,
    ...over,
  }
}

/** Load a fresh copy of the module against a crafted manifest. */
async function loadWith(mocked: Record<string, unknown>) {
  vi.resetModules()
  vi.doMock('@/manifest.yaml', () => ({ default: mocked }))
  return import('../router/manifestIndex')
}

describe('manifestIndex - manifest without route or sidebar sections', () => {
  it('falls back to empty registries when routes and sidebar_groups are absent', async () => {
    const module = await loadWith({})

    expect(module.manifestRoutes).toEqual({})
    expect(module.manifestSidebarGroups).toEqual({})
    expect(module.manifestByName.size).toBe(0)
    expect(module.manifestByPath.size).toBe(0)
    expect(module.manifestPathToName.size).toBe(0)
  })

  it('tolerates a manifest that parses to null', async () => {
    const module = await loadWith(null as unknown as Record<string, unknown>)

    expect(module.manifestRoutes).toEqual({})
    expect(module.manifestSidebarGroups).toEqual({})
    expect(module.manifestByPath.size).toBe(0)
  })
})

describe('manifestIndex - index construction', () => {
  it('indexes named routes by path and name, and skips null and nameless entries', async () => {
    const module = await loadWith({
      routes: {
        '/null-entry': null,
        '/library': entry({ name: 'library', breadcrumb: 'Library' }),
        '/nameless': entry({ breadcrumb: 'Nameless' }),
      },
    })

    // Every real entry is reachable by path, whatever its name.
    expect(module.manifestByPath.size).toBe(2)
    expect(module.manifestByPath.has('/null-entry')).toBe(false)
    expect(module.manifestByPath.get('/library')?.breadcrumb).toBe('Library')
    expect(module.manifestByPath.get('/library')?.path).toBe('/library')
    expect(module.manifestByPath.get('/nameless')?.breadcrumb).toBe('Nameless')

    // Only named entries populate the name -> entry and path -> name maps.
    expect(module.manifestByName.size).toBe(1)
    expect(module.manifestByName.get('library')?.path).toBe('/library')
    expect(module.manifestPathToName.get('/library')).toBe('library')
    expect(module.manifestPathToName.has('/nameless')).toBe(false)
  })

  it('keeps the route indices when sidebar_groups is absent', async () => {
    const module = await loadWith({
      routes: { '/library': entry({ name: 'library' }) },
    })

    expect(module.manifestRoutes).toEqual({ '/library': expect.objectContaining({ name: 'library' }) })
    expect(module.manifestSidebarGroups).toEqual({})
    expect(module.manifestByName.size).toBe(1)
    expect(module.manifestPathToName.get('/library')).toBe('library')
  })

  it('keeps sidebar_groups when routes is absent', async () => {
    const groups = { sg_admin: { system_admin_only: true } }
    const module = await loadWith({ sidebar_groups: groups })

    expect(module.manifestRoutes).toEqual({})
    expect(module.manifestSidebarGroups).toEqual(groups)
    expect(module.manifestByName.size).toBe(0)
    expect(module.manifestByPath.size).toBe(0)
    expect(module.manifestPathToName.size).toBe(0)
  })
})
