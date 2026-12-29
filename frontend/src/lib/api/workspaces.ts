import { api, type components } from './client'

export type Workspace = components['schemas']['WorkspaceResponse']

const DEFAULT_WORKSPACE_NAME = 'default'

function isDefaultWorkspace(workspace: Workspace): boolean {
  return workspace.name.trim().toLowerCase() === DEFAULT_WORKSPACE_NAME
}

/**
 * Resolve the workspace a new or copied pipeline belongs to.
 *
 * Pipeline create and clone require an explicit `workspace_id`, but the
 * workspace switcher does not exist yet. Until it does, resolve the
 * organisation's `Default` workspace (case-insensitive), or the only workspace
 * when there is exactly one, through the generated workspaces API.
 *
 * Fails loudly rather than guessing when no workspace is available or the
 * choice is ambiguous, so a create/copy never silently targets the wrong
 * workspace (or posts a request the backend will reject with
 * `workspace_required`).
 */
export async function resolveDefaultWorkspaceId(): Promise<string> {
  const { data } = await api.GET('/api/v1/workspaces', {
    params: { query: { page_size: 100 } },
  })
  if (!data) {
    throw new Error('Could not load workspaces to resolve the default workspace')
  }
  const defaults = data.items.filter(isDefaultWorkspace)
  if (defaults.length === 1) return defaults[0].id
  if (defaults.length > 1) {
    throw new Error('Multiple workspaces are named Default; cannot choose one')
  }
  if (data.items.length === 0) {
    throw new Error('No workspace is available')
  }
  if (data.items.length === 1) return data.items[0].id
  throw new Error('Multiple workspaces exist and none is named Default; cannot choose one')
}
