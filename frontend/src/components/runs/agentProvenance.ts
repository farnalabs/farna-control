import type { components } from '../../lib/api/schema'

export type AgentPinSnippetProvenance = components['schemas']['AgentPinSnippetProvenance']
export type AgentPinFileProvenance = components['schemas']['AgentPinFileProvenance']
export type AgentPinMcpProvenance = components['schemas']['AgentPinMcpProvenance']
export type AgentPinProvenance = components['schemas']['AgentPinProvenance']
export type AgentBootstrapFailure = components['schemas']['AgentBootstrapFailure']
export type AgentObservedExit = components['schemas']['AgentObservedExit']
export type AgentProvenanceObserved = components['schemas']['AgentProvenanceObserved']
export type AgentReportedOutput = components['schemas']['AgentReportedOutput']
export type AgentProvenanceReported = components['schemas']['AgentProvenanceReported']
export type RunAgentProvenance = components['schemas']['RunAgentProvenance']

const KNOWN_BOOTSTRAP_STAGES: ReadonlySet<string> = new Set(['fetch', 'bootstrap'])

export function agentDisplayName(pin: AgentPinProvenance): string {
  return pin.agent_name || pin.agent_id
}

export function agentVersionLabel(pin: AgentPinProvenance): string {
  const no = pin.agent_version_no
  if (typeof no !== 'number' || !Number.isInteger(no) || no < 1) return ''
  return `v${no}`
}

export function agentVersionLink(pin: AgentPinProvenance): string {
  return `/agents/${encodeURIComponent(pin.agent_id)}/versions?version=${encodeURIComponent(pin.agent_version_id)}`
}

export function shortDigest(digest: string | null | undefined, length = 12): string {
  if (!digest) return '—'
  if (digest.length <= length) return digest
  return `${digest.slice(0, length)}…`
}

export function isKnownBootstrapStage(stage: string | null | undefined): boolean {
  return typeof stage === 'string' && KNOWN_BOOTSTRAP_STAGES.has(stage)
}

export function isSafeHttpUrl(value: string | null | undefined): boolean {
  if (!value) return false
  try {
    const parsed = new URL(value)
    return parsed.protocol === 'http:' || parsed.protocol === 'https:'
  } catch {
    return false
  }
}
