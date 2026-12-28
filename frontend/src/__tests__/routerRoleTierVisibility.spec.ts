/**
 * Characterisation of the role / tier / visibility decision the router guard
 * makes (`enforceRoleTierVisibility`).
 *
 * This file exists to PIN the shipped decision table before that logic is moved
 * out of `router/index.ts` into `router/roleTierVisibility.ts`, and to keep
 * pinning it afterwards: every case below drives the public
 * `enforceRoleTierVisibility` entry point — the one the navigation guard calls —
 * so a refactor that changes any precedence, any redirect target, or any
 * unknown-state behaviour fails here even if the new module's own tests agree
 * with the new implementation. The same file is the evidence that the
 * extraction preserved behaviour: the identical assertions passed against the
 * pre-extraction implementation.
 *
 * The decision inputs, exhausted below:
 *   - token claims (anonymous / org_role / is_system_admin)
 *   - route meta (requiresSystemAdmin, requiredRoles, requiredPermissions,
 *     requiredEntitlement, visibility)
 *   - resolved permissions (held / not held)
 *   - plan knowledge (loaded / unknown, entitlement granted / refused, devMode)
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { RouteLocationNormalized, RouteMeta } from 'vue-router'

const { decodeJwtPayload, usePlanStore } = vi.hoisted(() => ({
  decodeJwtPayload: vi.fn(),
  usePlanStore: vi.fn(),
}))

vi.mock('../lib/jwt', () => ({ decodeJwtPayload }))
vi.mock('../stores/planStore', () => ({ usePlanStore }))

import { enforceRoleTierVisibility, type LockedRouteTarget } from '../router'
import { setDemoSession } from '../lib/api/auth'

const ROUTE_PATH = '/probe-route'

/** A navigation target shaped like the ones the guard receives. */
function routeOf(meta: RouteMeta = {}, name = 'probe-route'): RouteLocationNormalized {
  return {
    name,
    path: ROUTE_PATH,
    fullPath: ROUTE_PATH,
    query: {},
    hash: '',
    params: {},
    redirectedFrom: undefined,
    matched: [],
    meta,
  }
}

/** The locked-page target for this probe route, carrying the given query. */
function lockedWith(query: Record<string, string>): LockedRouteTarget {
  return { path: '/locked', query: { from: ROUTE_PATH, ...query } }
}

const planStore = {
  loaded: true,
  features: {} as Record<string, unknown>,
  devMode: false,
  userPermissions: [] as string[],
  hasEntitlement: vi.fn((_entitlement: string) => true),
  featureEnabled: vi.fn((_flag: string) => false),
  fetchPlan: vi.fn(async () => {}),
  fetchPermissions: vi.fn(async () => {}),
}

beforeEach(() => {
  vi.clearAllMocks()
  setDemoSession(false)
  planStore.loaded = true
  planStore.features = {}
  planStore.devMode = false
  planStore.userPermissions = []
  planStore.hasEntitlement.mockReturnValue(true)
  planStore.fetchPlan.mockImplementation(async () => {})
  planStore.fetchPermissions.mockImplementation(async () => {})
  usePlanStore.mockReturnValue(planStore)
  decodeJwtPayload.mockReturnValue(null)
})

afterEach(() => {
  setDemoSession(false)
})

describe('gate precedence — each refusal wins in guard order', () => {
  it('refuses a non-system-admin before looking at permissions', async () => {
    // The route is BOTH instance-admin gated and permission gated, and the
    // caller holds neither. The system-admin refusal is the one that is shown.
    decodeJwtPayload.mockReturnValue({ is_system_admin: false })
    planStore.userPermissions = []

    const result = await enforceRoleTierVisibility(
      routeOf({
        requiresSystemAdmin: true,
        requiredPermissions: ['admin.audit.read'],
      }),
      'tok',
    )

    expect(result).toEqual(lockedWith({ reason: 'system_admin' }))
    // The system-admin refusal short-circuits: no permission fetch is issued.
    expect(planStore.fetchPermissions).not.toHaveBeenCalled()
  })

  it('refuses on permissions before looking at the role', async () => {
    decodeJwtPayload.mockReturnValue({ org_role: 'viewer' })
    planStore.userPermissions = []

    const result = await enforceRoleTierVisibility(
      routeOf({ requiredPermissions: ['check.definition.create'], requiredRoles: ['admin'] }),
      'tok',
    )

    // A permission refusal keeps the silent Dashboard bounce (FAR-2688).
    expect(result).toEqual({ name: 'dashboard' })
  })

  it('refuses on permissions before looking at the entitlement', async () => {
    decodeJwtPayload.mockReturnValue({ org_role: 'admin' })
    planStore.userPermissions = []
    planStore.hasEntitlement.mockReturnValue(false)

    const result = await enforceRoleTierVisibility(
      routeOf({ requiredPermissions: ['feedback.list'], requiredEntitlement: 'identity' }),
      'tok',
    )

    expect(result).toEqual({ name: 'dashboard' })
    // The plan was never consulted: permissions refuse first.
    expect(planStore.hasEntitlement).not.toHaveBeenCalled()
  })

  it('refuses on the role before looking at the entitlement', async () => {
    decodeJwtPayload.mockReturnValue({ org_role: 'viewer' })
    planStore.hasEntitlement.mockReturnValue(false)

    const result = await enforceRoleTierVisibility(
      routeOf({ requiredRoles: ['admin'], requiredEntitlement: 'identity' }),
      'tok',
    )

    expect(result).toEqual(lockedWith({ entitlement: 'identity', role: 'admin', reason: 'role' }))
    expect(planStore.hasEntitlement).not.toHaveBeenCalled()
  })

  it('refuses on the entitlement before the hidden-surface check', async () => {
    decodeJwtPayload.mockReturnValue({ org_role: 'admin' })
    planStore.hasEntitlement.mockReturnValue(false)
    planStore.devMode = false

    const result = await enforceRoleTierVisibility(
      routeOf({ requiredEntitlement: 'identity', visibility: 'unreleased' }),
      'tok',
    )

    // An entitlement lock, not the dev-mode Dashboard bounce: a licence upgrade
    // is the fix, and saying "dev mode is off" would be the wrong reason.
    expect(result).toEqual(lockedWith({ entitlement: 'identity', reason: 'entitlement' }))
  })

  it('still enforces the role for a caller who IS a system admin', async () => {
    decodeJwtPayload.mockReturnValue({ is_system_admin: true, org_role: 'member' })

    const result = await enforceRoleTierVisibility(
      routeOf({ requiresSystemAdmin: true, requiredRoles: ['admin'] }),
      'tok',
    )

    expect(result).toEqual(lockedWith({ role: 'admin', reason: 'role' }))
  })
})

describe('unknown and anonymous states', () => {
  it('allows a route with no gate at all when the token cannot be decoded', async () => {
    decodeJwtPayload.mockReturnValue(null)

    await expect(enforceRoleTierVisibility(routeOf(), 'tok')).resolves.toBe(true)
  })

  it('treats an undecodable token as not a system admin', async () => {
    decodeJwtPayload.mockReturnValue(null)

    const result = await enforceRoleTierVisibility(
      routeOf({ requiresSystemAdmin: true }),
      'tok',
    )

    expect(result).toEqual(lockedWith({ reason: 'system_admin' }))
  })

  it('treats an undecodable token as holding no role', async () => {
    decodeJwtPayload.mockReturnValue(null)

    const result = await enforceRoleTierVisibility(
      routeOf({ requiredRoles: ['admin'] }),
      'tok',
    )

    expect(result).toEqual(lockedWith({ role: 'admin', reason: 'role' }))
  })

  it('refuses a non-string org_role even when it is present', async () => {
    decodeJwtPayload.mockReturnValue({ org_role: 7 })

    const result = await enforceRoleTierVisibility(
      routeOf({ requiredRoles: ['admin'] }),
      'tok',
    )

    expect(result).toEqual(lockedWith({ role: 'admin', reason: 'role' }))
  })

  it('does not treat a present org_role as a match when the route declares no roles', async () => {
    decodeJwtPayload.mockReturnValue({ org_role: 'viewer' })

    await expect(enforceRoleTierVisibility(routeOf(), 'tok')).resolves.toBe(true)
  })
})

describe('permissions', () => {
  it('does not fetch permissions for a route that declares none', async () => {
    decodeJwtPayload.mockReturnValue({})

    await expect(enforceRoleTierVisibility(routeOf(), 'tok')).resolves.toBe(true)
    expect(planStore.fetchPermissions).not.toHaveBeenCalled()
  })

  it('admits the caller when any one declared permission is held', async () => {
    decodeJwtPayload.mockReturnValue({ org_role: 'admin' })
    planStore.userPermissions = ['other.permission', 'check.definition.update']

    const result = await enforceRoleTierVisibility(
      routeOf({ requiredPermissions: ['check.definition.create', 'check.definition.update'] }),
      'tok',
    )

    expect(result).toBe(true)
    expect(planStore.fetchPermissions).toHaveBeenCalledTimes(1)
  })

  it('refuses the caller when none of the declared permissions is held', async () => {
    decodeJwtPayload.mockReturnValue({ org_role: 'admin' })
    planStore.userPermissions = ['check.list']

    const result = await enforceRoleTierVisibility(
      routeOf({ requiredPermissions: ['check.definition.create', 'check.definition.update'] }),
      'tok',
    )

    expect(result).toEqual({ name: 'dashboard' })
  })

  it('admits an empty permission declaration without fetching', async () => {
    decodeJwtPayload.mockReturnValue({})

    await expect(
      enforceRoleTierVisibility(routeOf({ requiredPermissions: [] }), 'tok'),
    ).resolves.toBe(true)
    expect(planStore.fetchPermissions).not.toHaveBeenCalled()
  })
})

describe('roles', () => {
  it('does not enforce an empty role list', async () => {
    decodeJwtPayload.mockReturnValue({ org_role: 'viewer' })

    await expect(enforceRoleTierVisibility(routeOf({ requiredRoles: [] }), 'tok')).resolves.toBe(
      true,
    )
  })

  it('admits a caller matching the second entry of an any-of list', async () => {
    decodeJwtPayload.mockReturnValue({ org_role: 'operator' })

    await expect(
      enforceRoleTierVisibility(routeOf({ requiredRoles: ['admin', 'operator'] }), 'tok'),
    ).resolves.toBe(true)
  })

  it('carries every required role on the locked page, in declaration order', async () => {
    decodeJwtPayload.mockReturnValue({ org_role: 'viewer' })

    const result = await enforceRoleTierVisibility(
      routeOf({ requiredRoles: ['operator', 'admin'] }),
      'tok',
    )

    expect(result).toEqual(lockedWith({ role: 'operator,admin', reason: 'role' }))
  })
})

describe('entitlement and plan knowledge', () => {
  it('admits a licensed org', async () => {
    decodeJwtPayload.mockReturnValue({ org_role: 'admin' })
    planStore.hasEntitlement.mockReturnValue(true)

    await expect(
      enforceRoleTierVisibility(routeOf({ requiredEntitlement: 'identity' }), 'tok'),
    ).resolves.toBe(true)
  })

  it('refuses an unlicensed org once the plan is known — even an empty flag map', async () => {
    decodeJwtPayload.mockReturnValue({ org_role: 'admin' })
    planStore.loaded = true
    planStore.features = {}
    planStore.hasEntitlement.mockReturnValue(false)

    const result = await enforceRoleTierVisibility(
      routeOf({ requiredEntitlement: 'identity' }),
      'tok',
    )

    expect(result).toEqual(lockedWith({ entitlement: 'identity', reason: 'entitlement' }))
  })

  it('fails OPEN while the plan is unknown (no server payload ever applied)', async () => {
    decodeJwtPayload.mockReturnValue({ org_role: 'admin' })
    planStore.loaded = false
    planStore.hasEntitlement.mockReturnValue(false) // would lock if consulted

    const result = await enforceRoleTierVisibility(
      routeOf({ requiredEntitlement: 'identity' }),
      'tok',
    )

    expect(planStore.fetchPlan).toHaveBeenCalledTimes(1)
    expect(result).toBe(true)
    expect(planStore.hasEntitlement).not.toHaveBeenCalled()
  })

  it('decides on the plan that the guard itself fetched (loaded flips during the guard)', async () => {
    decodeJwtPayload.mockReturnValue({ org_role: 'admin' })
    planStore.loaded = false
    planStore.hasEntitlement.mockReturnValue(false)
    planStore.fetchPlan.mockImplementation(async () => {
      planStore.loaded = true
    })

    const result = await enforceRoleTierVisibility(
      routeOf({ requiredEntitlement: 'identity' }),
      'tok',
    )

    expect(planStore.fetchPlan).toHaveBeenCalledTimes(1)
    expect(result).toEqual(lockedWith({ entitlement: 'identity', reason: 'entitlement' }))
  })

  it('does not fetch the plan for an ungated route', async () => {
    decodeJwtPayload.mockReturnValue({ org_role: 'admin' })

    await expect(enforceRoleTierVisibility(routeOf(), 'tok')).resolves.toBe(true)
    expect(planStore.fetchPlan).not.toHaveBeenCalled()
    expect(usePlanStore).not.toHaveBeenCalled()
  })

  it('does not fetch an already-loaded plan', async () => {
    decodeJwtPayload.mockReturnValue({ org_role: 'admin' })
    planStore.loaded = true

    await expect(
      enforceRoleTierVisibility(routeOf({ requiredEntitlement: 'identity' }), 'tok'),
    ).resolves.toBe(true)
    expect(planStore.fetchPlan).not.toHaveBeenCalled()
  })
})

describe('hidden surfaces (visibility + dev mode)', () => {
  it.each(['unreleased'] as const)(
    'bounces an %s surface to the dashboard when dev mode is off, and says why',
    async (visibility) => {
      const warn = vi.spyOn(console, 'warn').mockImplementation(() => {})
      decodeJwtPayload.mockReturnValue({ org_role: 'admin' })
      planStore.devMode = false

      const result = await enforceRoleTierVisibility(routeOf({ visibility }), 'tok')

      expect(result).toEqual({ name: 'dashboard' })
      expect(warn).toHaveBeenCalledWith(
        `[router] probe-route is an ${visibility} surface and dev mode is off; redirecting to the dashboard`,
      )
      warn.mockRestore()
    },
  )

  it.each(['unreleased'] as const)(
    'admits an %s surface when dev mode is on',
    async (visibility) => {
      decodeJwtPayload.mockReturnValue({ org_role: 'admin' })
      planStore.devMode = true

      await expect(enforceRoleTierVisibility(routeOf({ visibility }), 'tok')).resolves.toBe(true)
    },
  )

  it('bounces an unreleased surface for a demo session even when dev mode is on, and says why', async () => {
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {})
    decodeJwtPayload.mockReturnValue({ org_role: 'admin' })
    planStore.devMode = true
    setDemoSession(true)

    const result = await enforceRoleTierVisibility(routeOf({ visibility: 'unreleased' }), 'tok')

    expect(result).toEqual({ name: 'dashboard' })
    expect(warn).toHaveBeenCalledWith(
      '[router] probe-route is an unreleased surface and is hidden in a demo session; redirecting to the dashboard',
    )
    warn.mockRestore()
  })

  it('does not warn when the surface is admitted', async () => {
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {})
    decodeJwtPayload.mockReturnValue({ org_role: 'admin' })
    planStore.devMode = true

    await enforceRoleTierVisibility(routeOf({ visibility: 'unreleased' }), 'tok')

    expect(warn).not.toHaveBeenCalled()
    warn.mockRestore()
  })

  it.each(['public', 'public_preview'] as const)(
    'does not consult the plan for a %s surface',
    async (visibility) => {
      decodeJwtPayload.mockReturnValue({ org_role: 'admin' })

      await expect(enforceRoleTierVisibility(routeOf({ visibility }), 'tok')).resolves.toBe(true)
      expect(planStore.fetchPlan).not.toHaveBeenCalled()
      expect(usePlanStore).not.toHaveBeenCalled()
    },
  )
})
