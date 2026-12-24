import type { components } from '../../lib/api/schema'

export type GraphValidationIssue = components['schemas']['GraphValidationIssue']
export type AgentVersionRecord = components['schemas']['AgentVersionResponse']

export interface AgentPickerOption {
  id: string
  name: string
  kind?: string | null
  current_version_id?: string | null
  current_version_no?: number | null
  current_version_status?: string | null
  current_version_harness?: string | null
}

export interface AgentSelectionUpdate {
  agentId: string | null
  agentVersionId: string | null
  pendingVersion: boolean
}

const AGENT_VERSION_ERROR_CODE_PATTERNS: ReadonlyArray<RegExp> = [
  /^(?:node_)?agent_version_[a-z0-9_]+$/i,
  /^agent_version_id$/i,
  /^agent_model_class_[a-z0-9_]+$/i,
]

const AGENT_VERSION_MESSAGE_PATTERNS: ReadonlyArray<RegExp> = [
  /(?:^|[^a-z0-9_])(?:node_)?agent_version_[a-z0-9_]+/i,
  /(?:^|[^a-z0-9_])agent_version_id(?:[^a-z0-9_]|$)/i,
  /\bagent version\b/i,
  /\bpinned (?:harness )?version\b/i,
  /\bagent_version_(?:not_published|kind_mismatch|model_class_unresolved|capability_mismatch|harness_unsupported)\b/i,
]

export function isAgentVersionErrorCode(code: unknown): boolean {
  if (typeof code !== 'string') return false
  const trimmed = code.trim()
  if (!trimmed) return false
  return AGENT_VERSION_ERROR_CODE_PATTERNS.some((pattern) => pattern.test(trimmed))
}

export function isAgentVersionServerMessage(message: unknown): boolean {
  if (typeof message !== 'string') return false
  const trimmed = message.trim()
  if (!trimmed) return false
  return AGENT_VERSION_MESSAGE_PATTERNS.some((pattern) => pattern.test(trimmed))
}

function namedNodeIdsInMessage(message: string): string[] {
  const ids = new Set<string>()
  const pattern = /\bnode\s+['"]([^'"]*)['"]/gi
  for (const match of message.matchAll(pattern)) {
    const id = match[1]?.trim()
    if (id) ids.add(id)
  }
  return Array.from(ids)
}

export function messageNamesDifferentNode(message: string, nodeId: string): boolean {
  const ids = namedNodeIdsInMessage(message)
  return ids.length > 0 && !ids.includes(nodeId)
}

function messageNamesNode(message: string, nodeId: string): boolean {
  return namedNodeIdsInMessage(message).includes(nodeId)
}

export function isAgentValidationIssue(
  issue: GraphValidationIssue | null | undefined,
  nodeId: string,
): boolean {
  if (!issue) return false
  const code = typeof issue.code === 'string' ? issue.code.trim() : ''
  const matchesDomain = code
    ? isAgentVersionErrorCode(code)
    : isAgentVersionServerMessage(issue.message)
  if (!matchesDomain) return false
  if (issue.node_id === nodeId) return true
  if (issue.node_id != null) return false
  if (typeof issue.message !== 'string') return false
  return messageNamesNode(issue.message, nodeId) && !messageNamesDifferentNode(issue.message, nodeId)
}

export function selectNodeAgentValidationMessages(args: {
  nodeId: string
  issues?: ReadonlyArray<GraphValidationIssue> | null
  saveError?: string | null
  runError?: string | null
}): string[] {
  const messages: string[] = []
  const seen = new Set<string>()
  const push = (message: string | null | undefined): void => {
    if (typeof message !== 'string') return
    const trimmed = message.trim()
    if (!trimmed || seen.has(trimmed)) return
    seen.add(trimmed)
    messages.push(trimmed)
  }
  for (const issue of args.issues ?? []) {
    if (!isAgentValidationIssue(issue, args.nodeId)) continue
    push(issue.message)
  }
  for (const candidate of [args.saveError, args.runError]) {
    if (
      typeof candidate === 'string' &&
      isAgentVersionServerMessage(candidate) &&
      !messageNamesDifferentNode(candidate, args.nodeId)
    ) {
      push(candidate)
    }
  }
  return messages
}

export function findAgentVersion(
  versions: ReadonlyArray<AgentVersionRecord>,
  versionId: string | null | undefined,
): AgentVersionRecord | null {
  if (typeof versionId !== 'string' || !versionId) return null
  return versions.find((version) => version.id === versionId) ?? null
}

export function selectedVersionNumber(
  versions: ReadonlyArray<AgentVersionRecord>,
  agent: AgentPickerOption | null,
  versionId: string | null | undefined,
): number | null {
  const version = findAgentVersion(versions, versionId)
  if (version && typeof version.version_no === 'number' && Number.isFinite(version.version_no)) {
    return version.version_no
  }
  if (
    agent &&
    versionId &&
    agent.current_version_id === versionId &&
    typeof agent.current_version_no === 'number' &&
    Number.isFinite(agent.current_version_no)
  ) {
    return agent.current_version_no
  }
  return null
}
