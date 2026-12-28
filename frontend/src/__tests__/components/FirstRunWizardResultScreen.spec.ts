import { describe, it, expect } from 'vitest'
import { mount } from '@vue/test-utils'
import FirstRunWizardResultScreen from '../../components/onboarding/FirstRunWizardResultScreen.vue'

const RouterLinkStub = {
  name: 'RouterLink',
  props: ['to'],
  emits: ['click'],
  template: '<a :data-route="String(to && to.name)" @click="$emit(\'click\')"><slot /></a>',
}

const EvidenceExportStub = {
  name: 'RunEvidencePackExport',
  props: ['runId'],
  template: '<div data-testid="stubbed-evidence-export" />',
}

function mountScreen(over: Record<string, unknown> = {}) {
  return mount(FirstRunWizardResultScreen, {
    props: {
      phase: 'done',
      error: null,
      missingWorkflow: false,
      runId: null,
      runRecord: null,
      runIo: null,
      runAudit: null,
      runAuditError: false,
      runChecks: null,
      runChecksError: false,
      readinessRunnable: true,
      readinessUnmet: [],
      pipelineId: null,
      pipelineName: null,
      modelBackendName: null,
      ...over,
    },
    global: {
      stubs: {
        RouterLink: RouterLinkStub,
        RunEvidencePackExport: EvidenceExportStub,
      },
    },
  })
}

const completedRun = {
  run_id: 'run-1',
  status: 'complete',
  pipeline_id: 'pipe-1',
  pipeline_name: 'Simplest Workflow',
  langgraph_thread_id: 'thread-1',
  error_detail: null,
  error_code: null,
  total_cost_usd: '0.0123',
  aggregate_cost_usd: '0.0123',
  child_runs_cost_usd: '0.000000',
  child_runs_count: 0,
  token_consumption: { total_tokens: 150 },
  gate_fired: true,
  guardrail_summary: { pii_guard: 2 },
  execution_origin: null,
  dispatcher: null,
}

const runIo = {
  run_id: 'run-1',
  status: 'complete',
  outputs_json: { 'spec-implementer': { output: 'Done: implemented greet()' } },
  stdout_total_length: 0,
  stderr_total_length: 0,
}

const attestedAudit = [
  {
    run_id: 'run-1',
    source: 'structured_event',
    provenance: 'attested',
    excerpt: 'run_started',
    recorded_at: '2026-01-01T00:00:00Z',
  },
  {
    run_id: 'run-1',
    source: 'workspace_log_tail',
    provenance: 'observed',
    excerpt: 'tail',
    recorded_at: null,
  },
]

const checkItems = [
  {
    id: 'check-result-1',
    run_id: 'run-1',
    node_id: null,
    check_id: 'check-def-1',
    outcome: 'pass',
    passed: true,
    score: 0.9,
    detail: 'looks good',
    error_code: null,
    judge_confidence_kind: null,
    evaluated_at: '2026-01-01T00:00:00Z',
    resolution: 'auto',
    resolution_reason: null,
    resolved_at: null,
    resolved_by: null,
  },
]

describe('FirstRunWizardResultScreen - live and handoff states', () => {
  it('shows creating and running live status and hides next steps while live', () => {
    const creating = mountScreen({ phase: 'creating', pipelineId: 'pipe-1' })
    expect(creating.find('[data-testid="first-run-wizard-live-status"]').text()).toContain('Creating the Simplest Workflow pipeline')
    expect(creating.find('[data-testid="first-run-wizard-next-steps"]').exists()).toBe(false)
    expect(creating.find('[data-testid="first-run-wizard-concept-notes"]').exists()).toBe(false)

    const queued = mountScreen({ phase: 'running', runId: 'run-1', runRecord: { ...completedRun, status: 'pending' } })
    expect(queued.find('[data-testid="first-run-wizard-live-status"]').text()).toContain('queued')

    const running = mountScreen({ phase: 'running', runId: 'run-1', runRecord: { ...completedRun, status: 'running' } })
    expect(running.find('[data-testid="first-run-wizard-live-status"]').text()).toContain('status: running')

    const unknownStatus = mountScreen({ phase: 'running', runId: 'run-1', runRecord: null })
    expect(unknownStatus.find('[data-testid="first-run-wizard-live-status"]').text()).toContain('status: Unknown')
  })

  it('shows the unknown status in the handoff block when no run record is loaded', () => {
    const wrapper = mountScreen({ phase: 'handed_off', runId: null, runRecord: null })
    expect(wrapper.find('[data-testid="first-run-wizard-live-status"]').text()).toBe('Unknown')
    expect(wrapper.find('[data-testid="first-run-wizard-handoff"]').text()).toContain('Run status: Unknown')
    expect(wrapper.find('[data-testid="first-run-wizard-handoff-open-run"]').exists()).toBe(false)
  })

  it('renders a blocked readiness gate in the run checks', () => {
    const wrapper = mountScreen({
      phase: 'done',
      runId: 'run-1',
      runRecord: completedRun,
      readinessRunnable: false,
    })
    expect(wrapper.find('[data-testid="first-run-wizard-checks"]').text()).toContain('Blocked')
  })

  it('emits navigate from the live open-run link', async () => {
    const wrapper = mountScreen({ phase: 'running', runId: 'run-1', runRecord: { ...completedRun, status: 'running' } })
    const link = wrapper.find('[data-testid="first-run-wizard-live-open-run"]')
    expect(link.attributes('data-route')).toBe('run-detail')
    await link.trigger('click')
    expect(wrapper.emitted('navigate')).toHaveLength(1)
  })

  it('renders the handed-off notice with the still-live run status and link', async () => {
    const wrapper = mountScreen({ phase: 'handed_off', runId: 'run-1', runRecord: { ...completedRun, status: 'running' } })
    expect(wrapper.find('[data-testid="first-run-wizard-handoff"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="first-run-wizard-handoff"]').text()).toContain('Run status: running')
    expect(wrapper.find('[data-testid="first-run-wizard-live-status"]').text()).toBe('running')
    expect(wrapper.find('[data-testid="first-run-wizard-next-steps"]').exists()).toBe(true)
    await wrapper.find('[data-testid="first-run-wizard-handoff-open-run"]').trigger('click')
    expect(wrapper.emitted('navigate')).toHaveLength(1)
  })
})

describe('FirstRunWizardResultScreen - terminal result', () => {
  it('renders the complete run result, checks, concept notes, receipt and next steps', async () => {
    const wrapper = mountScreen({
      phase: 'done',
      runId: 'run-1',
      runRecord: completedRun,
      runIo,
      runAudit: attestedAudit.filter(entry => entry.provenance === 'attested'),
      runChecks: checkItems,
      pipelineId: 'pipe-1',
      pipelineName: 'Simplest Workflow',
      modelBackendName: 'My Model Backend',
    })

    expect(wrapper.find('[data-testid="first-run-wizard-result-summary"]').text()).toContain('Your first run')
    expect(wrapper.find('[data-testid="first-run-wizard-status"]').text()).toBe('complete')
    expect(wrapper.find('[data-testid="first-run-wizard-usage"]').text()).toContain('$0.0123')
    expect(wrapper.find('[data-testid="first-run-wizard-usage"]').text()).toContain('150 tokens')
    expect(wrapper.find('[data-testid="first-run-wizard-checks"]').text()).toContain('Passed')
    expect(wrapper.find('[data-testid="first-run-wizard-checks"]').text()).toContain('Delivery guard: Fired')
    expect(wrapper.find('[data-testid="first-run-wizard-checks"]').text()).toContain('pii_guard: 2')
    expect(wrapper.find('[data-testid="first-run-wizard-output"]').text()).toContain('Done: implemented greet()')

    expect(wrapper.find('[data-testid="first-run-wizard-note-model"]').text()).toContain('My Model Backend')
    expect(wrapper.find('[data-testid="first-run-wizard-note-pipeline"]').text()).toContain('Simplest Workflow')
    expect(wrapper.find('[data-testid="first-run-wizard-note-runner"]').text()).toContain('in-process')

    expect(wrapper.find('[data-testid="first-run-wizard-evidence-toggle"]').exists()).toBe(true)

    expect(wrapper.find('[data-testid="first-run-wizard-receipt-run-id"]').text()).toBe('run-1')
    expect(wrapper.find('[data-testid="first-run-wizard-receipt-pipeline-id"]').text()).toBe('pipe-1')
    expect(wrapper.find('[data-testid="first-run-wizard-audit"]').text()).toContain('run_started')
    expect(wrapper.find('[data-testid="first-run-wizard-audit"]').text()).toContain('Attested')
    expect(wrapper.find('[data-testid="first-run-wizard-check"]').text()).toContain('Passed')
    expect(wrapper.find('[data-testid="first-run-wizard-check"]').text()).toContain('looks good')

    const exportStub = wrapper.findComponent({ name: 'RunEvidencePackExport' })
    expect(exportStub.props('runId')).toBe('run-1')

    expect(wrapper.find('[data-testid="first-run-wizard-next-open-run"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="first-run-wizard-next-pipeline"]').attributes('data-route')).toBe('library')
    expect(wrapper.find('[data-testid="first-run-wizard-next-explore"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="first-run-wizard-next-open-pr"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="first-run-wizard-next-open-review"]').exists()).toBe(false)
    for (const testid of [
      'first-run-wizard-next-open-run',
      'first-run-wizard-next-pipeline',
    ]) {
      await wrapper.find(`[data-testid="${testid}"]`).trigger('click')
    }
    expect(wrapper.emitted('navigate')).toHaveLength(2)
    await wrapper.find('[data-testid="first-run-wizard-next-run-again"]').trigger('click')
    expect(wrapper.emitted('retry')).toHaveLength(1)
    await wrapper.find('[data-testid="first-run-wizard-next-explore"]').trigger('click')
    expect(wrapper.emitted('dismiss')).toHaveLength(1)
    await wrapper.find('[data-testid="first-run-wizard-evidence-toggle"]').trigger('click')
    expect(wrapper.find('[data-testid="first-run-wizard-receipt"]').exists()).toBe(false)
    await wrapper.find('[data-testid="first-run-wizard-next-view-evidence"]').trigger('click')
    expect(wrapper.find('[data-testid="first-run-wizard-receipt"]').exists()).toBe(true)
  })

  it('renders the frozen binding snapshot values on the receipt', async () => {
    const bindingSnapshot = {
      schema_version: '1',
      snapshot_identity: {
        run_id: 'run-1',
        minted_at: '2026-12-21T10:00:00+00:00',
        snapshot_digest: 'sha256:' + 'c'.repeat(64),
      },
      snapshot_identity_provenance: {
        run_id: { provenance_class: 'observed' },
        minted_at: { provenance_class: 'observed' },
        snapshot_digest: { provenance_class: 'derived', method: 'binding_snapshot.canonical_digest' },
      },
      slots: [
        {
          slot: 'model_endpoint',
          contract_version: '1.0',
          adapter_identifier: 'model_endpoint/custom',
          adapter_version: '1',
          adapter_digest: 'sha256:' + 'a'.repeat(64),
          manifest_digest: 'sha256:' + 'b'.repeat(64),
          resolved_capabilities: ['completion.invoke'],
          capability_deltas: [],
          model_requested_classes: ['builder'],
          model_requested_identities: ['snapshot-model'],
          model_served_identities: [],
          model_identity_origins: ['node_model_class'],
          model_identity_provenance: {
            model_requested_classes: { provenance_class: 'derived', method: 'run_snapshot.graph_json.nodes.model_class' },
          },
          binding_config: { model_backends: [{ model_backend_id: 'backend-1', model_id: 'snapshot-model' }] },
        },
      ],
    }
    const wrapper = mountScreen({
      phase: 'done',
      runId: 'run-1',
      runRecord: { ...completedRun, binding_snapshot: bindingSnapshot },
      pipelineId: 'pipe-1',
    })

    const receiptSnapshot = wrapper.find('[data-testid="first-run-wizard-receipt-binding-snapshot"]')
    expect(receiptSnapshot.exists()).toBe(true)
    expect(receiptSnapshot.text()).toContain('Frozen binding snapshot')
    expect(receiptSnapshot.text()).toContain('model_endpoint/custom v1')
    expect(receiptSnapshot.text()).toContain('snapshot-model')
    const identity = receiptSnapshot.find('[data-testid="run-binding-snapshot-identity"]')
    expect(identity.exists()).toBe(true)
    expect(identity.text()).toContain('sha256:' + 'c'.repeat(64))
    expect(identity.text()).toContain('2026-12-21T10:00:00+00:00')
    const provenance = receiptSnapshot.find('[data-testid="run-binding-snapshot-provenance"]')
    expect(provenance.exists()).toBe(true)
    expect(provenance.text()).toContain('snapshot_identity.snapshot_digest')
    expect(provenance.text()).toContain('model_endpoint.model_requested_classes')
  })

  it('omits the binding snapshot section when the run record carries none', async () => {
    const wrapper = mountScreen({
      phase: 'done',
      runId: 'run-1',
      runRecord: completedRun,
      pipelineId: 'pipe-1',
    })

    expect(wrapper.find('[data-testid="first-run-wizard-receipt-binding-snapshot"]').exists()).toBe(false)
  })

  it('omits the cost span when only tokens were reported', () => {
    const wrapper = mountScreen({
      phase: 'done',
      runId: 'run-1',
      runRecord: { ...completedRun, total_cost_usd: null, aggregate_cost_usd: null, token_consumption: { total_tokens: 42 } },
    })
    const usage = wrapper.find('[data-testid="first-run-wizard-usage"]').text()
    expect(usage).toContain('42 tokens')
    expect(usage).not.toContain('$')
  })

  it('truncates a very long agent output', () => {
    const wrapper = mountScreen({
      phase: 'done',
      runId: 'run-1',
      runRecord: completedRun,
      runIo: { ...runIo, outputs_json: { node: 'x'.repeat(1700) } },
    })
    const output = wrapper.find('[data-testid="first-run-wizard-output"]').text()
    expect(output.endsWith('…')).toBe(true)
    expect(output.length).toBeLessThanOrEqual(1601)
  })

  it('treats an unserialisable output as not reported', () => {
    const circular: Record<string, unknown> = {}
    circular.self = circular
    const wrapper = mountScreen({
      phase: 'done',
      runId: 'run-1',
      runRecord: completedRun,
      runIo: { ...runIo, outputs_json: { node: circular } },
    })
    expect(wrapper.find('[data-testid="first-run-wizard-output"]').text()).toContain('No result was reported')
  })

  it('formats a whole-dollar cost without leaving a trailing dot', () => {
    const wrapper = mountScreen({
      phase: 'done',
      runId: 'run-1',
      runRecord: { ...completedRun, total_cost_usd: '15', aggregate_cost_usd: '15' },
    })
    expect(wrapper.find('[data-testid="first-run-wizard-usage"]').text()).toContain('$15')
  })

  it('renders a first-class failure with the reason, retry and run link', async () => {
    const wrapper = mountScreen({
      phase: 'done',
      runId: 'run-1',
      runRecord: { ...completedRun, status: 'failed', error_detail: 'Model refused the request' },
      runIo,
      pipelineId: 'pipe-1',
      pipelineName: 'Simplest Workflow',
    })
    expect(wrapper.find('[data-testid="first-run-wizard-failure"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="first-run-wizard-failure-reason"]').text()).toContain('Model refused the request')
    expect(wrapper.find('[data-testid="first-run-wizard-result-summary"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="first-run-wizard-status"]').text()).toBe('failed')
    expect(wrapper.find('[data-testid="first-run-wizard-failure-open-run"]').attributes('data-route')).toBe('run-detail')
    await wrapper.find('[data-testid="first-run-wizard-retry"]').trigger('click')
    expect(wrapper.emitted('retry')).toHaveLength(1)
    await wrapper.find('[data-testid="first-run-wizard-failure-open-run"]').trigger('click')
    expect(wrapper.emitted('navigate')).toHaveLength(1)
  })

  it('falls back to the error code and then the generic failure reason', () => {
    const withCode = mountScreen({
      phase: 'done',
      runRecord: { ...completedRun, status: 'failed', error_detail: null, error_code: 'provider.rate_limited' },
    })
    expect(withCode.find('[data-testid="first-run-wizard-failure-reason"]').text()).toBe('provider.rate_limited')

    const generic = mountScreen({
      phase: 'done',
      runRecord: { ...completedRun, status: 'failed', error_detail: null, error_code: null },
    })
    expect(generic.find('[data-testid="first-run-wizard-failure-reason"]').text()).toContain('The run ended in failure.')
  })

  it('renders the cancelled outcome as a warning without a failure block', () => {
    const wrapper = mountScreen({
      phase: 'done',
      runId: 'run-1',
      runRecord: { ...completedRun, status: 'cancelled' },
    })
    expect(wrapper.find('[data-testid="first-run-wizard-failure"]').exists()).toBe(false)
    const summary = wrapper.find('[data-testid="first-run-wizard-result-summary"]')
    expect(summary.text()).toContain('This run was cancelled')
    expect(summary.classes()).toContain('bg-warning/10')
  })

  it('renders unknown terminal statuses as the generic terminal outcome', () => {
    const wrapper = mountScreen({
      phase: 'done',
      runRecord: { ...completedRun, status: 'paused' },
    })
    expect(wrapper.find('[data-testid="first-run-wizard-result-summary"]').text()).toContain('This run has finished')
  })

  it('reports usage and result as not reported when the run carries neither', () => {
    const wrapper = mountScreen({
      phase: 'done',
      runId: 'run-1',
      runRecord: { ...completedRun, total_cost_usd: null, aggregate_cost_usd: '0.000000', token_consumption: null },
      runIo: { ...runIo, outputs_json: null },
    })
    expect(wrapper.find('[data-testid="first-run-wizard-usage"]').text()).toContain('Not reported')
    expect(wrapper.find('[data-testid="first-run-wizard-output"]').text()).toContain('No result was reported')
  })

  it('handles an empty run record and empty object/JSON output shapes', () => {
    const noRecord = mountScreen({ phase: 'done', runIo: { ...runIo, outputs_json: { node: { value: 42 } } } })
    expect(noRecord.find('[data-testid="first-run-wizard-status"]').text()).toBe('Unknown')
    const textOutput = mountScreen({
      phase: 'done',
      runRecord: { ...completedRun, total_cost_usd: null, aggregate_cost_usd: null, token_consumption: { total_tokens: 0 } },
      runIo: { ...runIo, outputs_json: { node: { message: 'hello from the agent' } } },
    })
    expect(textOutput.find('[data-testid="first-run-wizard-usage"]').text()).toContain('Not reported')
    expect(textOutput.find('[data-testid="first-run-wizard-output"]').text()).toBe('hello from the agent')
    const unknownShot = mountScreen({
      phase: 'done',
      runIo: { ...runIo, outputs_json: { node: { weird: 'x' } } },
    })
    expect(unknownShot.find('[data-testid="first-run-wizard-output"]').text()).toBe('{"weird":"x"}')
    const plainShot = mountScreen({
      phase: 'done',
      runIo: { ...runIo, outputs_json: { node: 'plain string output' } },
    })
    expect(plainShot.find('[data-testid="first-run-wizard-output"]').text()).toBe('plain string output')
    const blankShot = mountScreen({
      phase: 'done',
      runIo: { ...runIo, outputs_json: { node: { output: '   ' } } },
    })
    expect(blankShot.find('[data-testid="first-run-wizard-output"]').text()).toBe('{"output":"   "}')
    const nullShot = mountScreen({
      phase: 'done',
      runIo: { ...runIo, outputs_json: { node: null } },
    })
    expect(nullShot.find('[data-testid="first-run-wizard-output"]').text()).toContain('No result was reported')
    const emptyOutputs = mountScreen({
      phase: 'done',
      runIo: { ...runIo, outputs_json: {} },
    })
    expect(emptyOutputs.find('[data-testid="first-run-wizard-output"]').text()).toContain('No result was reported')
  })
})

describe('FirstRunWizardResultScreen - receipt field provenance (FAR-3410)', () => {
  const fieldProvenance = [
    { field: 'status', provenance_class: 'observed', value: 'complete', method: null, author: null, reason: null },
    {
      field: 'run_classification.value',
      provenance_class: 'derived',
      value: 'delivered',
      method: 'pipeline_engine.classify_run',
      author: null,
      reason: null,
    },
    {
      field: 'run_classification.delivered_pr_urls',
      provenance_class: 'reported',
      value: ['https://github.com/farnalabs/farna-control/pull/1'],
      method: null,
      author: 'agent',
      reason: null,
    },
    {
      field: 'total_cost_usd',
      provenance_class: 'unavailable',
      value: null,
      method: null,
      author: null,
      reason: 'Total cost has not been reported for this run.',
    },
  ]

  it('renders each provenance class distinctly on the receipt with its qualifier', async () => {
    const wrapper = mountScreen({
      phase: 'done',
      runId: 'run-1',
      runRecord: { ...completedRun, field_provenance: fieldProvenance },
      pipelineId: 'pipe-1',
    })

    const receipt = wrapper.find('[data-testid="first-run-wizard-receipt"]')
    expect(receipt.exists()).toBe(true)
    const rows = receipt.findAll('[data-testid="run-field-provenance-row"]')
    expect(rows).toHaveLength(4)
    expect(rows[0].attributes('data-provenance-class')).toBe('observed')
    expect(rows[0].text()).toContain('Observed')
    expect(rows[1].attributes('data-provenance-class')).toBe('derived')
    expect(rows[1].text()).toContain('Method: pipeline_engine.classify_run')
    expect(rows[2].attributes('data-provenance-class')).toBe('reported')
    expect(rows[2].text()).toContain('Author: agent')
    expect(rows[3].attributes('data-provenance-class')).toBe('unavailable')
    expect(rows[3].text()).toContain('Reason: Total cost has not been reported for this run.')
  })
})

describe('FirstRunWizardResultScreen - failure path', () => {
  it('shows the error reason, retry, resolved runs link and next steps when no run exists', async () => {
    const wrapper = mountScreen({ phase: 'error', error: 'Network down', runId: null, runRecord: null })
    expect(wrapper.find('[data-testid="first-run-wizard-failure"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="first-run-wizard-failure-reason"]').text()).toBe('Network down')
    expect(wrapper.find('[data-testid="first-run-wizard-failure-open-run"]').attributes('data-route')).toBe('runs-list')
    expect(wrapper.find('[data-testid="first-run-wizard-next-open-run"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="first-run-wizard-receipt"]').exists()).toBe(false)
    await wrapper.find('[data-testid="first-run-wizard-retry"]').trigger('click')
    expect(wrapper.emitted('retry')).toHaveLength(1)
  })

  it('surfaces unmet readiness requirements when the pipeline is not runnable', () => {
    const wrapper = mountScreen({
      phase: 'error',
      error: null,
      pipelineId: 'pipe-1',
      readinessRunnable: false,
      readinessUnmet: [{ code: 'model_backend.missing', detail: 'No active model backend' }],
    })
    expect(wrapper.find('[data-testid="first-run-wizard-failure"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="first-run-wizard-failure-reason"]').text()).toBe(
      'This pipeline cannot run yet: No active model backend',
    )
    expect(wrapper.find('[data-testid="first-run-wizard-concept-notes"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="first-run-wizard-retry"]').exists()).toBe(true)
  })

  it('explains a missing Simplest Workflow starter', () => {
    const wrapper = mountScreen({ phase: 'error', missingWorkflow: true, error: null })
    expect(wrapper.find('[data-testid="first-run-wizard-failure-reason"]').text()).toContain('Simplest Workflow starter could not be found')
  })

  it('falls back to the generic start failure when no error text is supplied', () => {
    const wrapper = mountScreen({ phase: 'error', error: null })
    expect(wrapper.find('[data-testid="first-run-wizard-failure-reason"]').text()).toContain('The first run could not be started')
  })
})

describe('FirstRunWizardResultScreen - receipt errors and retries', () => {
  it('renders the audit and check error states with working retries', async () => {
    const wrapper = mountScreen({
      phase: 'done',
      runId: 'run-1',
      runRecord: completedRun,
      runAuditError: true,
      runChecksError: true,
    })
    expect(wrapper.find('[data-testid="first-run-wizard-audit"]').text()).toContain('could not be loaded')
    expect(wrapper.find('[data-testid="first-run-wizard-check"]').text()).toContain('could not be loaded')
    await wrapper.find('[data-testid="first-run-wizard-audit-retry"]').trigger('click')
    await wrapper.find('[data-testid="first-run-wizard-check-retry"]').trigger('click')
    expect(wrapper.emitted('retry-audit')).toHaveLength(1)
    expect(wrapper.emitted('retry-checks')).toHaveLength(1)
  })

  it('renders empty audit and check lists as explicit none states', async () => {
    const wrapper = mountScreen({
      phase: 'done',
      runId: 'run-1',
      runRecord: completedRun,
      runAudit: [],
      runChecks: [],
    })
    expect(wrapper.find('[data-testid="first-run-wizard-audit"]').text()).toContain('No audit event recorded')
    expect(wrapper.find('[data-testid="first-run-wizard-check"]').text()).toContain('No check attached')
  })

  it('renders a failed check and its outcome, score and detail', async () => {
    const wrapper = mountScreen({
      phase: 'done',
      runId: 'run-1',
      runRecord: completedRun,
      runAudit: [],
      runChecks: [{ ...checkItems[0], passed: false, outcome: 'fail', score: 0.1, detail: 'bad answer' }],
    })
    const checkText = wrapper.find('[data-testid="first-run-wizard-check"]').text()
    expect(checkText).toContain('Failed')
    expect(checkText).toContain('fail')
    expect(checkText).toContain('Score 0.1')
    expect(checkText).toContain('bad answer')
  })

  it('formats a non-ISO audit timestamp by falling back to the recorded value', async () => {
    const wrapper = mountScreen({
      phase: 'done',
      runId: 'run-1',
      runRecord: completedRun,
      runAudit: [{ ...attestedAudit[0], recorded_at: 'not-a-date' }],
    })
    expect(wrapper.find('[data-testid="first-run-wizard-audit"]').text()).toContain('not-a-date')
  })
})

describe('FirstRunWizardResultScreen - runner gate', () => {
  const readyRunner = {
    state: 'ready' as const,
    runner: 'bundled-runner',
    reason: null,
    fix: null,
    required_for_first_run: false,
  }
  const notReadyRunner = {
    state: 'not_ready' as const,
    runner: null,
    reason: 'Docker engine unreachable',
    fix: 'Start the Docker engine',
    required_for_first_run: true,
  }

  it('offers the sandbox next step inside next steps when the runner is ready', async () => {
    const wrapper = mountScreen({ runnerReadiness: readyRunner })

    const gate = wrapper.find('[data-testid="first-run-wizard-runner-gate"]')
    expect(gate.exists()).toBe(true)
    expect(gate.attributes('data-runner-state')).toBe('ready')
    expect(wrapper.find('[data-testid="first-run-wizard-next-steps"]').find('[data-testid="first-run-wizard-runner-gate"]').exists()).toBe(true)

    const link = wrapper.find('[data-testid="first-run-wizard-runner-gate-sandbox-run"]')
    expect(link.attributes('data-route')).toBe('pipeline-list')
    await link.trigger('click')
    expect(wrapper.emitted('navigate')).toHaveLength(1)
  })

  it('hard-blocks the sandbox step when not ready and forwards the re-check event', async () => {
    const wrapper = mountScreen({ runnerReadiness: notReadyRunner })

    expect(wrapper.find('[data-testid="first-run-wizard-runner-gate"]').attributes('data-runner-state')).toBe('not_ready')
    expect(wrapper.find('[data-testid="first-run-wizard-runner-gate-sandbox-run"]').exists()).toBe(false)

    await wrapper.find('[data-testid="first-run-wizard-runner-gate-recheck"]').trigger('click')
    expect(wrapper.emitted('recheck-runner')).toHaveLength(1)
  })

  it('forwards the in-flight re-check state to the runner gate', () => {
    const wrapper = mountScreen({ runnerReadiness: notReadyRunner, runnerRechecking: true })

    expect(wrapper.find('[data-testid="first-run-wizard-runner-gate-recheck"]').text()).toContain('Checking...')
  })

  it('treats a null re-check flag as not in flight', () => {
    const wrapper = mountScreen({ runnerReadiness: notReadyRunner, runnerRechecking: null })

    expect(wrapper.find('[data-testid="first-run-wizard-runner-gate-recheck"]').text()).not.toContain('Checking...')
  })

  it('treats missing runner readiness as unknown and never offers the sandbox step', () => {
    const wrapper = mountScreen({
      phase: 'done',
      runId: 'run-1',
      runRecord: completedRun,
    })

    expect(wrapper.find('[data-testid="first-run-wizard-runner-gate"]').attributes('data-runner-state')).toBe('unknown')
    expect(wrapper.find('[data-testid="first-run-wizard-runner-gate-status"]').text()).toContain('not verified yet')
    expect(wrapper.find('[data-testid="first-run-wizard-runner-gate-sandbox-run"]').exists()).toBe(false)
  })
})

describe('FirstRunWizardResultScreen - concept notes', () => {
  it('uses generic model and pipeline notes when names are absent', () => {
    const wrapper = mountScreen({
      phase: 'done',
      runId: 'run-1',
      runRecord: completedRun,
      pipelineId: 'pipe-1',
    })
    expect(wrapper.find('[data-testid="first-run-wizard-note-model"]').text()).toContain('This model backend produced this output.')
    expect(wrapper.find('[data-testid="first-run-wizard-note-pipeline"]').text()).toContain('The Simplest Workflow pipeline graph produced these steps.')
  })

  it('names a dispatched runner and dispatcher honestly', () => {
    const named = mountScreen({
      phase: 'done',
      runId: 'run-1',
      runRecord: { ...completedRun, execution_origin: 'dispatched', dispatcher: 'sandbox-runner' },
      pipelineId: 'pipe-1',
    })
    expect(named.find('[data-testid="first-run-wizard-note-runner"]').text()).toContain('sandbox-runner')

    const unnamed = mountScreen({
      phase: 'done',
      runId: 'run-1',
      runRecord: { ...completedRun, execution_origin: 'dispatched', dispatcher: null },
      pipelineId: 'pipe-1',
    })
    expect(unnamed.find('[data-testid="first-run-wizard-note-runner"]').text()).toContain('external runner')
  })
})

describe('FirstRunWizardResultScreen - FAR-3569 outcome-first result and next steps', () => {
  it('shows the change outcome, opens the concrete PR outcome first and omits unavailable options', async () => {
    const wrapper = mountScreen({
      phase: 'done',
      runId: 'run-1',
      runRecord: completedRun,
      pipelineId: 'pipe-1',
      changeEvidence: {
        changedFiles: ['src/a.ts'],
        branchName: 'onboarding/find-bug/abc',
        commitSha: 'abc123',
        prUrls: ['https://github.com/acme/repo/pull/9'],
      },
    })

    expect(wrapper.find('[data-testid="first-run-wizard-result-summary"]').text()).toContain('The change is ready')
    expect(wrapper.find('[data-testid="first-run-wizard-change-files"]').text()).toContain('src/a.ts')
    expect(wrapper.find('[data-testid="first-run-wizard-next-open-pr"]').attributes('href')).toBe('https://github.com/acme/repo/pull/9')
    expect(wrapper.find('[data-testid="first-run-wizard-next-open-run"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="first-run-wizard-next-job-find-bug"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="first-run-wizard-next-system-maps"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="first-run-wizard-next-fix-review"]').exists()).toBe(false)
  })

  it('shows System Maps only when its capability prop is available and renders configured job options', async () => {
    const wrapper = mountScreen({
      phase: 'done',
      runId: 'run-1',
      runRecord: completedRun,
      availableJobs: ['find_bug'],
      systemMapsAvailable: true,
    })

    expect(wrapper.find('[data-testid="first-run-wizard-next-system-maps"]').attributes('data-route')).toBe('system-maps')
    expect(wrapper.find('[data-testid="first-run-wizard-next-job-find-bug"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="first-run-wizard-next-job-review-pr"]').exists()).toBe(false)
  })

  it('forwards change-setup, dismiss, start-job and fix-review events from the result surface', async () => {
    const failure = mountScreen({ phase: 'error', error: 'Network down', runId: null, runRecord: null })
    await failure.find('[data-testid="first-run-wizard-change-setup"]').trigger('click')
    expect(failure.emitted('change-setup')).toHaveLength(1)

    const withReview = mountScreen({
      phase: 'done',
      runId: 'run-1',
      runRecord: completedRun,
      availableJobs: ['find_bug', 'review_pr'],
      changeEvidence: { postedReview: { id: 'review-1', url: 'https://github.com/acme/repo/pull/9#review' } },
    })
    await withReview.find('[data-testid="first-run-wizard-next-fix-review"]').trigger('click')
    await withReview.find('[data-testid="first-run-wizard-next-job-find-bug"]').trigger('click')
    await withReview.find('[data-testid="first-run-wizard-next-job-review-pr"]').trigger('click')
    await withReview.find('[data-testid="first-run-wizard-next-explore"]').trigger('click')

    expect(withReview.emitted('fix-review')).toEqual([[
      { id: 'review-1', url: 'https://github.com/acme/repo/pull/9#review', status: null },
    ]])
    expect(withReview.emitted('start-job')).toEqual([['find_bug'], ['review_pr']])
    expect(withReview.emitted('dismiss')).toHaveLength(1)
  })

  it('shows preserved change evidence when a terminal failure carries it', () => {
    const wrapper = mountScreen({
      phase: 'done',
      runId: 'run-1',
      runRecord: { ...completedRun, status: 'failed', error_detail: 'failed after editing' },
      changeEvidence: {
        changedFiles: ['src/a.ts'],
        branchName: 'onboarding/find-bug/abc',
      },
    })
    expect(wrapper.find('[data-testid="first-run-wizard-failure"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="first-run-wizard-observed-change"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="first-run-wizard-change-branch"]').text()).toBe('onboarding/find-bug/abc')
  })

  it('treats every terminal failure status as a failed outcome with the run reason', () => {
    for (const status of ['check_failed', 'stalled', 'budget_exceeded', 'cost_ceiling_exceeded', 'router_no_match', 'compensation_failed']) {
      const wrapper = mountScreen({
        phase: 'done',
        runId: 'run-1',
        runRecord: { ...completedRun, status, error_detail: `reason: ${status}` },
      })
      expect(wrapper.find('[data-testid="first-run-wizard-failure"]').exists()).toBe(true)
      expect(wrapper.find('[data-testid="first-run-wizard-failure-reason"]').text()).toBe(`reason: ${status}`)
      expect(wrapper.find('[data-testid="first-run-wizard-result-summary"]').exists()).toBe(false)
      expect(wrapper.find('[data-testid="first-run-wizard-next-run-again"]').exists()).toBe(false)
    }
  })

  it('opens the evidence receipt from the view-evidence next step and focuses a local change', async () => {
    const wrapper = mountScreen({
      phase: 'done',
      runId: 'run-1',
      runRecord: completedRun,
      runChecks: checkItems,
    })
    await wrapper.find('[data-testid="first-run-wizard-evidence-toggle"]').trigger('click')
    expect(wrapper.find('[data-testid="first-run-wizard-receipt"]').exists()).toBe(false)
    await wrapper.find('[data-testid="first-run-wizard-next-view-evidence"]').trigger('click')
    expect(wrapper.find('[data-testid="first-run-wizard-evidence-toggle"]').attributes('aria-expanded')).toBe('true')
    expect(wrapper.find('[data-testid="first-run-wizard-receipt"]').exists()).toBe(true)

    const localChange = mountScreen({
      phase: 'done',
      runId: 'run-1',
      runRecord: { ...completedRun, run_classification: null },
      changeEvidence: { worktreePath: '/tmp/worktree' },
    })
    const inspect = localChange.find('[data-testid="first-run-wizard-next-inspect-change"]')
    expect(inspect.exists()).toBe(true)
    await inspect.trigger('click')
    expect(localChange.find('[data-testid="first-run-wizard-observed-change"]').exists()).toBe(true)
  })

  it('renders the awaiting-human state without a success headline or next steps', () => {
    const wrapper = mountScreen({
      phase: 'running',
      runId: 'run-1',
      runRecord: { ...completedRun, status: 'awaiting_human' },
    })
    expect(wrapper.find('[data-testid="first-run-wizard-awaiting-human"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="first-run-wizard-awaiting-human"]').text()).toContain('Run status: awaiting_human')
    expect(wrapper.find('[data-testid="first-run-wizard-result-summary"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="first-run-wizard-next-steps"]').exists()).toBe(false)
  })
})
