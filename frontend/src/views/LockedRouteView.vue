<template>
  <div class="page-narrow" data-testid="locked-route">
    <PageHeader :title="heading" :subtitle="subtitle" data-testid="locked-route-header" />

    <!-- A commercial capability: an upgrade fixes it, so reuse the
         entitlement gate (the same lock Org Settings / My Profile / schema
         history show) rather than inventing a second lock pattern. FAR-2665:
         the gate is driven by the entitlement the router named, read from the
         plan payload's registry.

         FAR-3298: a FLAG lock reuses the same gate on the flag instead. The
         gate resolves the flag LIVE, so the page carries the instance /
         organisation / unknown wording the store derived, and a successful
         retry on the unknown state flips this card to "available" — the same
         way an upgrade flips the entitlement branch. -->
    <FeatureGate
      v-if="gateKind !== 'closed'"
      class="mt-6"
      :feature-name="gateKind === 'feature' ? featureFlagName : undefined"
      :required-entitlement="gateKind === 'entitlement' ? requiredEntitlement || undefined : undefined"
    >
      <!-- Reached when the licence now covers the capability (an upgrade
           landed and this page was reloaded, which refetches the plan), or
           when a retry resolved a feature flag that was unknown on arrival. -->
      <BaseCard
        padding="lg"
        class="text-center"
        data-testid="locked-route-available"
      >
        <p class="text-sm text-muted-foreground">
          {{ availableBody }}
        </p>
        <router-link
          v-if="fromPath"
          :to="fromPath"
          class="mt-3 inline-block text-sm font-semibold text-primary-text hover:underline"
          data-testid="locked-route-open"
        >
          {{ $t('views.LockedRoute.open_capability', { capability: capabilityLabel }) }}
        </router-link>
      </BaseCard>
    </FeatureGate>

    <!-- A role / instance-admin refusal: no purchase can fix it, so say who
         can and offer the way back rather than a plan upgrade. -->
    <BaseCard v-else padding="lg" class="mt-6" data-testid="locked-route-closed">
      <p class="text-sm text-muted-foreground">
        {{ refusalBody }}
      </p>
    </BaseCard>

    <!-- The way back belongs on every branch: a tier lock offers the upgrade
         CTA but still leaves the caller somewhere to go. -->
    <router-link
      to="/"
      class="mt-4 inline-block text-sm font-semibold text-primary-text hover:underline"
      data-testid="locked-route-dashboard"
    >
      {{ $t('views.LockedRoute.back_to_dashboard') }}
    </router-link>
  </div>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { useRoute } from 'vue-router'
import { useI18n } from 'vue-i18n'
import PageHeader from '../components/shared/PageHeader.vue'
import FeatureGate from '../components/FeatureGate.vue'
import BaseCard from '../components/ui/BaseCard.vue'
import { getNavGroups } from '../config/navigation'
import { usePlanStore } from '../stores/planStore'

/**
 * FAR-2664: the page a below-tier deep link lands on.
 *
 * The router guard (`lockedRouteFor`) and a view that knowingly links to a
 * capability the caller cannot reach both target this page with a query:
 *
 *   from         the page the caller was trying to open
 *   capability   the manifest breadcrumb for it (display fallback)
 *   entitlement  the capability it needs (commercial locks only)
 *   role         the role key(s) that would open it, comma-separated (FAR-2687,
 *                role locks only)
 *   flag         the behaviour flag the route is gated on (flag locks only)
 *   reason       'entitlement' (default) | 'role' | 'system_admin' |
 *                'feature_instance' | 'feature_organisation' | 'feature_unknown'
 *
 * Naming the capability is the point: "Costs requires the Cost governance
 * capability" tells the caller they hit a commercial gate, where the old
 * silent bounce to the Dashboard read as a broken application. A role refusal
 * names the role for the same reason (FAR-2687): "Your role cannot open Users"
 * alone does not tell them what to ask for.
 *
 * FAR-3298: a route gated on a behaviour flag used to bounce to the Dashboard
 * with no explanation at all, because a failed plan fetch and a disabled flag
 * were the same boolean. The flag reasons land here instead, and the gate
 * resolves the flag LIVE so the page names the state the store actually holds
 * (and offers a retry when the plan never resolved).
 */
const route = useRoute()
const { t } = useI18n()
const planStore = usePlanStore()

type LockedReason =
  | 'entitlement'
  | 'role'
  | 'system_admin'
  | 'feature_instance'
  | 'feature_organisation'
  | 'feature_unknown'

const reason = computed<LockedReason>(() => {
  const raw = route.query.reason
  if (raw === 'role' || raw === 'system_admin') return raw
  if (
    raw === 'feature_instance' ||
    raw === 'feature_organisation' ||
    raw === 'feature_unknown'
  ) {
    return raw
  }
  return 'entitlement'
})

const isFeatureLock = computed(() => reason.value.startsWith('feature_'))
const isEntitlementLock = computed(() => reason.value === 'entitlement')

/**
 * The flag named by the guard, or '' when absent/unusable. Restricted to the
 * flag-name vocabulary so a hand-written query cannot push arbitrary text into
 * the gate (or the page) — the value is only ever used to look a flag up.
 */
const featureFlagName = computed(() => {
  const raw = route.query.flag
  const value = typeof raw === 'string' ? raw : ''
  return /^[a-z0-9_]+$/.test(value) ? value : ''
})

/**
 * Which body the page renders. `closed` is the role / instance-admin refusal
 * (no purchase and no flag retry can change it); a feature lock without a
 * usable flag name also falls back to it rather than rendering an empty gate.
 */
const gateKind = computed<'feature' | 'entitlement' | 'closed'>(() => {
  if (isFeatureLock.value) return featureFlagName.value ? 'feature' : 'closed'
  return isEntitlementLock.value ? 'entitlement' : 'closed'
})

// A role refusal is fixable by the organisation; an instance-admin restriction
// is not, so the body must name the right person (FAR-2664 review).
//
// FAR-2687: a role refusal also names WHICH role would open the page, because
// "ask for the role that includes it" leaves the caller to guess. The role keys
// arrive comma-separated from the guard; an unknown key is shown verbatim
// rather than dropped, so a new manifest role still reads sensibly.
const ROLE_LABEL_KEYS: Record<string, string> = {
  admin: 'views.LockedRoute.role_admin',
  operator: 'views.LockedRoute.role_operator',
  runner: 'views.LockedRoute.role_runner',
  viewer: 'views.LockedRoute.role_viewer',
}

const requiredRoleLabels = computed(() => {
  const raw = route.query.role
  const value = typeof raw === 'string' ? raw : ''
  const keys = value
    .split(',')
    .map((role) => role.trim())
    .filter(Boolean)
  return keys.map((role) => {
    const labelKey = ROLE_LABEL_KEYS[role]
    return labelKey ? t(labelKey) : role
  })
})

const refusalBody = computed(() => {
  // A feature lock with no usable flag name cannot render a gate, so the card
  // says what the page subtitle says rather than borrowing the role wording.
  if (isFeatureLock.value) return subtitle.value
  if (reason.value === 'system_admin') return t('views.LockedRoute.system_admin_body')
  const roles = requiredRoleLabels.value
  if (reason.value === 'role' && roles.length === 1) {
    return t('views.LockedRoute.role_body_required', { roles: roles[0] })
  }
  if (reason.value === 'role' && roles.length > 1) {
    return t('views.LockedRoute.role_body_required_any', { roles: roles.join(', ') })
  }
  return t('views.LockedRoute.role_body')
})

/**
 * Only an in-app absolute path is a safe navigation target. `//host` is a
 * protocol-relative URL, a leading backslash is normalised to one by browsers,
 * and a tab/newline inside a URL is stripped before parsing (`/\t/evil` would
 * become `//evil`), so all of those are refused. An empty value simply hides
 * the "open" affordance.
 */
const SAFE_IN_APP_PATH = /^\/(?![/\\])[^\s\\]*$/

const fromPath = computed(() => {
  const raw = route.query.from
  const value = typeof raw === 'string' ? raw : ''
  return SAFE_IN_APP_PATH.test(value) ? value : ''
})

const requiredEntitlement = computed(() => {
  const raw = route.query.entitlement
  return typeof raw === 'string' ? raw : ''
})

/**
 * Whether the gate is now OPEN, read LIVE from the store the FeatureGate body
 * itself reads. The header must follow this, not the static `reason` query:
 * otherwise a successful `feature_unknown` retry (or reloading the locked URL
 * once the flag is on) flips the body to "available" while the H1 still reads
 * "not available right now" and the subtitle still blames an unloadable plan.
 * A bare entitlement lock that names no entitlement stays on the unknown
 * wording so the page still says what the manifest could not provide.
 */
const gateOpen = computed(() => {
  if (gateKind.value === 'feature') return planStore.featureEnabled(featureFlagName.value)
  if (gateKind.value === 'entitlement') {
    return requiredEntitlement.value !== '' && planStore.hasEntitlement(requiredEntitlement.value)
  }
  return false
})

const entitlementLabel = computed(() =>
  requiredEntitlement.value
    ? planStore.getEntitlementLabel(requiredEntitlement.value)
    : '',
)

/**
 * The capability in the caller's terms: the translated sidebar label for the
 * attempted page (the name they clicked in the nav), else the manifest
 * breadcrumb the guard passed, else a generic noun.
 */
const capabilityLabel = computed(() => {
  const sourcePath = fromPath.value.split(/[?#]/, 1)[0]
  if (sourcePath) {
    const item = getNavGroups()
      .flatMap((group) => group.items)
      .find((navItem) => navItem.to === sourcePath)
    if (item) return t(item.labelKey)
  }
  const raw = route.query.capability
  if (typeof raw === 'string' && raw) return raw
  return t('views.LockedRoute.this_page')
})

/**
 * What the "now available" card says once the gate opens. A licence that was
 * upgraded covers the capability; a FLAG that resolved after a retry does not
 * change the licence at all, so it must not claim that it did.
 */
const availableBody = computed(() =>
  gateKind.value === 'feature'
    ? t('views.LockedRoute.feature_available_body', { capability: capabilityLabel.value })
    : t('views.LockedRoute.available_body', { capability: capabilityLabel.value }),
)

const heading = computed(() => {
  if (gateOpen.value) {
    return t('views.LockedRoute.available_heading', { capability: capabilityLabel.value })
  }
  if (reason.value === 'role') {
    return t('views.LockedRoute.role_heading', { capability: capabilityLabel.value })
  }
  if (reason.value === 'system_admin') {
    return t('views.LockedRoute.system_admin_heading', { capability: capabilityLabel.value })
  }
  if (reason.value === 'feature_instance') {
    return t('views.LockedRoute.feature_instance_heading', { capability: capabilityLabel.value })
  }
  if (reason.value === 'feature_organisation') {
    return t('views.LockedRoute.feature_organisation_heading', { capability: capabilityLabel.value })
  }
  if (reason.value === 'feature_unknown') {
    return t('views.LockedRoute.feature_unknown_heading', { capability: capabilityLabel.value })
  }
  if (!entitlementLabel.value) {
    return t('views.LockedRoute.entitlement_heading_unknown', { capability: capabilityLabel.value })
  }
  return t('views.LockedRoute.entitlement_heading', {
    capability: capabilityLabel.value,
    entitlement: entitlementLabel.value,
  })
})

const subtitle = computed(() => {
  if (gateOpen.value) return t('views.LockedRoute.available_subtitle')
  if (reason.value === 'role') return t('views.LockedRoute.role_subtitle')
  if (reason.value === 'system_admin') return t('views.LockedRoute.system_admin_subtitle')
  if (reason.value === 'feature_instance') return t('views.LockedRoute.feature_instance_subtitle')
  if (reason.value === 'feature_organisation') {
    return t('views.LockedRoute.feature_organisation_subtitle')
  }
  if (reason.value === 'feature_unknown') return t('views.LockedRoute.feature_unknown_subtitle')
  if (!entitlementLabel.value) return t('views.LockedRoute.entitlement_subtitle_unknown')
  return t('views.LockedRoute.entitlement_subtitle', { entitlement: entitlementLabel.value })
})
</script>
