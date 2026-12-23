<template>
  <div class="space-y-2" data-testid="run-field-provenance">
    <p class="text-xs text-muted-foreground">{{ $t('components.RunFieldProvenance.hint') }}</p>
    <dl class="space-y-2">
      <div
        v-for="row in rows"
        :key="row.key"
        class="rounded-lg border bg-muted/30 px-3 py-2 text-sm"
        data-testid="run-field-provenance-row"
        :data-provenance-class="row.provenanceClass"
      >
        <dt class="font-mono text-xs break-all text-muted-foreground">{{ row.field }}</dt>
        <dd class="mt-1 flex flex-wrap items-center gap-2">
          <span
            class="inline-flex items-center rounded-full px-2 py-0.5 text-xs font-medium"
            :class="row.badgeClass"
            data-testid="run-field-provenance-class"
          >{{ $t(row.labelKey) }}</span>
          <span
            v-if="row.qualifier"
            class="text-xs text-muted-foreground"
            data-testid="run-field-provenance-qualifier"
          >{{ $t(row.qualifier.labelKey) }}: {{ row.qualifier.value }}</span>
          <span
            v-if="row.valueText"
            class="text-xs break-words text-foreground"
            data-testid="run-field-provenance-value"
          >{{ row.valueText }}</span>
        </dd>
      </div>
    </dl>
  </div>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { buildFieldProvenanceRows, type FieldProvenanceRecord, type FieldProvenanceRow } from '../../lib/fieldProvenance'

const props = defineProps<{
  records: FieldProvenanceRecord[]
}>()

const rows = computed<FieldProvenanceRow[]>(() => buildFieldProvenanceRows(props.records))
</script>
