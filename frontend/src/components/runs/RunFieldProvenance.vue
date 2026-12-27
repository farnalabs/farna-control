<template>
  <div class="space-y-2" :data-testid="testIdPrefix">
    <p class="text-xs text-muted-foreground">{{ $t(hintKey) }}</p>
    <dl class="space-y-2">
      <div
        v-for="row in displayRows"
        :key="row.key"
        class="rounded-lg border bg-muted/30 px-3 py-2 text-sm"
        :data-testid="`${testIdPrefix}-row`"
        :data-provenance-class="row.provenanceClass"
      >
        <dt class="font-mono text-xs break-all text-muted-foreground">
          {{ row.fieldLabelKey ? $t(row.fieldLabelKey) : row.field }}
        </dt>
        <dd class="mt-1" :class="multilineValue ? 'space-y-1' : 'flex flex-wrap items-center gap-2'">
          <div class="flex flex-wrap items-center gap-2">
            <span
              class="inline-flex items-center rounded-full px-2 py-0.5 text-xs font-medium"
              :class="row.badgeClass"
              :data-testid="`${testIdPrefix}-class`"
            >{{ $t(row.labelKey) }}</span>
            <span
              v-if="row.qualifier"
              class="text-xs text-muted-foreground"
              :data-testid="`${testIdPrefix}-qualifier`"
            >{{ $t(row.qualifier.labelKey) }}: {{ row.qualifier.value }}</span>
          </div>
          <component
            :is="multilineValue ? 'pre' : 'span'"
            v-if="row.valueText"
            class="text-xs break-words text-foreground"
            :class="multilineValue ? 'whitespace-pre-wrap font-mono' : ''"
            :data-testid="`${testIdPrefix}-value`"
          >{{ row.valueText }}</component>
        </dd>
      </div>
    </dl>
  </div>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { buildFieldProvenanceRows, type FieldProvenanceRecord, type FieldProvenanceRow } from '../../lib/fieldProvenance'

const props = withDefaults(
  defineProps<{
    records?: FieldProvenanceRecord[]
    rows?: FieldProvenanceRow[]
    testIdPrefix?: string
    hintKey?: string
    multilineValue?: boolean
  }>(),
  {
    records: () => [],
    testIdPrefix: 'run-field-provenance',
    hintKey: 'components.RunFieldProvenance.hint',
    multilineValue: false,
  },
)

const displayRows = computed<FieldProvenanceRow[]>(() =>
  props.rows ?? buildFieldProvenanceRows(props.records),
)
</script>
