<template>
  <BaseCard padding="lg" class="mb-6" data-testid="run-detail-governance-posture">
    <CardHeader heading-level="h2" :title="$t('components.RunGovernancePosture.title')" />
    <RunFieldProvenance
      :rows="governancePostureRows"
      test-id-prefix="run-governance-posture"
      hint-key="components.RunGovernancePosture.hint"
      multiline-value
    />
  </BaseCard>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import BaseCard from '../ui/BaseCard.vue'
import CardHeader from '../ui/CardHeader.vue'
import RunFieldProvenance from './RunFieldProvenance.vue'
import { buildGovernancePostureRows, type GovernancePostureRecord } from './governancePosture'

const props = defineProps<{
  posture: GovernancePostureRecord | null
}>()

const governancePostureRows = computed(() => buildGovernancePostureRows(props.posture))
</script>
