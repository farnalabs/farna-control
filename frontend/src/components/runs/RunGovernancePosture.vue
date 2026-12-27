<template>
  <div class="space-y-2" data-testid="run-governance-posture">
    <p class="text-xs text-muted-foreground">{{ $t('components.RunGovernancePosture.hint') }}</p>
    <p
      v-if="posture == null"
      data-testid="run-governance-posture-unavailable"
      class="rounded-lg border border-dashed bg-muted/20 px-3 py-2 text-xs text-muted-foreground"
    >
      {{ $t('components.RunGovernancePosture.unavailable') }}
    </p>
    <dl v-else class="space-y-2">
      <div
        v-for="row in rows"
        :key="row.key"
        class="rounded-lg border bg-muted/30 px-3 py-2 text-sm"
        data-testid="run-governance-posture-row"
        :data-provenance-class="row.provenanceClass"
      >
        <dt class="font-mono text-xs break-all text-muted-foreground">
          {{ row.fieldLabelKey ? $t(row.fieldLabelKey) : row.field }}
        </dt>
        <dd class="mt-1 space-y-1">
          <div class="flex flex-wrap items-center gap-2">
            <span
              class="inline-flex items-center rounded-full px-2 py-0.5 text-xs font-medium"
              :class="row.badgeClass"
              data-testid="run-governance-posture-class"
            >{{ $t(row.labelKey) }}</span>
            <span
              v-if="row.qualifier"
              class="text-xs text-muted-foreground"
              data-testid="run-governance-posture-qualifier"
            >{{ $t(row.qualifier.labelKey) }}: {{ row.qualifier.value }}</span>
          </div>
          <pre
            v-if="row.valueText"
            class="whitespace-pre-wrap break-words font-mono text-xs text-foreground"
            data-testid="run-governance-posture-value"
          >{{ row.valueText }}</pre>
        </dd>
      </div>
    </dl>
  </div>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { buildGovernancePostureRows, type GovernancePostureRecord, type GovernancePostureRow } from './governancePosture'

const props = defineProps<{
  posture?: GovernancePostureRecord | null
}>()

const rows = computed<GovernancePostureRow[]>(() => (props.posture ? buildGovernancePostureRows(props.posture) : []))
</script>
