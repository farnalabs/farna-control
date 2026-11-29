<template>
  <div class="page-wide">
    <PageHeader
      :title="$t('views.AdminAirGapView.title')"
      :subtitle="$t('views.AdminAirGapView.subtitle')"
    />

    <!-- FAR-1784: read-only air-gap readiness. The endpoint is
         GET /api/v1/admin/air-gap/readiness (org.config, viewer read). It reports
         the STATIC curated registry per category — the ids this instance CAN
         offer in-perimeter — never what is configured, and it changes nothing. -->

    <!-- The mode announcement is a PERSISTENT polite live region: it is mounted
         from the first render and stays empty until the read resolves, then its
         text changes. A region that enters the DOM in the same mutation as its
         text is silently missed by assistive tech (WCAG 4.1.3), so the container
         must exist BEFORE the data lands. -->
    <p class="sr-only" aria-live="polite" data-testid="air-gap-mode-live">
      {{ modeAnnouncement }}
    </p>

    <div
      v-if="loading"
      class="flex items-center justify-center gap-3 py-8 text-sm text-muted-foreground"
      aria-live="polite"
      data-testid="air-gap-loading"
    >
      <LoadingSpinner :padded="false" size="sm" />
      <span>{{ $t('views.AdminAirGapView.loading') }}</span>
    </div>

    <div v-else-if="error" class="space-y-2" data-testid="air-gap-load-error-region">
      <p class="text-sm text-destructive" role="alert" data-testid="air-gap-load-error">
        {{ $t('views.AdminAirGapView.load_error', { error }) }}
      </p>
      <button
        type="button"
        class="text-sm font-medium text-primary-text underline underline-offset-2 hover:no-underline"
        data-testid="air-gap-retry"
        @click="load"
      >
        {{ $t('views.AdminAirGapView.retry') }}
      </button>
    </div>

    <template v-else>
      <!-- Current instance state. Text (not colour) carries the meaning; the
           announcement itself is the persistent region above. -->
      <DataCard variant="bordered" heading-level="h2" :title="$t('views.AdminAirGapView.mode_label')">
        <p class="text-sm font-medium" data-testid="air-gap-state">
          {{ readiness?.enabled ? $t('views.AdminAirGapView.mode_enabled') : $t('views.AdminAirGapView.mode_disabled') }}
        </p>
        <p class="mt-1 text-sm text-muted-foreground" data-testid="air-gap-state-description">
          {{ readiness?.enabled ? $t('views.AdminAirGapView.mode_enabled_description') : $t('views.AdminAirGapView.mode_disabled_description') }}
        </p>
      </DataCard>

      <div
        v-if="categories.length === 0"
        class="mt-6"
        data-testid="air-gap-empty"
      >
        <EmptyState
          :title="$t('views.AdminAirGapView.empty_title')"
          :description="$t('views.AdminAirGapView.empty_description')"
        />
      </div>

      <div v-else class="table-wrapper mt-6">
        <table class="w-full text-left text-sm" data-testid="air-gap-table">
          <caption class="sr-only">{{ $t('views.AdminAirGapView.table_caption') }}</caption>
          <thead>
            <tr>
              <th scope="col" class="table-header">{{ $t('views.AdminAirGapView.column_category') }}</th>
              <th scope="col" class="table-header">{{ $t('views.AdminAirGapView.column_available') }}</th>
              <th scope="col" class="table-header">{{ $t('views.AdminAirGapView.column_status') }}</th>
            </tr>
          </thead>
          <tbody class="divide-y divide-border">
            <tr
              v-for="category in categories"
              :key="category.category"
              class="align-top"
              data-testid="air-gap-row"
            >
              <th scope="row" class="table-cell font-medium" data-testid="air-gap-category">
                {{ categoryLabel(category.category) }}
              </th>
              <td class="table-cell" data-testid="air-gap-available">
                <ul v-if="availableIds(category).length > 0" class="flex flex-wrap gap-1">
                  <li
                    v-for="entry in availableIds(category)"
                    :key="entry"
                    class="rounded-full bg-secondary/50 px-2 py-0.5 font-mono text-xs"
                  >
                    {{ entry }}
                  </li>
                </ul>
                <span v-else class="text-muted-foreground">{{ $t('views.AdminAirGapView.none_available') }}</span>
              </td>
              <td class="table-cell" data-testid="air-gap-status">
                <template v-if="gapReason(category)">
                  <span
                    class="inline-flex items-center rounded-full bg-muted px-2.5 py-0.5 text-xs font-medium text-muted-foreground"
                  >
                    {{ $t('views.AdminAirGapView.status_gap') }}
                  </span>
                  <p class="mt-1 text-xs text-muted-foreground">{{ gapReason(category) }}</p>
                </template>
                <span v-else class="text-xs font-medium text-success-text">
                  {{ $t('views.AdminAirGapView.status_available') }}
                </span>
              </td>
            </tr>
          </tbody>
        </table>
      </div>

      <div class="mt-6 space-y-3 text-sm text-muted-foreground">
        <p data-testid="air-gap-runtime-config-note">
          {{ $t('views.AdminAirGapView.runtime_config_note') }}
        </p>
        <p data-testid="air-gap-read-only-note">
          {{ $t('views.AdminAirGapView.read_only_note') }}
        </p>
      </div>
    </template>
  </div>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { useI18n } from 'vue-i18n'
import PageHeader from '../components/shared/PageHeader.vue'
import DataCard from '../components/ui/DataCard.vue'
import EmptyState from '../components/shared/EmptyState.vue'
import LoadingSpinner from '../components/shared/LoadingSpinner.vue'
import { api } from '../lib/api/client'
import { useDataFetch } from '../composables/useDataFetch'
import type { components } from '../lib/api/schema'

type AirGapReadiness = components['schemas']['AirGapReadinessResponse']
type AirGapCategory = components['schemas']['AirGapCategoryReadiness']

const { t } = useI18n()

const { data: readinessData, loading, error, load } = useDataFetch<AirGapReadiness>(
  () => api.GET('/api/v1/admin/air-gap/readiness') as Promise<{
    data?: AirGapReadiness
    error?: { detail?: unknown }
  }>,
)

const readiness = computed(() => readinessData.value)
const categories = computed<AirGapCategory[]>(() => readiness.value?.categories ?? [])

/** The persistent live region's text: empty until the read resolves, then the
 *  mode state. Kept out of the visible card so the announcement is not doubled. */
const modeAnnouncement = computed(() => {
  if (loading.value || error.value || !readiness.value) return ''
  return readiness.value.enabled
    ? t('views.AdminAirGapView.mode_enabled')
    : t('views.AdminAirGapView.mode_disabled')
})

/** Human labels for the eight curated registration categories. An unknown id
 *  falls back to the wire value rather than inventing copy. */
const CATEGORY_LABEL_KEYS: Record<string, string> = {
  forge: 'views.AdminAirGapView.category_forge',
  ci: 'views.AdminAirGapView.category_ci',
  issues: 'views.AdminAirGapView.category_issues',
  quality: 'views.AdminAirGapView.category_quality',
  secrets: 'views.AdminAirGapView.category_secrets',
  observability: 'views.AdminAirGapView.category_observability',
  models: 'views.AdminAirGapView.category_models',
  notifications: 'views.AdminAirGapView.category_notifications',
}

function categoryLabel(category: string): string {
  const key = CATEGORY_LABEL_KEYS[category]
  return key ? t(key) : category
}

/** The curated ids a category can offer. The generated type marks the field
 *  optional, so normalise an absent list to empty. */
function availableIds(category: AirGapCategory): string[] {
  return category.available ?? []
}

/** The category's gap reason, preferring the per-category field and falling
 *  back to the payload's known_gaps map so a category is never silently blank. */
function gapReason(category: AirGapCategory): string | null {
  return category.gap ?? readiness.value?.known_gaps?.[category.category] ?? null
}

// This surface is deliberately read-only: the toggle is the instance runtime-config
// key FARNA_CONTROL_AIR_GAP_MODE, set by a system administrator on the Runtime
// Config page (/settings/runtime-config). This page never writes. While the mode
// is on, the connector-type catalogue, the model-provider presets and
// environment-profile listings are filtered to in-perimeter entries; stored
// connector instances and model backends are not hidden, and this page never
// lists, edits or hides them.
</script>
