import { ref, type Ref } from 'vue'
import { api } from '../lib/api/client'
import { formatApiError } from '../lib/api/formatError'
import { useOrgRoleGate } from './usePipelineEditorPermissions'

/**
 * The minimum org role for using the assistant. A copy of the matching entry in
 * the backend registry (`backend/src/farna/auth/permissions.py`); a unit test
 * reads that file and fails if the two drift apart.
 */
export const ASSISTANT_PERMISSION_ROLES = {
  // Chat sessions, messages, streaming, personal skills and context sources
  'assistant.use': 'runner',
} as const

/**
 * Whether the signed-in org role may use the assistant. This only decides which
 * controls are offered; the backend enforces access.
 */
export function useAssistantPermissions() {
  const gate = useOrgRoleGate()
  return { canUseAssistant: gate(ASSISTANT_PERMISSION_ROLES['assistant.use']) }
}

export interface AssistantCapabilities {
  tier: string
  enabled: boolean
  capabilities: string[]
  ui_read: boolean
  edits: boolean
}

interface CapabilitiesClient {
  GET: (path: string, init?: Record<string, unknown>) => Promise<{ data?: unknown; error?: unknown }>
}

/**
 * Load the signed-in user's effective assistant capability tier.
 * Exposes `canReadUi` (UI reading: page context + navigation tools) and
 * `canEdit` (MCP tool execution) for the assistant surfaces; the backend
 * enforces the same tiers server-side. The route is authenticated only and is
 * not behind the assistant feature gate so the client can always learn the tier.
 */
export function useAssistantCapabilities() {
  const canReadUi: Ref<boolean> = ref(false)
  const canEdit: Ref<boolean> = ref(false)
  const tier: Ref<string> = ref('disabled')
  const capabilities: Ref<string[]> = ref([])
  const loading: Ref<boolean> = ref(false)
  const error: Ref<string | null> = ref(null)

  function failClosed(): void {
    tier.value = 'disabled'
    capabilities.value = []
    canReadUi.value = false
    canEdit.value = false
  }

  async function load(): Promise<void> {
    loading.value = true
    error.value = null
    try {
      const resp = await (api as unknown as CapabilitiesClient).GET('/api/v1/me/assistant/capabilities')
      if (resp.error) {
        failClosed()
        error.value = formatApiError(resp.error)
        return
      }
      const data = (resp.data ?? {}) as Partial<AssistantCapabilities>
      tier.value = typeof data.tier === 'string' ? data.tier : 'disabled'
      capabilities.value = Array.isArray(data.capabilities)
        ? data.capabilities.filter((item): item is string => typeof item === 'string')
        : []
      canReadUi.value = data.ui_read === true
      canEdit.value = data.edits === true
    } catch (e: unknown) {
      failClosed()
      error.value = formatApiError(e)
    } finally {
      loading.value = false
    }
  }

  void load()

  return { canReadUi, canEdit, tier, capabilities, loading, error, load }
}
