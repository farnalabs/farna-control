import { beforeEach, describe, expect, it, vi } from 'vitest'

// Use the real router implementation so the permission assertions below cover
// the navigation guard rather than only the extracted helper.
vi.mock('vue-router', async () => {
  const actual = await vi.importActual<typeof import('vue-router')>('vue-router')
  return actual
})

import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import yaml from 'js-yaml'

// Unit-test the extracted router guard helpers (FAR: S3776 decomposition) in
// isolation by mocking their two external dependencies. This deterministically
// covers every branch of the new functions — navigation-based tests cannot
// reach the "allowed" paths without mounting the target Vue components, which
// is slow and flaky under jsdom.
const { decodeJwtPayload, usePlanStore } = vi.hoisted(() => ({
  decodeJwtPayload: vi.fn(),
  usePlanStore: vi.fn(),
}))

vi.mock('../lib/jwt', () => ({ decodeJwtPayload }))
vi.mock('../stores/planStore', () => ({ usePlanStore }))

import router, {
  documentTitleFor,
  enforceRoleTierVisibility,
  focusRouteContent,
  hydrateManifestMeta,
  lockedRouteFor,
} from '../router'
import { clearAccessToken, setAccessToken } from '../lib/api/auth'

it('registers the risk assessment route in the real router', () => {
  expect(router.getRoutes().some((route) => route.name === 'risk-assessment' && route.path === '/risk-assessment')).toBe(true)
})

it('redirects the retired /onboarding path to the dashboard', () => {
  const record = router.getRoutes().find((route) => route.path === '/onboarding')
  expect(record?.redirect).toBe('/')
})

it('redirects legacy Eval routes to the renamed Check surfaces', () => {
  const routes = router.getRoutes()
  expect(routes.find((route) => route.path === '/evals')?.redirect).toBe('/checks')
  expect(routes.find((route) => route.path === '/evals/editor')?.redirect).toBe('/checks/editor')
  expect(routes.find((route) => route.path === '/evals/proposals')?.redirect).toBe('/checks/proposals')
})

it('does not register removed assistant legacy routes', () => {
  const paths = router.getRoutes().map((route) => route.path)
  expect(paths).not.toContain('/remy')
  expect(paths).not.toContain('/settings/remy')
  expect(paths).not.toContain('/admin/remy')
})

describe('document title', () => {
  it('prefixes the manifest title with the product name', () => {
    expect(documentTitleFor({ title: 'Pipelines' })).toBe('Pipelines | Farna Control')
  })

  it('uses the manifest breadcrumb when the route carries no title', () => {
    expect(documentTitleFor({ breadcrumb: 'Runs' })).toBe('Runs | Farna Control')
  })

  it('falls back to the bare product name rather than "Farna Control | Farna Control"', () => {
    // A bare route (e.g. /assistant) has neither meta.title nor a manifest
    // breadcrumb; repeating the product name in that case would be redundant.
    expect(documentTitleFor({})).toBe('Farna Control')
  })
})

describe('route content focus', () => {
  it('does nothing when the entered route renders neither a heading nor the shell landmark', () => {
    // A route whose content is still resolving has neither `[data-page-heading]`
    // nor the shell `<main data-main-landmark>`; there is no target to move
    // focus to, and guessing one would steal it from wherever it belongs.
    const focusSpy = vi.spyOn(HTMLElement.prototype, 'focus')
    focusRouteContent()
    expect(focusSpy).not.toHaveBeenCalled()
    focusSpy.mockRestore()
  })

  it('does not re-focus a heading that already holds focus', () => {
    const heading = document.createElement('h1')
    heading.tabIndex = -1
    heading.dataset.pageHeading = ''
    document.body.append(heading)
    heading.focus()
    const focusSpy = vi.spyOn(heading, 'focus')

    focusRouteContent()

    expect(focusSpy).not.toHaveBeenCalled()
    heading.remove()
    focusSpy.mockRestore()
  })

  it('leaves focus alone when it is already inside the page heading container', () => {
    // A composite page header renders its own focusable controls; a user who
    // has tabbed into one of them must not be yanked back to the container.
    const header = document.createElement('div')
    header.dataset.pageHeading = ''
    const control = document.createElement('a')
    control.href = '#'
    header.append(control)
    document.body.append(header)
    control.focus()
    const focusSpy = vi.spyOn(header, 'focus')

    focusRouteContent()

    expect(focusSpy).not.toHaveBeenCalled()
    header.remove()
    focusSpy.mockRestore()
  })
})

it('keeps organisation email settings reachable for a community org admin', async () => {
  // FAR-2604: `/settings/email` is the organisation SMTP configuration that
  // HITL email alerts and readiness alerts send through, so a self-hosted
  // Community install cannot work without it. BOTH levers are Community: this
  // route tier, and the view's own `FeatureGate required-tier="community"` on
  // the `email_config` capability (which is what would otherwise show the page
  // and then a "Team Feature" lock, with 402s on every call).
  decodeJwtPayload.mockReturnValue({ org_role: 'admin' })
  const resolved = router.resolve('/settings/email')
  const route = {
    name: resolved.name,
    matched: resolved.matched,
    path: resolved.path,
    meta: {} as Record<string, unknown>,
  }

  hydrateManifestMeta(route as never)

  expect(route.name).toBe('settings-email')
  expect(route.path).toBe('/settings/email')
  expect(route.meta.requiresSystemAdmin).toBeUndefined()
  expect(route.meta.requiredRoles).toEqual(['admin'])
  expect(route.meta.requiredEntitlement).toBeUndefined()
  await expect(enforceRoleTierVisibility(route as never, adminToken())).resolves.toBe(true)
})

function makeRoute(name: string | undefined, meta: Record<string, unknown> = {}): any {
  return { name, meta }
}

const planStore = {
  loaded: true,
  features: {} as Record<string, unknown>,
  devMode: false,
  userPermissions: [] as string[],
  hasEntitlement: vi.fn(() => true),
  featureEnabled: vi.fn(() => false),
  fetchPlan: vi.fn(async () => {}),
  fetchPermissions: vi.fn(async () => {}),
}

beforeEach(() => {
  vi.clearAllMocks()
  planStore.loaded = true
  planStore.features = {}
  planStore.devMode = false
  planStore.userPermissions = []
  planStore.hasEntitlement.mockReturnValue(true)
  planStore.featureEnabled.mockReturnValue(false)
  planStore.fetchPlan.mockResolvedValue(undefined)
  planStore.fetchPermissions.mockResolvedValue(undefined)
  clearAccessToken()
  usePlanStore.mockReturnValue(planStore)
  decodeJwtPayload.mockReturnValue(null)
})

function adminToken(): string {
  const b64url = (obj: Record<string, unknown>) =>
    btoa(JSON.stringify(obj)).replaceAll('+', '-').replaceAll('/', '_').replaceAll('=', '')
  return `${b64url({ alg: 'none', typ: 'JWT' })}.${b64url({ org_role: 'admin' })}.test-signature`
}

describe('router permission navigation guard', () => {
  it('allows the compliance evidence index route when its permission exists', async () => {
    setAccessToken(adminToken())
    // The route is an unreleased surface (FAR-2615): developer mode must be on
    // so the only thing under test here is the permission check, not the gate.
    planStore.devMode = true
    planStore.userPermissions = ['compliance.evidence_index.read']

    await router.push({ name: 'admin-compliance-evidence-index' })

    expect(router.currentRoute.value.name).toBe('admin-compliance-evidence-index')
    expect(planStore.fetchPermissions).toHaveBeenCalled()
  })

  it('maps both evidence-index URLs to the same permission and view', () => {
    const canonical = router.getRoutes().find((route) => route.name === 'admin-compliance-evidence-index')
    const legacy = router.getRoutes().find((route) => route.name === 'admin-evidence-index')

    expect(canonical?.path).toBe('/admin/compliance/evidence-index')
    expect(legacy?.path).toBe('/admin/evidence')
    expect(canonical?.components?.default).toBeTruthy()
    expect(legacy?.components?.default).toBeTruthy()
    expect(canonical?.meta).toBeDefined()
    expect(legacy?.meta).toBeDefined()

    const manifest = yaml.load(
      readFileSync(resolve(__dirname, '../manifest.yaml'), 'utf-8'),
    ) as {
      routes: Record<string, { deprecated?: boolean }>
      features: Record<string, { behaviours?: string[] }>
    }
    expect(manifest.routes['/admin/evidence'].deprecated).toBe(true)

    const evidenceBehaviour = manifest.features['feat-evidence'].behaviours?.find(
      (behaviour) => behaviour.includes('deprecated /admin/evidence route'),
    )
    expect(evidenceBehaviour).toContain('ComplianceEvidenceIndexView.vue')
    expect(evidenceBehaviour).toContain('compatibility alias')
  })

  it('redirects the compliance evidence index route when its permission is missing', async () => {
    setAccessToken(adminToken())
    // Developer mode on so unreleased gating (FAR-2615) cannot be the reason
    // for the bounce: the refusal must be attributable to the missing permission.
    planStore.devMode = true
    planStore.userPermissions = []
    await router.push({ name: 'dashboard' })

    await router.push({ name: 'admin-compliance-evidence-index' })

    expect(router.currentRoute.value.name).toBe('dashboard')
  })
})

describe('/checks/proposals permission gate (FAR-2621)', () => {
  // The proposal queue reads with `feedback.list` (viewer floor); publishing and
  // dismissing are operator-floor and hidden per-permission inside the view.
  // Drive the guard with the REAL manifest entry so a future edit that drops or
  // widens the read gate fails here.
  function hydratedProposalsRoute(): any {
    const resolved = router.resolve('/checks/proposals')
    const route = {
      name: resolved.name,
      matched: resolved.matched,
      path: resolved.path,
      meta: {} as Record<string, unknown>,
    }
    hydrateManifestMeta(route as never)
    return route
  }

  it('declares exactly the read permission the list endpoint enforces', () => {
    const manifest = yaml.load(
      readFileSync(resolve(__dirname, '../manifest.yaml'), 'utf-8'),
    ) as { routes: Record<string, { required_permissions?: string[] | null }> }
    const entry = manifest.routes['/checks/proposals']
    expect(entry).toBeDefined()
    // `GET /api/v1/feedback/proposals` is require_permission("feedback.list").
    expect(entry.required_permissions).toEqual(['feedback.list'])
  })

  it('hydrates the manifest read gate onto the resolved route', () => {
    const route = hydratedProposalsRoute()

    expect(route.name).toBe('check-proposals-queue')
    expect(route.meta.requiredPermissions).toEqual(['feedback.list'])
  })

  it('admits a viewer whose resolved permissions include feedback.list', async () => {
    planStore.userPermissions = ['feedback.list']

    await expect(
      enforceRoleTierVisibility(hydratedProposalsRoute(), adminToken()),
    ).resolves.toBe(true)
  })

  it('redirects a caller who does not hold feedback.list', async () => {
    planStore.userPermissions = ['feedback.review', 'gate.create', 'feedback.update']

    await expect(
      enforceRoleTierVisibility(hydratedProposalsRoute(), adminToken()),
    ).resolves.toEqual({ name: 'dashboard' })
  })
})

describe('Agents editor stays live in normal mode (FAR-3525)', () => {
  // /agents/new and /agents/:id/edit are reachable from the pipeline editor and
  // command palette, while the placeholder /agents list is visibility:
  // unreleased. Their parent and Cancel target must therefore stay on a live
  // route (/pipelines → pipeline-list), never /agents which the guard bounces
  // to the dashboard when developer mode is off.
  const EDITOR_PATHS = ['/agents/new', '/agents/agent-1/edit'] as const

  function hydratedRoute(path: string) {
    const resolved = router.resolve(path)
    const route = {
      name: resolved.name,
      matched: resolved.matched,
      path: resolved.path,
      meta: {} as Record<string, unknown>,
    }
    hydrateManifestMeta(route as never)
    return route
  }

  for (const path of EDITOR_PATHS) {
    it(`${path} is admitted in normal mode and hydrates a live parent`, async () => {
      const route = hydratedRoute(path)
      expect(route.meta.visibility).toBeUndefined()
      expect(route.meta.parent).toBe('pipeline-list')
      expect(router.hasRoute('pipeline-list')).toBe(true)
      expect(route.meta.requiredPermissions).toHaveLength(1)

      planStore.devMode = false
      planStore.userPermissions = [...(route.meta.requiredPermissions as string[])]
      await expect(enforceRoleTierVisibility(route as never, adminToken())).resolves.toBe(true)

      const parent = hydratedRoute('/pipelines')
      await expect(enforceRoleTierVisibility(parent as never, adminToken())).resolves.toBe(true)
    })
  }
})

describe('enforceRoleTierVisibility', () => {
  it('sends a requiresSystemAdmin route to the locked page when the token is not a system admin', async () => {
    decodeJwtPayload.mockReturnValue({ is_system_admin: false })
    const result = await enforceRoleTierVisibility(
      makeRoute('admin-system-orgs', { requiresSystemAdmin: true }),
      'tok',
    )
    // FAR-2688: this previously pinned `{ name: 'dashboard' }` — the silent
    // bounce, i.e. the defect. It now asserts the locked destination and the
    // system_admin reason, with the real manifest's capability. FAR-2665
    // replaced the tier with an entitlement, and this route declares none, so
    // no entitlement key is carried.
    expect(result).toEqual({
      path: '/locked',
      query: {
        from: '/',
        capability: 'Organisations',
        reason: 'system_admin',
      },
    })
  })

  it('allows a requiresSystemAdmin route when the token is a system admin', async () => {
    decodeJwtPayload.mockReturnValue({ is_system_admin: true })
    const result = await enforceRoleTierVisibility(
      makeRoute('admin-system-orgs', { requiresSystemAdmin: true }),
      'tok',
    )
    expect(result).toBe(true)
  })

  it('sends a role refusal to the locked page naming the role, not the Dashboard (FAR-2687)', async () => {
    decodeJwtPayload.mockReturnValue({})
    // A name absent from the manifest keeps this test on the bare helper: no
    // capability label or tier is added, so only the role shape is asserted
    // (the real-route cases below cover the manifest-derived query).
    const result = await enforceRoleTierVisibility(
      makeRoute('bare-role-route', { requiredRoles: ['admin'] }),
      'tok',
    )
    // The role list rides along so the locked page can name what to ask for;
    // the previous silent `{ name: 'dashboard' }` gave the caller no reason.
    expect(result).toEqual({
      path: '/locked',
      query: { from: '/', role: 'admin', reason: 'role' },
    })
  })

  it('sends a non-matching role to the locked page (FAR-2687)', async () => {
    decodeJwtPayload.mockReturnValue({ org_role: 'member' })
    const result = await enforceRoleTierVisibility(
      makeRoute('bare-role-route', { requiredRoles: ['admin'] }),
      'tok',
    )
    expect(result).toEqual({
      path: '/locked',
      query: { from: '/', role: 'admin', reason: 'role' },
    })
  })

  it('carries every role of an any-of list, not only the first (FAR-2687)', async () => {
    decodeJwtPayload.mockReturnValue({ org_role: 'viewer' })
    const result = await enforceRoleTierVisibility(
      makeRoute('bare-any-of-route', { requiredRoles: ['operator', 'admin'] }),
      'tok',
    )
    expect(result).toEqual({
      path: '/locked',
      query: { from: '/', role: 'operator,admin', reason: 'role' },
    })
  })

  it('allows when requiredRoles is set and the org role matches', async () => {
    decodeJwtPayload.mockReturnValue({ org_role: 'admin' })
    const result = await enforceRoleTierVisibility(
      makeRoute('bare-role-route', { requiredRoles: ['admin'] }),
      'tok',
    )
    expect(result).toBe(true)
  })

  it('sends an unentitled route to the locked page, not the Dashboard (FAR-2664/FAR-2665)', async () => {
    decodeJwtPayload.mockReturnValue({})
    planStore.features = { something: 1 }
    planStore.hasEntitlement.mockReturnValue(false)
    const result = await enforceRoleTierVisibility(
      makeRoute('some-tier-route', { requiredEntitlement: 'identity' }),
      'tok',
    )
    expect(result).toEqual({
      path: '/locked',
      query: { from: '/', entitlement: 'identity', reason: 'entitlement' },
    })
  })

  it('names a real commercial route and the capability it needs on the locked page (FAR-2664/FAR-2665)', async () => {
    // Pin the acceptance criterion against a REAL commercial capability: an
    // admin without the Identity entitlement deep-linking /settings/sso must be
    // told it needs Identity, not silently returned to the Dashboard.
    decodeJwtPayload.mockReturnValue({ org_role: 'admin' })
    const resolved = router.resolve('/settings/sso')
    const route = {
      name: resolved.name,
      matched: resolved.matched,
      path: resolved.path,
      fullPath: resolved.fullPath,
      meta: {} as Record<string, unknown>,
    }
    hydrateManifestMeta(route as never)

    planStore.loaded = true
    planStore.hasEntitlement.mockReturnValue(false)

    const result = await enforceRoleTierVisibility(route as never, adminToken())

    expect(result).toEqual({
      path: '/locked',
      query: {
        from: '/settings/sso',
        capability: 'SSO',
        entitlement: 'identity',
        reason: 'entitlement',
      },
    })
  })

  it('omits the entitlement and capability when the route is not in the manifest (FAR-2664)', () => {
    // Defensive path: an unentitled refusal for a route the manifest does not
    // describe still lands on the locked page, just without a capability name
    // or entitlement to quote.
    const target = lockedRouteFor({
      path: '/not-in-manifest',
      fullPath: '/not-in-manifest',
      matched: [],
      meta: {},
    } as never)

    expect(target).toEqual({
      path: '/locked',
      query: { from: '/not-in-manifest', reason: 'entitlement' },
    })
  })

  it('omits the role query when a role refusal names no roles (FAR-2687)', () => {
    // Defensive path: a role refusal for a route that declares no required
    // roles carries no `role` query, so the locked page falls back to the
    // generic wording rather than naming an empty list.
    const target = lockedRouteFor(
      {
        path: '/no-roles',
        fullPath: '/no-roles',
        matched: [],
        meta: {},
      } as never,
      'role',
    )

    expect(target).toEqual({
      path: '/locked',
      query: { from: '/no-roles', reason: 'role' },
    })
  })

  it('allows on requiredEntitlement when the plan grants it', async () => {
    decodeJwtPayload.mockReturnValue({})
    planStore.hasEntitlement.mockReturnValue(true)
    const result = await enforceRoleTierVisibility(
      makeRoute('some-tier-route', { requiredEntitlement: 'identity' }),
      'tok',
    )
    expect(result).toBe(true)
  })

  it('fetches the plan when not yet loaded before evaluating the entitlement', async () => {
    decodeJwtPayload.mockReturnValue({})
    planStore.loaded = false
    const result = await enforceRoleTierVisibility(
      makeRoute('some-tier-route', { requiredEntitlement: 'identity' }),
      'tok',
    )
    expect(planStore.fetchPlan).toHaveBeenCalled()
    expect(result).toBe(true)
  })

  it('applies the entitlement check to a KNOWN-EMPTY flag map — empty ≠ unknown (FAR-1809)', async () => {
    // A payload applied with zero flags still means the LICENCE ANSWER is known
    // (`loaded` is written with the plan context). The old guard read
    // `Object.keys(features).length > 0`, so a resolved unentitled org sailed
    // through a paid route whenever the flag map came back empty.
    decodeJwtPayload.mockReturnValue({})
    planStore.loaded = true
    planStore.features = {} // known-empty, not unknown
    planStore.hasEntitlement.mockReturnValue(false)
    const result = await enforceRoleTierVisibility(
      makeRoute('some-tier-route', { requiredEntitlement: 'identity' }),
      'tok',
    )
    expect(result).toEqual({
      path: '/locked',
      query: { from: '/', entitlement: 'identity', reason: 'entitlement' },
    })
  })

  it('skips the entitlement check while the plan is unknown — no payload ever applied (FAR-1809)', async () => {
    // `loaded` false after the guard's own fetch = the plan bootstrap settled
    // unreadable ('unavailable') or produced nothing, so the entitlement set is
    // the empty bootstrap DEFAULT, not observed truth. Refusing on that default
    // would bounce a licensed user to the locked page on a transient plan
    // failure; the backend 402 still enforces the real licence.
    decodeJwtPayload.mockReturnValue({})
    planStore.loaded = false
    planStore.features = {}
    planStore.hasEntitlement.mockReturnValue(false) // would redirect if consulted
    const result = await enforceRoleTierVisibility(
      makeRoute('some-tier-route', { requiredEntitlement: 'identity' }),
      'tok',
    )
    expect(planStore.fetchPlan).toHaveBeenCalled()
    expect(result).toBe(true)
  })

  it('redirects an unreleased route when devMode is off', async () => {
    decodeJwtPayload.mockReturnValue({})
    planStore.devMode = false
    const result = await enforceRoleTierVisibility(
      makeRoute('settings-assistant', { visibility: 'unreleased' }),
      'tok',
    )
    expect(result).toEqual({ name: 'dashboard' })
  })

  it('allows an unreleased route when devMode is on', async () => {
    decodeJwtPayload.mockReturnValue({})
    planStore.devMode = true
    const result = await enforceRoleTierVisibility(
      makeRoute('settings-assistant', { visibility: 'unreleased' }),
      'tok',
    )
    expect(result).toBe(true)
  })

  it('redirects an unreleased route on a dev-only path when devMode is off', async () => {
    decodeJwtPayload.mockReturnValue({})
    planStore.devMode = false
    const result = await enforceRoleTierVisibility(
      makeRoute('some-dev-route', { visibility: 'unreleased' }),
      'tok',
    )
    expect(result).toEqual({ name: 'dashboard' })
  })

  it('lets an unentitled admin through /admin/org with the REAL manifest entry (FAR-1269)', async () => {
    // Drive the guard with /admin/org's actual entitlement/role gate
    // from frontend/src/manifest.yaml, in the exact plan state that used to
    // redirect community admins to the dashboard (a RESOLVED plan — the
    // guard's fail-open applies only while the tier is UNKNOWN, `loaded`
    // false, which is not the path a real community session takes). The org HITL review window endpoint is
    // not plan-gated, so this route must admit the community admin.
    const manifest = yaml.load(
      readFileSync(resolve(__dirname, '../manifest.yaml'), 'utf-8'),
    ) as { routes: Record<string, { required_entitlement?: string | null; required_roles?: string[] | null }> }
    const entry = manifest.routes['/admin/org']
    expect(entry).toBeDefined()
    expect(entry.required_entitlement == null).toBe(true)

    decodeJwtPayload.mockReturnValue({ org_role: 'admin' })
    planStore.features = { hitl_reviews: true }
    // An unentitled route needs no licence grant.
    planStore.hasEntitlement.mockReturnValue(entry.required_entitlement == null)

    const result = await enforceRoleTierVisibility(
      makeRoute('admin-org', {
        requiredRoles: entry.required_roles ?? undefined,
        requiredEntitlement: entry.required_entitlement ?? undefined,
      }),
      'tok',
    )
    expect(result).toBe(true)
  })
})

describe('/runs/diff unreleased gate (FAR-2248)', () => {
  function hydratedRunsDiff(): any {
    const resolved = router.resolve('/runs/diff')
    const route = {
      name: resolved.name,
      matched: resolved.matched,
      path: resolved.path,
      meta: {} as Record<string, unknown>,
    }
    hydrateManifestMeta(route as never)
    return route
  }

  it('hydrates the runs-diff manifest entry as unreleased, not the run-detail entry', () => {
    const route = hydratedRunsDiff()

    expect(route.name).toBe('runs-diff')
    expect(route.meta.visibility).toBe('unreleased')
  })

  it('bounces to the dashboard and names the cause in the console when dev mode is off', async () => {
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {})
    planStore.devMode = false

    const result = await enforceRoleTierVisibility(hydratedRunsDiff(), adminToken())

    expect(result).toEqual({ name: 'dashboard' })
    expect(warn).toHaveBeenCalledWith(expect.stringContaining('runs-diff is an unreleased surface'))
    warn.mockRestore()
  })

  it('lets an admin through when dev mode is on', async () => {
    planStore.devMode = true

    const result = await enforceRoleTierVisibility(hydratedRunsDiff(), adminToken())

    expect(result).toBe(true)
  })
})

describe('/checks/editor write gate (FAR-2609)', () => {
  function hydratedCheckEditor(): any {
    const resolved = router.resolve('/checks/editor')
    const route = {
      name: resolved.name,
      matched: resolved.matched,
      path: resolved.path,
      meta: {} as Record<string, unknown>,
    }
    hydrateManifestMeta(route as never)
    return route
  }

  // The registry resolves `check.list` to viewer while the editor's save
  // endpoints require `check.definition.create` / `check.definition.update`
  // (operator). Listing `check.list` in an any-of permission gate is what let a
  // viewer open the editor and 403 on save.
  it('declares only the check-definition writer permissions, never the viewer read', () => {
    const manifest = yaml.load(
      readFileSync(resolve(__dirname, '../manifest.yaml'), 'utf-8'),
    ) as { routes: Record<string, { required_permissions?: string[] | null }> }

    expect(manifest.routes['/checks/editor'].required_permissions).toEqual([
      'check.definition.create',
      'check.definition.update',
    ])
    // The all-checks list stays readable at the viewer permission.
    expect(manifest.routes['/checks'].required_permissions).toEqual(['check.list'])
  })

  it('bounces a viewer who can only list checks', async () => {
    planStore.userPermissions = ['check.list']

    const result = await enforceRoleTierVisibility(hydratedCheckEditor(), adminToken())

    expect(result).toEqual({ name: 'dashboard' })
  })

  it('admits an operator who can create and update check definitions', async () => {
    planStore.userPermissions = ['check.list', 'check.definition.create', 'check.definition.update']

    const result = await enforceRoleTierVisibility(hydratedCheckEditor(), adminToken())

    expect(result).toBe(true)
  })

  it('admits a scoped caller holding only the update permission', async () => {
    // Fine-grained API-key grants can carry one writer permission without the
    // other, so the gate is any-of rather than requiring both.
    planStore.userPermissions = ['check.definition.update']

    const result = await enforceRoleTierVisibility(hydratedCheckEditor(), adminToken())

    expect(result).toBe(true)
  })
})

describe('FAR-2687: a role denial lands on the locked page', () => {
  function hydrated(path: string): any {
    const resolved = router.resolve(path)
    const route = {
      name: resolved.name,
      matched: resolved.matched,
      path: resolved.path,
      fullPath: resolved.fullPath,
      meta: {} as Record<string, unknown>,
    }
    hydrateManifestMeta(route as never)
    return route
  }

  it('sends a viewer away from the admin-only /admin/users to the role lock, not the Dashboard', async () => {
    // Real manifest entry: required_roles ['admin'], no entitlement, no
    // permissions and no visibility flag — so a viewer's refusal can ONLY be
    // the role check. Before FAR-2687 this returned { name: 'dashboard' }.
    decodeJwtPayload.mockReturnValue({ org_role: 'viewer' })
    const route = hydrated('/admin/users')
    expect(route.meta.requiredRoles).toEqual(['admin'])
    expect(route.meta.requiredEntitlement).toBeUndefined()

    const result = await enforceRoleTierVisibility(route, 'tok')

    expect(result).toEqual({
      path: '/locked',
      query: {
        from: '/admin/users',
        capability: 'Users',
        role: 'admin',
        reason: 'role',
      },
    })
  })

  it('sends a viewer away from the operator-floor /lifecycle-maps to the role lock', async () => {
    // Real manifest entry: required_roles ['operator', 'admin'], no
    // entitlement. The permission and dev-mode gates are satisfied below so the
    // ROLE floor is the only thing refusing this caller.
    decodeJwtPayload.mockReturnValue({ org_role: 'viewer' })
    planStore.devMode = true
    planStore.userPermissions = ['library.search.in_dev']
    const route = hydrated('/lifecycle-maps')
    expect(route.meta.requiredRoles).toEqual(['operator', 'admin'])

    const result = await enforceRoleTierVisibility(route, 'tok')

    expect(result).toEqual({
      path: '/locked',
      query: {
        from: '/lifecycle-maps',
        capability: 'Lifecycle Maps',
        role: 'operator,admin',
        reason: 'role',
      },
    })
  })

  it('still admits a caller who holds the required role', async () => {
    decodeJwtPayload.mockReturnValue({ org_role: 'admin' })
    // /lifecycle-maps also gates on a permission and developer mode, so both
    // must be satisfied for the role to be the thing under test.
    planStore.devMode = true
    planStore.userPermissions = ['library.search.in_dev']

    await expect(enforceRoleTierVisibility(hydrated('/admin/users'), 'tok')).resolves.toBe(true)
    await expect(enforceRoleTierVisibility(hydrated('/lifecycle-maps'), 'tok')).resolves.toBe(true)
  })

  it('tells a caller who fails BOTH the role and the entitlement about the role first', async () => {
    // /settings/sso declares the identity entitlement AND the admin role. The
    // guard checks roles before entitlements, so a non-admin is refused by the
    // role — the reason the locked page shows must be the one that is true, and
    // a licence upgrade would not open this page for them either.
    decodeJwtPayload.mockReturnValue({ org_role: 'viewer' })
    planStore.hasEntitlement.mockReturnValue(false)

    const result = await enforceRoleTierVisibility(hydrated('/settings/sso'), 'tok')

    expect(result).toEqual({
      path: '/locked',
      query: {
        from: '/settings/sso',
        capability: 'SSO',
        entitlement: 'identity',
        role: 'admin',
        reason: 'role',
      },
    })
  })
})

describe('FAR-2687: the locked page cannot loop', () => {
  it('is reachable by a caller the role gate just refused', async () => {
    // The loop the fix must not create: a denial that lands on a page which is
    // itself refused. /locked is deliberately absent from the manifest, so it
    // carries no role/tier/system-admin gate and the guard admits it.
    decodeJwtPayload.mockReturnValue({ org_role: 'viewer' })
    const route = router.resolve('/locked')
    const target = {
      name: route.name,
      matched: route.matched,
      path: route.path,
      fullPath: route.fullPath,
      meta: {} as Record<string, unknown>,
    }
    hydrateManifestMeta(target as never)

    expect(target.meta.requiredRoles).toBeUndefined()
    await expect(enforceRoleTierVisibility(target as never, 'tok')).resolves.toBe(true)
  })

  it('lands a role-denied navigation on /locked with the role copy, and stays there', async () => {
    // End-to-end through the real guard: push an admin-only route as a viewer,
    // then confirm the destination is the locked page itself (not a further
    // bounce), and that re-resolving it is stable.
    decodeJwtPayload.mockReturnValue({ org_role: 'viewer' })
    setAccessToken('opaque-test-token')
    await router.push({ name: 'dashboard' })

    await router.push('/admin/users')

    expect(router.currentRoute.value.name).toBe('locked-route')
    expect(router.currentRoute.value.path).toBe('/locked')
    expect(router.currentRoute.value.query.reason).toBe('role')
    expect(router.currentRoute.value.query.role).toBe('admin')

    // Re-entering the locked page (a reload of the URL it settled on) is
    // admitted — no second redirect.
    await router.push('/locked?reason=role&role=admin&from=%2Fadmin%2Fusers')
    expect(router.currentRoute.value.name).toBe('locked-route')
  })

  it('lets a caller who holds the role through to the route, end to end', async () => {
    // The other half of the contract: the fix must not over-deny. An admin
    // deep-linking the same page the viewer was refused must land on it.
    decodeJwtPayload.mockReturnValue({ org_role: 'admin' })
    setAccessToken('opaque-test-token')
    await router.push({ name: 'dashboard' })

    await router.push('/admin/users')

    expect(router.currentRoute.value.name).toBe('admin-users')
    expect(router.currentRoute.value.path).toBe('/admin/users')
  })

  it('lands an entitlement-denied navigation on /locked with the entitlement copy, unchanged', async () => {
    decodeJwtPayload.mockReturnValue({ org_role: 'admin' })
    planStore.hasEntitlement.mockReturnValue(false)
    setAccessToken('opaque-test-token')
    await router.push({ name: 'dashboard' })

    await router.push('/settings/sso')

    expect(router.currentRoute.value.name).toBe('locked-route')
    expect(router.currentRoute.value.query.reason).toBe('entitlement')
    expect(router.currentRoute.value.query.entitlement).toBe('identity')
    // An entitlement lock must NOT name a role: the entitlement copy never
    // renders one, and the URL must stay exactly what FAR-2664 produced.
    expect(router.currentRoute.value.query.role).toBeUndefined()
  })
})
