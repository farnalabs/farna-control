/**
 * Shared onboarding source-selection contract and pure helpers.
 *
 * The captured selection is the single shape the onboarding flow controller
 * consumes once a job is chosen:
 * - a remote forge source bound to a concrete connector instance, with the
 *   repository/project, branch/ref and an optional pull/merge request number,
 *   or
 * - a local workspace source bound to an allowlisted host-workspace folder id
 *   plus its read-only flag.
 *
 * No credential ever enters this contract. Provider display/terminology copy
 * and the per-job least-privilege scope lists mirror the provider-neutral
 * backend contracts in `farna.connectors.code_source` and
 * `farna.core.onboarding_jobs.contracts`; operation capabilities, native
 * terminology and listing results always come from the live CodeSource
 * endpoints, never from a second implementation here.
 */
import type { FirstRunGoal } from '../stores/onboardingFirstRun'

export const CODE_SOURCE_PROVIDER_IDS = ['github', 'gitlab', 'gitea', 'bitbucket', 'azure_repos'] as const

export type CodeSourceProviderId = (typeof CODE_SOURCE_PROVIDER_IDS)[number]

export const DEFAULT_CODE_SOURCE_PROVIDER: CodeSourceProviderId = 'github'

export function isCodeSourceProviderId(value: string | null | undefined): value is CodeSourceProviderId {
  return typeof value === 'string' && (CODE_SOURCE_PROVIDER_IDS as readonly string[]).includes(value)
}

export type OnboardingJobKind = 'find-and-fix' | 'review-a-pr' | 'deliver-a-ticket'

export function jobKindForGoal(goal: FirstRunGoal | null | undefined): OnboardingJobKind {
  if (goal === 'review_pr') return 'review-a-pr'
  if (goal === 'deliver_ticket') return 'deliver-a-ticket'
  return 'find-and-fix'
}

/**
 * Least-privilege scope allowlists per job, matching
 * `allowed_scopes_for(open_pr=True)` in
 * `backend/src/farna/core/onboarding_jobs/contracts.py`.
 */
export const JOB_LEAST_PRIVILEGE_SCOPES: Readonly<Record<OnboardingJobKind, readonly string[]>> = {
  'find-and-fix': ['repository.read', 'contents.write', 'branch.create', 'commit.create', 'push', 'pr.create'],
  'review-a-pr': ['pr.review'],
  'deliver-a-ticket': ['repository.read', 'contents.write', 'branch.create', 'commit.create', 'push', 'pr.create'],
}

export function scopesForGoal(goal: FirstRunGoal | null | undefined): readonly string[] {
  return JOB_LEAST_PRIVILEGE_SCOPES[jobKindForGoal(goal)]
}

export function goalUsesPullRequest(goal: FirstRunGoal | null | undefined): boolean {
  return goal === 'review_pr'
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
}

/** Providers whose repository listing needs an owner/workspace/project context first. */
export function providerNeedsContextOwnerForListing(provider: CodeSourceProviderId): boolean {
  return provider === 'bitbucket' || provider === 'azure_repos'
}

/** Providers whose captured selection requires an owner (workspace/project/owner). */
export function providerRequiresOwner(provider: CodeSourceProviderId): boolean {
  return provider !== 'gitlab'
}

/** The context-noun key suffix for the provider's owner field. */
export function ownerContextNoun(provider: CodeSourceProviderId): 'workspace' | 'project' | 'owner' {
  if (provider === 'bitbucket') return 'workspace'
  if (provider === 'azure_repos') return 'project'
  return 'owner'
}

/**
 * Split a provider-neutral repository item name into owner + repository.
 *
 * GitHub and Gitea return `owner/repo` as the repository name, Bitbucket
 * returns `workspace/repo`, and Azure Repos returns the bare repository name
 * within the selected project context. GitLab's `path_with_namespace` is
 * accepted as the repository path with no separate owner.
 */
export function parseRepositoryItem(
  provider: CodeSourceProviderId,
  itemName: string | null | undefined,
  contextOwner: string | null | undefined,
): { owner: string | null; repository: string } | null {
  const name = (itemName ?? '').trim()
  if (!name) return null
  const ownerFallback = (contextOwner ?? '').trim() || null
  if (provider === 'gitlab') {
    return { owner: null, repository: name }
  }
  if (provider === 'azure_repos') {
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

function classifyForbidden(text: string, context: SourceErrorContext): SourceErrorKind {
  if (isMissingScopeText(text)) return 'missing_scope'
  if (text.includes('no_access')) return 'missing_access'
  if (context === 'connect') return 'role_refused'
  return 'missing_access'
}

/**
 * Map a failed API result into a typed source error.
 *
 * The backend CodeSource contract maps upstream failures to typed codes:
 * `missing_scope`, `no_access`, `rate_limited`, `not_found`,
 * `unsupported_capability`, `validation_failed`, `provider_error`. Connection
 * requests use `connect` so a 403 is treated as a role refusal (the caller
 * lacks connector.create) rather than a missing token scope.
 */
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
  if (code === 404 || text.includes('not_found')) return 'not_found'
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

/**
 * Classify a connector health-check failure detail (already credential-redacted
 * by the connector) into a typed source error. Returns null when the check
 * passed.
 */
export function classifyHealthFailure(ok: boolean, detail: string | null | undefined): SourceErrorKind | null {
  if (ok) return null
  const text = (detail ?? '').toLowerCase()
  if (textMatches(text, HEALTH_MISSING_SCOPE)) return 'missing_scope'
  if (textMatches(text, HEALTH_RATE_LIMIT)) return 'rate_limited'
  if (textMatches(text, HEALTH_UNREACHABLE)) return 'unreachable'
  if (textMatches(text, HEALTH_INVALID_CREDENTIALS)) return 'invalid_credentials'
  return 'provider_error'
}
