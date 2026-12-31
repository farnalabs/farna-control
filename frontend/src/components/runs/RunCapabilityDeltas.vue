<template>
  <BaseCard v-if="deltas.length > 0" padding="lg" class="mb-6" data-testid="run-detail-capability-deltas">
    <CardHeader heading-level="h2" :title="$t('views.RunDetailView.capability_deltas_title')" />
    <div class="space-y-3">
      <CapabilityDeltaRow
        v-for="(delta, idx) in deltas"
        :key="capabilityDeltaKey(delta, idx)"
        :delta="delta"
        row-testid="run-detail-capability-delta-row"
      />
    </div>
  </BaseCard>
</template>

<script setup lang="ts">
import BaseCard from '@/components/ui/BaseCard.vue'
import CardHeader from '@/components/ui/CardHeader.vue'
import CapabilityDeltaRow from './CapabilityDeltaRow.vue'
import { capabilityDeltaKey, type CapabilityDelta } from './capabilityDeltas'

defineProps<{ deltas: CapabilityDelta[] }>()
</script>
