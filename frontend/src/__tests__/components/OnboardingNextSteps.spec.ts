import { describe, it, expect } from 'vitest'
import { mount } from '@vue/test-utils'
import OnboardingNextSteps from '../../components/onboarding/OnboardingNextSteps.vue'

const RouterLinkStub = {
  name: 'RouterLink',
  props: ['to'],
  emits: ['click'],
  template: '<a :data-route="String(to && to.name)" @click="$emit(\'click\')"><slot /></a>',
}

const completedRun = {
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
  run_classification: null as Record<string, unknown> | null,
}

function mountSteps(over: Record<string, unknown> = {}) {
  return mount(OnboardingNextSteps, {
    props: {
      state: 'success',
      runId: 'run-1',
      run: completedRun,
      ...over,
    },
    global: {
      stubs: { RouterLink: RouterLinkStub },
    },
  })
}

describe('OnboardingNextSteps - primary concrete outcome', () => {
  it('opens the run first when no change outcome exists', async () => {
    const wrapper = mountSteps({ canRunAgain: true, evidenceAvailable: true })
    const primary = wrapper.find('[data-testid="first-run-wizard-next-primary"]')
    expect(primary.exists()).toBe(true)
    const runLink = primary.find('[data-testid="first-run-wizard-next-open-run"]')
    expect(runLink.attributes('data-route')).toBe('run-detail')
    expect(wrapper.find('[data-testid="first-run-wizard-next-open-pr"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="first-run-wizard-next-open-review"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="first-run-wizard-next-inspect-change"]').exists()).toBe(false)
    await runLink.trigger('click')
    expect(wrapper.emitted('navigate')).toHaveLength(1)
  })

  it('opens an observed PR/MR first', () => {
    const wrapper = mountSteps({
      change: { prUrls: ['https://github.com/acme/repo/pull/9'] },
    })
    const link = wrapper.find('[data-testid="first-run-wizard-next-open-pr"]')
    expect(link.text()).toBe('Open pull request')
    expect(link.attributes('href')).toBe('https://github.com/acme/repo/pull/9')
    expect(wrapper.find('[data-testid="first-run-wizard-next-open-pr-provenance"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="first-run-wizard-next-open-run"]').exists()).toBe(false)
  })

  it('labels an agent-reported PR link with its provenance', () => {
    const wrapper = mountSteps({
      run: { ...completedRun, run_classification: { delivered_pr_urls: ['https://github.com/acme/repo/pull/7'] } },
    })
    const link = wrapper.find('[data-testid="first-run-wizard-next-open-pr"]')
    expect(link.text()).toBe('Open reported pull request')
    expect(link.attributes('href')).toBe('https://github.com/acme/repo/pull/7')
    expect(link.attributes('target')).toBe('_blank')
    expect(link.attributes('rel')).toBe('noopener noreferrer')
    expect(wrapper.find('[data-testid="first-run-wizard-next-open-pr-provenance"]').text()).toBe('Reported by the agent')
  })

  it('offers the posted review first when there is a review url, and offers the fix action', async () => {
    const wrapper = mountSteps({
      change: { postedReview: { id: 'review-1', url: 'https://github.com/acme/repo/pull/9#review', status: 'approved' } },
    })
    const review = wrapper.find('[data-testid="first-run-wizard-next-open-review"]')
    expect(review.attributes('href')).toBe('https://github.com/acme/repo/pull/9#review')
    expect(review.text()).toBe('Open posted review')
    const fix = wrapper.find('[data-testid="first-run-wizard-next-fix-review"]')
    expect(fix.exists()).toBe(true)
    await fix.trigger('click')
    expect(wrapper.emitted('fix-review')).toEqual([[
      { id: 'review-1', url: 'https://github.com/acme/repo/pull/9#review', status: 'approved' },
    ]])
  })

  it('keeps the fix action when a review has no url and falls back to the run', async () => {
    const wrapper = mountSteps({ change: { postedReview: { id: 'review-1' } } })
    expect(wrapper.find('[data-testid="first-run-wizard-next-open-review"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="first-run-wizard-next-open-run"]').exists()).toBe(true)
    await wrapper.find('[data-testid="first-run-wizard-next-fix-review"]').trigger('click')
    expect(wrapper.emitted('fix-review')).toEqual([[{ id: 'review-1', url: null, status: null }]])
  })

  it('offers inspect-local-change when there is only a local change and emits inspect-change', async () => {
    const wrapper = mountSteps({
      change: { branchName: 'onboarding/find-bug/abc', worktreePath: '/tmp/worktree', changedFiles: ['src/a.ts'] },
    })
    const inspect = wrapper.find('[data-testid="first-run-wizard-next-inspect-change"]')
    expect(inspect.exists()).toBe(true)
    expect(inspect.text()).toBe('Inspect the local change')
    await inspect.trigger('click')
    expect(wrapper.emitted('inspect-change')).toHaveLength(1)
  })

  it('has no primary action for a failed state and keeps the other next steps', () => {
    const wrapper = mountSteps({ state: 'failed', evidenceAvailable: true })
    expect(wrapper.find('[data-testid="first-run-wizard-next-primary"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="first-run-wizard-next-open-run"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="first-run-wizard-next-view-evidence"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="first-run-wizard-next-pipeline"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="first-run-wizard-next-explore"]').exists()).toBe(true)
  })
})

describe('OnboardingNextSteps - capability gating', () => {
  it('omits the onboarding job options when their flow does not exist', () => {
    const wrapper = mountSteps()
    expect(wrapper.find('[data-testid="first-run-wizard-next-job-find-bug"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="first-run-wizard-next-job-review-pr"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="first-run-wizard-next-job-deliver-ticket"]').exists()).toBe(false)
    expect(wrapper.html()).not.toContain('coming soon')
    expect(wrapper.html().toLowerCase()).not.toContain('mcp token')
    expect(wrapper.html().toLowerCase()).not.toContain('persona')
  })

  it('renders only the available job options in order and emits start-job', async () => {
    const wrapper = mountSteps({ availableJobs: ['deliver_ticket', 'find_bug'] })
    expect(wrapper.find('[data-testid="first-run-wizard-next-job-find-bug"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="first-run-wizard-next-job-deliver-ticket"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="first-run-wizard-next-job-review-pr"]').exists()).toBe(false)
    const text = wrapper.text()
    expect(text.indexOf('Find another bug')).toBeLessThan(text.indexOf('Deliver a ticket'))
    await wrapper.find('[data-testid="first-run-wizard-next-job-find-bug"]').trigger('click')
    await wrapper.find('[data-testid="first-run-wizard-next-job-deliver-ticket"]').trigger('click')
    expect(wrapper.emitted('start-job')).toEqual([['find_bug'], ['deliver_ticket']])
  })

  it('offers System Maps only when the organisation feature is enabled and available', async () => {
    const hidden = mountSteps()
    expect(hidden.find('[data-testid="first-run-wizard-next-system-maps"]').exists()).toBe(false)

    const shown = mountSteps({ systemMapsAvailable: true })
    const link = shown.find('[data-testid="first-run-wizard-next-system-maps"]')
    expect(link.exists()).toBe(true)
    expect(link.attributes('data-route')).toBe('system-maps')
    await link.trigger('click')
    expect(shown.emitted('navigate')).toHaveLength(1)
  })

  it('renders run-again and view-evidence only when available', async () => {
    const bare = mountSteps()
    expect(bare.find('[data-testid="first-run-wizard-next-run-again"]').exists()).toBe(false)
    expect(bare.find('[data-testid="first-run-wizard-next-view-evidence"]').exists()).toBe(false)

    const full = mountSteps({ canRunAgain: true, evidenceAvailable: true })
    await full.find('[data-testid="first-run-wizard-next-run-again"]').trigger('click')
    await full.find('[data-testid="first-run-wizard-next-view-evidence"]').trigger('click')
    expect(full.emitted('run-again')).toHaveLength(1)
    expect(full.emitted('view-evidence')).toHaveLength(1)
  })

  it('shows the dismiss error and disables leaving while a dismissal is in flight', async () => {
    const wrapper = mountSteps({ dismissing: true, dismissError: 'could not dismiss' })
    const explore = wrapper.find('[data-testid="first-run-wizard-next-explore"]')
    expect(explore.attributes('disabled')).toBeDefined()
    expect(wrapper.find('[data-testid="first-run-wizard-dismiss-error"]').text()).toBe('could not dismiss')
  })

  it('always offers browse template pipelines and leave me to explore', async () => {
    const wrapper = mountSteps()
    const library = wrapper.find('[data-testid="first-run-wizard-next-pipeline"]')
    expect(library.attributes('data-route')).toBe('library')
    expect(library.text()).toBe('Browse template pipelines')
    await library.trigger('click')
    expect(wrapper.emitted('navigate')).toHaveLength(1)
    const explore = wrapper.find('[data-testid="first-run-wizard-next-explore"]')
    expect(explore.text()).toBe('Leave me to explore')
    await explore.trigger('click')
    expect(wrapper.emitted('dismiss')).toHaveLength(1)
  })
})

describe('OnboardingNextSteps - runner prerequisite gate', () => {
  it('keeps the runner gate inside next steps and forwards its events', async () => {
    const wrapper = mountSteps({
      runnerReadiness: {
        state: 'not_ready',
        runner: null,
        reason: 'Docker unreachable',
        fix: 'Start Docker',
        required_for_first_run: true,
      },
    })
    const gate = wrapper.find('[data-testid="first-run-wizard-runner-gate"]')
    expect(gate.exists()).toBe(true)
    await wrapper.find('[data-testid="first-run-wizard-runner-gate-recheck"]').trigger('click')
    expect(wrapper.emitted('recheck-runner')).toHaveLength(1)
  })
})
