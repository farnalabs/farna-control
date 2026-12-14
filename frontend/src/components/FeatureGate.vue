<template>
  <div class="relative" :data-testid="`feature-gate-${gateUid}`">
    <slot v-if="enabled" />

    <div
      v-else-if="showDisabled"
      class="relative min-h-[300px]"
      :data-testid="`feature-gate-disabled-${gateUid}`"
    >
      <div class="pointer-events-none select-none opacity-40">
        <slot />
      </div>
      <div class="absolute inset-0 flex items-start justify-center pt-8">
        <div
          class="mx-4 rounded-lg border border-warning/30 bg-background/95 p-4 text-center shadow-lg backdrop-blur-sm"
        >
          <p
            class="text-sm font-medium text-warning-text"
            :data-testid="`feature-gate-title-${gateUid}`"
            aria-live="polite"
          >
            {{ gateTitle }}
          </p>
          <p class="mt-1 text-xs text-muted-foreground">{{ gateBody }}</p>
          <!-- No pricing link for a pure behaviour flag (FAR-1283): no
               entitlement covers it, so no plan upgrade can enable it and a
               "View Plans" call to action would send the operator somewhere
               that cannot fix the flag. FAR-2665: this is now derived from the
               plan payload's entitlement registry, not a per-view tier prop.
               FAR-3298: the link points at the PUBLIC pricing page — the old
               in-app /settings/license target was opened in a new tab and
               bounced an administrator who could not reach it. -->
          <a
            v-if="lockReason === 'licence'"
            :href="pricingUrl"
            target="_blank"
            rel="noopener noreferrer"
            class="mt-2 inline-block text-xs font-semibold text-primary-text hover:underline"
          >
            {{ $t('components.FeatureGate.view_plans') }}
          </a>
          <Button
            v-if="lockReason === 'unknown'"
            class="mt-2"
            size="small"
            :label="$t('components.FeatureGate.retry')"
            :disabled="planStore.isLoading"
            :data-testid="`feature-gate-retry-${gateUid}`"
            @click="retry"
          />
          <slot name="locked" :tooltip="gateBody" />
        </div>
      </div>
    </div>

    <div
      v-else
      class="flex items-center justify-center py-16"
      :data-testid="`feature-gate-lock-${gateUid}`"
    >
      <div class="text-center space-y-4">
        <LockIcon :locked="true" :tooltip="gateBody" />
        <div aria-live="polite">
          <h3 class="text-lg font-semibold" :data-testid="`feature-gate-title-${gateUid}`">{{ gateTitle }}</h3>
          <p class="text-sm text-muted-foreground">{{ gateBody }}</p>
        </div>
        <Button
          v-if="lockReason === 'licence'"
          as="a"
          :href="pricingUrl"
          target="_blank"
          rel="noopener noreferrer"
          class="border-primary/30 hover:border-primary/60"
        >
          {{ $t('components.FeatureGate.view_plans') }}
        </Button>
        <Button
          v-if="lockReason === 'unknown'"
          :label="$t('components.FeatureGate.retry')"
          :disabled="planStore.isLoading"
          :data-testid="`feature-gate-retry-${gateUid}`"
          @click="retry"
        />
        <slot name="locked" :tooltip="gateBody" />
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, useId } from "vue";
import Button from 'primevue/button'
import { useI18n } from "vue-i18n";
import { usePlanStore } from "../stores/planStore";
import { PRICING_URL } from "../lib/pricing";
import LockIcon from "./LockIcon.vue";

const { t } = useI18n();

const props = withDefaults(defineProps<{
  /**
   * The behaviour flag to gate. FAR-2665: a flag is behaviour only — when the
   * plan payload maps it to an entitlement, the lock copy becomes the
   * commercial one; otherwise it is a flag an administrator disabled.
   */
  featureName?: string;
  /**
   * Gate on a commercial entitlement directly. Used where there is no single
   * flag for the capability (the locked page naming a route's entitlement).
   */
  requiredEntitlement?: string;
  showDisabled?: boolean;
  /**
   * Where "View Plans" sends the caller. FAR-3298: the PUBLIC pricing page —
   * the previous default pointed at the in-app /settings/license route, which
   * is itself entitlement- and permission-gated, so an administrator without
   * it was sent to a page they could not open (in a new tab).
   */
  pricingUrl?: string;
}>(), {
  pricingUrl: PRICING_URL,
});

const planStore = usePlanStore();

// FAR-2714: a page can render several gates (e.g. /governance wraps each level
// in one), so the gate root needs a per-instance id. FAR-2719: the
// disabled/lock/title markers carry the same per-instance suffix too, otherwise
// two gates in different states on one page collide and break Playwright
// strict-mode getByTestId (e.g. two title nodes, one per gate). The FAR-3298
// retry marker follows the same rule.
const gateUid = useId();

const enabled = computed(() => {
  if (props.featureName) return planStore.featureEnabled(props.featureName);
  if (props.requiredEntitlement) return planStore.hasEntitlement(props.requiredEntitlement);
  return true;
});

// FAR-1283 + FAR-2665: the lock copy is decided by the ENTITLEMENT registry in
// the plan payload, not by a static per-view tier prop. A capability the
// licence does not grant gets the upgrade wording and the View Plans link; a
// behaviour flag the org switched off is available on this plan, so saying
// "Team Feature" would be false and a purchase could not change the answer.
const entitlementKey = computed(() => {
  if (props.requiredEntitlement) return props.requiredEntitlement;
  if (props.featureName) return planStore.entitlementForFlag(props.featureName);
  return null;
});

// A commercial lock is only truthful when the licence does NOT grant the
// capability. When it IS granted but the operator kill switch has switched the
// implementing flag off, no purchase can fix it, so the behaviour copy is the
// correct one (FAR-1283 + FAR-2665). Keying on the entitlement mapping alone
// would offer "View Plans" for a capability the org already owns.
const isCommercialGate = computed(
  () => entitlementKey.value !== null && !planStore.hasEntitlement(entitlementKey.value),
);

/**
 * Why this gate is closed — the copy and the call to action follow
 * from it, so the three lock states can never show one another's wording:
 *
 * - `licence`      the plan does not include the capability (upgrade fixes it)
 * - `instance`     off with no org override recorded — the instance kill
 *                  switch, a default-OFF flag, or (for a caller who never
 *                  loaded overrides) an org disable. The SPA cannot tell these
 *                  apart, so the copy asks an ADMINISTRATOR generically rather
 *                  than sending the caller to a system administrator who may
 *                  not be able to help.
 * - `organisation` disabled by this organisation's own override
 * - `unknown`      the plan never resolved — offer a RETRY, never a redirect,
 *                  because nothing can be said about the flag yet
 */
type LockReason = 'licence' | 'instance' | 'organisation' | 'unknown';

const lockReason = computed<LockReason | null>(() => {
  if (enabled.value) return null;
  if (isCommercialGate.value) return 'licence';
  if (!props.featureName) return 'licence';
  switch (planStore.resolveFeatureFlag(props.featureName).reason) {
    case 'unknown':
      return 'unknown';
    case 'disabled-by-organisation':
      return 'organisation';
    default:
      return 'instance';
  }
});

const gateTitle = computed(() => {
  switch (lockReason.value) {
    case 'instance':
      return t("components.FeatureGate.disabled_by_instance_title");
    case 'organisation':
      return t("components.FeatureGate.disabled_for_organisation_title");
    case 'unknown':
      return t("components.FeatureGate.unknown_title");
    default:
      return t("components.FeatureGate.team_feature");
  }
});

const gateBody = computed(() => {
  switch (lockReason.value) {
    case 'instance':
      return t("components.FeatureGate.disabled_by_instance");
    case 'organisation':
      return t("components.FeatureGate.disabled_for_your_organisation");
    case 'unknown':
      return t("components.FeatureGate.unknown_body");
    default: {
      // FAR-3298 review: the View Plans CTA already links to the pricing page,
      // so the raw public URL does not belong in visible body copy (it read as
      // a copy regression from the previous short in-app path).
      const label = planStore.getEntitlementLabel(entitlementKey.value as string);
      return `${t("components.FeatureGate.available_on_higher_plan_tier")} — ${label}`;
    }
  }
});

/**
 * Re-run the plan read behind an `unknown` gate. `fetchPlan` never rejects and
 * re-reads BOTH sources the gate depends on (the plan payload's flags and
 * entitlements, plus the tier catalogue), so a retry cannot leave the gate
 * half-resolved.
 */
async function retry(): Promise<void> {
  await planStore.fetchPlan();
}
</script>
