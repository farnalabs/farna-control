import { test, expect, loginAsAdmin } from './setup/fixtures'

/**
 * Regressions found by the nightly explorer (FAR-2707), guarded so the crawler
 * keeps the signal and a future change cannot reintroduce them silently.
 *
 * Finding: on `/evals` the page issued
 * `GET /api/v1/pipelines/{pipeline_id}/graph` for a pipeline id that no longer
 * exists and took a 404. `EvalsListView` joins node labels from each row's
 * pipeline graph and deliberately does not await that read (the list must be
 * usable before the graph arrives), so a stale row - an eval bound to a
 * deleted pipeline - produces a background 404 that no assertion would catch.
 * A missing pipeline is an expected, non-fatal miss for that best-effort join;
 * the request must not be sent, or at minimum must not 404.
 *
 * Vacuous-green note: this asserts an ABSENCE of 404 graph responses. On a
 * target whose seed has no eval rows bound to a node (the local mock API
 * answers `/api/v1/evals` with `{items: [], total: 0}`, and a fresh staging
 * seed may hold none), no graph request is issued and the test passes without
 * exercising the regression. That is why the eval-list request itself is
 * asserted first: the test proves the page loaded, and does not invent seed
 * data to make the guard look exercised.
 */

// Bound on the best-effort quiescence wait. The app shell holds a long-lived
// SSE stream to `/api/v1/events` open (the same constraint notifications.spec.ts
// documents), so `networkidle` can never be satisfied by a quiet connection
// count; the wait exists only to give the not-awaited graph join time to land,
// and it is bounded so a page that never quiesces still reaches the assertion.
const NETWORK_SETTLE_TIMEOUT_MS = 5_000

// Exact path, so the node-targeted `PATCH .../graph/nodes/{node_id}` write and
// the `.../snapshots` reads cannot match.
const PIPELINE_GRAPH_PATH = /^\/api\/v1\/pipelines\/[^/]+\/graph$/

test.describe('Evals network regressions', { tag: '@regression' }, () => {
  test(
    'the evals list never takes a 404 for a missing pipeline graph',
    { tag: '@regression' },
    async ({ page, env }) => {
      await loginAsAdmin(page, env)

      const graphResponses: Array<{ url: string; status: number }> = []
      let evalsListLoaded = false

      // Attached BEFORE the navigation so no response can be missed.
      page.on('response', (response) => {
        const pathname = new URL(response.url()).pathname
        if (pathname === '/api/v1/evals') evalsListLoaded = true
        if (PIPELINE_GRAPH_PATH.test(pathname)) {
          graphResponses.push({ url: response.url(), status: response.status() })
        }
      })

      await page.goto('/evals', { waitUntil: 'domcontentloaded' })

      // Prove the route actually rendered its list: without this the absence
      // assertion below would pass on a page that never mounted.
      await expect
        .poll(() => evalsListLoaded, {
          message: 'The evals list must request GET /api/v1/evals on load',
        })
        .toBe(true)

      // The graph join is not awaited by the list, so it may still be in flight
      // when the list response lands. Wait for quiescence, bounded.
      await page
        .waitForLoadState('networkidle', { timeout: NETWORK_SETTLE_TIMEOUT_MS })
        .catch(() => {})

      // The guarded regression, with the failing URL(s) named in the message.
      const notFound = graphResponses
        .filter((response) => response.status === 404)
        .map((response) => `404 GET ${response.url}`)
      expect(
        notFound,
        'The evals list requested the graph of a pipeline that no longer exists',
      ).toEqual([])
    },
  )
})
