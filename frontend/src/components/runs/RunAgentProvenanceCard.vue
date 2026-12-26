<template>
  <BaseCard v-if="provenance" padding="lg" class="mb-6" data-testid="run-detail-agent-provenance">
    <RunAgentProvenance
      :provenance="provenance"
      :node-labels="nodeLabels"
      :can-view-agent-version="canViewAgentVersion"
    />
  </BaseCard>
</template>

<script setup lang="ts">
import BaseCard from '../ui/BaseCard.vue'
import RunAgentProvenance from './RunAgentProvenance.vue'
import type { RunAgentProvenance as RunAgentProvenanceData } from './agentProvenance'

withDefaults(defineProps<{
  provenance?: RunAgentProvenanceData | null
  nodeLabels?: Record<string, string>
  canViewAgentVersion?: boolean
}>(), { provenance: null, nodeLabels: () => ({}), canViewAgentVersion: false })
</script>
