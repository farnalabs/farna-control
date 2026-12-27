/**
 * FAR-2605 — structural guard for the ratified sidebar shape.
 *
 * The sidebar is driven entirely by `frontend/src/manifest.yaml`, so a
 * regroup is a pure data edit: nothing in the code says "these are the nav
 * rows". That makes a dropped row invisible — delete one `sidebar_group` line
 * and the page silently leaves the nav with every other gate green.
 *
 * This spec pins membership explicitly against the REAL manifest (no mock), so
 * a future regroup has to state its intent here before it can ship. The
 * expectations are one route path per line, ordered exactly as the sidebar
 * renders them, so a reviewer can diff the shape.
 *
 * The arithmetic the ratified shape rests on:
 *
 * - 44 rendered grouped rows: the 42-row sidebar shape plus the Workspace
 *   rules row in CONTROLS and the Agents row in CONFIGURATION,
 * - + 4 detail routes that must keep a `sidebar_group` so the manifest
 *   validators resolve (`/runs/:id`, `/runs/:id/activity`, `/admin/errors/:id`,
 *   `/variants/compare/:batchId`) — they are skipped from rendering by
 *   `type: detail_page`,
 * - = 48 routes carrying a `sidebar_group`,
 * - + 1 pinned route (`/`) = 49 accounted routes,
 * - of which 44 + 1 pinned = 45 are rendered rows.
 */
import { describe, it, expect } from 'vitest'
import manifest from '../manifest.yaml'
import enUS from '../locales/en-US.js'
import {
  getNavGroups,
  isNavItemVisible,
  type NavVisibilityContext,
} from '../config/navigation'

interface ManifestRouteEntry {
  name?: string
  type?: string
  sidebar_group?: string | null
  sidebar_order?: number | null
  sidebar_pinned?: boolean | null
  visibility?: string | null
}

interface ManifestGroupEntry {
  label?: string
  labelKey?: string
}

const routes = (manifest as { routes: Record<string, ManifestRouteEntry> }).routes
const groups = (manifest as { sidebar_groups: Record<string, ManifestGroupEntry> }).sidebar_groups

/**
 * The rendered rows of each group, in `sidebar_order` order. 44 paths.
 * Rendered order is asserted because the ticket ratifies "most-used first".
 */
const EXPECTED_GROUPED_ROWS: Record<string, string[]> = {
  pipelines: [
    '/pipelines',
    '/library',
    '/schemas',
    '/admin/parameter-schemas',
    '/settings/triggers',
    '/admin/trigger-events',
  ],
  controls: [
    '/governance',
    '/workspace-rules',
    '/settings/guardrails',
    '/checks',
  ],
  runs: [
    '/runs',
    '/settings/hitl-review',
    '/evidence',
    '/analytics',
    '/admin/errors',
    '/admin/audit',
    '/admin/costs',
    '/risk-assessment',
    '/admin/compliance/evidence-index',
    '/variants/compare',
  ],
  configuration: [
    '/admin/connectors',
    '/admin/model-backends',
    '/admin/runners/profiles',
    '/agents',
    '/settings/mcp',
    '/admin/features',
  ],
  administration: [
    '/admin/users',
    '/admin/org',
    '/settings/license',
    '/settings/email',
    '/settings/teams',
    '/settings/sso',
    '/admin/evidence-redaction',
    '/admin/air-gap',
    '/admin/update-check',
  ],
  system: [
    '/settings/runtime-config',
    '/settings/rate-limits',
    '/settings/observability',
    '/settings/error-forwarders',
    '/admin/run-retention',
    '/admin/housekeeping',
    '/settings/monitoring',
    '/admin/system/config',
    '/admin/system/orgs',
  ],
}

/**
 * Detail routes that keep a `sidebar_group` reference (never rendered).
 * Their group must track the list page they belong to, or the manifest
 * validators (and the router's system-admin derivation) resolve against a
 * group that no longer exists.
 */
const EXPECTED_DETAIL_GROUP_ROUTES: Record<string, string[]> = {
  pipelines: ['/runs/:id'],
  runs: ['/admin/errors/:id', '/runs/:id/activity', '/variants/compare/:batchId'],
}

/** Every route path carrying a `sidebar_group` — 44 rendered + 4 detail. */
const EXPECTED_GROUPED_PATHS = Object.keys(EXPECTED_GROUPED_ROWS).reduce<string[]>(
  (paths, group) => paths.concat(EXPECTED_GROUPED_ROWS[group], EXPECTED_DETAIL_GROUP_ROUTES[group] ?? []),
  [],
)

/** Routes deliberately removed from the nav: reachable elsewhere, never rows. */
const EXPECTED_REMOVED_FROM_NAV = [
  '/notifications',
  '/settings/notifications',
  '/system-maps',
  '/determination',
  '/runs/diff',
  '/admin/plugins',
  '/admin/node-categories',
  '/admin/assistant',
  '/settings/assistant',
  '/feedback/inbox',
  '/admin/notification-delivery',
  '/lifecycle-maps',
  '/admin/evidence',
]

function routesInGroup(group: string): string[] {
  return Object.entries(routes)
    .filter(([, route]) => route.sidebar_group === group && route.type !== 'detail_page')
    .sort((a, b) => (a[1].sidebar_order ?? 0) - (b[1].sidebar_order ?? 0))
    .map(([path]) => path)
}

function detailRoutesInGroup(group: string): string[] {
  return Object.entries(routes)
    .filter(([, route]) => route.sidebar_group === group && route.type === 'detail_page')
    .map(([path]) => path)
    .sort()
}

describe('manifest nav membership (FAR-2605)', () => {
  it('renders exactly the ratified 44 rows, in order, across the 6 groups', () => {
    for (const [group, expected] of Object.entries(EXPECTED_GROUPED_ROWS)) {
      expect(routesInGroup(group), `rendered rows of sidebar group '${group}'`).toEqual(expected)
    }
  })

  it('keeps a group reference on every detail route that needs one', () => {
    for (const [group, expected] of Object.entries(EXPECTED_DETAIL_GROUP_ROUTES)) {
      expect(detailRoutesInGroup(group), `detail routes of sidebar group '${group}'`).toEqual(expected)
    }
  })

  it('carries a sidebar_group on exactly the expected 48 routes', () => {
    const actual = Object.entries(routes)
      .filter(([, route]) => Boolean(route.sidebar_group))
      .map(([path]) => path)
      .sort()

    expect(actual).toEqual([...EXPECTED_GROUPED_PATHS].sort())
    // 44 rendered rows + 4 detail references = 48; a future regroup that drops
    // a shipped page fails here rather than silently leaving the sidebar.
    expect(actual).toHaveLength(48)
    expect(EXPECTED_GROUPED_PATHS).toHaveLength(48)
  })

  it('pins exactly the Dashboard, and nothing else', () => {
    const pinned = Object.entries(routes)
      .filter(([, route]) => route.sidebar_pinned === true)
      .map(([path]) => path)

    expect(pinned).toEqual(['/'])
  })

  it('never declares a route as both pinned and grouped', () => {
    const both = Object.entries(routes)
      .filter(([, route]) => route.sidebar_pinned === true && Boolean(route.sidebar_group))
      .map(([path]) => path)

    expect(both).toEqual([])
  })

  it('keeps the removed routes out of the nav entirely', () => {
    for (const path of EXPECTED_REMOVED_FROM_NAV) {
      const route = routes[path]
      expect(route, `${path} must still exist as a route`).toBeDefined()
      expect(route.sidebar_group ?? null, `${path} must carry no sidebar_group`).toBeNull()
      expect(route.sidebar_pinned ?? false, `${path} must not be pinned`).toBe(false)
    }
  })

  it('gives every declared group a labelKey that resolves in en-US', () => {
    // FAR-2605 deleted navigation.ts's groupLabelKeyMap: the manifest labelKey
    // is now the ONLY source of a translated group label, so an unset or
    // unresolvable key would render the raw key string in the sidebar.
    const locale = enUS as unknown as Record<string, unknown>
    const resolves = (key: string): boolean =>
      key
        .split('.')
        .reduce<unknown>((node, part) => (node as Record<string, unknown> | undefined)?.[part], locale) !== undefined

    const unresolved = Object.entries(groups)
      .filter(([, group]) => !group.labelKey || !resolves(group.labelKey))
      .map(([id, group]) => `${id} -> ${group.labelKey ?? '(none)'}`)

    expect(unresolved).toEqual([])
  })

  it('accounts for every nav row: 44 grouped + 1 pinned = 45 rows, next to 48 group-carrying routes', () => {
    const renderedGroupedRows = Object.values(EXPECTED_GROUPED_ROWS).reduce((sum, rows) => sum + rows.length, 0)
    const detailGroupRoutes = Object.values(EXPECTED_DETAIL_GROUP_ROUTES).reduce((sum, rows) => sum + rows.length, 0)
    const pinnedRows = Object.entries(routes).filter(([, route]) => route.sidebar_pinned === true).length

    // FAR-2605's 51 rows, minus FAR-3300's 9 removed nav rows (FAR-3346 added
    // the feature-flags row as Features; FAR-3488 moved it to CONFIGURATION).
    expect(renderedGroupedRows + pinnedRows).toBe(45)
    expect(renderedGroupedRows + detailGroupRoutes).toBe(48)
  })

  it('hides System Config from the sidebar until developer mode is on', () => {
    const path = '/admin/system/config'
    const route = routes[path]
    expect(route, `${path} must stay a declared route`).toBeDefined()
    expect(route.visibility).toBe('unreleased')

    const item = getNavGroups()
      .flatMap((group) => group.items)
      .find((candidate) => candidate.to === path)
    if (!item) throw new Error(`${path} must contribute a sidebar nav item`)

    const context: NavVisibilityContext = {
      isSystemAdmin: true,
      userRole: 'admin',
      userPermissions: [],
      devMode: false,
      tierInfoLoaded: true,
      planLoaded: true,
      isEntitlementGranted: () => true,
      isDemoSession: false,
      isFeatureEnabled: () => true,
    }
    expect(isNavItemVisible(item, context)).toBe(false)
    expect(isNavItemVisible(item, { ...context, devMode: true })).toBe(true)
  })
})
