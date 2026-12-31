<template>
  <article data-testid="agent-activity-record" class="rounded-lg border bg-muted/30 p-4 text-sm">
    <header class="flex flex-wrap items-center gap-2">
      <h3 class="text-sm font-semibold text-foreground">
        {{ $t('components.AgentActivityRecord.record_label', { index: index + 1 }) }}
      </h3>
      <span
        data-testid="agent-activity-record-provenance"
        class="inline-flex items-center rounded-full bg-muted px-2 py-0.5 text-xs font-medium text-foreground"
      >
        {{ $t('components.AgentActivityRecord.provenance_label') }}: {{ provenanceText }}
      </span>
      <span
        v-if="record.capture_degraded"
        data-testid="agent-activity-record-degraded"
        class="inline-flex items-center rounded-full bg-warning/10 px-2 py-0.5 text-xs font-medium text-warning-text"
      >
        {{ $t('components.AgentActivityRecord.degraded_badge') }}
      </span>
    </header>

    <dl class="mt-2 flex flex-wrap gap-x-6 gap-y-1 text-xs text-muted-foreground">
      <div v-if="record.captured_at" class="flex gap-1">
        <dt class="font-medium">{{ $t('components.AgentActivityRecord.captured_at_label') }}</dt>
        <dd><time :datetime="record.captured_at">{{ formattedCapturedAt }}</time></dd>
      </div>
      <div class="flex gap-1">
        <dt class="font-medium">{{ $t('components.AgentActivityRecord.schema_version_label') }}</dt>
        <dd>{{ record.schema_version }}</dd>
      </div>
    </dl>

    <p
      v-if="record.capture_degraded"
      data-testid="agent-activity-record-withheld"
      class="mt-2 text-xs text-muted-foreground"
    >
      {{ $t('components.AgentActivityRecord.withheld_note') }}
    </p>

    <template v-else>
      <p
        v-if="fieldEntries.length === 0"
        data-testid="agent-activity-record-no-fields"
        class="mt-2 text-xs text-muted-foreground"
      >
        {{ $t('components.AgentActivityRecord.no_fields') }}
      </p>
      <div v-else class="table-wrapper mt-3">
        <table data-testid="agent-activity-record-fields" class="w-full text-left text-sm">
          <caption class="sr-only">
            {{ $t('components.AgentActivityRecord.record_label', { index: index + 1 }) }}
          </caption>
          <thead>
            <tr>
              <th scope="col" class="table-header">{{ $t('components.AgentActivityRecord.field_column') }}</th>
              <th scope="col" class="table-header">{{ $t('components.AgentActivityRecord.value_column') }}</th>
            </tr>
          </thead>
          <tbody class="divide-y divide-border">
            <tr
              v-for="[field, value] in fieldEntries"
              :key="field"
              data-testid="agent-activity-record-field"
            >
              <th scope="row" class="table-cell font-mono text-xs">{{ field }}</th>
              <td class="table-cell">
                <code class="whitespace-pre-wrap break-words font-mono text-xs">{{ formatFieldValue(value) }}</code>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </template>
  </article>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { useI18n } from 'vue-i18n'
import type { components } from '@/lib/api/client'
import { formatDateShortWithTime } from '@/lib/formatDate'

type AgentActivityCaptureRecord = components['schemas']['AgentActivityCaptureRecord']

const props = defineProps<{
  record: AgentActivityCaptureRecord
  index: number
}>()

const { t } = useI18n()

const fieldEntries = computed<[string, unknown][]>(() =>
  Object.entries((props.record.fields ?? {}) as Record<string, unknown>),
)

const PROVENANCE_LABEL_KEYS: Record<string, string> = {
  observed: 'components.AgentActivityRecord.provenance_observed',
  derived: 'components.AgentActivityRecord.provenance_derived',
  reported: 'components.AgentActivityRecord.provenance_reported',
  attested: 'components.AgentActivityRecord.provenance_attested',
}

function provenanceLabel(provenance: string | null | undefined): string {
  if (!provenance) return t('components.AgentActivityRecord.provenance_not_recorded')
  const key = PROVENANCE_LABEL_KEYS[provenance]
  if (!key) return t('components.AgentActivityRecord.provenance_unknown')
  return t(key)
}

const provenanceText = computed<string>(() => provenanceLabel(props.record.provenance))

const formattedCapturedAt = computed<string>(() => formatDateShortWithTime(props.record.captured_at))

function formatFieldValue(value: unknown): string {
  if (value === null || value === undefined) return t('components.AgentActivityRecord.value_unavailable')
  if (typeof value === 'string') return value
  if (typeof value === 'number' || typeof value === 'boolean') return String(value)
  return JSON.stringify(value, null, 2) ?? t('components.AgentActivityRecord.value_unavailable')
}
</script>
