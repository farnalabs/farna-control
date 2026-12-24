import { ref, type Ref } from 'vue'
import { api } from '../lib/api/client'
import { formatApiError } from '../lib/api/formatError'
import { withTimeout } from '../lib/asyncUtils'
import type { components } from '../lib/api/schema'
import { useOrgRoleGate } from './usePipelineEditorPermissions'

/** The capability read must settle so a hung request cannot hold the gate open. */
const CAPABILITIES_TIMEOUT_MS = 15000

/**
 * A null or malformed capability payload is a failed check, not a policy
 * refusal, so the gate offers a retry instead of reading it as disabled.
 */
const MALFORMED_CAPABILITIES_ERROR = 'Assistant capabilities response was malformed'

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

export type AssistantCapabilities = components['schemas']['AssistantCapabilitiesResponse']

export interface AssistantCapabilitiesOptions {
  /**
   * Whether to request the capabilities as soon as the composable is created
   * (default true). A caller that must gate the request behind another check
   * (for example the /assistant page, which makes no assistant request for a
   * refused viewer or a disabled flag) passes false and calls `load()` itself.
   */
  autoLoad?: boolean
}

/**
 * Load the signed-in user's effective assistant capability tier.
 * Exposes `canChat` (the chat capability: false for the disabled tier or a
 * failed read, so callers fail closed), `canReadUi` (UI reading: page context)
 * and `canEdit` (MCP tool execution) for the assistant surfaces; the backend
 * enforces the same tiers server-side. The route is authenticated only and is
 * not behind the assistant feature gate so the client can always learn the tier.
 */
export function useAssistantCapabilities(options: AssistantCapabilitiesOptions = {}) {
  const canChat: Ref<boolean> = ref(false)
  const canReadUi: Ref<boolean> = ref(false)
  const canEdit: Ref<boolean> = ref(false)
  const tier: Ref<string> = ref('disabled')
  const capabilities: Ref<string[]> = ref([])
  const loading: Ref<boolean> = ref(false)
  const error: Ref<string | null> = ref(null)

  function failClosed(): void {
    tier.value = 'disabled'
    capabilities.value = []
    canChat.value = false
    canReadUi.value = false
    canEdit.value = false
  }

  async function load(): Promise<void> {
    loading.value = true
    error.value = null
    try {
      const resp = await withTimeout(
        api.GET('/api/v1/me/assistant/capabilities'),
        CAPABILITIES_TIMEOUT_MS,
        'Assistant capabilities request',
      )
      if (resp.error) {
        failClosed()
        error.value = formatApiError(resp.error)
        return
      }
      const data = resp.data
      if (!data) {
        failClosed()
        error.value = MALFORMED_CAPABILITIES_ERROR
        return
      }
      if (typeof data.tier !== 'string') {
        failClosed()
        error.value = MALFORMED_CAPABILITIES_ERROR
        return
      }
      const nextTier = data.tier
      tier.value = nextTier
      capabilities.value = Array.isArray(data.capabilities)
        ? data.capabilities.filter((item): item is string => typeof item === 'string')
        : []
      canReadUi.value = data.ui_read === true
      canEdit.value = data.edits === true
      // Fail closed: the chat capability needs the server's `enabled` flag, a
      // non-disabled tier and the advertised chat capability to all agree.
      canChat.value =
        data.enabled === true &&
        nextTier !== 'disabled' &&
        capabilities.value.includes('chat')
    } catch (e: unknown) {
      failClosed()
      error.value = formatApiError(e)
    } finally {
      loading.value = false
    }
  }

  if (options.autoLoad !== false) void load()

  return { canChat, canReadUi, canEdit, tier, capabilities, loading, error, load }
}
