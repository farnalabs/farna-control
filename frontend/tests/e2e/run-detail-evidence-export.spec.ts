import { readFile } from 'node:fs/promises'
import type { Page } from '@playwright/test'
import { test, expect, loginAsAdmin, mintMockAccessToken } from './setup/fixtures'

/**
 * Run-detail evidence-pack export (FAR-3213).
 *
 * As an admin, the run detail page offers "Export evidence pack" and
 * "Download verification key"; each downloads a file (pack.json /
 * verification-key.pem) built from the corresponding audit route. A non-admin
 * role gets neither control.
 *
 * All API traffic is page.route-mocked (mirrors run-detail-metadata.spec.ts),
 * so the spec is deterministic against any target. The role-swap test needs the
 * local mock login token, so it runs only on the local target.
 */

const RUN_ID = 'run-evidence-export'

const PACK = {
  pack_version: '1',
  manifest: { run_ids: [RUN_ID], scope: 'run' },
  signature: { algorithm: 'ed25519', value: 'sig' },
  verification_key: { public_key_pem: 'PEM' },
  files: {},
}

const KEY = {
  algorithm: 'ed25519',
  public_key_pem: '-----BEGIN PUBLIC KEY-----\nKEY\n-----END PUBLIC KEY-----\n',
  key_id: 'abcdef0123456789',
}

function runDetail(): Record<string, unknown> {
  return {
    run_id: RUN_ID,
    run_number: 1,
    pipeline_id: 'p-1',
    pipeline_name: 'Evidence Export Test',
    status: 'complete',
    queue_priority: 5,
    trigger_type: 'manual',
    created_at: '2026-08-01T10:00:00Z',
    started_at: '2026-08-01T10:00:05Z',
    completed_at: '2026-08-01T10:05:00Z',
    error_code: null,
    total_cost_usd: 0.01,
  }
}

async function mockRun(page: Page): Promise<void> {
  await page.route(`**/api/v1/runs/${RUN_ID}`, (route) => {
    if (route.request().method() === 'GET') {
      return route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(runDetail()) })
    }
    return route.fulfill({ status: 200, contentType: 'application/json', body: '{}' })
  })
  await page.route(`**/api/v1/runs/${RUN_ID}/io`, (route) =>
    route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ outputs_json: null, input_payload: null }) }),
  )
  await page.route(`**/api/v1/runs/${RUN_ID}/hitl/pending`, (route) =>
    route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ reviews: [] }) }),
  )
  await page.route(`**/api/v1/runs/${RUN_ID}/events*`, (route) =>
    route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ events: [] }) }),
  )
}

async function openRunDetail(page: Page): Promise<void> {
  await mockRun(page)
  await page.goto(`/runs/${RUN_ID}`)
  await expect(page.getByTestId('run-detail-export-evidence-pack')).toBeVisible({ timeout: 30_000 })
}

test.describe('Run detail evidence-pack export (FAR-3213)', { tag: '@regression' }, () => {
  test.setTimeout(90_000)

  test.beforeEach(async ({ page }) => {
    await page.addInitScript(() => {
      localStorage.setItem('assistant-panel-state', 'closed')
    })
  })

  test('an admin downloads the pack as pack.json and the key as verification-key.pem', { tag: '@regression' }, async ({ page, env }) => {
    await loginAsAdmin(page, env)
    let packRequestUrl = ''
    await page.route('**/api/v1/admin/audit/evidence-pack*', (route) => {
      // Capture the request URL so the test cannot pass if the view omits the run id.
      packRequestUrl = route.request().url()
      return route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(PACK) })
    })
    await page.route('**/api/v1/admin/audit/verification-key*', (route) =>
      route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(KEY) }),
    )
    await openRunDetail(page)

    const packDownload = page.waitForEvent('download')
    await page.getByTestId('run-detail-export-evidence-pack').click()
    const pack = await packDownload
    expect(pack.suggestedFilename()).toBe('pack.json')
    const packPath = await pack.path()
    expect(packPath).not.toBeNull()
    const packBody = JSON.parse(await readFile(packPath as string, 'utf-8'))
    expect(packBody.pack_version).toBe('1')
    expect(packBody.manifest.run_ids).toStrictEqual([RUN_ID])
    expect(packRequestUrl).toContain(`run_id=${RUN_ID}`)
    await expect(page.getByTestId('run-detail-evidence-export-message')).toContainText('Evidence pack downloaded', { timeout: 30_000 })
    await expect(page.getByTestId('run-detail-evidence-export-error')).toHaveText('')

    const keyDownload = page.waitForEvent('download')
    await page.getByTestId('run-detail-download-verification-key').click()
    const key = await keyDownload
    expect(key.suggestedFilename()).toBe('verification-key.pem')
    const keyPath = await key.path()
    expect(keyPath).not.toBeNull()
    expect(await readFile(keyPath as string, 'utf-8')).toBe(KEY.public_key_pem)
  })

  test('a 503 on the export names the missing signing key', { tag: '@regression' }, async ({ page, env }) => {
    await loginAsAdmin(page, env)
    await page.route('**/api/v1/admin/audit/evidence-pack*', (route) =>
      route.fulfill({ status: 503, contentType: 'application/json', body: JSON.stringify({ detail: 'No evidence signing key configured.' }) }),
    )
    await openRunDetail(page)

    await page.getByTestId('run-detail-export-evidence-pack').click()
    await expect(page.getByTestId('run-detail-evidence-export-error')).toContainText('no evidence signing key configured', { timeout: 30_000 })
    await expect(page.getByTestId('run-detail-evidence-export-message')).toHaveText('')
  })

  test('a non-admin role sees neither export control', { tag: '@regression' }, async ({ page, env }) => {
    test.skip(env.name !== 'local', 'the role swap needs the local mock login token')
    await loginAsAdmin(page, env)
    await page.evaluate((token) => {
      localStorage.setItem('farna_access_token', token)
    }, mintMockAccessToken({ org_role: 'operator' }))
    await mockRun(page)
    await page.goto(`/runs/${RUN_ID}`)
    await expect(page.getByTestId('run-detail-share-summary')).toBeVisible({ timeout: 30_000 })
    await expect(page.getByTestId('run-detail-export-evidence-pack')).toHaveCount(0)
    await expect(page.getByTestId('run-detail-download-verification-key')).toHaveCount(0)
  })
})
