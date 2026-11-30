import { computed } from 'vue'

/**
 * The run's per-node projection (node entries).
 *
 * Extracted from `views/RunDetailView.vue`, where the per-node mapping callback
 * was the most complex function in the frontend (McCabe 30, the top entry in
 * `frontend/complexity-budget.json`). The move is behaviour-preserving: the
 * derivation, its fallbacks and the order in which they are applied are
 * unchanged - only the reactivity SOURCE is now a caller-supplied snapshot
 * getter instead of two view-local refs, and the per-field resolution is split
 * into named pure helpers so the projection does not simply relocate the
 * complexity it was extracted to remove.
 *
 * The projection unions the node names seen in the run's `node_token_usage`,
 * the run IO's `outputs_json` and the run IO's `node_telemetry`, and resolves,
 * per node, the token counts, the cost, the cost provenance, the trace/span id,
 * the normalised input/output pair, and whether logs / a stall reason exist.
 */

export interface NodeTokenUsage {
  input_tokens?: number
  output_tokens?: number
  total_tokens?: number
  cost_usd?: number
  model_cost_display_usd?: number
  // FAR-1780: the declared model cost the agent itself reported is stamped
  // "reported" at build time and persisted through node_token_usage. The
  // union's provenance serializes as a PER-DATUM map over the folded union
  // keys ({"model_cost_usd": "reported", "reported_input_tokens":
  // "reported", ...}); runs before that change carry no field - the badge is
  // simply absent for them.
  provenance?: string | Record<string, string>
}

export interface NodeEntry {
  name: string
  status: string
  duration: string
  inputTokens: number | null
  outputTokens: number | null
  cost: number | null
  // FAR-1780 (QA round 2): true only when the node_token_usage entry's
  // per-datum provenance map stamps "reported" on a COST datum
  // (model_cost_usd / model_cost_raw_usd) - false/absent for pre-provenance
  // runs and token-only maps, which render no badge. The union surface
  // carries NO envelope-summary badge: the backend deliberately propagates
  // no summary stamp on the union (finalize.py's datum map excludes
  // summary/output_json - the union summary can be engine-substituted on
  // failure), so no truthful summary signal exists here.
  costProvenance: boolean
  traceId: string | null
  isNodeSpanId: boolean
  io: { input: unknown; output: unknown } | null
  telemetry: Record<string, unknown> | null
  hasLogs: boolean
  stallReason: string | null
}

/** The run fields the node-entry projection reads. */
interface NodeEntryRun {
  status?: string | null
  trace_id?: string | null
  node_token_usage?: unknown
}

/** The run-IO fields the node-entry projection reads. */
interface NodeEntryRunIo {
  outputs_json?: unknown
  node_telemetry?: unknown
  input_payload?: unknown
}

/** What the caller supplies on each evaluation (read reactively). */
export interface RunNodeEntrySources {
  run: NodeEntryRun | null | undefined
  io: NodeEntryRunIo | null | undefined
}

// FAR-1780 (QA round 2): the union's per-datum provenance map names the
// datums whose produced value SURVIVED the envelope folds - tokens land in
// the `reported_*` family, model cost under `model_cost_usd` /
// `model_cost_raw_usd` (`_UNION_PROVENANCE_DATUM_KEYS`, finalize.py).
// The union cost badge must attest the COST datums only - a token-only
// stamp is not a cost attestation, so this check keys strictly to the two
// cost datums, never an any-value some() over the whole map.
const UNION_COST_DATUM_KEYS: readonly string[] = ['model_cost_usd', 'model_cost_raw_usd']

function costDatumReported(provenance: unknown): boolean {
  if (typeof provenance !== 'object' || provenance === null || Array.isArray(provenance)) return false
  const map = provenance as Record<string, unknown>
  return UNION_COST_DATUM_KEYS.some(k => map[k] === 'reported')
}

/** A non-empty string, or null. */
function nonEmptyString(value: unknown): string | null {
  return typeof value === 'string' && value.length > 0 ? value : null
}

/** One telemetry field when it is a non-empty string, else null. */
function telemetryString(telemetry: Record<string, unknown> | null, field: string): string | null {
  return nonEmptyString(telemetry?.[field])
}

/** True when the node telemetry carries agent stdout or stderr. */
function nodeHasLogs(telemetry: Record<string, unknown> | null): boolean {
  return telemetryString(telemetry, 'agent_stdout') !== null
    || telemetryString(telemetry, 'agent_stderr') !== null
}

// FAR-198: prefer the node's REAL span id (stamped into node telemetry at
// execution time); fall back to the run trace id so the column never shows a
// duplicate run value when no per-node span is available.
function nodeTraceId(telemetry: Record<string, unknown> | null, runTraceId: string | null): string | null {
  return telemetryString(telemetry, 'otel_span_id')
    ?? telemetryString(telemetry, 'otel_trace_id')
    ?? runTraceId
    ?? null
}

function nodeCost(usage: NodeTokenUsage | undefined): number | null {
  return usage?.model_cost_display_usd ?? usage?.cost_usd ?? null
}

function resolveNodeIO(
  nodeOutput: Record<string, unknown> | undefined,
  inputPayload: unknown,
): { input: unknown; output: unknown } | null {
  if (nodeOutput == null) return null
  if (!Array.isArray(nodeOutput) && typeof nodeOutput === 'object') {
    if ('artifacts' in nodeOutput) {
      // Legacy mixed envelope - the meaningful output is under `output`.
      return {
        input: nodeOutput.input ?? inputPayload ?? null,
        output: nodeOutput.output ?? null,
      }
    }
    // P1+ pure return - honour an explicit `input` key, otherwise fall back to
    // the run-level input payload; the value itself is the output when there is
    // no `output` wrapper. An empty object carries no data - treat as absent.
    if (Object.keys(nodeOutput).length === 0) {
      return {
        input: inputPayload ?? null,
        output: null,
      }
    }
    return {
      input: nodeOutput.input ?? inputPayload ?? null,
      output: nodeOutput.output !== undefined ? nodeOutput.output : nodeOutput,
    }
  }
  // Pure scalar/array return - the value itself is the output.
  return {
    input: inputPayload ?? null,
    output: nodeOutput,
  }
}

/**
 * The run's node entries, re-derived whenever the caller's sources change.
 *
 * `sources` is evaluated inside the returned computed, so every ref the caller
 * reads there is tracked exactly as the view-local computed tracked it.
 */
export function useRunNodeEntries(sources: () => RunNodeEntrySources) {
  const nodeEntries = computed<NodeEntry[]>(() => {
    const { run, io } = sources()
    if (!run) return []

    const ntu: Record<string, NodeTokenUsage> = run.node_token_usage as Record<string, NodeTokenUsage> | null ?? {}
    const outputs: Record<string, unknown> = io?.outputs_json as Record<string, unknown> | null ?? {}
    const telemetry: Record<string, unknown> = io?.node_telemetry as Record<string, unknown> | null ?? {}

    const names = new Set([...Object.keys(ntu), ...Object.keys(outputs), ...Object.keys(telemetry)])
    if (names.size === 0) return []

    return Array.from(names).map(name => {
      const usage = ntu[name] as NodeTokenUsage | undefined
      const nodeOutput = outputs[name] as Record<string, unknown> | undefined
      const nodeTelemetry = (telemetry[name] as Record<string, unknown> | undefined) ?? null

      return {
        name,
        status: run.status ?? 'unknown',
        duration: '—',
        inputTokens: usage?.input_tokens ?? null,
        outputTokens: usage?.output_tokens ?? null,
        cost: nodeCost(usage),
        // FAR-1780 (QA round 2): keyed strictly to the union map's COST datums -
        // a token-only report never attests cost.
        costProvenance: costDatumReported(usage?.provenance),
        traceId: nodeTraceId(nodeTelemetry, run.trace_id ?? null),
        isNodeSpanId: telemetryString(nodeTelemetry, 'otel_span_id') !== null,
        io: resolveNodeIO(nodeOutput, io?.input_payload),
        telemetry: nodeTelemetry,
        hasLogs: nodeHasLogs(nodeTelemetry),
        stallReason: telemetryString(nodeTelemetry, 'stall_reason'),
      }
    })
  })

  return { nodeEntries }
}
