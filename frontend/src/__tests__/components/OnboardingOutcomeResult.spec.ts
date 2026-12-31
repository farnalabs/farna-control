import { describe, it, expect, vi } from 'vitest'
import { mount } from '@vue/test-utils'
import { nextTick } from 'vue'
import OnboardingOutcomeResult from '../../components/onboarding/OnboardingOutcomeResult.vue'

const RouterLinkStub = {
  name: 'RouterLink',
  props: ['to'],
  emits: ['click'],
  template: '<a :data-route="String(to && to.name)" :data-hash="String(to && to.hash)" @click="$emit(\'click\')"><slot /></a>',
}

const completedRun = {
  run_id: 'run-1',
  status: 'complete',
  pipeline_id: 'pipe-1',
  pipeline_name: 'Simplest Workflow',
  langgraph_thread_id: 'thread-1',
  total_cost_usd: '0.0123',
  aggregate_cost_usd: '0.0123',
  child_runs_cost_usd: '0.000000',
  child_runs_count: 0,
  token_consumption: { total_tokens: 150 },
  gate_fired: true,
  guardrail_summary: { pii_guard: 2 },
  run_classification: { delivered_pr_urls: ['https://github.com/acme/repo/pull/7'] },
}

const runIo = {
  run_id: 'run-1',
  status: 'complete',
  outputs_json: {
    'node-1': { output: 'planned' },
    'node-2': { output: 'Done: implemented greet()' },
  },
  node_labels: { 'node-1': 'Plan', 'node-2': 'Implement' },
  stdout_total_length: 0,
  stderr_total_length: 0,
}

function mountOutcome(
  over: Record<string, unknown> = {},
  slots: Record<string, string> = {},
  options: { attachTo?: HTMLElement } = {},
) {
  return mount(OnboardingOutcomeResult, {
    props: {
      state: 'success',
      runId: 'run-1',
      run: completedRun,
      runIo,
      runChecks: null,
      showRecord: true,
      readinessRunnable: true,
      ...over,
    },
    slots,
    attachTo: options.attachTo,
    global: {
      stubs: { RouterLink: RouterLinkStub },
    },
  })
}

describe('OnboardingOutcomeResult - live and non-terminal states', () => {
  it('shows the creating live status and open-run link without success copy', async () => {
    const wrapper = mountOutcome({ state: 'running', creating: true, run: null, runId: null, runIo: null, showRecord: false })
    expect(wrapper.find('[data-testid="first-run-wizard-live-status"]').text()).toContain('Creating the Simplest Workflow pipeline')
    expect(wrapper.find('[data-testid="first-run-wizard-live-open-run"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="first-run-wizard-result-summary"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="first-run-wizard-evidence-row"]').exists()).toBe(false)

    await wrapper.setProps({ runId: 'run-1', run: { ...completedRun, status: 'running' }, creating: false })
    const link = wrapper.find('[data-testid="first-run-wizard-live-open-run"]')
    expect(link.attributes('data-route')).toBe('run-detail')
    expect(wrapper.find('[data-testid="first-run-wizard-live-status"]').text()).toContain('status: running')
    await link.trigger('click')
    expect(wrapper.emitted('navigate')).toHaveLength(1)
  })

  it('shows queued and unknown live statuses', () => {
    const queued = mountOutcome({ state: 'running', run: { ...completedRun, status: 'pending' }, showRecord: false })
    expect(queued.find('[data-testid="first-run-wizard-live-status"]').text()).toContain('queued')
    const unknown = mountOutcome({ state: 'running', run: null, showRecord: false })
    expect(unknown.find('[data-testid="first-run-wizard-live-status"]').text()).toContain('status: Unknown')
  })

  it('renders awaiting-human as its own state and never as success', async () => {
    const wrapper = mountOutcome({
      state: 'awaiting_human',
      run: { ...completedRun, status: 'awaiting_human' },
      showRecord: false,
    })
    const block = wrapper.find('[data-testid="first-run-wizard-awaiting-human"]')
    expect(block.exists()).toBe(true)
    expect(block.text()).toContain('Waiting for your review')
    expect(wrapper.find('[data-testid="first-run-wizard-live-status"]').text()).toBe('awaiting_human')
    expect(wrapper.find('[data-testid="first-run-wizard-result-summary"]').exists()).toBe(false)
    await wrapper.find('[data-testid="first-run-wizard-awaiting-human-open-run"]').trigger('click')
    expect(wrapper.emitted('navigate')).toHaveLength(1)
  })

  it('renders unknown status and no open-run link when awaiting human has no run', () => {
    const wrapper = mountOutcome({ state: 'awaiting_human', runId: null, run: null, showRecord: false })
    expect(wrapper.find('[data-testid="first-run-wizard-live-status"]').text()).toBe('Unknown')
    expect(wrapper.find('[data-testid="first-run-wizard-awaiting-human-open-run"]').exists()).toBe(false)
  })

  it('renders the handed-off notice with the live status and open-run link', async () => {
    const wrapper = mountOutcome({
      state: 'handed_off',
      run: { ...completedRun, status: 'running' },
      showRecord: false,
    })
    expect(wrapper.find('[data-testid="first-run-wizard-handoff"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="first-run-wizard-live-status"]').text()).toBe('running')
    expect(wrapper.find('[data-testid="first-run-wizard-handoff-open-run"]').attributes('data-route')).toBe('run-detail')
  })
})

describe('OnboardingOutcomeResult - failure', () => {
  it('shows the observed reason, last successful step, logs link and recovery actions', async () => {
    const wrapper = mountOutcome({
      state: 'failed',
      run: { ...completedRun, status: 'failed', error_detail: 'Model refused the request' },
      runIo,
    })

    expect(wrapper.find('[data-testid="first-run-wizard-failure"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="first-run-wizard-failure-reason"]').text()).toBe('Model refused the request')
    expect(wrapper.find('[data-testid="first-run-wizard-failure-last-step"]').text()).toContain('Implement')
    expect(wrapper.find('[data-testid="first-run-wizard-result-summary"]').exists()).toBe(false)

    const logs = wrapper.find('[data-testid="first-run-wizard-failure-logs"]')
    expect(logs.attributes('data-route')).toBe('run-detail')
    expect(logs.attributes('data-hash')).toBe('#run-detail-logs')
    const details = wrapper.find('[data-testid="first-run-wizard-failure-open-run"]')
    expect(details.text()).toBe('View run details')
    expect(details.attributes('data-route')).toBe('run-detail')

    await logs.trigger('click')
    await details.trigger('click')
    expect(wrapper.emitted('navigate')).toHaveLength(2)
    await wrapper.find('[data-testid="first-run-wizard-retry"]').trigger('click')
    await wrapper.find('[data-testid="first-run-wizard-change-setup"]').trigger('click')
    expect(wrapper.emitted('retry')).toHaveLength(1)
    expect(wrapper.emitted('change-setup')).toHaveLength(1)
  })

  it('omits the last step and logs link when there is no run or recorded output', () => {
    const wrapper = mountOutcome({
      state: 'failed',
      runId: null,
      run: null,
      runIo: null,
      showRecord: false,
      failureReason: 'Network down',
    })

    expect(wrapper.find('[data-testid="first-run-wizard-failure-reason"]').text()).toBe('Network down')
    expect(wrapper.find('[data-testid="first-run-wizard-failure-last-step"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="first-run-wizard-failure-logs"]').exists()).toBe(false)
    const details = wrapper.find('[data-testid="first-run-wizard-failure-open-run"]')
    expect(details.attributes('data-route')).toBe('runs-list')
  })

  it('falls back to generic failure copy when no reason is supplied', () => {
    const wrapper = mountOutcome({ state: 'failed', failureReason: null })
    expect(wrapper.find('[data-testid="first-run-wizard-failure-reason"]').text()).toContain('The run ended in failure.')
  })

  it('renders a terminal failure status such as check_failed as the failed outcome with its reason', () => {
    const wrapper = mountOutcome({
      state: 'failed',
      run: { ...completedRun, status: 'check_failed', error_detail: 'Check blocked the change' },
    })
    expect(wrapper.find('[data-testid="first-run-wizard-failure"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="first-run-wizard-failure-reason"]').text()).toBe('Check blocked the change')
    expect(wrapper.find('[data-testid="first-run-wizard-result-summary"]').exists()).toBe(false)
  })

  it('keeps preserved branch and changed files visible on a failed outcome', () => {
    const wrapper = mountOutcome({
      state: 'failed',
      run: { ...completedRun, status: 'check_failed', error_detail: 'Check blocked the change' },
      change: {
        changedFiles: ['src/a.ts', 'tests/a.spec.ts'],
        branchName: 'onboarding/find-bug/abc',
        worktreePath: '/tmp/worktree',
      },
    })
    expect(wrapper.find('[data-testid="first-run-wizard-failure"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="first-run-wizard-observed-change"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="first-run-wizard-change-branch"]').text()).toBe('onboarding/find-bug/abc')
    expect(wrapper.find('[data-testid="first-run-wizard-change-files"]').text()).toContain('src/a.ts')
    expect(wrapper.find('[data-testid="first-run-wizard-change-worktree"]').text()).toBe('/tmp/worktree')
  })

  it('omits change facts on failure when no preserved change evidence exists', () => {
    const wrapper = mountOutcome({
      state: 'failed',
      run: { ...completedRun, status: 'failed', error_detail: 'failed before any change', run_classification: null },
      change: null,
    })
    expect(wrapper.find('[data-testid="first-run-wizard-change"]').exists()).toBe(false)
  })
})

describe('OnboardingOutcomeResult - success and change facts', () => {
  it('uses the generic run headline and summary when no change outcome exists', () => {
    const wrapper = mountOutcome({ run: { ...completedRun, run_classification: null } })
    const summary = wrapper.find('[data-testid="first-run-wizard-result-summary"]')
    expect(summary.text()).toContain('Your first run is ready')
    expect(summary.classes()).toContain('bg-success/10')
    expect(wrapper.find('[data-testid="first-run-wizard-change"]').exists()).toBe(false)
  })

  it('renders the change headline and every observed change fact that is present', () => {
    const wrapper = mountOutcome({
      run: { ...completedRun, run_classification: null },
      change: {
        changedFiles: ['src/a.ts', 'tests/a.spec.ts'],
        branchName: 'onboarding/find-bug/abc',
        commitSha: 'abc123',
        worktreePath: '/tmp/worktree',
        prUrls: ['https://github.com/acme/repo/pull/9'],
        postedReview: { id: 'review-1', url: 'https://github.com/acme/repo/pull/9#review', status: 'approved' },
      },
    })

    expect(wrapper.find('[data-testid="first-run-wizard-result-summary"]').text()).toContain('The change is ready')
    expect(wrapper.find('[data-testid="first-run-wizard-observed-change"]').text()).toContain('Observed from the run')
    expect(wrapper.find('[data-testid="first-run-wizard-change-files"]').text()).toContain('src/a.ts')
    expect(wrapper.find('[data-testid="first-run-wizard-change-files"]').text()).toContain('tests/a.spec.ts')
    expect(wrapper.find('[data-testid="first-run-wizard-change-branch"]').text()).toBe('onboarding/find-bug/abc')
    expect(wrapper.find('[data-testid="first-run-wizard-change-commit"]').text()).toBe('abc123')
    expect(wrapper.find('[data-testid="first-run-wizard-change-worktree"]').text()).toBe('/tmp/worktree')
    expect(wrapper.find('[data-testid="first-run-wizard-change-observed-pr"]').attributes('href')).toBe('https://github.com/acme/repo/pull/9')
    const review = wrapper.find('[data-testid="first-run-wizard-change-review"]')
    expect(review.text()).toContain('approved')
    expect(review.text()).toContain('review-1')
    expect(wrapper.find('[data-testid="first-run-wizard-change-review-link"]').attributes('href')).toBe('https://github.com/acme/repo/pull/9#review')
    expect(wrapper.find('[data-testid="first-run-wizard-reported-change"]').exists()).toBe(false)
  })

  it('shows only the present observed fields', () => {
    const wrapper = mountOutcome({ change: { commitSha: 'abc123' } })
    expect(wrapper.find('[data-testid="first-run-wizard-change-commit"]').text()).toBe('abc123')
    expect(wrapper.find('[data-testid="first-run-wizard-change-branch"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="first-run-wizard-change-worktree"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="first-run-wizard-change-files"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="first-run-wizard-change-review"]').exists()).toBe(false)
  })

  it('keeps the generic run headline for agent-reported PR urls and explains their provenance', () => {
    const wrapper = mountOutcome({})
    expect(wrapper.find('[data-testid="first-run-wizard-result-summary"]').text()).toContain('Your first run is ready')
    expect(wrapper.find('[data-testid="first-run-wizard-observed-change"]').exists()).toBe(false)
    const reported = wrapper.find('[data-testid="first-run-wizard-reported-change"]')
    expect(reported.text()).toContain('Reported by the agent')
    expect(reported.text()).toContain('have not been verified against your forge')
    expect(wrapper.find('[data-testid="first-run-wizard-change-reported-pr"]').attributes('href')).toBe('https://github.com/acme/repo/pull/7')
  })

  it('uses the review headline and body when only a posted review is the outcome', () => {
    const wrapper = mountOutcome({
      run: { ...completedRun, run_classification: null },
      change: { postedReview: { id: 'review-1', status: 'approved' } },
    })
    const summary = wrapper.find('[data-testid="first-run-wizard-result-summary"]')
    expect(summary.text()).toContain('The review is ready')
    expect(summary.text()).toContain('The run posted a review')
    expect(wrapper.find('[data-testid="first-run-wizard-change-review"]').text()).toContain('review-1')
  })
})

describe('OnboardingOutcomeResult - evidence compact row and expander', () => {
  it('never renders a capture-degraded complete first run as plain complete', () => {
    const degraded = mountOutcome({ run: { ...completedRun, status: 'complete', capture_degraded: true } })
    const status = degraded.find('[data-testid="first-run-wizard-status"]')
    expect(status.text()).toContain('Capture degraded - not complete')
    expect(status.text()).not.toBe('complete')

    const clean = mountOutcome({ run: { ...completedRun, status: 'complete', capture_degraded: false } })
    expect(clean.find('[data-testid="first-run-wizard-status"]').text()).toBe('complete')
  })

  it('renders the compact row with status, usage, checks and output provenance', () => {
    const wrapper = mountOutcome({
      runChecks: [
        { id: 'c1', run_id: 'run-1', node_id: null, check_id: 'def-1', outcome: 'pass', passed: true, score: 0.9, detail: null, error_code: null, judge_confidence_kind: null, evaluated_at: null, resolution: 'auto', resolution_reason: null, resolved_at: null, resolved_by: null },
        { id: 'c2', run_id: 'run-1', node_id: null, check_id: 'def-2', outcome: 'fail', passed: false, score: 0.1, detail: 'bad', error_code: null, judge_confidence_kind: null, evaluated_at: null, resolution: 'auto', resolution_reason: null, resolved_at: null, resolved_by: null },
      ],
    })

    expect(wrapper.find('[data-testid="first-run-wizard-status"]').text()).toBe('complete')
    expect(wrapper.find('[data-testid="first-run-wizard-usage"]').text()).toContain('$0.0123')
    expect(wrapper.find('[data-testid="first-run-wizard-checks"]').text()).toContain('Passed')
    expect(wrapper.find('[data-testid="first-run-wizard-checks-summary"]').text()).toBe('1 passed, 1 failed')
    expect(wrapper.find('[data-testid="first-run-wizard-output"]').text()).toContain('planned')
    expect(wrapper.find('[data-testid="first-run-wizard-output-provenance"]').text()).toBe('Reported by the agent')
  })

  it('reports check summary error and none states truthfully', () => {
    const errored = mountOutcome({ runChecksError: true })
    expect(errored.find('[data-testid="first-run-wizard-checks-summary"]').text()).toBe('The check results could not be loaded.')
    const none = mountOutcome({ runChecks: [] })
    expect(none.find('[data-testid="first-run-wizard-checks-summary"]').text()).toBe('No check results recorded.')
  })

  it('summarises attested audit events in the compact row only when present', () => {
    const withAudit = mountOutcome({
      runAudit: [
        { run_id: 'run-1', source: 'structured_event', provenance: 'attested', excerpt: 'run_started' },
      ],
    })
    expect(withAudit.find('[data-testid="first-run-wizard-attested-summary"]').text()).toBe('Attested events: 1')

    const withoutAudit = mountOutcome({ runAudit: [] })
    expect(withoutAudit.find('[data-testid="first-run-wizard-attested-summary"]').exists()).toBe(false)
  })

  it('scrolls and focuses the evidence toggle and the change heading', async () => {
    const scrollSpy = vi.fn()
    const original = HTMLElement.prototype.scrollIntoView
    HTMLElement.prototype.scrollIntoView = scrollSpy
    try {
      const wrapper = mountOutcome(
        { evidenceAvailable: true, change: { worktreePath: '/tmp/worktree' } },
        { evidence: '<button type="button" data-testid="slot-evidence-button">Receipt</button>' },
        { attachTo: document.body },
      )

      wrapper.vm.openEvidence()
      await nextTick()
      expect(scrollSpy).toHaveBeenCalled()
      expect(document.activeElement).toBe(wrapper.find('[data-testid="first-run-wizard-evidence-toggle"]').element)

      scrollSpy.mockClear()
      wrapper.vm.focusChange()
      await nextTick()
      expect(scrollSpy).toHaveBeenCalled()
      expect(document.activeElement).toBe(wrapper.find('[data-testid="first-run-wizard-change"] h3').element)
      wrapper.unmount()
    } finally {
      HTMLElement.prototype.scrollIntoView = original
    }
  })

  it('falls back to opening the evidence expander when no change section exists', async () => {
    const wrapper = mountOutcome(
      { evidenceAvailable: true, run: { ...completedRun, run_classification: null } },
      { evidence: '<div data-testid="slot-evidence">Receipt</div>' },
    )
    expect(wrapper.find('[data-testid="first-run-wizard-change"]').exists()).toBe(false)
    await wrapper.find('[data-testid="first-run-wizard-evidence-toggle"]').trigger('click')
    expect(wrapper.find('[data-testid="slot-evidence"]').exists()).toBe(false)
    wrapper.vm.focusChange()
    await nextTick()
    expect(wrapper.find('[data-testid="first-run-wizard-evidence-toggle"]').attributes('aria-expanded')).toBe('true')
    expect(wrapper.find('[data-testid="slot-evidence"]').exists()).toBe(true)
  })

  it('openEvidence is a no-op when evidence is not available', async () => {
    const wrapper = mountOutcome({ evidenceAvailable: false })
    wrapper.vm.openEvidence()
    await nextTick()
    expect(wrapper.find('[data-testid="first-run-wizard-evidence-toggle"]').exists()).toBe(false)
  })

  it('openEvidence tolerates a missing evidence section when the record row is hidden', async () => {
    const wrapper = mountOutcome({ evidenceAvailable: true, showRecord: false })
    expect(() => wrapper.vm.openEvidence()).not.toThrow()
    await nextTick()
    expect(wrapper.find('[data-testid="first-run-wizard-evidence"]').exists()).toBe(false)
  })

  it('renders the evidence expander open by default and toggles it closed and open', async () => {
    const wrapper = mountOutcome({ evidenceAvailable: true }, { evidence: '<div data-testid="slot-evidence">Receipt</div>' })
    const toggle = wrapper.find('[data-testid="first-run-wizard-evidence-toggle"]')
    expect(toggle.attributes('aria-expanded')).toBe('true')
    expect(wrapper.find('[data-testid="slot-evidence"]').exists()).toBe(true)

    await toggle.trigger('click')
    expect(toggle.attributes('aria-expanded')).toBe('false')
    expect(wrapper.find('[data-testid="slot-evidence"]').exists()).toBe(false)

    await toggle.trigger('click')
    expect(wrapper.find('[data-testid="slot-evidence"]').exists()).toBe(true)
  })

  it('reopens the collapsed evidence expander programmatically via openEvidence', async () => {
    const wrapper = mountOutcome({ evidenceAvailable: true }, { evidence: '<div data-testid="slot-evidence">Receipt</div>' })
    await wrapper.find('[data-testid="first-run-wizard-evidence-toggle"]').trigger('click')
    expect(wrapper.find('[data-testid="slot-evidence"]').exists()).toBe(false)
    wrapper.vm.openEvidence()
    await nextTick()
    expect(wrapper.find('[data-testid="first-run-wizard-evidence-toggle"]').attributes('aria-expanded')).toBe('true')
    expect(wrapper.find('[data-testid="slot-evidence"]').exists()).toBe(true)
  })

  it('omits the evidence expander when no receipt content is available', () => {
    const wrapper = mountOutcome({ evidenceAvailable: false })
    expect(wrapper.find('[data-testid="first-run-wizard-evidence"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="first-run-wizard-evidence-toggle"]').exists()).toBe(false)
  })

  it('does not render the record row for non-terminal states', () => {
    const wrapper = mountOutcome({ state: 'handed_off', showRecord: false, evidenceAvailable: true })
    expect(wrapper.find('[data-testid="first-run-wizard-evidence-row"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="first-run-wizard-evidence-toggle"]').exists()).toBe(false)
  })
})
