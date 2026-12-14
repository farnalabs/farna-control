<template>
  <!-- FAR-2916: the enforcement state of the farna-control/verdict check. A
       published status that is not required blocks nothing, so advisory states
       must be named, not silently rendered as success. -->
  <Notice
    v-if="display"
    :variant="display.variant"
    :icon="false"
    :padding="'sm'"
    class="mb-4 text-sm"
    data-testid="run-detail-forge-enforcement"
    :data-forge-enforcement-state="display.state"
  >
    <h2 class="text-sm font-semibold tracking-tight">{{ $t(display.titleKey) }}</h2>
    <p data-testid="run-detail-forge-enforcement-reason" class="mt-1">
      {{ $t(display.reasonKey, { branch: display.branch ?? '' }) }}
    </p>
    <p
      v-if="display.remediationKey"
      data-testid="run-detail-forge-enforcement-remediation"
      class="mt-2"
    >
      {{ $t(display.remediationKey) }}
    </p>
  </Notice>
</template>

<script setup lang="ts">
import Notice from '../shared/Notice.vue'
import type { ForgeEnforcementDisplay } from '../../composables/useForgeEnforcement'

defineProps<{ display: ForgeEnforcementDisplay | null }>()
</script>
