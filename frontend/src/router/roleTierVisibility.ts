/**
 * The role / ENTITLEMENT / visibility access decision, extracted from the
 * navigation guard so it is pure and exhaustively testable.
 *
 * `router/index.ts` owns the effectful edges: decoding the access token,
 * resolving the caller's permissions, fetching the plan when the decision needs
 * it, warning about a hidden surface, and building the locked-page target. This
 * module owns everything that decides WHETHER a navigation may proceed and
 * WHERE it is sent when it may not, so the guard is a thin caller.
 *
 * The gates run in the shipped order, and that order IS the contract:
 *
 *   1. instance admin  `meta.requiresSystemAdmin`  -> /locked (system_admin)
 *   2. permissions     `meta.requiredPermissions`  -> dashboard
 *   3. role            `meta.requiredRoles` (any-of) -> /locked (role)
 *   4. entitlement     `meta.requiredEntitlement`  -> /locked (entitlement)
 *   5. hidden surface  `meta.visibility` + devMode -> dashboard (+ a warning)
 *
 * Two of the inputs are resolved asynchronously (the permission list and the
 * plan snapshot), and resolving one is a network call that must not happen
 * unless an earlier gate has already admitted the caller. A caller therefore
 * evaluates the decision, supplies the input named by a `defer`, and evaluates
 * again: the evaluator itself performs no I/O and cannot observe the caller's
 * stores. `defer` is returned in gate order, at most once per input.
 */

/** Why a navigation was refused by a gate that can explain itself. */
export type RoleTierLockReason = 'entitlement' | 'role' | 'system_admin'

/** The locked-page reasons a disabled feature flag produces. */
export type FeatureLockedReason =
  | 'feature_instance'
  | 'feature_organisation'
  | 'feature_unknown'

/**
 * The reason a route is locked, as the locked page (`LockedRouteView`) reads
 * it from `reason`. `feature_*` values are the flag-gate reasons; the rest are
 * the role / entitlement / instance-admin refusals.
 */
export type LockedRouteReason =
  | 'entitlement'
  | 'role'
  | 'system_admin'
  | FeatureLockedReason

/** A feature-flag reason that means the flag is off (not the enabled case). */
export type DisabledFeatureFlagReason =
  | 'disabled-by-instance'
  | 'disabled-by-organisation'
  | 'unknown'

/** The locked-page reason for a resolved-but-disabled feature flag. */
export function featureLockReason(reason: DisabledFeatureFlagReason): FeatureLockedReason {
  switch (reason) {
    case 'disabled-by-organisation':
      return 'feature_organisation'
    case 'disabled-by-instance':
      return 'feature_instance'
    case 'unknown':
      return 'feature_unknown'
  }
}

/**
 * Why a navigation was bounced to the dashboard. Both are deliberately silent
 * refusals whose cause cannot be stated truthfully — see the FAR notes on each
 * gate below.
 */
export type RoleTierDashboardReason = 'permissions' | 'hidden_surface'

/** What the caller may do with the navigation. */
export type RoleTierOutcome =
  | { outcome: 'allow' }
  | { outcome: 'locked'; reason: RoleTierLockReason }
  | { outcome: 'dashboard'; reason: RoleTierDashboardReason }

/**
 * The decision, or a request for one more input. `needs` names the gate the
 * evaluator stopped at: `'permissions'` for the resolved permission list,
 * `'plan'` for the plan snapshot.
 */
export type RoleTierDecision =
  | RoleTierOutcome
  | { outcome: 'defer'; needs: 'permissions' | 'plan' }

/**
 * The subset of a route's meta this decision reads. Structural on purpose: the
 * router passes its (wider) `RouteMeta` straight in, and this module never
 * imports vue-router.
 */
export interface RoleTierMeta {
  requiresSystemAdmin?: boolean
  requiredRoles?: readonly string[]
  requiredEntitlement?: string
  visibility?: 'public' | 'public_preview' | 'unreleased'
}

/**
 * The plan facts the entitlement and visibility gates read, snapshotted AFTER
 * any fetch the guard performed (an org whose plan resolves during the guard
 * must be judged on the resolved payload, not on the pre-fetch default).
 */
export interface RoleTierPlanFacts {
  loaded: boolean
  devMode: boolean
  // FAR-535: a demo session never sees unreleased surfaces, even when the
  // instance runs with developer mode enabled. The sidebar enforces the same
  // rule (`isNavItemVisible`), so the router guard must refuse a direct
  // navigation identically instead of relying on the nav to hide the link.
  isDemoSession: boolean
  hasEntitlement: (entitlement: string) => boolean
}

/**
 * Everything the decision reads. `null` on an async-resolved input means "not
 * resolved yet" — evaluate, and the evaluator will name it in a `defer`.
 */
export interface RoleTierFacts {
  meta: RoleTierMeta | undefined
  isSystemAdmin: boolean
  orgRole: unknown
  hasRequiredPermission: boolean | null
  plan: RoleTierPlanFacts | null
}

/** An unreleased surface that is only reachable while developer mode is on. */
export function isHiddenSurface(meta: RoleTierMeta | undefined): boolean {
  return meta?.visibility === 'unreleased'
}

/**
 * Whether the decision needs the plan snapshot at all. ENTITLEMENT and the
 * hidden-surface check are the only gates that read it, so an ordinary route
 * never triggers a plan fetch. `Boolean(...)` preserves the guard's shipped
 * semantics: only a TRUTHY `requiredEntitlement` opens a licence gate, so a
 * present-but-empty string is treated as no gate (pinned by the unit tests).
 */
export function needsPlan(meta: RoleTierMeta | undefined): boolean {
  return Boolean(meta?.requiredEntitlement) || isHiddenSurface(meta)
}

/**
 * Build the initial facts from the decoded token claims.
 *
 * An undecodable token (`null`) is an anonymous caller: not a system admin and
 * holding no role. `is_system_admin` is read for truth rather than compared to
 * `true`, exactly as the guard always has.
 */
export function roleTierFacts(
  meta: RoleTierMeta | undefined,
  payload: Record<string, unknown> | null | undefined,
): RoleTierFacts {
  return {
    meta,
    isSystemAdmin: Boolean(payload?.is_system_admin),
    orgRole: payload?.org_role,
    hasRequiredPermission: null,
    plan: null,
  }
}

/**
 * The console message for a hidden surface that bounced because developer mode
 * is off (FAR-2248). The bounce is by design (FAR-542 MVP cut), but a silent
 * one is indistinguishable from a bug, so the cause is named.
 */
export function hiddenSurfaceWarning(
  routeName: unknown,
  visibility: unknown,
  demoSession = false,
): string {
  if (demoSession) {
    return `[router] ${String(routeName)} is an ${String(visibility)} surface and is hidden in a demo session; redirecting to the dashboard`
  }
  return `[router] ${String(routeName)} is an ${String(visibility)} surface and dev mode is off; redirecting to the dashboard`
}

/**
 * Decide the navigation, in gate order.
 *
 * Every refusal is expressed as data — this function never redirects, warns or
 * fetches. Precedence is the shipped precedence: an instance-admin refusal
 * outranks a permission refusal, which outranks a role refusal, which outranks
 * an entitlement refusal, which outranks the hidden-surface bounce.
 */
export function decideRoleTierVisibility(facts: RoleTierFacts): RoleTierDecision {
  const meta = facts.meta

  if (meta?.requiresSystemAdmin && !facts.isSystemAdmin) {
    // FAR-2688: an instance-admin refusal is not a broken application — it is
    // named on the locked page (which is not in the manifest, so it carries no
    // gate of its own and this cannot loop), not bounced to the Dashboard.
    return { outcome: 'locked', reason: 'system_admin' }
  }

  if (facts.hasRequiredPermission === null) {
    return { outcome: 'defer', needs: 'permissions' }
  }

  if (!facts.hasRequiredPermission) {
    // FAR-2688 (deliberate): a permission refusal keeps the Dashboard bounce.
    // Unlike role / instance-admin / tier — all decided from OBSERVED token
    // claims or a resolved tier — the permission list is resolved
    // asynchronously and FAILS CLOSED: `fetchPermissions` sets
    // `permissionsSource='unavailable'` with an empty list on a 4xx/5xx/
    // timeout, which is indistinguishable here from a caller who genuinely
    // holds none (stores/planStore.ts, FAR-2020). Explaining "your role cannot
    // open this" would therefore assert a role change is needed during a
    // transient fetch failure, when a retry is the actual fix. An explanation
    // needs the unknown state separated from the observed one first; until
    // then a silent bounce states nothing false.
    return { outcome: 'dashboard', reason: 'permissions' }
  }

  const requiredRoles = meta?.requiredRoles
  if (requiredRoles?.length) {
    const orgRole = facts.orgRole
    if (typeof orgRole !== 'string' || !requiredRoles.includes(orgRole)) {
      // FAR-2687: a role denial is not a broken application, exactly like a
      // below-tier one — the locked page names the role the caller needs and
      // the administrator who can grant it.
      return { outcome: 'locked', reason: 'role' }
    }
  }

  if (!needsPlan(meta)) return { outcome: 'allow' }

  const plan = facts.plan
  if (plan === null) {
    return { outcome: 'defer', needs: 'plan' }
  }

  const entitlement = meta?.requiredEntitlement
  if (
    entitlement &&
    // Entitlement check keyed on PLAN KNOWLEDGE, not flag-map emptiness
    // (FAR-1809 / FAR-2665). The two distinct states:
    //   - KNOWN: a payload applied, so the licence answer is observed truth.
    //     `loaded` is set together with the plan context, so a resolved
    //     UNENTITLED org must still be refused — an empty flag map says
    //     nothing about the grant.
    //   - UNKNOWN: no server payload has ever applied (fetch failed -> flags
    //     source 'unavailable', `loaded` stays false). Refusing on the
    //     bootstrap default would bounce licensed users to the locked page on
    //     a transient /plan failure — the exact wrong-tier defect FAR-1809
    //     removed. Fail open here; the backend 402 still enforces the real
    //     licence on the gated API routes.
    plan.loaded &&
    !plan.hasEntitlement(entitlement)
  ) {
    // FAR-2664: the caller is otherwise permitted — this route is simply
    // outside their licence. Show the capability and the upgrade path instead
    // of a silent dashboard bounce.
    return { outcome: 'locked', reason: 'entitlement' }
  }

  if (isHiddenSurface(meta) && (!plan.devMode || plan.isDemoSession)) {
    // FAR-2248: a hidden unreleased surface bounces to the dashboard by design.
    // The devMode/visibility branch is deliberately NOT flipped the way the
    // entitlement gate is: an unreleased surface stays hidden when dev
    // mode is unknown, which is the safe default for a hidden surface.
    // FAR-535: a demo session is refused the same way even on a dev-mode
    // instance - the sidebar hides the link, and the guard must refuse the
    // direct navigation too.
    return { outcome: 'dashboard', reason: 'hidden_surface' }
  }

  return { outcome: 'allow' }
}
