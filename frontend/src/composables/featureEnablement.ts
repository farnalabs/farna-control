/**
 * Shared feature enablement model (design note `feature-enablement.md`, FAR-3450).
 *
 * One rule computes a behaviour flag's enablement state from the plan payload.
 * The admin Features page uses it for its state chip and organisation control;
 * the sidebar uses the SAME rule to decide whether a feature-flagged route is
 * allowed and whether it is in the sidebar by default. Keeping the rule in one
 * place is what stops the two surfaces disagreeing about On vs Available vs
 * not allowed.
 */

/** The organisation's enablement position for one flag (L4). */
export type FlagPositionValue = 'off' | 'available' | 'on'

/** One flag's resolved enablement state across the licence/instance/org layers. */
export type FeatureState = 'on' | 'available' | 'off' | 'not_available' | 'not_licensed'

/** A stored personal sidebar preference for one feature flag. */
export type FeatureVisibilityValue = 'hide' | 'show'

/** A person's resolved preference; `none` means inherit the organisation default. */
export type FeatureVisibilityPreference = FeatureVisibilityValue | 'none'

export interface FeatureFlagStateInput {
  name: string
  currently_active: boolean
  source?: string | null
}

export interface FeatureEntitlementInput {
  granted: boolean
  flags: string[]
}

/** Narrow an untrusted position value to the three-value enum (else null). */
export function validFlagPosition(value: unknown): FlagPositionValue | null {
  if (value === 'off' || value === 'available' || value === 'on') return value
  return null
}

/**
 * The single enablement-state rule (extracted from the admin Features page's
 * `computeState` so the sidebar cannot copy a slightly different copy):
 * licence entitlement > instance kill > organisation position > flag default.
 */
export function computeFeatureState(
  flag: FeatureFlagStateInput,
  entitlements: FeatureEntitlementInput[],
  position: FlagPositionValue | null,
): FeatureState {
  const entitlement = entitlements.find(
    (item) => Array.isArray(item.flags) && item.flags.includes(flag.name),
  )
  if (entitlement && !entitlement.granted) return 'not_licensed'
  if (flag.source === 'instance' && !flag.currently_active) return 'not_available'
  if (position === 'off') return 'off'
  if (position === 'available') return 'available'
  if (position === 'on') return 'on'
  return flag.currently_active ? 'on' : 'off'
}

/** On and Available are allowed; Off, not available and not licensed are not. */
export function isFeatureAllowed(state: FeatureState): boolean {
  return state === 'on' || state === 'available'
}

/**
 * Personal sidebar visibility (L5): a feature is in the person's sidebar when
 * the feature is allowed AND either the person chose `show`, or they have no
 * preference and the effective organisation position is On (state `on`).
 *
 * A personal preference never widens access: a feature that is not allowed
 * stays hidden even when the person has a stored `show` preference.
 */
export function isFeatureVisibleInSidebar(
  state: FeatureState,
  preference: FeatureVisibilityPreference,
): boolean {
  if (!isFeatureAllowed(state)) return false
  if (preference === 'hide') return false
  if (preference === 'show') return true
  return state === 'on'
}
