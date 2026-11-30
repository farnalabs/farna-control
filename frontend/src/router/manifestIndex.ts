import manifest from '@/manifest.yaml'

/**
 * One route entry as declared in the product manifest
 * (`frontend/src/manifest.yaml`). The manifest is the canonical source for a
 * route's breadcrumb, test id, roles, entitlement, permissions and feature
 * flag; the router hydrates `to.meta` from it so the guard and the sidebar
 * read one registry.
 *
 * FAR-2943: extracted from `router/index.ts` verbatim (index construction
 * included) so the router module stays under its complexity-budget line
 * ceiling. Behaviour is unchanged — this module owns only the lookup tables.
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
