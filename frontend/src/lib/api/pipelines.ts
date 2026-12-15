import { api } from './client'

/**
 * Options for creating a blank pipeline.
 *
 * `folderId` is optional and omits `folder_id` from the wire body when not
 * supplied: the onboarding wizard creates an unfiled pipeline and previously
 * omitted the key, while the pipelines list files the new pipeline into the
 * folder the empty state is scoped to (passing a folder id or explicit null).
 */
export interface CreateBlankPipelineOptions {
  description?: string | null
  folderId?: string | null
}

/**
 * Single source of truth for the blank-pipeline create request.
 *
 * Used by both the onboarding wizard and the pipelines list's "New Pipeline"
 * action. Keeps the default body shape (org visibility, concurrency, timeouts,
 * autonomy and stale-run timeout) in one place so the two entry points cannot
 * drift apart. `folder_id` is only included when the caller supplies
 * `folderId`, keeping both call sites' wire bodies unchanged.
 *
 * Returns the full openapi-fetch result (`data`, `error`, `response`) rather
 * than unwrapping it, so callers can branch on the parsed problem's `error.code`
 * (e.g. `pipeline_name_conflict` for a 409 name collision).
 */
export function createBlankPipeline(
  name: string,
  options: CreateBlankPipelineOptions = {},
) {
  return api.POST('/api/v1/pipelines', {
    body: {
      name,
      description: options.description ?? null,
      visibility: 'org',
      ...(options.folderId !== undefined ? { folder_id: options.folderId } : {}),
      max_concurrent_runs: 10,
      lock_wait_timeout_seconds: 30,
      node_timeout_seconds: 300,
      default_autonomy_level: 'manual_approval',
      max_duration_seconds: 3600,
      stale_run_timeout_minutes: 30,
    },
  })
}
