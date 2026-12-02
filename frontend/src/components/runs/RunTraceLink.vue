<template>
  <a
    v-if="safeTraceUrl"
    :href="safeTraceUrl"
    target="_blank"
    rel="noopener noreferrer"
    data-testid="run-detail-view-trace"
    class="inline-flex items-center gap-1 rounded-md px-2 py-1 text-xs font-medium text-primary-text hover:bg-primary/10"
  >
    <ExternalLink aria-hidden="true" class="h-3.5 w-3.5" />
    {{ $t('views.RunDetailView.view_trace') }}
  </a>
  <span v-else class="text-xs text-muted-foreground">{{ $t('views.RunDetailView.view_trace') }}</span>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { ExternalLink } from '@lucide/vue'
import { safeExternalUrl } from '@/lib/safeUrl'

const props = defineProps<{ traceUrl: string | null | undefined }>()
const safeTraceUrl = computed(() => safeExternalUrl(props.traceUrl))
</script>
