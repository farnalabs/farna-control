import { api } from './client'
import { throwOnError } from './formatError'

/** Name of the org-visible workspace every organisation is seeded with. */
export const DEFAULT_WORKSPACE_NAME = 'Default'

const WORKSPACE_LOOKUP_PAGE_SIZE = 100

/**
 * Resolve the id of the organisation's `Default` workspace.
 *
 * Pipeline creation (POST /api/v1/pipelines) requires an explicit
 * `workspace_id` per ADR 077 §10. The web UI has no workspace picker
 * in this phase, so the blank-pipeline flow files new pipelines into the
 * org-visible Default workspace that migration 0412 and boot seeding create
 * for every organisation. Throws when the lookup fails or no Default
 * workspace is returned, so the caller surfaces an error instead of POSTing a
 * request the API would reject with 422 workspace_required.
 */
export async function resolveDefaultWorkspaceId(): Promise<string> {
  const result = await api.GET('/api/v1/workspaces', {
    params: { query: { page_size: WORKSPACE_LOOKUP_PAGE_SIZE } },
  })
  const data = throwOnError(result)
  const workspace = data.items.find(item => item.name === DEFAULT_WORKSPACE_NAME)
  if (!workspace) {
    throw new Error('Default workspace was not found')
  }
  return workspace.id
}
