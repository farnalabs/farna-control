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
    <div data-testid="run-detail-heartbeat" id="run-detail-heartbeat-anchor" class="flex gap-3 sm:gap-4">
      <dt class="w-28 shrink-0 font-medium text-foreground">{{ $t('views.RunDetailView.last_heartbeat') }}</dt>{{ ' ' }}<dd class="min-w-0 break-words" :class="stale ? 'font-medium text-warning-text' : ''">{{ heartbeatText }}<span v-if="stale"> ({{ $t('views.RunDetailView.stale') }})</span></dd>
    </div>
  </dl>
</template>

<script setup lang="ts">
defineProps<{
  timestamps: { created: string; started: string; completed: string }
  triggerActorText: string
  heartbeatText: string
  stale: boolean
}>()
</script>
