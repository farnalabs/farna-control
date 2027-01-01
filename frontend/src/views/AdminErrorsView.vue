<template>
  <FeatureGate feature-name="error_tracking" show-disabled>
  <div class="page-wide pt-4">
    <!-- A single hardcoded tab is not navigation: PageTabs renders a redundant
         one-item control here. The dashboard is the only surface on this route,
         so omit the tabs prop entirely (FAR-2394). -->
    <PageHeader
      :title="$t('views.AdminErrorsView.error_dashboard')"
      :subtitle="$t('views.AdminErrorsView.monitor_and_manage_errors_across_your_organisation')"
    />

    <!-- System admins can switch between the organisation view, instance-level
         frontend errors, and retained errors that have no organisation. Hidden
         entirely for tenant users — they can never read these partitions. -->
    <fieldset
      v-if="isSystemAdmin"
      class="m-0 mb-4 flex min-w-0 flex-wrap items-center gap-x-3 gap-y-2 border-0 p-0"
      :aria-label="$t('views.AdminErrorsView.scope_group_label')"
      data-testid="admin-errors-scope"
    >
      <span class="text-sm font-medium text-muted-foreground">{{ $t('views.AdminErrorsView.scope_label') }}</span>
      <SegmentedControl
        :model-value="scope"
        :options="scopeOptions"
        :aria-label="$t('views.AdminErrorsView.scope_group_label')"
        class="inline-flex rounded-lg border border-input bg-background p-0.5"
        option-class="rounded-md px-3 py-1.5 text-sm font-medium focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
        selected-class="bg-muted text-foreground"
        unselected-class="text-muted-foreground hover:text-foreground"
        @update:model-value="onScopeChange"
      />
      <p
        v-if="isInstanceScope || isUnattributedScope"
        class="basis-full text-sm text-muted-foreground sm:basis-auto"
        aria-live="polite"
        data-testid="admin-errors-scope-hint"
      >
        {{ isUnattributedScope ? $t('views.AdminErrorsView.scope_unattributed_hint') : $t('views.AdminErrorsView.scope_instance_hint') }}
      </p>
    </fieldset>

    <Notice
      v-if="!isInstanceScope && !isUnattributedScope && starvationItems.length > 0"
      variant="warning"
      :icon="false"
      class="mb-4"
      data-testid="scheduler-starvation"
    >
      <div class="font-medium mb-1">{{ $t('views.AdminErrorsView.scheduler_starvation') }}</div>
      <p class="text-sm text-muted-foreground mb-3">
        {{ $t('views.AdminErrorsView.scheduler_starvation_hint', { minutes: starvationThresholdMinutes }) }}
      </p>
      <div class="flex flex-wrap items-center gap-x-8 gap-y-1 text-sm font-medium text-muted-foreground mb-1 px-2">
        <span class="min-w-0 flex-1">{{ $t('views.AdminErrorsView.scheduler_starvation_pipeline') }}</span>
        <span>{{ $t('views.AdminErrorsView.scheduler_starvation_pending_count') }}</span>
        <span>{{ $t('views.AdminErrorsView.scheduler_starvation_oldest_wait') }}</span>
      </div>
      <div
        v-for="item in starvationItems"
        :key="item.pipeline_id"
        class="flex flex-wrap items-center gap-x-8 gap-y-1 text-sm px-2 py-1 rounded hover:bg-warning/10"
      >
        <span class="min-w-0 flex-1 truncate font-medium">{{ item.pipeline_name || shortId(item.pipeline_id) }}</span>
        <span class="font-mono">{{ item.pending_count }}</span>
        <span class="font-mono whitespace-nowrap">{{ formatStarvationAge(item.oldest_age_minutes) }}</span>
      </div>
    </Notice>

    <BaseCard
      v-if="isUnattributedScope"
      variant="muted"
      padding="sm"
      class="mb-4 text-sm"
      data-testid="admin-errors-unattributed-label"
      aria-live="polite"
    >
      <p class="font-medium">{{ $t('views.AdminErrorsView.unattributed_heading') }}</p>
      <p class="mt-1 text-muted-foreground">{{ $t('views.AdminErrorsView.unattributed_description') }}</p>
    </BaseCard>

    <FilterBar
      :search="{ placeholder: $t('views.AdminErrorsView.search_error_messages') }"
      :search-value="filterSearch"
      :filters="filterDefs"
      :filter-values="{ level: filterLevel, status: filterStatus, source: filterSource }"
      @update:search="filterSearch = $event"
      @update:filter="handleFilterUpdate"
    >
      <template #after>
        <Button variant="secondary" data-testid="admin-errors-reset" @click="resetFilters">{{ $t('common.reset') }}</Button>
      </template>
    </FilterBar>

    <!-- Skeleton rows (STATE-3): the shared DataTable renders pulse placeholders,
         so a slow fetch never shows an unqualified indeterminate spinner.
         Decorative only: DataTable's horizontally scrollable wrapper has no
         focusable content while loading, which axe flags as
         `scrollable-region-focusable`, so hide the subtree from assistive tech
         (same pattern as AdminAuditView / SchemaListView skeletons). -->
    <div v-if="loading" aria-hidden="true" data-testid="admin-errors-loading">
      <DataTable :columns="columns" :rows="[]" :loading="true" :loading-rows="5" :row-clickable="false" />
    </div>

    <EmptyState
      v-else-if="unattributedUnavailable"
      :title="$t('views.AdminErrorsView.unattributed_unconfigured_title')"
      :description="$t('views.AdminErrorsView.unattributed_unconfigured_description')"
      data-testid="admin-errors-unattributed-unconfigured"
    />

    <ErrorAlert v-else-if="error" :message="error" :on-retry="loadGroups" />

    <EmptyState
      v-else-if="isUnattributedScope && groups.length === 0"
      :title="$t('views.AdminErrorsView.no_unattributed_error_groups_found')"
      :description="$t('views.AdminErrorsView.no_unattributed_error_groups_description')"
    />

    <EmptyState
      v-else-if="!isUnattributedScope && groups.length === 0"
      :title="isInstanceScope ? $t('views.AdminErrorsView.no_instance_error_groups_found') : $t('views.AdminErrorsView.no_error_groups_found')"
      :description="isInstanceScope ? $t('views.AdminErrorsView.no_instance_error_groups_description') : $t('views.AdminErrorsView.no_error_groups_description')"
    />

    <template v-else>
      <div v-if="!isUnattributedScope">
        <DataTable
          :columns="columns"
          :rows="groups"
          row-testid="admin-errors-row"
          @row-click="row => navigateToDetail(errorGroupRowId(row))"
        >
          <template #cell-level_peak="{ value }">
            <Badge :variant="levelBadgeVariant(value as string)">
              {{ value }}
            </Badge>
          </template>
          <template #cell-sample_message="{ row, value }">
            <div class="flex items-start gap-1">
              <Disclosure
                :open="isMessageExpanded(errorGroupRowId(row))"
                :aria-label="isMessageExpanded(errorGroupRowId(row)) ? $t('views.AdminErrorsView.collapse_message') : $t('views.AdminErrorsView.expand_message')"
                :data-testid="'admin-errors-expand-' + errorGroupRowId(row)"
                chevron-class="h-3.5 w-3.5 transition-transform"
                region-class="min-w-0"
                class="mt-0.5 inline-flex h-6 w-6 shrink-0 items-center justify-center rounded text-muted-foreground hover:bg-muted/30 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                stop-propagation
                @update:open="toggleMessage(errorGroupRowId(row))"
                @keydown.stop
              >
                <span
                  data-testid="admin-errors-message-full"
                  class="min-w-0 max-w-xs whitespace-normal break-words font-medium"
                >{{ value || $t('views.AdminErrorsView.no_message') }}</span>
              </Disclosure>
              <span
                v-if="!isMessageExpanded(errorGroupRowId(row))"
                data-testid="admin-errors-message-truncated"
                class="min-w-0 max-w-xs truncate font-medium"
              >{{ value || $t('views.AdminErrorsView.no_message') }}</span>
            </div>
          </template>
          <template #cell-first_seen="{ value }">
            <span class="whitespace-nowrap text-muted-foreground">{{ formatErrorDate(value as string) }}</span>
          </template>
          <template #cell-last_seen="{ value }">
            <span class="whitespace-nowrap text-muted-foreground">{{ formatErrorDate(value as string) }}</span>
          </template>
          <template #cell-status="{ value }">
            <Badge v-if="statusBadgeVariant(value as string)" :variant="statusBadgeVariant(value as string)">
              {{ value }}
            </Badge>
            <span v-else class="badge">
              {{ value }}
            </span>
          </template>
          <template #cell-assignee="{ row }">
            <span class="text-xs text-muted-foreground font-mono">{{ formatErrorAssignee(row) }}</span>
          </template>
          <!-- FAR-2304: one-click canonical support reference per group, so a
               user reporting an error has a single thing to paste. The id is
               dynamic (per row), so it is not part of the product map's static
               testid inventory. -->
          <template #cell-support="{ row }">
            <Button
              variant="ghost"
              size="sm"
              :data-testid="`admin-errors-copy-support-${errorGroupRowId(row)}`"
              @click.stop="copyGroupSupport(row)"
              @keydown.stop
            >
              {{ copiedGroupId === errorGroupRowId(row) ? $t('views.AdminErrorsView.support_reference_copied') : $t('views.AdminErrorsView.copy_support_reference') }}
            </Button>
          </template>
        </DataTable>
      </div>

      <!-- Unattributed records: errors retained without any organisation, so
           they are never shown inside an organisation's error list. -->
      <div v-else>
        <DataTable
          :columns="unattributedColumns"
          :rows="groups"
          row-testid="admin-errors-unattributed-row"
          @row-click="row => navigateToDetail(unattributedRowId(row))"
        >
          <template #cell-status_code="{ value }">
            <Badge v-if="statusBadgeVariant(value as string)">{{ value }}</Badge>
            <span v-else>{{ value }}</span>
          </template>
          <template #cell-level="{ value }">
            <Badge :variant="levelBadgeVariant(value as string)">{{ value }}</Badge>
          </template>
          <template #cell-last_seen="{ value }">
            <span class="whitespace-nowrap text-muted-foreground">{{ formatErrorDate(value as string) }}</span>
          </template>
          <template #cell-first_seen="{ value }">
            <span class="whitespace-nowrap text-muted-foreground">{{ formatErrorDate(value as string) }}</span>
          </template>
          <template #cell-route="{ row }">
            <div class="flex flex-col gap-1">
              <span class="font-mono text-xs break-all">{{ unattributedRoute(row) }}</span>
              <span
                v-if="unattributedSample(row)"
                class="text-xs text-muted-foreground break-words"
              >{{ unattributedSample(row) }}</span>
            </div>
          </template>
          <template #cell-occurrence_count="{ value }">
            <span class="font-mono">{{ value }}</span>
          </template>
          <template #cell-correlation_id="{ value }">
            <span class="font-mono text-xs">{{ value || '—' }}</span>
          </template>
        </DataTable>
      </div>

      <div class="flex items-center justify-between">
        <span class="text-sm text-muted-foreground" data-testid="admin-errors-group-count">
          {{ $t('views.AdminErrorsView.group_count', { count: total }, total) }}
        </span>
        <div class="flex items-center gap-2">
          <Button
            variant="secondary"
            :disabled="offset <= 0"
            data-testid="admin-errors-previous-page"
            @click="prevPage"
          >
            {{ $t('common.previous') }}
          </Button>
          <span class="text-sm text-muted-foreground" data-testid="admin-errors-page-indicator">
            {{ $t('common.page_label', { page: currentPage }) }}
          </span>
          <Button
            variant="secondary"
            :disabled="offset + limit >= total"
            data-testid="admin-errors-next-page"
            @click="nextPage"
          >
            {{ $t('common.next') }}
          </Button>
        </div>
      </div>
    </template>
  </div>
  </FeatureGate>
</template>

<script setup lang="ts">
import PageHeader from '../components/shared/PageHeader.vue'
import FeatureGate from '../components/FeatureGate.vue'
import FilterBar from '../components/shared/FilterBar.vue'
import { ref, computed, watch } from 'vue'
import { watchDebounced, useIntervalFn } from '@vueuse/core'
import { useRoute, useRouter } from 'vue-router'
import {
  fetchErrorGroups,
  fetchInstanceErrorGroups,
  fetchSchedulerStarvation,
  isUnconfiguredSystemDatabaseError,
  type ErrorGroupSummary,
  type ErrorListResponse,
  type FetchErrorGroupsParams,
  type SchedulerStarvationResponse,
  type UnattributedErrorEvent,
  type UnattributedErrorListResponse,
} from '../lib/api/errors'
import { useCurrentUser } from '../composables/useCurrentUser'
import { useDataFetch } from '../composables/useDataFetch'
import ErrorAlert from '../components/shared/ErrorAlert.vue'
import Notice from '../components/shared/Notice.vue'
import { shortId } from '../utils/format'
import { buildErrorGroupSupportReference } from '../lib/supportReference'
import {
  errorGroupRowId,
  formatErrorAssignee,
  formatErrorDate,
  levelBadgeVariant,
  statusBadgeVariant,
} from '../utils/errorGroupPresentation'
import { formatApiError } from "../lib/api/formatError"
import { DataTable, type Column } from '../components/ui/data-table'
import Badge from '../components/ui/Badge.vue'
import BaseCard from '../components/ui/BaseCard.vue'
import EmptyState from '../components/shared/EmptyState.vue'
import Disclosure from '../components/ui/Disclosure.vue'
import SegmentedControl, { type SegmentedOption } from '../components/ui/SegmentedControl.vue'
import Button from '../components/ui/Button.vue'
import { useI18n } from 'vue-i18n'

const { t } = useI18n()
const router = useRouter()
const route = useRoute()
const { isSystemAdmin } = useCurrentUser()

const columns = computed<Column[]>(() => [
  { key: 'level_peak', label: t('views.AdminErrorsView.level') },
  { key: 'sample_message', label: t('views.AdminErrorsView.message') },
  { key: 'count', label: t('views.AdminErrorsView.count'), numeric: true },
  { key: 'first_seen', label: t('views.AdminErrorDetailView.first_seen') },
  { key: 'last_seen', label: t('views.AdminErrorDetailView.last_seen') },
  { key: 'status', label: t('views.AdminErrorsView.status') },
  { key: 'assignee', label: t('views.AdminErrorsView.assignee') },
  { key: 'support', label: t('views.AdminErrorsView.support_reference') },
])

// Unattributed records are aggregated by the backend around route + status +
// error class, so the table shows the group's read-only facts: route, numeric
// HTTP status, first/last seen timestamps, correlation id, occurrence count
// and the bounded message sample.
const unattributedColumns = computed<Column[]>(() => [
  { key: 'route', label: t('views.AdminErrorsView.route') },
  { key: 'status_code', label: t('views.AdminErrorsView.http_status') },
  { key: 'last_seen', label: t('views.AdminErrorsView.last_seen') },
  { key: 'first_seen', label: t('views.AdminErrorsView.first_seen') },
  { key: 'level', label: t('views.AdminErrorsView.level') },
  { key: 'occurrence_count', label: t('views.AdminErrorsView.count'), numeric: true },
  { key: 'correlation_id', label: t('views.AdminErrorsView.correlation_id') },
])

type FilterDefinition = { key: string; label: string; options: Array<{ value: string; label: string }> }

function buildFilter(key: string, labelKey: string, options: Array<[string, string]>): FilterDefinition {
  return {
    key,
    label: t(labelKey),
    options: options.map(([value, optionLabelKey]) => ({ value, label: t(optionLabelKey) })),
  }
}

// The unattributed scope filters by numeric HTTP status code (the backend
// rejects a non-integer status there with 422), so the status filter offers
// status codes rather than group statuses in that scope.
const unattributedStatusFilterOptions: Array<[string, string]> = [
  ['400', 'views.AdminErrorsView.http_status_400'],
  ['401', 'views.AdminErrorsView.http_status_401'],
  ['403', 'views.AdminErrorsView.http_status_403'],
  ['404', 'views.AdminErrorsView.http_status_404'],
  ['500', 'views.AdminErrorsView.http_status_500'],
  ['503', 'views.AdminErrorsView.http_status_503'],
]

// FAR-1547: the instance scope reads the SYSTEM_ORG_ID sentinel partition
// (system admin only). FAR-3815 adds the unattributed scope: records the
// backend retains with no organisation at all (pre-auth failures). The query
// param is the single source of truth so the scope survives the trip to the
// detail view and back; a forged ?scope= from a non-system-admin resolves to
// the tenant scope here AND is refused 403 by the backend, so a tenant can
// never see (or be shown) these rows.
const scope = computed<'organisation' | 'instance' | 'unattributed'>(() => {
  if (isSystemAdmin.value && route.query.scope === 'instance') return 'instance'
  if (isSystemAdmin.value && route.query.scope === 'unattributed') return 'unattributed'
  return 'organisation'
})
const isInstanceScope = computed(() => scope.value === 'instance')
const isUnattributedScope = computed(() => scope.value === 'unattributed')

const filterDefs = computed<FilterDefinition[]>(() => [
  buildFilter('level', 'views.AdminErrorsView.level', [
    ['error', 'views.AdminErrorsView.level_error'],
    ['warning', 'views.AdminErrorsView.level_warning'],
    ['critical', 'views.AdminErrorsView.level_critical'],
  ]),
  buildFilter('status', isUnattributedScope.value ? 'views.AdminErrorsView.http_status' : 'views.AdminErrorsView.status',
    isUnattributedScope.value
      ? unattributedStatusFilterOptions
      : [
          ['new', 'views.AdminErrorsView.status_new'],
          ['acknowledged', 'views.AdminErrorsView.status_acknowledged'],
          ['resolved', 'views.AdminErrorsView.status_resolved'],
          ['archived', 'views.AdminErrorsView.status_archived'],
        ],
  ),
  buildFilter('source', 'views.AdminErrorsView.source', [
    ['backend', 'views.AdminErrorsView.source_backend'],
    ['frontend', 'views.AdminErrorsView.source_frontend'],
    ['saq', 'views.AdminErrorsView.source_saq'],
    ['celery', 'views.AdminErrorsView.source_celery'],
  ]),
])

function setScope(next: 'organisation' | 'instance' | 'unattributed') {
  if (next === scope.value) return
  router.push({
    path: '/admin/errors',
    query: next === 'organisation' ? {} : { scope: next },
  })
}

const scopeOptions = computed<SegmentedOption<'organisation' | 'instance' | 'unattributed'>[]>(() => [
  { value: 'organisation', label: t('views.AdminErrorsView.scope_organisation'), testid: 'admin-errors-scope-organisation' },
  { value: 'instance', label: t('views.AdminErrorsView.scope_instance'), testid: 'admin-errors-scope-instance' },
  { value: 'unattributed', label: t('views.AdminErrorsView.scope_unattributed'), testid: 'admin-errors-scope-unattributed' },
])

function onScopeChange(value: string): void {
  if (value === 'organisation' || value === 'instance' || value === 'unattributed') setScope(value)
}

const limit = ref(20)
const offset = ref(0)
const currentPage = ref(1)

const filterLevel = ref('')
const filterStatus = ref('')
const filterSource = ref('')
const filterEnvironment = ref('')
const filterSearch = ref('')

watchDebounced(filterSearch, () => {
  currentPage.value = 1
  offset.value = 0
  void loadGroups()
}, { debounce: 300 })

// Auto-apply on dropdown filter changes (immediate)
watch([filterLevel, filterStatus, filterSource], () => {
  currentPage.value = 1
  offset.value = 0
  void loadGroups()
})

// FAR-1547: organisation scope reads the tenant partition (existing helper);
// instance scope reads the system-admin-only sentinel partition. Both share
// the same filters, pagination and rendering.
async function fetchGroups(): Promise<ErrorListResponse | UnattributedErrorListResponse> {
  const params = buildParams()
  if (isUnattributedScope.value) return fetchInstanceErrorGroups({ ...params, scope: 'unattributed' })
  if (!isInstanceScope.value) return fetchErrorGroups(params)
  return fetchInstanceErrorGroups({ ...params, scope: 'organisation' })
}

// A 503 from the unconfigured system database role is a normal install state,
// not a failure to retry: surface it as an explained, actionable empty state
// naming the missing configuration instead of the generic error alert.
const unattributedUnavailable = ref(false)

const { data: groupsData, loading, error, load: loadGroups } = useDataFetch<{ items: ErrorGroupSummary[] | UnattributedErrorEvent[]; total: number }>(
  () => {
    unattributedUnavailable.value = false
    return fetchGroups().then(
      d => ({ data: d }),
      e => {
        if (isUnattributedScope.value && isUnconfiguredSystemDatabaseError(e)) {
          unattributedUnavailable.value = true
        }
        return { error: { detail: `${t('views.AdminErrorsView.failed_to_load_error_groups')} ${formatApiError(e)}` } }
      },
    )
  },
  { initialValue: { items: [], total: 0 } },
)

const groups = computed(() => groupsData.value?.items ?? [])
const total = computed(() => groupsData.value?.total ?? 0)

// Scheduler-starvation banner (FAR-604): capacity-blocked pending runs never
// produce error events, so without this surface a pipeline stuck at its
// concurrency cap is invisible here. Fail-open: a starvation fetch failure
// renders nothing — never blocks the error-group dashboard. The banner must
// track a LIVE incident, not a mount-time snapshot (an operator staring at
// this page mid-wedge is exactly when fresh data matters), so the fetch is
// re-polled every 60s — useDataFetch's staleTime would otherwise freeze the
// data at the mount fetch (refetchOnWindowFocus is disabled app-wide).
const { data: starvationData, load: loadStarvation } = useDataFetch<SchedulerStarvationResponse>(
  // Instance scope reads the sentinel partition, which has no pipelines of its
  // own: the starvation query is tenant-scoped, so skip it rather than polling
  // the caller's org from the instance view.
  () => (isInstanceScope.value || isUnattributedScope.value
    ? Promise.resolve({ data: { items: [], total: 0, threshold_minutes: 10 } })
    : fetchSchedulerStarvation().then(
        d => ({ data: d }),
        e => ({ error: { detail: `${t('views.AdminErrorsView.failed_to_load_scheduler_starvation')} ${formatApiError(e)}` } }),
      )),
  { initialValue: { items: [], total: 0, threshold_minutes: 10 } },
)
useIntervalFn(loadStarvation, 60_000)

const starvationItems = computed(() => starvationData.value?.items ?? [])
const starvationThresholdMinutes = computed(() => starvationData.value?.threshold_minutes ?? 10)

// Per-row message expand state (FAR-655): client-side only — a row's full
// sample message is already in the list payload, so expanding wraps it inside
// the bounded column instead of navigating or refetching.
const expandedMessageIds = ref<Set<string>>(new Set())

function isMessageExpanded(id: string): boolean {
  return expandedMessageIds.value.has(id)
}

function toggleMessage(id: string) {
  const next = new Set(expandedMessageIds.value)
  if (next.has(id)) {
    next.delete(id)
  } else {
    next.add(id)
  }
  expandedMessageIds.value = next
}

// FAR-2304: per-row copy state. The reference itself is built by the shared
// helper; the list payload carries no `source` for a group (only the sample
// event on the detail payload does), so the reference omits that segment here
// rather than inventing one — the detail view's copy includes it.
const copiedGroupId = ref('')

// A scope switch re-queries against a different partition: reset pagination
// and the per-row expand state, then reload through the new scope's endpoint.
watch(scope, () => {
  currentPage.value = 1
  offset.value = 0
  // Group statuses and HTTP status codes share the `status` filter slot but
  // mean different things, so a scope switch clears the status filter.
  filterStatus.value = ''
  expandedMessageIds.value = new Set()
  copiedGroupId.value = ''
  void loadGroups()
})

async function copyGroupSupport(row: Record<string, unknown>) {
  const groupId = errorGroupRowId(row)
  if (!groupId) return
  const text = buildErrorGroupSupportReference({
    groupId,
    fingerprint: typeof row.fingerprint === 'string' ? row.fingerprint : '',
    level: typeof row.level_peak === 'string' ? row.level_peak : '',
    count: typeof row.count === 'number' ? row.count : Number(row.count ?? 0),
  })
  try {
    await navigator.clipboard.writeText(text)
    copiedGroupId.value = groupId
    setTimeout(() => {
      if (copiedGroupId.value === groupId) copiedGroupId.value = ''
    }, 2000)
  } catch (e) {
    console.warn('Failed to copy support reference', e)
  }
}

function formatStarvationAge(minutes: number): string {
  if (minutes < 120) return t('views.AdminErrorsView.scheduler_starvation_age_minutes', { minutes: Math.round(minutes) })
  return t('views.AdminErrorsView.scheduler_starvation_age_hours', { hours: Math.round((minutes / 60) * 10) / 10 })
}

function handleFilterUpdate(key: string, value: string) {
  if (key === 'level') filterLevel.value = value
  else if (key === 'status') filterStatus.value = value
  else if (key === 'source') filterSource.value = value
}

function buildParams(): FetchErrorGroupsParams {
  const params: FetchErrorGroupsParams = { limit: limit.value, offset: offset.value }
  if (filterLevel.value) params.level = filterLevel.value
  if (filterStatus.value) params.status = filterStatus.value
  if (filterSource.value) params.source = filterSource.value
  if (filterEnvironment.value) params.environment = filterEnvironment.value
  if (filterSearch.value) params.search = filterSearch.value
  return params
}

function resetFilters() {
  filterLevel.value = ''
  filterStatus.value = ''
  filterSource.value = ''
  filterEnvironment.value = ''
  filterSearch.value = ''
  currentPage.value = 1
  offset.value = 0
  void loadGroups()
}

function nextPage() {
  const newOffset = offset.value + limit.value
  if (newOffset >= total.value) return
  currentPage.value++
  offset.value = newOffset
  void loadGroups()
}

function prevPage() {
  const newOffset = Math.max(0, offset.value - limit.value)
  if (newOffset === offset.value) return
  currentPage.value--
  offset.value = newOffset
  void loadGroups()
}

function unattributedRowId(row: Record<string, unknown>): string {
  return typeof row.id === 'string' ? row.id : ''
}

function unattributedRoute(row: Record<string, unknown>): string {
  const route = row.route
  const method = row.method
  return typeof method === 'string' && method ? `${method} ${String(route ?? '')}` : String(route ?? '')
}

function unattributedSample(row: Record<string, unknown>): string {
  return typeof row.message === 'string' ? row.message : ''
}

function navigateToDetail(id: string) {
  if (isInstanceScope.value || isUnattributedScope.value) {
    router.push({ path: `/admin/errors/${id}`, query: { scope: scope.value } })
    return
  }
  router.push(`/admin/errors/${id}`)
}

/* onMounted handled by useDataFetch */
</script>
