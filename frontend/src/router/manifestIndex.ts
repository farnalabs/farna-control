import manifest from '@/manifest.yaml'
import type { RouteMeta } from 'vue-router'

/**
 * One route entry as declared in the product manifest
 * (`frontend/src/manifest.yaml`). The manifest is the canonical source for a
 * route's breadcrumb, test id, roles, entitlement, permissions and feature
 * flag; the router hydrates `to.meta` from it so the guard and the sidebar
 * read one registry.
 *
 * FAR-2943: extracted from `router/index.ts` verbatim (index construction
 * included) so the router module stays under its complexity-budget line
 * ceiling. Behaviour is unchanged — this module owns the lookup tables and the
 * manifest-binding helpers that read them.
 */
export interface ManifestEntry {
  name: string
  breadcrumb: string
  parent: string | null
  testid: string
  required_roles: string[] | null
  required_entitlement: string | null
  required_permissions: string[] | null
  feature_flag: string | null
  visibility?: 'public' | 'public_preview' | 'private_preview' | 'in_dev'
  system_admin_only?: boolean
  sidebar_group?: string | null
}

type ManifestRoute = ManifestEntry & { path: string }

/**
 * The manifest-binding surface of a navigation target.
 *
 * Declared structurally rather than as `RouteLocationNormalized` so the
 * exported helpers can also be driven with partial route objects in unit tests
 * (the router's own call sites pass a real navigation target, which satisfies
 * this shape).
 */
export interface ManifestRouteTarget {
  name?: unknown
  path: string
  fullPath?: string
  meta: RouteMeta
  matched?: ReadonlyArray<{ name?: unknown; path: string }>
}

export const manifestRoutes = (manifest as { routes?: Record<string, ManifestEntry> })?.routes ?? {}
export const manifestSidebarGroups = (manifest as { sidebar_groups?: Record<string, { system_admin_only?: boolean }> })?.sidebar_groups ?? {}
export const manifestByName = new Map<string, ManifestEntry & { path: string }>()
// FAR-1950: the same entries indexed by their manifest path. A navigation can
// resolve to a route record whose `name` is undefined (a named parent with an
// unnamed, empty-path default child — Vue Router R0103), so the path index is
// the fallback that keeps the gate bound to the record the manifest describes.
export const manifestByPath = new Map<string, ManifestEntry & { path: string }>()
export const manifestPathToName = new Map<string, string>()
for (const [path, entry] of Object.entries(manifestRoutes)) {
  if (!entry) continue
  const withPath = { ...entry, path }
  manifestByPath.set(path, withPath)
  if (entry.name) {
    manifestByName.set(entry.name, withPath)
    manifestPathToName.set(path, entry.name)
  }
}

/**
 * Resolve the manifest entry for a navigation target.
 *
 * The primary key is the route *name* (the manifest registry is name-keyed).
 * FAR-1950: a route can be a named parent with an unnamed, empty-path default
 * child (Vue Router R0103) - Vue Router then resolves the navigation to the
 * child, so `to.name` is `undefined` and a name-only lookup silently dropped
 * the gate (it never ran for /admin/runners/{profiles,concurrency}). Fall back
 * to the deepest `to.matched` record that is either named in the manifest or
 * whose full path is a manifest key, so the gate hydrates from whichever
 * record the manifest actually describes.
 */
export function resolveManifestEntry(to: ManifestRouteTarget): ManifestRoute | undefined {
  if (typeof to.name === 'string') {
    const byName = manifestByName.get(to.name)
    if (byName) return byName
  }
  // `to.matched` is always present on a real navigation, but the exported
  // helpers are also driven with partial route objects in unit tests - stay
  // tolerant rather than throwing (a throw is caught by the guard and would
  // redirect to the dashboard).
  const matched = to.matched ?? []
  for (let i = matched.length - 1; i >= 0; i -= 1) {
    const record = matched[i]
    if (typeof record.name === 'string') {
      const byName = manifestByName.get(record.name)
      if (byName) return byName
    }
    const byPath = manifestByPath.get(record.path)
    if (byPath) return byPath
  }
  return undefined
}

/**
 * The hydrated route meta carries a manifest-declared gate signal (role /
 * tier / system admin / permissions).
 *
 * This is the hydration-success half of the FAR-1950 fail-closed check: a
 * signal present on `to.meta` proves `hydrateManifestMeta` reached this route,
 * so the backstop must NOT fire. It deliberately mirrors
 * `entryCarriesGate`'s declared signals - including `required_permissions`,
 * which `enforceRoleTierVisibility` does not itself enforce (permissions are a
 * sidebar concern) but which `hydrateManifestMeta` copies onto `to.meta`.
 * Without it the two halves disagree: a permissions-only gate would look
 * "declared but unhydrated" and fail-closed redirect even a user holding the
 * permission.
 */
function metaCarriesGate(meta: RouteMeta | undefined): boolean {
  return Boolean(
    meta?.requiresSystemAdmin ||
      meta?.requiredRoles?.length ||
      meta?.requiredEntitlement ||
      meta?.requiredPermissions?.length ||
      meta?.visibility === 'private_preview' ||
      meta?.visibility === 'in_dev',
  )
}

/**
 * The manifest entry *declares* a gate. Mirrors the signals
 * `hydrateManifestMeta` reads: role, tier, permissions, route-level
 * `system_admin_only`, or a system-admin sidebar group. Deliberately NOT the
 * hydrated `to.meta` - this is the manifest-side half of the FAR-1950
 * fail-closed check.
 */
export function entryCarriesGate(entry: ManifestEntry | undefined): boolean {
  if (!entry) return false
  const groupId = entry.sidebar_group
  return Boolean(
    entry.required_entitlement ||
      entry.required_roles?.length ||
      entry.required_permissions?.length ||
      entry.visibility === 'private_preview' ||
      entry.visibility === 'in_dev' ||
      entry.system_admin_only ||
      (groupId && manifestSidebarGroups[groupId]?.system_admin_only),
  )
}

/**
 * The manifest path a navigation corresponds to, derived independently of
 * `resolveManifestEntry`: by `to.path` / the matched route record paths - the
 * raw path index, never a name lookup. Used by the fail-closed backstop.
 */
function manifestPathForRoute(to: ManifestRouteTarget): string | undefined {
  const matched = to.matched ?? []
  for (let i = matched.length - 1; i >= 0; i -= 1) {
    const recordPath = matched[i].path
    if (manifestByPath.has(recordPath)) return recordPath
  }
  if (manifestByPath.has(to.path)) return to.path
  return undefined
}

/**
 * FAR-1950: fail closed when the manifest declares a gate for this route but
 * hydration left `to.meta` ungated - the silent-fail-open shape that let
 * /admin/runners/{profiles,concurrency} render without enforcing anything.
 *
 * Returns the manifest path that should have been gated, or `undefined` when
 * the navigation is consistent (either the meta is already gated, or the
 * manifest declares no gate for this path). The caller warns and redirects;
 * this is the structural form of "fail closed, log it".
 */
export function findUnhydratedGatedManifestPath(to: ManifestRouteTarget): string | undefined {
  if (metaCarriesGate(to.meta)) return undefined
  const manifestPath = manifestPathForRoute(to)
  if (!manifestPath) return undefined
  return entryCarriesGate(manifestRoutes[manifestPath]) ? manifestPath : undefined
}

/**
 * Hydrate to.meta fields from the manifest registry so downstream guards
 * and breadcrumb logic see a single canonical source. Manifest entries are
 * keyed by route *name*; the parent path is resolved to a route name via
 * manifestPathToName. Routes that resolve to an unnamed child are resolved
 * from `to.matched` (FAR-1950 - see `resolveManifestEntry`).
 */
export function hydrateManifestMeta(to: ManifestRouteTarget): void {
  const entry = resolveManifestEntry(to)
  if (!entry) return

  to.meta.breadcrumb = entry.breadcrumb
  to.meta.testid = entry.testid
  to.meta.requiredRoles = entry.required_roles ?? undefined
  to.meta.requiredEntitlement = entry.required_entitlement ?? undefined
  to.meta.requiredPermissions = entry.required_permissions ?? undefined
  to.meta.featureFlag = entry.feature_flag ?? undefined
  to.meta.visibility = entry.visibility ?? undefined
  to.meta.parent = entry.parent
    ? (manifestPathToName.get(entry.parent) ?? entry.parent)
    : undefined

  // FAR-938: derive requiresSystemAdmin from the manifest so the router gate
  // can never drift from it. A route is gated when EITHER its own route entry
  // carries `system_admin_only: true` OR its sidebar group has
  // `system_admin_only: true` - the two signals OR together.
  // NOTE: the SIDEBAR filter (config/navigation.ts) honours BOTH signals too
  // (FAR-1796), so the router gate and the sidebar cannot disagree.
  if (entry.path) {
    const routeEntry = manifestRoutes[entry.path]
    const groupId = routeEntry?.sidebar_group
    if (routeEntry?.system_admin_only || (groupId && manifestSidebarGroups[groupId]?.system_admin_only)) {
      to.meta.requiresSystemAdmin = true
    }
  }
}
