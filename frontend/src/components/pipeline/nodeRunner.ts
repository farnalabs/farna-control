export type RunnerSource = 'node' | 'composite' | 'pipeline_default' | 'legacy_default'

export interface CompositeRunnerScope {
  nodeId?: string | null
  environmentProfileId?: string | null
}

export interface RunnerResolution {
  profileId: string | null
  source: RunnerSource
  scopeNodeId: string | null
}

export interface RunnerValidationIssue {
  code?: string | null
  message?: string | null
  node_id?: string | null
  severity?: string | null
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

export function normalizeRunnerProfileId(value: unknown): string | null {
  if (typeof value !== 'string') return null
  const trimmed = value.trim()
  return trimmed.length > 0 ? trimmed : null
}

export function resolveSandboxNodeRunner(args: {
  environmentProfileId?: string | null
  enclosingComposites?: ReadonlyArray<CompositeRunnerScope> | null
  pipelineDefaultProfileId?: string | null
}): RunnerResolution {
  const own = normalizeRunnerProfileId(args.environmentProfileId)
  if (own) return { profileId: own, source: 'node', scopeNodeId: null }
  for (const scope of args.enclosingComposites ?? []) {
    const inherited = normalizeRunnerProfileId(scope.environmentProfileId)
    if (inherited) {
      return { profileId: inherited, source: 'composite', scopeNodeId: scope.nodeId ?? null }
    }
  }
  const defaultProfile = normalizeRunnerProfileId(args.pipelineDefaultProfileId)
  if (defaultProfile) {
    return { profileId: defaultProfile, source: 'pipeline_default', scopeNodeId: null }
  }
  return { profileId: null, source: 'legacy_default', scopeNodeId: null }
}

export function resolveCompositeRunnerScope(args: {
  environmentProfileId?: string | null
  enclosingComposites?: ReadonlyArray<CompositeRunnerScope> | null
  pipelineDefaultProfileId?: string | null
}): RunnerResolution {
  const own = normalizeRunnerProfileId(args.environmentProfileId)
  if (own) return { profileId: own, source: 'composite', scopeNodeId: null }
  for (const scope of args.enclosingComposites ?? []) {
    const inherited = normalizeRunnerProfileId(scope.environmentProfileId)
    if (inherited) {
      return { profileId: inherited, source: 'composite', scopeNodeId: scope.nodeId ?? null }
    }
  }
  const defaultProfile = normalizeRunnerProfileId(args.pipelineDefaultProfileId)
  if (defaultProfile) {
    return { profileId: defaultProfile, source: 'pipeline_default', scopeNodeId: null }
  }
  return { profileId: null, source: 'legacy_default', scopeNodeId: null }
}

export function parseRunnerPinEntry(pins: unknown, nodeId: string): RunnerResolution | null {
  if (!isRecord(pins)) return null
  const leaves = pins.leaves
  if (!isRecord(leaves)) return null
  const entry = leaves[nodeId]
  if (!isRecord(entry) || !Object.prototype.hasOwnProperty.call(entry, 'effective_profile_id')) {
    return null
  }
  const rawEffective = entry.effective_profile_id
  const effective = normalizeRunnerProfileId(rawEffective)
  if (rawEffective !== null && rawEffective !== undefined && effective === null) return null
  if (!effective) return { profileId: null, source: 'legacy_default', scopeNodeId: null }
  const rawSource = typeof entry.scope_source === 'string' ? entry.scope_source.trim() : ''
  if (rawSource === 'node') return { profileId: effective, source: 'node', scopeNodeId: null }
  if (rawSource === 'pipeline_default') {
    return { profileId: effective, source: 'pipeline_default', scopeNodeId: null }
  }
  if (rawSource.startsWith('composite:')) {
    return {
      profileId: effective,
      source: 'composite',
      scopeNodeId: rawSource.slice('composite:'.length) || null,
    }
  }
  return { profileId: effective, source: 'node', scopeNodeId: null }
}

const RUNNER_SERVER_ERROR_CODE_PATTERNS: ReadonlyArray<RegExp> = [
  /^(?:node_|pipeline_)?env(?:ironment)?_profile_[a-z0-9_]+$/i,
  /^env_missing_capabilities$/i,
  /^sandbox_timeout_exceeds_profile_cap$/i,
]

const RUNNER_SERVER_MESSAGE_PATTERNS: ReadonlyArray<RegExp> = [
  /(?:^|[^a-z0-9_])(?:node_|pipeline_)?env(?:ironment)?_profile_[a-z0-9_]+/i,
  /(?:^|[^a-z0-9_])env_missing_capabilities(?:[^a-z0-9_]|$)/i,
  /(?:^|[^a-z0-9_])sandbox_timeout_exceeds_profile_cap(?:[^a-z0-9_]|$)/i,
  /environment[\s_-]?profile/i,
]

export function isNodeRunnerErrorCode(code: unknown): boolean {
  if (typeof code !== 'string') return false
  const trimmed = code.trim()
  if (!trimmed) return false
  return RUNNER_SERVER_ERROR_CODE_PATTERNS.some((pattern) => pattern.test(trimmed))
}

export function isNodeRunnerServerMessage(message: unknown): boolean {
  if (typeof message !== 'string') return false
  const trimmed = message.trim()
  if (!trimmed) return false
  return RUNNER_SERVER_MESSAGE_PATTERNS.some((pattern) => pattern.test(trimmed))
}

export interface RunnerValidationContext {
  effectiveSource?: RunnerSource
  effectiveProfileId?: string | null
  effectiveProfileName?: string | null
}

export function isRunnerValidationIssue(
  issue: RunnerValidationIssue | null | undefined,
  nodeId: string,
  context: RunnerValidationContext = {},
): boolean {
  if (!issue) return false
  const code = typeof issue.code === 'string' ? issue.code.trim() : ''
  const runnerIssue = code ? isNodeRunnerErrorCode(code) : isNodeRunnerServerMessage(issue.message)
  if (!runnerIssue) return false
  if (issue.node_id === nodeId) return true
  if (issue.node_id != null) return false
  if (context.effectiveSource === 'pipeline_default' || context.effectiveSource === 'legacy_default') {
    return true
  }
  if (typeof issue.message !== 'string') return false
  const lower = issue.message.toLowerCase()
  const profileId = normalizeRunnerProfileId(context.effectiveProfileId)
  if (profileId && lower.includes(profileId.toLowerCase())) return true
  const profileName =
    typeof context.effectiveProfileName === 'string' ? context.effectiveProfileName.trim().toLowerCase() : ''
  return profileName.length > 0 && lower.includes(profileName)
}

function namedNodeIdsInMessage(message: string): string[] {
  const ids = new Set<string>()
  const pattern = /\bnode\s+['"]([^'"]+)['"]/gi
  for (const match of message.matchAll(pattern)) {
    const id = match[1]?.trim()
    if (id) ids.add(id)
  }
  return Array.from(ids)
}

function messageNamesDifferentNode(message: string, nodeId: string): boolean {
  const ids = namedNodeIdsInMessage(message)
  return ids.length > 0 && !ids.includes(nodeId)
}

export function selectNodeRunnerServerError(args: {
  nodeId: string
  effectiveSource?: RunnerSource
  effectiveProfileId?: string | null
  effectiveProfileName?: string | null
  saveError?: string | null
  runError?: string | null
  validationIssues?: ReadonlyArray<RunnerValidationIssue> | null
}): string | null {
  const context: RunnerValidationContext = {
    effectiveSource: args.effectiveSource,
    effectiveProfileId: args.effectiveProfileId,
    effectiveProfileName: args.effectiveProfileName,
  }
  const issueMessages = (args.validationIssues ?? [])
    .filter((issue) => isRunnerValidationIssue(issue, args.nodeId, context))
    .map((issue) => issue.message)
    .filter((message): message is string => typeof message === 'string' && message.trim() !== '')
  if (issueMessages.length > 0) return issueMessages.join(' ')
  for (const candidate of [args.saveError, args.runError]) {
    if (
      typeof candidate === 'string' &&
      isNodeRunnerServerMessage(candidate) &&
      !messageNamesDifferentNode(candidate, args.nodeId)
    ) {
      return candidate
    }
  }
  return null
}
