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
