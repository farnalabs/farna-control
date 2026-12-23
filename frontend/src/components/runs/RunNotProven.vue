<template>
  <BaseCard padding="lg" class="mb-6" data-testid="run-detail-not-proven">
    <CardHeader heading-level="h2" :title="$t('components.RunNotProven.title')" />
    <div class="space-y-2" data-testid="run-not-proven">
      <p class="text-xs text-muted-foreground">{{ $t('components.RunNotProven.hint') }}</p>
      <p
        v-if="!hasItems"
        data-testid="run-not-proven-unavailable"
        class="rounded-lg border border-dashed bg-muted/20 px-3 py-2 text-xs text-muted-foreground"
      >
        {{ $t('components.RunNotProven.unavailable') }}
      </p>
      <p
        v-else-if="list.length === 0"
        data-testid="run-not-proven-empty"
        class="rounded-lg border border-dashed bg-muted/20 px-3 py-2 text-xs text-muted-foreground"
      >
        {{ $t('components.RunNotProven.empty') }}
      </p>
      <ul v-else class="space-y-2">
        <li
          v-for="(item, index) in list"
          :key="`${index}:${item}`"
          data-testid="run-not-proven-item"
          class="rounded-lg border bg-muted/30 px-3 py-2 text-sm break-words"
        >
          {{ item }}
        </li>
      </ul>
    </div>
  </BaseCard>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import BaseCard from '../ui/BaseCard.vue'
import CardHeader from '../ui/CardHeader.vue'

const props = defineProps<{
  items?: string[] | null
}>()

const hasItems = computed(() => props.items != null)
const list = computed(() => props.items ?? [])
</script>
