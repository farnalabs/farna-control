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
        :label="$t('views.PersonalFeaturesView.search_label')"
        :placeholder="$t('views.PersonalFeaturesView.search_placeholder')"
        data-testid="personal-features-search"
      />
    </div>

    <p v-if="loadError" class="mt-4 text-sm text-destructive" role="alert" aria-live="assertive">{{ loadError }}</p>
    <p v-if="saveError" class="mt-4 text-sm text-destructive" role="alert" aria-live="assertive">{{ saveError }}</p>
    <p v-if="saveMessage" class="mt-4 text-sm text-muted-foreground" aria-live="polite">{{ saveMessage }}</p>

    <div v-if="loading" class="mt-6 text-sm text-muted-foreground" data-testid="personal-features-loading">
      {{ $t('views.PersonalFeaturesView.loading') }}
    </div>
    <div v-else-if="visibleGroups.length === 0" class="mt-6 text-sm text-muted-foreground" data-testid="personal-features-empty">
      {{ $t('views.PersonalFeaturesView.empty') }}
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
                <span v-else class="text-xs text-muted-foreground" :data-testid="`personal-feature-status-${row.flagName}`">
                  {{ row.status }}<span v-if="row.explicitPreference"> {{ $t('views.PersonalFeaturesView.preference_remembered') }}</span>
                </span>
                <span class="text-xs text-muted-foreground" :data-testid="`personal-feature-caption-${row.flagName}`">{{ row.caption }}</span>
              </div>
            </div>
          </BaseCard>
        </ul>
      </section>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import BaseCard from '../components/ui/BaseCard.vue'
import Button from '../components/ui/Button.vue'
import PageHeader from '../components/shared/PageHeader.vue'
import SearchInput from '../components/ui/SearchInput.vue'
import ToggleSwitch from '../components/shared/ToggleSwitch.vue'
import { isDemoSession } from '../lib/api/client'
import { formatApiError } from '../lib/api/formatError'
import { featureRevealMap, type FeatureRevealDescriptor } from '../composables/featureReveal'
import { isFeatureAllowed, type FeatureState } from '../composables/featureEnablement'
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

function humanize(value: string): string {
  const trimmed = value.trim()
  if (!trimmed) return ''
  return trimmed === trimmed.toUpperCase() ? trimmed.charAt(0) + trimmed.slice(1).toLowerCase() : trimmed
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

function captionFor(state: FeatureState, preference: string): string {
  if (state === 'on' && preference === 'none') return t('views.PersonalFeaturesView.caption_on_default')
  if (state === 'on' && preference === 'hide') return t('views.PersonalFeaturesView.caption_hidden')
  if (state === 'available' && preference === 'none') return t('views.PersonalFeaturesView.caption_available_default')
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
    const effectiveVisible = isFeatureAllowed(state) && (preference === 'show' || (preference === 'none' && state === 'on'))
    const toggleVisible = isFeatureAllowed(state)
    return {
      name: flagName,
      flagName,
      description: t(`features.${flagName}.description`, flagName),
      state,
      effectiveVisible,
      explicitPreference: preference !== 'none',
      toggleVisible,
      demoDisabled: state === 'off',
      status: unavailableStatus(state),
      caption: captionFor(state, preference),
      reveal,
    }
  })
})

const groupedRows = computed<FeatureGroup[]>(() => {
  const groups = new Map<string, FeatureGroup>()
  const finalKey = 'no-sidebar-item'
  for (const row of rows.value) {
    const descriptor = row.reveal.find((item) => item.isSidebarItem) ?? row.reveal[0]
    const key = descriptor?.groupKey ?? finalKey
    const label = descriptor?.groupKey ? humanize(t(descriptor.groupKey)) : finalKey
    const group = groups.get(key) ?? { key, label, rows: [] }
    group.rows.push(row)
    groups.set(key, group)
  }
  const ordered = [...groups.values()].sort((a, b) => {
    const aOrder = a.rows[0]?.reveal.find((item) => item.isSidebarItem)?.groupOrder ?? Number.MAX_SAFE_INTEGER
    const bOrder = b.rows[0]?.reveal.find((item) => item.isSidebarItem)?.groupOrder ?? Number.MAX_SAFE_INTEGER
    if (aOrder !== bOrder) return aOrder - bOrder
    if (a.key === finalKey) return 1
    if (b.key === finalKey) return -1
    return 0
  })
  const final = ordered.find((group) => group.key === finalKey)
  if (final) final.label = t('views.PersonalFeaturesView.no_sidebar_group')
  return ordered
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

onMounted(async () => {
  try {
    await Promise.all([planStore.fetchPlan(), visibilityStore.fetchPreferences()])
  } catch (error) {
    loadError.value = formatApiError(error)
  } finally {
    loading.value = false
  }
})
</script>
