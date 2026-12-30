<template>
  <dl class="space-y-1 text-xs text-muted-foreground">
    <div class="flex gap-3 sm:gap-4">
      <dt class="w-28 shrink-0 font-medium text-foreground">{{ $t('views.RunDetailView.created') }}</dt>{{ ' ' }}<dd class="min-w-0 break-words">{{ timestamps.created }}</dd>
    </div>
    <div class="flex gap-3 sm:gap-4">
      <dt class="w-28 shrink-0 font-medium text-foreground">{{ $t('views.RunDetailView.started') }}</dt>{{ ' ' }}<dd class="min-w-0 break-words">{{ timestamps.started }}</dd>
    </div>
    <div class="flex gap-3 sm:gap-4">
      <dt class="w-28 shrink-0 font-medium text-foreground">{{ $t('views.RunDetailView.completed') }}</dt>{{ ' ' }}<dd class="min-w-0 break-words">{{ timestamps.completed }}</dd>
    </div>
    <div data-testid="run-detail-trigger-actor" class="flex gap-3 sm:gap-4">
      <dt class="w-28 shrink-0 font-medium text-foreground">{{ $t('views.RunDetailView.triggered_by') }}</dt>{{ ' ' }}<dd class="min-w-0 break-words">{{ triggerActorText }}</dd>
    </div>
    <div class="flex gap-3 sm:gap-4">
      <dt class="w-28 shrink-0 font-medium text-foreground">{{ $t('views.RunDetailView.queue_priority_label') }}</dt>{{ ' ' }}
      <dd
        data-testid="run-detail-queue-priority"
        class="min-w-0 break-words"
        :title="queuePriorityTitle"
        :aria-label="queuePriorityTitle"
      >{{ queuePriorityBand }}</dd>
    </div>
    <div data-testid="run-detail-heartbeat" id="run-detail-heartbeat-anchor" class="flex gap-3 sm:gap-4">
      <dt class="w-28 shrink-0 font-medium text-foreground">{{ $t('views.RunDetailView.last_heartbeat') }}</dt>{{ ' ' }}<dd class="min-w-0 break-words" :class="stale ? 'font-medium text-warning-text' : ''">{{ heartbeatText }}<span v-if="stale"> ({{ $t('views.RunDetailView.stale') }})</span></dd>
    </div>
  </dl>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { useI18n } from 'vue-i18n'
import { queuePriorityBandLabel, queuePriorityTitle as buildQueuePriorityTitle } from '../../utils/queuePriority'

const props = defineProps<{
  timestamps: { created: string; started: string; completed: string }
  triggerActorText: string
  heartbeatText: string
  stale: boolean
  queuePriority: number
  runId: string
}>()

const { t } = useI18n()

// FAR-3739: stored capacity-queue priority snapshot, rendered as its band
// name with the numeric value and ordering in the title/aria-label.
const queuePriorityBand = computed(() =>
  queuePriorityBandLabel(props.queuePriority, `run ${props.runId} queue_priority`, t),
)
const queuePriorityTitle = computed(() =>
  buildQueuePriorityTitle(props.queuePriority, `run ${props.runId} queue_priority`, t),
)
</script>
