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
  pipelineDefaultProfileId?: string | null
}): RunnerResolution {
  const own = normalizeRunnerProfileId(args.environmentProfileId)
  if (own) return { profileId: own, source: 'composite', scopeNodeId: null }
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

const RUNNER_ERROR_MARKERS = [
  'environment_profile',
  'environment profile',
  'environmentprofile',
  'environment-profile',
  'required capabilities',
  'not declared by',
  'max_node_seconds',
]

export function isNodeRunnerServerMessage(
  message: unknown,
  nodeId: string,
  effectiveProfileId?: string | null,
): boolean {
  if (typeof message !== 'string') return false
  const trimmed = message.trim()
  if (!trimmed) return false
  if (nodeId && trimmed.includes(nodeId)) return true
  if (!normalizeRunnerProfileId(effectiveProfileId)) return false
  const lower = trimmed.toLowerCase()
  return RUNNER_ERROR_MARKERS.some((marker) => lower.includes(marker))
}

export function selectNodeRunnerServerError(args: {
  nodeId: string
  effectiveProfileId?: string | null
  saveError?: string | null
  runError?: string | null
  validationIssues?: ReadonlyArray<RunnerValidationIssue> | null
}): string | null {
  const issueMessages = (args.validationIssues ?? [])
    .filter((issue) => {
      if (!issue || typeof issue.message !== 'string' || issue.message.trim() === '') return false
      if (issue.node_id === args.nodeId) return true
      if (issue.node_id != null) return false
      return isNodeRunnerServerMessage(issue.message, args.nodeId, args.effectiveProfileId)
    })
    .map((issue) => issue.message as string)
  if (issueMessages.length > 0) return issueMessages.join(' ')
  for (const candidate of [args.saveError, args.runError]) {
    if (isNodeRunnerServerMessage(candidate, args.nodeId, args.effectiveProfileId)) {
      return candidate as string
    }
  }
  return null
}
