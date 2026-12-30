<template>
  <div
    class="flex items-center gap-1"
    v-tooltip.bottom="$t('views.PipelineEditorView.queue_priority_help')"
  >
    <label
      for="pipeline-queue-priority"
      class="whitespace-nowrap text-[10px] text-muted-foreground"
      :title="$t('views.PipelineEditorView.queue_priority_help')"
    >{{ $t('views.PipelineEditorView.queue_priority_label') }}:</label>
    <!-- The key remount resets PrimeVue's internal input DOM on a rejected
         write: resetting the model back to the value already rendered is a
         no-op patch, which would leave the rejected text on screen. -->
    <Input
      :key="inputRenderKey"
      id="pipeline-queue-priority"
      v-model.number="queuePriorityInput"
      type="number"
      min="0"
      max="9"
      step="1"
      inputmode="numeric"
      aria-describedby="pipeline-queue-priority-help"
      class="w-16 rounded-md border border-input bg-background px-1.5 py-1 text-xs"
      :disabled="!canUpdatePipeline"
      @change="updateQueuePriority"
      data-testid="pipeline-editor-queue-priority"
    />
    <span id="pipeline-queue-priority-help" class="sr-only">{{ $t('views.PipelineEditorView.queue_priority_help') }}</span>
    <output
      v-if="queuePriorityBandName"
      class="text-[10px] text-muted-foreground"
      :aria-label="$t('views.PipelineEditorView.queue_priority_band_aria', { band: queuePriorityBandName })"
      data-testid="pipeline-editor-queue-priority-band"
    >{{ queuePriorityBandName }}</output>
    <span
      v-if="queuePriorityError"
      role="alert"
      class="max-w-56 truncate text-xs text-destructive"
      :title="queuePriorityError"
      data-testid="pipeline-editor-queue-priority-error"
    >{{ queuePriorityError }}</span>
  </div>
</template>

<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import Input from '../ui/Input.vue'
import { api } from '../../lib/api/client'
import { formatApiError } from '../../lib/api/formatError'
import { withTimeout } from '../../lib/requestTimeout'
import { QUEUE_PRIORITY_MAX, QUEUE_PRIORITY_MIN, queuePriorityBandLabel } from '../../utils/queuePriority'

interface Props {
  pipelineId: string
  pipeline: { queue_priority?: number | null } | null | undefined
  canUpdatePipeline: boolean
}

const props = defineProps<Props>()
const { t } = useI18n()

const queuePriorityInput = ref<string | number>('')
const storedQueuePriority = ref<number | null>(null)
const queuePriorityError = ref<string | null>(null)
const inputRenderKey = ref(0)

function syncQueuePriorityFromPipeline() {
  const stored = props.pipeline?.queue_priority
  storedQueuePriority.value = typeof stored === 'number' ? stored : null
  queuePriorityInput.value = stored ?? ''
  inputRenderKey.value += 1
}

watch(
  () => props.pipeline?.queue_priority,
  () => syncQueuePriorityFromPipeline(),
  { immediate: true },
)

const queuePriorityBandName = computed(() => {
  const raw = String(queuePriorityInput.value ?? '').trim()
  if (raw === '') return ''
  const parsed = Number(raw)
  if (!Number.isInteger(parsed) || parsed < QUEUE_PRIORITY_MIN || parsed > QUEUE_PRIORITY_MAX) return ''
  return queuePriorityBandLabel(parsed, 'pipeline queue_priority', t)
})

async function updateQueuePriority() {
  if (!props.canUpdatePipeline) return
  const raw = String(queuePriorityInput.value ?? '').trim()
  const parsed = Number(raw)
  if (raw === '' || !Number.isInteger(parsed) || parsed < QUEUE_PRIORITY_MIN || parsed > QUEUE_PRIORITY_MAX) {
    queuePriorityError.value = t('views.PipelineEditorView.queue_priority_out_of_range', {
      min: QUEUE_PRIORITY_MIN,
      max: QUEUE_PRIORITY_MAX,
    })
    queuePriorityInput.value = storedQueuePriority.value ?? ''
    inputRenderKey.value += 1
    return
  }
  try {
    await withTimeout((signal) => api.PATCH('/api/v1/pipelines/{pipeline_id}', {
      params: { path: { pipeline_id: props.pipelineId } },
      body: { queue_priority: parsed },
      signal,
    }))
    storedQueuePriority.value = parsed
    queuePriorityInput.value = parsed
    queuePriorityError.value = null
  } catch (e: unknown) {
    queuePriorityError.value = t('views.PipelineEditorView.queue_priority_update_failed', { error: formatApiError(e) })
    queuePriorityInput.value = storedQueuePriority.value ?? ''
    inputRenderKey.value += 1
  }
}
</script>
