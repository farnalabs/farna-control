import { describe, it, expect } from 'vitest'
import { ref } from 'vue'
import { useRunNodeEntries } from '../../composables/useRunNodeEntries'
import type { RunNodeEntrySources } from '../../composables/useRunNodeEntries'

function entriesFor(sources: RunNodeEntrySources) {
  const { nodeEntries } = useRunNodeEntries(() => sources)
  return nodeEntries.value
}

describe('useRunNodeEntries', () => {
  it('returns no entries when the run is absent', () => {
    expect(entriesFor({ run: null, io: null })).toEqual([])
  })

  it('returns no entries when every source is empty', () => {
    expect(entriesFor({ run: {}, io: null })).toEqual([])
  })

  it('unions node names from token usage outputs and telemetry', () => {
    const entries = entriesFor({
      run: { status: 'succeeded', node_token_usage: { token_node: { input_tokens: 3 } } },
      io: {
        outputs_json: { output_node: { output: 1 } },
        node_telemetry: { telemetry_node: { agent_stdout: 'hi' } },
      },
    })
    expect(entries.map(entry => entry.name).sort()).toEqual([
      'output_node',
      'telemetry_node',
      'token_node',
    ])
  })

  it('resolves token counts cost and the cost-provenance badge', () => {
    const [entry] = entriesFor({
      run: {
        status: 'succeeded',
        node_token_usage: {
          node: {
            input_tokens: 10,
            output_tokens: 4,
            cost_usd: 0.02,
            model_cost_display_usd: 0.03,
            provenance: { model_cost_usd: 'reported', reported_input_tokens: 'reported' },
          },
        },
      },
      io: null,
    })
    expect(entry.inputTokens).toBe(10)
    expect(entry.outputTokens).toBe(4)
    expect(entry.cost).toBe(0.03)
    expect(entry.costProvenance).toBe(true)
  })

  it('does not flag cost provenance for a token-only provenance map', () => {
    const [entry] = entriesFor({
      run: { node_token_usage: { node: { provenance: { reported_input_tokens: 'reported' } } } },
      io: null,
    })
    expect(entry.costProvenance).toBe(false)
  })

  it('defaults the row status to unknown and keeps the em-dash duration', () => {
    const [entry] = entriesFor({ run: { node_token_usage: { node: {} } }, io: null })
    expect(entry.status).toBe('unknown')
    expect(entry.duration).toBe('—')
  })

  it('resolves a legacy artifacts envelope to its wrapped input and output', () => {
    const [entry] = entriesFor({
      run: {},
      io: { outputs_json: { node: { artifacts: [], input: 'in', output: 'out' } } },
    })
    expect(entry.io).toEqual({ input: 'in', output: 'out' })
  })

  it('honours an explicit output key on a pure object return', () => {
    const [entry] = entriesFor({
      run: {},
      io: { input_payload: 'payload', outputs_json: { node: { output: 'result' } } },
    })
    expect(entry.io).toEqual({ input: 'payload', output: 'result' })
  })

  it('treats an empty output object as absent output with the run input', () => {
    const [entry] = entriesFor({
      run: {},
      io: { input_payload: 'payload', outputs_json: { node: {} } },
    })
    expect(entry.io).toEqual({ input: 'payload', output: null })
  })

  it('treats a scalar return as the output', () => {
    const [entry] = entriesFor({ run: {}, io: { outputs_json: { node: 'scalar' } } })
    expect(entry.io).toEqual({ input: null, output: 'scalar' })
  })

  it('prefers the node span id then the node trace id then the run trace id', () => {
    const withSpan = entriesFor({
      run: { trace_id: 'run-trace' },
      io: { node_telemetry: { node: { otel_span_id: 'span', otel_trace_id: 'node-trace' } } },
    })[0]
    expect(withSpan.traceId).toBe('span')
    expect(withSpan.isNodeSpanId).toBe(true)

    const withNodeTrace = entriesFor({
      run: { trace_id: 'run-trace' },
      io: { node_telemetry: { node: { otel_trace_id: 'node-trace' } } },
    })[0]
    expect(withNodeTrace.traceId).toBe('node-trace')
    expect(withNodeTrace.isNodeSpanId).toBe(false)

    const withRunTrace = entriesFor({
      run: { trace_id: 'run-trace', node_token_usage: { node: {} } },
      io: null,
    })[0]
    expect(withRunTrace.traceId).toBe('run-trace')
    expect(withRunTrace.isNodeSpanId).toBe(false)
  })

  it('reads logs presence and stall reason from telemetry', () => {
    const [entry] = entriesFor({
      run: {},
      io: { node_telemetry: { node: { agent_stderr: 'boom', stall_reason: 'capacity' } } },
    })
    expect(entry.hasLogs).toBe(true)
    expect(entry.stallReason).toBe('capacity')
  })

  it('re-derives when the supplied reactive sources change', () => {
    const run = ref<RunNodeEntrySources['run']>(null)
    const io = ref<RunNodeEntrySources['io']>(null)
    const { nodeEntries } = useRunNodeEntries(() => ({ run: run.value, io: io.value }))

    expect(nodeEntries.value).toEqual([])

    run.value = { status: 'running', node_token_usage: { a: {} } }
    expect(nodeEntries.value.map(entry => entry.name)).toEqual(['a'])
  })
})
