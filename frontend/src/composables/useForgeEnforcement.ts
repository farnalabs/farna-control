import { computed } from 'vue'
import type { ComputedRef } from 'vue'

/**
 * FAR-2916 / FAR-2917 — surface enforced-versus-advisory for the required forge
 * check.
 *
 * `query("branch_protection")` and a publish result that carries `branch` both
 * expose an `enforcement` block (`{context, branch, connector_type, protected,
 * status_checks_required, enforced, state, reason, ...}`). A published status
 * that is not marked required blocks nothing, so the run detail view must show
 * the block loud enough that an operator cannot mistake "published" for
 * "gating merges".
 *
 * The reason is the source of truth, never the boolean: `required_by_app_only`
 * and `protection_unreadable` are distinct states from `advisory` because each
 * has a different cause and a different fix. Only a plain `required` reason is
 * `enforced`; every advisory reason shares the same cause (the check is not
 * required on the merge target branch), but the remediation is forge-specific:
 * GitHub and the self-hosted Gitea/Forgejo forges gate merges on a required
 * plain status check, while GitLab gates External Status Checks and does not
 * block merges on a plain commit status at all.
 *
 * The record carries `connector_type` (`"github"`, `"gitea"`, `"forgejo"`,
 * `"gitlab"`). Stored outputs from before FAR-2917 were GitHub-only and may
 * omit it, so an absent (or unrecognised) connector type keeps the GitHub copy.
 */

/** The commit-status context Farna Control publishes and requires. */
export const FORGE_ENFORCEMENT_CONTEXT = 'farna-control/verdict'

/** Every `reason` the connector can report for one required-check read. */
export type ForgeEnforcementReason =
  | 'required'
  | 'not_required'
  | 'status_checks_not_required'
  | 'branch_not_protected'
  | 'required_by_app_only'
  | 'protection_unreadable'

/** Every state the run surface can display for the verdict check. */
export type ForgeEnforcementState = 'enforced' | 'advisory' | 'app_pinned' | 'unreadable'

/**
 * The forge a record came from, normalised for copy selection.
 *
 * `unknown` is an explicit connector type this slice does not recognise; it
 * renders the same legacy GitHub copy as an absent value, so the surface never
 * invents guidance for a forge it does not know.
 */
export type ForgeConnectorType = 'github' | 'gitea' | 'forgejo' | 'gitlab' | 'unknown'

/** The connector's enforcement block, narrowed to the fields this surface reads. */
export interface ForgeEnforcementBlock {
  context: string
  branch?: string | null
  connector_type?: string | null
  enforced: boolean
  state?: string | null
  reason: string
}

/** One rendered state: its label, plain-word reason and remediation keys. */
export interface ForgeEnforcementDisplay {
  state: ForgeEnforcementState
  reason: ForgeEnforcementReason
  context: string
  branch: string | null
  connectorType: ForgeConnectorType
  variant: 'success' | 'warning' | 'danger'
  titleKey: string
  reasonKey: string
  remediationKey: string | null
}

/** The advisory reasons; every one shares its cause and forge remediation. */
type AdvisoryReason = Exclude<
  ForgeEnforcementReason,
  'required' | 'required_by_app_only' | 'protection_unreadable'
>

/**
 * The locale keys that vary by forge. The shared title and reason keys (the
 * enforced, advisory and unreadable states) are forge-neutral and live in the
 * resolver below.
 */
interface ForgeCopy {
  advisoryRemediationKey: string
  appPinnedTitleKey: string
  appPinnedReasonKey: string
  appPinnedRemediationKey: string
  unreadableRemediationKey: string
}

const GITHUB_COPY: ForgeCopy = {
  advisoryRemediationKey: 'views.RunDetailView.forge_enforcement.remediation_advisory',
  appPinnedTitleKey: 'views.RunDetailView.forge_enforcement.app_pinned_title',
  appPinnedReasonKey: 'views.RunDetailView.forge_enforcement.reason_app_pinned',
  appPinnedRemediationKey: 'views.RunDetailView.forge_enforcement.remediation_app_pinned',
  unreadableRemediationKey: 'views.RunDetailView.forge_enforcement.remediation_unreadable',
}

/**
 * Gitea and Forgejo share the Gitea-compatible API and semantics, so they
 * differ only in the forge name their advisory remediation mentions.
 */
function selfHostedCopy(advisoryRemediationKey: string): ForgeCopy {
  return {
    advisoryRemediationKey,
    appPinnedTitleKey: 'views.RunDetailView.forge_enforcement.app_pinned_title_generic',
    appPinnedReasonKey: 'views.RunDetailView.forge_enforcement.reason_app_pinned_generic',
    appPinnedRemediationKey: 'views.RunDetailView.forge_enforcement.remediation_app_pinned_generic',
    unreadableRemediationKey: 'views.RunDetailView.forge_enforcement.remediation_unreadable_generic',
  }
}

const FORGE_COPY: Record<ForgeConnectorType, ForgeCopy> = {
  github: GITHUB_COPY,
  // An unrecognised connector type keeps the legacy GitHub copy.
  unknown: GITHUB_COPY,
  gitea: selfHostedCopy('views.RunDetailView.forge_enforcement.remediation_advisory_gitea'),
  forgejo: selfHostedCopy('views.RunDetailView.forge_enforcement.remediation_advisory_forgejo'),
  gitlab: {
    advisoryRemediationKey: 'views.RunDetailView.forge_enforcement.remediation_advisory_gitlab',
    appPinnedTitleKey: 'views.RunDetailView.forge_enforcement.app_pinned_title_gitlab',
    appPinnedReasonKey: 'views.RunDetailView.forge_enforcement.reason_app_pinned_gitlab',
    appPinnedRemediationKey: 'views.RunDetailView.forge_enforcement.remediation_app_pinned_gitlab',
    unreadableRemediationKey: 'views.RunDetailView.forge_enforcement.remediation_unreadable_gitlab',
  },
}

const REASON_BASE: Record<
  ForgeEnforcementReason,
  { state: ForgeEnforcementState; variant: ForgeEnforcementDisplay['variant'] }
> = {
  required: { state: 'enforced', variant: 'success' },
  not_required: { state: 'advisory', variant: 'warning' },
  status_checks_not_required: { state: 'advisory', variant: 'warning' },
  branch_not_protected: { state: 'advisory', variant: 'warning' },
  required_by_app_only: { state: 'app_pinned', variant: 'warning' },
  protection_unreadable: { state: 'unreadable', variant: 'danger' },
}

const ADVISORY_REASON_KEYS: Record<AdvisoryReason, string> = {
  not_required: 'views.RunDetailView.forge_enforcement.reason_not_required',
  status_checks_not_required: 'views.RunDetailView.forge_enforcement.reason_status_checks_not_required',
  branch_not_protected: 'views.RunDetailView.forge_enforcement.reason_branch_not_protected',
}

/**
 * Resolve the title, reason and remediation keys for one reason and forge.
 *
 * `required` never has a remediation; `required_by_app_only` and
 * `protection_unreadable` each select a forge-specific triple/string; every
 * advisory reason shares its title and forge remediation and differs only in
 * its reason sentence.
 */
function resolveKeys(
  reason: ForgeEnforcementReason,
  copy: ForgeCopy,
): Pick<ForgeEnforcementDisplay, 'titleKey' | 'reasonKey' | 'remediationKey'> {
  if (reason === 'required') {
    return {
      titleKey: 'views.RunDetailView.forge_enforcement.enforced_title',
      reasonKey: 'views.RunDetailView.forge_enforcement.enforced_reason',
      remediationKey: null,
    }
  }
  if (reason === 'required_by_app_only') {
    return {
      titleKey: copy.appPinnedTitleKey,
      reasonKey: copy.appPinnedReasonKey,
      remediationKey: copy.appPinnedRemediationKey,
    }
  }
  if (reason === 'protection_unreadable') {
    return {
      titleKey: 'views.RunDetailView.forge_enforcement.unreadable_title',
      reasonKey: 'views.RunDetailView.forge_enforcement.reason_unreadable',
      remediationKey: copy.unreadableRemediationKey,
    }
  }
  return {
    titleKey: 'views.RunDetailView.forge_enforcement.advisory_title',
    reasonKey: ADVISORY_REASON_KEYS[reason],
    remediationKey: copy.advisoryRemediationKey,
  }
}

/**
 * Normalise a block's `connector_type` to the copy family it selects.
 *
 * An absent or blank value is a record stored before FAR-2917, when only the
 * GitHub connector emitted enforcement blocks, so it normalises to `github`.
 * A value this slice does not recognise normalises to `unknown`, which selects
 * the same legacy GitHub copy.
 */
export function normalizeForgeConnectorType(value: unknown): ForgeConnectorType {
  if (typeof value !== 'string') return 'github'
  switch (value.trim().toLowerCase()) {
    case '':
    case 'github':
      return 'github'
    case 'gitea':
      return 'gitea'
    case 'forgejo':
      return 'forgejo'
    case 'gitlab':
      return 'gitlab'
    default:
      return 'unknown'
  }
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

/** True when *value* is the connector's enforcement block (not a verdict `check`). */
export function isForgeEnforcementBlock(value: unknown): value is ForgeEnforcementBlock {
  if (!isRecord(value)) return false
  return typeof value.context === 'string'
    && typeof value.reason === 'string'
    && typeof value.enforced === 'boolean'
}

function findInNodeOutput(value: unknown): ForgeEnforcementBlock | null {
  if (isForgeEnforcementBlock(value)) return value
  if (!isRecord(value)) return null
  // Publish result: {check: {...}, enforcement: {...}}.
  if (isForgeEnforcementBlock(value.enforcement)) return value.enforcement
  // Query result: {records: [{context, enforced, reason, ...}], ...}.
  if (Array.isArray(value.records)) {
    const record = value.records.find(isForgeEnforcementBlock)
    if (record !== undefined) return record
  }
  // Legacy mixed envelope: the meaningful return lives under `output`.
  return findInNodeOutput(value.output)
}

/**
 * The first enforcement block carried by a run's `outputs_json`.
 *
 * Scans every node output (and the known result shapes) so it does not depend
 * on which node produced the read: the enforcement query node and every publish
 * node that supplied `branch` carry the same block. Returns `null` when the run
 * touched no forge enforcement read.
 */
export function findForgeEnforcement(outputsJson: unknown): ForgeEnforcementBlock | null {
  if (!isRecord(outputsJson)) return null
  for (const nodeOutput of Object.values(outputsJson)) {
    const block = findInNodeOutput(nodeOutput)
    if (block !== null) return block
  }
  return null
}

function isForgeEnforcementReason(value: string): value is ForgeEnforcementReason {
  return Object.hasOwn(REASON_BASE, value)
}

/**
 * Map a connector enforcement block to the state the run surface displays.
 *
 * An unrecognised reason returns `null` rather than guessing a state: showing
 * "advisory" for a reason this slice does not know would claim more than the
 * connector said.
 */
export function mapForgeEnforcement(
  block: ForgeEnforcementBlock | null | undefined,
): ForgeEnforcementDisplay | null {
  if (block === null || block === undefined) return null
  if (!isForgeEnforcementReason(block.reason)) return null
  const base = REASON_BASE[block.reason]
  const connectorType = normalizeForgeConnectorType(block.connector_type)
  const keys = resolveKeys(block.reason, FORGE_COPY[connectorType])
  const branch = typeof block.branch === 'string' && block.branch.length > 0 ? block.branch : null
  return {
    state: base.state,
    reason: block.reason,
    context: block.context,
    branch,
    connectorType,
    variant: base.variant,
    ...keys,
  }
}

/** Reactive convenience for a view: the displayed state of a run's enforcement read. */
export function useForgeEnforcement(outputsJson: () => unknown): ComputedRef<ForgeEnforcementDisplay | null> {
  return computed(() => mapForgeEnforcement(findForgeEnforcement(outputsJson())))
}
