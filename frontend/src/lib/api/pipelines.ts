import { api } from './client'
import { resolveDefaultWorkspaceId } from './workspaces'

/**
 * Options for creating a blank pipeline.
 *
 * `folderId` is optional and omits `folder_id` from the wire body when not
 * supplied: the onboarding wizard creates an unfiled pipeline and previously
 * omitted the key, while the pipelines list files the new pipeline into the
 * folder the empty state is scoped to (passing a folder id or explicit null).
 *
 * `workspaceId` is optional: FAR-3678 makes `workspace_id` explicit on pipeline
 * creation, so when a caller supplies one (the future workspace switcher,
 * FAR-3680) it is sent verbatim; when omitted, the organisation's default
 * workspace is resolved through the workspaces API.
 *
 * `idempotencyKey` is optional and, when supplied, sent as the
 * `Idempotency-Key` header: a replay with the same key within the backend's
 * 24h TTL returns the original pipeline instead of creating a second one, so an
 * inline retry can safely reuse the key from the failed attempt.
 */
export interface CreateBlankPipelineOptions {
  description?: string | null
  folderId?: string | null
  workspaceId?: string
  idempotencyKey?: string
}

/**
 * Single source of truth for the blank-pipeline create request.
 *
 * Used by both the onboarding wizard and the pipelines list's "New Pipeline"
 * action. Keeps the default body shape (org visibility, concurrency, timeouts,
 * autonomy and stale-run timeout) in one place so the two entry points cannot
 * drift apart. `folder_id` is only included when the caller supplies
 * `folderId`, keeping both call sites' wire bodies unchanged. `workspace_id` is
 * always sent: an explicit `workspaceId` when supplied, otherwise the resolved
 * default workspace (and a resolution failure rejects before any POST). When
 * the caller supplies `idempotencyKey` it is sent as the `Idempotency-Key`
 * header; when omitted, no `params` object is sent at all.
 *
 * Returns the full openapi-fetch result (`data`, `error`, `response`) rather
 * than unwrapping it, so callers can branch on the parsed problem's `error.code`
 * (e.g. `pipeline_name_conflict` for a 409 name collision).
 */
export async function createBlankPipeline(
  name: string,
  options: CreateBlankPipelineOptions = {},
) {
  const workspaceId = options.workspaceId ?? (await resolveDefaultWorkspaceId())
  return api.POST('/api/v1/pipelines', {
    body: {
      name,
      description: options.description ?? null,
      visibility: 'org',
      workspace_id: workspaceId,
      ...(options.folderId !== undefined ? { folder_id: options.folderId } : {}),
      max_concurrent_runs: 10,
      queue_priority: 5,
      lock_wait_timeout_seconds: 30,
      node_timeout_seconds: 300,
      default_autonomy_level: 'manual_approval',
      max_duration_seconds: 3600,
      stale_run_timeout_minutes: 30,
      lost_run_policy: 'fail',
      lost_run_requeue_limit: 1,
    },
    ...(options.idempotencyKey !== undefined
      ? { params: { header: { 'Idempotency-Key': options.idempotencyKey } } }
      : {}),
  })
}
