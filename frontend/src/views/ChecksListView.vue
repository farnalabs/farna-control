<template>
  <FeatureGate feature-name="eval_system" show-disabled>
    <div class="page-wide pt-4">
      <PageHeader
        :title="$t('views.ChecksListView.title')"
        :subtitle="$t('views.ChecksListView.subtitle')"
        :tabs="checkPageTabs"
      >
        <template #right>
          <Button
            v-if="canWriteChecks"
            variant="primary"
            data-testid="checks-list-new"
            class="rounded-lg bg-primary px-4 py-2 text-sm font-medium text-primary-foreground hover:bg-primary/90 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
            @click="openEditor()"
          >
            {{ $t('views.ChecksListView.new_check') }}
          </Button>
        </template>
      </PageHeader>

      <FilterBar
        :filters="filterDefs"
        :filter-values="{ pipeline_id: filterPipelineId, check_type: filterCheckType }"
        @update:filter="handleFilterUpdate"
      />

      <!-- Skeleton rows (STATE-3): the shared DataTable renders pulse
           placeholders, so a slow fetch never shows an unqualified spinner.
           The pending load is announced by a native <output> (implicit status
           role, Web:S6819); the skeleton table itself is decorative and the
           container may only hold phrasing content, so <output> wraps the
           status text rather than the block-level skeleton. `aria-busy` sits
           on the skeleton it actually describes, never on the live region's
           ancestor - a busy ancestor defers the pending-load announcement
           until it clears (the wrapper unmounts instead). -->
      <div v-if="loading" data-testid="checks-list-loading">
        <output class="sr-only" aria-live="polite">{{ $t('views.ChecksListView.loading') }}</output>
        <div aria-hidden="true" aria-busy="true">
          <DataTable :columns="columns" :rows="[]" :loading="true" :loading-rows="5" :row-clickable="false" />
        </div>
      </div>

      <ErrorAlert v-else-if="error" :message="error" :on-retry="loadChecks" />

      <!-- Two distinct empty states: a genuinely empty organisation needs the
           concept explained and a way to start; a filtered-to-nothing result
           only needs the filters cleared. -->
      <EmptyState
        v-else-if="items.length === 0 && !hasFilters"
        data-testid="checks-list-empty"
        :title="$t('views.ChecksListView.empty_title')"
        :description="$t('views.ChecksListView.empty_body')"
      >
        <Button
          v-if="canWriteChecks"
          variant="primary"
          data-testid="checks-list-empty-cta"
          class="rounded-lg bg-primary px-4 py-2 text-sm font-medium text-primary-foreground hover:bg-primary/90 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          @click="openEditor()"
        >
          {{ $t('views.ChecksListView.empty_cta') }}
        </Button>
      </EmptyState>

      <EmptyState
        v-else-if="items.length === 0"
        data-testid="checks-list-filtered-empty"
        :title="$t('views.ChecksListView.filtered_empty_title')"
        :description="$t('views.ChecksListView.filtered_empty_body')"
      >
        <Button
          variant="secondary"
          data-testid="checks-list-reset"
          class="rounded-lg border border-input bg-background px-4 py-2 text-sm font-medium hover:bg-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          @click="resetFilters"
        >
          {{ $t('views.ChecksListView.reset_filters') }}
        </Button>
      </EmptyState>

      <template v-else>
        <DataTable
          :columns="columns"
          :rows="rows"
          row-testid="checks-list-row"
          :row-clickable="canWriteChecks"
          @row-click="row => openEditor(row.pipeline_id as string, row.id as string)"
        >
          <template #cell-pipeline="{ row }">
            <span class="min-w-0 truncate">{{ pipelineLabel(row.pipeline_id as string) }}</span>
          </template>
          <template #cell-node="{ row }">
            <span
              v-if="row.node_id"
              :title="nodeCellTitle(row.pipeline_id as string, row.node_id as string)"
              :class="nodeCellIsFallback(row.pipeline_id as string, row.node_id as string) ? 'font-mono text-xs text-muted-foreground' : ''"
            >{{ nodeCellLabel(row.pipeline_id as string, row.node_id as string) }}</span>
            <span v-else class="text-muted-foreground">{{ $t('views.ChecksListView.node_all_outputs') }}</span>
          </template>
          <template #cell-check_type="{ row }">
            <span class="inline-block rounded bg-primary/10 px-2 py-0.5 text-xs font-medium text-primary-text">
              {{ checkTypeLabel(row.check_type as string) }}
            </span>
          </template>
          <template #cell-judging="{ row }">
            <span class="text-muted-foreground">{{ row.judging || '—' }}</span>
          </template>
          <template #cell-pass_threshold="{ row }">
            <span class="font-mono text-xs">{{ formatThreshold(row.pass_threshold as number | null | undefined) }}</span>
          </template>
          <template #cell-version="{ row }">
            <span class="font-mono text-xs">{{ row.version }}</span>
          </template>
        </DataTable>

        <div class="mt-4 flex items-center justify-between">
          <span class="text-sm text-muted-foreground" data-testid="checks-list-count">
            {{ $t('views.ChecksListView.showing_count', { count: items.length, total }) }}
          </span>
          <div class="flex items-center gap-2">
            <Button
              variant="secondary"
              :disabled="page <= 1"
              data-testid="checks-list-previous-page"
              class="rounded-lg border border-input bg-background px-4 py-2 text-sm font-medium hover:bg-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:cursor-not-allowed disabled:opacity-30"
              @click="prevPage"
            >
              {{ $t('common.previous') }}
            </Button>
            <span class="text-sm text-muted-foreground" data-testid="checks-list-page-indicator">
              {{ $t('common.page_label', { page }) }}
            </span>
            <Button
              variant="secondary"
              :disabled="page * PAGE_SIZE >= total"
              data-testid="checks-list-next-page"
              class="rounded-lg border border-input bg-background px-4 py-2 text-sm font-medium hover:bg-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:cursor-not-allowed disabled:opacity-30"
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
import { computed, onMounted, ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import { useRouter } from 'vue-router'
import FeatureGate from '../components/FeatureGate.vue'
import PageHeader from '../components/shared/PageHeader.vue'
import FilterBar from '../components/shared/FilterBar.vue'
import ErrorAlert from '../components/shared/ErrorAlert.vue'
import EmptyState from '../components/shared/EmptyState.vue'
import Button from '../components/ui/Button.vue'
import { DataTable, type Column, type DataTableRow } from '../components/ui/data-table'
import { api } from '../lib/api/client'
import { formatApiError } from '../lib/api/formatError'
import { usePlanStore } from '../stores/planStore'
import { shortId } from '../utils/format'
import { usePipelineNodeLabels } from '../composables/usePipelineNodeLabels'

const { t } = useI18n()
const router = useRouter()
const { ensureNodeLabels, nodeLabel, nodeLabelsUnavailable } = usePipelineNodeLabels()
const planStore = usePlanStore()
void planStore.fetchPermissions()

/**
 * FAR-2609: the permissions the editor's save path enforces, mirrored from the
 * route dependencies in `backend/src/farna/api/routes/checks.py`
 * (`POST /api/v1/checks` -> `check.definition.create`,
 * `PUT /api/v1/checks/{check_id}` -> `check.definition.update`; both operator).
 *
 * The caller-scoped list from `GET /api/v1/auth/permissions` is resolved from
 * the same registry `require_permission` compares against, so "can this caller
 * save an check" has one definition. `check.list` is deliberately absent: it
 * resolves to viewer, so gating on it is what routed viewers into a form that
 * 403'd on save. The store fails closed (an unresolved list denies), so the
 * write affordances never flash enabled for a viewer.
 */
const CHECK_WRITE_PERMISSIONS = ['check.definition.create', 'check.definition.update'] as const

const canWriteChecks = computed(() =>
  CHECK_WRITE_PERMISSIONS.some(permission => planStore.userPermissions.includes(permission)),
)

const PAGE_SIZE = 25

interface PipelineItem {
  id: string
  name: string
}

interface CheckItem {
  id: string
  pipeline_id: string
  node_id: string | null
  name: string
  check_type: string
  pass_threshold?: number | null
  version?: number
  judge?: { display?: string } | null
}

type CheckTypeOption = { value: string; labelKey: string }

const CHECK_TYPES: CheckTypeOption[] = [
  { value: 'model_judge', labelKey: 'views.ChecksListView.type_model_judge' },
  { value: 'regex', labelKey: 'views.ChecksListView.type_regex' },
  { value: 'json_schema', labelKey: 'views.ChecksListView.type_json_schema' },
  { value: 'custom_function', labelKey: 'views.ChecksListView.type_custom_function' },
  { value: 'human_set', labelKey: 'views.ChecksListView.type_human_set' },
  { value: 'diff_policy', labelKey: 'views.ChecksListView.type_diff_policy' },
  { value: 'guardrail', labelKey: 'views.ChecksListView.type_guardrail' },
]

const pipelines = ref<PipelineItem[]>([])
const items = ref<CheckItem[]>([])
const total = ref(0)
const page = ref(1)
const loading = ref(false)
const error = ref<string | null>(null)

const filterPipelineId = ref('')
const filterCheckType = ref('')

const hasFilters = computed(() => filterPipelineId.value !== '' || filterCheckType.value !== '')

// The editor tab is a route INTO the write surface, so it is only offered to a
// caller who can save; leaving it visible would bounce a viewer straight off
// `/checks/editor`'s permission gate to the dashboard (FAR-2609).
const checkPageTabs = computed(() => {
  const tabs = [{ label: t('views.ChecksListView.tabs_all'), to: '/checks' }]
  if (canWriteChecks.value) {
    tabs.push({ label: t('views.ChecksListView.tabs_editor'), to: '/checks/editor' })
  }
  tabs.push({ label: t('views.ChecksListView.tabs_proposals'), to: '/checks/proposals' })
  return tabs
})

const columns = computed<Column[]>(() => [
  { key: 'name', label: t('views.ChecksListView.column_name'), width: '24%' },
  { key: 'pipeline', label: t('views.ChecksListView.column_pipeline') },
  { key: 'node', label: t('views.ChecksListView.column_node'), hideBelow: 'md' },
  { key: 'check_type', label: t('views.ChecksListView.column_type') },
  { key: 'judging', label: t('views.ChecksListView.column_judging'), hideBelow: 'lg' },
  { key: 'pass_threshold', label: t('views.ChecksListView.column_pass_threshold'), numeric: true, hideBelow: 'md' },
  { key: 'version', label: t('views.ChecksListView.column_version'), numeric: true, hideBelow: 'lg' },
])

const filterDefs = computed(() => [
  {
    key: 'pipeline_id',
    // FilterBar renders a filter's label verbatim as the closed/reset option
    // when it already starts with "All " (otherwise it prefixes "All " to the
    // key, which read as "All pipeline_id"). The label is also the column
    // header for this filter, so it names the whole set.
    label: t('views.ChecksListView.filter_pipelines'),
    options: pipelines.value.map(p => ({ value: p.id, label: p.name })),
  },
  {
    key: 'check_type',
    label: t('views.ChecksListView.filter_types'),
    options: CHECK_TYPES.map(option => ({ value: option.value, label: t(option.labelKey) })),
  },
])

const rows = computed<DataTableRow[]>(() =>
  items.value.map(item => ({
    id: item.id,
    name: item.name,
    pipeline: item.pipeline_id,
    pipeline_id: item.pipeline_id,
    node_id: item.node_id,
    check_type: item.check_type,
    judging: item.judge?.display ?? '',
    pass_threshold: item.pass_threshold ?? null,
    version: item.version ?? 1,
  })),
)

function pipelineLabel(pipelineId: string): string {
  const match = pipelines.value.find(p => p.id === pipelineId)
  return match?.name ?? shortId(pipelineId)
}

// Node labels live in each pipeline's graph, joined here for the rows on this
// page (label -> node_type -> short id). The join is bounded to ONE graph read
// per distinct pipeline and never fails the page: a failed read keeps the short
// id and puts the full id in the cell's title.
function nodeCellLabel(pipelineId: string, nodeId: string): string {
  return nodeLabel(pipelineId, nodeId) ?? shortId(nodeId)
}

function nodeCellIsFallback(pipelineId: string, nodeId: string): boolean {
  return nodeLabel(pipelineId, nodeId) === null
}

function nodeCellTitle(pipelineId: string, nodeId: string): string | undefined {
  return nodeLabelsUnavailable(pipelineId) ? nodeId : undefined
}

function refreshNodeLabels(): void {
  // Only a row bound to a node needs its pipeline's graph; a page of
  // all-outputs rows reads no graphs at all.
  const pipelineIds = items.value
    .filter(item => typeof item.node_id === 'string' && item.node_id !== '')
    .map(item => item.pipeline_id)
  // An check row can outlive its pipeline (the row keeps its pipeline_id after
  // a delete). A graph read for such an id can only 404, so request graphs only
  // for pipelines the loaded pipeline list actually returned; a stale row keeps
  // its short-id fallback.
  void ensureNodeLabels(pipelineIds, pipelines.value.map(p => p.id))
}

function checkTypeLabel(checkType: string): string {
  const option = CHECK_TYPES.find(o => o.value === checkType)
  return option ? t(option.labelKey) : checkType
}

function formatThreshold(value: number | null | undefined): string {
  return value === null || value === undefined ? '—' : value.toFixed(2)
}

async function loadPipelines(): Promise<void> {
  try {
    // The API defaults to page_size 20: without this a pipeline past the first
    // page cannot be filtered to, its checks show a raw id instead of a name,
    // and a valid editor deep link would be rejected. 100 is the house
    // convention for an "all of them" selector read (AdminRunRetentionView).
    const { data, error: apiError } = await api.GET('/api/v1/pipelines', {
      params: { query: { page_size: 100 } },
    })
    // openapi-fetch resolves an API-level failure as `{ error }` without
    // throwing, so an envelope error must be surfaced here or it is silently
    // swallowed into the outer catch's "network only" assumption.
    if (apiError) throw apiError
    pipelines.value = (data?.items ?? []) as PipelineItem[]
    // The check rows may already have landed while this read was in flight;
    // re-run the join now that the known pipeline set exists, so a slow
    // pipeline read does not leave every node on its short id.
    refreshNodeLabels()
  } catch (e) {
    // Best-effort join: the check list still renders with short pipeline ids,
    // but the failure is logged rather than silently swallowed.
    pipelines.value = []
    console.warn('Failed to load pipelines for the check list:', e)
  }
}

async function loadChecks(): Promise<void> {
  loading.value = true
  error.value = null
  try {
    const { data, error: apiError } = await api.GET('/api/v1/checks', {
      params: {
        query: {
          page: page.value,
          page_size: PAGE_SIZE,
          ...(filterPipelineId.value ? { pipeline_id: filterPipelineId.value } : {}),
          ...(filterCheckType.value ? { check_type: filterCheckType.value } : {}),
        },
      },
    })
    if (apiError) throw apiError
    items.value = (data?.items ?? []) as CheckItem[]
    total.value = data?.total ?? 0
    // Deliberately not awaited: the list is already usable, and a slow graph
    // read must not hold the page in its loading state.
    refreshNodeLabels()
  } catch (e) {
    items.value = []
    total.value = 0
    error.value = `${t('views.ChecksListView.load_failed')} ${formatApiError(e)}`
  } finally {
    loading.value = false
  }
}

function handleFilterUpdate(key: string, value: string): void {
  if (key === 'pipeline_id') filterPipelineId.value = value
  else if (key === 'check_type') filterCheckType.value = value
}

function resetFilters(): void {
  filterPipelineId.value = ''
  filterCheckType.value = ''
}

function prevPage(): void {
  if (page.value <= 1) return
  page.value -= 1
  void loadChecks()
}

function nextPage(): void {
  if (page.value * PAGE_SIZE >= total.value) return
  page.value += 1
  void loadChecks()
}

function openEditor(pipelineId?: string, checkId?: string): void {
  // Structural backstop: every affordance above is already hidden or inert for
  // a caller without the write permission, so this only fires if one is added
  // later without its own gate. Never navigate a caller into a form they cannot
  // save (FAR-2609).
  if (!canWriteChecks.value) return
  if (!pipelineId) {
    void router.push({ path: '/checks/editor' })
    return
  }
  void router.push({
    path: '/checks/editor',
    query: checkId ? { pipeline_id: pipelineId, check_id: checkId } : { pipeline_id: pipelineId },
  })
}

// A filter change re-queries from the first page — page 3 of the unfiltered
// list is meaningless once a pipeline is selected.
watch([filterPipelineId, filterCheckType], () => {
  page.value = 1
  void loadChecks()
})

onMounted(() => {
  void loadPipelines()
  void loadChecks()
})
</script>
