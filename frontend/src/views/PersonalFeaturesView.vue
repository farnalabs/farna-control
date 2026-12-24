<template>
  <div class="mx-auto max-w-4xl p-6" data-testid="personal-features-page">
    <PageHeader
      :title="$t('views.PersonalFeaturesView.title')"
      :subtitle="$t('views.PersonalFeaturesView.subtitle')"
      data-testid="personal-features-header"
    />
    <p class="mt-3 text-sm text-muted-foreground" data-testid="personal-features-account-note">
      {{ $t('views.PersonalFeaturesView.account_note') }}
    </p>

    <BaseCard v-if="isDemo" class="mt-6 text-sm" data-testid="personal-features-demo-note">
      {{ $t('views.PersonalFeaturesView.demo_note') }}
    </BaseCard>

    <div class="mt-6">
      <SearchInput
        v-model="searchQuery"
        :aria-label="$t('views.PersonalFeaturesView.search_label')"
        :placeholder="$t('views.PersonalFeaturesView.search_placeholder')"
        data-testid="personal-features-search"
      />
    </div>

    <p v-if="saveError" class="mt-4 text-sm text-destructive" role="alert" aria-live="assertive">{{ saveError }}</p>
    <p v-if="saveMessage" class="mt-4 text-sm text-muted-foreground" aria-live="polite">{{ saveMessage }}</p>

    <div v-if="loading" class="mt-6 space-y-3" data-testid="personal-features-loading" aria-busy="true">
      <p class="sr-only">{{ $t('views.PersonalFeaturesView.loading') }}</p>
      <CardSkeleton v-for="i in 5" :key="i" :lines="3" />
    </div>

    <ErrorAlert
      v-else-if="loadError"
      class="mt-6"
      :message="loadError"
      :on-retry="loadFeatures"
      retry-test-id="personal-features-retry"
      data-testid="personal-features-load-error"
    />

    <template v-else>
      <div v-if="visibleGroups.length === 0" class="mt-6" data-testid="personal-features-empty">
        <EmptyState
          :title="$t('views.PersonalFeaturesView.empty_title')"
          :description="$t('views.PersonalFeaturesView.empty')"
        />
      </div>
      <div v-else class="mt-6 space-y-8" data-testid="personal-features-groups">
        <section v-for="group in visibleGroups" :key="group.key" :data-testid="`personal-features-group-${group.key}`">
          <h2 class="text-sm font-semibold uppercase tracking-wide text-muted-foreground">{{ group.label }}</h2>
          <ul class="mt-3 space-y-3">
            <BaseCard v-for="row in group.rows" :key="row.name" as="li" data-testid="personal-feature-row">
              <div class="flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
                <div class="min-w-0 flex-1">
                  <h3 class="text-base font-medium">{{ row.name }}</h3>
                  <p class="mt-1 text-sm text-muted-foreground">{{ row.description }}</p>
                </div>
                <div class="flex shrink-0 flex-col items-start gap-2 sm:items-end">
                  <template v-if="!isDemo && row.toggleVisible">
                    <ToggleSwitch
                      :checked="row.effectiveVisible"
                      :disabled="savingFlag === row.flagName"
                      :toggling="savingFlag === row.flagName"
                      :label="$t('views.PersonalFeaturesView.toggle_for', { name: row.name })"
                      :data-testid="`personal-feature-toggle-${row.flagName}`"
                      @toggle="(next: boolean) => toggleRow(row, next)"
                    />
                    <Button
                      v-if="row.explicitPreference"
                      variant="link"
                      size="sm"
                      :label="$t('views.PersonalFeaturesView.reset')"
                      :data-testid="`personal-feature-reset-${row.flagName}`"
                      @click="resetRow(row)"
                    />
                  </template>
                  <span v-else-if="isDemo && row.demoDisabled" class="text-xs font-medium text-muted-foreground" :data-testid="`personal-feature-status-${row.flagName}`">
                    {{ $t('views.PersonalFeaturesView.demo_disabled') }}
                  </span>
                  <span v-else-if="row.status" class="text-xs text-muted-foreground" :data-testid="`personal-feature-status-${row.flagName}`">
                    {{ row.status }}<span v-if="row.explicitPreference"> {{ $t('views.PersonalFeaturesView.preference_remembered') }}</span>
                  </span>
                  <span class="text-xs text-muted-foreground" :data-testid="`personal-feature-caption-${row.flagName}`">{{ row.caption }}</span>
                </div>
              </div>
            </BaseCard>
          </ul>
        </section>
      </div>
    </template>
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import BaseCard from '../components/ui/BaseCard.vue'
import Button from '../components/ui/Button.vue'
import CardSkeleton from '../components/ui/CardSkeleton.vue'
import EmptyState from '../components/shared/EmptyState.vue'
import ErrorAlert from '../components/shared/ErrorAlert.vue'
import PageHeader from '../components/shared/PageHeader.vue'
import SearchInput from '../components/ui/SearchInput.vue'
import ToggleSwitch from '../components/shared/ToggleSwitch.vue'
import { isDemoSession } from '../lib/api/client'
import { formatApiError } from '../lib/api/formatError'
import { featureRevealMap, type FeatureRevealDescriptor } from '../composables/featureReveal'
import { isFeatureAllowed, isFeatureVisibleInSidebar, type FeatureState } from '../composables/featureEnablement'
import { useFeatureVisibilityStore } from '../stores/featureVisibility'
import { usePlanStore } from '../stores/planStore'

interface FeatureRow {
  name: string
  flagName: string
  description: string
  state: FeatureState
  effectiveVisible: boolean
  explicitPreference: boolean
  toggleVisible: boolean
  demoDisabled: boolean
  status: string
  caption: string
  reveal: FeatureRevealDescriptor[]
}

interface FeatureGroup {
  key: string
  label: string
  order: number
  rows: FeatureRow[]
}

const { t } = useI18n()
const planStore = usePlanStore()
const visibilityStore = useFeatureVisibilityStore()
const searchQuery = ref('')
const loading = ref(true)
const loadError = ref<string | null>(null)
const saveError = ref<string | null>(null)
const saveMessage = ref<string | null>(null)
const savingFlag = ref<string | null>(null)
const isDemo = computed(() => isDemoSession())

const FINAL_GROUP_KEY = 'no-sidebar-item'

function humanize(value: string): string {
  const normalized = value.trim().replace(/[_-]+/g, ' ')
  if (!normalized) return ''
  const cased = normalized === normalized.toUpperCase() ? normalized.toLowerCase() : normalized
  return cased.charAt(0).toUpperCase() + cased.slice(1)
}

function featureLabel(flagName: string, reveal: FeatureRevealDescriptor[]): string {
  const descriptor = reveal.find((item) => item.isSidebarItem) ?? reveal[0]
  return descriptor?.itemLabel ?? humanize(flagName)
}

function groupMeta(descriptor: FeatureRevealDescriptor | undefined): { key: string; label: string; order: number } {
  if (!descriptor?.isSidebarItem) {
    return {
      key: FINAL_GROUP_KEY,
      label: t('views.PersonalFeaturesView.no_sidebar_group'),
      order: Number.POSITIVE_INFINITY,
    }
  }
  const groupId = descriptor.groupId as string
  const label = descriptor.groupKey ? humanize(t(descriptor.groupKey)) : humanize(descriptor.groupLabel ?? groupId)
  return { key: groupId, label, order: descriptor.groupOrder }
}

function revealLabel(descriptors: FeatureRevealDescriptor[]): string {
  const sidebar = descriptors.filter((descriptor) => descriptor.isSidebarItem)
  const selected = sidebar.length > 0 ? sidebar : descriptors
  return selected
    .map((descriptor) => {
      const group = descriptor.groupKey ? t(descriptor.groupKey) : humanize(descriptor.groupLabel ?? '')
      return group ? `${humanize(group)} > ${descriptor.itemLabel}` : descriptor.itemLabel
    })
    .join(', ')
}

function captionFor(state: FeatureState, preference: string, demo: boolean): string {
  if (state === 'on' && preference === 'none') return t('views.PersonalFeaturesView.caption_on_default')
  if (state === 'on' && preference === 'hide') return demo ? '' : t('views.PersonalFeaturesView.caption_hidden')
  if (state === 'available' && preference === 'none') return demo ? '' : t('views.PersonalFeaturesView.caption_available_default')
  if (state === 'available' && preference === 'show') return t('views.PersonalFeaturesView.caption_available_shown')
  return ''
}

function unavailableStatus(state: FeatureState): string {
  if (state === 'not_licensed') return t('views.PersonalFeaturesView.status_not_licensed')
  if (state === 'not_available') return t('views.PersonalFeaturesView.status_not_available')
  return t('views.PersonalFeaturesView.status_off')
}

const rows = computed<FeatureRow[]>(() => {
  const flags = planStore.features
  return Object.keys(flags).map((flagName) => {
    const state = planStore.featureState(flagName)
    const preference = visibilityStore.preferenceFor(flagName)
    const reveal = featureRevealMap[flagName] ?? []
    const effectiveVisible = isFeatureVisibleInSidebar(state, preference)
    const allowed = isFeatureAllowed(state)
    return {
      name: featureLabel(flagName, reveal),
      flagName,
      description: planStore.featureDescriptions[flagName],
      state,
      effectiveVisible,
      explicitPreference: preference !== 'none',
      toggleVisible: allowed,
      demoDisabled: state === 'off',
      status: isDemo.value && allowed ? '' : unavailableStatus(state),
      caption: captionFor(state, preference, isDemo.value),
      reveal,
    }
  })
})

const groupedRows = computed<FeatureGroup[]>(() => {
  const groups = new Map<string, FeatureGroup>()
  for (const row of rows.value) {
    const descriptor = row.reveal.find((item) => item.isSidebarItem) ?? row.reveal[0]
    const meta = groupMeta(descriptor)
    const group = groups.get(meta.key) ?? { key: meta.key, label: meta.label, order: meta.order, rows: [] }
    group.rows.push(row)
    groups.set(meta.key, group)
  }
  return [...groups.values()].sort((a, b) => a.order - b.order)
})

const visibleGroups = computed(() => {
  const query = searchQuery.value.trim().toLowerCase()
  return groupedRows.value
    .map((group) => ({ ...group, rows: group.rows.filter((row) => !query || [row.name, row.description, revealLabel(row.reveal)].join(' ').toLowerCase().includes(query)) }))
    .filter((group) => group.rows.length > 0)
})

async function toggleRow(row: FeatureRow, next: boolean): Promise<void> {
  saveError.value = null
  saveMessage.value = null
  savingFlag.value = row.flagName
  const success = next ? await visibilityStore.show(row.flagName) : await visibilityStore.hide(row.flagName)
  savingFlag.value = null
  if (!success) {
    saveError.value = t('views.PersonalFeaturesView.save_failed', { name: row.name })
    return
  }
  saveMessage.value = t('views.PersonalFeaturesView.saved', { name: row.name })
}

async function resetRow(row: FeatureRow): Promise<void> {
  saveError.value = null
  saveMessage.value = null
  savingFlag.value = row.flagName
  const success = await visibilityStore.reset(row.flagName)
  savingFlag.value = null
  if (!success) {
    saveError.value = t('views.PersonalFeaturesView.save_failed', { name: row.name })
    return
  }
  saveMessage.value = t('views.PersonalFeaturesView.reset_success', { name: row.name })
}

async function loadFeatures(): Promise<void> {
  loading.value = true
  loadError.value = null
  try {
    const preferencesRequest = visibilityStore.source === 'unavailable'
      ? visibilityStore.refetchPreferences()
      : visibilityStore.fetchPreferences()
    await Promise.all([planStore.fetchPlan(), preferencesRequest])
    if (planStore.error) loadError.value = planStore.error
    else if (visibilityStore.source === 'unavailable') loadError.value = t('views.PersonalFeaturesView.preferences_load_failed')
  } catch (error) {
    loadError.value = formatApiError(error)
  } finally {
    loading.value = false
  }
}

onMounted(loadFeatures)
</script>
