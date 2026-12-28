import { test, expect, loginAsAdmin } from './setup/fixtures'

/**
 * Regressions found by the nightly explorer (FAR-2707), guarded so the crawler
 * keeps the signal and a future change cannot reintroduce them silently.
 *
 * Finding: on `/checks` the page issued
 * `GET /api/v1/pipelines/{pipeline_id}/graph` for a pipeline id that no longer
 * exists and took a 404. `ChecksListView` joins node labels from each row's
 * pipeline graph and deliberately does not await that read (the list must be
 * usable before the graph arrives), so a stale row - an check bound to a
 * deleted pipeline - produced a background 404 that no assertion caught.
 *
 * The fix: the join is bounded to the pipelines the page actually loaded, so a
 * stale binding issues no graph request at all.
 *
 * Non-vacuity: the local mock seed (setup/fixtures.ts) serves an check page with
 * a row bound to MOCK_STALE_PIPELINE_ID - a pipeline the pipelines list does
 * NOT contain - and answers that pipeline's graph with 404, exactly like the
 * real backend does for a deleted pipeline. So on the local target this spec
 * fails against a build that still requests the stale graph (a 404 response and
 * a request for an unloaded id both appear) and passes only when the request is
 * never sent; the seed itself is asserted below so it cannot silently vanish.
 * On staging the two age-independent assertions still hold - no graph 404, and
 * every graph request belongs to a pipeline the list returned - so a stale row
 * in a real seed is caught there too.
 */

// Bound on the best-effort quiescence wait. The app shell holds a long-lived
// SSE stream to `/api/v1/events` open (the same constraint notifications.spec.ts
// documents), so `networkidle` can never be satisfied by a quiet connection
// count; the wait exists only to give the not-awaited graph join time to land,
// and it is bounded so a page that never quiesces still reaches the assertion.
const NETWORK_SETTLE_TIMEOUT_MS = 5_000

// Exact path, so the node-targeted `PATCH .../graph/nodes/{node_id}` write and
// the `.../snapshots` reads cannot match.
const PIPELINE_GRAPH_PATH = /^\/api\/v1\/pipelines\/([^/]+)\/graph$/

// The local mock seed's deliberately stale pipeline (setup/fixtures.ts
// MOCK_STALE_PIPELINE_ID). Kept as a literal here so a change to the seed's
// id is a visible test failure rather than a silent loss of coverage.
const STALE_PIPELINE_ID = '00000000-0000-4000-8000-00000000dea1'

type JsonRecord = Record<string, unknown>

function asRecords(value: unknown): JsonRecord[] {
  return Array.isArray(value)
    ? value.filter((entry): entry is JsonRecord => typeof entry === 'object' && entry !== null)
    : []
}

function itemsOf(value: unknown): JsonRecord[] {
  return value !== null && typeof value === 'object' ? asRecords((value as JsonRecord).items) : []
}

test.describe('Checks network regressions', { tag: '@regression' }, () => {
  test(
    'the checks list requests no graph for a pipeline it did not load',
    { tag: '@regression' },
    async ({ page, env }) => {
      await loginAsAdmin(page, env)

      const graphRequests: Array<{ pipelineId: string; url: string; status: number }> = []
      const pipelineIds = new Set<string>()
      const bodyReads: Array<Promise<void>> = []
      let checksListLoaded = false
      let checkRowsBoundToNode = 0

      // Attached BEFORE the navigation so no response can be missed. The
      // bodies are read asynchronously and awaited below, before asserting.
      page.on('response', (response) => {
        const pathname = new URL(response.url()).pathname
        if (pathname === '/api/v1/checks') {
          checksListLoaded = true
          bodyReads.push(
            response
              .json()
              .then((body: unknown) => {
                checkRowsBoundToNode = itemsOf(body).filter(
                  (row) => typeof row.node_id === 'string' && row.node_id !== '',
                ).length
              })
              .catch(() => {}),
          )
        }
        if (pathname === '/api/v1/pipelines') {
          bodyReads.push(
            response
              .json()
              .then((body: unknown) => {
                for (const row of itemsOf(body)) {
                  if (typeof row.id === 'string') pipelineIds.add(row.id)
                }
              })
              .catch(() => {}),
          )
        }
        const graph = PIPELINE_GRAPH_PATH.exec(pathname)
        if (graph) {
          graphRequests.push({ pipelineId: graph[1], url: response.url(), status: response.status() })
        }
      })

      await page.goto('/checks', { waitUntil: 'domcontentloaded' })

      // Prove the route actually rendered its list: without this the absence
      // assertions below would pass on a page that never mounted.
      await expect
        .poll(() => checksListLoaded, {
          message: 'The checks list must request GET /api/v1/checks on load',
        })
        .toBe(true)

      // The graph join is not awaited by the list, so it may still be in flight
      // when the list response lands. Wait for quiescence, bounded.
      await page
        .waitForLoadState('networkidle', { timeout: NETWORK_SETTLE_TIMEOUT_MS })
        .catch(() => {})

      // Let the response bodies registered above settle before asserting.
      await Promise.all(bodyReads)

      if (env.name === 'local') {
        // The guard is only meaningful if the seed reaches the node-label join
        // and holds the stale binding the regression is about. Assert the seed
        // itself, so losing it fails loudly instead of passing vacuously.
        expect(
          checkRowsBoundToNode,
          'The local mock seed must serve an check row bound to a node (setup/fixtures.ts MOCK_CHECKS_PAGE)',
        ).toBeGreaterThan(0)
        expect(
          pipelineIds.has(STALE_PIPELINE_ID),
          `The pipelines list must NOT contain the stale pipeline ${STALE_PIPELINE_ID}`,
        ).toBe(false)
        expect(
          graphRequests.length,
          'The seeded check rows must drive at least one pipeline graph read',
        ).toBeGreaterThan(0)
      }

      // The guarded regression, with the failing URL(s) named in the message.
      const notFound = graphRequests
        .filter((response) => response.status === 404)
        .map((response) => `404 GET ${response.url}`)
      expect(
        notFound,
        'The checks list requested the graph of a pipeline that no longer exists',
      ).toEqual([])

      // The stronger, target-independent form: every graph read must belong to
      // a pipeline the same page actually loaded. On a build that joins every
      // distinct check `pipeline_id` this fails even where a stale graph happens
      // to answer 200.
      const unloaded = graphRequests
        .filter((request) => pipelineIds.size > 0 && !pipelineIds.has(request.pipelineId))
        .map((request) => `${request.status} GET ${request.url}`)
      expect(
        unloaded,
        'The checks list requested the graph of a pipeline its pipeline list did not return',
      ).toEqual([])
    },
  )
})
