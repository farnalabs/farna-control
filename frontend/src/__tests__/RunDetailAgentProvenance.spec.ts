import { describe, it, expect, vi, beforeEach } from 'vitest'
import { flushPromises } from '@vue/test-utils'
import { nextTick } from 'vue'

vi.mock('vue-router', async () => (await import('./helpers/runDetailViewApi')).vueRouterMock())
vi.mock('../lib/api/client', async () => (await import('./helpers/runDetailViewApi')).apiClientMock())
vi.mock('../lib/jwt', async () => (await import('./helpers/runDetailViewApi')).jwtMock())

import { baseRun, getMock, mountView, mountWith, postMock } from './helpers/runDetailViewHarness'

const NODE_ID = '11111111-1111-4111-8111-111111111111'
const AGENT_ID = '22222222-2222-4222-8222-222222222222'
const VERSION_ID = '33333333-3333-4333-8333-333333333333'

function agentProvenance() {
  return {
    schema_version: 1,
    pins: [
      {
        node_id: NODE_ID,
        agent_id: AGENT_ID,
        agent_name: 'PR Reviewer',
        agent_version_id: VERSION_ID,
        agent_version_no: 3,
        kind: 'harness',
        harness: 'opencodev1',
        model_class: 'builder',
        model_id: 'router/builder',
        bootstrap_version_requirement: 'farna-bootstrapper>=0.5.1',
        bootstrap_target: 'opencodev1',
        resolved_digest: 'a'.repeat(64),
        bundle_digest: 'b'.repeat(64),
        capabilities: ['harness:opencodev1'],
        snippets: [],
        files: [],
        mcp_servers: [],
        environment_profile_id: '55555555-5555-4555-8555-555555555555',
        environment_profile_scope_source: 'node',
        environment_profile_runtime_digest: 'c'.repeat(64),
        provenance_class: 'derived',
      },
    ],
    observed: {
      provenance_class: 'observed',
      run_status: 'failed',
      error_code: 'bootstrap.digest_mismatch',
      bootstrap_outcome: 'failed',
      bootstrap_failure: { code: 'bootstrap.digest_mismatch', stage: 'bootstrap' },
      exit_codes: [{ node_id: NODE_ID, exit_code: 78 }],
    },
    reported: {
      provenance_class: 'reported',
      author: 'agent',
      outputs: [{ node_id: NODE_ID, status: 'complete', summary: 'Opened PR', pr_url: 'https://github.com/farnalabs/farna-control/pull/1' }],
    },
  }
}

beforeEach(() => {
  vi.clearAllMocks()
  postMock.mockResolvedValue({ data: { run_id: 'test-run-id', status: 'pending' }, error: undefined })
})

describe('RunDetailView - agent provenance (FAR-3530)', () => {
  it('renders the dispatched with provenance card from run detail', async () => {
    const wrapper = await mountWith(baseRun({ agent_provenance: agentProvenance() }), {
      outputs_json: null,
      node_labels: { [NODE_ID]: 'Review node' },
    })

    expect(wrapper.find('[data-testid="run-detail-agent-provenance"]').exists()).toBe(true)
    const card = wrapper.get('[data-testid="run-detail-agent-provenance"]')
    expect(card.text()).toContain('Dispatched with')
    expect(card.text()).toContain('PR Reviewer')
    expect(card.text()).toContain('v3')
    expect(card.text()).toContain('Review node')
    expect(card.get('[data-testid="run-agent-provenance-observed"]').attributes('data-provenance-class')).toBe('observed')
    expect(card.get('[data-testid="run-agent-provenance-reported"]').attributes('data-provenance-class')).toBe('reported')
    expect(card.get('[data-testid="run-agent-provenance-bootstrap-code"]').text()).toBe('bootstrap.digest_mismatch')
  })

  it('omits the provenance card when the run carries no agent provenance', async () => {
    const wrapper = await mountWith(baseRun({ agent_provenance: null }), { outputs_json: null })

    expect(wrapper.find('[data-testid="run-detail-agent-provenance"]').exists()).toBe(false)
  })

  it('hides the provenance card while loading and renders it once the run resolves', async () => {
    let resolveRun: (value: unknown) => void = () => {}
    const pendingRun = new Promise((resolve) => {
      resolveRun = resolve
    })
    getMock.mockImplementation((url: string) => {
      if (url === '/api/v1/runs/{run_id}') return pendingRun
      if (url === '/api/v1/runs/{run_id}/io') return Promise.resolve({ data: { outputs_json: null }, error: undefined })
      return Promise.resolve({ data: null, error: undefined })
    })

    const wrapper = mountView()
    await nextTick()

    expect(wrapper.find('[data-testid="run-detail-agent-provenance"]').exists()).toBe(false)
    resolveRun({ data: baseRun({ agent_provenance: agentProvenance() }), error: undefined })
    await flushPromises()
    await nextTick()

    expect(wrapper.find('[data-testid="run-detail-agent-provenance"]').exists()).toBe(true)
    wrapper.unmount()
  })

  it('shows the run detail error state without a provenance card', async () => {
    getMock.mockImplementation((url: string) => {
      if (url === '/api/v1/runs/{run_id}') throw new Error('run backend down')
      if (url === '/api/v1/runs/{run_id}/io') return Promise.resolve({ data: { outputs_json: null }, error: undefined })
      return Promise.resolve({ data: null, error: undefined })
    })

    const wrapper = mountView()
    await flushPromises()
    await nextTick()

    expect(wrapper.text()).toContain('run backend down')
    expect(wrapper.find('[data-testid="run-detail-agent-provenance"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="error-alert-retry"]').exists()).toBe(true)
    wrapper.unmount()
  })
})
