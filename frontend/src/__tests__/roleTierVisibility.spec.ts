/**
 * Unit tests for the pure role / tier / visibility decision
 * (`router/roleTierVisibility.ts`).
 *
 * The sibling `routerRoleTierVisibility.spec.ts` pins the same decision through
 * the public `enforceRoleTierVisibility` guard entry point (the behaviour
 * contract). This file pins the extracted module on its own terms: no Pinia, no
 * vue-router, no stores — just facts in, decision out. It is also where the
 * `defer` contract is pinned, because it is what keeps the guard's two network
 * calls lazy.
 */
import { describe, expect, it, vi } from 'vitest'
import {
  decideRoleTierVisibility,
  hiddenSurfaceWarning,
  isHiddenSurface,
  needsPlan,
  roleTierFacts,
  type RoleTierFacts,
  type RoleTierPlanFacts,
} from '../router/roleTierVisibility'

function planFacts(overrides: Partial<RoleTierPlanFacts> = {}): RoleTierPlanFacts {
  return { loaded: true, devMode: false, isDemoSession: false, hasEntitlement: () => true, ...overrides }
}

/** Facts with every input already resolved, so the evaluator cannot defer. */
function facts(overrides: Partial<RoleTierFacts> = {}): RoleTierFacts {
  return {
    meta: undefined,
    isSystemAdmin: false,
    orgRole: undefined,
    hasRequiredPermission: true,
    plan: planFacts(),
    ...overrides,
  }
}

describe('roleTierFacts', () => {
  it('reads an undecodable token as an anonymous, roleless caller with nothing resolved', () => {
    expect(roleTierFacts({}, null)).toEqual({
      meta: {},
      isSystemAdmin: false,
      orgRole: undefined,
      hasRequiredPermission: null,
      plan: null,
    })
  })

  it('reads is_system_admin for truth and carries org_role through untouched', () => {
    expect(roleTierFacts(undefined, { is_system_admin: 'yes', org_role: 7 })).toMatchObject({
      isSystemAdmin: true,
      orgRole: 7,
    })
    expect(roleTierFacts(undefined, { is_system_admin: false })).toMatchObject({
      isSystemAdmin: false,
    })
  })
})

describe('needsPlan', () => {
  it('needs the plan for an entitlement gate', () => {
    expect(needsPlan({ requiredEntitlement: 'identity' })).toBe(true)
  })

  it.each(['unreleased'] as const)('needs the plan for an %s surface', (visibility) => {
    expect(needsPlan({ visibility })).toBe(true)
  })

  it.each([undefined, {}, { visibility: 'public' as const }, { visibility: 'public_preview' as const }])(
    'does not need the plan for %o',
    (meta) => {
      expect(needsPlan(meta)).toBe(false)
    },
  )

  it('treats a falsy entitlement as no gate — the shipped Boolean() semantics', () => {
    // Pinned deliberately: `Boolean(meta.requiredEntitlement)` is what the
    // guard has always used, so `''` does not trigger a plan fetch on its own.
    expect(needsPlan({ requiredEntitlement: '' })).toBe(false)
    expect(needsPlan({ requiredEntitlement: '', visibility: 'unreleased' })).toBe(true)
  })
})

describe('isHiddenSurface', () => {
  it.each(['unreleased'] as const)('recognises %s', (visibility) => {
    expect(isHiddenSurface({ visibility })).toBe(true)
  })

  it.each([undefined, {}, { visibility: 'public' as const }, { visibility: 'public_preview' as const }])(
    'rejects %o',
    (meta) => {
      expect(isHiddenSurface(meta)).toBe(false)
    },
  )
})

describe('hiddenSurfaceWarning', () => {
  it('names the route, the visibility and the cause, exactly as the guard logged it', () => {
    expect(hiddenSurfaceWarning('runs-diff', 'unreleased')).toBe(
      '[router] runs-diff is an unreleased surface and dev mode is off; redirecting to the dashboard',
    )
    expect(hiddenSurfaceWarning(undefined, undefined)).toBe(
      '[router] undefined is an undefined surface and dev mode is off; redirecting to the dashboard',
    )
  })
})

describe('defer contract — the two asynchronous inputs are requested in gate order', () => {
  it('asks for permissions first, then the plan, then decides', () => {
    const initial = roleTierFacts({ requiredEntitlement: 'identity' }, { org_role: 'admin' })
    expect(decideRoleTierVisibility(initial)).toEqual({ outcome: 'defer', needs: 'permissions' })

    const withPermissions = { ...initial, hasRequiredPermission: true }
    expect(decideRoleTierVisibility(withPermissions)).toEqual({ outcome: 'defer', needs: 'plan' })

    const withPlan = { ...withPermissions, plan: planFacts({ hasEntitlement: () => false }) }
    expect(decideRoleTierVisibility(withPlan)).toEqual({
      outcome: 'locked',
      reason: 'entitlement',
    })
  })

  it('never defers for permissions when an instance-admin gate already refused', () => {
    // This is what keeps the permission fetch lazy: the refusal is decided from
    // token claims alone.
    expect(decideRoleTierVisibility(roleTierFacts({ requiresSystemAdmin: true }, null))).toEqual({
      outcome: 'locked',
      reason: 'system_admin',
    })
  })

  it('never defers for the plan when the permission gate already refused', () => {
    const denied = { ...roleTierFacts({ requiredEntitlement: 'identity' }, null), hasRequiredPermission: false }
    expect(decideRoleTierVisibility(denied)).toEqual({
      outcome: 'dashboard',
      reason: 'permissions',
    })
  })

  it('never defers for the plan when no gate reads it', () => {
    expect(decideRoleTierVisibility({ ...roleTierFacts({}, null), hasRequiredPermission: true })).toEqual({
      outcome: 'allow',
    })
  })

  it('cannot defer on an input it has already been given', () => {
    const resolved = facts({ meta: { requiredEntitlement: 'identity' } })
    expect(decideRoleTierVisibility(resolved).outcome).not.toBe('defer')
  })
})

describe('decideRoleTierVisibility — the decision table', () => {
  it('allows an ungated route for an anonymous caller', () => {
    expect(decideRoleTierVisibility(facts({ hasRequiredPermission: true }))).toEqual({
      outcome: 'allow',
    })
  })

  it('gates a requiresSystemAdmin route on is_system_admin alone', () => {
    expect(
      decideRoleTierVisibility(facts({ meta: { requiresSystemAdmin: true }, isSystemAdmin: true })),
    ).toEqual({ outcome: 'allow' })
    expect(
      decideRoleTierVisibility(facts({ meta: { requiresSystemAdmin: true }, isSystemAdmin: false })),
    ).toEqual({ outcome: 'locked', reason: 'system_admin' })
  })

  it('refuses on permissions with the dashboard bounce', () => {
    expect(decideRoleTierVisibility(facts({ hasRequiredPermission: false }))).toEqual({
      outcome: 'dashboard',
      reason: 'permissions',
    })
  })

  it('admits a matching any-of role', () => {
    expect(
      decideRoleTierVisibility(
        facts({ meta: { requiredRoles: ['operator', 'admin'] }, orgRole: 'operator' }),
      ),
    ).toEqual({ outcome: 'allow' })
  })

  it.each([undefined, null, 7, 'viewer'])('refuses org_role %o against ["admin"]', (orgRole) => {
    expect(decideRoleTierVisibility(facts({ meta: { requiredRoles: ['admin'] }, orgRole }))).toEqual({
      outcome: 'locked',
      reason: 'role',
    })
  })

  it('admits a licensed org', () => {
    expect(
      decideRoleTierVisibility(facts({ meta: { requiredEntitlement: 'identity' } })),
    ).toEqual({ outcome: 'allow' })
  })

  it('refuses an unlicensed org once the plan is KNOWN', () => {
    expect(
      decideRoleTierVisibility(
        facts({
          meta: { requiredEntitlement: 'identity' },
          plan: planFacts({ loaded: true, hasEntitlement: () => false }),
        }),
      ),
    ).toEqual({ outcome: 'locked', reason: 'entitlement' })
  })

  it('fails open while the plan is UNKNOWN, without consulting the entitlement', () => {
    const hasEntitlement = vi.fn(() => false)
    expect(
      decideRoleTierVisibility(
        facts({
          meta: { requiredEntitlement: 'identity' },
          plan: planFacts({ loaded: false, hasEntitlement }),
        }),
      ),
    ).toEqual({ outcome: 'allow' })
    expect(hasEntitlement).not.toHaveBeenCalled()
  })

  it.each(['unreleased'] as const)(
    'bounces an %s surface when dev mode is off',
    (visibility) => {
      expect(decideRoleTierVisibility(facts({ meta: { visibility } }))).toEqual({
        outcome: 'dashboard',
        reason: 'hidden_surface',
      })
    },
  )

  it.each(['unreleased'] as const)('admits an %s surface in dev mode', (visibility) => {
    expect(
      decideRoleTierVisibility(facts({ meta: { visibility }, plan: planFacts({ devMode: true }) })),
    ).toEqual({ outcome: 'allow' })
  })

  it.each(['unreleased'] as const)(
    'bounces an %s surface in a demo session even when dev mode is on',
    (visibility) => {
      expect(
        decideRoleTierVisibility(
          facts({ meta: { visibility }, plan: planFacts({ devMode: true, isDemoSession: true }) }),
        ),
      ).toEqual({ outcome: 'dashboard', reason: 'hidden_surface' })
    },
  )

  it('prefers the entitlement lock over the hidden-surface bounce', () => {
    expect(
      decideRoleTierVisibility(
        facts({
          meta: { requiredEntitlement: 'identity', visibility: 'unreleased' },
          plan: planFacts({ devMode: false, hasEntitlement: () => false }),
        }),
      ),
    ).toEqual({ outcome: 'locked', reason: 'entitlement' })
  })

  it('is pure: the same facts always decide the same way and are never mutated', () => {
    const input = facts({
      meta: { requiresSystemAdmin: true, requiredRoles: ['admin'] },
      orgRole: 'viewer',
    })
    const snapshot = JSON.stringify(input)
    const first = decideRoleTierVisibility(input)
    const second = decideRoleTierVisibility(input)
    expect(first).toEqual(second)
    expect(JSON.stringify(input)).toBe(snapshot)
  })
})
