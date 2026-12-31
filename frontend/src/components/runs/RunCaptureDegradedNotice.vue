<template>
  <!-- OBS-07: a run whose capture scrub failed is capture-degraded and its
       record is never presented as complete. The marker survives even when
       the run execution status itself is 'complete'. -->
  <Notice
    v-if="captureDegraded"
    id="capture-degraded"
    variant="warning"
    :icon="false"
    padding="sm"
    class="mb-4 text-sm"
    data-testid="run-detail-capture-degraded"
    :title="$t('views.RunDetailView.capture_degraded_title')"
    :message="$t('views.RunDetailView.capture_degraded_note')"
  >
    <p
      v-if="degradedCaptureClasses.length > 0"
      data-testid="run-detail-capture-degraded-classes"
      class="mt-1 text-xs"
    >
      {{ $t('views.RunDetailView.capture_degraded_classes', { classes: degradedCaptureClasses.join(', ') }) }}
    </p>
  </Notice>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import Notice from '../shared/Notice.vue'

const props = defineProps<{
  run: {
    capture_degraded?: boolean | null
    degraded_capture_classes?: unknown
  }
}>()

// OBS-07: the run's existing capture-degraded state, derived server-side from
// observation_captures.capture_degraded. A capture-degraded record is never
// labelled complete, regardless of the execution status.
const captureDegraded = computed(() => props.run.capture_degraded === true)
const degradedCaptureClasses = computed<string[]>(() => {
  const classes = props.run.degraded_capture_classes
  return Array.isArray(classes) ? classes.filter((name): name is string => typeof name === 'string' && name.length > 0) : []
})
</script>
