import type { components } from '@/lib/api/client'
import { isHitlActionableStatus, isTerminalStatus } from '@/constants/runStatuses'
import type { FirstRunPhase } from '@/composables/useFirstRun'
import { isAnalyzableFailure } from '../runs/analyzeRun'

type RunRecord = components['schemas']['RunResponse']
type RunIo = components['schemas']['RunIOResponse']

export type OnboardingResultState =
  | 'running'
  | 'awaiting_human'
  | 'handed_off'
  | 'success'
  | 'failed'
  | 'cancelled'
  | 'other'

export function isAwaitingHumanStatus(status: string | null | undefined): boolean {
  return typeof status === 'string' && isHitlActionableStatus(status)
}

export function deriveResultState(
  phase: FirstRunPhase,
  status: string | null | undefined,
): OnboardingResultState {
  if (phase === 'error') return 'failed'
  if (phase === 'creating' || phase === 'running') {
    return isAwaitingHumanStatus(status) ? 'awaiting_human' : 'running'
  }
  if (phase === 'handed_off') {
    return isAwaitingHumanStatus(status) ? 'awaiting_human' : 'handed_off'
  }
  if (phase === 'idle') return 'running'
  if (status === 'complete') return 'success'
  if (status === 'cancelled') return 'cancelled'
  if (typeof status === 'string' && isAnalyzableFailure(status)) return 'failed'
  if (typeof status === 'string' && isTerminalStatus(status)) return 'other'
  return isAwaitingHumanStatus(status) ? 'awaiting_human' : 'other'
}

export interface OnboardingPostedReview {
  id?: string | null
  url?: string | null
  status?: string | null
}

export interface OnboardingChangeEvidence {
  changedFiles?: readonly string[] | null
  branchName?: string | null
  commitSha?: string | null
  worktreePath?: string | null
  postedReview?: OnboardingPostedReview | null
  prUrls?: readonly string[] | null
}

export interface ResolvedPostedReview {
  id: string | null
  url: string | null
  status: string | null
}

export interface ResolvedChangeFacts {
  observedPrUrls: string[]
  reportedPrUrls: string[]
  postedReview: ResolvedPostedReview | null
  changedFiles: string[]
  branchName: string | null
  commitSha: string | null
  worktreePath: string | null
  hasChangedFiles: boolean
  hasLocalChange: boolean
  hasObservedChange: boolean
  hasAny: boolean
}

function trimmedString(value: unknown): string | null {
  if (typeof value !== 'string') return null
  const trimmed = value.trim()
  return trimmed.length > 0 ? trimmed : null
}

export function normalizeHttpUrl(value: unknown): string | null {
  if (typeof value !== 'string') return null
  const trimmed = value.trim()
  if (!trimmed) return null
  try {
    const parsed = new URL(trimmed)
    if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') return null
    return trimmed
  } catch {
    return null
  }
}

function uniqueStrings(values: readonly unknown[] | null | undefined): string[] {
  const seen = new Set<string>()
  const result: string[] = []
  for (const value of values ?? []) {
    const trimmed = trimmedString(value)
    if (trimmed === null || seen.has(trimmed)) continue
    seen.add(trimmed)
    result.push(trimmed)
  }
  return result
}

function uniqueHttpUrls(values: readonly unknown[] | null | undefined): string[] {
  const seen = new Set<string>()
  const result: string[] = []
  for (const value of values ?? []) {
    const url = normalizeHttpUrl(value)
    if (url === null || seen.has(url)) continue
    seen.add(url)
    result.push(url)
  }
  return result
}

function resolvePostedReview(review: OnboardingPostedReview | null | undefined): ResolvedPostedReview | null {
  if (!review) return null
  const id = trimmedString(review.id)
  const url = normalizeHttpUrl(review.url)
  const status = trimmedString(review.status)
  if (id === null && url === null && status === null) return null
  return { id, url, status }
}

function reportedPrUrlsFromRun(run: RunRecord | null): string[] {
  const classification = run?.run_classification as Record<string, unknown> | null | undefined
  if (!classification) return []
  const raw = classification.delivered_pr_urls
  if (!Array.isArray(raw)) return []
  return uniqueHttpUrls(raw)
}

export function resolveChangeFacts(
  run: RunRecord | null,
  change: OnboardingChangeEvidence | null | undefined,
): ResolvedChangeFacts {
  const observedPrUrls = uniqueHttpUrls(change?.prUrls)
  const reportedPrUrls = reportedPrUrlsFromRun(run).filter(url => !observedPrUrls.includes(url))
  const postedReview = resolvePostedReview(change?.postedReview)
  const changedFiles = uniqueStrings(change?.changedFiles)
  const branchName = trimmedString(change?.branchName)
  const commitSha = trimmedString(change?.commitSha)
  const worktreePath = trimmedString(change?.worktreePath)
  const hasChangedFiles = changedFiles.length > 0
  const hasLocalChange = hasChangedFiles || branchName !== null || commitSha !== null || worktreePath !== null
  const hasObservedChange = (
    observedPrUrls.length > 0
    || postedReview !== null
    || hasLocalChange
  )
  return {
    observedPrUrls,
    reportedPrUrls,
    postedReview,
    changedFiles,
    branchName,
    commitSha,
    worktreePath,
    hasChangedFiles,
    hasLocalChange,
    hasObservedChange,
    hasAny: hasObservedChange || reportedPrUrls.length > 0,
  }
}

export function resolveLastSuccessfulStep(runIo: RunIo | null): string | null {
  const outputs = runIo?.outputs_json
  if (!outputs || typeof outputs !== 'object') return null
  const outputMap = outputs as Record<string, unknown>
  const labels = (runIo?.node_labels ?? {}) as Record<string, string>
  let fallback: string | null = null
  for (const [nodeId, label] of Object.entries(labels)) {
    if (!(nodeId in outputMap)) continue
    if (outputMap[nodeId] === null || outputMap[nodeId] === undefined) continue
    fallback = trimmedString(label) ?? nodeId
  }
  if (fallback !== null) return fallback
  const keys = Object.keys(outputMap)
  for (let index = keys.length - 1; index >= 0; index -= 1) {
    const key = keys[index]
    const value = outputMap[key]
    if (value === null || value === undefined) continue
    return trimmedString(labels[key]) ?? key
  }
  return null
}

export type OnboardingPrimaryAction =
  | { kind: 'pr'; url: string; reported: boolean }
  | { kind: 'review'; url: string }
  | { kind: 'change' }
  | { kind: 'run'; runId: string }

export function resolvePrimaryAction(
  state: OnboardingResultState,
  runId: string | null,
  change: ResolvedChangeFacts,
): OnboardingPrimaryAction | null {
  if (state === 'running' || state === 'awaiting_human' || state === 'failed') return null
  if (change.observedPrUrls.length > 0) {
    return { kind: 'pr', url: change.observedPrUrls[0], reported: false }
  }
  if (change.postedReview?.url) {
    return { kind: 'review', url: change.postedReview.url }
  }
  if (change.hasLocalChange) {
    return { kind: 'change' }
  }
  if (change.reportedPrUrls.length > 0) {
    return { kind: 'pr', url: change.reportedPrUrls[0], reported: true }
  }
  if (runId) {
    return { kind: 'run', runId }
  }
  return null
}

export interface SystemMapsAvailability {
  planLoaded: boolean
  featureEnabled: boolean
  devMode: boolean
  demoSession: boolean
  permissions: readonly string[]
}

export function isSystemMapsAvailable(input: SystemMapsAvailability): boolean {
  return input.planLoaded
    && input.featureEnabled
    && input.devMode
    && !input.demoSession
    && input.permissions.includes('system_maps.read')
}

export interface CheckSummary {
  total: number
  passed: number
  failed: number
}

export function summarizeChecks(
  checks: readonly { passed: boolean }[] | null | undefined,
): CheckSummary {
  const list = checks ?? []
  const passed = list.filter(check => check.passed).length
  return { total: list.length, passed, failed: list.length - passed }
}
