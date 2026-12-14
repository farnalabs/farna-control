/**
 * FAR-3296 — a nav row must declare the gate its endpoints enforce.
 *
 * `/admin/housekeeping` was listed in the SYSTEM sidebar group with no gate of
 * its own. The group supplies the instance-admin half (`is_system_admin`), but
 * every housekeeping endpoint ALSO requires an org-ROLE floor —
 * `require_permission("housekeeping.manage")` resolves to `admin` in
 * `backend/src/farna/auth/permissions.py`, beside
 * `require_system_permission("housekeeping.manage")` in
 * `backend/src/farna/api/routes/admin_housekeeping.py`. So a system admin whose
 * live org role is below admin was shown a row that every request answers 403
 * to, and an org admin without the claim saw the row (in older layouts) for a
 * page it can never load.
 *
 * This spec closes the class, not just the row:
 *
 * - the audited surface's declared roles are DERIVED from the backend
 *   permission registry (the file is read here, so the two cannot drift), and
 * - every route in a `system_admin_only` sidebar group is driven through the
 *   real nav filter and must render as a system-admin-gated row.
 *
 * It reads the REAL manifest (no mock) so a gate dropped from the YAML fails
 * here, and drives the REAL `getVisibleNavGroups` / `nonTierRefusal`, so a gate
 * the nav ignores also fails here.
 */
import { describe, it, expect } from 'vitest'
import { readFileSync } from 'node:fs'
import { resolve as resolvePath } from 'node:path'
import manifest from '../manifest.yaml'
import { getVisibleNavGroups, nonTierRefusal } from '../config/navigation'
import type { NavItem, NavVisibilityContext } from '../config/navigation'

interface ManifestRouteEntry {
  name?: string
  type?: string
  sidebar_group?: string | null
  sidebar_order?: number | null
  required_roles?: string[] | null
  required_permissions?: string[] | null
  required_entitlement?: string | null
  system_admin_only?: boolean
}

interface ManifestGroupEntry {
  label?: string
  system_admin_only?: boolean
}

const ROUTES = (manifest as unknown as { routes: Record<string, ManifestRouteEntry> }).routes
const GROUPS = (manifest as unknown as { sidebar_groups: Record<string, ManifestGroupEntry> }).sidebar_groups

// ---------------------------------------------------------------------------
// Backend authority: the org-role floor each audited page's endpoints enforce.
// ---------------------------------------------------------------------------

const REGISTRY_SOURCE = readFileSync(
  resolvePath(__dirname, '../../../backend/src/farna/auth/permissions.py'),
  'utf-8',
)
const HIERARCHY_SOURCE = readFileSync(
  resolvePath(__dirname, '../../../backend/src/farna/auth/team_rbac.py'),
  'utf-8',
)

/**
 * `runner` is an execution identity, not a human browsing role: no nav row
 * lists it (`/system-maps` declares `[viewer, operator, admin]` for a
 * viewer-floor read), so a row's role set names the HUMAN roles at or above the
 * endpoint's floor.
 */
const EXECUTION_ONLY_ROLES = new Set(['runner'])

/** `ORG_ROLE_HIERARCHY`, parsed from the backend so it cannot silently drift. */
function orgRoleLevels(): Record<string, number> {
  const block = /ORG_ROLE_HIERARCHY[^{]*\{([^}]*)\}/s.exec(HIERARCHY_SOURCE)?.[1]
  if (!block) throw new Error('ORG_ROLE_HIERARCHY not found in team_rbac.py')
  const levels: Record<string, number> = {}
  for (const match of block.matchAll(/"(\w+)":\s*(\d+)/g)) levels[match[1]] = Number(match[2])
  return levels
}

/** The minimum org role the backend registry declares for `permission`. */
function registryFloor(permission: string): string {
  const escaped = permission.replaceAll('.', '\\.')
  const matches = [
    ...REGISTRY_SOURCE.matchAll(
      new RegExp(`^\\s*"${escaped}":\\s*"(viewer|runner|operator|admin)",`, 'gm'),
    ),
  ]
  if (matches.length !== 1) {
    throw new Error(
      `expected exactly one PERMISSIONS entry for '${permission}' in permissions.py, found ${matches.length}`,
    )
  }
  return matches[0][1]
}

/** The human org roles the endpoint floor admits, lowest first. */
function humanRolesAtOrAbove(floor: string): string[] {
  const levels = orgRoleLevels()
  const floorLevel = levels[floor]
  if (floorLevel === undefined) throw new Error(`'${floor}' is not an org role in ORG_ROLE_HIERARCHY`)
  return Object.entries(levels)
    .filter(([role, level]) => level >= floorLevel && !EXECUTION_ONLY_ROLES.has(role))
    .sort((a, b) => a[1] - b[1])
    .map(([role]) => role)
}

/**
 * Routes whose backing endpoints were audited against the registry. Extend
 * this list when another nav row is found to under-declare its gate; the
 * assertions below derive the expected role set from the backend, so an entry
 * here can never be a stale hand-copy.
 */
const AUDITED_SURFACES: Record<string, { permission: string; routeModule: string }> = {
  '/admin/housekeeping': {
    permission: 'housekeeping.manage',
    routeModule: '../../../backend/src/farna/api/routes/admin_housekeeping.py',
  },
}

// ---------------------------------------------------------------------------
// Driving the real nav filter.
// ---------------------------------------------------------------------------

/** Every permission any nav row asks for, so a permission gate never masks a role gate. */
const ALL_DECLARED_PERMISSIONS = [
  ...new Set(Object.values(ROUTES).flatMap((route) => route.required_permissions ?? [])),
]

function navContext(overrides: Partial<NavVisibilityContext>): NavVisibilityContext {
  return {
    isSystemAdmin: false,
    userRole: 'viewer',
    userPermissions: ALL_DECLARED_PERMISSIONS,
    devMode: true,
    tierInfoLoaded: true,
    planLoaded: true,
    isEntitlementGranted: () => true,
    isDemoSession: false,
    isFeatureEnabled: () => true,
    ...overrides,
  }
}

function visiblePaths(ctx: NavVisibilityContext): string[] {
  return getVisibleNavGroups(ctx).flatMap((group) => group.items.map((item) => item.to))
}

function navItem(path: string): NavItem {
  const item = getVisibleNavGroups(
    navContext({ isSystemAdmin: true, userRole: 'admin' }),
  )
    .flatMap((group) => group.items)
    .find((candidate) => candidate.to === path)
  if (!item) throw new Error(`${path} is not rendered by the nav for a system admin`)
  return item
}

/** Route paths grouped under a `system_admin_only` sidebar group. */
function pathsInSystemAdminGroups(): string[] {
  return Object.entries(ROUTES)
    .filter(([, route]) => {
      const groupId = route.sidebar_group
      return Boolean(groupId && GROUPS[groupId]?.system_admin_only)
    })
    .map(([path]) => path)
}

const ORG_ROLES = ['viewer', 'runner', 'operator', 'admin'] as const

describe('FAR-3296: /admin/housekeeping declares the gate its endpoints enforce', () => {
  it('requires the org-role floor its permission key is registered at', () => {
    const audited = AUDITED_SURFACES['/admin/housekeeping']
    const entry = ROUTES['/admin/housekeeping']
    expect(entry, '/admin/housekeeping must exist in the manifest').toBeDefined()

    const floor = registryFloor(audited.permission)
    expect(floor).toBe('admin')

    const expected = humanRolesAtOrAbove(floor)
    const declared = [...(entry.required_roles ?? [])].sort()
    expect(declared, '/admin/housekeeping required_roles').toStrictEqual([...expected].sort())
  })

  it('keeps the system-admin claim gate its endpoint module enforces', () => {
    const audited = AUDITED_SURFACES['/admin/housekeeping']
    const moduleSource = readFileSync(resolvePath(__dirname, audited.routeModule), 'utf-8')
    // The route module must really carry the strict instance gate; if that call
    // site is removed the row may relax, and this fails so the manifest follows.
    expect(moduleSource).toContain(`require_system_permission(_PERM_HOUSEKEEPING_MANAGE)`)
    // ... and the nav item must carry it, from the route entry or its group.
    expect(navItem('/admin/housekeeping').systemAdminOnly).toBe(true)
  })

  it('is hidden from every caller without the system-admin claim', () => {
    for (const role of ORG_ROLES) {
      const visible = visiblePaths(navContext({ isSystemAdmin: false, userRole: role }))
      expect(visible, `${role} without the claim`).not.toContain('/admin/housekeeping')
    }
  })

  it('is hidden from a system admin whose org role is below admin', () => {
    // The half that was missing: the SYSTEM group alone admitted these callers
    // to a row whose every request answers 403 ("Permission
    // 'housekeeping.manage' requires 'admin' role").
    for (const role of ['viewer', 'runner', 'operator'] as const) {
      const visible = visiblePaths(navContext({ isSystemAdmin: true, userRole: role }))
      expect(visible, `system admin with org role ${role}`).not.toContain('/admin/housekeeping')
    }
  })

  it('is shown to a system admin holding the admin org role', () => {
    const visible = visiblePaths(navContext({ isSystemAdmin: true, userRole: 'admin' }))
    expect(visible).toContain('/admin/housekeeping')
  })

  it('names the refusal a hidden row would have taken the caller to', () => {
    const item = navItem('/admin/housekeeping')
    const readable = { hasReadableToken: true }
    expect(nonTierRefusal(item, { ...readable, isSystemAdmin: false, orgRole: 'admin' })).toBe(
      'system_admin',
    )
    expect(nonTierRefusal(item, { ...readable, isSystemAdmin: true, orgRole: 'operator' })).toBe(
      'role',
    )
    expect(nonTierRefusal(item, { ...readable, isSystemAdmin: true, orgRole: 'admin' })).toBeNull()
  })
})

describe('FAR-3296: every route in a system-admin-only group renders as a gated row', () => {
  const groupedPaths = pathsInSystemAdminGroups()

  it('covers a non-trivial set of rows (vacuity guard)', () => {
    expect(groupedPaths.length).toBeGreaterThanOrEqual(5)
    expect(groupedPaths).toContain('/admin/housekeeping')
  })

  it('marks each row system-admin-gated in the nav model', () => {
    const ungated: string[] = []
    for (const path of groupedPaths) {
      const item = navItem(path)
      if (item.systemAdminOnly !== true) ungated.push(path)
    }
    expect(ungated, `groups are system_admin_only but these rows are not gated: ${ungated.join(', ')}`).toStrictEqual([])
  })

  it('keeps every such row out of a non-system-admin org admin\'s sidebar', () => {
    const visible = new Set(visiblePaths(navContext({ isSystemAdmin: false, userRole: 'admin' })))
    const leaked = groupedPaths.filter((path) => visible.has(path))
    expect(leaked, `rows leaked to an org admin without the claim: ${leaked.join(', ')}`).toStrictEqual([])
  })
})
