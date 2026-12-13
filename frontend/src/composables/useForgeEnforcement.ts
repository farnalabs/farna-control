import { computed } from 'vue'
import type { ComputedRef } from 'vue'

/**
 * FAR-2916 — surface enforced-versus-advisory for the required forge check.
 *
 * `query("branch_protection")` and a publish result that carries `branch` both
 * expose an `enforcement` block (`{context, branch, protected,
 * status_checks_required, enforced, state, reason, ...}`). A published status
 * that is not marked required blocks nothing, so the run detail view must show
 * the block loud enough that an operator cannot mistake "published" for
 * "gating merges".
 *
 * The reason is the source of truth, never the boolean: `required_by_app_only`
 * and `protection_unreadable` are distinct states from `advisory` because each
 * has a different cause and a different fix. Only a plain `required` reason is
 * `enforced`; every advisory reason shares the same remediation (mark the
 * context required on the merge target branch, and stop admins bypassing it).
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

/** The connector's enforcement block, narrowed to the fields this surface reads. */
export interface ForgeEnforcementBlock {
  context: string
  branch?: string | null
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
  variant: 'success' | 'warning' | 'danger'
  titleKey: string
  reasonKey: string
  remediationKey: string | null
}

const REASON_DISPLAY: Record<
  ForgeEnforcementReason,
  {
    state: ForgeEnforcementState
    variant: ForgeEnforcementDisplay['variant']
    titleKey: string
    reasonKey: string
    remediationKey: string | null
  }
> = {
  required: {
    state: 'enforced',
    variant: 'success',
    titleKey: 'views.RunDetailView.forge_enforcement.enforced_title',
    reasonKey: 'views.RunDetailView.forge_enforcement.enforced_reason',
    remediationKey: null,
  },
  not_required: {
    state: 'advisory',
    variant: 'warning',
    titleKey: 'views.RunDetailView.forge_enforcement.advisory_title',
    reasonKey: 'views.RunDetailView.forge_enforcement.reason_not_required',
    remediationKey: 'views.RunDetailView.forge_enforcement.remediation_advisory',
  },
  status_checks_not_required: {
    state: 'advisory',
    variant: 'warning',
    titleKey: 'views.RunDetailView.forge_enforcement.advisory_title',
    reasonKey: 'views.RunDetailView.forge_enforcement.reason_status_checks_not_required',
    remediationKey: 'views.RunDetailView.forge_enforcement.remediation_advisory',
  },
  branch_not_protected: {
    state: 'advisory',
    variant: 'warning',
    titleKey: 'views.RunDetailView.forge_enforcement.advisory_title',
    reasonKey: 'views.RunDetailView.forge_enforcement.reason_branch_not_protected',
    remediationKey: 'views.RunDetailView.forge_enforcement.remediation_advisory',
  },
  required_by_app_only: {
    state: 'app_pinned',
    variant: 'warning',
    titleKey: 'views.RunDetailView.forge_enforcement.app_pinned_title',
    reasonKey: 'views.RunDetailView.forge_enforcement.reason_app_pinned',
    remediationKey: 'views.RunDetailView.forge_enforcement.remediation_app_pinned',
  },
  protection_unreadable: {
    state: 'unreadable',
    variant: 'danger',
    titleKey: 'views.RunDetailView.forge_enforcement.unreadable_title',
    reasonKey: 'views.RunDetailView.forge_enforcement.reason_unreadable',
    remediationKey: 'views.RunDetailView.forge_enforcement.remediation_unreadable',
  },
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
  return Object.prototype.hasOwnProperty.call(REASON_DISPLAY, value)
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
  const display = REASON_DISPLAY[block.reason]
  const branch = typeof block.branch === 'string' && block.branch.length > 0 ? block.branch : null
  return {
    state: display.state,
    reason: block.reason,
    context: block.context,
    branch,
    variant: display.variant,
    titleKey: display.titleKey,
    reasonKey: display.reasonKey,
    remediationKey: display.remediationKey,
  }
}

/** Reactive convenience for a view: the displayed state of a run's enforcement read. */
export function useForgeEnforcement(outputsJson: () => unknown): ComputedRef<ForgeEnforcementDisplay | null> {
  return computed(() => mapForgeEnforcement(findForgeEnforcement(outputsJson())))
}
