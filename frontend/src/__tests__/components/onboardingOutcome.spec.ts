import { describe, it, expect } from 'vitest'
import {
  deriveResultState,
  isAwaitingHumanStatus,
  isSystemMapsAvailable,
  resolveChangeFacts,
  resolveFailureReason,
  resolveLastSuccessfulStep,
  resolvePrimaryAction,
  summarizeChecks,
} from '../../components/onboarding/onboardingOutcome'

const completeRun = {
  run_id: 'run-1',
  status: 'complete',
  pipeline_id: 'pipe-1',
  queue_priority: 5,
  langgraph_thread_id: 'thread-1',
  child_runs_cost_usd: '0',
  child_runs_count: 0,
  aggregate_cost_usd: '0',
  gate_fired: false,
  execution_attempt_count: 0,
  run_classification: {
    delivered_pr_urls: [
      'https://github.com/acme/repo/pull/7',
      'javascript:alert(1)',
      'not-a-url',
      'https://github.com/acme/repo/pull/7',
    ],
  },
}

const ioWithLabels = {
  run_id: 'run-1',
  status: 'complete',
  outputs_json: {
    'node-2': { output: 'done' },
    'node-1': { output: 'started' },
    'node-3': null,
  },
  node_labels: {
    'node-1': 'Plan the change',
    'node-2': 'Implement the change',
    'node-3': 'Verify the change',
  },
  stdout_total_length: 0,
  stderr_total_length: 0,
}

describe('deriveResultState', () => {
  it('never resolves a live phase to success', () => {
    expect(deriveResultState('creating', null)).toBe('running')
    expect(deriveResultState('running', 'pending')).toBe('running')
    expect(deriveResultState('running', 'complete')).toBe('running')
    expect(deriveResultState('idle', null)).toBe('running')
  })

  it('maps the live and handed-off HITL statuses to awaiting_human', () => {
    expect(isAwaitingHumanStatus('awaiting_human')).toBe(true)
    expect(isAwaitingHumanStatus('claimed')).toBe(true)
    expect(isAwaitingHumanStatus('hitl_parked')).toBe(true)
    expect(isAwaitingHumanStatus('running')).toBe(false)
    expect(deriveResultState('running', 'awaiting_human')).toBe('awaiting_human')
    expect(deriveResultState('handed_off', 'claimed')).toBe('awaiting_human')
    expect(deriveResultState('handed_off', 'running')).toBe('handed_off')
  })

  it('maps terminal statuses to the outcome state', () => {
    expect(deriveResultState('done', 'complete')).toBe('success')
    expect(deriveResultState('done', 'failed')).toBe('failed')
    expect(deriveResultState('done', 'check_failed')).toBe('failed')
    expect(deriveResultState('done', 'stalled')).toBe('failed')
    expect(deriveResultState('done', 'budget_exceeded')).toBe('failed')
    expect(deriveResultState('done', 'cost_ceiling_exceeded')).toBe('failed')
    expect(deriveResultState('done', 'router_no_match')).toBe('failed')
    expect(deriveResultState('done', 'compensation_failed')).toBe('failed')
    expect(deriveResultState('done', 'cancelled')).toBe('cancelled')
    expect(deriveResultState('done', 'rejected')).toBe('other')
    expect(deriveResultState('done', 'paused')).toBe('other')
    expect(deriveResultState('done', null)).toBe('other')
  })

  it('keeps an error phase as failed and an awaiting human status out of success', () => {
    expect(deriveResultState('error', null)).toBe('failed')
    expect(deriveResultState('done', 'awaiting_human')).toBe('awaiting_human')
  })
})

describe('safe href sinks through resolveChangeFacts', () => {
  it('keeps trimmed http and https urls only for observed PR links', () => {
    const facts = resolveChangeFacts(null, {
      prUrls: [
        ' https://github.com/acme/repo/pull/7 ',
        'http://localhost:8080/pr/1',
        'javascript:alert(1)',
        'ftp://example.com/x',
        'not-a-url',
        '   ',
        42 as unknown as string,
      ],
    })
    expect(facts.observedPrUrls).toEqual([
      'https://github.com/acme/repo/pull/7',
      'http://localhost:8080/pr/1',
    ])
    expect(facts.hasObservedChange).toBe(true)
  })

  it('drops unsafe posted review links while preserving safe ones', () => {
    const unsafe = resolveChangeFacts(null, {
      postedReview: { id: 'review-1', url: 'ftp://example.com/x', status: 'approved' },
    })
    expect(unsafe.postedReview).toEqual({ id: 'review-1', url: null, status: 'approved' })

    const malformed = resolveChangeFacts(null, {
      postedReview: { url: 'not-a-url' },
    })
    expect(malformed.postedReview).toBeNull()

    const safe = resolveChangeFacts(null, {
      postedReview: { url: ' http://localhost:8080/pr/1#review ' },
    })
    expect(safe.postedReview).toEqual({
      id: null,
      url: 'http://localhost:8080/pr/1#review',
      status: null,
    })
  })
})

describe('resolveFailureReason', () => {
  const base = {
    workflowMissingText: 'missing workflow',
    phaseFailureText: 'could not start',
    genericFailureText: 'run failed',
  }

  it('prefers the workflow and readiness messages for a start error', () => {
    expect(resolveFailureReason({
      ...base,
      phase: 'error',
      missingWorkflow: true,
      readinessMessage: 'requirements unmet',
      error: 'boom',
    })).toBe('missing workflow')
    expect(resolveFailureReason({
      ...base,
      phase: 'error',
      readinessMessage: 'requirements unmet',
      error: 'boom',
    })).toBe('requirements unmet')
  })

  it('falls back from the error message to the phase failure copy', () => {
    expect(resolveFailureReason({ ...base, phase: 'error', error: 'boom' })).toBe('boom')
    expect(resolveFailureReason({ ...base, phase: 'error', error: null })).toBe('could not start')
  })

  it('uses the run error detail, then code, then generic copy for terminal failures', () => {
    expect(resolveFailureReason({
      ...base,
      phase: 'done',
      run: { error_detail: 'model exploded', error_code: 'provider.error' },
    })).toBe('model exploded')
    expect(resolveFailureReason({
      ...base,
      phase: 'done',
      run: { error_detail: null, error_code: 'provider.error' },
    })).toBe('provider.error')
    expect(resolveFailureReason({ ...base, phase: 'done', run: { error_detail: '', error_code: null } }))
      .toBe('run failed')
  })
})

describe('resolveChangeFacts', () => {
  it('keeps observed facts separate from agent-reported PR urls', () => {
    const facts = resolveChangeFacts(completeRun, {
      changedFiles: ['src/a.ts', 'src/a.ts', ' ', 'tests/a.spec.ts'],
      branchName: ' onboarding/find-bug/abc ',
      commitSha: ' abc123 ',
      worktreePath: '/tmp/worktree',
      prUrls: ['https://github.com/acme/repo/pull/7', 'https://github.com/acme/repo/pull/8'],
      postedReview: { id: 'review-1', url: 'https://github.com/acme/repo/pull/8#review', status: 'approved' },
    })

    expect(facts.observedPrUrls).toEqual([
      'https://github.com/acme/repo/pull/7',
      'https://github.com/acme/repo/pull/8',
    ])
    expect(facts.reportedPrUrls).toEqual([])
    expect(facts.changedFiles).toEqual(['src/a.ts', 'tests/a.spec.ts'])
    expect(facts.branchName).toBe('onboarding/find-bug/abc')
    expect(facts.commitSha).toBe('abc123')
    expect(facts.worktreePath).toBe('/tmp/worktree')
    expect(facts.postedReview).toEqual({
      id: 'review-1',
      url: 'https://github.com/acme/repo/pull/8#review',
      status: 'approved',
    })
    expect(facts.hasChangedFiles).toBe(true)
    expect(facts.hasLocalChange).toBe(true)
    expect(facts.hasObservedChange).toBe(true)
    expect(facts.hasAny).toBe(true)
  })

  it('drops unsafe reported urls and reports only valid delivered PR links', () => {
    const facts = resolveChangeFacts(completeRun, null)
    expect(facts.observedPrUrls).toEqual([])
    expect(facts.reportedPrUrls).toEqual(['https://github.com/acme/repo/pull/7'])
    expect(facts.postedReview).toBeNull()
    expect(facts.hasLocalChange).toBe(false)
    expect(facts.hasObservedChange).toBe(false)
    expect(facts.hasAny).toBe(true)
  })

  it('returns the empty shape when there is no run and no change evidence', () => {
    const facts = resolveChangeFacts(null, null)
    expect(facts.observedPrUrls).toEqual([])
    expect(facts.reportedPrUrls).toEqual([])
    expect(facts.postedReview).toBeNull()
    expect(facts.changedFiles).toEqual([])
    expect(facts.branchName).toBeNull()
    expect(facts.commitSha).toBeNull()
    expect(facts.worktreePath).toBeNull()
    expect(facts.hasLocalChange).toBe(false)
    expect(facts.hasObservedChange).toBe(false)
    expect(facts.hasAny).toBe(false)
  })

  it('treats a posted review with only an id as observed but not a local change', () => {
    const facts = resolveChangeFacts(null, { postedReview: { id: 'review-2', url: 'javascript:alert(1)', status: ' ' } })
    expect(facts.postedReview).toEqual({ id: 'review-2', url: null, status: null })
    expect(facts.hasObservedChange).toBe(true)
    expect(facts.hasLocalChange).toBe(false)
    expect(facts.hasChangedFiles).toBe(false)
  })

  it('ignores a non-array delivered_pr_urls value', () => {
    const facts = resolveChangeFacts(
      { ...completeRun, run_classification: { delivered_pr_urls: 'https://github.com/acme/repo/pull/7' } },
      null,
    )
    expect(facts.reportedPrUrls).toEqual([])
    expect(facts.hasAny).toBe(false)
  })

  it('ignores an empty posted review object', () => {
    const facts = resolveChangeFacts(null, { postedReview: { id: ' ', url: 'not-a-url', status: '' } })
    expect(facts.postedReview).toBeNull()
    expect(facts.hasObservedChange).toBe(false)
  })
})

describe('resolveLastSuccessfulStep', () => {
  it('returns the last recorded node in snapshot graph order', () => {
    expect(resolveLastSuccessfulStep(ioWithLabels)).toBe('Implement the change')
  })

  it('skips nodes without a recorded output and falls back to output keys', () => {
    const onlyOne = {
      ...ioWithLabels,
      node_labels: { 'node-2': 'Only output', 'node-3': 'Missing output' },
    }
    expect(resolveLastSuccessfulStep(onlyOne)).toBe('Only output')

    const withoutLabels = { ...ioWithLabels, node_labels: {} }
    expect(resolveLastSuccessfulStep(withoutLabels)).toBe('node-1')
  })

  it('returns null without recorded outputs or with a null io', () => {
    expect(resolveLastSuccessfulStep(null)).toBeNull()
    expect(resolveLastSuccessfulStep({ ...ioWithLabels, outputs_json: null })).toBeNull()
    expect(resolveLastSuccessfulStep({ ...ioWithLabels, outputs_json: { 'node-1': null } })).toBeNull()
  })

  it('falls back to the node id when a node label is blank', () => {
    const blankLabel = {
      ...ioWithLabels,
      node_labels: { 'node-1': '   ', 'node-2': '  ' },
    }
    expect(resolveLastSuccessfulStep(blankLabel)).toBe('node-2')
  })
})

describe('resolvePrimaryAction', () => {
  const emptyFacts = resolveChangeFacts(null, null)

  it('orders the concrete outcome: observed PR, posted review, local change, reported PR, then the run', () => {
    const full = resolveChangeFacts(completeRun, {
      prUrls: ['https://github.com/acme/repo/pull/9'],
      postedReview: { url: 'https://github.com/acme/repo/pull/9#review' },
      worktreePath: '/tmp/worktree',
    })
    expect(resolvePrimaryAction('success', 'run-1', full)).toEqual({
      kind: 'pr',
      url: 'https://github.com/acme/repo/pull/9',
      reported: false,
    })

    const review = resolveChangeFacts(null, {
      postedReview: { url: 'https://github.com/acme/repo/pull/9#review' },
      worktreePath: '/tmp/worktree',
    })
    expect(resolvePrimaryAction('success', 'run-1', review)).toEqual({
      kind: 'review',
      url: 'https://github.com/acme/repo/pull/9#review',
    })

    const local = resolveChangeFacts(null, { commitSha: 'abc123' })
    expect(resolvePrimaryAction('success', 'run-1', local)).toEqual({ kind: 'change' })

    const reported = resolveChangeFacts(completeRun, null)
    expect(resolvePrimaryAction('success', 'run-1', reported)).toEqual({
      kind: 'pr',
      url: 'https://github.com/acme/repo/pull/7',
      reported: true,
    })

    expect(resolvePrimaryAction('success', 'run-1', emptyFacts)).toEqual({ kind: 'run', runId: 'run-1' })
  })

  it('returns null for live, awaiting-human, failed and run-less results', () => {
    expect(resolvePrimaryAction('running', 'run-1', emptyFacts)).toBeNull()
    expect(resolvePrimaryAction('awaiting_human', 'run-1', emptyFacts)).toBeNull()
    expect(resolvePrimaryAction('failed', 'run-1', emptyFacts)).toBeNull()
    expect(resolvePrimaryAction('success', null, emptyFacts)).toBeNull()
  })

  it('does not treat a review id without a url as an inspectable local change', () => {
    const reviewOnly = resolveChangeFacts(null, { postedReview: { id: 'review-2' } })
    expect(resolvePrimaryAction('success', 'run-1', reviewOnly)).toEqual({ kind: 'run', runId: 'run-1' })
  })

  it('offers the run primary for cancelled and other terminal outcomes', () => {
    expect(resolvePrimaryAction('cancelled', 'run-1', emptyFacts)).toEqual({ kind: 'run', runId: 'run-1' })
    expect(resolvePrimaryAction('other', 'run-1', emptyFacts)).toEqual({ kind: 'run', runId: 'run-1' })
  })
})

describe('summarizeChecks', () => {
  it('counts passed and failed checks', () => {
    expect(summarizeChecks([{ passed: true }, { passed: false }, { passed: true }])).toEqual({
      total: 3,
      passed: 2,
      failed: 1,
    })
    expect(summarizeChecks(null)).toEqual({ total: 0, passed: 0, failed: 0 })
  })
})

describe('isSystemMapsAvailable', () => {
  const available = {
    planLoaded: true,
    featureEnabled: true,
    released: true,
    permissions: ['system_maps.read'],
  }

  it('is true only when every gate is satisfied', () => {
    expect(isSystemMapsAvailable(available)).toBe(true)
    expect(isSystemMapsAvailable({ ...available, planLoaded: false })).toBe(false)
    expect(isSystemMapsAvailable({ ...available, featureEnabled: false })).toBe(false)
    expect(isSystemMapsAvailable({ ...available, released: false })).toBe(false)
    expect(isSystemMapsAvailable({ ...available, permissions: [] })).toBe(false)
  })
})
