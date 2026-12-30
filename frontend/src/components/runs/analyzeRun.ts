import { shortId } from '@/utils/format'
import { isFailureStatus } from '@/constants/runStatuses'

/**
 * Run facts the Analyze action hands to the Assistant for a root-cause
 * analysis (FAR-1235). Built by RunDetailView from the run detail + IO
 * responses; `failingNode` is optional because it is only known when the
 * per-node telemetry (or a live WebSocket session) recorded it.
 */
export interface AnalyzeRunInfo {
  runId: string
  runNumber: number | null
  pipelineId: string
  pipelineName: string | null
  status: string
  errorCode: string | null
  errorDetail: string | null
  failingNode: string | null
}

/**
 * Terminal run outcomes that represent a FAILURE worth analysing: every
 * terminal status except `complete` (the run succeeded), `cancelled` (a user
 * stopped it deliberately — there is no failure to root-cause) and `rejected`
 * (FAR-1487: a reviewer's HITL rejection ended the run — a decision, not a
 * failure, so there is nothing to root-cause either).
 *
 * Re-exported from the shared FAILURE_STATUSES vocabulary in
 * constants/runStatuses.ts so the Analyze action and the runs-list status
 * categories cannot drift from TERMINAL_STATUSES.
 */
export { FAILURE_STATUSES as ANALYZABLE_FAILURE_STATUSES } from '@/constants/runStatuses'

export function isAnalyzableFailure(status: string): boolean {
  return isFailureStatus(status)
}

/** `#123` when the run carries a number, otherwise the short run id. */
export function runLabel(run: AnalyzeRunInfo): string {
  return run.runNumber != null ? `#${run.runNumber}` : shortId(run.runId)
}

/** Pipeline name when present, otherwise the short pipeline id. */
export function pipelineLabel(run: AnalyzeRunInfo): string {
  return run.pipelineName || shortId(run.pipelineId)
}

/** Error detail is persisted as unbounded text; cap what we quote to the model. */
export const MAX_ERROR_DETAIL_CHARS = 4000

/** Minimal shape of vue-i18n's `t` so the seed message stays unit-testable. */
export type TranslateFn = (key: string, named?: Record<string, string | number>) => string

/**
 * Build the opening user message of the analysis conversation: which run
 * failed (identity + pipeline + status), what the error was (code / detail /
 * failing node when available), and the root-cause-analysis request itself.
 *
 * All human-readable text comes from locale keys; only DATA (ids, names,
 * error text) is interpolated, never logic inside a translation value.
 */
export function buildAnalyzeSeedMessage(t: TranslateFn, run: AnalyzeRunInfo): string {
  const lines: string[] = [
    t('components.AnalyzeRunButton.seed_header', {
      run: runLabel(run),
      pipeline: pipelineLabel(run),
      status: run.status,
    }),
  ]
  if (run.errorCode) {
    lines.push(t('components.AnalyzeRunButton.seed_error_code', { code: run.errorCode }))
  }
  if (run.errorDetail) {
    lines.push(
      t('components.AnalyzeRunButton.seed_error_detail', {
        detail: run.errorDetail.slice(0, MAX_ERROR_DETAIL_CHARS),
      }),
    )
  }
  if (run.failingNode) {
    lines.push(t('components.AnalyzeRunButton.seed_failing_node', { node: run.failingNode }))
  }
  lines.push(t('components.AnalyzeRunButton.seed_request'))
  return lines.join('\n')
}
