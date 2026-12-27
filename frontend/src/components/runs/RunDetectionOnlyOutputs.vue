<template>
  <DataCard
    class="mb-6"
    data-testid="run-detection-only-outputs"
    :title="$t('components.RunDetectionOnlyOutputs.title')"
    :description="$t('components.RunDetectionOnlyOutputs.help')"
    heading-level="h2"
    padding="lg"
    elevation="sm"
  >
    <TableSkeleton
      v-if="loading"
      data-testid="run-detection-only-outputs-loading"
      :columns="6"
      :rows="3"
      :aria-label="$t('components.RunDetectionOnlyOutputs.loading')"
      class="mt-3"
    />

    <ErrorAlert
      v-else-if="unavailable"
      data-testid="run-detection-only-outputs-unavailable"
      :message="$t('components.RunDetectionOnlyOutputs.unavailable')"
      :on-retry="load"
      retry-test-id="run-detection-only-outputs-retry"
      class="mt-3"
    />

    <EmptyState
      v-else-if="outputs.length === 0"
      data-testid="run-detection-only-outputs-empty"
      variant="bare"
      class="mt-3"
      :title="$t('components.RunDetectionOnlyOutputs.empty')"
    />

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

      <DetectionOnlyOutputsTable
        :outputs="outputs"
        :caption="$t('components.RunDetectionOnlyOutputs.table_caption')"
        table-testid="run-detection-only-outputs-table"
        row-testid="run-detection-only-outputs-row"
        class="mt-3"
      />
    </template>
  </DataCard>
</template>

<script setup lang="ts">
import DataCard from '@/components/ui/DataCard.vue'
import DetectionOnlyOutputsTable from '@/components/shared/DetectionOnlyOutputsTable.vue'
import EmptyState from '@/components/shared/EmptyState.vue'
import ErrorAlert from '@/components/shared/ErrorAlert.vue'
import TableSkeleton from '@/components/shared/TableSkeleton.vue'
import { onMounted, ref, watch } from 'vue'
import { api } from '@/lib/api/client'
import type { components } from '@/lib/api/client'

type DetectionOnlyOutput = components['schemas']['DetectionOnlyOutputItem']

const props = defineProps<{ runId: string }>()

const outputs = ref<DetectionOnlyOutput[]>([])
const loading = ref(false)
const unavailable = ref(false)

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
</script>
