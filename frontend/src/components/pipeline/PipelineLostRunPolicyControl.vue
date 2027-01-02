<template>
  <div class="flex max-w-2xl flex-col gap-1">
    <div class="flex flex-wrap items-center gap-1" v-tooltip.bottom="$t('views.PipelineEditorView.lost_run_policy_help')">
      <label
        for="pipeline-lost-run-policy"
        class="whitespace-nowrap text-[10px] text-muted-foreground"
        :title="$t('views.PipelineEditorView.lost_run_policy_help')"
      >{{ $t('views.PipelineEditorView.lost_run_policy_label') }}:</label>
      <AppSelect
        id="pipeline-lost-run-policy"
        :model-value="policy"
        :options="policyOptions"
        option-label="label"
        option-value="value"
        size="small"
        :label="$t('views.PipelineEditorView.lost_run_policy_label')"
        :disabled="!canUpdatePipeline"
        :pt="{ label: { 'aria-describedby': 'pipeline-lost-run-policy-help' } }"
        @update:model-value="onPolicyUpdate"
        data-testid="pipeline-editor-lost-run-policy"
      />
      <label
        for="pipeline-lost-run-requeue-limit"
        class="whitespace-nowrap text-[10px] text-muted-foreground"
        :title="$t('views.PipelineEditorView.lost_run_policy_help')"
      >{{ $t('views.PipelineEditorView.lost_run_requeue_limit_label') }}:</label>
      <Input
        id="pipeline-lost-run-requeue-limit"
        :model-value="requeueLimit"
        type="number"
        min="1"
        max="5"
        step="1"
        inputmode="numeric"
        :aria-describedby="'pipeline-lost-run-policy-help'"
        class="w-16 px-1.5 py-1 text-xs"
        :disabled="!canUpdatePipeline || policy !== 'requeue'"
        @update:model-value="onLimitUpdate"
        data-testid="pipeline-editor-lost-run-requeue-limit"
      />
      <Button
        type="button"
        variant="secondary"
        size="xs"
        :disabled="saveDisabled"
        @click="emit('save')"
        data-testid="pipeline-editor-lost-run-save"
      >
        {{ $t('views.PipelineEditorView.lost_run_policy_save') }}
      </Button>
      <Button
        type="button"
        variant="secondary"
        size="xs"
        :disabled="!canUpdatePipeline"
        @click="emit('cancel')"
        data-testid="pipeline-editor-lost-run-cancel"
      >
        {{ $t('views.PipelineEditorView.lost_run_policy_cancel') }}
      </Button>
      <span id="pipeline-lost-run-policy-help" class="sr-only">{{ $t('views.PipelineEditorView.lost_run_policy_help') }}</span>
    </div>
    <div
      v-if="policy === 'requeue'"
      class="flex max-w-2xl flex-col gap-1 text-[10px] text-warning"
      data-testid="pipeline-editor-lost-run-warning"
    >
      <span aria-live="polite">{{ $t('views.PipelineEditorView.lost_run_policy_warning') }}</span>
      <Checkbox
        :model-value="acknowledged"
        :label="$t('views.PipelineEditorView.lost_run_policy_ack')"
        :disabled="!canUpdatePipeline"
        wrapper-class="items-start gap-1.5"
        @update:model-value="onAcknowledgementUpdate"
        data-testid="pipeline-editor-lost-run-ack"
      />
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { useI18n } from 'vue-i18n'
import AppSelect from '../shared/AppSelect.vue'
import Button from '../ui/Button.vue'
import Checkbox from '../ui/Checkbox.vue'
import Input from '../ui/Input.vue'

interface Props {
  policy: 'fail' | 'requeue'
  requeueLimit: string | number
  acknowledged: boolean
  canUpdatePipeline: boolean
}

const props = defineProps<Props>()
const { t } = useI18n()
const emit = defineEmits<{
  (e: 'update:policy', value: 'fail' | 'requeue'): void
  (e: 'update:requeueLimit', value: string | number): void
  (e: 'update:acknowledged', value: boolean): void
  (e: 'reset-ack'): void
  (e: 'save'): void
  (e: 'cancel'): void
}>()

const policyOptions = computed(() => [
  { label: t('views.PipelineEditorView.lost_run_policy_fail'), value: 'fail' },
  { label: t('views.PipelineEditorView.lost_run_policy_requeue'), value: 'requeue' },
])

const saveDisabled = computed(() => !props.canUpdatePipeline || (props.policy === 'requeue' && !props.acknowledged))

function onPolicyUpdate(value: unknown) {
  emit('update:policy', value === 'requeue' ? 'requeue' : 'fail')
  emit('reset-ack')
}

function onLimitUpdate(value: string | number | null) {
  emit('update:requeueLimit', value as string | number)
  emit('reset-ack')
}

function onAcknowledgementUpdate(value: boolean) {
  emit('update:acknowledged', value)
}
</script>
