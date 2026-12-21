<template>
  <!-- FAR-3384: binding capability deltas recorded in the immutable run binding snapshot -->
  <BaseCard v-if="deltas.length > 0" padding="lg" class="mb-6" data-testid="run-detail-capability-deltas">
    <CardHeader heading-level="h2" :title="$t('views.RunDetailView.capability_deltas_title')" />
    <div class="space-y-3">
      <div
        v-for="(delta, idx) in deltas"
        :key="`${delta.port ?? ''}-${delta.capability ?? ''}-${idx}`"
        data-testid="run-detail-capability-delta-row"
        class="rounded-lg border bg-muted/30 px-4 py-3 text-sm"
      >
        <dl class="grid grid-cols-1 gap-x-6 gap-y-2 sm:grid-cols-2">
          <div>
            <dt class="text-xs font-medium text-muted-foreground">{{ $t('views.RunDetailView.capability_delta_port') }}</dt>
            <dd>{{ delta.port || '—' }}</dd>
          </div>
          <div>
            <dt class="text-xs font-medium text-muted-foreground">{{ $t('views.RunDetailView.capability_delta_adapter') }}</dt>
            <dd>
              {{ delta.adapter_identifier || '—' }}
              <span v-if="delta.adapter_version" class="text-muted-foreground">({{ delta.adapter_version }})</span>
            </dd>
          </div>
          <div>
            <dt class="text-xs font-medium text-muted-foreground">{{ $t('views.RunDetailView.capability_delta_capability') }}</dt>
            <dd>{{ delta.capability || '—' }}</dd>
          </div>
          <div>
            <dt class="text-xs font-medium text-muted-foreground">{{ $t('views.RunDetailView.capability_delta_requirement') }}</dt>
            <dd>{{ capabilityRequirementLabel(delta.requirement) }}</dd>
          </div>
          <div class="sm:col-span-2">
            <dt class="text-xs font-medium text-muted-foreground">{{ $t('views.RunDetailView.capability_delta_reason') }}</dt>
            <dd>{{ delta.reason || '—' }}</dd>
          </div>
          <div class="sm:col-span-2">
            <dt class="text-xs font-medium text-muted-foreground">{{ $t('views.RunDetailView.capability_delta_effect') }}</dt>
            <dd>{{ delta.effect || '—' }}</dd>
          </div>
          <div class="sm:col-span-2">
            <dt class="text-xs font-medium text-muted-foreground">{{ $t('views.RunDetailView.capability_delta_reference') }}</dt>
            <dd><code class="rounded bg-muted px-1.5 py-0.5 font-mono text-xs">{{ delta.reference || '—' }}</code></dd>
          </div>
        </dl>
      </div>
    </div>
  </BaseCard>
</template>

<script setup lang="ts">
import { useI18n } from 'vue-i18n'
import BaseCard from '@/components/ui/BaseCard.vue'
import CardHeader from '@/components/ui/CardHeader.vue'

defineProps<{ deltas: Record<string, string>[] }>()

const { t } = useI18n()

function capabilityRequirementLabel(requirement: string | undefined): string {
  if (requirement === 'required') return t('views.RunDetailView.capability_delta_required')
  if (requirement === 'optional') return t('views.RunDetailView.capability_delta_optional')
  return requirement ?? '—'
}
</script>
