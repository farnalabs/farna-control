<template>
  <section class="lg:col-span-2">
    <CardHeader heading-level="h2" :title="$t('views.EvalEditorView.existing_evals')" />
    <ErrorAlert v-if="evalsError" :message="evalsError" :on-retry="retry" compact class="mb-2" />

    <div v-if="!selectedPipelineId" class="rounded-lg border bg-card p-6 text-center text-sm text-muted-foreground">
      {{ $t('views.EvalEditorView.prompt_select_pipeline') }}
    </div>

    <div v-else-if="evalsLoading" class="space-y-2" data-testid="eval-editor-loading-skeleton">
      <div v-for="n in 3" :key="`eval-editor-skeleton-${n}`" class="rounded-lg border bg-card p-4">
        <SkeletonBlock height-class="h-5 w-1/3" />
        <SkeletonBlock class="mt-2" height-class="h-4 w-2/3" />
      </div>
    </div>

    <EmptyState
      v-else-if="evals.length === 0"
      :title="$t('views.EvalEditorView.no_evals_yet')"
    />

    <div v-else class="space-y-2">
      <BaseCard
        v-for="ev in evals"
        :key="ev.id"
        variant="bordered"
        padding="md"
        elevation="sm"
      >
        <div class="flex items-start justify-between gap-2">
          <div class="min-w-0 flex-1">
            <p class="truncate font-medium">{{ ev.name }}</p>
            <div class="mt-1 flex flex-wrap items-center gap-2">
              <span class="inline-block rounded bg-primary/10 px-2 py-0.5 text-xs font-medium text-primary-text">{{ ev.eval_type === 'model_judge' ? $t('views.EvalEditorView.judging.mechanismTyped') : ev.eval_type }}</span>
              <!-- ADR 066 §0: the judge display is composed by the backend
                   naming module and rendered verbatim — never composed here. -->
              <span
                v-if="ev.judge?.display"
                class="inline-block rounded bg-muted px-2 py-0.5 text-xs text-muted-foreground"
                data-testid="eval-editor-judge-display"
              >{{ ev.judge.display }}</span>
              <span
                v-if="evalGateActions[ev.id]"
                class="inline-block rounded px-2 py-0.5 text-xs font-medium"
                :class="evalGateActions[ev.id] === 'block' ? 'bg-destructive/10 text-destructive-text' : 'bg-warning/10 text-warning-text'"
                data-testid="policy-gate-badge"
              >
                {{ evalGateActions[ev.id] === 'block' ? $t('views.EvalEditorView.policyGate.badgeBlock') : $t('views.EvalEditorView.policyGate.badgeWarn') }}
              </span>
              <span v-if="ev.pass_threshold != null" class="text-xs text-muted-foreground">
                {{ $t('views.EvalEditorView.threshold', { value: ev.pass_threshold.toFixed(2) }) }}
              </span>
              <span v-if="ev.node_id" class="text-xs text-muted-foreground font-mono">
                {{ $t('views.EvalEditorView.node_prefix', { id: shortId(ev.node_id) }) }}
              </span>
            </div>
          </div>
          <div class="flex shrink-0 items-center gap-1">
            <Button
              type="button"
              data-testid="eval-editor-edit"
              variant="secondary-text"
              size="xs"
              :aria-label="$t('common.edit')"
              :title="$t('common.edit')"
              @click="emit('edit', ev)"
            >
              <template #icon><Pencil class="h-4 w-4" aria-hidden="true" /></template>
            </Button>
            <Button
              type="button"
              v-if="canDeleteEval && deletingEvalId !== ev.id"
              data-testid="eval-editor-delete"
              variant="danger-text"
              size="xs"
              :aria-label="$t('common.delete')"
              :title="$t('common.delete')"
              @click="emit('confirm-delete', ev.id)"
            >
              <template #icon><Trash2 class="h-4 w-4" aria-hidden="true" /></template>
            </Button>
            <div v-else-if="canDeleteEval" class="flex items-center gap-1">
              <Button
                type="button"
                variant="danger"
                size="sm"
                :disabled="deleting"
                data-testid="eval-editor-confirm-delete"
                @click="emit('delete', ev.id)"
              >
                {{ deleting ? $t('common.deleting') : $t('common.confirm') }}
              </Button>
              <Button
                type="button"
                variant="plain"
                size="xs"
                data-testid="eval-editor-cancel-delete"
                @click="emit('cancel-delete')"
              >
                {{ $t('common.no') }}
              </Button>
            </div>
          </div>
        </div>
      </BaseCard>
    </div>
  </section>
</template>

<script setup lang="ts">
import { Pencil, Trash2 } from '@lucide/vue'
import { shortId } from '../../utils/format'
import Button from '../ui/Button.vue'
import BaseCard from '../ui/BaseCard.vue'
import CardHeader from '../ui/CardHeader.vue'
import EmptyState from '../shared/EmptyState.vue'
import ErrorAlert from '../shared/ErrorAlert.vue'
import SkeletonBlock from '../shared/SkeletonBlock.vue'

/** The display shape of an eval row (structurally the view's `EvalDefinition`). */
interface EvalListItem {
  id: string
  pipeline_id: string
  node_id: string | null
  name: string
  eval_type: string
  config_json: Record<string, unknown>
  pass_threshold?: number | null
  suite_id?: string | null
  created_by: string
  judge?: { display?: string } | null
}

defineProps<{
  evals: EvalListItem[]
  evalsError: string | null
  evalsLoading: boolean
  selectedPipelineId: string
  evalGateActions: Record<string, string>
  canDeleteEval: boolean
  deletingEvalId: string | null
  deleting: boolean
}>()

const emit = defineEmits<{
  (event: 'edit', ev: EvalListItem): void
  (event: 'confirm-delete', id: string): void
  (event: 'delete', id: string): void
  (event: 'cancel-delete'): void
  (event: 'retry'): void
}>()

/** Re-run the view's evals read (ErrorAlert's retry affordance). */
function retry(): void {
  emit('retry')
}
</script>
