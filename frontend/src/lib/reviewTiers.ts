/**
 * The review tiers entry 2 routes a change between (FAR-2933 / FAR-2973).
 *
 * The vocabulary is owned by the backend (``TIER_ORDER`` in
 * ``farna.core.library.risk_tiered_review``) and travels as data: the library
 * entry's content declares the mapping step under ``tier_backend_mapping`` and
 * the install record stores the operator's binding. This module is the ONE
 * frontend copy of the tier list, so the install step and the install-detail
 * action cannot drift apart.
 */

export const REVIEW_TIERS = ['light', 'standard', 'deep'] as const

export type ReviewTier = (typeof REVIEW_TIERS)[number]

export type TierBackendMapping = Partial<Record<ReviewTier, string>>

/** True when the primitive's content declares the install-time mapping step. */
export function declaresTierBackendMapping(content: unknown): boolean {
  if (content === null || typeof content !== 'object' || Array.isArray(content)) return false
  const declared = (content as Record<string, unknown>).tier_backend_mapping
  return declared !== null && typeof declared === 'object' && !Array.isArray(declared)
}

/** The tiers *mapping* leaves unbound, in escalation order. */
export function unboundReviewTiers(mapping: TierBackendMapping | null | undefined): ReviewTier[] {
  if (!mapping) return [...REVIEW_TIERS]
  return REVIEW_TIERS.filter((tier) => {
    const bound = mapping[tier]
    return typeof bound !== 'string' || bound.trim().length === 0
  })
}

/**
 * A default SUGGESTION for the mapping: keep every binding the operator (or the
 * install) already made, and fill each unbound tier with the first available
 * backend. The operator can change any of them, and clearing one leaves it
 * unbound on purpose.
 *
 * This is deliberately not a capability heuristic. A model backend's ``tier``
 * field describes its supply maturity (native / preview / in_dev), not how
 * cheap or strong the model is, so matching it to a review tier would be a
 * guess dressed up as a recommendation.
 */
export function suggestTierBackendMapping(
  current: TierBackendMapping | null | undefined,
  backendIds: readonly string[],
): TierBackendMapping {
  const next: TierBackendMapping = { ...(current ?? {}) }
  const fallback = backendIds[0]
  if (!fallback) return next
  for (const tier of unboundReviewTiers(next)) {
    next[tier] = fallback
  }
  return next
}

/** A mapping safe to send: bound tiers only, no blank ids. */
export function toMappingPayload(mapping: TierBackendMapping | null | undefined): Record<string, string> {
  const payload: Record<string, string> = {}
  if (!mapping) return payload
  for (const tier of REVIEW_TIERS) {
    const bound = mapping[tier]
    if (typeof bound === 'string' && bound.trim().length > 0) payload[tier] = bound
  }
  return payload
}
