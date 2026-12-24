export interface AgentPinSnippetProvenance {
  field?: string | null
  target_key?: string | null
  snippet_id?: string | null
  snippet_version_id?: string | null
  kind?: string | null
  slug?: string | null
  body_sha256?: string | null
  origin?: string | null
  version_id?: string | null
}

export interface AgentPinFileProvenance {
  path?: string | null
  sha256?: string | null
  origin?: string | null
  version_id?: string | null
}

export interface AgentPinMcpProvenance {
  mcp_server_id?: string | null
  tools_hash?: string | null
  allowed_tools?: string[] | null
  transport?: string | null
  origin?: string | null
  version_id?: string | null
}

export interface AgentPinProvenance {
  node_id: string
  agent_id: string
  agent_name?: string | null
  agent_version_id: string
  agent_version_no?: number | null
  parent_version_id?: string | null
  kind?: string | null
  harness?: string | null
  model_class?: string | null
  model_id?: string | null
  bootstrap_version_requirement?: string | null
  bootstrap_target?: string | null
  resolved_digest?: string | null
  bundle_digest?: string | null
  capabilities?: string[] | null
  snippets?: AgentPinSnippetProvenance[] | null
  files?: AgentPinFileProvenance[] | null
  mcp_servers?: AgentPinMcpProvenance[] | null
  node_addendum_hash?: string | null
  environment_profile_id?: string | null
  environment_profile_scope_source?: string | null
  environment_profile_runtime_digest?: string | null
  provenance_class?: string | null
}

export interface AgentBootstrapFailure {
  code: string
  stage?: string | null
}

export interface AgentObservedExit {
  node_id: string
  exit_code: number
}

export interface AgentProvenanceObserved {
  provenance_class?: string | null
  run_status?: string | null
  error_code?: string | null
  bootstrap_outcome?: string | null
  bootstrap_failure?: AgentBootstrapFailure | null
  exit_codes?: AgentObservedExit[] | null
}

export interface AgentReportedOutput {
  node_id: string
  status?: string | null
  summary?: string | null
  pr_url?: string | null
}

export interface AgentProvenanceReported {
  provenance_class?: string | null
  author?: string | null
  outputs?: AgentReportedOutput[] | null
}

export interface RunAgentProvenance {
  schema_version?: number
  pins?: AgentPinProvenance[] | null
  observed?: AgentProvenanceObserved | null
  reported?: AgentProvenanceReported | null
}

const KNOWN_BOOTSTRAP_STAGES: readonly string[] = ['fetch', 'bootstrap']

export function agentDisplayName(pin: AgentPinProvenance): string {
  return pin.agent_name || pin.agent_id
}

export function agentVersionLabel(pin: AgentPinProvenance): string {
  const no = pin.agent_version_no
  if (typeof no !== 'number' || !Number.isInteger(no) || no < 1) return ''
  return `v${no}`
}

export function agentVersionLink(pin: AgentPinProvenance): string {
  return `/agents/${encodeURIComponent(pin.agent_id)}/edit?version=${encodeURIComponent(pin.agent_version_id)}`
}

export function shortDigest(digest: string | null | undefined, length = 12): string {
  if (!digest) return '—'
  if (digest.length <= length) return digest
  return `${digest.slice(0, length)}…`
}

export function isKnownBootstrapStage(stage: string | null | undefined): boolean {
  return typeof stage === 'string' && KNOWN_BOOTSTRAP_STAGES.includes(stage)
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
