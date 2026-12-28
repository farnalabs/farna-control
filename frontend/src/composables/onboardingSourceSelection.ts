import type { FirstRunGoal } from '../stores/onboardingFirstRun'

export const CODE_SOURCE_PROVIDER_IDS = ['github', 'gitlab', 'gitea', 'bitbucket', 'azure_repos'] as const

export type CodeSourceProviderId = (typeof CODE_SOURCE_PROVIDER_IDS)[number]

export const DEFAULT_CODE_SOURCE_PROVIDER: CodeSourceProviderId = 'github'

export function isCodeSourceProviderId(value: string | null | undefined): value is CodeSourceProviderId {
  return typeof value === 'string' && (CODE_SOURCE_PROVIDER_IDS as readonly string[]).includes(value)
}

/**
 * The provider-neutral capability vocabulary declared by the FAR-3565
 * code-source descriptor (`backend/src/farna/connectors/code_source.py`).
 */
export type CodeSourceCapability =
  | 'resolve_ref'
  | 'repository_metadata'
  | 'read_file'
  | 'list_files'
  | 'list_repositories'
  | 'list_branches'
  | 'list_pull_requests'
  | 'get_pull_request'
  | 'create_branch'
  | 'push_branch'
  | 'create_pull_request'
  | 'post_pull_request_review'
  | 'tracker_read'

const CODE_SOURCE_CAPABILITIES: readonly CodeSourceCapability[] = [
  'resolve_ref',
  'repository_metadata',
  'read_file',
  'list_files',
  'list_repositories',
  'list_branches',
  'list_pull_requests',
  'get_pull_request',
  'create_branch',
  'push_branch',
  'create_pull_request',
  'post_pull_request_review',
  'tracker_read',
]

export function isCodeSourceCapability(value: string | null | undefined): value is CodeSourceCapability {
  return typeof value === 'string' && (CODE_SOURCE_CAPABILITIES as readonly string[]).includes(value)
}

/** Native nouns returned by the FAR-3565 descriptor (`native_terminology`). */
export interface CodeSourceTerminology {
  repository: string
  pull_request: string
  review: string
}

/** The descriptor payload `GET /api/v1/connectors/{id}/code-source` returns. */
export interface CodeSourceDescriptor {
  provider: CodeSourceProviderId
  capabilities: readonly CodeSourceCapability[]
  terminology: CodeSourceTerminology
}

export type OwnerKind = 'owner' | 'workspace' | 'project' | 'none'

export interface CodeSourceOwnerProfile {
  kind: OwnerKind
  required: boolean
  needsContextForListing: boolean
}

export interface CodeSourceConnectionProfile {
  showBaseUrl: boolean
  showOrganization: boolean
  baseUrlPlaceholder: string
}

export interface CodeSourceProviderProfile {
  capabilities: readonly CodeSourceCapability[]
  terminology: CodeSourceTerminology
  owner: CodeSourceOwnerProfile
  connection: CodeSourceConnectionProfile
  /**
   * The forge token scopes the connector's health check verifies, or (for
   * providers whose health check only verifies an authenticated user) the
   * minimum scopes the connector operations need. Separate from the logical
   * pipeline job capabilities in `JOB_LEAST_PRIVILEGE_SCOPES`.
   */
  requiredTokenScopes: readonly string[]
}

const ALL_FORGE_CAPABILITIES: readonly CodeSourceCapability[] = CODE_SOURCE_CAPABILITIES

// Mirrors CODE_SOURCE_CAPABILITIES in backend/src/farna/connectors/code_source.py
// and the declaration of record in docs/code-source-capability-matrix.md.
const AZURE_REPOS_CAPABILITIES: readonly CodeSourceCapability[] = ALL_FORGE_CAPABILITIES.filter(
  capability => capability !== 'post_pull_request_review' && capability !== 'tracker_read',
)

const BASE_TERMINOLOGY: CodeSourceTerminology = {
  repository: 'repository',
  pull_request: 'pull request',
  review: 'review',
}

/**
 * Declarative provider profiles mirroring the backend's declared code-source
 * capability matrix, native terminology and connector token requirements. A
 * connected connector's descriptor replaces capabilities and terminology with
 * the server-declared values; these profiles only cover the pre-connection
 * surface (provider chooser, scope guidance, owner fields).
 */
export const CODE_SOURCE_PROVIDER_PROFILES: Readonly<Record<CodeSourceProviderId, CodeSourceProviderProfile>> = {
  github: {
    capabilities: ALL_FORGE_CAPABILITIES,
    terminology: BASE_TERMINOLOGY,
    owner: { kind: 'owner', required: true, needsContextForListing: false },
    connection: {
      showBaseUrl: true,
      showOrganization: false,
      baseUrlPlaceholder: 'https://api.github.com',
    },
    requiredTokenScopes: ['repo', 'read:org', 'contents:read', 'contents:write', 'pull_requests:write'],
  },
  gitlab: {
    capabilities: ALL_FORGE_CAPABILITIES,
    terminology: { repository: 'project', pull_request: 'merge request', review: 'approval' },
    owner: { kind: 'none', required: false, needsContextForListing: false },
    connection: {
      showBaseUrl: true,
      showOrganization: false,
      baseUrlPlaceholder: 'https://gitlab.com/api/v4',
    },
    requiredTokenScopes: ['read_api', 'write_repository', 'api'],
  },
  gitea: {
    capabilities: ALL_FORGE_CAPABILITIES,
    terminology: BASE_TERMINOLOGY,
    owner: { kind: 'owner', required: true, needsContextForListing: false },
    connection: {
      showBaseUrl: true,
      showOrganization: false,
      baseUrlPlaceholder: 'https://codeberg.org',
    },
    requiredTokenScopes: ['read:user', 'read:repository', 'write:repository'],
  },
  bitbucket: {
    capabilities: ALL_FORGE_CAPABILITIES,
    terminology: BASE_TERMINOLOGY,
    owner: { kind: 'workspace', required: true, needsContextForListing: true },
    connection: {
      showBaseUrl: false,
      showOrganization: false,
      baseUrlPlaceholder: '',
    },
    requiredTokenScopes: ['read:user', 'repository:read', 'repository:write', 'pullrequest:read', 'pullrequest:write'],
  },
  azure_repos: {
    capabilities: AZURE_REPOS_CAPABILITIES,
    terminology: { repository: 'repository', pull_request: 'pull request', review: 'approval' },
    owner: { kind: 'project', required: true, needsContextForListing: true },
    connection: {
      showBaseUrl: false,
      showOrganization: true,
      baseUrlPlaceholder: '',
    },
    requiredTokenScopes: ['vso.profile', 'vso.code', 'vso.code_write'],
  },
}

export type OnboardingJobKind = 'find-and-fix' | 'review-a-pr' | 'deliver-a-ticket'

export function jobKindForGoal(goal: FirstRunGoal | null | undefined): OnboardingJobKind {
  if (goal === 'review_pr') return 'review-a-pr'
  if (goal === 'deliver_ticket') return 'deliver-a-ticket'
  return 'find-and-fix'
}

/**
 * Logical Farna Control pipeline capability names for a job (mirrors
 * `allowed_scopes_for` in backend/src/farna/core/onboarding_jobs/contracts.py).
 * These are NOT forge token scopes: the UI labels them as pipeline job
 * capabilities and shows the forge's own token scopes separately.
 */
export const JOB_LEAST_PRIVILEGE_SCOPES: Readonly<Record<OnboardingJobKind, readonly string[]>> = {
  'find-and-fix': ['repository.read', 'contents.write', 'branch.create', 'commit.create', 'push', 'pr.create'],
  'review-a-pr': ['pr.review'],
  'deliver-a-ticket': ['repository.read', 'contents.write', 'branch.create', 'commit.create', 'push', 'pr.create'],
}

export function scopesForGoal(goal: FirstRunGoal | null | undefined): readonly string[] {
  return JOB_LEAST_PRIVILEGE_SCOPES[jobKindForGoal(goal)]
}

/**
 * Declared code-source capabilities each onboarding job requires. A provider
 * (or descriptor) that does not declare every capability cannot run the job.
 */
export const GOAL_REQUIRED_CAPABILITIES: Readonly<Record<OnboardingJobKind, readonly CodeSourceCapability[]>> = {
  'find-and-fix': [
    'list_repositories',
    'list_branches',
    'read_file',
    'list_files',
    'create_branch',
    'push_branch',
    'create_pull_request',
  ],
  'review-a-pr': [
    'list_repositories',
    'list_branches',
    'list_pull_requests',
    'get_pull_request',
    'post_pull_request_review',
  ],
  'deliver-a-ticket': [
    'list_repositories',
    'list_branches',
    'read_file',
    'list_files',
    'create_branch',
    'push_branch',
    'create_pull_request',
  ],
}

export function goalRequiredCapabilities(goal: FirstRunGoal | null | undefined): readonly CodeSourceCapability[] {
  return GOAL_REQUIRED_CAPABILITIES[jobKindForGoal(goal)]
}

export function missingCapabilitiesForGoal(
  capabilities: readonly string[],
  goal: FirstRunGoal | null | undefined,
): CodeSourceCapability[] {
  const declared = new Set<string>(capabilities)
  return goalRequiredCapabilities(goal).filter(capability => !declared.has(capability))
}

export function goalSupportedByCapabilities(
  capabilities: readonly string[],
  goal: FirstRunGoal | null | undefined,
): boolean {
  return missingCapabilitiesForGoal(capabilities, goal).length === 0
}

export function goalUsesPullRequest(goal: FirstRunGoal | null | undefined): boolean {
  return goal === 'review_pr'
}

/**
 * Map a descriptor terminology noun ("merge request", "approval") to the
 * locale key segment shown to the user, preserving the provider's wording.
 */
export function terminologyKey(
  value: string | null | undefined,
  fallback: 'repository' | 'pull_request' | 'review',
): string {
  const normalized = (value ?? '').trim().toLowerCase().replace(/\s+/g, '_')
  if (normalized === 'repository' || normalized === 'project') return normalized
  if (normalized === 'pull_request' || normalized === 'merge_request') return normalized
  if (normalized === 'review' || normalized === 'approval') return normalized
  return fallback
}

export interface SourceForgeTarget {
  owner: string | null
  repository: string
  ref: string
  pullRequestNumber: string | null
}

export interface OnboardingForgeSourceSelection {
  kind: 'forge'
  connectorId: string
  provider: CodeSourceProviderId
  connectorTypeId: string
  repository: string
  owner: string | null
  ref: string
  pullRequestNumber: string | null
}

export interface OnboardingLocalSourceSelection {
  kind: 'local'
  workspaceFolderId: string
  readOnly: boolean
  folderName: string | null
}

export type OnboardingSourceSelection = OnboardingForgeSourceSelection | OnboardingLocalSourceSelection

export interface SourceConnectedEvent {
  connectorId: string
  provider: CodeSourceProviderId
  connectorName: string
  capabilities: readonly CodeSourceCapability[]
  terminology: CodeSourceTerminology
}

export function providerNeedsContextOwnerForListing(provider: CodeSourceProviderId): boolean {
  return CODE_SOURCE_PROVIDER_PROFILES[provider].owner.needsContextForListing
}

export function providerRequiresOwner(provider: CodeSourceProviderId): boolean {
  return CODE_SOURCE_PROVIDER_PROFILES[provider].owner.required
}

export function ownerContextNoun(provider: CodeSourceProviderId): 'workspace' | 'project' | 'owner' {
  const kind = CODE_SOURCE_PROVIDER_PROFILES[provider].owner.kind
  if (kind === 'workspace') return 'workspace'
  if (kind === 'project') return 'project'
  return 'owner'
}

export function parseRepositoryItem(
  provider: CodeSourceProviderId,
  itemName: string | null | undefined,
  contextOwner: string | null | undefined,
): { owner: string | null; repository: string } | null {
  const name = (itemName ?? '').trim()
  if (!name) return null
  const ownerFallback = (contextOwner ?? '').trim() || null
  const kind = CODE_SOURCE_PROVIDER_PROFILES[provider].owner.kind
  if (kind === 'none') {
    return { owner: null, repository: name }
  }
  if (kind === 'project') {
    return { owner: ownerFallback, repository: name }
  }
  const slash = name.indexOf('/')
  if (slash > 0 && slash < name.length - 1) {
    return { owner: name.slice(0, slash), repository: name.slice(slash + 1) }
  }
  return { owner: ownerFallback, repository: name }
}

export function isForgeSelectionComplete(
  selection: OnboardingForgeSourceSelection | null,
  goal: FirstRunGoal | null | undefined,
): boolean {
  if (!selection) return false
  if (!selection.connectorId.trim()) return false
  if (!selection.repository.trim()) return false
  if (!selection.ref.trim()) return false
  if (providerRequiresOwner(selection.provider) && !(selection.owner ?? '').trim()) return false
  if (goalUsesPullRequest(goal) && !(selection.pullRequestNumber ?? '').trim()) return false
  return true
}

export function isLocalSelectionComplete(selection: OnboardingLocalSourceSelection | null): boolean {
  return Boolean(selection && selection.workspaceFolderId.trim())
}

export type SourceErrorKind =
  | 'missing_access'
  | 'missing_scope'
  | 'rate_limited'
  | 'not_found'
  | 'unsupported'
  | 'role_refused'
  | 'invalid_credentials'
  | 'unreachable'
  | 'invalid_input'
  | 'already_exists'
  | 'provider_error'

export type SourceErrorContext = 'connect' | 'list' | 'health'

interface ErrorShape {
  detail?: unknown
  code?: unknown
  message?: unknown
  status?: unknown
}

function errorText(error: unknown): string {
  if (typeof error === 'string') return error
  if (!error || typeof error !== 'object') return ''
  const shape = error as ErrorShape
  const pieces: string[] = []
  if (typeof shape.detail === 'string') pieces.push(shape.detail)
  else if (shape.detail && typeof shape.detail === 'object' && typeof (shape.detail as { message?: unknown }).message === 'string') {
    pieces.push((shape.detail as { message: string }).message)
  }
  if (typeof shape.message === 'string') pieces.push(shape.message)
  if (typeof shape.code === 'string') pieces.push(shape.code)
  return pieces.join(' ').toLowerCase()
}

function errorStatus(error: unknown, status: number | undefined): number | undefined {
  if (typeof status === 'number') return status
  if (!error || typeof error !== 'object') return undefined
  const candidate = (error as ErrorShape).status
  return typeof candidate === 'number' ? candidate : undefined
}

function textMatches(text: string, needles: readonly string[]): boolean {
  return needles.some(needle => text.includes(needle))
}

function isMissingScopeText(text: string): boolean {
  if (textMatches(text, ['missing_scope', 'missing scope', 'missing permission'])) return true
  return text.includes('missing') && textMatches(text, ['scope', 'permission'])
}

function isAlreadyExistsText(text: string): boolean {
  return textMatches(text, ['already_exists', 'already exists', 'duplicate name', 'constraint violation'])
}

function classifyForbidden(text: string, context: SourceErrorContext): SourceErrorKind {
  if (isMissingScopeText(text)) return 'missing_scope'
  if (text.includes('no_access')) return 'missing_access'
  if (context === 'connect') return 'role_refused'
  return 'missing_access'
}

export function classifySourceError(
  error: unknown,
  status?: number,
  context: SourceErrorContext = 'list',
): SourceErrorKind {
  const code = errorStatus(error, status)
  const text = errorText(error)
  const rateLimited = code === 429 || textMatches(text, ['rate_limited', 'rate limit', 'too many requests'])
  if (rateLimited) return 'rate_limited'
  if (code === 401 || textMatches(text, ['invalid_token', 'unauthenticated'])) return 'invalid_credentials'
  if (code === 403) return classifyForbidden(text, context)
  if (isMissingScopeText(text)) return 'missing_scope'
  if (text.includes('token') && textMatches(text, ['verify', 'api call failed', 'authenticated', 'authentication'])) {
    return 'invalid_credentials'
  }
  if (code === 404 || text.includes('not_found')) return 'not_found'
  if (code === 409 || isAlreadyExistsText(text)) return 'already_exists'
  if (textMatches(text, ['unsupported_capability', 'does not support'])) return 'unsupported'
  if (textMatches(text, ['no_access', 'access denied'])) return 'missing_access'
  if (code === 422 || text.includes('validation_failed')) return 'invalid_input'
  if (code !== undefined && code >= 500) return 'unreachable'
  return 'provider_error'
}

const HEALTH_MISSING_SCOPE = ['missing scope', 'missing_scope', 'lacks required permission']
const HEALTH_RATE_LIMIT = ['rate limit', '429', 'too many requests']
const HEALTH_UNREACHABLE = ['timeout', 'network error', 'connection error', 'could not be reached']
const HEALTH_INVALID_CREDENTIALS = ['invalid', 'expired', '401', 'unauthorized', 'authentication', '403', 'denied']

export function classifyHealthFailure(ok: boolean, detail: string | null | undefined): SourceErrorKind | null {
  if (ok) return null
  const text = (detail ?? '').toLowerCase()
  if (textMatches(text, HEALTH_MISSING_SCOPE)) return 'missing_scope'
  if (textMatches(text, HEALTH_RATE_LIMIT)) return 'rate_limited'
  if (textMatches(text, HEALTH_UNREACHABLE)) return 'unreachable'
  if (textMatches(text, HEALTH_INVALID_CREDENTIALS)) return 'invalid_credentials'
  return 'provider_error'
}
