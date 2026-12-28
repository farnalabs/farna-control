import { describe, it, expect, vi, beforeEach } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { nextTick } from 'vue'
import ReferenceStackWizard from '../../components/onboarding/ReferenceStackWizard.vue'
import ErrorAlert from '../../components/shared/ErrorAlert.vue'

const apiMocks = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
}))

vi.mock('@/lib/api/client', () => ({
  api: {
    GET: (...args: unknown[]) => apiMocks.get(...args),
    POST: (...args: unknown[]) => apiMocks.post(...args),
  },
}))

const preflight = {
  stack_tuple: 'python-uv-pytest',
  stack_status: 'not_yet_supported',
  packaging_shape: 'Linux amd64, Docker Engine, Compose v2, one host, one runner',
  ready_to_run: true,
  steps: [
    {
      key: 'connections',
      label: 'Connections',
      state: 'ready',
      summary: 'Issue tracker and repository host connected.',
      remedy: null,
      provenance: [
        { field: 'connections.tracker', provenance_class: 'observed', value: 'linear', method: null, author: null, reason: null },
      ],
    },
    {
      key: 'model_routing',
      label: 'Model routing',
      state: 'needs_setup',
      summary: 'No active model backend is available.',
      remedy: 'Configure a model backend under Model backends.',
      provenance: [
        { field: 'model_routing.backend', provenance_class: 'unavailable', value: null, method: null, author: null, reason: 'not observed' },
      ],
    },
    {
      key: 'workspace_rules',
      label: 'Workspace rules',
      state: 'ready',
      summary: 'Workspace rules are present.',
      remedy: null,
      provenance: [
        { field: 'workspace_rules.source', provenance_class: 'reported', value: 'AGENTS.md', method: null, author: 'rules-projector', reason: null },
      ],
    },
    {
      key: 'execution_environment',
      label: 'Execution environment',
      state: 'needs_setup',
      summary: 'No execution environment profile is configured.',
      remedy: 'Create an environment profile.',
      provenance: [
        { field: 'execution_environment.profile', provenance_class: 'derived', value: 'absent', method: 'profile-presence-check', author: null, reason: null },
      ],
    },
    {
      key: 'components',
      label: 'Components',
      state: 'ready',
      summary: 'Required components are available.',
      remedy: null,
      provenance: [],
    },
  ],
}

const receipt = {
  outcome: 'created',
  ticket_ref: 'FAR-123',
  repository: 'acme/repo',
  stack_tuple: 'python-uv-pytest',
  snapshot_identity: {
    run_id: 'run-1',
    minted_at: '2026-12-28T10:00:00Z',
    snapshot_digest: 'sha256:abc123',
  },
  policy_decisions: [
    {
      decision_id: 'decision-1',
      action: 'tool.invoke',
      outcome: 'allow',
      reason: 'allowed by workspace policy',
      policy_bundle_id: 'bundle-1',
      policy_bundle_version: '3',
      policy_bundle_digest: 'sha256:bundle',
    },
  ],
  per_field_provenance: [
    { field: 'ticket_ref', provenance_class: 'observed', value: 'FAR-123', method: null, author: null, reason: null },
    { field: 'repository', provenance_class: 'observed', value: 'acme/repo', method: null, author: null, reason: null },
    { field: 'stack_tuple', provenance_class: 'derived', value: 'python-uv-pytest', method: 'manifest-lookup', author: null, reason: null },
    { field: 'snapshot_digest', provenance_class: 'derived', value: 'sha256:abc123', method: 'canonical-json', author: null, reason: null },
  ],
}

function ok(data: unknown) {
  return { data, error: undefined, response: { status: 200 } }
}

async function settle() {
  await flushPromises()
  await flushPromises()
}

beforeEach(() => {
  apiMocks.get.mockReset()
  apiMocks.post.mockReset()
  apiMocks.get.mockResolvedValue(ok(preflight))
})

describe('ReferenceStackWizard', () => {
  it('shows a pulsing loading skeleton while the preflight loads', async () => {
    const deferred: { resolve: ((value: unknown) => void) | null } = { resolve: null }
    apiMocks.get.mockImplementationOnce(() => new Promise((resolve) => { deferred.resolve = resolve }))
    const wrapper = mount(ReferenceStackWizard)
    await nextTick()

    const loading = wrapper.get('[data-testid="reference-stack-wizard-loading"]')
    expect(loading.findAll('.animate-pulse').length).toBeGreaterThan(0)
    expect(loading.text()).toContain('Checking the reference stack setup steps')

    deferred.resolve?.(ok(preflight))
    await settle()
    expect(wrapper.find('[data-testid="reference-stack-wizard-loading"]').exists()).toBe(false)
  })

  it('renders the five buyer-facing setup steps with their state and provenance', async () => {
    const wrapper = mount(ReferenceStackWizard)
    await settle()

    const stack = wrapper.get('[data-testid="reference-stack-wizard-stack"]').text()
    expect(stack).toContain('python-uv-pytest')
    expect(stack).toContain('not yet supported')
    expect(stack).toContain('Docker Engine')

    const items = wrapper.findAll('[data-testid="reference-stack-step"]')
    expect(items).toHaveLength(5)
    expect(items.map((item) => item.attributes('data-step-key'))).toEqual([
      'connections',
      'model_routing',
      'workspace_rules',
      'execution_environment',
      'components',
    ])
    expect(items.map((item) => item.get('[data-testid="reference-stack-step-label"]').text())).toEqual([
      'Connections',
      'Model routing',
      'Workspace rules',
      'Execution environment',
      'Components',
    ])
    expect(items[1].get('[data-testid="reference-stack-step-state"]').text()).toBe('Needs setup')
    expect(items[1].get('[data-testid="reference-stack-step-remedy"]').text()).toContain('Configure a model backend')
    expect(items[0].find('[data-testid="reference-stack-step-remedy"]').exists()).toBe(false)
    expect(items[0].findAll('[data-testid="run-field-provenance-row"]')).toHaveLength(1)
    expect(items[0].get('[data-testid="reference-stack-step-provenance-summary"]').text()).toBeTruthy()
    expect(wrapper.get('[data-testid="reference-stack-announcement"]').text()).toBe('The five setup steps are shown.')
  })

  it('shows the load failure with a retry that re-requests the steps', async () => {
    apiMocks.get.mockResolvedValueOnce({
      data: undefined,
      error: { status: 500, type: 'urn:problem:modulo:internal_error', title: 'Internal Error', detail: 'Preflight unavailable' },
      response: { status: 500 },
    })
    const wrapper = mount(ReferenceStackWizard)
    await settle()

    expect(wrapper.get('[data-testid="reference-stack-wizard-load-error"]').text()).toContain('Preflight unavailable')
    expect(wrapper.findComponent(ErrorAlert).exists()).toBe(true)

    await wrapper.get('[data-testid="reference-stack-wizard-retry"]').trigger('click')
    await settle()

    expect(apiMocks.get).toHaveBeenCalledTimes(2)
    expect(wrapper.find('[data-testid="reference-stack-wizard-load-error"]').exists()).toBe(false)
    expect(wrapper.findAll('[data-testid="reference-stack-step"]')).toHaveLength(5)
  })

  it('keeps the run disabled while a setup step needs setup', async () => {
    apiMocks.get.mockResolvedValue(ok({ ...preflight, ready_to_run: false }))
    const wrapper = mount(ReferenceStackWizard)
    await settle()

    expect(wrapper.get('[data-testid="reference-stack-run"]').attributes('disabled')).toBeDefined()
    expect(wrapper.get('[data-testid="reference-stack-run-blocked"]').text()).toContain('Finish the setup steps')
  })

  it('submits trimmed run inputs and renders the provenance-labelled receipt', async () => {
    apiMocks.post.mockResolvedValue(ok(receipt))
    const wrapper = mount(ReferenceStackWizard)
    await settle()

    await wrapper.get('[data-testid="reference-stack-ticket-ref"]').setValue('  FAR-123  ')
    await wrapper.get('[data-testid="reference-stack-repository"]').setValue('  acme/repo  ')
    await wrapper.get('[data-testid="reference-stack-run"]').trigger('click')
    await settle()

    expect(apiMocks.post).toHaveBeenCalledWith(
      '/api/v1/onboarding/reference-stack/run',
      expect.objectContaining({
        body: { ticket_ref: 'FAR-123', repository: 'acme/repo', base_branch: 'main' },
      }),
    )
    expect(wrapper.get('[data-testid="reference-stack-receipt-outcome"]').attributes('data-outcome')).toBe('created')
    expect(wrapper.get('[data-testid="reference-stack-receipt-snapshot-run-id"]').text()).toContain('run-1')
    expect(wrapper.get('[data-testid="reference-stack-receipt-snapshot-minted-at"]').text()).toContain('2026-12-28T10:00:00Z')
    expect(wrapper.get('[data-testid="reference-stack-receipt-snapshot-digest"]').text()).toContain('sha256:abc123')
    const decisions = wrapper.findAll('[data-testid="reference-stack-receipt-policy-decision"]')
    expect(decisions).toHaveLength(1)
    expect(decisions[0].text()).toContain('tool.invoke')
    expect(decisions[0].text()).toContain('allow')

    const provenanceRows = wrapper.get('[data-testid="reference-stack-receipt-provenance"]').findAll('[data-testid="run-field-provenance-row"]')
    expect(provenanceRows.map((row) => row.attributes('data-provenance-class'))).toEqual([
      'observed',
      'observed',
      'derived',
      'derived',
    ])
    expect(wrapper.get('[data-testid="reference-stack-announcement"]').text()).toBe('The governed run finished and the receipt is shown.')
  })

  it('renders a run refusal with a retry that resubmits the same request', async () => {
    apiMocks.post.mockResolvedValueOnce({
      data: undefined,
      error: { status: 409, type: 'urn:problem:modulo:conflict', title: 'Conflict', detail: 'Connect your repository host first.' },
      response: { status: 409 },
    })
    apiMocks.post.mockResolvedValueOnce(ok(receipt))
    const wrapper = mount(ReferenceStackWizard)
    await settle()

    await wrapper.get('[data-testid="reference-stack-ticket-ref"]').setValue('FAR-123')
    await wrapper.get('[data-testid="reference-stack-repository"]').setValue('acme/repo')
    await wrapper.get('[data-testid="reference-stack-base-branch"]').setValue('release')
    await wrapper.get('[data-testid="reference-stack-run"]').trigger('click')
    await settle()

    expect(wrapper.get('[data-testid="reference-stack-run-error"]').text()).toContain('Connect your repository host first.')
    expect(wrapper.findComponent(ErrorAlert).exists()).toBe(true)

    await wrapper.get('[data-testid="reference-stack-run-retry"]').trigger('click')
    await settle()

    expect(apiMocks.post).toHaveBeenCalledTimes(2)
    expect(apiMocks.post).toHaveBeenLastCalledWith(
      '/api/v1/onboarding/reference-stack/run',
      expect.objectContaining({
        body: { ticket_ref: 'FAR-123', repository: 'acme/repo', base_branch: 'release' },
      }),
    )
    expect(wrapper.find('[data-testid="reference-stack-run-error"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="reference-stack-receipt"]').exists()).toBe(true)
  })
})


describe('ReferenceStackWizard edge states', () => {
  it('renders unknown stack and step states and steps with no provenance', async () => {
    const weirdPreflight = {
      ...preflight,
      stack_status: 'experimental',
      steps: [
        {
          key: 'connections',
          label: 'Connections',
          state: 'mystery',
          summary: 'Unexpected state from the server.',
          remedy: null,
        },
        ...preflight.steps.slice(1),
      ],
    }
    apiMocks.get.mockResolvedValue(ok(weirdPreflight))
    const wrapper = mount(ReferenceStackWizard)
    await settle()

    expect(wrapper.get('[data-testid="reference-stack-wizard-stack"]').text()).toContain('experimental')
    const items = wrapper.findAll('[data-testid="reference-stack-step"]')
    expect(items[0].get('[data-testid="reference-stack-step-state"]').text()).toBe('mystery')
    expect(items[0].find('[data-testid="reference-stack-step-provenance"]').exists()).toBe(false)
  })

  it('renders a deduplicated receipt and a receipt with missing optional fields', async () => {
    const deduplicated = { ...receipt, outcome: 'deduplicated' }
    apiMocks.post.mockResolvedValueOnce(ok(deduplicated))
    const wrapper = mount(ReferenceStackWizard)
    await settle()

    await wrapper.get('[data-testid="reference-stack-ticket-ref"]').setValue('FAR-123')
    await wrapper.get('[data-testid="reference-stack-repository"]').setValue('acme/repo')
    await wrapper.get('[data-testid="reference-stack-base-branch"]').setValue('   ')
    await wrapper.get('[data-testid="reference-stack-run"]').trigger('click')
    await settle()

    expect(apiMocks.post).toHaveBeenCalledWith(
      '/api/v1/onboarding/reference-stack/run',
      expect.objectContaining({
        body: { ticket_ref: 'FAR-123', repository: 'acme/repo', base_branch: 'main' },
      }),
    )
    expect(wrapper.get('[data-testid="reference-stack-receipt-outcome"]').text()).toContain('Returned the existing governed run')
  })

  it('renders a sparse receipt with unknown outcome and missing optional fields', async () => {
    const sparse = {
      ...receipt,
      outcome: 'other',
      snapshot_identity: { run_id: null, minted_at: null, snapshot_digest: 'sha256:sparse' },
      policy_decisions: undefined,
      per_field_provenance: undefined,
    }
    apiMocks.post.mockResolvedValueOnce(ok(sparse))
    const wrapper = mount(ReferenceStackWizard)
    await settle()

    await wrapper.get('[data-testid="reference-stack-ticket-ref"]').setValue('FAR-124')
    await wrapper.get('[data-testid="reference-stack-repository"]').setValue('acme/other')
    await wrapper.get('[data-testid="reference-stack-run"]').trigger('click')
    await settle()

    const outcomeText = wrapper.get('[data-testid="reference-stack-receipt-outcome"]').text()
    expect(outcomeText).toContain('other')
    expect(wrapper.get('[data-testid="reference-stack-receipt-snapshot-run-id"]').text()).toContain('not recorded')
    expect(wrapper.get('[data-testid="reference-stack-receipt-snapshot-minted-at"]').text()).toContain('not recorded')
    expect(wrapper.findAll('[data-testid="reference-stack-receipt-policy-decision"]')).toHaveLength(0)
    expect(wrapper.find('[data-testid="reference-stack-receipt-provenance"]').exists()).toBe(true)
  })

  it('does not submit while required inputs are empty', async () => {
    const wrapper = mount(ReferenceStackWizard)
    await settle()

    await wrapper.get('[data-testid="reference-stack-run"]').trigger('click')
    await settle()

    expect(apiMocks.post).not.toHaveBeenCalled()
  })
})
