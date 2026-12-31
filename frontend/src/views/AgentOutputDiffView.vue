<template>
  <div class="page-wide">
    <ErrorAlert v-if="error" :message="error" :on-retry="handleCompare" />
    <template v-else>
      <PageHeader :title="$t('views.AgentOutputDiffView.agent_output_diff')" :subtitle="$t('views.AgentOutputDiffView.subtitle')" />

      <BaseCard v-if="loadingRuns" padding="lg" data-testid="diff-loading">
        <div class="grid gap-4">
          <SkeletonBlock v-for="n in 3" :key="n" height-class="h-9 w-full" />
        </div>
      </BaseCard>
      <BaseCard v-else padding="lg">
        <div class="flex flex-col items-stretch gap-4 sm:flex-row sm:flex-wrap sm:items-end">
          <div class="flex min-w-0 flex-1 flex-col gap-1.5">
            <label for="agentoutputdiffview-field-run-a" class="text-xs font-medium text-muted-foreground">{{ $t('views.AgentOutputDiffView.run_a') }}</label>
            <div class="flex min-w-0 flex-col gap-2 sm:flex-row">
              <Select
                :aria-label="$t('views.AgentOutputDiffView.select_run_a')"
                v-model="runIdA"
                :placeholder="$t('views.AgentOutputDiffView.select_recent_run')"
                :disabled="recentRuns.length === 0"
                data-testid="diff-recent-runs-a"
                class="w-full sm:w-52"
                :options="recentRunOptions"
                option-label="label"
                option-value="value"
              >
                <template #option="{ option }">
                  <span :data-value="option.value">{{ option.label }}</span>
                </template>
              </Select>
              <Input
                :aria-label="$t('views.AgentOutputDiffView.paste_run_id')"
                v-model="runIdA"
                id="agentoutputdiffview-field-run-a"
                data-testid="diff-run-id-a"
                type="text"
                :placeholder="$t('views.AgentOutputDiffView.paste_run_id')"
                class="w-full min-w-0 rounded-lg border border-input bg-background px-3 py-2 font-mono text-sm ring-offset-background focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring sm:w-48"
              />
            </div>
          </div>
          <label for="agentoutputdiffview-field-1" class="flex min-w-0 flex-1 flex-col gap-1.5">
            <span class="text-xs font-medium text-muted-foreground">{{ $t('views.AgentOutputDiffView.node_id') }}</span>
            <Input
              id="agentoutputdiffview-field-1"
              v-model="nodeId"
              data-testid="diff-node-id"
              type="text"
              :placeholder="$t('views.AgentOutputDiffView.node_id_placeholder')"
              class="w-full min-w-0 rounded-lg border border-input bg-background px-3 py-2 font-mono text-sm ring-offset-background focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring sm:w-48"
            />
          </label>
          <div class="flex min-w-0 flex-1 flex-col gap-1.5">
            <label for="agentoutputdiffview-field-run-b" class="text-xs font-medium text-muted-foreground">{{ $t('views.AgentOutputDiffView.run_b') }}</label>
            <div class="flex min-w-0 flex-col gap-2 sm:flex-row">
              <Select
                :aria-label="$t('views.AgentOutputDiffView.select_run_b')"
                v-model="runIdB"
                :placeholder="$t('views.AgentOutputDiffView.select_recent_run')"
                :disabled="recentRuns.length === 0"
                data-testid="diff-recent-runs-b"
                class="w-full sm:w-52"
                :options="recentRunOptions"
                option-label="label"
                option-value="value"
              >
                <template #option="{ option }">
                  <span :data-value="option.value">{{ option.label }}</span>
                </template>
              </Select>
              <Input
                :aria-label="$t('views.AgentOutputDiffView.paste_run_id')"
                v-model="runIdB"
                id="agentoutputdiffview-field-run-b"
                data-testid="diff-run-id-b"
                type="text"
                :placeholder="$t('views.AgentOutputDiffView.paste_run_id')"
                class="w-full min-w-0 rounded-lg border border-input bg-background px-3 py-2 font-mono text-sm ring-offset-background focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring sm:w-48"
              />
            </div>
          </div>
          <Button :disabled="!canCompare || loading" :loading="loading" data-testid="diff-compare-btn" class="w-full px-5 py-2 sm:w-auto" @click="handleCompare">
            {{ $t('views.AgentOutputDiffView.compare') }}
          </Button>
        </div>
        <div v-if="runsError" class="mt-4">
          <ErrorAlert :message="runsErrorMessage" :on-retry="loadRuns" />
        </div>
        <p v-else-if="!loadingRuns && recentRuns.length === 0" aria-live="polite" class="mt-4 text-sm text-muted-foreground" data-testid="diff-recent-runs-empty">
          {{ $t('views.AgentOutputDiffView.no_eligible_runs') }}
        </p>
      </BaseCard>

      <BaseCard v-if="loading" padding="lg" data-testid="diff-comparing">
        <div class="grid gap-4">
          <SkeletonBlock v-for="n in 3" :key="n" height-class="h-9 w-full" />
        </div>
      </BaseCard>
      <div v-else-if="result" class="space-y-6">
        <div
          v-if="!result.has_diff"
          data-testid="diff-identical-banner"
          class="rounded-lg border border-diff-added/30 bg-diff-added/10 p-4 text-center text-sm font-medium text-diff-added-text"
        >
          {{ $t('views.AgentOutputDiffView.outputs_identical') }}
        </div>

        <div class="flex flex-wrap gap-4 text-sm">
          <span class="rounded bg-muted px-2.5 py-1 tabular-nums text-muted-foreground">
            {{ $t('views.AgentOutputDiffView.lines_total', { count: totalLines }) }}
          </span>
          <span class="rounded bg-diff-added/10 px-2.5 py-1 tabular-nums text-diff-added-text">
            {{ $t('views.AgentOutputDiffView.added', { count: addedCount }) }}
          </span>
          <span class="rounded bg-diff-removed/10 px-2.5 py-1 tabular-nums text-diff-removed-text">
            {{ $t('views.AgentOutputDiffView.removed', { count: removedCount }) }}
          </span>
          <span class="rounded bg-muted px-2.5 py-1 tabular-nums text-muted-foreground">
            {{ $t('views.AgentOutputDiffView.unchanged', { count: unchangedCount }) }}
          </span>
        </div>

        <details class="rounded-lg border bg-card" data-testid="diff-raw-outputs-toggle">
          <summary class="cursor-pointer rounded-lg px-4 py-3 text-sm font-medium text-muted-foreground hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2">
            {{ $t('views.AgentOutputDiffView.raw_outputs') }}
          </summary>
          <div class="grid grid-cols-1 gap-4 border-t p-4 md:grid-cols-2">
            <div>
              <h4 class="mb-2 text-xs font-semibold text-muted-foreground">{{ $t('views.AgentOutputDiffView.run_a_output', { runId: runIdA }) }}</h4>
              <JsonViewer v-if="result.node_output_a" :data="result.node_output_a" :show-toolbar="true" :max-height="'16rem'" />
              <span v-else class="text-xs text-muted-foreground">—</span>
            </div>
            <div>
              <h4 class="mb-2 text-xs font-semibold text-muted-foreground">{{ $t('views.AgentOutputDiffView.run_b_output', { runId: runIdB }) }}</h4>
              <JsonViewer v-if="result.node_output_b" :data="result.node_output_b" :show-toolbar="true" :max-height="'16rem'" />
              <span v-else class="text-xs text-muted-foreground">—</span>
            </div>
          </div>
        </details>

        <DataCard padding="none" class="overflow-hidden">
          <div class="border-b bg-muted/50 px-4 py-2 text-xs font-medium text-muted-foreground">
            {{ $t('views.AgentOutputDiffView.line_level_diff') }} <span class="ml-2 text-diff-added-text">{{ $t('views.AgentOutputDiffView.plus_added') }}</span> <span class="ml-1 text-diff-removed-text">{{ $t('views.AgentOutputDiffView.minus_removed') }}</span>
          </div>
          <div class="table-wrapper">
            <table class="w-full text-left font-mono text-xs leading-relaxed">
              <thead>
                <tr>
                  <th scope="col" class="sr-only">{{ $t('views.AgentOutputDiffView.run_a') }}</th>
                  <th scope="col" class="sr-only">{{ $t('views.AgentOutputDiffView.plus_added') }}</th>
                  <th scope="col" class="sr-only">{{ $t('views.AgentOutputDiffView.run_b') }}</th>
                  <th scope="col" class="sr-only">{{ $t('views.AgentOutputDiffView.line_level_diff') }}</th>
                </tr>
              </thead>
              <tbody>
                <tr
                  v-if="result.diff_lines.length === 0"
                  class="text-center text-muted-foreground"
                >
                  <td colspan="4" class="px-4 py-6">{{ $t('views.AgentOutputDiffView.no_diff_lines') }}</td>
                </tr>
                <tr
                  v-for="(line, idx) in result.diff_lines"
                  :key="idx"
                  :class="diffRowClass(line)"
                >
                  <td class="w-12 select-none px-2 text-right text-muted-foreground">{{ line.line_a ?? '' }}</td>
                  <td class="w-px select-none px-1 text-muted-foreground">{{ diffMarker(line) }}</td>
                  <td class="w-12 select-none px-2 text-right text-muted-foreground">{{ line.line_b ?? '' }}</td>
                  <td class="whitespace-pre px-2 py-0.5" :class="diffContentClass(line)">{{ line.content }}</td>
                </tr>
              </tbody>
            </table>
          </div>
        </DataCard>
      </div>
    </template>
  </div>
</template>

<script setup lang="ts">
import { ref, computed, watch } from 'vue'
import { useRoute } from 'vue-router'
import { useI18n } from 'vue-i18n'
import { captureDegradedStatusLabel } from '../utils/runUtils'
import { api } from '../lib/api/client'
import { formatApiError } from '../lib/api/formatError'
import { useApi } from '../composables/useApi'
import { useDataFetch } from '../composables/useDataFetch'
import { useMutation } from '../composables/useMutation'
import type { components } from '../lib/api/client'
import ErrorAlert from '../components/shared/ErrorAlert.vue'
import JsonViewer from '../components/shared/JsonViewer.vue'
import SkeletonBlock from '../components/shared/SkeletonBlock.vue'
import DataCard from '../components/ui/DataCard.vue'
import BaseCard from '../components/ui/BaseCard.vue'
import Input from '../components/ui/Input.vue'
import PageHeader from '../components/shared/PageHeader.vue'
import Button from 'primevue/button'
import Select from '../components/shared/AppSelect.vue'

type NodeOutputDiffResponse = components['schemas']['NodeOutputDiffResponse']
type NodeOutputDiffLine = components['schemas']['NodeOutputDiffLine']

const route = useRoute()
const runIdA = ref('')
const nodeId = ref('')
const runIdB = ref('')
const result = ref<NodeOutputDiffResponse | null>(null)

// Deep link (/runs/diff?run_a=<id>&run_b=<id>) prefills the run pickers.
// Absent, blank or malformed params (an array from a repeated key, a
// non-string) are ignored, and a field the user has already typed is never
// overwritten — only an empty field is filled.
function readRunIdParam(raw: unknown): string {
  return typeof raw === 'string' ? raw.trim() : ''
}

watch(
  () => [route.query.run_a, route.query.run_b] as const,
  ([rawA, rawB]) => {
    const a = readRunIdParam(rawA)
    if (a && !runIdA.value.trim()) runIdA.value = a
    const b = readRunIdParam(rawB)
    if (b && !runIdB.value.trim()) runIdB.value = b
  },
  { immediate: true },
)

interface RecentRun {
  id: string
  pipeline_name: string
  status: string
  created_at: string
  capture_degraded?: boolean
}

const { get: getUntyped } = useApi()
// `runsError` is the summary fetch's own failure channel: a failed fetch must
// render a retryable error, never the "no recent runs" empty state.
const { loading: loadingRuns, error: runsError, data: summaryResp, load: loadRuns } = useDataFetch(
  async () => ({ data: await getUntyped<{ recent_runs: RecentRun[] }>('/api/v1/dashboard/summary') }),
  { immediate: true },
)

const recentRuns = computed<RecentRun[]>(() => summaryResp.value?.recent_runs ?? [])

const { t } = useI18n()
const runsErrorMessage = computed(() =>
  `${t('views.AgentOutputDiffView.recent_runs_load_failed')} ${runsError.value}`,
)
const recentRunOptions = computed(() =>
  recentRuns.value.map(run => ({
    value: run.id,
    label: t('views.AgentOutputDiffView.recent_run_option', {
      pipeline: run.pipeline_name,
      status: captureDegradedStatusLabel(
        run.status,
        run.status,
        run.capture_degraded,
        t('common.capture_degraded_status_label'),
      ),
      createdAt: run.created_at,
    }),
  })),
)



const canCompare = computed(() => {
  return runIdA.value.trim() && nodeId.value.trim() && runIdB.value.trim()
})

const totalLines = computed(() => result.value?.diff_lines.length ?? 0)

const addedCount = computed(() => {
  return result.value?.diff_lines.filter(l => l.type === 'added').length ?? 0
})

const removedCount = computed(() => {
  return result.value?.diff_lines.filter(l => l.type === 'removed').length ?? 0
})

const unchangedCount = computed(() => {
  return result.value?.diff_lines.filter(l => l.type === 'unchanged').length ?? 0
})

function diffRowClass(line: NodeOutputDiffLine): string {
  if (line.type === 'added') return 'bg-diff-added/5'
  if (line.type === 'removed') return 'bg-diff-removed/5'
  return ''
}

function diffContentClass(line: NodeOutputDiffLine): string {
  if (line.type === 'added') return 'text-diff-added-text'
  if (line.type === 'removed') return 'text-diff-removed-text'
  return 'text-foreground'
}

function diffMarker(line: NodeOutputDiffLine): string {
  if (line.type === 'added') return '+'
  if (line.type === 'removed') return '-'
  return ' '
}

const { loading, error, mutate: compare } = useMutation(async () => {
  const { data, error: apiError } = await api.POST('/api/v1/runs/diff', {
    body: {
      run_id_a: runIdA.value.trim(),
      node_id_a: nodeId.value.trim(),
      run_id_b: runIdB.value.trim(),
      node_id_b: nodeId.value.trim(),
    },
  })
  if (apiError) throw new Error(formatApiError(apiError))
  result.value = data as unknown as NodeOutputDiffResponse
  return data
})

async function handleCompare() {
  try {
    await compare()
  } catch (e) {
    // useMutation exposes the error for the page-level alert.
  }
}
</script>
