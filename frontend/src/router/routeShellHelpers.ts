import type { RouteMeta } from 'vue-router'

/**
 * Shell-level route helpers extracted from `router/index.ts` so the router
 * module keeps within its complexity/line budget. `router/index.ts`
 * re-exports both so existing `import { ... } from '../router'` callers and
 * tests are unaffected.
 */

/**
 * Move focus to the newly entered route's content.
 *
 * The page heading is the preferred target. A route that renders no
 * `[data-page-heading]` (a bare `/assistant`, for example) otherwise leaves
 * focus on the outgoing view's detached element, so the shell `<main>` carries
 * `tabindex="-1"` as the deterministic fallback: programmatically focusable,
 * never tab-reachable. Focusing a landmark rather than the heading is also
 * what keeps a skip-link target honest.
 */
export function focusRouteContent() {
  const target =
    document.querySelector<HTMLElement>('[data-page-heading]') ??
    document.querySelector<HTMLElement>('[data-main-landmark]')
  if (target && document.activeElement !== target && !target.contains(document.activeElement)) {
    target.focus({ preventScroll: true })
  }
}

/**
 * The `document.title` for a navigated route.
 *
 * A route with neither a manifest `title` nor a breadcrumb label falls back to
 * the bare product name rather than repeating it as "<product> | <product>".
 */
export function documentTitleFor(meta: RouteMeta): string {
  const pageTitle = meta.title ?? meta.breadcrumb
  return pageTitle ? `${pageTitle} | Farna Control` : 'Farna Control'
}
