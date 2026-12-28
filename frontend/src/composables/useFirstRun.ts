import { computed, ref } from 'vue'
import { api } from '@/lib/api/client'
import type { components } from '@/lib/api/client'
import { formatApiError } from '@/lib/api/formatError'
import { useProductAnalytics } from '@/composables/useProductAnalytics'
import { ANALYTICS_EVENTS } from '@/composables/productAnalyticsEvents'
import { isTerminalStatus } from '@/constants/runStatuses'

/**
 * First-run fast path (FAR-2842).
 *
 * A pre-selected first outcome for a brand-new organisation: run an agent on a
 * spec using the shipped "Simplest Workflow" bundle (one agent, no connector,
 * no schema, no trigger). The only precondition is a model backend, so the
 * first-run surface never asks for a connector or a schema before the user has
 * seen a real completed run.
 *
 * The path reuses the endpoints that already exist:
 *  - `GET /api/v1/model-backends` to check the single required credential,
 *  - `GET /api/v1/libraries` to resolve the Simplest Workflow primitive,
 *  - `POST /api/v1/libraries/{id}/onboarding-pipeline` (FAR-2838) to materialise
 *    the selected bundle into a REAL pipeline with a real graph,
 *  - `POST /api/v1/runs` to start the run,
 *  - `GET /api/v1/runs/{id}` to poll the real run record,
 *  - `GET /api/v1/runs/{id}/io` to read the real per-node result.
 *
 * No stub model backend and no fabricated run: the run the user sees is a real
 * run against their own model backend, so its usage and result are observed,
 * not self-reported.
 */

type LibraryPrimitive = components['schemas']['LibraryPrimitiveResponse']
type RunRecord = components['schemas']['RunResponse']
type Readiness = components['schemas']['LibraryReadinessResponse']
type RunIo = components['schemas']['RunIOResponse']
type RunAuditEntry = components['schemas']['RunLogEntryModel']
type RunCheckResult = components['schemas']['RunCheckResultResponse']

/** The shipped no-connector bundle the fast path pre-selects. */
export const SIMPLEST_WORKFLOW_SLUG = 'simplest-workflow'
export const SIMPLEST_WORKFLOW_NAME = 'Simplest Workflow'

export type ModelBackendCheck = 'idle' | 'loading' | 'present' | 'missing' | 'error'
export type FirstRunPhase =
  | 'idle'
  | 'creating'
  | 'running'
  | 'done'
  | 'handed_off'
  | 'error'

export interface FirstRunOptions {
  /** Delay between run-status polls while the run is in flight. */
  pollIntervalMs?: number
  /** Maximum number of status polls before the surface hands off to the run page. */
  maxPolls?: number
}

function newRunIdempotencyKey(): string {
  // crypto.randomUUID only exists in a secure context, so a self-hosted
  // plain-HTTP instance falls back to a v4 UUID built from CSPRNG bytes.
  // There is no predictable-PRNG fallback: without Web Crypto there is no
  // safe idempotency key, so fail closed rather than risk a colliding key.
  if (typeof crypto === 'undefined' || typeof crypto.getRandomValues !== 'function') {
    throw new TypeError('A secure random source is required to start a first run')
  }
  if (typeof crypto.randomUUID === 'function') {
    return crypto.randomUUID()
  }
  const bytes = crypto.getRandomValues(new Uint8Array(16))
  bytes[6] = (bytes[6] & 0x0f) | 0x40
  bytes[8] = (bytes[8] & 0x3f) | 0x80
  const hex = Array.from(bytes, (byte) => byte.toString(16).padStart(2, '0')).join('')
  const uuid = `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`
  return `onboarding-${uuid}`
}

export function useFirstRun(options: FirstRunOptions = {}) {
  const pollIntervalMs = options.pollIntervalMs ?? 2000
  const maxPolls = options.maxPolls ?? 150

  const { track } = useProductAnalytics()

  const modelBackendCheck = ref<ModelBackendCheck>('idle')
  const modelBackendError = ref<string | null>(null)

  const phase = ref<FirstRunPhase>('idle')
  const error = ref<string | null>(null)
  // Set when the shipped bundle could not be resolved; the view renders its own
  // translated copy for this case rather than a raw API string.
  const missingWorkflow = ref(false)

  const spec = ref('')

  const pipelineId = ref<string | null>(null)
  const pipelineName = ref<string | null>(null)
  const readiness = ref<Readiness | null>(null)

  const runId = ref<string | null>(null)
  const runRecord = ref<RunRecord | null>(null)
  const runResult = ref<RunIo | null>(null)
  // FAR-2885: the first-run surface ends on the same evidence as the public
  // walkthrough. The audit line is the run's own audit events (the attested
  // rows of GET /runs/{id}/logs); the check result is the run's check rows from
  // GET /runs/{id}/checks. Both are real reads: a failed read sets its error
  // flag so the surface can say so rather than fabricate a pass or a clean
  // audit line.
  const runAudit = ref<RunAuditEntry[] | null>(null)
  const runAuditError = ref(false)
  const runChecks = ref<RunCheckResult[] | null>(null)
  const runChecksError = ref(false)

  const starting = computed(
    () => phase.value === 'creating' || phase.value === 'running',
  )

  const readinessRunnable = computed(
    () => readiness.value === null || readiness.value.runnable,
  )

  let pollTimer: ReturnType<typeof setTimeout> | null = null
  let pollAttempts = 0
  let disposed = false
  let runIdempotencyKey: string | null = null
  let runIdempotencyPayload: string | null = null

  function clearPollTimer(): void {
    if (pollTimer !== null) {
      clearTimeout(pollTimer)
      pollTimer = null
    }
  }

  /** The unique model-backend precondition for the fast path. */
  async function checkModelBackend(): Promise<void> {
    modelBackendCheck.value = 'loading'
    modelBackendError.value = null
    try {
      const { data, error: err } = await api.GET('/api/v1/model-backends', {
        params: { query: { page_size: 1 } },
      })
      if (err) {
        modelBackendCheck.value = 'error'
        modelBackendError.value = formatApiError(err)
        return
      }
      const total = data?.total ?? data?.items?.length ?? 0
      modelBackendCheck.value = total > 0 ? 'present' : 'missing'
    } catch (e: unknown) {
      modelBackendCheck.value = 'error'
      modelBackendError.value = formatApiError(e)
    }
  }

  /**
   * Resolve the Simplest Workflow primitive by its stable ``slug`` identity.
   *
   * ``GET /api/v1/libraries`` filters its ``search`` term against a primitive's
   * ``name`` (and the in-code registry's description) only — never its slug — so
   * searching by name would make the slug match only ever run over name-matched
   * rows and a seed rename (FAR-2872) would yield a false ``missingWorkflow``.
   * The Native built-ins are re-merged in full on every page, so listing the
   * workflow primitives with no ``search`` term surfaces the bundle by slug
   * regardless of its display name. The name match is retained only as a
   * defensive fallback for an org-local copy that lacks the expected slug.
   */
  async function resolveSimplestWorkflow(): Promise<LibraryPrimitive | null> {
    const { data, error: err } = await api.GET('/api/v1/libraries', {
      params: { query: { primitive_type: 'workflow', page_size: 100 } },
    })
    if (err) {
      error.value = formatApiError(err)
      return null
    }
    const items = data?.items ?? []
    return (
      items.find((item) => item.slug === SIMPLEST_WORKFLOW_SLUG)
      ?? items.find((item) => item.name === SIMPLEST_WORKFLOW_NAME && item.primitive_type === 'workflow')
      ?? null
    )
  }

  async function loadRunResult(id: string): Promise<void> {
    const { data, error: err } = await api.GET('/api/v1/runs/{run_id}/io', {
      params: { path: { run_id: id } },
    })
    if (!err && data) {
      runResult.value = data
    }
    // A failed result read is non-fatal: the run record is still shown and the
    // run page carries the full IO, so the surface degrades rather than blanks.
  }

  /**
   * Read the run's real audit events.
   *
   * ``GET /runs/{id}/logs`` is the product's run-scoped audit projection: it
   * joins the run's ``audit_events`` (``provenance: "attested"``) with the
   * retained workspace tail and dispatch telemetry. Only the attested rows are
   * audit events, so those are what the audit line shows - no id is invented.
   * A failure is recorded, never masked as "no audit event".
   */
  async function loadRunAudit(id: string): Promise<void> {
    try {
      const { data, error: err } = await api.GET('/api/v1/runs/{run_id}/logs', {
        params: { path: { run_id: id } },
      })
      if (err || !data) {
        runAuditError.value = true
        return
      }
      runAudit.value = (data.entries ?? []).filter(
        (entry) => entry.provenance === 'attested',
      )
      runAuditError.value = false
    } catch {
      runAuditError.value = true
    }
  }

  /**
   * Read the run's real check results.
   *
   * ``GET /runs/{id}/checks`` returns the run's check rows. An empty list is a
   * genuine "no check attached"; a failed read is recorded so it is never shown
   * as a pass.
   */
  async function loadRunChecks(id: string): Promise<void> {
    try {
      const { data, error: err } = await api.GET('/api/v1/runs/{run_id}/checks', {
        params: { path: { run_id: id }, query: { page_size: 20 } },
      })
      if (err || !data) {
        runChecksError.value = true
        return
      }
      runChecks.value = data.items ?? []
      runChecksError.value = false
    } catch {
      runChecksError.value = true
    }
  }

  async function pollOnce(id: string): Promise<void> {
    if (disposed) return
    const { data, error: err } = await api.GET('/api/v1/runs/{run_id}', {
      params: { path: { run_id: id } },
    })
    if (disposed) return
    if (err || !data) {
      phase.value = 'error'
      error.value = formatApiError(err)
      return
    }
    runRecord.value = data
    if (isTerminalStatus(data.status)) {
      // Load the evidence set BEFORE flipping to ``done`` so the terminal card
      // never flashes an empty audit/check line while the reads are in flight.
      await loadRunResult(id)
      await loadRunAudit(id)
      await loadRunChecks(id)
      runIdempotencyKey = null
      runIdempotencyPayload = null
      phase.value = 'done'
      return
    }
    pollAttempts += 1
    if (pollAttempts >= maxPolls) {
      // Still non-terminal after the poll budget: stop polling but do NOT
      // declare the run done. ``handed_off`` keeps the live run record (and its
      // status) visible and lets the surface hand off to the run page instead
      // of rendering a success card for a run that is still in flight.
      phase.value = 'handed_off'
      return
    }
    clearPollTimer()
    pollTimer = setTimeout(() => {
      void pollOnce(id)
    }, pollIntervalMs)
  }

  /**
   * Materialise the Simplest Workflow into a real pipeline and run it once.
   * The returned promise resolves after the FIRST status poll, so callers can
   * show progress; later polls (while the run is in flight) are scheduled.
   */
  async function startFirstRun(specText: string, modelBackendId: string | null = null): Promise<void> {
    if (starting.value) return
    clearPollTimer()
    pollAttempts = 0
    error.value = null
    runRecord.value = null
    runResult.value = null
    runAudit.value = null
    runAuditError.value = false
    runChecks.value = null
    runChecksError.value = false
    runId.value = null
    readiness.value = null
    pipelineId.value = null
    pipelineName.value = null

    phase.value = 'creating'
    missingWorkflow.value = false
    try {
      const item = await resolveSimplestWorkflow()
      if (!item) {
        phase.value = 'error'
        missingWorkflow.value = true
        return
      }

      const { data: materialised, error: materialiseErr } = await api.POST(
        '/api/v1/libraries/{primitive_id}/onboarding-pipeline',
        {
          params: { path: { primitive_id: item.id } },
          body: {
            name: item.name,
            description: item.description ?? null,
            model_backend_id: modelBackendId,
          },
        },
      )
      if (materialiseErr || !materialised) {
        phase.value = 'error'
        error.value = formatApiError(materialiseErr)
        return
      }

      pipelineId.value = materialised.pipeline_id
      pipelineName.value = materialised.pipeline_name
      readiness.value = materialised.readiness
      track(ANALYTICS_EVENTS.PIPELINE_CREATED, { pipeline_id: materialised.pipeline_id })

      if (!materialised.readiness.runnable) {
        // The gate says the pipeline cannot run yet (it should never happen on
        // the no-connector fast path, but a missing backend can still surface).
        // Surface the unmet requirements as an error state instead of starting
        // a doomed run or dead-ending on an idle result screen.
        phase.value = 'error'
        return
      }

      phase.value = 'running'
      const payloadFingerprint = `${materialised.pipeline_id}:${specText.trim()}`
      if (runIdempotencyKey === null || runIdempotencyPayload !== payloadFingerprint) {
        runIdempotencyKey = newRunIdempotencyKey()
        runIdempotencyPayload = payloadFingerprint
      }
      const { data: run, error: runErr } = await api.POST('/api/v1/runs', {
        body: {
          pipeline_id: materialised.pipeline_id,
          input_payload: { spec: specText.trim() },
        },
        headers: { 'Idempotency-Key': runIdempotencyKey },
      })
      if (runErr || !run) {
        phase.value = 'error'
        error.value = formatApiError(runErr)
        return
      }
      runId.value = run.run_id
      track(ANALYTICS_EVENTS.PIPELINE_RUN_STARTED, { pipeline_id: materialised.pipeline_id })
      await pollOnce(run.run_id)
    } catch (e: unknown) {
      phase.value = 'error'
      error.value = formatApiError(e)
    }
  }

  function reset(): void {
    clearPollTimer()
    pollAttempts = 0
    phase.value = 'idle'
    error.value = null
    missingWorkflow.value = false
    runRecord.value = null
    runResult.value = null
    runAudit.value = null
    runAuditError.value = false
    runChecks.value = null
    runChecksError.value = false
    runId.value = null
    readiness.value = null
    pipelineId.value = null
    pipelineName.value = null
    runIdempotencyKey = null
    runIdempotencyPayload = null
  }

  function dispose(): void {
    disposed = true
    clearPollTimer()
  }

  return {
    modelBackendCheck,
    modelBackendError,
    phase,
    error,
    missingWorkflow,
    spec,
    pipelineId,
    pipelineName,
    readiness,
    readinessRunnable,
    runId,
    runRecord,
    runResult,
    runAudit,
    runAuditError,
    runChecks,
    runChecksError,
    starting,
    checkModelBackend,
    startFirstRun,
    loadRunAudit,
    loadRunChecks,
    reset,
    dispose,
  }
}
