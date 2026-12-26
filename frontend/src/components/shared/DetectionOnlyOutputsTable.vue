<template>
  <div class="table-wrapper">
    <table :data-testid="tableTestid" class="w-full text-left text-sm">
      <caption class="sr-only">{{ caption }}</caption>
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
          v-for="(output, index) in outputs"
          :key="detectionOnlyRowKey(output, index)"
          :data-testid="rowTestid"
        >
          <td class="table-cell">{{ sourceKindLabel(output.source_kind) }}</td>
          <td class="table-cell font-mono text-xs">{{ output.source_name }}</td>
          <td class="table-cell">{{ $t('components.RunDetectionOnlyOutputs.detection_only_label') }}</td>
          <td class="table-cell">{{ $t('components.RunDetectionOnlyOutputs.provenance_reported') }}</td>
          <td class="table-cell">{{ output.author }}</td>
          <td class="table-cell">{{ detectionOnlyOutputSummary(output) }}</td>
        </tr>
      </tbody>
    </table>
  </div>
</template>

<script setup lang="ts">
import { useI18n } from 'vue-i18n'
import {
  DETECTION_ONLY_SOURCE_KIND_KEYS,
  DETECTION_ONLY_SOURCE_UNKNOWN_KEY,
  detectionOnlyOutputSummary,
  detectionOnlyRowKey,
  type DetectionOnlyOutputRecord,
} from '@/lib/detectionOnlyOutputs'

defineProps<{
  outputs: DetectionOnlyOutputRecord[]
  caption: string
  tableTestid: string
  rowTestid: string
}>()

const { t } = useI18n()

function sourceKindLabel(kind: unknown): string {
  const key = typeof kind === 'string' ? kind : ''
  return t(DETECTION_ONLY_SOURCE_KIND_KEYS[key] ?? DETECTION_ONLY_SOURCE_UNKNOWN_KEY)
}
</script>
