<template>
  <!-- FLOOR-03: recorded in-harness hook and projected rule-file outputs.
       They are detection-only reported data, never prevention. This is a
       STATIC record of what was reported for the run, so it is deliberately
       NOT an aria-live region. The section always renders: a run with no
       recorded outputs says so plainly, and a failed / 404 fetch shows an
       inline unavailable state without taking the rest of the run page down. -->
  <DataCard
    class="mb-6"
    data-testid="run-detection-only-outputs"
    :title="$t('components.RunDetectionOnlyOutputs.title')"
    :description="$t('components.RunDetectionOnlyOutputs.help')"
    heading-level="h2"
    padding="lg"
    elevation="sm"
  >
    <p v-if="loading" data-testid="run-detection-only-outputs-loading" class="mt-3 text-sm text-muted-foreground">
      {{ $t('components.RunDetectionOnlyOutputs.loading') }}
    </p>

    <Notice
      v-else-if="unavailable"
      data-testid="run-detection-only-outputs-unavailable"
      variant="info"
      :icon="false"
      padding="sm"
      radius="md"
      class="mt-3 text-sm"
    >
      <p>{{ $t('components.RunDetectionOnlyOutputs.unavailable') }}</p>
      <Button
        type="button"
        data-testid="run-detection-only-outputs-retry"
        class="mt-2 text-xs"
        @click="load"
        variant="secondary" size="sm"
      >
        {{ $t('components.RunDetectionOnlyOutputs.retry') }}
      </Button>
    </Notice>

    <p v-else-if="outputs.length === 0" data-testid="run-detection-only-outputs-empty" class="mt-3 text-sm text-muted-foreground">
      {{ $t('components.RunDetectionOnlyOutputs.empty') }}
    </p>

    <template v-else>
      <p class="mt-3 flex flex-wrap items-center gap-2 text-xs">
        <span
          data-testid="run-detection-only-outputs-label"
          class="inline-flex items-center rounded-full bg-muted px-2 py-0.5 font-medium text-foreground"
        >{{ $t('components.RunDetectionOnlyOutputs.detection_only_label') }}</span>
        <span
          data-testid="run-detection-only-outputs-provenance"
          class="inline-flex items-center rounded-full bg-muted px-2 py-0.5 font-medium text-foreground"
        >{{ $t('components.RunDetectionOnlyOutputs.provenance_reported') }}</span>
      </p>
      <p class="mt-1 text-xs text-muted-foreground">
        {{ $t('components.RunDetectionOnlyOutputs.disclosure') }}
      </p>

      <div class="table-wrapper mt-3">
        <table data-testid="run-detection-only-outputs-table" class="w-full text-left text-sm">
          <caption class="sr-only">{{ $t('components.RunDetectionOnlyOutputs.table_caption') }}</caption>
          <thead>
            <tr>
              <th scope="col" class="table-header">{{ $t('components.RunDetectionOnlyOutputs.column_source') }}</th>
              <th scope="col" class="table-header">{{ $t('components.RunDetectionOnlyOutputs.column_name') }}</th>
              <th scope="col" class="table-header">{{ $t('components.RunDetectionOnlyOutputs.column_label') }}</th>
              <th scope="col" class="table-header">{{ $t('components.RunDetectionOnlyOutputs.column_provenance') }}</th>
              <th scope="col" class="table-header">{{ $t('components.RunDetectionOnlyOutputs.column_author') }}</th>
              <th scope="col" class="table-header">{{ $t('components.RunDetectionOnlyOutputs.column_summary') }}</th>
            </tr>
          </thead>
          <tbody class="divide-y divide-border">
            <tr
              v-for="output in outputs"
              :key="output.id"
              data-testid="run-detection-only-outputs-row"
            >
              <td class="table-cell">{{ sourceKindLabel(output.source_kind) }}</td>
              <td class="table-cell font-mono text-xs">{{ output.source_name }}</td>
              <td class="table-cell">{{ $t('components.RunDetectionOnlyOutputs.detection_only_label') }}</td>
              <td class="table-cell">{{ $t('components.RunDetectionOnlyOutputs.provenance_reported') }}</td>
              <td class="table-cell">{{ output.author }}</td>
              <td class="table-cell">{{ summarize(output) }}</td>
            </tr>
          </tbody>
        </table>
      </div>
    </template>
  </DataCard>
</template>

<script setup lang="ts">
import DataCard from '@/components/ui/DataCard.vue'
import Button from '@/components/ui/Button.vue'
import Notice from '@/components/shared/Notice.vue'
import { onMounted, ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import { api } from '@/lib/api/client'
import type { components } from '@/lib/api/client'

type DetectionOnlyOutput = components['schemas']['DetectionOnlyOutputItem']

const props = defineProps<{ runId: string }>()
const { t } = useI18n()

const outputs = ref<DetectionOnlyOutput[]>([])
const loading = ref(false)
const unavailable = ref(false)

/** A monotonic request id guards against a stale response overwriting a newer run. */
let requestId = 0

async function load(): Promise<void> {
  const current = ++requestId
  loading.value = true
  unavailable.value = false
  try {
    const { data, error } = await api.GET('/api/v1/runs/{run_id}/detection-only-outputs', {
      params: { path: { run_id: props.runId } },
    })
    if (current !== requestId) return
    if (error || !data) {
      outputs.value = []
      unavailable.value = true
      return
    }
    outputs.value = data.outputs ?? []
  } catch {
    if (current !== requestId) return
    outputs.value = []
    unavailable.value = true
  } finally {
    if (current === requestId) loading.value = false
  }
}

onMounted(load)
watch(() => props.runId, load)

const SOURCE_KIND_KEYS: Record<string, string> = {
  in_harness_hook: 'components.RunDetectionOnlyOutputs.source_in_harness_hook',
  projected_rule_file: 'components.RunDetectionOnlyOutputs.source_projected_rule_file',
}

function sourceKindLabel(kind: string): string {
  return t(SOURCE_KIND_KEYS[kind] ?? 'components.RunDetectionOnlyOutputs.source_unknown')
}

function summarize(output: DetectionOnlyOutput): string {
  if (output.summary) return output.summary
  return JSON.stringify(output.output)
}
</script>
