<template>
  <FeatureGate feature-name="admin_run_retention" show-disabled>
    <div class="page-wide">
      <PageHeader
        :title="$t('views.AdminRunRetentionView.run_retention')"
        :subtitle="$t('views.AdminRunRetentionView.page_subtitle')"
      >
        <template #right>
          <Button
            variant="secondary"
            data-testid="admin-run-retention-refresh"
            :disabled="loading"
            @click="loadCandidates"
          >
            {{ loading ? $t('views.AdminRunRetentionView.refreshing') : $t('views.AdminRunRetentionView.refresh') }}
          </Button>
          <Button
            data-testid="admin-run-retention-export"
            :disabled="exporting || candidates.length === 0"
            @click="exportFile"
          >
            {{ exporting ? $t('views.AdminRunRetentionView.exporting') : $t('views.AdminRunRetentionView.export_to_file') }}
          </Button>
          <Button
            variant="danger"
            data-testid="admin-run-retention-purge"
            :disabled="purging || terminalCandidates.length === 0"
            @click="openPurgeConfirm"
          >
            {{ purging ? $t('views.AdminRunRetentionView.purging') : $t('views.AdminRunRetentionView.purge') }}
          </Button>
        </template>
      </PageHeader>

      <!-- Export/purge action errors: no refetch loader; the Export/Purge
           buttons are the retry path. -->
      <ErrorAlert
        v-if="exportError || purgeError"
        class="mb-4"
        data-testid="admin-run-retention-error"
        :message="actionError"
        :retryable="false"
      />
      <!-- FAR-1924: a mid-stream backend failure closes the chunked response
           without the terminating chunk, so the browser rejects the body read
           (res.blob() throws) and no file is produced. The response was already
           HTTP 200, so it never reaches the non-2xx error region above — report
           the truncated transfer explicitly rather than as a generic failure.
           Inline and non-blocking: the export control re-enables immediately. -->
      <ErrorAlert
        v-if="exportIncomplete"
        class="mb-4"
        compact
        data-testid="admin-run-retention-export-incomplete"
        :message="exportIncomplete"
        :retryable="false"
      />
      <Notice
        v-if="exportSuccess"
        variant="success"
        :icon="false"
        padding="sm"
        class="mb-4 text-sm"
        data-testid="admin-run-retention-export-result"
      >
        {{ exportSuccess }}
      </Notice>
      <!-- FAR-1924: the NDJSON export ends with a {"_complete":true} sentinel
           ONLY when the stream ran to exhaustion. Its absence means the body
           was truncated mid-stream (HTTP 200, no error), so warn rather than
           let a consumer treat a partial compliance artefact as complete.
           Non-blocking: the download already happened. -->
      <Notice
        v-if="exportWarning"
        variant="warning"
        live="polite"
        :icon="false"
        padding="sm"
        class="mb-4 text-sm"
        data-testid="admin-run-retention-export-warning"
      >
        {{ exportWarning }}
      </Notice>
      <Notice
        v-if="purgeResult"
        variant="success"
        :icon="false"
        padding="sm"
        class="mb-4 text-sm"
        data-testid="admin-run-retention-purge-result"
      >
        {{ $t('views.AdminRunRetentionView.purge_result', { runs: purgeResult.purged_runs, checkpoints: purgeResult.purged_checkpoints, bytes: formatBytes(purgeResult.freed_estimated_bytes) }) }}
      </Notice>

      <DataCard
        heading-level="h2"
        :title="$t('views.AdminRunRetentionView.filters_title')"
        :description="$t('views.AdminRunRetentionView.filters_subtitle')"
      >
          <div class="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-4">
            <Field
              id="rr-date-from"
              :label="$t('views.AdminRunRetentionView.from_label')"
              label-class="mb-1.5 block text-xs font-medium text-muted-foreground"
            >
              <Input
                v-model="dateFrom"
                type="datetime-local"
                class="w-full rounded-lg border border-input bg-background px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-ring"
                data-testid="admin-run-retention-date-from"
              />
            </Field>
            <Field
              id="rr-date-to"
              :label="$t('views.AdminRunRetentionView.to_label')"
              label-class="mb-1.5 block text-xs font-medium text-muted-foreground"
            >
              <Input
                v-model="dateTo"
                type="datetime-local"
                class="w-full rounded-lg border border-input bg-background px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-ring"
                data-testid="admin-run-retention-date-to"
              />
            </Field>
            <div>
              <label class="mb-1.5 block text-xs font-medium text-muted-foreground" for="rr-pipeline">{{ $t('views.AdminRunRetentionView.pipeline_label') }}</label>
              <Select
                id="rr-pipeline"
                v-model="selectedPipelineId"
                :options="pipelineOptions"
                option-label="label"
                option-value="value"
                :placeholder="$t('views.AdminRunRetentionView.all_pipelines')"
                class="w-full"
                data-testid="admin-run-retention-pipeline"
              />
            </div>
            <div>
              <label class="mb-1.5 block text-xs font-medium text-muted-foreground" for="rr-status">{{ $t('views.AdminRunRetentionView.status_label') }}</label>
              <Select
                id="rr-status"
                v-model="selectedStatus"
                :options="statusOptions"
                option-label="label"
                option-value="value"
                :placeholder="$t('views.AdminRunRetentionView.all_statuses')"
                class="w-full"
                data-testid="admin-run-retention-status"
              />
            </div>
          </div>
          <div class="mt-3 flex items-center gap-2">
            <Button
              variant="secondary"
              class="rounded-lg border border-input bg-background px-4 py-2 text-sm font-medium hover:bg-accent focus:outline-none focus:ring-2 focus:ring-ring"
              data-testid="admin-run-retention-reset"
              @click="resetFilters"
            >
              {{ $t('views.AdminRunRetentionView.reset') }}
            </Button>
          </div>
      </DataCard>

      <DataCard
        heading-level="h2"
        :title="$t('views.AdminRunRetentionView.summary_title')"
        :description="$t('views.AdminRunRetentionView.summary_subtitle')"
      >
          <div v-if="loading" class="flex justify-center py-6">
            <LoadingSpinner />
          </div>
          <ErrorAlert
            v-else-if="error"
            :message="error"
            :on-retry="loadCandidates"
            data-testid="admin-run-retention-error-msg"
          />
          <div v-else class="grid grid-cols-1 gap-4 sm:grid-cols-3">
            <StatCard
              :label="$t('views.AdminRunRetentionView.matching_runs')"
              :value="totalCount"
              data-testid="admin-run-retention-total-runs"
            />
            <StatCard
              :label="$t('views.AdminRunRetentionView.estimated_reclaimable')"
              :value="formatBytes(displayTerminalBytes)"
              data-testid="admin-run-retention-total-bytes"
            />
            <StatCard
              :label="$t('views.AdminRunRetentionView.terminal_purgeable')"
              :value="displayTerminalCount"
              data-testid="admin-run-retention-terminal-runs"
            />
          </div>
      </DataCard>

      <Notice variant="warning" :icon="false" padding="sm" class="mb-4 text-sm" data-testid="admin-run-retention-warning">
        {{ $t('views.AdminRunRetentionView.warning_terminal_only') }}
      </Notice>

      <DataCard
        heading-level="h2"
        :title="$t('views.AdminRunRetentionView.candidates_title')"
        :description="$t('views.AdminRunRetentionView.candidates_subtitle')"
      >
          <div v-if="loading" class="flex justify-center py-6">
            <LoadingSpinner />
          </div>
          <ErrorAlert
            v-else-if="error"
            :message="error"
            :on-retry="loadCandidates"
          />
            <div v-else-if="candidates.length === 0" data-testid="admin-run-retention-empty">
              <EmptyState
                variant="bare"
                :title="$t('views.AdminRunRetentionView.no_runs_match')"
                :description="$t('views.AdminRunRetentionView.no_runs_match_change_filters')"
              />
            </div>
          <div v-else class="table-wrapper max-h-96 overflow-y-auto" data-testid="admin-run-retention-candidates-table">
            <table class="w-full">
              <thead>
                <tr>
                  <th class="table-header">{{ $t('views.AdminRunRetentionView.col_status') }}</th>
                  <th class="table-header">{{ $t('views.AdminRunRetentionView.col_created') }}</th>
                  <th class="table-header">{{ $t('views.AdminRunRetentionView.col_pipeline') }}</th>
                  <th class="table-header">{{ $t('views.AdminRunRetentionView.col_estimated_size') }}</th>
                  <th class="table-header">{{ $t('views.AdminRunRetentionView.col_run_id') }}</th>
                </tr>
              </thead>
              <tbody class="divide-y divide-border">
                <tr v-for="run in candidates" :key="run.id">
                  <td class="table-cell">
                    <span :class="statusBadge(run.status.toLowerCase())" class="rounded px-2 py-0.5 text-xs font-medium capitalize">{{ run.status }}</span>
                  </td>
                  <td class="table-cell whitespace-nowrap text-xs text-muted-foreground">{{ formatDateShort(run.created_at) }}</td>
                  <td class="table-cell text-xs">{{ pipelineName(run.pipeline_id) }}</td>
                  <td class="table-cell whitespace-nowrap text-xs">{{ formatBytes(run.estimated_bytes) }}</td>
                  <td class="table-cell whitespace-nowrap font-mono text-xs text-muted-foreground">{{ shortId(run.id) }}</td>
                </tr>
              </tbody>
            </table>
          </div>
      </DataCard>

      <FormDialog
        v-model:open="showPurgeConfirm"
        :title="$t('views.AdminRunRetentionView.confirm_clear_down')"
        :description="$t('views.AdminRunRetentionView.confirm_warning')"
        :confirm-text="$t('views.AdminRunRetentionView.purge_selected')"
        :confirm-loading-text="$t('views.AdminRunRetentionView.purging')"
        confirm-severity="danger"
        :loading="purging"
        cancel-test-id="admin-run-retention-purge-cancel"
        confirm-test-id="admin-run-retention-purge-confirm"
        @confirm="executePurge"
      >
        <div class="space-y-3 text-sm" data-testid="admin-run-retention-confirm-dialog">
          <p>
            {{ $t('views.AdminRunRetentionView.confirm_purge_detail', { count: displayTerminalCount }) }}
          </p>
           <p class="text-muted-foreground">{{ $t('views.AdminRunRetentionView.estimated_reclaimable') }}: {{ formatBytes(displayTerminalBytes) }}.</p>
        </div>
      </FormDialog>
    </div>
  </FeatureGate>
</template>

<script setup lang="ts">
import { ref, computed, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import PageHeader from '../components/shared/PageHeader.vue'
import LoadingSpinner from '../components/shared/LoadingSpinner.vue'
import Field from '../components/ui/Field.vue'
import Input from '../components/ui/Input.vue'
import EmptyState from '../components/shared/EmptyState.vue'
import ErrorAlert from '../components/shared/ErrorAlert.vue'
import Notice from '../components/shared/Notice.vue'
import FeatureGate from '../components/FeatureGate.vue'
import DataCard from '../components/ui/DataCard.vue'
import FormDialog from '../components/shared/FormDialog.vue'
import StatCard from '../components/ui/StatCard.vue'
import Select from '../components/shared/AppSelect.vue'
import Button from '../components/ui/Button.vue'
import { api, getAuthHeaders } from '../lib/api/client'
import { formatApiError } from '../lib/api/formatError'
import { isTerminalStatus } from '../constants/runStatuses'
import { RUN_STATUS } from '../constants/filters'
import { formatDateShort } from '../lib/formatDate'
import { formatBytes } from '../lib/formatBytes'
import type { components, paths } from '../lib/api/schema'

const { t } = useI18n()

type CandidatesResponse = components['schemas']['CandidatesResponse']
type RetentionCandidate = components['schemas']['RetentionCandidate']
type CandidatesQuery = paths['/api/v1/admin/run-retention/candidates']['get']['parameters']['query']
type PurgeRequest = components['schemas']['PurgeRequest']
type PurgeResponse = components['schemas']['farna__api__routes__admin_run_retention__PurgeResponse']
type PipelineResponse = components['schemas']['PipelineResponse']

const AVAILABLE_STATUSES = Object.values(RUN_STATUS)

const STATUS_LABEL_KEY: Record<string, string> = {
  [RUN_STATUS.PENDING]: 'views.RunsListView.status_pending',
  [RUN_STATUS.RUNNING]: 'views.RunsListView.status_running',
  [RUN_STATUS.AWAITING_HUMAN]: 'views.RunsListView.status_awaiting_human',
  [RUN_STATUS.COMPLETE]: 'views.RunsListView.status_complete',
  [RUN_STATUS.FAILED]: 'views.RunsListView.status_failed',
  [RUN_STATUS.CANCELLED]: 'views.RunsListView.status_cancelled',
  [RUN_STATUS.CHECK_FAILED]: 'views.RunsListView.status_check_failed',
  [RUN_STATUS.STALLED]: 'views.RunsListView.status_stalled',
  [RUN_STATUS.CLAIMED]: 'views.RunsListView.status_claimed',
  [RUN_STATUS.UNKNOWN]: 'views.RunsListView.status_unknown',
  [RUN_STATUS.BUDGET_EXCEEDED]: 'views.RunsListView.status_budget_exceeded',
  [RUN_STATUS.COST_CEILING_EXCEEDED]: 'views.RunsListView.status_cost_ceiling_exceeded',
  [RUN_STATUS.ROUTER_NO_MATCH]: 'views.RunsListView.status_router_no_match',
  [RUN_STATUS.COMPENSATION_FAILED]: 'views.RunsListView.status_compensation_failed',
  [RUN_STATUS.REJECTED]: 'views.RunsListView.status_rejected',
}

const dateFrom = ref('')
const dateTo = ref('')
const selectedPipelineId = ref<string | null>(null)
const selectedStatus = ref<string | null>(null)

interface AppliedFilters {
  dateFrom: string
  dateTo: string
  pipelineId: string | null
  status: string | null
}

const appliedFilters = ref<AppliedFilters | null>(null)

const candidates = ref<RetentionCandidate[]>([])
const totalCount = ref(0)
const terminalTotal = ref(0)
const terminalEstimatedBytesResp = ref(0)
const pipelines = ref<PipelineResponse[]>([])
const loading = ref(false)
const error = ref<string | null>(null)

const exporting = ref(false)
const exportError = ref<string | null>(null)
const exportSuccess = ref<string | null>(null)
const exportWarning = ref<string | null>(null)
// Set only when the export body read itself fails (a truncated transfer): a
// distinct, explicit message rather than the generic export-error text.
const exportIncomplete = ref<string | null>(null)

// The terminating record the backend appends ONLY when the export stream ran
// to exhaustion (see ``_COMPLETE_SENTINEL`` in admin_run_retention.py and the
// documented wire contract). Its absence means a truncated body.
const EXPORT_COMPLETE_SENTINEL = '{"_complete":true}'

const purging = ref(false)
const purgeError = ref<string | null>(null)
const purgeResult = ref<PurgeResponse | null>(null)
const showPurgeConfirm = ref(false)

// Export and purge are mutually exclusive actions, so at most one error is set
// at a time; surface whichever is present.
const actionError = computed(() => exportError.value || purgeError.value)

const pipelineOptions = computed(() => pipelines.value.map(p => ({ value: p.id, label: p.name })))
// Statuses added to RUN_STATUS without a STATUS_LABEL_KEY entry fall back to a
// humanised form of the raw value ("router_no_match" -> "router no match") so a
// new status can never render a raw i18n key in the dropdown.
const statusOptions = computed(() => AVAILABLE_STATUSES.map(s => ({
  value: s,
  label: STATUS_LABEL_KEY[s] ? t(STATUS_LABEL_KEY[s]) : s.replaceAll('_', ' '),
})))

const terminalCandidates = computed(() => candidates.value.filter(c => isTerminalStatus(c.status.toLowerCase())))

// The purge deletes EVERY matching terminal run (unbounded), so the confirm
// count and reclaimable figure must come from the server-side terminal totals,
// not the page-capped candidate list the client holds. Fall back to the loaded
// page when the server response predates these fields.
const displayTerminalCount = computed(() =>
  terminalTotal.value || terminalCandidates.value.length,
)
const displayTerminalBytes = computed(() =>
  terminalEstimatedBytesResp.value ||
  terminalCandidates.value.reduce((sum, c) => sum + (c.estimated_bytes ?? 0), 0),
)

function toIso(value: string): string | null {
  if (!value) return null
  const d = new Date(value)
  return Number.isNaN(d.getTime()) ? null : d.toISOString()
}

function buildQuery(): CandidatesQuery {
  const f = {
    dateFrom: dateFrom.value,
    dateTo: dateTo.value,
    pipelineId: selectedPipelineId.value,
    status: selectedStatus.value,
  }
  const q: CandidatesQuery = { limit: 500 }
  const df = toIso(f.dateFrom)
  const dt = toIso(f.dateTo)
  if (df) q.date_from = df
  if (dt) q.date_to = dt
  if (f.pipelineId) q.pipeline_id = f.pipelineId
  if (f.status) q.status = f.status
  return q
}

function buildBody(): Omit<PurgeRequest, 'confirm'> {
  // The purge/export body must reflect the *applied* snapshot, never an
  // unapplied edit — a pending filter change that the user has not applied
  // must not silently change which runs get purged/exported.
  const f = appliedFilters.value ?? {
    dateFrom: dateFrom.value,
    dateTo: dateTo.value,
    pipelineId: selectedPipelineId.value,
    status: selectedStatus.value,
  }
  return {
    date_from: toIso(f.dateFrom),
    date_to: toIso(f.dateTo),
    pipeline_id: f.pipelineId,
    status: f.status,
  }
}

function resetFilters() {
  dateFrom.value = ''
  dateTo.value = ''
  selectedPipelineId.value = null
  selectedStatus.value = null
  void loadCandidates()
}

async function loadPipelines() {
    const res = await api.GET('/api/v1/pipelines', { params: { query: { page_size: 100 } } })
  if (!res.error && res.data) {
    pipelines.value = res.data.items
  }
}

async function loadCandidates() {
  loading.value = true
  error.value = null
  purgeResult.value = null
  purgeError.value = null
  try {
    const res = await api.GET('/api/v1/admin/run-retention/candidates', {
      params: { query: buildQuery() },
    })
    if (res.error) throw new Error(formatApiError(res.error))
    const data: CandidatesResponse | undefined = res.data as CandidatesResponse | undefined
    candidates.value = data?.runs ?? []
    totalCount.value = data?.total_count ?? 0
    terminalTotal.value = data?.terminal_total ?? 0
    terminalEstimatedBytesResp.value = data?.terminal_estimated_bytes ?? 0
    appliedFilters.value = {
      dateFrom: dateFrom.value,
      dateTo: dateTo.value,
      pipelineId: selectedPipelineId.value,
      status: selectedStatus.value,
    }
  } catch (e: unknown) {
    error.value = e instanceof Error ? e.message : t('views.AdminRunRetentionView.failed_to_load_candidates')
  } finally {
    loading.value = false
  }
}

function openPurgeConfirm() {
  purgeError.value = null
  showPurgeConfirm.value = true
}

async function executePurge() {
  purging.value = true
  purgeError.value = null
  purgeResult.value = null
  try {
    const res = await api.POST('/api/v1/admin/run-retention/purge', {
      body: { ...buildBody(), confirm: true },
    })
    if (res.error) throw new Error(formatApiError(res.error))
    showPurgeConfirm.value = false
    await loadCandidates()
    purgeResult.value = res.data as PurgeResponse
  } catch (e: unknown) {
    purgeError.value = e instanceof Error ? e.message : t('views.AdminRunRetentionView.purge_failed')
    showPurgeConfirm.value = false
  } finally {
    purging.value = false
  }
}

function lastNonEmptyLine(text: string): string {
  const lines = text.split('\n')
  for (let i = lines.length - 1; i >= 0; i--) {
    const line = lines[i].trim()
    if (line) return line
  }
  return ''
}

async function exportFile() {
  exporting.value = true
  exportError.value = null
  exportSuccess.value = null
  exportWarning.value = null
  exportIncomplete.value = null
  try {
    const res = await fetch('/api/v1/admin/run-retention/export', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', ...getAuthHeaders() },
      body: JSON.stringify(buildBody()),
    })
    if (!res.ok) {
      const detail = await res.json().catch(() => ({ detail: res.statusText }))
      throw new Error(formatApiError(detail) || t('views.AdminRunRetentionView.export_failed_status', { status: res.status }))
    }
    let blob: Blob
    try {
      blob = await res.blob()
    } catch {
      // FAR-1924: a mid-stream failure closes the chunked response without the
      // terminating chunk, so the body read rejects (e.g. TypeError
      // "terminated") and no file is produced. HTTP 200 was already sent, so
      // this cannot surface as a non-2xx: report the truncated transfer
      // explicitly instead of falling through to the generic error text.
      exportIncomplete.value = t('views.AdminRunRetentionView.export_incomplete_transfer')
      return
    }
    // FAR-1924: inspect the wire contract before handing the file to the user.
    // The sentinel is present only on a complete stream — a stream that closes
    // cleanly but short (a proxy, a regenerated export, a future producer)
    // still arrives as an HTTP 200, so this is the remaining truncation signal.
    const complete = lastNonEmptyLine(await blob.text()) === EXPORT_COMPLETE_SENTINEL
    const url = URL.createObjectURL(blob)
    const a = document.createElement('a')
    a.href = url
    a.download = 'run-retention-export.ndjson'
    a.click()
    URL.revokeObjectURL(url)
    exportSuccess.value = t('views.AdminRunRetentionView.export_downloaded')
    if (!complete) {
      exportWarning.value = t('views.AdminRunRetentionView.export_may_be_incomplete')
    }
  } catch (e: unknown) {
    exportError.value = e instanceof Error ? e.message : t('views.AdminRunRetentionView.export_failed')
  } finally {
    exporting.value = false
  }
}

function shortId(id: string): string {
  return id.length > 8 ? `${id.slice(0, 8)}…` : id
}

function pipelineName(id: string): string {
  const p = pipelines.value.find(p => p.id === id)
  return p ? p.name : shortId(id)
}

function statusBadge(status: string): string {
  if (status === 'complete') return 'bg-success/15 text-success-text'
  if (status === 'failed') return 'bg-destructive/15 text-destructive-text'
  if (status === 'cancelled' || status === 'stalled' || status === 'rejected') return 'bg-muted text-muted-foreground'
  return 'bg-secondary text-secondary-foreground'
}

// Auto-apply on dropdown filter changes (immediate)
watch(selectedPipelineId, loadCandidates)
watch(selectedStatus, loadCandidates)

// Auto-apply on date filter changes (debounced)
let dateFromDebounce: ReturnType<typeof setTimeout> | null = null
watch(dateFrom, () => {
  if (dateFromDebounce) clearTimeout(dateFromDebounce)
  dateFromDebounce = setTimeout(loadCandidates, 300)
})

let dateToDebounce: ReturnType<typeof setTimeout> | null = null
watch(dateTo, () => {
  if (dateToDebounce) clearTimeout(dateToDebounce)
  dateToDebounce = setTimeout(loadCandidates, 300)
})

void loadPipelines()
void loadCandidates()
</script>
