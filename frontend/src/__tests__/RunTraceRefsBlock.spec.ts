import { describe, it, expect, vi } from 'vitest'
import { mount } from '@vue/test-utils'
import RunTraceRefsBlock from '../components/runs/RunTraceRefsBlock.vue'
import type { components } from '../lib/api/schema'

type TraceRef = components['schemas']['TraceRefResponse']

function traceRef(overrides: Partial<TraceRef> = {}): TraceRef {
  return {
    provider: 'langfuse',
    node_id: 'agent-node',
    attempt: 1,
    host: 'https://cloud.langfuse.com',
    project_id: 'proj-1',
    run_tag: 'farna:run_id=run-1',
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

function mountBlock(refs: TraceRef[] | null | undefined, runStatus = 'complete') {
  return mount(RunTraceRefsBlock, { props: { traceRefs: refs, runStatus } })
}

describe('RunTraceRefsBlock (FAR-3765)', () => {
  it('renders nothing at all when the run has no trace references', () => {
    const empty = mountBlock([])
    expect(empty.find('[data-testid="run-detail-trace-ref"]').exists()).toBe(false)
    expect(empty.text()).toBe('')

    const nullRefs = mountBlock(null)
    expect(nullRefs.find('[data-testid="run-detail-trace-ref"]').exists()).toBe(false)

    const absentRefs = mountBlock(undefined)
    expect(absentRefs.text()).toBe('')
  })

  it('renders the heading and the honest helper sentence in every shown state', () => {
    const wrapper = mountBlock([traceRef({ status: 'configured' })])
    expect(wrapper.get('[data-testid="run-detail-trace-ref"]').text()).toContain('Agent trace')
    expect(wrapper.text()).toContain(
      'Trace written by the agent harness to your Langfuse instance. Farna links to it; it does not read or store the trace.',
    )
  })

  it('shows the waiting message for a configured ref while the run is live', () => {
    const wrapper = mountBlock(
      [traceRef({ status: 'configured', session_id: null, link: null, link_kind: null })],
      'running',
    )
    const row = wrapper.get('[data-testid="run-detail-trace-ref-row"]')
    expect(row.text()).toContain('Waiting for the agent to write a trace.')
    expect(row.text()).not.toContain('No trace was recorded')
    expect(row.text()).toContain('farna:run_id=run-1')
    expect(row.find('[data-testid="run-detail-trace-ref-copy-tag"]').exists()).toBe(true)
    expect(row.find('[data-testid="run-detail-trace-ref-open"]').exists()).toBe(false)
  })

  it('shows the no-trace message for a configured ref once the run is terminal', () => {
    const wrapper = mountBlock(
      [traceRef({ status: 'configured', session_id: null, link: null, link_kind: null })],
      'failed',
    )
    const row = wrapper.get('[data-testid="run-detail-trace-ref-row"]')
    expect(row.text()).toContain('No trace was recorded by the agent for this run.')
    expect(row.text()).toContain('farna:run_id=run-1')
    expect(row.find('[data-testid="run-detail-trace-ref-open"]').exists()).toBe(false)
  })

  it('renders a session-seen ref with an honest caveat and a safe link', () => {
    const wrapper = mountBlock([traceRef({ status: 'session_seen' })], 'running')
    const row = wrapper.get('[data-testid="run-detail-trace-ref-row"]')
    expect(row.text()).toContain('Session id seen in the run; link not checked against Langfuse.')
    expect(row.text()).toContain('farna:run_id=run-1')

    const anchor = wrapper.get('[data-testid="run-detail-trace-ref-open"]')
    expect(anchor.attributes('href')).toBe('https://cloud.langfuse.com/project/proj-1/sessions/sess-1')
    expect(anchor.attributes('target')).toBe('_blank')
    expect(anchor.attributes('rel')).toContain('noopener')
    expect(anchor.attributes('rel')).toContain('noreferrer')
    expect(anchor.text()).toContain('cloud.langfuse.com')
    expect(anchor.attributes('aria-label')).toContain('cloud.langfuse.com')
    expect(anchor.attributes('aria-label')).toContain('new tab')
  })

  it('renders a confirmed ref with its confirmation time and safe link', () => {
    const wrapper = mountBlock(
      [traceRef({ status: 'confirmed', confirmed_at: '2026-12-30T16:04:10Z' })],
      'complete',
    )
    const row = wrapper.get('[data-testid="run-detail-trace-ref-row"]')
    expect(row.text()).toContain('Confirmed in Langfuse')
    const time = row.get('time')
    expect(time.attributes('datetime')).toBe('2026-12-30T16:04:10Z')
    expect(time.text().length).toBeGreaterThan(0)
    expect(wrapper.find('[data-testid="run-detail-trace-ref-open"]').exists()).toBe(true)
  })

  it('omits the confirmation time when a confirmed ref has no confirmed_at', () => {
    const wrapper = mountBlock([traceRef({ status: 'confirmed', confirmed_at: null })], 'complete')
    const row = wrapper.get('[data-testid="run-detail-trace-ref-row"]')
    expect(row.text()).toContain('Confirmed in Langfuse')
    expect(row.find('time').exists()).toBe(false)
  })

  it('omits an unparseable confirmation time instead of rendering a date placeholder', () => {
    const wrapper = mountBlock([traceRef({ status: 'confirmed', confirmed_at: 'not-a-date' })], 'complete')
    const row = wrapper.get('[data-testid="run-detail-trace-ref-row"]')
    expect(row.text()).toContain('Confirmed in Langfuse')
    expect(row.find('time').exists()).toBe(false)
    expect(row.text()).not.toContain('Invalid Date')
  })

  it.each(['absent', 'unverifiable', 'stale', 'pending'])(
    'keeps the exact tag and asks the user to search for a %s ref with no dead link',
    (status) => {
      const wrapper = mountBlock([traceRef({ status })], 'complete')
      const row = wrapper.get('[data-testid="run-detail-trace-ref-row"]')
      expect(row.text()).toContain('farna:run_id=run-1')
      expect(row.text()).toContain('Search by this tag in Langfuse.')
      expect(row.find('[data-testid="run-detail-trace-ref-copy-tag"]').exists()).toBe(true)
      expect(wrapper.find('[data-testid="run-detail-trace-ref-open"]').exists()).toBe(false)
    },
  )

  it('renders a tag-only state when the host is missing', () => {
    const wrapper = mountBlock([traceRef({ status: 'unverifiable', host: null, project_id: 'proj-1' })], 'complete')
    const row = wrapper.get('[data-testid="run-detail-trace-ref-row"]')
    expect(row.text()).toContain('farna:run_id=run-1')
    expect(row.text()).toContain('No Langfuse host or project is configured for this run')
    expect(wrapper.find('[data-testid="run-detail-trace-ref-open"]').exists()).toBe(false)
  })

  it('renders a tag-only state when the project id is missing', () => {
    const wrapper = mountBlock(
      [traceRef({ status: 'session_seen', host: 'https://cloud.langfuse.com', project_id: null })],
      'running',
    )
    const row = wrapper.get('[data-testid="run-detail-trace-ref-row"]')
    expect(row.text()).toContain('No Langfuse host or project is configured for this run')
    expect(wrapper.find('[data-testid="run-detail-trace-ref-open"]').exists()).toBe(false)
  })

  it('rejects an unsafe link scheme and renders no anchor', () => {
    const wrapper = mountBlock(
      [traceRef({ status: 'session_seen', link: 'javascript:alert(1)' })],
      'running',
    )
    expect(wrapper.find('[data-testid="run-detail-trace-ref-open"]').exists()).toBe(false)
    const row = wrapper.get('[data-testid="run-detail-trace-ref-row"]')
    expect(row.text()).toContain('farna:run_id=run-1')
    expect(row.text()).toContain('Search by this tag in Langfuse.')
  })

  it('rejects a non-http link and keeps the confirmed state without an anchor', () => {
    const wrapper = mountBlock(
      [traceRef({ status: 'confirmed', link: 'data:text/html,<h1>x</h1>', confirmed_at: '2026-12-30T16:04:10Z' })],
      'complete',
    )
    expect(wrapper.find('[data-testid="run-detail-trace-ref-open"]').exists()).toBe(false)
    expect(wrapper.get('[data-testid="run-detail-trace-ref-row"]').text()).toContain('Confirmed in Langfuse')
  })

  it('lists every ref as its own row with node id and attempt and never hides later attempts', () => {
    const wrapper = mountBlock([
      traceRef({ node_id: 'agent-node', attempt: 1, run_tag: 'farna:run_id=run-1' }),
      traceRef({ node_id: 'agent-node', attempt: 2, attempt_tag: 'farna:attempt=2' }),
      traceRef({ node_id: 'reviewer-node', attempt: 1, node_tag: 'farna:node_id=reviewer-node' }),
    ])
    const rows = wrapper.findAll('[data-testid="run-detail-trace-ref-row"]')
    expect(rows).toHaveLength(3)
    expect(rows[0].text()).toContain('agent-node')
    expect(rows[0].text()).toContain('Attempt 1')
    expect(rows[1].text()).toContain('Attempt 2')
    expect(rows[2].text()).toContain('reviewer-node')
  })

  it('copies the exact run_tag literal and confirms in a polite live region', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined)
    Object.assign(navigator, { clipboard: { writeText } })

    const wrapper = mountBlock([traceRef({ run_tag: 'farna:run_id=exact-tag' })])
    const status = wrapper.get('[data-testid="run-detail-trace-ref-copy-status"]')
    expect(status.attributes('aria-live')).toBe('polite')
    expect(status.text()).toBe('')

    await wrapper.get('[data-testid="run-detail-trace-ref-copy-tag"]').trigger('click')
    expect(writeText).toHaveBeenCalledWith('farna:run_id=exact-tag')
    expect(status.text()).toContain('farna:run_id=exact-tag')
    expect(status.classes()).toContain('text-success-text')
    expect(status.classes()).not.toContain('text-destructive-text')
  })

  it('reports a clipboard failure instead of silently doing nothing', async () => {
    const writeText = vi.fn().mockRejectedValue(new Error('denied'))
    Object.assign(navigator, { clipboard: { writeText } })

    const wrapper = mountBlock([traceRef()])
    await wrapper.get('[data-testid="run-detail-trace-ref-copy-tag"]').trigger('click')
    const status = wrapper.get('[data-testid="run-detail-trace-ref-copy-status"]')
    expect(status.text()).toContain('Could not copy the tag.')
    expect(status.classes()).toContain('text-destructive-text')
    expect(status.classes()).not.toContain('text-success-text')
  })

  it('styles an inline clipboard failure as an error', async () => {
    const writeText = vi.fn().mockRejectedValue(new Error('denied'))
    Object.assign(navigator, { clipboard: { writeText } })

    const wrapper = mount(RunTraceRefsBlock, {
      props: {
        traceRefs: [traceRef({ node_id: 'agent-node' })],
        runStatus: 'complete',
        nodeId: 'agent-node',
      },
    })

    await wrapper.get('[data-testid="run-detail-node-trace-ref-copy-tag"]').trigger('click')
    const status = wrapper.get('[data-testid="run-detail-node-trace-ref-copy-status"]')
    expect(status.text()).toContain('Could not copy the tag.')
    expect(status.classes()).toContain('text-destructive-text')
    expect(status.classes()).not.toContain('text-success-text')
  })

  it('renders only the matching node refs inline for the execution table', () => {
    const wrapper = mount(RunTraceRefsBlock, {
      props: {
        traceRefs: [
          traceRef({ node_id: 'agent-node', attempt: 1 }),
          traceRef({ node_id: 'agent-node', attempt: 2, attempt_tag: 'farna:attempt=2' }),
          traceRef({ node_id: 'reviewer-node', attempt: 1, node_tag: 'farna:node_id=reviewer-node' }),
        ],
        runStatus: 'complete',
        nodeId: 'agent-node',
      },
    })

    expect(wrapper.find('[data-testid="run-detail-trace-ref"]').exists()).toBe(false)
    const refs = wrapper.findAll('[data-testid="run-detail-node-trace-ref"]')
    expect(refs).toHaveLength(2)
    expect(refs[0].text()).toContain('Attempt 1')
    expect(refs[0].text()).toContain('farna:node_id=agent-node')
    expect(refs[1].text()).toContain('Attempt 2')
    expect(wrapper.text()).not.toContain('reviewer-node')
  })

  it('renders nothing inline when the node has no trace reference', () => {
    const wrapper = mount(RunTraceRefsBlock, {
      props: {
        traceRefs: [traceRef({ node_id: 'agent-node' })],
        runStatus: 'complete',
        nodeId: 'other-node',
      },
    })
    expect(wrapper.find('[data-testid="run-detail-node-trace-ref"]').exists()).toBe(false)
    expect(wrapper.text()).toBe('')
  })

  it('copies the node tag for an inline node ref and links only when safe', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined)
    Object.assign(navigator, { clipboard: { writeText } })

    const wrapper = mount(RunTraceRefsBlock, {
      props: {
        traceRefs: [traceRef({ node_id: 'agent-node' })],
        runStatus: 'complete',
        nodeId: 'agent-node',
      },
    })
    expect(wrapper.find('[data-testid="run-detail-trace-ref-open"]').exists()).toBe(true)
    await wrapper.get('[data-testid="run-detail-node-trace-ref-copy-tag"]').trigger('click')
    expect(writeText).toHaveBeenCalledWith('farna:node_id=agent-node')
    expect(wrapper.get('[data-testid="run-detail-node-trace-ref-copy-status"]').text()).toContain('farna:node_id=agent-node')
  })

  it('does not link an inline configured node ref', () => {
    const wrapper = mount(RunTraceRefsBlock, {
      props: {
        traceRefs: [traceRef({ node_id: 'agent-node', status: 'configured', link: null, link_kind: null })],
        runStatus: 'running',
        nodeId: 'agent-node',
      },
    })
    expect(wrapper.find('[data-testid="run-detail-node-trace-ref"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="run-detail-trace-ref-open"]').exists()).toBe(false)
  })

  it('renders the honest inline states for configured live and terminal node refs', () => {
    const live = mount(RunTraceRefsBlock, {
      props: {
        traceRefs: [traceRef({ status: 'configured', link: null, link_kind: null })],
        runStatus: 'running',
        nodeId: 'agent-node',
      },
    })
    expect(live.get('[data-testid="run-detail-node-trace-ref"]').text()).toContain('Waiting for the agent to write a trace.')

    const terminal = mount(RunTraceRefsBlock, {
      props: {
        traceRefs: [traceRef({ status: 'configured', link: null, link_kind: null })],
        runStatus: 'failed',
        nodeId: 'agent-node',
      },
    })
    expect(terminal.get('[data-testid="run-detail-node-trace-ref"]').text()).toContain('No trace was recorded by the agent for this run.')
  })

  it('renders the inline caveat and link for a session-seen node ref', () => {
    const wrapper = mount(RunTraceRefsBlock, {
      props: {
        traceRefs: [traceRef({ status: 'session_seen' })],
        runStatus: 'running',
        nodeId: 'agent-node',
      },
    })
    const row = wrapper.get('[data-testid="run-detail-node-trace-ref"]')
    expect(row.text()).toContain('Session id seen in the run; link not checked against Langfuse.')
    expect(row.find('[data-testid="run-detail-trace-ref-open"]').exists()).toBe(true)
    expect(row.text()).toContain('farna:node_id=agent-node')
  })

  it('renders the inline confirmation text and time for a confirmed node ref', () => {
    const wrapper = mount(RunTraceRefsBlock, {
      props: {
        traceRefs: [traceRef({ status: 'confirmed', confirmed_at: '2026-12-30T16:04:10Z' })],
        runStatus: 'complete',
        nodeId: 'agent-node',
      },
    })
    const row = wrapper.get('[data-testid="run-detail-node-trace-ref"]')
    expect(row.text()).toContain('Confirmed in Langfuse')
    expect(row.get('time').attributes('datetime')).toBe('2026-12-30T16:04:10Z')
  })

  it('renders the inline search instruction for an absent node ref with no dead link', () => {
    const wrapper = mount(RunTraceRefsBlock, {
      props: {
        traceRefs: [traceRef({ status: 'absent' })],
        runStatus: 'complete',
        nodeId: 'agent-node',
      },
    })
    const row = wrapper.get('[data-testid="run-detail-node-trace-ref"]')
    expect(row.text()).toContain('Search by this tag in Langfuse.')
    expect(row.find('[data-testid="run-detail-trace-ref-open"]').exists()).toBe(false)
  })

  it('renders the inline no-target sentence when the host or project is missing', () => {
    const wrapper = mount(RunTraceRefsBlock, {
      props: {
        traceRefs: [traceRef({ status: 'unverifiable', host: null, project_id: 'proj-1' })],
        runStatus: 'complete',
        nodeId: 'agent-node',
      },
    })
    const row = wrapper.get('[data-testid="run-detail-node-trace-ref"]')
    expect(row.text()).toContain('No Langfuse host or project is configured for this run')
    expect(row.find('[data-testid="run-detail-trace-ref-open"]').exists()).toBe(false)
  })

  it('gives each copy button an accessible name naming its node and attempt', () => {
    const wrapper = mountBlock([
      traceRef({ node_id: 'agent-node', attempt: 1, run_tag: 'farna:run_id=run-1' }),
      traceRef({ node_id: 'agent-node', attempt: 2, run_tag: 'farna:run_id=run-1' }),
    ])
    const labels = wrapper
      .findAll('[data-testid="run-detail-trace-ref-copy-tag"]')
      .map((button) => button.attributes('aria-label') ?? '')
    expect(labels[0]).toContain('agent-node')
    expect(labels[0]).toContain('attempt 1')
    expect(labels[1]).toContain('attempt 2')
    expect(labels[0]).not.toBe(labels[1])
  })
})
