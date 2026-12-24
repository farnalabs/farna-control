import { readFileSync } from 'node:fs'
import { dirname, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'
import yaml from 'js-yaml'
import { describe, expect, it } from 'vitest'

/**
 * FAR-3337: the frontend Helm rollout contract.
 *
 * The real rendered chart (strategy, two replicas, PDB present at two and
 * absent at one) is asserted against `helm template` in
 * `.github/workflows/helm-lifecycle.yml` (the `Verify frontend rollout render`
 * step), where helm is pinned and available. This suite pins the chart source
 * contract the template depends on so a regression is caught in the fast
 * frontend unit run as well.
 */
const chartDir = resolve(dirname(fileURLToPath(import.meta.url)), '../../../deploy/helm/farna-control')

function chartFile(...parts: string[]): string {
  return readFileSync(resolve(chartDir, ...parts), 'utf8')
}

describe('frontend Helm rollout contract (FAR-3337)', () => {
  it('defaults frontend to two replicas with a maxSurge 1 / maxUnavailable 0 strategy', () => {
    const values = yaml.load(chartFile('values.yaml')) as {
      frontend: {
        replicaCount: number
        minReadySeconds: number
        terminationGracePeriodSeconds: number
        preStop: unknown
        strategy: { type: string; rollingUpdate: { maxSurge: number; maxUnavailable: number } }
      }
    }

    expect(values.frontend.replicaCount).toBe(2)
    expect(values.frontend.strategy).toEqual({
      type: 'RollingUpdate',
      rollingUpdate: { maxSurge: 1, maxUnavailable: 0 },
    })
    expect(values.frontend.minReadySeconds).toBe(5)
    expect(values.frontend.terminationGracePeriodSeconds).toBe(30)
    expect(values.frontend.preStop).toBeTruthy()
  })

  it('renders the strategy only from the frontend values in the deployment template', () => {
    const template = chartFile('templates', 'frontend-deployment.yaml')
    expect(template).toContain('replicas: {{ .Values.frontend.replicaCount }}')
    expect(template).toContain('with .Values.frontend.strategy')
    expect(template).toContain('strategy:')
  })

  it('gates the frontend PodDisruptionBudget on at least two replicas', () => {
    const pdb = chartFile('templates', 'pdb.yaml')
    expect(pdb).toContain('(dict "component" "frontend" "replicas" .Values.frontend.replicaCount)')
    expect(pdb).toContain('ge (int $workload.replicas) 2')
    expect(pdb).toContain('(not $.Values.saqRunnerOnly)')
    expect(pdb).toContain('(eq $workload.component "saq-runner")')
  })
})
