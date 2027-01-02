<template>
  <div class="page-wide">
    <PageHeader :title="$t('views.RunsListView.runs')" :subtitle="$t('views.RunsListView.view_all_pipeline_executions')">
      <template #right>
        <FilterBar
          :search="{ placeholder: $t('views.RunsListView.search_by_pipeline_name') }"
          :search-value="filterSearch"
          :filters="filterDefinitions"
          :filter-values="{ status: filterStatus, trigger_type: filterTriggerType, pipeline_id: filterPipelineId, time: filterTime }"
          @update:search="filterSearch = $event"
          @update:filter="handleFilterUpdate"
        ></FilterBar>
      </template>
    </PageHeader>

    <!-- STATE-3 (ux-conformance): the column layout is known before the first
         row arrives, so the loading placeholder is a determinate table
         skeleton (shared TableSkeleton) instead of an indeterminate spinner.
         The column count is derived from runColumns — the same array DataTable
         renders its real <th> row from — so the placeholder can never desync
         from the real table. -->
    <TableSkeleton
      v-if="loading"
      :columns="runColumns.length"
      :rows="5"
      :aria-label="$t('common.loading')"
      data-testid="runs-list-loading"
    />

    <ErrorAlert
      v-else-if="error"
      :message="loadErrorMessage"
      :on-retry="loadRuns"
    />

    <template v-else>
      <section
        data-testid="runs-list-summary"
        :aria-label="$t('views.RunsListView.summary_label')"
        class="mb-4 flex flex-col gap-2 rounded-lg border border-border bg-card px-3 py-2 text-sm sm:flex-row sm:items-center sm:justify-between"
      >
        <div class="flex flex-wrap items-center gap-x-4 gap-y-1">
          <!-- FAR-3683: every figure in the summary describes the loaded page;
               the total figure states the list-wide total honestly so a page
               with no active runs never reads as if the whole list is empty. -->
          <span class="text-xs font-medium text-muted-foreground">{{ $t('views.RunsListView.summary_page_scope') }}</span>
          <span class="inline-flex items-baseline gap-1">
            <span data-testid="runs-list-summary-active" class="font-semibold tabular-nums">{{ summaryActive }}</span>
            <span class="text-muted-foreground">{{ $t('views.RunsListView.summary_active') }}</span>
          </span>
          <span class="inline-flex items-baseline gap-1">
            <span data-testid="runs-list-summary-total" class="font-semibold tabular-nums">{{ summaryLoaded }}</span>
            <span class="text-muted-foreground">{{ summaryTotalLabel }}</span>
          </span>
          <span data-testid="runs-list-summary-queue" aria-live="polite" class="text-muted-foreground">{{ queueSummary }}</span>
        </div>
        <div class="flex flex-wrap items-center gap-2">
          <Button
            v-if="hasActiveFilters"
            variant="secondary"
            size="sm"
            data-testid="runs-list-clear-filters"
            class="rounded-lg px-2 py-1 text-xs"
            @click="clearFilters"
          >{{ $t('views.RunsListView.clear_filters') }}</Button>
          <div class="flex items-center gap-2">
            <label for="runs-list-group-by-select" class="text-xs text-muted-foreground">{{ $t('views.RunsListView.group_by_label') }}</label>
            <AppSelect
              id="runs-list-group-by-select"
              :aria-label="$t('views.RunsListView.group_by_label')"
              :model-value="groupBy"
              :options="groupByOptions"
              option-label="label"
              option-value="value"
              data-testid="runs-list-group-by"
              class="w-full sm:w-auto sm:min-w-[140px]"
              @update:model-value="onGroupByChange"
            />
          </div>
        </div>
      </section>

      <!-- An emptied cursor page shows the empty state; the footer below
           still renders when the user can go back, so they are never stranded
           without Prev. -->
      <EmptyState
        v-if="runs.length === 0 && hasActiveFilters"
        data-testid="runs-list-no-matches"
        :title="$t('views.RunsListView.no_matching_runs')"
        :description="$t('views.RunsListView.no_matching_runs_description')"
      >
        <Button
          variant="secondary"
          data-testid="runs-list-no-matches-clear"
          class="rounded-lg px-3 py-1.5 text-sm"
          @click="clearFilters"
        >{{ $t('views.RunsListView.clear_filters') }}</Button>
      </EmptyState>

      <EmptyState
        v-else-if="runs.length === 0"
        data-testid="runs-list-empty"
        :title="$t('views.RunsListView.no_runs_found')"
        :description="$t('views.RunsListView.empty_state_description')"
      />

      <div v-else class="space-y-4">
        <section
          v-for="group in groups"
          :key="group.key"
          :data-testid="`runs-list-group-${group.key}`"
          class="rounded-lg border border-border"
        >
          <div
            v-if="groupBy !== 'none'"
            class="flex flex-wrap items-center justify-between gap-2 rounded-t-lg bg-muted/20 px-3 py-2"
          >
            <Button
              variant="plain"
              size="sm"
              type="button"
              class="min-w-0 justify-start gap-2 px-2 text-left text-sm font-medium"
              :aria-expanded="!isGroupCollapsed(group.key)"
              :aria-controls="`runs-list-group-panel-${group.key}`"
              :data-testid="`runs-list-group-toggle-${group.key}`"
              @click="toggleGroup(group.key)"
            >
              <ChevronDown v-if="!isGroupCollapsed(group.key)" class="h-4 w-4 shrink-0" aria-hidden="true" />
              <ChevronRight v-else class="h-4 w-4 shrink-0" aria-hidden="true" />
              <span class="truncate">{{ groupLabel(group) }}</span>
              <span class="text-xs font-normal text-muted-foreground">{{ groupRunCount(group.counts.total) }}</span>
            </Button>
            <div
              class="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs"
              :data-testid="`runs-list-group-counts-${group.key}`"
            >
              <span class="text-primary-text" :data-testid="`runs-list-group-active-${group.key}`">{{ group.counts.active }} {{ $t('views.RunsListView.group_active') }}</span>
              <span class="text-success-text" :data-testid="`runs-list-group-completed-${group.key}`">{{ group.counts.completed }} {{ $t('views.RunsListView.group_completed') }}</span>
              <span class="text-destructive-text" :data-testid="`runs-list-group-failed-${group.key}`">{{ group.counts.failed }} {{ $t('views.RunsListView.group_failed') }}</span>
            </div>
          </div>
          <div
            v-show="groupBy === 'none' || !isGroupCollapsed(group.key)"
            :id="`runs-list-group-panel-${group.key}`"
            class="overflow-hidden"
          >
        <DataTable
          :columns="runColumns"
          :rows="group.runs"
          :row-clickable="false"
          fit
        >
          <template #cell-pipeline_name="{ row }">
            <div class="flex min-w-0 flex-wrap items-center gap-1">
              <!-- FAR-1813: the pipeline name opens the VERSION this run
                   executed (?snapshot= from the run's own snapshot_id). The
                   run itself stays reachable through the adjacent link — the
                   name cell no longer carries run-detail navigation. -->
              <RunPipelineVersionLink
                :pipeline-id="(row as RunListItem).pipeline_id"
                :pipeline-name="(row as RunListItem).pipeline_name"
                :snapshot-id="snapshotIdOf(row)"
                :snapshot-version="snapshotVersionOf(row)"
                class="min-w-0 max-w-full truncate font-medium"
                :data-testid="`runs-list-view-${row.run_id}`"
              >{{ row.pipeline_name || $t('views.RunsListView.deleted_pipeline') }}</RunPipelineVersionLink>
              <router-link
                :to="`/runs/${row.run_id}`"
                class="text-xs text-muted-foreground hover:text-foreground hover:underline"
                :data-testid="`runs-list-open-${row.run_id}`"
              >{{ $t('views.RunsListView.view_run') }}</router-link>
            </div>
          </template>
          <template #cell-queue_priority="{ row }">
            <span
              :data-testid="`runs-list-priority-${row.run_id}`"
              :title="priorityTitle(row as RunListItem)"
              :aria-label="priorityTitle(row as RunListItem)"
              class="inline-flex items-center whitespace-nowrap rounded-full bg-muted px-2 py-0.5 text-xs font-medium text-muted-foreground"
            >{{ priorityBandName(row as RunListItem) }}</span>
          </template>
          <template #cell-status="{ value, row }">
            <div class="flex flex-wrap items-center gap-1">
              <span
                :class="runStatusBadgeClass(value as string)"
                class="inline-flex items-center px-2 py-0.5 rounded-full text-xs font-medium capitalize"
                :title="runStatusDescription(value as string, t, (row as RunListItem).error_code)"
                :aria-label="runStatusDescription(value as string, t, (row as RunListItem).error_code)"
              >
                {{ runStatusShortLabel(value as string, (row as RunListItem).error_code, $t, value as string) }}
              </span>
              <!-- STATE-5 (ux-conformance): a capacity-blocked run must say *why*
                   it is waiting, not just "queued". The cell keeps the short
                   label for scannability; the full reason is the accessible
                   name / hover text, matching the RunDetailView banner. -->
              <span
                v-if="(row as RunListItem).capacity?.waiting"
                :data-testid="`runs-list-queued-${row.run_id}`"
                :title="queuedCapacityReason((row as RunListItem).capacity, t)"
                :aria-label="queuedCapacityReason((row as RunListItem).capacity, t)"
                class="inline-flex items-center rounded-full bg-warning/10 px-2 py-0.5 text-xs font-medium text-warning-text capitalize"
              >{{ $t('views.RunsListView.queued') }}</span>
              <RunErrorTag
                v-if="(row as RunListItem).error_code"
                :code="(row as RunListItem).error_code"
                :detail="((row as RunListItem).error_detail as string | null | undefined)?.slice(0, 200)"
                :data-testid="`runs-list-error-${row.run_id}`"
              />
              <!-- FAR-1141: run provenance. A dispatched run must never read
                   indistinguishably from one Modulo executed itself, so the
                   badge renders whenever execution_origin is 'dispatched'.
                   Static label (the visible text IS the accessible name — no
                   role/aria-live needed); the hover title carries the full
                   explanation. -->
              <span
                v-if="isDispatchedRun((row as RunListItem).execution_origin)"
                :data-testid="`runs-list-dispatched-${row.run_id}`"
                :title="$t('common.execution_origin.dispatched_hint')"
                class="inline-flex items-center rounded-full bg-run-dispatched/10 px-2 py-0.5 text-xs font-medium text-run-dispatched-text dark:bg-run-dispatched-surface"
              >{{ $t('common.execution_origin.dispatched') }}</span>
            </div>
          </template>
          <template #cell-trigger_type="{ value }">
            <span class="text-xs text-muted-foreground">{{ triggerTypeLabel(value as string | null | undefined, t) }}</span>
          </template>
          <template #cell-heartbeat="{ row }">
            <span
              :data-testid="`runs-list-heartbeat-${row.run_id}`"
              :class="isListHeartbeatStale(row as RunListItem) ? 'text-warning-text font-medium' : 'text-muted-foreground'"
              class="text-xs whitespace-nowrap"
            >{{ heartbeatTextFor(row as RunListItem, now) }}</span>
          </template>
          <template #cell-run_number="{ value }">
            <span class="tabular-nums">{{ value ?? '—' }}</span>
          </template>
          <template #cell-started_at="{ value }">
            <span class="whitespace-nowrap text-muted-foreground">{{ formatRunDate(value as string) || '—' }}</span>
          </template>
          <template #cell-completed_at="{ value }">
            <span class="whitespace-nowrap text-muted-foreground">{{ formatRunDate(value as string) || '—' }}</span>
          </template>
          <template #cell-duration="{ row }">
            <span
              class="whitespace-nowrap tabular-nums text-muted-foreground"
              :data-testid="`runs-list-duration-${row.run_id}`"
            >
              <span
                v-if="isNonTerminalStatus(row.status as string) && row.started_at"
                aria-live="polite"
                class="tabular-nums"
              >{{ formatElapsed(row.started_at as string) }}</span>
              <span v-else>{{ formatDuration(row.started_at as string, row.completed_at as string) }}</span>
            </span>
          </template>
          <template #cell-total_cost_usd="{ value, row }">
            <span class="tabular-nums">
              <template v-if="aggregateCosts[row.run_id as string] != null">
                <span data-testid="runs-list-aggregate-cost">{{ formatMoney(aggregateCosts[row.run_id as string] as number, currencyCode, 4) }}</span>
                <span v-if="childCounts[row.run_id as string]" class="ml-1 text-xs text-muted-foreground">{{ $t('views.RunsListView.cost_includes_child_runs_count', childCounts[row.run_id as string]) }}</span>
                <span v-else class="ml-1 text-xs text-muted-foreground">{{ $t('views.RunsListView.cost_includes_child_runs') }}</span>
              </template>
              <span v-else>{{ value != null ? formatMoney(Number(value), currencyCode, 4) : '—' }}</span>
            </span>
          </template>
          <template #cell-warnings="{ row }">
            <RunWarningsBadge
              :run-id="row.run_id as string"
              :count="(row as RunListItem).warnings_count ?? 0"
            />
          </template>
          <template #cell-actions="{ row }">
            <div class="flex flex-wrap items-center justify-end gap-2">
              <button
                type="button"
                v-if="canCancelRun && isNonTerminalStatus(row.status as string)"
                :disabled="cancellingIds.has(row.run_id as string)"
                :data-testid="`runs-list-cancel-${row.run_id}`"
                class="inline-flex items-center gap-1 whitespace-nowrap rounded-lg border border-destructive/50 bg-destructive/10 px-2 py-1 text-xs font-medium text-destructive-text hover:bg-destructive/20 disabled:opacity-50"
                @click.stop="cancelRun(row as RunListItem)"
                @keydown.stop
              >
                <LoaderCircle v-if="cancellingIds.has(row.run_id as string)" aria-hidden="true" class="h-3.5 w-3.5 animate-spin" />
                <Square v-else aria-hidden="true" class="h-3.5 w-3.5" />
                {{ cancelLabel(row.run_id as string) }}
              </button>
              <button
                type="button"
                v-if="canRerunRun && isTerminalStatus(row.status as string) && row.pipeline_id"
                :disabled="rerunningIds.has(row.run_id as string)"
                :data-testid="`runs-list-rerun-${row.run_id}`"
                :aria-label="$t('views.RunsListView.rerun')"
                class="inline-flex items-center gap-1 whitespace-nowrap rounded-lg border border-input bg-background px-2 py-1 text-xs font-medium text-foreground hover:bg-accent disabled:opacity-50"
                @click.stop="rerunRun(row as RunListItem)"
                @keydown.stop
              >
                <LoaderCircle v-if="rerunningIds.has(row.run_id as string)" aria-hidden="true" class="h-3.5 w-3.5 animate-spin" />
                <RotateCcw v-else aria-hidden="true" class="h-3.5 w-3.5" />
                {{ rerunLabel(row.run_id as string) }}
              </button>
              <span
                v-if="cancelErrors[row.run_id as string]"
                :data-testid="`runs-list-cancel-error-${row.run_id}`"
                role="alert"
                class="text-xs text-destructive"
              >{{ cancelErrors[row.run_id as string] }}</span>
              <span
                v-if="rerunErrors[row.run_id as string]"
                :data-testid="`runs-list-rerun-error-${row.run_id}`"
                role="alert"
                class="text-xs text-destructive"
              >{{ rerunErrors[row.run_id as string] }}</span>
            </div>
          </template>
        </DataTable>
          </div>
        </section>
      </div>

    </template>

    <!-- FAR-2751: keep the footer OUTSIDE the loading swap above. Pagination's
         `page X of Y` label lives in a polite live region, and re-mounting that
         region with the new text already present is not announced by screen
         readers — only a text change inside a persistent node is. Rendering the
         footer here keeps the region mounted while a page load swaps the table
         for the skeleton. The controls are disabled rather than removed during
         that fetch, so the live region stays in the accessibility tree and the
         guards still drop a click that races the load. -->
    <div
      v-if="!error && (runs.length > 0 || cursorStack.length > 0)"
      class="flex items-center justify-between"
    >
      <span class="text-sm text-muted-foreground">
        {{ $t('views.RunsListView.run_count', total) }}
      </span>
      <Pagination
        :has-prev="canGoPrev && !loading"
        :has-next="canGoNext && !loading"
        :page-label="positionKnown ? $t('views.RunsListView.page_label', { page: pagePosition }) : null"
        :prev-label="$t('views.RunsListView.previous')"
        :next-label="$t('views.RunsListView.next')"
        prev-testid="runs-list-prev-page"
        next-testid="runs-list-next-page"
        status-testid="runs-list-page-label"
        @prev="prevPage"
        @next="nextPage"
      />
    </div>
  </div>
</template>

<script setup lang="ts">
import PageHeader from '../components/shared/PageHeader.vue'
import FilterBar from '../components/shared/FilterBar.vue'
import AppSelect from '../components/shared/AppSelect.vue'
import RunErrorTag from '../components/shared/RunErrorTag.vue'
import RunWarningsBadge from '../components/shared/RunWarningsBadge.vue'
import { ref, computed, watch, onUnmounted, onMounted } from 'vue'
import { useRoute, useRouter, type LocationQuery } from 'vue-router'
import { useRunSurfacePermissions } from '../composables/useRunSurfacePermissions'
import { fetchRuns, requestRunCancellation, requestRunRerun, type RunListItem } from '../lib/api/runs'
import { api } from '../lib/api/client'
import { useI18n } from 'vue-i18n'
import { useDataFetch } from '../composables/useDataFetch'
import ErrorAlert from '../components/shared/ErrorAlert.vue'
import { formatApiError } from '../lib/api/formatError'
import { DataTable, type Column } from '../components/ui/data-table'
import Button from '../components/ui/Button.vue'
import EmptyState from '../components/shared/EmptyState.vue'
import Pagination from '../components/shared/Pagination.vue'
import TableSkeleton from '../components/shared/TableSkeleton.vue'
import RunPipelineVersionLink from '../components/runs/RunPipelineVersionLink.vue'
import { runStatusBadgeClass, formatRunDate, heartbeatAgeSeconds, heartbeatDisplayText, isHeartbeatStale, triggerTypeLabel, runStatusDescription, runStatusShortLabel, isDispatchedRun, queuedCapacityReason } from '../utils/runUtils'
import { queuePriorityBandLabel, queuePriorityTitle } from '../utils/queuePriority'
import { RUN_STATUS, TRIGGER_TYPE } from '../constants/filters'
import { isNonTerminalStatus, isTerminalStatus } from '../constants/runStatuses'
import { formatMoney } from '../lib/money'
import { useOrgCurrency } from '../composables/useOrgCurrency'
import { LoaderCircle, Square, RotateCcw, ChevronDown, ChevronRight } from '@lucide/vue'
import {
  RUNS_TIME_FILTER_VALUES,
  RUNS_LIST_QUERY_KEYS,
  buildRunsParams,
  buildRunsQuery,
  hasActiveRunsFilters,
  normalizeGroupBy,
  normalizeTimeFilter,
  parseRunsFilters,
  persistRunsFilters,
  type RunsFilterState,
  type RunsGroupBy,
  type RunsTimeFilter,
} from '../utils/runsListFilters'
import { groupRuns, summariseRuns, type RunGroup } from '../utils/runGroups'

const route = useRoute()
const router = useRouter()
const { currencyCode, loadCurrency } = useOrgCurrency()
const { t } = useI18n()
const { canCancelRun, canRerunRun } = useRunSurfacePermissions()

// Single source of truth for the table layout: DataTable renders its real
// header from this array and the STATE-3 loading skeleton takes its column
// count from the same array, so the two can never silently desync.
const runColumns = computed<Column[]>(() => [
  // FAR-2365: percentage widths sum to 100 so the `fit` table (fixed layout
  // from `lg` up) compresses instead of pushing the trailing action column
  // off-screen. Low-priority columns drop out on narrower screens while the
  // table keeps its existing horizontal-scroll behaviour below `lg`.
  { key: 'pipeline_name', label: t('views.RunsListView.pipeline'), sortable: true, width: '11%' },
  { key: 'queue_priority', label: t('views.RunsListView.priority'), sortable: false, width: '7%' },
  { key: 'status', label: t('views.RunsListView.status'), sortable: true, width: '8%' },
  { key: 'trigger_type', label: t('views.RunsListView.trigger'), sortable: true, width: '7%' },
  { key: 'heartbeat', label: t('views.RunsListView.heartbeat'), sortable: false, width: '8%', hideBelow: 'xl' },
  { key: 'run_number', label: '#', numeric: true, sortable: true, width: '4%', hideBelow: '2xl' },
  { key: 'started_at', label: t('views.RunsListView.start'), sortable: true, width: '9%' },
  { key: 'completed_at', label: t('views.RunsListView.end'), sortable: true, width: '9%', hideBelow: 'xl' },
  { key: 'duration', label: t('views.RunsListView.duration'), width: '8%' },
  { key: 'total_cost_usd', label: t('views.RunsListView.cost'), numeric: true, sortable: true, width: '9%' },
  { key: 'warnings', label: t('views.RunsListView.warnings'), sortable: false, width: '5%', hideBelow: 'xl' },
  { key: 'actions', label: '', sortable: false, width: '15%' },
])

/**
 * FAR-1813: the run's OWN snapshot id, narrowed from the list item's
 * `Record<string, unknown>` shape (the field rides the payload but is not
 * declared on `RunListItem`). Returns null — never a placeholder — for a
 * missing/legacy snapshot so the pipeline link falls back to the live editor
 * instead of building a dead `?snapshot=null` target.
 */
function snapshotIdOf(row: unknown): string | null {
  const snap = (row as { snapshot_id?: unknown }).snapshot_id
  return typeof snap === 'string' && snap.length > 0 ? snap : null
}

/**
 * FAR-1813: the run's OWN snapshot version, narrowed from the list item's
 * `Record<string, unknown>` shape (the field rides the payload but is not
 * declared on `RunListItem`). Only a numeric payload value is forwarded; a
 * missing/legacy version is null — the component then renders NO chip rather
 * than a placeholder like `v0`. The chip's accept/reject rule (integer >= 1)
 * lives in the component so every run surface applies exactly one rule.
 */
function snapshotVersionOf(row: unknown): number | null {
  const ver = (row as { snapshot_version?: unknown }).snapshot_version
  return typeof ver === 'number' ? ver : null
}

function priorityBandName(row: RunListItem): string {
  return queuePriorityBandLabel(row.queue_priority, `run ${row.run_id} queue_priority`, t)
}

function priorityTitle(row: RunListItem): string {
  return queuePriorityTitle(row.queue_priority, `run ${row.run_id} queue_priority`, t)
}

const confirmingIds = ref(new Set<string>())
const cancellingIds = ref(new Set<string>())
const cancelErrors = ref<Record<string, string>>({})
const rerunConfirmingIds = ref(new Set<string>())
const rerunningIds = ref(new Set<string>())
const rerunErrors = ref<Record<string, string>>({})

const pageSize = 20

// Cursor-based pagination: the list walks pages via the opaque `next_cursor`
// the backend returns (keyset pagination), never via deep-page OFFSET. "Prev"
// pops a stack of previously visited cursors; there is no absolute page jump.
const cursor = ref(parseCursorParam(route.query.cursor))
const cursorStack = ref<Array<string | null>>([])
const pagePosition = ref(1)
// The visited-page count is only meaningful for in-session navigation — a
// deep link straight onto a cursor has no known position, so the label hides;
// a bare mount is page 1 by definition.
const positionKnown = ref(!cursor.value)

// FAR-3683: a URL carrying any recognised filter param is the complete shared
// filter set; a bare URL restores the caller's last-used filter set.
const initialFilters = parseRunsFilters(route.query as Record<string, unknown>, localStorage)
const filterStatus = ref(initialFilters.status)
const filterTriggerType = ref(initialFilters.triggerType)
const filterSearch = ref(initialFilters.search)
const filterPipelineId = ref(initialFilters.pipelineId)
const filterTime = ref<RunsTimeFilter>(initialFilters.time)
const groupBy = ref<RunsGroupBy>(initialFilters.groupBy)

function currentFilterState(): RunsFilterState {
  return {
    status: filterStatus.value,
    triggerType: filterTriggerType.value,
    search: filterSearch.value,
    pipelineId: filterPipelineId.value,
    time: filterTime.value,
    groupBy: groupBy.value,
  }
}

const hasActiveFilters = computed(() => hasActiveRunsFilters(currentFilterState()))

// Pipeline filter options: best-effort read, loaded once. A filter value that
// is not in the option list (e.g. a deep-linked deleted pipeline) stays
// selectable as its own fallback option so the control never looks empty.
interface PipelineOption { id?: unknown; name?: unknown }
const pipelineOptions = ref<Array<{ value: string; label: string }>>([])
async function loadPipelineOptions() {
  const res = await api.GET('/api/v1/pipelines', { params: { query: { page_size: 100 } } })
  if (res.error || !res.data) return
  const items = ((res.data as { items?: PipelineOption[] }).items ?? [])
  pipelineOptions.value = items
    .filter((item): item is { id: string; name: string } => typeof item.id === 'string' && typeof item.name === 'string')
    .map((item) => ({ value: item.id, label: item.name }))
}

const pipelineFilterOptions = computed(() => {
  const options = [...pipelineOptions.value]
  if (filterPipelineId.value && !options.some((option) => option.value === filterPipelineId.value)) {
    options.unshift({ value: filterPipelineId.value, label: filterPipelineId.value })
  }
  return options
})

const timeFilterOptions = computed(() => [
  ...RUNS_TIME_FILTER_VALUES.map((value) => ({
    value,
    label: t(`views.RunsListView.time_${value}`),
  })),
])

const filterDefinitions = computed(() => [
  {
    key: 'status',
    label: t('views.RunsListView.status_filter'),
    options: [
      { value: RUN_STATUS.PENDING, label: t('views.RunsListView.status_pending') },
      { value: RUN_STATUS.RUNNING, label: t('views.RunsListView.status_running') },
      { value: RUN_STATUS.AWAITING_HUMAN, label: t('views.RunsListView.status_awaiting_human') },
      { value: RUN_STATUS.HITL_PARKED, label: t('views.RunsListView.status_hitl_parked') },
      { value: RUN_STATUS.COMPLETE, label: t('views.RunsListView.status_complete') },
      { value: RUN_STATUS.FAILED, label: t('views.RunsListView.status_failed') },
      { value: RUN_STATUS.CANCELLED, label: t('views.RunsListView.status_cancelled') },
      { value: RUN_STATUS.CHECK_FAILED, label: t('views.RunsListView.status_check_failed') },
      { value: RUN_STATUS.STALLED, label: t('views.RunsListView.status_stalled') },
      { value: RUN_STATUS.REJECTED, label: t('views.RunsListView.status_rejected') },
    ],
  },
  {
    key: 'trigger_type',
    label: t('views.RunsListView.trigger_type_filter'),
    options: [
      { value: TRIGGER_TYPE.MANUAL, label: t('views.RunsListView.trigger_manual') },
      { value: TRIGGER_TYPE.WEBHOOK, label: t('views.RunsListView.trigger_webhook') },
      { value: TRIGGER_TYPE.CRON, label: t('views.RunsListView.trigger_cron') },
      { value: TRIGGER_TYPE.POLLING, label: t('views.RunsListView.trigger_polling') },
      { value: TRIGGER_TYPE.AGENT_SIGNAL, label: t('views.RunsListView.trigger_agent_signal') },
      { value: TRIGGER_TYPE.ONGOING, label: t('views.RunsListView.trigger_ongoing') },
      { value: TRIGGER_TYPE.CORRECTION, label: t('views.RunsListView.trigger_correction') },
      { value: TRIGGER_TYPE.RERUN, label: t('views.RunsListView.trigger_rerun') },
      { value: TRIGGER_TYPE.OBSERVABILITY_ALERT, label: t('views.RunsListView.trigger_observability_alert') },
    ],
  },
  {
    key: 'pipeline_id',
    label: t('views.RunsListView.pipeline_filter'),
    options: pipelineFilterOptions.value,
  },
  {
    key: 'time',
    label: t('views.RunsListView.time_filter'),
    options: timeFilterOptions.value,
  },
])

const groupByOptions = computed(() => [
  { value: 'pipeline', label: t('views.RunsListView.group_by_pipeline') },
  { value: 'status', label: t('views.RunsListView.group_by_status') },
  { value: 'none', label: t('views.RunsListView.group_by_none') },
])

function parseCursorParam(raw: unknown): string | null {
  return typeof raw === 'string' && raw.length > 0 ? raw : null
}

function syncQuery() {
  const query: LocationQuery = { ...route.query }
  // `page` is the retired offset param — scrub it so stale deep links clean up.
  delete query.page
  for (const key of RUNS_LIST_QUERY_KEYS) delete query[key]
  Object.assign(query, buildRunsQuery(currentFilterState(), cursor.value))
  router.replace({ query })
}

function buildParams() {
  return buildRunsParams(currentFilterState(), { pageSize, cursor: cursor.value })
}

const { data: runsData, loading, error, load: loadRuns } = useDataFetch<{ items: RunListItem[]; total: number; next_cursor: string | null; has_more: boolean }>(
  () => fetchRuns(buildParams()).then(
    d => ({ data: d }),
    e => ({ error: { detail: t('views.RunsListView.failed_to_load_runs', { detail: formatApiError(e) }) } }),
  ),
  { initialValue: { items: [] as RunListItem[], total: 0, next_cursor: null, has_more: false } },
)

const loadErrorMessage = computed(() => error.value
  ? `${formatApiError(error.value)} ${t('views.RunsListView.load_error_recovery')}`
  : '')

const runs = computed(() => runsData.value?.items ?? [])
const total = computed(() => runsData.value?.total ?? 0)
const nextCursor = computed(() => runsData.value?.next_cursor ?? null)
const hasMore = computed(() => runsData.value?.has_more ?? false)
const canGoNext = computed(() => hasMore.value && !!nextCursor.value)
const canGoPrev = computed(() => cursorStack.value.length > 0)

function resetPagination() {
  cursor.value = null
  cursorStack.value = []
  pagePosition.value = 1
  positionKnown.value = true
}

// Live elapsed runtime for executing runs: a 1-second tick re-renders the
// duration cell only while non-terminal runs with a started_at are visible.
const now = ref(Date.now())
let elapsedTimer: ReturnType<typeof setInterval> | null = null

const hasElapsedRuns = computed(() =>
  runs.value.some((r) =>
    isNonTerminalStatus(r.status) && (!!r.started_at || !!r.heartbeat_at),
  ),
)

watch(hasElapsedRuns, (active) => {
  if (active && !elapsedTimer) {
    now.value = Date.now()
    elapsedTimer = setInterval(() => { now.value = Date.now() }, 1000)
  } else if (!active && elapsedTimer) {
    clearInterval(elapsedTimer)
    elapsedTimer = null
  }
}, { immediate: true })

onUnmounted(() => {
  if (elapsedTimer) {
    clearInterval(elapsedTimer)
    elapsedTimer = null
  }
  if (searchDebounceTimer) {
    clearTimeout(searchDebounceTimer)
    searchDebounceTimer = null
  }
})

onMounted(() => {
  void loadPipelineOptions()
  const query: LocationQuery = { ...route.query }
  let needsSync = query.page !== undefined
  delete query.page
  // A bare (or stale-page) mount restores last-used filters; normalise the
  // URL whenever its tracked params differ from the effective state so a
  // copied URL always reproduces what is on screen. A bare mount with default
  // filters writes nothing; a bare mount with restored stored filters writes
  // those filters into the URL.
  const tracked: Record<string, string> = buildRunsQuery(currentFilterState(), cursor.value)
  for (const key of RUNS_LIST_QUERY_KEYS) {
    const current = route.query[key]
    const currentValue = typeof current === 'string' && current.length > 0 ? current : undefined
    if ((tracked[key] ?? undefined) !== (currentValue ?? undefined)) {
      needsSync = true
      break
    }
  }
  if (!needsSync) return
  for (const key of RUNS_LIST_QUERY_KEYS) delete query[key]
  Object.assign(query, tracked)
  router.replace({ query })
})

function aggregateCostValue(run: RunListItem): number | null {
  if (run.aggregate_cost_usd == null || run.aggregate_cost_usd === '') return null
  const aggregate = Number(run.aggregate_cost_usd)
  if (!Number.isFinite(aggregate)) return null
  const own = run.total_cost_usd == null ? 0 : Number(run.total_cost_usd)
  const ownSafe = Number.isFinite(own) ? own : 0
  if (Math.abs(aggregate - ownSafe) < 1e-9) return null
  return aggregate
}

const aggregateCosts = computed<Record<string, number>>(() => {
  const byRunId: Record<string, number> = {}
  for (const run of runs.value) {
    const value = aggregateCostValue(run)
    if (value != null) byRunId[run.run_id] = value
  }
  return byRunId
})


const childCounts = computed<Record<string, number>>(() => {
  const byRunId: Record<string, number> = {}
  for (const run of runs.value) {
    const count = run.child_runs_count
    if (Number.isInteger(count) && (count ?? 0) > 0) byRunId[run.run_id] = count as number
  }
  return byRunId
})

watch([filterStatus, filterTriggerType, filterSearch, filterPipelineId, filterTime, groupBy], () => {
  persistRunsFilters(localStorage, currentFilterState())
})

// FAR-3683: grouping state (client-side, over the loaded page).
const collapsedGroups = ref<Set<string>>(new Set())

function isGroupCollapsed(key: string): boolean {
  return collapsedGroups.value.has(key)
}

function toggleGroup(key: string) {
  const next = new Set(collapsedGroups.value)
  if (next.has(key)) next.delete(key)
  else next.add(key)
  collapsedGroups.value = next
}

const groups = computed<RunGroup[]>(() => groupRuns(runs.value, groupBy.value))

function groupLabel(group: RunGroup): string {
  if (group.statusCategory) return t(`views.RunsListView.status_group_${group.statusCategory}`)
  return group.pipelineName || t('views.RunsListView.deleted_pipeline')
}

function groupRunCount(count: number): string {
  return t('views.RunsListView.group_run_count', { count }, count)
}

const summaryActive = computed(() => summariseRuns(runs.value).active)
const summaryLoaded = computed(() => runs.value.length)
const summaryTotalLabel = computed(() =>
  total.value > summaryLoaded.value
    ? t('views.RunsListView.summary_total_of', { total: total.value })
    : t('views.RunsListView.summary_total'),
)
const queueSummary = computed(() => {
  const waiting = runs.value.filter((run) => run.capacity?.waiting === true).length
  if (waiting > 0) return t('views.RunsListView.summary_queue_waiting', { count: waiting }, waiting)
  const queued = runs.value.filter((run) => run.status === RUN_STATUS.PENDING).length
  if (queued > 0) return t('views.RunsListView.summary_queue_queued', { count: queued }, queued)
  return t('views.RunsListView.summary_queue_clear')
})

function onGroupByChange(value: unknown) {
  groupBy.value = normalizeGroupBy(value)
  syncQuery()
}

const SEARCH_DEBOUNCE_MS = 300
let searchDebounceTimer: ReturnType<typeof setTimeout> | null = null

watch(filterSearch, () => {
  if (searchDebounceTimer) clearTimeout(searchDebounceTimer)
  searchDebounceTimer = setTimeout(() => {
    resetPagination()
    void loadRuns()
    syncQuery()
  }, SEARCH_DEBOUNCE_MS)
})

function handleFilterUpdate(key: string, value: string) {
  if (key === 'status') filterStatus.value = value
  else if (key === 'trigger_type') filterTriggerType.value = value
  else if (key === 'pipeline_id') filterPipelineId.value = value
  else if (key === 'time') filterTime.value = normalizeTimeFilter(value)
  resetPagination()
  void loadRuns()
  syncQuery()
}

function clearFilters() {
  if (searchDebounceTimer) {
    clearTimeout(searchDebounceTimer)
    searchDebounceTimer = null
  }
  filterStatus.value = ''
  filterTriggerType.value = ''
  filterSearch.value = ''
  filterPipelineId.value = ''
  filterTime.value = ''
  resetPagination()
  void loadRuns()
  syncQuery()
}

function nextPage() {
  if (loading.value) return
  if (!canGoNext.value) return
  cursorStack.value = [...cursorStack.value, cursor.value]
  cursor.value = nextCursor.value
  pagePosition.value += 1
  positionKnown.value = true
  void loadRuns()
  syncQuery()
}

function prevPage() {
  if (loading.value) return
  if (cursorStack.value.length === 0) return
  const stack = [...cursorStack.value]
  cursor.value = stack.pop() ?? null
  cursorStack.value = stack
  pagePosition.value = Math.max(1, pagePosition.value - 1)
  positionKnown.value = true
  void loadRuns()
  syncQuery()
}

function cancelLabel(runId: string): string {
  if (cancellingIds.value.has(runId)) return t('views.RunsListView.stopping')
  if (confirmingIds.value.has(runId)) return t('views.RunsListView.stop_confirm')
  return t('views.RunsListView.stop')
}

async function cancelRun(run: RunListItem) {
  const runId = run.run_id
  if (!isNonTerminalStatus(run.status)) return
  if (cancellingIds.value.has(runId)) return
  if (!confirmingIds.value.has(runId)) {
    confirmingIds.value = new Set([...confirmingIds.value, runId])
    return
  }
  confirmingIds.value = new Set([...confirmingIds.value].filter((id) => id !== runId))
  cancellingIds.value = new Set([...cancellingIds.value, runId])
  cancelErrors.value = { ...cancelErrors.value, [runId]: '' }
  try {
    const { error } = await requestRunCancellation(runId, t('views.RunsListView.cancel_failed'))
    if (error) {
      cancelErrors.value = { ...cancelErrors.value, [runId]: error }
      return
    }
    if (runsData.value) {
      runsData.value = {
        ...runsData.value,
        items: runsData.value.items.map((r) => (r.run_id === runId ? { ...r, status: 'cancelled' } : r)),
      }
    }
    await loadRuns()
  } finally {
    cancellingIds.value = new Set([...cancellingIds.value].filter((id) => id !== runId))
  }
}

function rerunLabel(runId: string): string {
  if (rerunningIds.value.has(runId)) return t('views.RunsListView.rerunning')
  if (rerunConfirmingIds.value.has(runId)) return t('views.RunsListView.rerun_confirm')
  return t('views.RunsListView.rerun')
}

async function rerunRun(run: RunListItem) {
  const runId = run.run_id
  if (!isTerminalStatus(run.status)) return
  if (rerunningIds.value.has(runId)) return
  // Two-click confirm per row (mirrors cancel): always warn, since the list
  // does not know the pipeline's idempotency flag without a per-row fetch.
  if (!rerunConfirmingIds.value.has(runId)) {
    rerunConfirmingIds.value = new Set([...rerunConfirmingIds.value, runId])
    return
  }
  rerunConfirmingIds.value = new Set([...rerunConfirmingIds.value].filter((id) => id !== runId))
  rerunningIds.value = new Set([...rerunningIds.value, runId])
  rerunErrors.value = { ...rerunErrors.value, [runId]: '' }
  try {
    const { runId: newRunId, error } = await requestRunRerun(runId, t('views.RunsListView.rerun_failed'))
    if (error) {
      rerunErrors.value = { ...rerunErrors.value, [runId]: error }
      return
    }
    if (newRunId) router.push(`/runs/${newRunId}`)
  } finally {
    rerunningIds.value = new Set([...rerunningIds.value].filter((id) => id !== runId))
  }
}

void loadCurrency()

function formatDuration(startIso: string | null | undefined, endIso: string | null | undefined): string {
  if (!startIso || !endIso) return '—'
  const start = new Date(startIso)
  const end = new Date(endIso)
  if (Number.isNaN(start.getTime()) || Number.isNaN(end.getTime())) return '—'
  let totalSeconds = Math.max(0, Math.round((end.getTime() - start.getTime()) / 1000))
  const hours = Math.floor(totalSeconds / 3600)
  totalSeconds -= hours * 3600
  const minutes = Math.floor(totalSeconds / 60)
  const seconds = totalSeconds % 60
  if (hours > 0) return `${hours}h ${String(minutes).padStart(2, '0')}m`
  if (minutes > 0) return `${minutes}m ${String(seconds).padStart(2, '0')}s`
  return `${seconds}s`
}

function formatElapsed(startIso: string): string {
  return `${formatDuration(startIso, new Date(now.value).toISOString())} ${t('views.RunsListView.elapsed')}`
}

function heartbeatAgeFor(run: RunListItem, nowMs: number): number | null {
  return heartbeatAgeSeconds(run.heartbeat_at, run.status, nowMs)
}

function isListHeartbeatStale(run: RunListItem): boolean {
  return isHeartbeatStale(heartbeatAgeFor(run, now.value))
}

// FAR-1839: the heartbeat cell renders the absolute last-heartbeat time for a
// terminal run (the backend keeps heartbeat_at; only a re-dispatch clears it)
// and the humanized age for a live one, via the same shared formatter the run
// detail uses — a terminal run must not read as "—".
function heartbeatTextFor(run: RunListItem, nowMs: number): string {
  return heartbeatDisplayText(run.heartbeat_at, run.status, nowMs, t, formatRunDate)
}

</script>
