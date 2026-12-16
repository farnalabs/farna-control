<template>
  <div class="page-wide">
    <PageHeader
      :title="$t('views.AdminFeaturesView.title')"
      :subtitle="$t('views.AdminFeaturesView.subtitle')"
    >
      <div class="flex flex-col gap-3 sm:flex-row sm:items-end">
        <div class="min-w-0 flex-1">
          <SearchInput
            v-model="searchQuery"
            :placeholder="$t('views.AdminFeaturesView.search_placeholder')"
            :aria-label="$t('views.AdminFeaturesView.search_label')"
            data-testid="features-search"
          />
        </div>
        <div class="w-full sm:w-56">
          <label for="features-state-filter" class="mb-1.5 block text-xs font-medium text-muted-foreground">
            {{ $t('views.AdminFeaturesView.state_filter_label') }}
          </label>
          <select
            id="features-state-filter"
            v-model="stateFilter"
            class="w-full rounded-lg border border-input bg-background px-3 py-2 text-sm text-foreground focus:outline-none focus:ring-2 focus:ring-ring"
            data-testid="features-state-filter"
          >
            <option v-for="option in STATE_FILTERS" :key="option.value" :value="option.value">
              {{ $t(option.labelKey) }}
            </option>
          </select>
        </div>
      </div>

      <div v-if="isSystemAdmin" class="mt-3">
        <Disclosure
          v-model:open="advancedOpen"
          class="flex flex-col items-start gap-0.5 rounded-lg border border-input bg-background px-3 py-2 text-left text-sm font-medium text-foreground hover:bg-muted/40 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          data-testid="features-advanced-toggle"
        >
          <template #label>
            <span class="flex flex-col items-start text-left">
              <span class="text-sm font-medium">{{ $t('views.AdminFeaturesView.advanced_settings') }}</span>
              <span class="text-xs font-normal text-muted-foreground">
                {{ $t('views.AdminFeaturesView.advanced_contents') }}
                <span v-if="!advancedOpen && devModeEnabled" data-testid="features-dev-mode-marker">
                  · {{ $t('views.AdminFeaturesView.advanced_set') }}
                </span>
              </span>
            </span>
          </template>
          <div class="mt-3 w-full border-t border-border pt-3" data-testid="features-advanced-panel">
            <div class="flex flex-wrap items-center justify-between gap-3 py-2">
              <div>
                <p class="text-sm font-medium">{{ $t('views.AdminFeaturesView.developer_mode') }}</p>
                <p class="text-xs text-muted-foreground">{{ $t('views.AdminFeaturesView.developer_mode_description') }}</p>
              </div>
              <ToggleSwitch
                :checked="devModeEnabled"
                :disabled="devModeSaving"
                :toggling="devModeSaving"
                :label="$t('views.AdminFeaturesView.developer_mode')"
                data-testid="developer-mode-toggle"
                @toggle="toggleDevMode"
              />
            </div>
            <ErrorAlert
              v-if="devModeError"
              compact
              class="mt-2"
              :message="devModeError"
              :on-retry="retryDevMode"
              data-testid="features-dev-mode-error"
            />
            <p class="mt-2 text-xs text-muted-foreground">
              {{ $t('views.AdminFeaturesView.instance_availability_hint') }}
            </p>
          </div>
        </Disclosure>
      </div>
    </PageHeader>

    <div
      v-if="loading"
      class="mt-6 space-y-3"
      data-testid="features-loading"
      aria-busy="true"
    >
      <p class="sr-only">{{ $t('views.AdminFeaturesView.loading') }}</p>
      <CardSkeleton v-for="i in 5" :key="i" :lines="3" />
    </div>

    <ErrorAlert
      v-else-if="loadError"
      class="mt-6"
      :message="loadError"
      :on-retry="loadFeatures"
      data-testid="features-load-error"
    />

    <template v-else>
      <ErrorAlert
        v-if="orgListError"
        compact
        class="mt-4"
        :message="orgListError"
        :on-retry="loadFeatures"
        data-testid="features-org-load-error"
      />

      <p
        v-if="saveError"
        class="mt-4 text-sm text-destructive-text"
        role="alert"
        data-testid="features-save-error"
      >{{ saveError }}</p>
      <output
        v-else-if="saveMessage"
        class="mt-4 block text-sm text-success-text"
        aria-live="polite"
        data-testid="features-save-status"
      >{{ saveMessage }}</output>

      <BaseCard v-if="isSystemAdmin" class="mt-6" data-testid="assistant-capability-card">
        <div>
          <h2 class="text-base font-medium">{{ $t('views.AdminFeaturesView.assistant_access_title') }}</h2>
          <p class="mt-1 text-sm text-muted-foreground">
            {{ $t('views.AdminFeaturesView.assistant_access_description') }}
          </p>
        </div>
        <p
          v-if="assistantCapabilityLoading"
          class="mt-3 text-sm text-muted-foreground"
          data-testid="assistant-capability-loading"
        >
          {{ $t('views.AdminFeaturesView.assistant_capability_loading') }}
        </p>
        <ErrorAlert
          v-else-if="assistantCapabilityError"
          compact
          class="mt-3"
          :message="assistantCapabilityError"
          :on-retry="loadAssistantCapability"
          data-testid="assistant-capability-load-error"
        />
        <div v-else class="mt-3 space-y-2">
          <label
            for="assistant-capability-select"
            class="block text-xs font-medium text-muted-foreground"
          >
            {{ $t('views.AdminFeaturesView.assistant_access_label') }}
          </label>
          <select
            id="assistant-capability-select"
            :value="assistantCapabilityTier"
            :disabled="assistantHardDisabled || assistantCapabilitySaving"
            class="w-full max-w-xl rounded-lg border border-input bg-background px-3 py-2 text-sm text-foreground focus:outline-none focus:ring-2 focus:ring-ring disabled:opacity-50"
            data-testid="assistant-capability-select"
            @change="onAssistantCapabilityChange"
          >
            <option v-for="tier in assistantCapabilityTiers" :key="tier.value" :value="tier.value">
              {{ assistantTierOptionLabel(tier.value) }}
            </option>
          </select>
          <p
            v-if="assistantHardDisabled"
            class="text-xs text-muted-foreground"
            data-testid="assistant-capability-hard-disabled-note"
          >
            {{ $t('views.AdminFeaturesView.assistant_hard_disabled_note') }}
          </p>
          <ErrorAlert
            v-if="assistantCapabilitySaveError"
            compact
            :message="assistantCapabilitySaveError"
            :retryable="false"
            data-testid="assistant-capability-save-error"
          />
          <output
            v-if="assistantCapabilityMessage"
            class="block text-sm text-success-text"
            aria-live="polite"
            data-testid="assistant-capability-save-status"
          >{{ assistantCapabilityMessage }}</output>
        </div>
      </BaseCard>

      <div v-if="filteredRows.length === 0" class="mt-6" data-testid="features-empty">
        <EmptyState
          :title="$t('views.AdminFeaturesView.empty')"
          :description="$t('views.AdminFeaturesView.empty_description')"
        />
      </div>

      <ul v-else class="mt-6 space-y-3" data-testid="features-list">
        <BaseCard
          v-for="row in filteredRows"
          :key="row.flag.name"
          as="li"
          data-testid="feature-row"
        >
          <div class="flex flex-col gap-4 sm:flex-row sm:items-start sm:justify-between">
            <div class="min-w-0 flex-1">
              <div class="flex flex-wrap items-center gap-2">
                <h2 class="text-base font-medium">{{ row.flag.name }}</h2>
                <Badge :variant="stateVariant(row.state)" data-testid="feature-state-chip">
                  {{ $t(stateLabelKey(row.state)) }}
                </Badge>
                <Badge
                  v-if="isSystemAdmin && !advancedOpen && !row.instanceAvailable"
                  variant="warning"
                  data-testid="feature-advanced-marker"
                >
                  {{ $t('views.AdminFeaturesView.advanced_set') }}
                </Badge>
              </div>
              <p class="mt-1 text-sm text-muted-foreground">{{ row.flag.description || '—' }}</p>
              <p class="mt-1 text-xs text-muted-foreground" data-testid="feature-meta">
                <span v-if="row.revealText">{{ $t('views.AdminFeaturesView.reveals', { item: row.revealText }) }}</span>
                <span v-if="row.revealText" aria-hidden="true"> · </span>
                <span v-if="row.position">
                  {{ $t('views.AdminFeaturesView.adoption_overridden', { position: positionLabel(row.position) }) }}
                </span>
                <span v-else>{{ $t('views.AdminFeaturesView.everyone_using_default') }}</span>
              </p>
            </div>
            <div v-if="row.controllable" class="w-full sm:w-56">
              <label
                :for="`feature-position-${row.flag.name}`"
                class="mb-1.5 block text-xs font-medium text-muted-foreground"
              >
                {{ $t('views.AdminFeaturesView.for_your_organisation') }}
              </label>
              <select
                :id="`feature-position-${row.flag.name}`"
                :value="selectedPosition(row)"
                :disabled="savingFlag === row.flag.name"
                :aria-label="$t('views.AdminFeaturesView.organisation_control_for', { name: row.flag.name })"
                class="w-full rounded-lg border border-input bg-background px-3 py-2 text-sm text-foreground focus:outline-none focus:ring-2 focus:ring-ring disabled:opacity-50"
                :data-testid="`feature-position-${row.flag.name}`"
                @change="onPositionChange(row, $event)"
              >
                <option v-for="option in POSITION_OPTIONS" :key="option.value" :value="option.value">
                  {{ $t(option.labelKey) }}
                </option>
              </select>
            </div>
          </div>
          <div
            v-if="isSystemAdmin && advancedOpen"
            class="mt-3 border-t border-border pt-3"
            data-testid="feature-instance-control"
          >
            <div class="flex flex-wrap items-center justify-between gap-3">
              <p class="text-xs font-medium">{{ $t('views.AdminFeaturesView.available_on_instance') }}</p>
              <ToggleSwitch
                :checked="row.instanceAvailable"
                :disabled="savingFlag === row.flag.name"
                :toggling="savingFlag === row.flag.name"
                :label="$t('views.AdminFeaturesView.instance_availability_for', { name: row.flag.name })"
                :data-testid="`feature-instance-${row.flag.name}`"
                @toggle="(next: boolean) => toggleInstanceAvailability(row, next)"
              />
            </div>
          </div>
        </BaseCard>
      </ul>
    </template>
  </div>
</template>

<script setup lang="ts">
import { computed, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import manifest from '@/manifest.yaml'
import Badge from '../components/ui/Badge.vue'
import BaseCard from '../components/ui/BaseCard.vue'
import CardSkeleton from '../components/ui/CardSkeleton.vue'
import Disclosure from '../components/ui/Disclosure.vue'
import EmptyState from '../components/shared/EmptyState.vue'
import ErrorAlert from '../components/shared/ErrorAlert.vue'
import PageHeader from '../components/shared/PageHeader.vue'
import SearchInput from '../components/ui/SearchInput.vue'
import ToggleSwitch from '../components/shared/ToggleSwitch.vue'
import { useCurrentUser } from '../composables/useCurrentUser'
import { api } from '../lib/api/client'
import { formatApiError } from '../lib/api/formatError'
import { withTimeout } from '../lib/asyncUtils'
import { usePlanStore } from '../stores/planStore'

type FlagPositionValue = 'off' | 'available' | 'on'
type FeatureState = 'on' | 'available' | 'off' | 'not_available' | 'not_licensed'

interface PlanFlag {
  name: string
  description: string
  tier: string
  currently_active: boolean
  depends_on?: string[] | null
  source?: string
  organisation_position?: string | null
}

interface PlanEntitlement {
  key: string
  name: string
  description: string
  granted: boolean
  flags: string[]
}

interface PlanResponse {
  license?: { tier?: string; expires_at?: string | null; org_id?: string | null }
  dev_mode?: boolean
  flags?: PlanFlag[]
  entitlements?: PlanEntitlement[]
}

interface OrgFeatureFlagItem {
  name: string
  description?: string
  enabled?: boolean
  overridden?: boolean
  default?: boolean
  position?: string | null
}

interface OrgFeatureFlagListResponse {
  flags?: OrgFeatureFlagItem[]
}

interface InstanceAvailabilityResponse {
  name?: string
  available?: boolean
}

interface DevModeResponse {
  enabled?: boolean
  source?: string
}

interface AssistantCapabilityTier {
  value: string
  capabilities: string[]
}

interface AssistantCapabilityResponse {
  stored_tier?: string
  effective_tier?: string
  hard_disabled?: boolean
  capabilities?: string[]
  tiers?: AssistantCapabilityTier[]
}

interface FeatureRow {
  flag: PlanFlag
  position: FlagPositionValue | null
  state: FeatureState
  revealText: string | null
  controllable: boolean
  instanceAvailable: boolean
}

interface ManifestRouteEntry {
  name?: string
  breadcrumb?: string
  feature_flag?: string | null
  sidebar_group?: string | null
  type?: string
}

interface ManifestSidebarGroup {
  label?: string
  labelKey?: string
}

interface ManifestDocument {
  routes: Record<string, ManifestRouteEntry | null>
  sidebar_groups: Record<string, ManifestSidebarGroup>
}

interface RevealDescriptor {
  groupKey?: string
  groupLabel?: string
  itemLabel: string
  isSidebarItem: boolean
}

const LOAD_TIMEOUT_MS = 15000

const STATE_FILTERS = [
  { value: 'all', labelKey: 'views.AdminFeaturesView.filter_all' },
  { value: 'on', labelKey: 'views.AdminFeaturesView.state_on' },
  { value: 'available', labelKey: 'views.AdminFeaturesView.state_available' },
  { value: 'off', labelKey: 'views.AdminFeaturesView.state_off' },
  { value: 'not_available', labelKey: 'views.AdminFeaturesView.filter_state_not_available' },
  { value: 'not_licensed', labelKey: 'views.AdminFeaturesView.state_not_licensed' },
] as const

const POSITION_OPTIONS = [
  { value: 'off', labelKey: 'views.AdminFeaturesView.position_off' },
  { value: 'available', labelKey: 'views.AdminFeaturesView.position_available' },
  { value: 'on', labelKey: 'views.AdminFeaturesView.position_on' },
] as const

const manifestDocument = manifest as unknown as ManifestDocument
const manifestRoutes = manifestDocument.routes
const manifestGroups = manifestDocument.sidebar_groups

function buildRevealMap(): Record<string, RevealDescriptor[]> {
  const map: Record<string, RevealDescriptor[]> = {}
  for (const [path, entry] of Object.entries(manifestRoutes)) {
    if (!entry?.feature_flag) continue
    const itemLabel = entry.breadcrumb || entry.name || path
    const groupId = entry.sidebar_group
    const group = groupId ? manifestGroups[groupId] : undefined
    const descriptor: RevealDescriptor = {
      groupKey: group?.labelKey,
      groupLabel: group?.label ?? groupId ?? undefined,
      itemLabel,
      isSidebarItem: Boolean(groupId && entry.type !== 'detail_page'),
    }
    const bucket = map[entry.feature_flag] ?? []
    bucket.push(descriptor)
    map[entry.feature_flag] = bucket
  }
  return map
}

const revealByFlag = buildRevealMap()

const { t } = useI18n()
const { isSystemAdmin } = useCurrentUser()
const planStore = usePlanStore()

const loading = ref(true)
const loadError = ref<string | null>(null)
const orgListError = ref<string | null>(null)
const planFlags = ref<PlanFlag[]>([])
const entitlements = ref<PlanEntitlement[]>([])
const orgFlagsByName = ref<Record<string, OrgFeatureFlagItem>>({})
// 'known' means the admin list answered with a flags array, so its membership
// is the authoritative set of org-settable flags. 'unknown' means the response
// carried no recognisable list body, so controllability falls back to the
// visible state. An explicit error fails closed and hides every control.
const orgListState = ref<'unknown' | 'known' | 'error'>('unknown')
const searchQuery = ref('')
const stateFilter = ref('all')
const savingFlag = ref<string | null>(null)
const saveError = ref<string | null>(null)
const saveMessage = ref<string | null>(null)
const advancedOpen = ref(false)
const devModeEnabled = ref(Boolean(planStore.devMode))
const devModeSaving = ref(false)
const devModeError = ref<string | null>(null)
const devModeTarget = ref(Boolean(planStore.devMode))

// FAR-3443: system-wide assistant capability tier (system admins only).
const assistantCapability = ref<AssistantCapabilityResponse | null>(null)
const assistantCapabilityTier = ref('disabled')
const assistantCapabilityLoading = ref(false)
const assistantCapabilityError = ref<string | null>(null)
const assistantCapabilitySaving = ref(false)
const assistantCapabilitySaveError = ref<string | null>(null)
const assistantCapabilityMessage = ref<string | null>(null)

const ASSISTANT_TIER_LABEL_KEYS: Record<string, string> = {
  disabled: 'views.AdminFeaturesView.assistant_tier_disabled_label',
  chat_only: 'views.AdminFeaturesView.assistant_tier_chat_only_label',
  ui_read: 'views.AdminFeaturesView.assistant_tier_ui_read_label',
  full: 'views.AdminFeaturesView.assistant_tier_full_label',
}

const ASSISTANT_TIER_DESCRIPTION_KEYS: Record<string, string> = {
  disabled: 'views.AdminFeaturesView.assistant_tier_disabled_description',
  chat_only: 'views.AdminFeaturesView.assistant_tier_chat_only_description',
  ui_read: 'views.AdminFeaturesView.assistant_tier_ui_read_description',
  full: 'views.AdminFeaturesView.assistant_tier_full_description',
}

const assistantCapabilityTiers = computed<AssistantCapabilityTier[]>(() => assistantCapability.value?.tiers ?? [])
const assistantHardDisabled = computed(() => assistantCapability.value?.hard_disabled === true)

function assistantTierLabel(value: string): string {
  const key = ASSISTANT_TIER_LABEL_KEYS[value]
  return key ? t(key) : value
}

function assistantTierOptionLabel(value: string): string {
  const descriptionKey = ASSISTANT_TIER_DESCRIPTION_KEYS[value]
  const label = assistantTierLabel(value)
  return descriptionKey ? `${label}: ${t(descriptionKey)}` : label
}

function validPosition(value: unknown): FlagPositionValue | null {
  if (value === 'off' || value === 'available' || value === 'on') return value
  return null
}

function resolvePosition(flag: PlanFlag, orgItem: OrgFeatureFlagItem | undefined): FlagPositionValue | null {
  const fromPlan = validPosition(flag.organisation_position)
  if (fromPlan) return fromPlan
  const fromOrg = validPosition(orgItem?.position)
  if (fromOrg) return fromOrg
  if (orgItem?.overridden === true && typeof orgItem.enabled === 'boolean') {
    return orgItem.enabled ? 'on' : 'off'
  }
  return null
}

function computeState(
  flag: PlanFlag,
  planEntitlements: PlanEntitlement[],
  position: FlagPositionValue | null,
): FeatureState {
  const entitlement = planEntitlements.find((item) => Array.isArray(item.flags) && item.flags.includes(flag.name))
  if (entitlement && !entitlement.granted) return 'not_licensed'
  if (flag.source === 'instance' && !flag.currently_active) return 'not_available'
  if (position === 'off') return 'off'
  if (position === 'available') return 'available'
  if (position === 'on') return 'on'
  return flag.currently_active ? 'on' : 'off'
}

function humanizeGroupLabel(label: string): string {
  const trimmed = label.trim()
  if (!trimmed) return ''
  if (trimmed === trimmed.toUpperCase()) {
    return trimmed.charAt(0).toUpperCase() + trimmed.slice(1).toLowerCase()
  }
  return trimmed
}

function revealTextFor(flagName: string): string | null {
  const descriptors = revealByFlag[flagName]
  if (!descriptors?.length) return null
  const sidebarDescriptors = descriptors.filter((descriptor) => descriptor.isSidebarItem)
  const chosen = sidebarDescriptors.length > 0 ? sidebarDescriptors : descriptors
  const labels = chosen.map((descriptor) => {
    const rawGroup = descriptor.groupKey ? t(descriptor.groupKey) : (descriptor.groupLabel ?? '')
    const group = humanizeGroupLabel(rawGroup)
    return group ? `${group} > ${descriptor.itemLabel}` : descriptor.itemLabel
  })
  return [...new Set(labels)].join(', ')
}

const rows = computed<FeatureRow[]>(() =>
  planFlags.value.map((flag) => {
    const orgItem = orgFlagsByName.value[flag.name]
    const position = resolvePosition(flag, orgItem)
    const state = computeState(flag, entitlements.value, position)
    const higherLayerBlocks = state === 'not_licensed' || state === 'not_available'
    const orgListAllows = orgListState.value === 'known' ? Boolean(orgItem) : orgListState.value === 'unknown'
    return {
      flag,
      position,
      state,
      revealText: revealTextFor(flag.name),
      controllable: !higherLayerBlocks && orgListAllows,
      instanceAvailable: !(flag.source === 'instance' && !flag.currently_active),
    }
  }),
)

const filteredRows = computed<FeatureRow[]>(() => {
  const query = searchQuery.value.trim().toLowerCase()
  return rows.value.filter((row) => {
    if (stateFilter.value !== 'all' && row.state !== stateFilter.value) return false
    if (!query) return true
    const haystack = [row.flag.name, row.flag.description, row.revealText ?? ''].join(' ').toLowerCase()
    return haystack.includes(query)
  })
})

function stateLabelKey(state: FeatureState): string {
  return `views.AdminFeaturesView.state_${state}`
}

function stateVariant(state: FeatureState): 'success' | 'info' | 'neutral' | 'warning' {
  if (state === 'on') return 'success'
  if (state === 'available') return 'info'
  if (state === 'off') return 'neutral'
  return 'warning'
}

function positionLabel(position: FlagPositionValue): string {
  return t(`views.AdminFeaturesView.position_${position}`)
}

function selectedPosition(row: FeatureRow): FlagPositionValue {
  if (row.position) return row.position
  return row.flag.currently_active ? 'on' : 'off'
}

async function loadFeatures(): Promise<void> {
  loading.value = true
  loadError.value = null
  orgListError.value = null
  try {
    const planPromise = withTimeout(api.GET('/api/v1/plan'), LOAD_TIMEOUT_MS, 'Features plan request')
    const orgListPromise = withTimeout(
      api.GET('/api/v1/admin/org/feature-flags'),
      LOAD_TIMEOUT_MS,
      'Organisation feature list request',
    ).catch((e: unknown) => ({ data: undefined, error: e }))
    const [planResp, orgResp] = await Promise.all([planPromise, orgListPromise])

    if (planResp.error) {
      loadError.value = t('views.AdminFeaturesView.load_error', {
        error: formatApiError(planResp.error),
      })
      return
    }

    const planData = planResp.data as PlanResponse | undefined
    planFlags.value = planData?.flags ?? []
    entitlements.value = planData?.entitlements ?? []
    if (typeof planData?.dev_mode === 'boolean') {
      devModeEnabled.value = planData.dev_mode
      devModeTarget.value = planData.dev_mode
      planStore.devMode = planData.dev_mode
    }

    const orgResult = orgResp as { data?: unknown; error?: unknown }
    if (orgResult.error) {
      orgListState.value = 'error'
      orgFlagsByName.value = {}
      orgListError.value = t('views.AdminFeaturesView.org_load_error', {
        error: formatApiError(orgResult.error),
      })
      return
    }

    const orgData = orgResult.data as OrgFeatureFlagListResponse | null | undefined
    if (orgData && Array.isArray(orgData.flags)) {
      orgListState.value = 'known'
      const nextMap: Record<string, OrgFeatureFlagItem> = {}
      for (const item of orgData.flags) {
        nextMap[item.name] = item
      }
      orgFlagsByName.value = nextMap
    } else {
      orgListState.value = 'unknown'
      orgFlagsByName.value = {}
    }
  } catch (e: unknown) {
    loadError.value = t('views.AdminFeaturesView.load_error', {
      error: formatApiError(e),
    })
  } finally {
    loading.value = false
    await loadAssistantCapability()
  }
}

async function onPositionChange(row: FeatureRow, event: Event): Promise<void> {
  const select = event.target as HTMLSelectElement
  const next = validPosition(select.value)
  if (!next) {
    select.value = selectedPosition(row)
    return
  }
  if (savingFlag.value !== null) {
    select.value = selectedPosition(row)
    return
  }
  saveError.value = null
  saveMessage.value = null
  savingFlag.value = row.flag.name
  try {
    const resp = await api.PUT('/api/v1/admin/org/feature-flags/{flag_name}', {
      params: { path: { flag_name: row.flag.name } },
      body: { position: next },
    })
    if (resp.error) {
      saveError.value = t('views.AdminFeaturesView.save_failed', {
        name: row.flag.name,
        error: formatApiError(resp.error),
      })
      select.value = selectedPosition(row)
      return
    }
    const updated = resp.data as OrgFeatureFlagItem | undefined
    const applied = validPosition(updated?.position) ?? next
    row.flag.organisation_position = applied
    row.flag.currently_active = applied !== 'off'
    row.flag.source = 'organisation'
    const orgItem = orgFlagsByName.value[row.flag.name]
    if (orgItem) {
      orgItem.position = applied
      orgItem.enabled = applied !== 'off'
      orgItem.overridden = true
    }
    saveMessage.value = t('views.AdminFeaturesView.saved', { name: row.flag.name })
  } catch (e: unknown) {
    saveError.value = t('views.AdminFeaturesView.save_failed', {
      name: row.flag.name,
      error: formatApiError(e),
    })
    select.value = selectedPosition(row)
  } finally {
    savingFlag.value = null
  }
}

function applyAssistantCapability(data: unknown): void {
  const payload = (data ?? {}) as AssistantCapabilityResponse
  assistantCapability.value = {
    ...payload,
    tiers: Array.isArray(payload.tiers) ? payload.tiers : [],
  }
  const stored = typeof payload.stored_tier === 'string' ? payload.stored_tier : null
  const effective = typeof payload.effective_tier === 'string' ? payload.effective_tier : 'disabled'
  assistantCapabilityTier.value = stored ?? effective
}

async function loadAssistantCapability(): Promise<void> {
  if (!isSystemAdmin.value) return
  assistantCapabilityLoading.value = true
  assistantCapabilityError.value = null
  try {
    const resp = await (api.GET as unknown as (path: string) => Promise<{ data?: unknown; error?: unknown }>)(
      '/api/v1/admin/feature-flags/assistant-capability',
    )
    if (resp.error) {
      assistantCapabilityError.value = t('views.AdminFeaturesView.assistant_capability_load_failed', {
        error: formatApiError(resp.error),
      })
      return
    }
    applyAssistantCapability(resp.data)
  } catch (e: unknown) {
    assistantCapabilityError.value = t('views.AdminFeaturesView.assistant_capability_load_failed', {
      error: formatApiError(e),
    })
  } finally {
    assistantCapabilityLoading.value = false
  }
}

async function onAssistantCapabilityChange(event: Event): Promise<void> {
  const select = event.target as HTMLSelectElement
  const next = select.value
  const previous = assistantCapabilityTier.value
  if (!assistantCapabilityTiers.value.some((tier) => tier.value === next)) {
    select.value = previous
    return
  }
  if (assistantCapabilitySaving.value) {
    select.value = previous
    return
  }
  assistantCapabilitySaveError.value = null
  assistantCapabilityMessage.value = null
  assistantCapabilitySaving.value = true
  try {
    const resp = await (
      api.PUT as unknown as (
        path: string,
        init: Record<string, unknown>,
      ) => Promise<{ data?: unknown; error?: unknown }>
    )('/api/v1/admin/feature-flags/assistant-capability', { body: { tier: next } })
    if (resp.error) {
      assistantCapabilitySaveError.value = t('views.AdminFeaturesView.assistant_capability_save_failed', {
        error: formatApiError(resp.error),
      })
      select.value = previous
      return
    }
    applyAssistantCapability(resp.data)
    assistantCapabilityMessage.value = t('views.AdminFeaturesView.assistant_capability_saved')
  } catch (e: unknown) {
    assistantCapabilitySaveError.value = t('views.AdminFeaturesView.assistant_capability_save_failed', {
      error: formatApiError(e),
    })
    select.value = previous
  } finally {
    assistantCapabilitySaving.value = false
  }
}

function applyInstanceAvailability(
  flag: PlanFlag,
  position: FlagPositionValue | null,
  available: boolean,
): boolean {
  if (!available) {
    flag.source = 'instance'
    flag.currently_active = false
    return true
  }
  if (position) {
    flag.source = 'organisation'
    flag.currently_active = position !== 'off'
    return true
  }
  return false
}

async function toggleInstanceAvailability(row: FeatureRow, next: boolean): Promise<void> {
  if (savingFlag.value !== null) return
  saveError.value = null
  saveMessage.value = null
  savingFlag.value = row.flag.name
  try {
    const resp = await api.PUT('/api/v1/admin/feature-flags/{flag_name}/instance-availability', {
      params: { path: { flag_name: row.flag.name } },
      body: { available: next },
    })
    if (resp.error) {
      saveError.value = t('views.AdminFeaturesView.save_failed', {
        name: row.flag.name,
        error: formatApiError(resp.error),
      })
      return
    }
    const updated = resp.data as InstanceAvailabilityResponse | undefined
    const applied = typeof updated?.available === 'boolean' ? updated.available : next
    if (!applyInstanceAvailability(row.flag, row.position, applied)) {
      await loadFeatures()
    }
    saveMessage.value = t('views.AdminFeaturesView.saved', { name: row.flag.name })
  } catch (e: unknown) {
    saveError.value = t('views.AdminFeaturesView.save_failed', {
      name: row.flag.name,
      error: formatApiError(e),
    })
  } finally {
    savingFlag.value = null
  }
}

async function applyDevMode(enabled: boolean): Promise<void> {
  if (devModeSaving.value) return
  devModeError.value = null
  devModeTarget.value = enabled
  devModeSaving.value = true
  try {
    const resp = await api.PUT('/api/v1/admin/dev-mode', { body: { enabled } })
    if (resp.error) {
      devModeError.value = `${t('views.AdminFeaturesView.dev_mode_toggle_failed')} ${formatApiError(resp.error)}`
      return
    }
    const data = resp.data as DevModeResponse | undefined
    const applied = typeof data?.enabled === 'boolean' ? data.enabled : enabled
    devModeEnabled.value = applied
    planStore.devMode = applied
  } catch (err: unknown) {
    devModeError.value = `${t('views.AdminFeaturesView.dev_mode_toggle_failed')} ${formatApiError(err)}`
  } finally {
    devModeSaving.value = false
  }
}

function toggleDevMode(enabled: boolean): void {
  void applyDevMode(enabled)
}

function retryDevMode(): void {
  void applyDevMode(devModeTarget.value)
}

void loadFeatures()
</script>
