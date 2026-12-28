/**
 * Shared contract for selecting an allowlisted host workspace folder.
 *
 * Used by the environment-profile form today and intended for
 * the onboarding source step (local filesystem source) so both surfaces read
 * the same operator-readable capability endpoint and apply the same rules.
 *
 * Contract:
 * - `useWorkspaceCapability()` loads `GET /api/v1/runners/workspaces/capability`
 *   (path-free folder summaries plus runner capability flags); `load()` is the
 *   retry entry point and `ensureLoaded()` is the lazy first-load trigger.
 * - `supportsWorkspaceSelection(provider)` is the single provider-support
 *   predicate (`local` and `runner_docker` only).
 * - `WorkspaceFolderSelector.vue` is the reusable presentational control: it
 *   takes `modelValue`, `providerType`, the capability state and emits
 *   `update:modelValue` (a folder id or null to clear) and `retry`.
 * - `workspaceSelectionIssue()` is the save-time guard that mirrors the backend
 *   fail-closed validation (unsupported provider, stale allowlist entry,
 *   missing on disk, read-only capability, unavailable capability).
 */
import { ref } from 'vue'
import { api } from '../lib/api/client'
import { formatApiError } from '../lib/api/formatError'
import type { components } from '../lib/api/schema'

export type WorkspaceCapability = components['schemas']['RunnerWorkspaceCapabilityResponse']
export type WorkspaceFolderSummary = components['schemas']['WorkspaceFolderSummary']

/** Providers that can mount an allowlisted host workspace folder. */
export const WORKSPACE_SELECTION_PROVIDERS: ReadonlySet<string> = new Set(['local', 'runner_docker'])

export function normalizeProviderType(providerType: string | null | undefined): string {
  return (providerType ?? '').trim().toLowerCase()
}

export function supportsWorkspaceSelection(providerType: string | null | undefined): boolean {
  return WORKSPACE_SELECTION_PROVIDERS.has(normalizeProviderType(providerType))
}

/**
 * Whether the chosen provider can enforce a read-only workspace folder.
 *
 * Local (OS-sandboxed) runs cannot enforce read-only; the Docker runner can
 * when the deployment's capability reports it.
 */
export function providerSupportsReadOnly(
  capability: WorkspaceCapability | null,
  providerType: string | null | undefined,
): boolean {
  if (capability === null) return false
  const provider = normalizeProviderType(providerType)
  if (provider === 'local') return capability.local_supports_read_only
  if (provider === 'runner_docker') return capability.docker_supports_read_only
  return false
}

export interface WorkspaceCapabilityState {
  capability: WorkspaceCapability | null
  loaded: boolean
  loading: boolean
  error: string | null
}

export type WorkspaceSelectionIssue =
  | 'unsupported_provider'
  | 'stale'
  | 'missing_on_disk'
  | 'read_only_unsupported'
  | 'unverified'
  | 'loading'

/**
 * Resolve the blocking issue for a selected folder, or null when it is usable.
 *
 * Mirrors the backend save-time validation: a selection must be on a provider
 * that supports host workspace folders (`workspace_selection_unsupported`
 * otherwise), name a folder in the capability allowlist, exist on disk, and
 * (when read-only) be supported by the chosen provider. It also refuses to
 * treat an unloaded/failed capability read as valid when a selection is present.
 */
export function workspaceSelectionIssue(
  providerType: string | null | undefined,
  selectedId: string | null | undefined,
  state: WorkspaceCapabilityState,
): WorkspaceSelectionIssue | null {
  const selected = (selectedId ?? '').trim()
  if (!selected) return null
  if (!supportsWorkspaceSelection(providerType)) return 'unsupported_provider'
  if (!state.loaded) {
    return state.loading ? 'loading' : 'unverified'
  }
  const folders = state.capability?.folders ?? []
  const folder = folders.find((item) => item.id === selected)
  if (!folder) return 'stale'
  if (folder.exists_on_disk !== true) return 'missing_on_disk'
  if (folder.read_only && !providerSupportsReadOnly(state.capability, providerType)) {
    return 'read_only_unsupported'
  }
  return null
}

export function useWorkspaceCapability() {
  const capability = ref<WorkspaceCapability | null>(null)
  const loading = ref(false)
  const loaded = ref(false)
  const error = ref<string | null>(null)
  let inflight: Promise<void> | null = null

  async function load(): Promise<void> {
    if (inflight !== null) return inflight
    loading.value = true
    error.value = null
    const run = (async () => {
      try {
        const result = await api.GET('/api/v1/runners/workspaces/capability')
        if (result.error) {
          error.value = formatApiError(result.error)
          return
        }
        if (!result.data) {
          error.value = ''
          return
        }
        capability.value = result.data
        loaded.value = true
      } catch (err) {
        error.value = formatApiError(err)
      } finally {
        loading.value = false
        inflight = null
      }
    })()
    inflight = run
    return run
  }

  async function ensureLoaded(): Promise<void> {
    if (loaded.value || loading.value) return
    await load()
  }

  return { capability, loading, loaded, error, load, ensureLoaded }
}
