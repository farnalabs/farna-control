<template>
  <div class="page-wide">
    <LoadingSpinner v-if="loading" />
    <ErrorAlert v-else-if="error" :message="error" :on-retry="() => loadBatch(batchId)" />
    <template v-else>
      <PageHeader :title="$t('views.variantBatch.title')" :subtitle="$t('views.variantBatch.subtitle')" />

      <div v-if="batch" class="space-y-6">
        <div class="flex flex-wrap items-center justify-between gap-3">
          <div class="space-y-1">
            <h2 class="text-lg font-semibold">{{ batch.name }}</h2>
            <div class="flex flex-wrap items-center gap-3 text-sm text-muted-foreground">
              <span class="sr-only" id="variant-batch-status-label">{{ $t('views.variantBatch.statusHeader') }}</span>
              <output
                data-testid="variant-batch-status"
                aria-labelledby="variant-batch-status-label"
                class="inline-flex items-center gap-1.5"
              >
                <span class="h-2 w-2 rounded-full" :class="statusDotClass"></span>
                {{ captureDegradedStatusLabel($t(batchStatusKey), batch.status, batchCaptureDegraded, $t('views.variantBatch.batchStatus.capture_degraded'), false) }}
              </output>
              <span v-if="batch.pipeline_name">{{ batch.pipeline_name }}</span>
              <span class="tabular-nums">{{ batch.runs.length }} {{ $t('views.variantBatch.runs') }}</span>
            </div>
          </div>
          <div class="flex flex-wrap gap-3">
            <Button
              type="button"
              data-testid="variant-batch-refire"
              :disabled="refiring"
              @click="handleReFire"
            >
              <span v-if="refiring" class="inline-block h-4 w-4 animate-spin rounded-full border-2 border-current border-t-transparent" />
              {{ refiring ? $t('views.variantBatch.refiring') : $t('views.variantBatch.reFire') }}
            </Button>
            <Button
              type="button"
              data-testid="variant-batch-back"
              variant="primary"
              :outlined="true"
              class="border border-input bg-background text-sm font-medium hover:bg-muted/50"
              @click="router.push('/variants/compare')"
            >
              {{ $t('views.variantBatch.backToComparisons') }}
            </Button>
          </div>
        </div>

        <Notice v-if="hasPartialResults" variant="warning" live="polite" :icon="false" padding="none" aria-labelledby="variant-batch-partial-label" class="px-4 py-3 text-sm" data-testid="variant-batch-partial">
          <span class="sr-only" id="variant-batch-partial-label">{{ $t('views.variantBatch.aria_partial_results') }}</span>
          {{ $t('views.variantBatch.partialResults') }}
        </Notice>
        <output v-if="batchFailed" data-testid="variant-batch-failed" aria-labelledby="variant-batch-failed-label" class="rounded-lg border border-destructive/40 bg-destructive/10 px-4 py-3 text-sm text-destructive-text">
          <span class="sr-only" id="variant-batch-failed-label">{{ $t('views.variantBatch.aria_batch_failed') }}</span>
          {{ $t('views.variantBatch.batchFailed') }}
        </output>

        <div class="table-wrapper">
          <table class="w-full text-left text-sm">
            <thead>
              <tr>
                <th class="table-header">{{ $t('views.variantBatch.label') }}</th>
                <th class="table-header">{{ $t('views.variantBatch.input') }}</th>
                <th class="table-header">{{ $t('views.variantBatch.statusHeader') }}</th>
                <th class="table-header">{{ $t('views.variantBatch.passRate') }}</th>
                <th class="table-header">{{ $t('views.variantBatch.cost') }}</th>
                <th class="table-header"></th>
              </tr>
            </thead>
            <tbody class="divide-y divide-border">
              <tr v-for="run in rankedRuns" :key="run.run_id" class="hover:bg-muted/30">
                <td class="table-cell font-mono text-xs">{{ run.variant_name }}</td>
                <td class="table-cell text-xs text-muted-foreground">
                  <div v-if="run.snapshot_label || run.input_label" class="space-y-0.5">
                    <div v-if="run.snapshot_label" class="font-medium">{{ run.snapshot_label }}</div>
                    <div v-if="run.input_label">{{ run.input_label }}</div>
                  </div>
                  <span v-else>&mdash;</span>
                </td>
                <td class="table-cell">
                  <span :class="statusBadgeClass(run)" data-testid="variant-batch-status-badge">
                    {{ statusLabel(run) }}
                  </span>
                  <span
                    v-if="run.capture_degraded === true && run.run_status !== 'complete'"
                    class="badge badge-status-warning ml-1"
                    data-testid="variant-batch-capture-degraded-badge"
                  >{{ $t('views.variantBatch.status.capture_degraded') }}</span>
                </td>
                <td class="table-cell">
                  <span v-if="run.pass_rate !== null" :class="passRateClass(run.pass_rate)" data-testid="variant-batch-pass-rate">
                    {{ run.pass_rate.toFixed(0) }}%
                  </span>
                  <span v-else class="text-muted-foreground">&mdash;</span>
                </td>
                <td class="table-cell font-mono text-xs tabular-nums">
                  <span v-if="run.total_cost_usd != null">{{ formatMoney(Number(run.total_cost_usd), currencyCode, 6) }}</span>
                  <span v-else class="text-muted-foreground">&mdash;</span>
                </td>
                <td class="table-cell-numeric">
                  <button
                    type="button"
                    class="inline-flex items-center gap-1 rounded px-2 py-1 text-xs font-medium text-muted-foreground hover:bg-muted/50 hover:text-foreground"
                    :aria-label="$t(expandedRunIds.has(run.run_id) ? 'views.variantBatch.collapseDetail' : 'views.variantBatch.expandDetail', { label: run.variant_name })"
                    :aria-expanded="expandedRunIds.has(run.run_id)"
                    :data-testid="`variant-batch-expand-${run.run_id}`"
                    @click="toggleExpand(run.run_id)"
                  >
                    <span class="inline-block transition-transform" :class="expandedRunIds.has(run.run_id) ? 'rotate-90' : ''">&#9654;</span>
                    {{ expandedRunIds.has(run.run_id) ? $t('views.variantBatch.collapse') : $t('views.variantBatch.expand') }}
                  </button>
                </td>
              </tr>
              <tr v-if="rankedRuns.length === 0">
                <td colspan="6" class="table-cell text-center text-muted-foreground">
                  {{ $t('views.variantBatch.noRuns') }}
                </td>
              </tr>
            </tbody>
          </table>
        </div>

        <div v-if="expandedRunIds.size > 0" class="space-y-4">
          <CardHeader :title="$t('views.variantBatch.detailTitle')" />
          <BaseCard v-for="run in rankedRuns.filter(r => expandedRunIds.has(r.run_id))" :key="run.run_id" padding="md" :data-testid="`variant-batch-detail-${run.run_id}`">
            <div class="mb-2 flex items-center justify-between">
              <span class="font-mono text-xs font-semibold">{{ run.variant_name }}</span>
              <a :href="`/runs/${run.run_id}`" class="text-xs text-primary-text hover:underline" :data-testid="`variant-batch-run-link-${run.run_id}`">
                {{ $t('views.variantBatch.viewRun') }}
              </a>
            </div>
            <div v-if="run.check_results.length > 0" class="mb-3">
              <div class="mb-1 text-xs font-medium text-muted-foreground">{{ $t('views.variantBatch.checks') }}</div>
              <div class="flex flex-wrap gap-2">
                <span
                  v-for="er in run.check_results"
                  :key="er.check_id"
                  class="inline-flex items-center gap-1 rounded bg-muted px-1.5 py-0.5 text-[10px] tabular-nums"
                  :class="er.passed ? 'text-success-text' : 'text-destructive'"
                  :title="er.detail ?? undefined"
                >
                  {{ er.node_id }}: {{ er.score !== null ? er.score.toFixed(2) : '-' }} {{ $t(er.passed ? 'views.variantBatch.pass' : 'views.variantBatch.fail') }}
                </span>
              </div>
            </div>
            <div v-if="tokenRows(run).length > 0" class="mb-3" data-testid="variant-batch-token-breakdown">
              <div class="mb-1 text-xs font-medium text-muted-foreground">{{ $t('views.variantBatch.tokensByNode') }}</div>
              <div class="table-wrapper">
                <table class="w-full text-left text-xs">
                  <thead>
                    <tr class="border-b text-muted-foreground">
                      <th class="py-1 pr-3 font-medium">{{ $t('views.variantBatch.node') }}</th>
                      <th class="py-1 pr-3 text-right font-medium tabular-nums">{{ $t('views.variantBatch.inputTokens') }}</th>
                      <th class="py-1 pr-3 text-right font-medium tabular-nums">{{ $t('views.variantBatch.outputTokens') }}</th>
                      <th class="py-1 pr-3 text-right font-medium tabular-nums">{{ $t('views.variantBatch.totalTokens') }}</th>
                      <th v-if="showCostColumn(run)" class="py-1 text-right font-medium tabular-nums">{{ $t('views.variantBatch.cost') }}</th>
                    </tr>
                  </thead>
                  <tbody>
                    <tr v-for="row in tokenRows(run)" :key="row.node" class="border-b last:border-b-0">
                      <td class="py-1 pr-3 font-mono text-[11px]">{{ row.node }}</td>
                      <td class="py-1 pr-3 text-right tabular-nums">{{ row.input_tokens ?? '—' }}</td>
                      <td class="py-1 pr-3 text-right tabular-nums">{{ row.output_tokens ?? '—' }}</td>
                      <td class="py-1 pr-3 text-right font-medium tabular-nums">{{ row.total_tokens ?? '—' }}</td>
                      <td v-if="showCostColumn(run)" class="py-1 text-right tabular-nums">{{ row.cost_usd !== null ? formatMoney(Number(row.cost_usd), currencyCode, 6) : '—' }}</td>
                    </tr>
                  </tbody>
                  <tfoot v-if="run.total_tokens !== null">
                    <tr class="border-t font-medium">
                      <td class="py-1 pr-3">{{ $t('views.variantBatch.total') }}</td>
                      <td class="py-1 pr-3" />
                      <td class="py-1 pr-3" />
                      <td class="py-1 pr-3 text-right tabular-nums">{{ run.total_tokens }}</td>
                      <td v-if="showCostColumn(run)" class="py-1 text-right tabular-nums">{{ run.total_cost_usd != null ? formatMoney(Number(run.total_cost_usd), currencyCode, 6) : '—' }}</td>
                    </tr>
                  </tfoot>
                </table>
              </div>
            </div>
            <div v-if="run.node_outputs" class="overflow-auto rounded border">
              <JsonViewer :data="run.node_outputs" :show-toolbar="false" :max-height="'16rem'" />
            </div>
            <div v-else class="text-xs text-muted-foreground">{{ $t('views.variantBatch.noOutput') }}</div>
          </BaseCard>
        </div>
      </div>

      <EmptyState
        v-else-if="!batch"
        :title="$t('views.variantBatch.notFoundTitle')"
        :description="$t('views.variantBatch.notFoundDescription')"
      />
    </template>

  <div class="page-wide mt-8 border-t pt-6">
    <CardHeader :title="$t('views.variantBatch.myComparisons')" heading-level="h2">
      <template #actions>
        <router-link to="/variants/compare" class="text-sm text-primary-text hover:underline" data-testid="variant-batch-new-comparison">
          {{ $t('views.variantBatch.createComparison') }}
        </router-link>
      </template>
    </CardHeader>
    <LoadingSpinner v-if="comparisonsLoading" />
    <ErrorAlert v-else-if="comparisonsError" :message="comparisonsError" :on-retry="loadComparisons" />
    <template v-else>
      <EmptyState v-if="comparisons.length === 0" :title="$t('views.variantBatch.noComparisons')" />
      <div v-else class="table-wrapper">
        <table class="w-full text-left text-sm">
          <thead>
            <tr>
              <th class="table-header">{{ $t('views.variantBatch.name') }}</th>
              <th class="table-header">{{ $t('views.variantBatch.statusHeader') }}</th>
              <th class="table-header">{{ $t('views.variantBatch.runs') }}</th>
              <th class="table-header"></th>
            </tr>
          </thead>
          <tbody class="divide-y divide-border">
            <tr v-for="cmp in comparisons" :key="cmp.batch_id" class="hover:bg-muted/30">
              <td class="table-cell">
                <router-link :to="`/variants/compare/${cmp.batch_id}`" class="font-medium text-primary-text hover:underline" :data-testid="`variant-batch-link-${cmp.batch_id}`">
                  {{ cmp.name }}
                </router-link>
              </td>
                <td class="table-cell">
                  <span :class="batchStatusBadgeClass(cmp.status, cmp.capture_degraded)" :data-testid="`variant-batch-summary-status-${cmp.batch_id}`">
                    {{ batchStatusLabel(cmp.status, cmp.capture_degraded) }}
                  </span>
                </td>
              <td class="table-cell tabular-nums text-muted-foreground">{{ cmp.run_count }}</td>
              <td class="table-cell-numeric">
                <button
                  type="button"
                  class="text-xs text-destructive hover:underline disabled:opacity-50"
                  :disabled="deletingId === cmp.batch_id"
                  :data-testid="`variant-batch-delete-${cmp.batch_id}`"
                  @click="handleSoftDelete(cmp)"
                >
                  {{ deletingId === cmp.batch_id ? $t('views.variantBatch.deleting') : $t('views.variantBatch.delete') }}
                </button>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </template>
  </div>
  </div>
</template>


<script setup lang="ts">
import { ref, computed, watch, onBeforeUnmount } from 'vue'
import { useI18n } from 'vue-i18n'
import { useRoute, useRouter } from 'vue-router'
import LoadingSpinner from '../components/shared/LoadingSpinner.vue'
import ErrorAlert from '../components/shared/ErrorAlert.vue'
import Notice from '../components/shared/Notice.vue'
import JsonViewer from '../components/shared/JsonViewer.vue'
import PageHeader from '../components/shared/PageHeader.vue'
import Button from '../components/ui/Button.vue'
import EmptyState from '../components/shared/EmptyState.vue'
import BaseCard from '../components/ui/BaseCard.vue'
import CardHeader from '../components/ui/CardHeader.vue'
import { formatMoney } from '../lib/money'
import { useOrgCurrency } from '../composables/useOrgCurrency'
import {
  fetchVariantBatch,
  fetchVariantBatches,
  softDeleteVariantBatch,
  reFireVariantBatch,
  type VariantBatchDetail,
  type VariantBatchRun,
  type VariantBatchSummary,
  type VariantNodeTokenUsage,
} from '../lib/api/variantBatches'
import { TERMINAL_STATUSES, NON_TERMINAL_STATUSES } from '../constants/runStatuses'
import { captureDegradedStatusLabel } from '../utils/runUtils'
import { formatApiError } from '../lib/api/formatError'

const { t } = useI18n()
const { currencyCode, loadCurrency } = useOrgCurrency()
const route = useRoute()
const router = useRouter()

const batchId = computed(() => (route.params.batchId as string) ?? '')

const loading = ref(false)
const error = ref<string | null>(null)
const batch = ref<VariantBatchDetail | null>(null)
const expandedRunIds = ref<Set<string>>(new Set())
const refiring = ref(false)
const deletingId = ref<string | null>(null)
const comparisonsLoading = ref(false)
const comparisons = ref<VariantBatchSummary[]>([])
const comparisonsError = ref<string | null>(null)

const terminalStatuses: Set<string> = new Set(TERMINAL_STATUSES)
const nonTerminalStatuses: Set<string> = new Set(NON_TERMINAL_STATUSES)

const rankedRuns = computed<VariantBatchRun[]>(() => {
  const runs = batch.value?.runs ?? []
  return [...runs].sort((a, b) => {
    const aPass = a.pass_rate ?? -1
    const bPass = b.pass_rate ?? -1
    if (bPass !== aPass) return bPass - aPass
    return a.variant_name.localeCompare(b.variant_name)
  })
})

const passedCount = computed(() => rankedRuns.value.filter(r => r.run_status === 'complete').length)
const failedCount = computed(() =>
  rankedRuns.value.filter(r => terminalStatuses.has(r.run_status) && r.run_status !== 'complete').length,
)

const hasPartialResults = computed(() => passedCount.value > 0 && failedCount.value > 0)

const batchComplete = computed(() => batch.value?.status === 'complete')
const batchFailed = computed(() => batch.value?.status === 'failed')
const batchRunning = computed(() => batch.value?.status === 'running' || batch.value?.status === 'pending')

const batchStatusKey = computed(() => {
  const key = `views.variantBatch.batchStatus.${batch.value?.status ?? 'unknown'}`
  return key
})

// Evaluated only inside the `v-if="batch"` block, so batch is loaded when this runs.
const batchCaptureDegraded = computed(() => (batch.value as VariantBatchDetail).runs.some(r => r.capture_degraded === true))

const statusDotClass = computed(() => {
  if (batchComplete.value) return batchCaptureDegraded.value ? 'bg-warning' : 'bg-success'
  if (batchFailed.value) return 'bg-destructive'
  if (batchRunning.value) return 'bg-warning animate-pulse'
  return 'bg-muted-foreground'
})

function statusBadgeClass(run: VariantBatchRun): string {
  if (run.run_status === 'complete') {
    return run.capture_degraded === true ? 'badge badge-status-warning capitalize' : 'badge badge-status-success capitalize'
  }
  if (run.run_status === 'failed' || run.run_status === 'stalled' || run.run_status === 'budget_exceeded') {
    return 'badge badge-status-destructive capitalize'
  }
  if (run.run_status === 'cancelled' || run.run_status === 'check_failed') return 'badge badge-status-warning capitalize'
  if (nonTerminalStatuses.has(run.run_status)) return 'badge badge-status-primary capitalize'
  return 'badge badge-status-muted capitalize'
}

function statusLabel(run: VariantBatchRun): string {
  const key = `views.variantBatch.status.${run.run_status}`
  const translated = t(key)
  const plainLabel = translated === key ? run.run_status : translated
  return captureDegradedStatusLabel(
    plainLabel,
    run.run_status,
    run.capture_degraded,
    t('views.variantBatch.status.capture_degraded'),
    false,
  )
}

function batchStatusBadgeClass(status: string, captureDegraded?: boolean): string {
  if (captureDegraded === true && status === 'complete') return 'badge badge-status-warning capitalize'
  if (status === 'complete') return 'badge badge-status-success capitalize'
  if (status === 'failed') return 'badge badge-status-destructive capitalize'
  if (status === 'partial' || status === 'cancelled') return 'badge badge-status-warning capitalize'
  if (status === 'running' || status === 'pending') return 'badge badge-status-primary capitalize'
  return 'badge badge-status-muted capitalize'
}

function batchStatusLabel(status: string, captureDegraded?: boolean): string {
  const key = `views.variantBatch.batchStatus.${status}`
  const translated = t(key)
  const plainLabel = translated === key ? status : translated
  return captureDegradedStatusLabel(
    plainLabel,
    status,
    captureDegraded,
    t('views.variantBatch.batchStatus.capture_degraded'),
    false,
  )
}


function passRateClass(rate: number): string {
  if (rate >= 80) return 'badge badge-status-success'
  if (rate >= 40) return 'badge badge-status-warning'
  return 'badge badge-status-destructive'
}

function toggleExpand(runId: string) {
  const next = new Set(expandedRunIds.value)
  if (next.has(runId)) next.delete(runId)
  else next.add(runId)
  expandedRunIds.value = next
}

interface TokenRow {
  node: string
  input_tokens: number | null
  output_tokens: number | null
  total_tokens: number | null
  cost_usd: number | null
}

function buildTokenRows(run: VariantBatchRun): TokenRow[] {
  if (!run.node_token_usage) return []
  return Object.entries(run.node_token_usage)
    .filter(([key]) => key !== 'node_count')
    .map(([node, usage]) => {
      const u = (usage ?? {}) as VariantNodeTokenUsage
      return {
        node,
        input_tokens: typeof u.input_tokens === 'number' ? u.input_tokens : null,
        output_tokens: typeof u.output_tokens === 'number' ? u.output_tokens : null,
        total_tokens: typeof u.total_tokens === 'number' ? u.total_tokens : null,
        cost_usd: typeof u.cost_usd === 'number' ? u.cost_usd : null,
      }
    })
    .filter(row => row.input_tokens !== null || row.output_tokens !== null || row.total_tokens !== null || row.cost_usd !== null)
}

interface RunTokenView {
  rows: TokenRow[]
  showCost: boolean
}

// Memoise the per-run token view so thead/tbody/tfoot each read a single
// computed value instead of rebuilding the rows array — and independently
// deriving column visibility — on every re-render.
const tokenViews = computed<Map<string, RunTokenView>>(() => {
  const views = new Map<string, RunTokenView>()
  for (const run of rankedRuns.value) {
    const rows = buildTokenRows(run)
    views.set(run.run_id, {
      rows,
      showCost: run.total_cost_usd != null || rows.some(row => row.cost_usd !== null),
    })
  }
  return views
})

function tokenRows(run: VariantBatchRun): TokenRow[] {
  return tokenViews.value.get(run.run_id)!.rows
}

function showCostColumn(run: VariantBatchRun): boolean {
  return tokenViews.value.get(run.run_id)!.showCost
}

async function loadBatch(id: string) {
  const thisId = id
  loading.value = true
  error.value = null
  try {
    const { data, error: err } = await fetchVariantBatch(id)
    if (thisId !== batchId.value) return
    if (err) {
      error.value = `${t('views.variantBatch.failedToLoadBatch')} ${formatApiError(err)}`
      return
    }
    batch.value = data ?? null
  } catch (e: unknown) {
    if (thisId !== batchId.value) return
    error.value = `${t('views.variantBatch.failedToLoadBatch')} ${formatApiError(e)}`
  } finally {
    if (thisId === batchId.value) loading.value = false
  }
}

async function loadComparisons() {
  comparisonsLoading.value = true
  comparisonsError.value = null
  try {
    const { data, error: err } = await fetchVariantBatches()
    if (err) {
      comparisonsError.value = err
      return
    }
    comparisons.value = data?.items ?? []
  } catch (e: unknown) {
    comparisonsError.value = formatApiError(e)
  } finally {
    comparisonsLoading.value = false
  }
}

async function handleSoftDelete(batch: VariantBatchSummary) {
  deletingId.value = batch.batch_id
  error.value = null
  try {
    const { error: err } = await softDeleteVariantBatch(batch.batch_id)
    if (err) {
      error.value = `${t('views.variantBatch.failedToDelete')} ${formatApiError(err)}`
      return
    }
    await loadComparisons()
  } catch (e: unknown) {
    error.value = `${t('views.variantBatch.failedToDelete')} ${formatApiError(e)}`
  } finally {
    deletingId.value = null
  }
}

async function handleReFire() {
  if (!batchId.value) return
  const thisId = batchId.value
  refiring.value = true
  error.value = null
  try {
    const { data, error: err } = await reFireVariantBatch(thisId)
    if (thisId !== batchId.value) return
    if (err) {
      error.value = `${t('views.variantBatch.refireFailed')} ${formatApiError(err)}`
      return
    }
    if (data) {
      batch.value = data
      expandedRunIds.value = new Set()
      await router.replace(`/variants/compare/${data.batch_id}`)
      await loadComparisons()
    }
  } catch (e: unknown) {
    if (thisId !== batchId.value) return
    error.value = `${t('views.variantBatch.refireFailed')} ${formatApiError(e)}`
  } finally {
    refiring.value = false
  }
}

watch(
  batchId,
  (id) => {
    if (id) void loadBatch(id)
  },
  { immediate: true },
)

onBeforeUnmount(() => {
  /* no timers to clear */
})

void loadComparisons()
void loadCurrency()
</script>
