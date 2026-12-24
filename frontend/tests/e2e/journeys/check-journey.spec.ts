import { test, expect, loginAsAdmin } from '../setup/fixtures'
import {
  apiBaseFor,
  apiFetch,
  apiLogin,
  createPipeline,
  deleteCheckBestEffort,
  deletePipelineBestEffort,
  listChecks,
  uniqueName,
} from '../setup/realstack-api'

/**
 * Real-stack check-definition journey (FAR-1242 batch 3).
 *
 * Runs against the REAL backend (staging/app); skips the local target. The
 * checks/editor seam: an check definition is CREATED for a real pipeline
 * through the editor's form (POST /api/v1/checks, admin-gated), the editor's
 * list re-renders it, the backend lists it again, and the UI delete seam
 * drops it for good.
 *
 * Persisting an check definition writes no model calls and no runs — a
 * definition is configuration the engine later READS, so the journey is
 * deterministic and free on the shared instance. Cleanup deletes the check
 * (and the pipeline) inside finally.
 *
 * Precondition: the instance exposes the check surface (GET /checks 200);
 * otherwise the whole journey is skipped with a reason.
 */

test.describe('Real-stack journeys: check definition lifecycle', { tag: '@regression' }, () => {
  test.beforeEach(async ({ page, env }) => {
    test.skip(env.name === 'local', 'Real-stack journey — run with E2E_TARGET=staging (no API mocks here)')
    await page.addInitScript(() => {
      localStorage.setItem('assistant-panel-state', 'closed')
    })
  })

  test('creating an check definition through the editor persists it, and deleting removes it for good', { tag: '@regression' }, async ({ page, env }) => {
    const apiBase = apiBaseFor(env)
    const token = await apiLogin(env)
    const pipelineName = uniqueName('E2E Journey Check Pipeline')
    let pipelineId: string | null = null
    let checkId: string | null = null
    let deletedThroughUi = false

    try {
      // Precondition: the check surface is reachable in this plan tier. Probe
      // BEFORE minting the pipeline: GET /checks is gated by the plan
      // permission, so a tier that lacks checks would otherwise leave a
      // pipeline behind that only the finally-cleanup deletes.
      const precheck = await apiFetch(apiBase, token, 'GET', '/api/v1/checks')
      test.skip(precheck.status !== 200, `check surface unavailable on this target (GET /api/v1/checks -> ${precheck.status})`)

      const pipeline = await createPipeline(apiBase, token, pipelineName)
      pipelineId = pipeline.id

      await loginAsAdmin(page, env)

      // Open the editor already scoped to OUR pipeline via the ?pipeline_id=
      // deep link. Selecting the pipeline through the real select writes
      // ?pipeline_id= into the URL, and AppLayout keys the routed view by
      // route.fullPath (components/AppLayout.vue) — so that query write
      // remounts the whole view a beat later, re-resolving the deep link and
      // resetting the form. Typing into the create form during that window is
      // wiped by the remount. The deep link resolves once on mount (the query
      // already matches, so no second URL write/remount) and leaves the form
      // stable.
      await page.goto(`/checks/editor?pipeline_id=${pipeline.id}`)
      await expect(page.getByTestId('check-editor-pipeline'))
        .toContainText(pipelineName, { timeout: 30_000 })

      // Create through the real form: name + the lightweight regex type
      // (the default model_judge judge-config placeholder stays untouched).
      const checkName = uniqueName('E2E Journey CHECK_N')
      await page.getByTestId('check-editor-name').fill(checkName)
      // ADR 066 D19: mechanism first (Typed questions | Deterministic), then
      // the deterministic check type on its own axis.
      await page.getByTestId('check-editor-check-type').click()
      await page.locator('[data-value="deterministic"]').click()
      await page.getByTestId('check-editor-deterministic-type').click()
      await page.locator('[data-value="regex"]').click()
      await page.getByTestId('check-editor-config').fill('{}')
      await page.getByTestId('check-editor-save').click()

      // Observable effect: the editor confirms the creation and its list
      // re-renders the persisted definition.
      await expect(page.getByText(/Check created\./i)).toBeVisible({ timeout: 30_000 })
      const checkCard = page.locator('.card-base').filter({ hasText: checkName }).first()
      await expect(checkCard).toBeVisible({ timeout: 30_000 })
      // The card carries the persisted_TYPE badge from the backend shape
      // (a regex definition, not anything the user typed in).
      await expect(checkCard).toContainText('regex')

      // Persisted: the backend lists the new definition for this pipeline.
      const afterCreate = await listChecks(apiBase, token, pipeline.id)
      const created = afterCreate.items.find((e) => e.name === checkName)
      expect(created, 'created check must be returned by GET /api/v1/checks').toBeTruthy()
      expect(created?.check_type).toBe('regex')
      checkId = created?.id ?? null
      if (!checkId) throw new Error('[realstack] created check id could not be resolved')

      // Delete through the editor's real delete flow.
      await checkCard.getByTestId('check-editor-delete').click()
      await checkCard.getByTestId('check-editor-confirm-delete').click()
      deletedThroughUi = true

      // The list no longer renders the deleted check...
      await expect(checkCard).toHaveCount(0)
      // ...and the backend list dropped it for good.
      await expect.poll(async () => {
        const remaining = await listChecks(apiBase, token, pipeline.id)
        return remaining.items.some((e) => e.id === checkId)
      }, { timeout: 30_000, intervals: [1_000, 2_000, 5_000] }).toBe(false)
      checkId = null
    } finally {
      if (checkId && !deletedThroughUi) await deleteCheckBestEffort(apiBase, token, checkId)
      if (pipelineId) await deletePipelineBestEffort(apiBase, token, pipelineId)
    }
  })
})
