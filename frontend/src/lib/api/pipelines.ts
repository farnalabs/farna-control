import { api } from './client'

/**
 * Options for creating a blank pipeline.
 *
 * `folderId` is optional: the onboarding wizard creates an unfiled pipeline
 * (sends `folder_id: null`), while the pipelines list files the new pipeline
 * into the folder the empty state is scoped to.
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
 * drift apart.
 *
 * Returns the full openapi-fetch result (`data`, `error`, `response`) rather
 * than unwrapping it, so callers can still inspect `response` for status-based
 * handling such as 409 name-conflict detection.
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
      folder_id: options.folderId ?? null,
      max_concurrent_runs: 10,
      lock_wait_timeout_seconds: 30,
      node_timeout_seconds: 300,
      default_autonomy_level: 'manual_approval',
      max_duration_seconds: 3600,
      stale_run_timeout_minutes: 30,
    },
  })
}
