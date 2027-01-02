<template>
  <BaseCard
    v-if="items.length > 0"
    padding="md"
    variant="muted"
    class="mb-4"
    data-testid="run-detail-lost-run-history"
  >
    <CardHeader heading-level="h2" header-class="mb-0!" :title="$t('views.RunDetailView.lost_run_history_title')" />
    <p class="mt-1 text-xs text-muted-foreground mb-3">{{ $t('views.RunDetailView.lost_run_history_help') }}</p>
    <ul class="space-y-2" aria-live="polite">
      <li
        v-for="(entry, entryIndex) in items"
        :key="`${entry.event_type}-${entryIndex}`"
        data-testid="run-detail-lost-run-history-entry"
        class="bg-card p-3"
      >
        <div class="flex flex-wrap items-center gap-2 text-xs">
          <span
            class="rounded-full px-2 py-0.5 text-[10px] font-medium"
            :class="eventClass(entry.event_type)"
          >{{ eventLabel(entry.event_type) }}</span>
          <span class="font-mono text-[10px] text-muted-foreground">{{ entry.event_type }}</span>
          <span class="font-medium">{{ entry.summary || entry.event_type }}</span>
          <span v-if="entry.claim_count !== null && entry.claim_count !== undefined" class="text-muted-foreground">
            {{ $t('views.RunDetailView.lost_run_history_claim_count', { count: entry.claim_count }) }}
          </span>
        </div>
        <p v-if="entry.detail" class="mt-1 text-xs whitespace-pre-wrap font-mono">{{ entry.detail }}</p>
      </li>
    </ul>
  </BaseCard>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { useI18n } from 'vue-i18n'
import BaseCard from '../ui/BaseCard.vue'
import CardHeader from '../ui/CardHeader.vue'

interface LostRunHistoryEntry {
  event_type?: string | null
  summary?: string | null
  detail?: string | null
  claim_count?: number | null
  created_at?: string | null
}

const props = defineProps<{ entries?: Record<string, unknown>[] | null }>()
const { t } = useI18n()

const items = computed<LostRunHistoryEntry[]>(() => (Array.isArray(props.entries) ? (props.entries as LostRunHistoryEntry[]) : []))

function eventLabel(eventType: string | null | undefined): string {
  if (eventType === 'run.requeued') return t('views.RunDetailView.lost_run_history_event_requeued')
  if (eventType === 'run.worker_lost') return t('views.RunDetailView.lost_run_history_event_worker_lost')
  return eventType ?? ''
}

function eventClass(eventType: string | null | undefined): string {
  if (eventType === 'run.requeued') return 'bg-warning/15 text-warning-text'
  return 'bg-destructive/10 text-destructive-text'
}
</script>
