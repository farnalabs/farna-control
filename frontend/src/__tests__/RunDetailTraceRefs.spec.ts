import { describe, it, expect, vi, beforeEach } from 'vitest'

vi.mock('vue-router', async () => (await import('./helpers/runDetailViewApi')).vueRouterMock())
vi.mock('../lib/api/client', async () => (await import('./helpers/runDetailViewApi')).apiClientMock())
vi.mock('../lib/jwt', async () => (await import('./helpers/runDetailViewApi')).jwtMock())

import { baseRun, mountWith, postMock } from './helpers/runDetailViewHarness'

function traceRef(overrides: Record<string, unknown> = {}) {
  return {
    provider: 'langfuse',
    node_id: 'agent-node',
    attempt: 1,
    host: 'https://cloud.langfuse.com',
    project_id: 'proj-1',
    run_tag: 'farna:run_id=test-run-id',
    node_tag: 'farna:node_id=agent-node',
    attempt_tag: 'farna:attempt=1',
    session_id: 'sess-1',
    link: 'https://cloud.langfuse.com/project/proj-1/sessions/sess-1',
    link_kind: 'session',
    status: 'session_seen',
    provenance: { trace: 'reported', session_id: 'observed', tags: 'derived' },
    confirmed_at: null,
    ...overrides,
  }
}

beforeEach(() => {
  vi.clearAllMocks()
  postMock.mockResolvedValue({ data: { run_id: 'test-run-id', status: 'pending' }, error: undefined })
})

describe('RunDetailView - agent trace refs wiring (FAR-3806)', () => {
  it('renders the trace block with the ref passed through the view and safe anchor attributes', async () => {
    const wrapper = await mountWith(
      baseRun({
        trace_refs: [traceRef()],
      }),
      { outputs_json: null },
    )

    const block = wrapper.find('[data-testid="run-detail-trace-ref"]')
    expect(block.exists()).toBe(true)
    expect(block.text()).toContain('Agent trace')
    expect(block.text()).toContain('farna:run_id=test-run-id')
    expect(block.text()).toContain('Attempt 1')

    const anchor = wrapper.get('[data-testid="run-detail-trace-ref-open"]')
    expect(anchor.attributes('href')).toBe(
      'https://cloud.langfuse.com/project/proj-1/sessions/sess-1',
    )
    expect(anchor.attributes('target')).toBe('_blank')
    expect(anchor.attributes('rel')).toContain('noopener')
    expect(anchor.attributes('rel')).toContain('noreferrer')
    expect(anchor.attributes('aria-label')).toBe(
      'Open in Langfuse on https://cloud.langfuse.com (opens in a new tab)',
    )
  })

  it('omits the trace block when the run has no trace references', async () => {
    const wrapper = await mountWith(baseRun({ trace_refs: null }), { outputs_json: null })

    expect(wrapper.find('[data-testid="run-detail-trace-ref"]').exists()).toBe(false)
  })
})
