import { test, expect, loginAsAdmin } from '../setup/fixtures'
import {
  apiBaseFor,
  apiFetch,
  apiLogin,
  createPipeline,
  deletePipelineBestEffort,
  uniqueName,
} from '../setup/realstack-api'

interface GraphNode {
  id: string
  node_type: string
  agent_id?: string | null
  label?: string | null
}

interface GraphResponse {
  nodes: GraphNode[]
}

test.describe('Real-stack journeys: Agents catalogue', { tag: '@regression' }, () => {
  test.beforeEach(async ({ page, env }) => {
    test.skip(env.name === 'local', 'Real-stack journey — run with E2E_TARGET=staging (no API mocks here)')
    await page.addInitScript(() => {
      localStorage.setItem('assistant-panel-state', 'closed')
    })
  })

  test(
    'adds a catalogue bundle to a created pipeline and persists the Agent node',
    { tag: '@regression' },
    async ({ page, env }) => {
      const apiBase = apiBaseFor(env)
      const token = await apiLogin(env)
      const pipeline = await createPipeline(apiBase, token, uniqueName('E2E Agents Catalogue Pipeline'))
      let createdAgentId: string | null = null
      try {
        await loginAsAdmin(page, env)
        await page.goto('/agents/catalogue')
        await expect(page.getByTestId('agent-catalogue')).toBeVisible({ timeout: 30_000 })

        const bundleCard = page.getByTestId('agent-catalogue-bundle-persona-pull-request-reviewer')
        await expect(bundleCard).toBeVisible()
        await bundleCard.getByTestId('agent-catalogue-add-button').click()
        await expect(page.getByTestId('agent-catalogue-pipeline-picker')).toBeVisible()
        await page.getByTestId(`agent-catalogue-pipeline-option-${pipeline.id}`).check()
        await page.getByTestId('agent-catalogue-add-confirm').click()

        await expect(page).toHaveURL(new RegExp(`/pipelines/${pipeline.id}/editor`))
        await expect(page.getByTestId('pipeline-node-agent').first()).toBeVisible({ timeout: 30_000 })
        await expect(page.getByTestId('pipeline-node-agent').first()).toContainText('Pull Request Reviewer')

        const graphRes = await apiFetch<GraphResponse>(apiBase, token, 'GET', `/api/v1/pipelines/${pipeline.id}/graph`)
        expect(graphRes.status).toBe(200)
        const node = graphRes.body?.nodes.find((candidate) => candidate.label === 'Pull Request Reviewer')
        expect(node, 'the added Agent node must be persisted in the pipeline graph').toBeTruthy()
        expect(node?.node_type).toBe('agent')
        expect(node?.agent_id).toBeTruthy()
        createdAgentId = node?.agent_id ?? null
      } finally {
        await deletePipelineBestEffort(apiBase, token, pipeline.id)
        if (createdAgentId) {
          const deleted = await apiFetch(apiBase, token, 'DELETE', `/api/v1/agents/${createdAgentId}`)
          if (deleted.status !== 204 && deleted.status !== 404) {
            console.warn('[realstack] cleanup: agent delete failed:', deleted.status, deleted.text.slice(0, 300))
          }
        }
      }
    },
  )
})
