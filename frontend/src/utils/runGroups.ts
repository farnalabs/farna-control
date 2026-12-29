import type { RunListItem } from '../lib/api/runs'
import { FAILURE_STATUSES, isFailureStatus, isNonTerminalStatus } from '../constants/runStatuses'
import type { RunsGroupBy } from './runsListFilters'

/**
 * FAR-3683: client-side grouping for the runs list.
 *
 * Pure and i18n-free: groups carry stable keys and status categories, and the
 * view maps those to translated labels. `failed` uses the product's terminal
 * failure vocabulary, so `cancelled` and `rejected` are never counted as
 * failures.
 */

/**
 * Alias of the shared FAILURE_STATUSES vocabulary in constants/runStatuses.ts
 * (kept exported for existing consumers); the single definition lives there.
 */
export const FAILED_RUN_STATUSES: ReadonlyArray<string> = FAILURE_STATUSES

export type RunStatusCategory = 'active' | 'completed' | 'failed' | 'cancelled'

export const RUN_STATUS_CATEGORY_ORDER: ReadonlyArray<RunStatusCategory> = [
  'active',
  'completed',
  'failed',
  'cancelled',
]

export interface RunGroupCounts {
  total: number
  active: number
  completed: number
  failed: number
}

export interface RunGroup {
  key: string
  pipelineId: string | null
  pipelineName: string | null
  statusCategory: RunStatusCategory | null
  counts: RunGroupCounts
  runs: RunListItem[]
}

export function runStatusCategory(status: string): RunStatusCategory {
  if (isNonTerminalStatus(status)) return 'active'
  if (status === 'complete') return 'completed'
  if (isFailureStatus(status)) return 'failed'
  // Every remaining terminal status is a deliberate non-failure end:
  // FAILURE_STATUSES is derived from TERMINAL_STATUSES minus exactly
  // complete/cancelled/rejected, so only cancelled and rejected reach here.
  return 'cancelled'
}

export function summariseRuns(runs: RunListItem[]): RunGroupCounts {
  const counts: RunGroupCounts = { total: runs.length, active: 0, completed: 0, failed: 0 }
  for (const run of runs) {
    const category = runStatusCategory(run.status)
    if (category === 'active') counts.active += 1
    else if (category === 'completed') counts.completed += 1
    else if (category === 'failed') counts.failed += 1
  }
  return counts
}

function buildGroup(
  key: string,
  runs: RunListItem[],
  meta: { pipelineId?: string | null; pipelineName?: string | null; statusCategory?: RunStatusCategory | null } = {},
): RunGroup {
  return {
    key,
    pipelineId: meta.pipelineId ?? null,
    pipelineName: meta.pipelineName ?? null,
    statusCategory: meta.statusCategory ?? null,
    counts: summariseRuns(runs),
    runs,
  }
}

/**
 * Group the loaded runs by pipeline (insertion order = the API's newest-first
 * order, so the most recently active pipeline leads), by status category, or
 * into one flat "all" group for the ungrouped view.
 */
export function groupRuns(runs: RunListItem[], groupBy: RunsGroupBy): RunGroup[] {
  if (groupBy === 'none') {
    return [buildGroup('all', runs)]
  }
  if (groupBy === 'status') {
    const buckets = new Map<RunStatusCategory, RunListItem[]>()
    for (const run of runs) {
      const category = runStatusCategory(run.status)
      const existing = buckets.get(category)
      if (existing) existing.push(run)
      else buckets.set(category, [run])
    }
    return RUN_STATUS_CATEGORY_ORDER.flatMap((category) => {
      const runsInCategory = buckets.get(category)
      return runsInCategory
        ? [buildGroup(`status:${category}`, runsInCategory, { statusCategory: category })]
        : []
    })
  }
  const byPipeline = new Map<string, RunListItem[]>()
  for (const run of runs) {
    const existing = byPipeline.get(run.pipeline_id)
    if (existing) existing.push(run)
    else byPipeline.set(run.pipeline_id, [run])
  }
  return [...byPipeline.entries()].map(([pipelineId, pipelineRuns]) =>
    buildGroup(`pipeline:${pipelineId}`, pipelineRuns, {
      pipelineId,
      pipelineName: pipelineRuns[0]?.pipeline_name ?? null,
    }),
  )
}
