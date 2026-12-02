/**
 * FAR-2842 - branch coverage for the extracted first-run fast path.
 *
 * The wizard-level spec (OnboardingWizard.spec.ts) proves the end-to-end flow
 * through the composable. This spec drives the component directly with props so
 * every render branch it owns is pinned: the model-backend check states, the
 * handed-off state, each terminal outcome, the cost/token formatting fallbacks,
 * the result-preview extraction, the readiness gate and the error surface.
 */
import { describe, it, expect } from 'vitest'
import { mount } from '@vue/test-utils'
import FirstRunFastPath from '../components/onboarding/FirstRunFastPath.vue'

type Props = Record<string, unknown>

function baseProps(over: Props = {}): Props {
  return {
    modelBackendCheck: 'present',
    modelBackendError: null,
    phase: 'idle',
    spec: '',
    readiness: { runnable: true, unmet: [] },
    readinessRunnable: true,
    runId: null,
    runRecord: null,
    runIo: null,
    starting: false,
    missingWorkflow: false,
    error: null,
    ...over,
  }
}

function mountFastPath(over: Props = {}) {
  return mount(FirstRunFastPath, { props: baseProps(over) as any })
}

const completedRun = {
  run_id: 'run-1',
  status: 'complete',
  pipeline_id: 'pipe-1',
  langgraph_thread_id: 'thread-1',
  total_cost_usd: '0.0123',
  aggregate_cost_usd: '0.0123',
  child_runs_cost_usd: '0.000000',
  child_runs_count: 0,
  token_consumption: { total_tokens: 150 },
  gate_fired: false,
  guardrail_summary: null,
}

describe('FirstRunFastPath - the single model-backend prerequisite', () => {
  it('renders a skeleton while the backend check is loading', () => {
    const wrapper = mountFastPath({ modelBackendCheck: 'loading' })

    expect(wrapper.find('[aria-hidden="true"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="onboarding-wizard-first-run-needs-backend"]').exists()).toBe(false)
  })

  it('surfaces the check failure with the API detail and offers a retry', async () => {
    const wrapper = mountFastPath({ modelBackendCheck: 'error', modelBackendError: 'boom' })

    expect(wrapper.text()).toContain('Could not check for a model backend: boom')

    await wrapper.find('[data-testid="error-alert-retry"]').trigger('click')
    expect(wrapper.emitted('check-backend')).toHaveLength(1)
  })

  it('renders the check failure without an API detail when none was reported', () => {
    const wrapper = mountFastPath({ modelBackendCheck: 'error', modelBackendError: null })

    expect(wrapper.text()).toContain('Could not check for a model backend:')
    expect(wrapper.text()).not.toContain('null')
  })

  it('asks for a backend and keeps the full setup reachable when none exists', async () => {
    const wrapper = mountFastPath({ modelBackendCheck: 'missing' })

    expect(wrapper.find('[data-testid="onboarding-wizard-first-run-needs-backend"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="onboarding-wizard-first-run-add-backend"]').exists()).toBe(true)

    await wrapper.find('[data-testid="onboarding-wizard-first-run-full-setup"]').trigger('click')
    expect(wrapper.emitted('exit-full-setup')).toHaveLength(1)
  })
})

describe('FirstRunFastPath - in-flight and handed-off runs', () => {
  it('shows the running state and links to the live run', () => {
    const wrapper = mountFastPath({
      phase: 'running',
      runId: 'run-1',
      runRecord: { ...completedRun, status: 'running' },
    })

    const running = wrapper.find('[data-testid="onboarding-wizard-first-run-running"]')
    expect(running.text()).toContain('Running your agent')
    expect(wrapper.find('[data-testid="onboarding-wizard-first-run-open-run"]').exists()).toBe(true)
  })

  it('hands off with the live run status and an open-run link', () => {
    const wrapper = mountFastPath({
      phase: 'handed_off',
      runId: 'run-1',
      runRecord: { ...completedRun, status: 'running' },
    })

    const handoff = wrapper.find('[data-testid="onboarding-wizard-first-run-handoff"]')
    expect(handoff.exists()).toBe(true)
    expect(wrapper.find('[data-testid="onboarding-wizard-first-run-status"]').text()).toBe('running')
    expect(wrapper.find('[data-testid="onboarding-wizard-first-run-open-run"]').exists()).toBe(true)
  })

  it('hands off without a status or link when the record never arrived', () => {
    const wrapper = mountFastPath({
      phase: 'handed_off',
      runId: null,
      runRecord: null,
    })

    expect(wrapper.find('[data-testid="onboarding-wizard-first-run-handoff"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="onboarding-wizard-first-run-status"]').text()).toBe('Unknown')
    expect(wrapper.find('[data-testid="onboarding-wizard-first-run-open-run"]').exists()).toBe(false)
  })
})

describe('FirstRunFastPath - terminal outcomes', () => {
  it('degrades to Unknown / Not reported when the terminal record is missing', () => {
    const wrapper = mountFastPath({ phase: 'done', runRecord: null, runIo: null })

    expect(wrapper.find('[data-testid="onboarding-wizard-first-run-result"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="onboarding-wizard-first-run-status"]').text()).toBe('Unknown')
    expect(wrapper.find('[data-testid="onboarding-wizard-first-run-usage"]').text()).toContain('Not reported')
    expect(wrapper.find('[data-testid="onboarding-wizard-first-run-output"]').text()).toContain(
      'No result was reported for this run.',
    )
    // No run means no "view the run" link, but the dashboard exit stays.
    expect(wrapper.find('[data-testid="onboarding-wizard-first-run-view-run"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="onboarding-wizard-first-run-dashboard"]').exists()).toBe(true)
  })

  it('treats a zero cost and a zero token count as unreported rather than $0', () => {
    const wrapper = mountFastPath({
      phase: 'done',
      runId: 'run-1',
      runRecord: {
        ...completedRun,
        total_cost_usd: '',
        aggregate_cost_usd: '0',
        token_consumption: { total_tokens: 0 },
      },
    })

    const usage = wrapper.find('[data-testid="onboarding-wizard-first-run-usage"]').text()
    expect(usage).toContain('Not reported')
    expect(usage).not.toContain('$0')
  })

  it('ignores a non-numeric token consumption total', () => {
    const wrapper = mountFastPath({
      phase: 'done',
      runId: 'run-1',
      runRecord: {
        ...completedRun,
        total_cost_usd: null,
        aggregate_cost_usd: null,
        token_consumption: { total_tokens: '150' },
      },
    })

    expect(wrapper.find('[data-testid="onboarding-wizard-first-run-usage"]').text()).toContain('Not reported')
  })

  it('renders a failed run as failed, not as a success', () => {
    const wrapper = mountFastPath({
      phase: 'done',
      runRecord: { ...completedRun, status: 'failed' },
    })

    const result = wrapper.find('[data-testid="onboarding-wizard-first-run-result"]').text()
    expect(result).toContain('This run did not complete')
    expect(result).not.toContain('Here is the real run record')
  })

  it('renders a cancelled run as cancelled, not as a success', () => {
    const wrapper = mountFastPath({
      phase: 'done',
      runId: null,
      runRecord: { ...completedRun, status: 'cancelled' },
    })

    const result = wrapper.find('[data-testid="onboarding-wizard-first-run-result"]').text()
    expect(result).toContain('This run was cancelled')
    expect(wrapper.find('[data-testid="onboarding-wizard-first-run-status"]').text()).toBe('cancelled')
  })

  it('renders an unexpected terminal status with the neutral finished copy', () => {
    const wrapper = mountFastPath({
      phase: 'done',
      runRecord: { ...completedRun, status: 'throttled' },
    })

    expect(wrapper.find('[data-testid="onboarding-wizard-first-run-result"]').text()).toContain(
      'This run has finished',
    )
  })

  it('shows a fired runtime gate and only the numeric guardrail entries', () => {
    const wrapper = mountFastPath({
      phase: 'done',
      runRecord: {
        ...completedRun,
        gate_fired: true,
        guardrail_summary: { pii: 2, note: 'not-a-count' },
      },
    })

    const gate = wrapper.find('[data-testid="onboarding-wizard-first-run-gate"]').text()
    expect(gate).toContain('Runtime gate: Fired')
    expect(gate).toContain('pii: 2')
    expect(gate).not.toContain('note')
  })

  it('shows a blocked readiness gate when the run record is not runnable', () => {
    const wrapper = mountFastPath({
      phase: 'done',
      readinessRunnable: false,
      runRecord: completedRun,
    })

    expect(wrapper.find('[data-testid="onboarding-wizard-first-run-gate"]').text()).toContain(
      'Readiness: Blocked',
    )
  })

  it('exits to the library from the next-steps card', async () => {
    const wrapper = mountFastPath({ phase: 'done', runId: 'run-1', runRecord: completedRun })

    expect(wrapper.find('[data-testid="onboarding-wizard-first-run-view-run"]').exists()).toBe(true)
    await wrapper.find('[data-testid="onboarding-wizard-first-run-add-bundle"]').trigger('click')
    expect(wrapper.emitted('exit-library')).toHaveLength(1)
  })
})

describe('FirstRunFastPath - result preview extraction', () => {
  it('prefers a trimmed plain-string output', () => {
    const wrapper = mountFastPath({
      phase: 'done',
      runRecord: completedRun,
      runIo: { outputs_json: { node: '  implemented greet()  ' } },
    })

    expect(wrapper.find('[data-testid="onboarding-wizard-first-run-output"]').text()).toBe('implemented greet()')
  })

  it('reads a named text field from an object output', () => {
    const wrapper = mountFastPath({
      phase: 'done',
      runRecord: completedRun,
      runIo: { outputs_json: { node: { text: 'from the text field' } } },
    })

    expect(wrapper.find('[data-testid="onboarding-wizard-first-run-output"]').text()).toBe('from the text field')
  })

  it('falls back to the serialised object when it carries no known field', () => {
    const wrapper = mountFastPath({
      phase: 'done',
      runRecord: completedRun,
      runIo: { outputs_json: { node: { foo: 'bar' } } },
    })

    expect(wrapper.find('[data-testid="onboarding-wizard-first-run-output"]').text()).toBe('{"foo":"bar"}')
  })

  it('skips an unserialisable output and reports that no result was reported', () => {
    const circular: Record<string, unknown> = {}
    circular.output = circular
    const wrapper = mountFastPath({
      phase: 'done',
      runRecord: completedRun,
      runIo: { outputs_json: { node: circular } },
    })

    expect(wrapper.find('[data-testid="onboarding-wizard-first-run-output"]').text()).toContain(
      'No result was reported for this run.',
    )
  })

  it('reports no result when the output entry is not text-shaped', () => {
    const wrapper = mountFastPath({
      phase: 'done',
      runRecord: completedRun,
      runIo: { outputs_json: { node: 42 } },
    })

    expect(wrapper.find('[data-testid="onboarding-wizard-first-run-output"]').text()).toContain(
      'No result was reported for this run.',
    )
  })

  it('truncates a very long result to 1600 characters with an ellipsis', () => {
    const long = `${'a'.repeat(1700)}`
    const wrapper = mountFastPath({
      phase: 'done',
      runRecord: completedRun,
      runIo: { outputs_json: { node: long } },
    })

    const output = wrapper.find('[data-testid="onboarding-wizard-first-run-output"]').text()
    expect(output).toHaveLength(1601)
    expect(output.endsWith('…')).toBe(true)
  })
})

describe('FirstRunFastPath - idle surface', () => {
  it('renders the pre-selected outcome with no readiness blockers', () => {
    const wrapper = mountFastPath({ readiness: null, readinessRunnable: true })

    expect(wrapper.find('[data-testid="onboarding-wizard-first-run-outcome-title"]').text()).toContain(
      'Run an agent on a spec',
    )
    expect(wrapper.find('[data-testid="onboarding-wizard-first-run-blocked"]').exists()).toBe(false)
  })

  it('lists the unmet requirements when the readiness gate is blocked', () => {
    const wrapper = mountFastPath({
      readinessRunnable: false,
      readiness: {
        runnable: false,
        unmet: [{ code: 'model_backend.missing', detail: 'No active model backend' }],
      },
    })

    const blocked = wrapper.find('[data-testid="onboarding-wizard-first-run-blocked"]')
    expect(blocked.exists()).toBe(true)
    expect(blocked.text()).toContain('No active model backend')
    expect(wrapper.find('[data-testid="onboarding-wizard-first-run-start"]').attributes('disabled')).toBeDefined()
  })

  it('disables the start button while the spec is blank', () => {
    const wrapper = mountFastPath({ spec: '   ' })

    expect(wrapper.find('[data-testid="onboarding-wizard-first-run-start"]').attributes('disabled')).toBeDefined()
  })

  it('emits the spec change and the run intent', async () => {
    const wrapper = mountFastPath({ spec: 'Add a greet function' })

    await wrapper.find('[data-testid="onboarding-wizard-first-run-spec"]').setValue('Add a greet function')
    expect(wrapper.emitted('update:spec')?.[0]).toEqual(['Add a greet function'])

    await wrapper.find('[data-testid="onboarding-wizard-first-run-start"]').trigger('click')
    expect(wrapper.emitted('run')).toHaveLength(1)
  })

  it('shows the creating label while starting', () => {
    const wrapper = mountFastPath({ spec: 'Add a greet function', starting: true })

    expect(wrapper.find('[data-testid="onboarding-wizard-first-run-start"]').text()).toBe('Starting...')
  })

  it('uses the workflow-missing copy when the starter could not be resolved', () => {
    const wrapper = mountFastPath({ phase: 'error', missingWorkflow: true })

    expect(wrapper.text()).toContain('The Simplest Workflow starter could not be found in the library.')
  })

  it('surfaces a raw error message, or the generic fallback when none was reported', () => {
    const withMessage = mountFastPath({ phase: 'error', error: 'the API went away' })
    expect(withMessage.text()).toContain('the API went away')

    const withoutMessage = mountFastPath({ phase: 'error', error: null })
    expect(withoutMessage.text()).toContain('The first run could not be started.')
  })

  it('retries the run from the error alert', async () => {
    const wrapper = mountFastPath({ phase: 'error', error: 'boom' })

    await wrapper.find('[data-testid="error-alert-retry"]').trigger('click')
    expect(wrapper.emitted('run')).toHaveLength(1)
  })

  it('keeps the full wizard reachable from the idle surface', async () => {
    const wrapper = mountFastPath({ spec: 'Add a greet function' })

    await wrapper.find('[data-testid="onboarding-wizard-first-run-full-setup"]').trigger('click')
    expect(wrapper.emitted('exit-full-setup')).toHaveLength(1)
  })
})
