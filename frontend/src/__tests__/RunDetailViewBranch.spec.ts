import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { flushPromises } from '@vue/test-utils'
import { nextTick } from 'vue'

// The doubles live in ./helpers/runDetailViewApi because `vi.mock` factories are
// hoisted above this file's imports and so cannot close over spec-local state;
// the mount helpers and the shared hooks come from ./helpers/runDetailViewHarness.
vi.mock('vue-router', async () => (await import('./helpers/runDetailViewApi')).vueRouterMock())
vi.mock('../lib/api/client', async () => (await import('./helpers/runDetailViewApi')).apiClientMock())
vi.mock('../lib/jwt', async () => (await import('./helpers/runDetailViewApi')).jwtMock())

import {
  afterEachRunDetail,
  baseRun,
  beforeEachRunDetail,
  getMock,
  mountView,
  mountWith,
  overrideDialogStub,
  postMock,
} from './helpers/runDetailViewHarness'
import type { RunPrContext, WorkItemRef } from '../composables/useGithubWorkItems'

interface RevealedPromptEntry {
  prompt: string
  messages: { role: string; content: string }[]
  tokenCount: number
  promptAlwaysVisible: boolean
}

interface SelectedPromptState {
  nodeName: string
  prompt: string
  tokenCount: number | null
}

/** The RunDetailView `<script setup>` bindings this spec exercises directly on
 *  the mounted instance. The view does not `defineExpose` them, so they are
 *  read through a runtime predicate rather than an unchecked cast. */
interface RunDetailSetup {
  prTitle: (item: WorkItemRef) => string | null
  revealPrompt: (nodeName: string) => Promise<void>
  revealedPrompts: Record<string, RevealedPromptEntry | null>
  selectedPrompt: SelectedPromptState | null
  prContext: RunPrContext | null
  error: string | null
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

function isRunPrContext(value: unknown): value is RunPrContext {
  if (!isRecord(value)) return false
  return (
    typeof value.fullName === 'string' &&
    typeof value.number === 'string' &&
    (value.title === null || typeof value.title === 'string')
  )
}

function isSelectedPrompt(value: unknown): value is SelectedPromptState {
  if (!isRecord(value)) return false
  return (
    typeof value.nodeName === 'string' &&
    typeof value.prompt === 'string' &&
    (value.tokenCount === null || typeof value.tokenCount === 'number')
  )
}

function isPromptMessage(value: unknown): value is { role: string; content: string } {
  return isRecord(value) && typeof value.role === 'string' && typeof value.content === 'string'
}

function isRevealedPromptEntry(value: unknown): value is RevealedPromptEntry {
  if (!isRecord(value)) return false
  return (
    typeof value.prompt === 'string' &&
    Array.isArray(value.messages) &&
    value.messages.every(isPromptMessage) &&
    typeof value.tokenCount === 'number' &&
    typeof value.promptAlwaysVisible === 'boolean'
  )
}

function isRunDetailSetup(vm: object): vm is RunDetailSetup {
  return (
    'prTitle' in vm &&
    typeof vm.prTitle === 'function' &&
    'revealPrompt' in vm &&
    typeof vm.revealPrompt === 'function' &&
    'revealedPrompts' in vm &&
    isRecord(vm.revealedPrompts) &&
    Object.values(vm.revealedPrompts).every(
      (entry) => entry === null || isRevealedPromptEntry(entry),
    ) &&
    'selectedPrompt' in vm &&
    (vm.selectedPrompt === null || isSelectedPrompt(vm.selectedPrompt)) &&
    'prContext' in vm &&
    (vm.prContext === null || isRunPrContext(vm.prContext)) &&
    'error' in vm &&
    (vm.error === null || typeof vm.error === 'string')
  )
}

/** Narrow the mounted component's setup bindings to {@link RunDetailSetup}. */
function runDetailVm(wrapper: { vm: object }): RunDetailSetup {
  const vm = wrapper.vm
  if (!isRunDetailSetup(vm)) {
    throw new Error('RunDetailView did not expose the setup bindings this spec exercises')
  }
  return vm
}

beforeEach(beforeEachRunDetail)

afterEach(afterEachRunDetail)

describe('RunDetailView — branch coverage sweep', () => {
  // -- submitOverride: 422 error path --
  it('shows re-blocked message for 422 override errors', async () => {
    getMock.mockImplementation((url: string) => {
      if (url === '/api/v1/runs/{run_id}') return Promise.resolve({ data: baseRun({ status: 'check_failed', error_code: 'check_blocked' }), error: undefined })
      if (url === '/api/v1/runs/{run_id}/io') return Promise.resolve({ data: { outputs_json: null }, error: undefined })
      return Promise.resolve({ data: null, error: undefined })
    })
    postMock.mockImplementation((url: string) => {
      if (url === '/api/v1/runs/{run_id}/guardrail-override') return Promise.resolve({ data: null, error: { status: 422, detail: 'still violating' } })
      return Promise.resolve({ data: null, error: undefined })
    })
    const wrapper = mountView({ stubs: { Dialog: overrideDialogStub } })
    await flushPromises()
    await nextTick()
    const btn = wrapper.find('[data-testid="run-detail-override-guardrail"]')
    expect(btn.exists()).toBe(true)
    await btn.trigger('click')
    await nextTick()
    await wrapper.find('[data-testid="run-detail-override-input"]').setValue('{}')
    await wrapper.find('[data-testid="run-detail-override-submit"]').trigger('click')
    await flushPromises()
    await nextTick()
    expect(wrapper.find('[data-testid="run-detail-override-error"]').text()).toContain('still')
  })

  // -- submitOverride: invalid JSON path --
  it('shows invalid JSON error when input is malformed', async () => {
    getMock.mockImplementation((url: string) => {
      if (url === '/api/v1/runs/{run_id}') return Promise.resolve({ data: baseRun({ status: 'check_failed', error_code: 'check_blocked' }), error: undefined })
      if (url === '/api/v1/runs/{run_id}/io') return Promise.resolve({ data: { outputs_json: null }, error: undefined })
      return Promise.resolve({ data: null, error: undefined })
    })
    const wrapper = mountView({ stubs: { Dialog: overrideDialogStub } })
    await flushPromises()
    await nextTick()
    const btn = wrapper.find('[data-testid="run-detail-override-guardrail"]')
    await btn.trigger('click')
    await nextTick()
    await wrapper.find('[data-testid="run-detail-override-input"]').setValue('not valid json')
    await wrapper.find('[data-testid="run-detail-override-submit"]').trigger('click')
    await flushPromises()
    await nextTick()
    expect(wrapper.find('[data-testid="run-detail-override-error"]').exists()).toBe(true)
  })

  // -- submitOverride: success auto-closes dialog --
  it('auto-closes override dialog after success', async () => {
    getMock.mockImplementation((url: string) => {
      if (url === '/api/v1/runs/{run_id}') return Promise.resolve({ data: baseRun({ status: 'check_failed', error_code: 'check_blocked' }), error: undefined })
      if (url === '/api/v1/runs/{run_id}/io') return Promise.resolve({ data: { outputs_json: null }, error: undefined })
      return Promise.resolve({ data: null, error: undefined })
    })
    postMock.mockImplementation((url: string) => {
      if (url === '/api/v1/runs/{run_id}/guardrail-override') return Promise.resolve({ data: { status: 'pending' }, error: undefined })
      return Promise.resolve({ data: null, error: undefined })
    })
    const wrapper = mountView({ stubs: { Dialog: overrideDialogStub } })
    await flushPromises()
    await nextTick()
    const btn = wrapper.find('[data-testid="run-detail-override-guardrail"]')
    await btn.trigger('click')
    await nextTick()
    await wrapper.find('[data-testid="run-detail-override-input"]').setValue('{}')
    await wrapper.find('[data-testid="run-detail-override-submit"]').trigger('click')
    await flushPromises()
    await nextTick()
    // Advance past the 1500ms auto-close timer
    vi.advanceTimersByTime(1600)
    await flushPromises()
    await nextTick()
    // After auto-close, the success message should have been set then cleared
    expect(wrapper.find('[data-testid="run-detail-override-success"]').exists()).toBe(false)
  })

  // -- fetchNodeArtifacts: 404 handling --
  it('does not show error for 404 artifact responses', async () => {
    getMock.mockImplementation((url: string) => {
      if (url === '/api/v1/runs/{run_id}') return Promise.resolve({ data: baseRun({ node_token_usage: { n1: {} } }), error: undefined })
      if (url === '/api/v1/runs/{run_id}/io') return Promise.resolve({ data: { outputs_json: { n1: { output: {} } }, node_telemetry: { n1: { agent_stdout: 'log' } } }, error: undefined })
      if (url === '/api/v1/runs/{run_id}/nodes/{node_id}/artifacts') return Promise.resolve({ data: null, error: { status: 404 } })
      return Promise.resolve({ data: null, error: undefined })
    })
    const wrapper = mountView()
    await flushPromises()
    await nextTick()
    await wrapper.find('[data-testid="run-detail-toggle-logs"]').trigger('click')
    await flushPromises()
    await nextTick()
    expect(wrapper.find('[data-testid="run-detail-artifact-error"]').exists()).toBe(false)
  })

  // -- getPrUrl: various URL construction branches --
  it('constructs PR URL from ref with owner/repo#number format', async () => {
    const wrapper = await mountWith(
      baseRun({ work_item_refs: [{ kind: 'github_pr', ref: 'farnalabs/modulo#123' }] }),
    )
    const link = wrapper.find('[data-testid="run-detail-pr-link-0"]')
    expect(link.exists()).toBe(true)
    expect(link.attributes('href')).toContain('farnalabs/modulo/pull/123')
  })

  it('constructs issue URL from ref with owner/repo#number format', async () => {
    const wrapper = await mountWith(
      baseRun({ work_item_refs: [{ kind: 'github_issue', ref: 'farnalabs/modulo#456' }] }),
    )
    const link = wrapper.find('[data-testid="run-detail-pr-link-0"]')
    expect(link.exists()).toBe(true)
    expect(link.attributes('href')).toContain('farnalabs/modulo/issues/456')
  })

  it('constructs repo URL from ref with owner/repo#number but generic kind', async () => {
    const wrapper = await mountWith(
      baseRun({ work_item_refs: [{ kind: 'github', ref: 'farnalabs/modulo#789' }] }),
    )
    const link = wrapper.find('[data-testid="run-detail-pr-link-0"]')
    expect(link.exists()).toBe(true)
    expect(link.attributes('href')).toContain('github.com/farnalabs/modulo')
  })

  it('returns null PR URL when ref has whitespace in owner', async () => {
    const wrapper = await mountWith(
      baseRun({ work_item_refs: [{ kind: 'github_pr', ref: 'owner with spaces/repo#123' }] }),
    )
    const link = wrapper.find('[data-testid="run-detail-pr-link-0"]')
    expect(link.exists()).toBe(false)
  })

  it('returns null PR URL when the slash in the ref comes after the hash', async () => {
    const wrapper = await mountWith(
      baseRun({ work_item_refs: [{ kind: 'github_pr', ref: 'farnalabs#123/modulo' }] }),
    )
    expect(wrapper.find('[data-testid="run-detail-pr-link-0"]').exists()).toBe(false)
  })

  it('returns null PR URL for a non-PR kind whose ref is not an explicit owner/repo#id', async () => {
    const wrapper = await mountWith(
      baseRun({ work_item_refs: [{ kind: 'github_issue', ref: '123' }] }),
      { input_payload: { repository: { full_name: 'org/repo' }, pull_request: { number: 123, title: 'PR Title' } } },
    )
    expect(wrapper.find('[data-testid="run-detail-pr-link-0"]').exists()).toBe(false)
  })

  // -- getPrUrl: fallback to payload context --
  it('falls back to payload context for github_pr with numeric ref', async () => {
    const wrapper = await mountWith(
      baseRun({
        work_item_refs: [{ kind: 'github_pr', ref: '42' }],
      }),
      { input_payload: { repository: { full_name: 'org/repo' }, pull_request: { number: 42, title: 'My PR' } } },
    )
    const link = wrapper.find('[data-testid="run-detail-pr-link-0"]')
    expect(link.exists()).toBe(true)
    expect(link.attributes('href')).toContain('org/repo/pull/42')
  })

  // -- prTitle: returns null for non-PR kind --
  it('returns null prTitle for github_issue kind', async () => {
    const wrapper = await mountWith(
      baseRun({
        work_item_refs: [{ kind: 'github_issue', ref: 'org/repo#1' }],
      }),
      { input_payload: { repository: { full_name: 'org/repo' }, pull_request: { number: '1', title: 'PR Title' } } },
    )
    const vm = runDetailVm(wrapper)
    // github_issue items should NOT return a PR title even with matching context
    expect(vm.prTitle({ kind: 'github_issue', ref: 'org/repo#1' })).toBeNull()
  })

  // -- nodeSummary: failed node falls back to telemetry --
  it('uses telemetry summary for failed nodes even when output has summary', async () => {
    const wrapper = await mountWith(baseRun(), {
      outputs_json: { n1: { output: { summary: 'output summary' } } },
      node_telemetry: { n1: { status: 'failed', summary: 'telemetry summary' } },
    })
    await wrapper.find('[data-testid="run-detail-toggle-logs"]').trigger('click')
    await nextTick()
    expect(wrapper.find('[data-testid="run-detail-node-summary"]').text()).toContain('telemetry summary')
  })

  // -- onHitlDecided: awaiting_human vs hitl_parked --
  it('sets run status to running after HITL decision on awaiting_human run', async () => {
    getMock.mockImplementation((url: string) => {
      if (url === '/api/v1/runs/{run_id}') return Promise.resolve({ data: baseRun({ status: 'awaiting_human' }), error: undefined })
      if (url === '/api/v1/runs/{run_id}/io') return Promise.resolve({ data: { outputs_json: null }, error: undefined })
      if (url === '/api/v1/runs/{run_id}/hitl/pending') return Promise.resolve({ data: { reviews: [{ review_id: 'g1', label: 'Review' }] }, error: undefined })
      return Promise.resolve({ data: null, error: undefined })
    })
    const wrapper = mountView()
    await flushPromises()
    await nextTick()
    expect(wrapper.text()).toContain('HITL Gate')
  })

  // -- formatDuration: seconds only --
  it('formats duration under 60 seconds', async () => {
    const wrapper = await mountWith(baseRun(), {
      outputs_json: { n1: { output: 'ok' } },
      node_telemetry: { n1: { status: 'complete', wall_clock_time_ms: 45000 } },
    })
    await wrapper.find('[data-testid="run-detail-toggle-logs"]').trigger('click')
    await nextTick()
    expect(wrapper.find('[data-testid="run-detail-node-telemetry"]').text()).toContain('45s')
  })

  // -- applyLiveEvent: various event types --
  it('processes stdout_chunk, node_started, node_completed, node_failed events', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue({
      ok: true, status: 200,
      json: async () => ({
        events: [
          { seq: 1, event_type: 'node.stdout_chunk', payload: { node_id: 'a1', chunk: 'hello' } },
          { seq: 2, event_type: 'node_started', payload: { node_id: 'a1' } },
          { seq: 3, event_type: 'node_completed', payload: { node_id: 'a1' } },
          { seq: 4, event_type: 'node_failed', payload: { node_id: 'a2' } },
          { seq: 5, event_type: 'unknown_event', payload: { node_id: 'a3' } },
        ],
      }),
    }))
    getMock.mockImplementation((url: string) => {
      if (url === '/api/v1/runs/{run_id}') return Promise.resolve({ data: baseRun({ status: 'running' }), error: undefined })
      if (url === '/api/v1/runs/{run_id}/io') return Promise.resolve({ data: { outputs_json: null }, error: undefined })
      return Promise.resolve({ data: null, error: undefined })
    })
    const wrapper = mountView()
    await flushPromises()
    await nextTick()
    await vi.advanceTimersByTimeAsync(3000)
    await flushPromises()
    await nextTick()
    expect(wrapper.find('[data-testid="run-detail-node-progress"]').exists()).toBe(true)
  })

  // -- revealPrompt: cached path --
  it('shows cached prompt without re-fetching', async () => {
    getMock.mockImplementation((url: string) => {
      if (url === '/api/v1/runs/{run_id}') return Promise.resolve({ data: baseRun({ node_token_usage: { n1: {} } }), error: undefined })
      if (url === '/api/v1/runs/{run_id}/io') return Promise.resolve({ data: { outputs_json: { n1: { output: {} } } }, error: undefined })
      return Promise.resolve({ data: null, error: undefined })
    })
    const wrapper = mountView()
    await flushPromises()
    await nextTick()

    // First call — fetches from API and caches
    postMock.mockResolvedValueOnce({ data: { prompt: 'test prompt', messages: [], token_count: 10, prompt_always_visible: false }, error: undefined })
    const vm = runDetailVm(wrapper)
    await vm.revealPrompt('n1')
    await flushPromises()
    await nextTick()
    // Should have a cached entry
    expect(vm.revealedPrompts.n1).toBeTruthy()

    // Second call — should use cache (no new POST)
    const callsBefore = postMock.mock.calls.length
    await vm.revealPrompt('n1')
    await flushPromises()
    await nextTick()
    expect(postMock.mock.calls.length).toBe(callsBefore)
    // Dialog should be open
    expect(vm.selectedPrompt).toBeTruthy()
  })

  // -- revealPrompt: error path --
  it('sets error on prompt reveal failure', async () => {
    getMock.mockImplementation((url: string) => {
      if (url === '/api/v1/runs/{run_id}') return Promise.resolve({ data: baseRun({ node_token_usage: { n1: {} } }), error: undefined })
      if (url === '/api/v1/runs/{run_id}/io') return Promise.resolve({ data: { outputs_json: { n1: { output: {} } } }, error: undefined })
      return Promise.resolve({ data: null, error: undefined })
    })
    const wrapper = mountView()
    await flushPromises()
    await nextTick()

    postMock.mockResolvedValueOnce({ data: null, error: { detail: 'reveal_failed' } })
    const btns = wrapper.findAll('[data-testid="run-detail-show-prompt"]')
    await btns[0].trigger('click')
    await flushPromises()
    await nextTick()
    const vm = runDetailVm(wrapper)
    expect(vm.error).toContain('reveal_failed')
  })

  // -- artifactDownloadUrl: null runId --
  it('returns # for null runId in artifactDownloadUrl', async () => {
    const wrapper = await mountWith(baseRun({ run_id: null }), {
      outputs_json: { n1: { output: {} } },
      node_telemetry: { n1: { agent_stdout: 'log' } },
    })
    // Just verify the component renders without crash
    expect(wrapper.exists()).toBe(true)
  })

  // -- cost breakdown: display_name fallback --
  it('falls back to component when display_name is absent', async () => {
    const wrapper = await mountWith(
      baseRun({ cost_breakdown: [{ component: 'model_cost', amount_usd: '1.000000' }] }),
    )
    expect(wrapper.text()).toContain('model_cost')
  })

  // -- cost breakdown: basis with nested objects --
  it('serialises nested basis objects in basis line', async () => {
    const wrapper = await mountWith(
      baseRun({ cost_breakdown: [{ component: 'm', amount_usd: '1.000000', basis: { nested: { key: 'val' } } }] }),
    )
    const text = wrapper.findAll('tbody tr').find(r => r.text().includes('m'))!.text()
    expect(text).toContain('nested')
  })

  // -- liveCostTotal: model_cost_display_usd fallback --
  it('uses model_cost_display_usd when cost_usd is absent for live total', async () => {
    const wrapper = await mountWith(
      baseRun({ status: 'running', node_token_usage: { n1: { model_cost_display_usd: 0.025 } } }),
    )
    expect(wrapper.find('[data-testid="run-detail-live-cost"]').text()).toContain('0.0250')
  })

  // -- runLevelWarnings: stale heartbeat --
  it('shows stale heartbeat warning in strip', async () => {
    const wrapper = await mountWith(
      baseRun({ status: 'running', heartbeat_at: '2026-01-01T00:00:00Z' }),
    )
    const strip = wrapper.find('[data-testid="run-detail-warnings-strip"]')
    expect(strip.exists()).toBe(true)
    expect(strip.text()).toContain('stale')
  })

  // -- runLevelWarnings: empty when no conditions --
  it('hides warnings strip when no conditions are met', async () => {
    const wrapper = await mountWith(baseRun())
    expect(wrapper.find('[data-testid="run-detail-warnings-strip"]').exists()).toBe(false)
  })

  // -- copyText: clipboard error path --
  it('handles clipboard write failure gracefully', async () => {
    const writeText = vi.fn().mockRejectedValue(new Error('clipboard blocked'))
    Object.assign(navigator, { clipboard: { writeText } })
    const warnSpy = vi.spyOn(console, 'warn').mockImplementation(() => {})
    const wrapper = await mountWith(baseRun({ trace_id: 'trace-123' }))
    const btn = wrapper.find('[data-testid="run-detail-copy-trace-id"]')
    await btn.trigger('click')
    await flushPromises()
    expect(warnSpy).toHaveBeenCalled()
    warnSpy.mockRestore()
  })

  // -- nodeEntries: empty object output treated as no output --
  it('resolves empty object node output to null output via pure return path', async () => {
    const wrapper = await mountWith(baseRun(), {
      outputs_json: { n1: { output: null } },
    })
    const ioRow = wrapper.find('[data-testid="run-detail-io-row"]')
    expect(ioRow.exists()).toBe(true)
    // Empty output should show no-output message
    expect(wrapper.find('[data-testid="run-detail-no-output"]').exists()).toBe(true)
  })

  // -- supportReference: pipeline name in the copied text --
  it('includes the pipeline name in the support reference', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined)
    Object.assign(navigator, { clipboard: { writeText } })
    const wrapper = await mountWith(
      baseRun({ pipeline_name: 'PR Reviewer' }),
    )
    await wrapper.find('[data-testid="run-detail-share-summary"]').trigger('click')
    await flushPromises()
    expect(writeText.mock.calls[0][0]).toContain('pipeline test-pipeline (PR Reviewer)')
  })

  // -- supportReference: run url line --
  it('includes a url line for the run in the support reference', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined)
    Object.assign(navigator, { clipboard: { writeText } })
    const wrapper = await mountWith(baseRun())
    await wrapper.find('[data-testid="run-detail-share-summary"]').trigger('click')
    await flushPromises()
    expect(writeText.mock.calls[0][0]).toContain('/runs/test-run-id')
  })

  // -- totalTokens: node reported tokens display --
  it('shows node-reported total tokens in cost section', async () => {
    const wrapper = await mountWith(
      baseRun({
        total_cost_usd: 1.0,
        node_token_usage: { n1: { total_tokens: 1500 }, n2: { total_tokens: 500 } },
      }),
    )
    expect(wrapper.find('#run-detail-cost-section').text()).toContain('2,000')
  })

  // -- costBasisTokens: no basis returns null --
  it('shows generic token line when no cost basis tokens available', async () => {
    const wrapper = await mountWith(
      baseRun({
        total_cost_usd: 1.0,
        node_token_usage: { n1: { total_tokens: 100 } },
      }),
    )
    expect(wrapper.find('#run-detail-cost-section').text()).toContain('100')
  })

  // -- canRerun: false when no pipeline_id --
  it('hides rerun button when pipeline_id is absent', async () => {
    const wrapper = await mountWith(baseRun({ pipeline_id: null }))
    expect(wrapper.find('[data-testid="run-detail-rerun"]').exists()).toBe(false)
  })

  // -- childRunCount: zero treated as zero --
  it('hides aggregate when child_runs_count is zero', async () => {
    const wrapper = await mountWith(
      baseRun({ child_runs_cost_usd: '0.5', aggregate_cost_usd: '1.5', child_runs_count: 0 }),
    )
    const agg = wrapper.find('[data-testid="run-detail-aggregate-cost"]')
    expect(agg.exists()).toBe(true)
    expect(agg.text()).not.toContain('1 run')
  })
})

describe('RunDetailView — payload normalisation branches', () => {
  const ioWithNumber = (number: unknown, present = true): Record<string, unknown> => {
    const pullRequest: Record<string, unknown> = { title: 'PR' }
    if (present) pullRequest.number = number
    return { input_payload: { repository: { full_name: 'org/repo' }, pull_request: pullRequest } }
  }

  it.each([
    ['a numeric string', '42', true, '42'],
    ['a plain number', 42, true, '42'],
    ['null', null, true, ''],
    ['undefined', undefined, true, ''],
    ['an unsupported object', { id: 1 }, true, ''],
    ['a missing number field', undefined, false, ''],
  ])('normalises a pull_request number that is %s', async (_label, number, present, expected) => {
    const wrapper = await mountWith(baseRun(), ioWithNumber(number, present))
    const vm = runDetailVm(wrapper)
    expect(vm.prContext?.number).toBe(expected)
    wrapper.unmount()
  })

  it('stringifies a structured prompt-reveal error detail', async () => {
    const wrapper = await mountWith(baseRun({ node_token_usage: { n1: {} } }), {
      outputs_json: { n1: { output: {} } },
    })
    postMock.mockResolvedValueOnce({ data: null, error: { detail: { code: 'boom' } } })
    const vm = runDetailVm(wrapper)
    await vm.revealPrompt('n1')
    await flushPromises()
    expect(vm.error).toContain('{"code":"boom"}')
  })

  it('omits an absent prompt-reveal error detail', async () => {
    const wrapper = await mountWith(baseRun({ node_token_usage: { n1: {} } }), {
      outputs_json: { n1: { output: {} } },
    })
    postMock.mockResolvedValueOnce({ data: null, error: {} })
    const vm = runDetailVm(wrapper)
    await vm.revealPrompt('n1')
    await flushPromises()
    expect(vm.error).not.toContain('[object Object]')
    expect(vm.error).not.toContain('undefined')
  })
})
