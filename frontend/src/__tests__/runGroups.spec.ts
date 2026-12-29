import { describe, it, expect } from 'vitest'
import { FAILED_RUN_STATUSES, groupRuns, runStatusCategory, summariseRuns } from '../utils/runGroups'
import { ANALYZABLE_FAILURE_STATUSES } from '../components/runs/analyzeRun'
import {
  FAILURE_STATUSES,
  NON_FAILURE_TERMINAL_STATUSES,
  TERMINAL_STATUSES,
  isFailureStatus,
} from '../constants/runStatuses'
import type { RunListItem } from '../lib/api/runs'

function run(overrides: Partial<RunListItem>): RunListItem {
  return {
    run_id: 'run-1',
    pipeline_id: 'p1',
    pipeline_name: 'Pipeline One',
    status: 'complete',
    trigger_type: 'manual',
    execution_origin: null,
    run_number: 1,
    created_at: '2026-01-01T00:00:00Z',
    started_at: '2026-01-01T00:00:00Z',
    completed_at: '2026-01-01T00:01:00Z',
    error_code: null,
    total_cost_usd: 0,
    account_id: null,
    ...overrides,
  }
}

describe('run status categories', () => {
  it('classifies the failure vocabulary without counting cancelled or rejected', () => {
    expect(runStatusCategory('failed')).toBe('failed')
    expect(runStatusCategory('check_failed')).toBe('failed')
    expect(runStatusCategory('stalled')).toBe('failed')
    expect(runStatusCategory('budget_exceeded')).toBe('failed')
    expect(runStatusCategory('cost_ceiling_exceeded')).toBe('failed')
    expect(runStatusCategory('router_no_match')).toBe('failed')
    expect(runStatusCategory('compensation_failed')).toBe('failed')
    expect(runStatusCategory('cancelled')).toBe('cancelled')
    expect(runStatusCategory('rejected')).toBe('cancelled')
  })

  it('classifies complete, active and unknown terminal statuses', () => {
    expect(runStatusCategory('complete')).toBe('completed')
    expect(runStatusCategory('running')).toBe('active')
    expect(runStatusCategory('pending')).toBe('active')
    expect(runStatusCategory('awaiting_human')).toBe('active')
    expect(runStatusCategory('claimed')).toBe('active')
    expect(runStatusCategory('hitl_parked')).toBe('active')
    expect(runStatusCategory('unknown')).toBe('active')
  })

  it('treats a future status as active because the shared classifier treats it as non-terminal', () => {
    expect(runStatusCategory('some_future_status')).toBe('active')
  })

  it('pins the failed status list to the shared failure vocabulary derived from terminal statuses', () => {
    const expected = TERMINAL_STATUSES.filter(
      (status) => !(NON_FAILURE_TERMINAL_STATUSES as readonly string[]).includes(status),
    )

    expect(FAILED_RUN_STATUSES).toEqual(expected)
    expect(FAILED_RUN_STATUSES).toEqual(FAILURE_STATUSES)
    // The Analyze action reads the same vocabulary, so the two cannot drift.
    expect(ANALYZABLE_FAILURE_STATUSES).toEqual(FAILURE_STATUSES)
    for (const status of FAILED_RUN_STATUSES) {
      expect(runStatusCategory(status)).toBe('failed')
      expect(isFailureStatus(status)).toBe(true)
    }
    for (const status of NON_FAILURE_TERMINAL_STATUSES) {
      expect(FAILED_RUN_STATUSES).not.toContain(status)
      expect(isFailureStatus(status)).toBe(false)
    }
  })
})

describe('summariseRuns', () => {
  it('counts active, completed and failed while keeping total and cancelled in the total', () => {
    const counts = summariseRuns([
      run({ run_id: 'a', status: 'running' }),
      run({ run_id: 'b', status: 'pending' }),
      run({ run_id: 'c', status: 'complete' }),
      run({ run_id: 'd', status: 'failed' }),
      run({ run_id: 'e', status: 'cancelled' }),
      run({ run_id: 'f', status: 'rejected' }),
    ])

    expect(counts).toEqual({ total: 6, active: 2, completed: 1, failed: 1 })
  })
})

describe('groupRuns by pipeline', () => {
  it('groups in first-seen order and carries per-group counts', () => {
    const runs = [
      run({ run_id: 'r1', pipeline_id: 'p1', pipeline_name: 'Alpha', status: 'running' }),
      run({ run_id: 'r2', pipeline_id: 'p2', pipeline_name: 'Beta', status: 'complete' }),
      run({ run_id: 'r3', pipeline_id: 'p1', pipeline_name: 'Alpha', status: 'failed' }),
      run({ run_id: 'r4', pipeline_id: 'p1', pipeline_name: 'Alpha', status: 'complete' }),
    ]

    const groups = groupRuns(runs, 'pipeline')

    expect(groups.map((group) => group.key)).toEqual(['pipeline:p1', 'pipeline:p2'])
    expect(groups[0].pipelineName).toBe('Alpha')
    expect(groups[0].runs.map((item) => item.run_id)).toEqual(['r1', 'r3', 'r4'])
    expect(groups[0].counts).toEqual({ total: 3, active: 1, completed: 1, failed: 1 })
    expect(groups[1].pipelineName).toBe('Beta')
    expect(groups[1].counts).toEqual({ total: 1, active: 0, completed: 1, failed: 0 })
  })

  it('keeps a deleted pipeline (null name) in its own group keyed by id', () => {
    const groups = groupRuns([
      run({ run_id: 'r1', pipeline_id: 'gone', pipeline_name: null, status: 'failed' }),
    ], 'pipeline')

    expect(groups).toHaveLength(1)
    expect(groups[0].pipelineId).toBe('gone')
    expect(groups[0].pipelineName).toBeNull()
    expect(groups[0].counts.failed).toBe(1)
  })
})

describe('groupRuns by status', () => {
  it('creates only the present categories in display order', () => {
    const runs = [
      run({ run_id: 'r1', status: 'failed' }),
      run({ run_id: 'r2', status: 'cancelled' }),
      run({ run_id: 'r3', status: 'running' }),
      run({ run_id: 'r4', status: 'complete' }),
      run({ run_id: 'r5', status: 'stalled' }),
    ]

    const groups = groupRuns(runs, 'status')

    expect(groups.map((group) => group.key)).toEqual([
      'status:active',
      'status:completed',
      'status:failed',
      'status:cancelled',
    ])
    expect(groups[0].statusCategory).toBe('active')
    expect(groups[1].counts.completed).toBe(1)
    expect(groups[2].runs.map((item) => item.run_id)).toEqual(['r1', 'r5'])
    expect(groups[2].counts.failed).toBe(2)
    expect(groups[3].counts.failed).toBe(0)
  })

  it('puts a future status in the active group because it is non-terminal', () => {
    const groups = groupRuns([run({ run_id: 'r1', status: 'future_status' })], 'status')

    expect(groups).toHaveLength(1)
    expect(groups[0].key).toBe('status:active')
    expect(groups[0].statusCategory).toBe('active')
  })
})

describe('groupRuns ungrouped', () => {
  it('returns one all group carrying every run', () => {
    const runs = [run({ run_id: 'r1' }), run({ run_id: 'r2', pipeline_id: 'p2' })]

    const groups = groupRuns(runs, 'none')

    expect(groups).toHaveLength(1)
    expect(groups[0].key).toBe('all')
    expect(groups[0].pipelineId).toBeNull()
    expect(groups[0].statusCategory).toBeNull()
    expect(groups[0].runs).toHaveLength(2)
    expect(groups[0].counts.total).toBe(2)
  })
})
