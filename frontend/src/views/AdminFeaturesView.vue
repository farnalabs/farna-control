<template>
  <div class="page-wide">
    <PageHeader
      :title="$t('views.AdminFeaturesView.title')"
      :subtitle="$t('views.AdminFeaturesView.subtitle')"
    />

    <div class="mt-6 flex flex-col gap-3 sm:flex-row sm:items-end">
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

    <div v-if="loading" class="mt-6" data-testid="features-loading" aria-busy="true">
      <LoadingSpinner />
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

      <div v-if="filteredRows.length === 0" class="mt-6" data-testid="features-empty">
        <EmptyState :title="$t('views.AdminFeaturesView.empty')" />
      </div>

      <ul v-else class="mt-6 space-y-3" data-testid="features-list">
        <li
          v-for="row in filteredRows"
          :key="row.flag.name"
          class="rounded-lg border border-border p-4"
          data-testid="feature-row"
        >
          <div class="flex flex-col gap-4 sm:flex-row sm:items-start sm:justify-between">
            <div class="min-w-0 flex-1">
              <div class="flex flex-wrap items-center gap-2">
                <h2 class="text-base font-medium">{{ row.flag.name }}</h2>
                <Badge :variant="stateVariant(row.state)" data-testid="feature-state-chip">
                  {{ $t(stateLabelKey(row.state)) }}
                </Badge>
              </div>
              <p class="mt-1 text-sm text-muted-foreground">{{ row.flag.description || '—' }}</p>
              <p class="mt-1 text-xs text-muted-foreground" data-testid="feature-meta">
                <span v-if="row.revealText">{{ $t('views.AdminFeaturesView.reveals', { item: row.revealText }) }}</span>
                <span v-if="row.revealText" aria-hidden="true"> · </span>
                <span>{{ $t('views.AdminFeaturesView.everyone_using_default') }}</span>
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
        </li>
      </ul>
    </template>
  </div>
</template>

<script setup lang="ts">
import { computed, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import manifest from '@/manifest.yaml'
import Badge from '../components/ui/Badge.vue'
import EmptyState from '../components/shared/EmptyState.vue'
import ErrorAlert from '../components/shared/ErrorAlert.vue'
import LoadingSpinner from '../components/shared/LoadingSpinner.vue'
import PageHeader from '../components/shared/PageHeader.vue'
import SearchInput from '../components/ui/SearchInput.vue'
import { api } from '../lib/api/client'
import { formatApiError } from '../lib/api/formatError'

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

interface FeatureRow {
  flag: PlanFlag
  position: FlagPositionValue | null
  state: FeatureState
  revealText: string | null
  controllable: boolean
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
  routes?: Record<string, ManifestRouteEntry | null>
  sidebar_groups?: Record<string, ManifestSidebarGroup>
}

interface RevealDescriptor {
  groupKey?: string
  groupLabel?: string
  itemLabel: string
  isSidebarItem: boolean
}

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
const manifestRoutes = manifestDocument.routes ?? {}
const manifestGroups = manifestDocument.sidebar_groups ?? {}

function buildRevealMap(): Record<string, RevealDescriptor[]> {
  const map: Record<string, RevealDescriptor[]> = {}
  for (const [path, entry] of Object.entries(manifestRoutes)) {
    if (!entry || !entry.feature_flag) continue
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

function selectedPosition(row: FeatureRow): FlagPositionValue {
  if (row.position) return row.position
  return row.flag.currently_active ? 'on' : 'off'
}

async function loadFeatures(): Promise<void> {
  loading.value = true
  loadError.value = null
  orgListError.value = null
  try {
    const planPromise = api.GET('/api/v1/plan')
    const orgListPromise = Promise.resolve()
      .then(() => api.GET('/api/v1/admin/org/feature-flags'))
      .catch((e: unknown) => ({ data: undefined, error: e }))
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

    const orgResult = orgResp as { data?: unknown; error?: unknown }
    if (orgResult.error) {
      orgListState.value = 'error'
      orgListError.value = t('views.AdminFeaturesView.org_load_error', {
        error: formatApiError(orgResult.error),
      })
      orgFlagsByName.value = {}
      return
    }

    const orgData = orgResult.data as OrgFeatureFlagListResponse | null | undefined
    if (orgData && typeof orgData === 'object' && Array.isArray(orgData.flags)) {
      orgListState.value = 'known'
      const nextMap: Record<string, OrgFeatureFlagItem> = {}
      for (const item of orgData.flags) {
        if (item?.name) nextMap[item.name] = item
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
    row.flag.currently_active = typeof updated?.enabled === 'boolean' ? updated.enabled : applied !== 'off'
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

void loadFeatures()
</script>
