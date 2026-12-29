import { defineStore } from 'pinia'
import { ref, toRef, type Ref } from 'vue'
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

interface CapabilityState {
  canChat: Ref<boolean>
  canReadUi: Ref<boolean>
  canEdit: Ref<boolean>
  tier: Ref<string>
  capabilities: Ref<string[]>
  loading: Ref<boolean>
  loaded: Ref<boolean>
  error: Ref<string | null>
  load: () => Promise<void>
  ensureLoaded: () => Promise<void>
}

/**
 * One capability read is shared by every assistant surface in the Pinia
 * instance. This keeps the UI-read decision consistent before the first stream
 * (the default is fail-closed false) and avoids a second capabilities request
 * every time the panel mounts.
 */
export const useAssistantCapabilitiesStore = defineStore('assistant-capabilities', (): CapabilityState => {
  const canChat = ref(false)
  const canReadUi = ref(false)
  const canEdit = ref(false)
  const tier = ref('disabled')
  const capabilities = ref<string[]>([])
  const loading = ref(false)
  const loaded = ref(false)
  const error = ref<string | null>(null)
  let inFlight: Promise<void> | null = null

  function failClosed(): void {
    tier.value = 'disabled'
    capabilities.value = []
    canChat.value = false
    canReadUi.value = false
    canEdit.value = false
  }

  async function load(): Promise<void> {
    if (inFlight) return inFlight
    loading.value = true
    error.value = null
    const run = (async () => {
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
        loaded.value = true
        inFlight = null
      }
    })()
    inFlight = run
    return run
  }

  async function ensureLoaded(): Promise<void> {
    if (loaded.value) return
    await load()
  }

  return {
    canChat,
    canReadUi,
    canEdit,
    tier,
    capabilities,
    loading,
    loaded,
    error,
    load,
    ensureLoaded,
  }
})

/**
 * Load the signed-in user's effective assistant capability tier.
 * Exposes `canChat` (the chat capability: false for the disabled tier or a
 * failed read, so callers fail closed), `canReadUi` (UI reading: page context)
 * and `canEdit` (MCP tool execution) for the assistant surfaces; the backend
 * enforces the same tiers server-side. The route is authenticated only and is
 * not behind the assistant feature gate so the client can always learn the tier.
 */
export function useAssistantCapabilities(options: AssistantCapabilitiesOptions = {}) {
  const store = useAssistantCapabilitiesStore()
  if (options.autoLoad !== false) void store.load()
  return {
    canChat: toRef(store, 'canChat') as Ref<boolean>,
    canReadUi: toRef(store, 'canReadUi') as Ref<boolean>,
    canEdit: toRef(store, 'canEdit') as Ref<boolean>,
    tier: toRef(store, 'tier') as Ref<string>,
    capabilities: toRef(store, 'capabilities') as Ref<string[]>,
    loading: toRef(store, 'loading') as Ref<boolean>,
    loaded: toRef(store, 'loaded') as Ref<boolean>,
    error: toRef(store, 'error') as Ref<string | null>,
    load: () => store.load(),
    ensureLoaded: () => store.ensureLoaded(),
  }
}
