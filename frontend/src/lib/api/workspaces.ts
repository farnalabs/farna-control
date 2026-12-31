import i18n from '../../i18n'
import { api, type components } from './client'

export type Workspace = components['schemas']['WorkspaceResponse']

const DEFAULT_WORKSPACE_NAME = 'default'
const WORKSPACE_PAGE_SIZE = 100

/**
 * Machine-readable reasons resolving the default workspace can fail, so
 * callers can discriminate without substring-matching the translated message.
 */
export type DefaultWorkspaceResolutionErrorCode =
  | 'workspaces_load_failed'
  | 'workspace_none_available'
  | 'workspace_ambiguous'
  | 'workspace_multiple_defaults'

/**
 * Raised when the default workspace cannot be resolved unambiguously.
 *
 * `code` is stable across locales; `message` is translated through vue-i18n so
 * callers that render it directly (CopyPipelineWizard's error state, the
 * pipeline create alert via formatApiError) never show a hardcoded English
 * literal.
 */
export class DefaultWorkspaceResolutionError extends Error {
  readonly code: DefaultWorkspaceResolutionErrorCode

  constructor(code: DefaultWorkspaceResolutionErrorCode) {
    super(i18n.global.t(`common.workspace_resolution.${code}`))
    this.name = 'DefaultWorkspaceResolutionError'
    this.code = code
  }
}

function isDefaultWorkspace(workspace: Workspace): boolean {
  return workspace.name.trim().toLowerCase() === DEFAULT_WORKSPACE_NAME
}

/**
 * Load every workspace the organisation has by following the API's `total`
 * across pages, rather than assuming the first 100 contain the default. A
 * failed page load returns `null` so the caller fails loudly.
 */
async function loadAllWorkspaces(): Promise<Workspace[] | null> {
  const items: Workspace[] = []
  for (let page = 1; ; page += 1) {
    const { data } = await api.GET('/api/v1/workspaces', {
      params: { query: { page, page_size: WORKSPACE_PAGE_SIZE } },
    })
    if (!data) return null
    items.push(...data.items)
    if (items.length >= data.total || data.items.length === 0) return items
  }
}

export function blockingPipelineCount(err: unknown, fallback: number | null): number {
  if (err && typeof err === 'object') {
    const direct = (err as { pipeline_count?: unknown }).pipeline_count
    if (typeof direct === 'number') return direct
    const detail = (err as { detail?: unknown }).detail
    if (typeof detail === 'string') {
      const match = detail.match(/(\d+)\s+pipeline/i)
      if (match) return Number(match[1])
    }
  }
  return fallback ?? 0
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
  const workspaces = await loadAllWorkspaces()
  if (!workspaces) {
    throw new DefaultWorkspaceResolutionError('workspaces_load_failed')
  }
  const defaults = workspaces.filter(isDefaultWorkspace)
  if (defaults.length === 1) return defaults[0].id
  if (defaults.length > 1) {
    throw new DefaultWorkspaceResolutionError('workspace_multiple_defaults')
  }
  if (workspaces.length === 0) {
    throw new DefaultWorkspaceResolutionError('workspace_none_available')
  }
  if (workspaces.length === 1) return workspaces[0].id
  throw new DefaultWorkspaceResolutionError('workspace_ambiguous')
}
