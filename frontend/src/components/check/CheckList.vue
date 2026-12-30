<template>
  <section class="lg:col-span-2">
    <CardHeader heading-level="h2" :title="$t('views.CheckEditorView.existing_checks')" />
    <ErrorAlert v-if="checksError" :message="checksError" :on-retry="retry" compact class="mb-2" />

    <BaseCard v-if="!selectedPipelineId" padding="lg" class="text-center text-sm text-muted-foreground">
      {{ $t('views.CheckEditorView.prompt_select_pipeline') }}
    </BaseCard>

    <div v-else-if="checksLoading" class="space-y-2" data-testid="check-editor-loading-skeleton">
      <BaseCard v-for="n in 3" :key="`check-editor-skeleton-${n}`" padding="md">
        <SkeletonBlock height-class="h-5 w-1/3" />
        <SkeletonBlock class="mt-2" height-class="h-4 w-2/3" />
      </BaseCard>
    </div>

    <EmptyState
      v-else-if="checks.length === 0"
      :title="$t('views.CheckEditorView.no_checks_yet')"
    />

    <div v-else class="space-y-2">
      <BaseCard
        v-for="ev in checks"
        :key="ev.id"
        variant="bordered"
        padding="md"
        elevation="sm"
      >
        <div class="flex items-start justify-between gap-2">
          <div class="min-w-0 flex-1">
            <p class="truncate font-medium">{{ ev.name }}</p>
            <div class="mt-1 flex flex-wrap items-center gap-2">
              <span class="inline-block rounded bg-primary/10 px-2 py-0.5 text-xs font-medium text-primary-text">{{ ev.check_type === 'model_judge' ? $t('views.CheckEditorView.judging.mechanismTyped') : ev.check_type }}</span>
              <!-- ADR 066 §0: the judge display is composed by the backend
                   naming module and rendered verbatim — never composed here. -->
              <span
                v-if="ev.judge?.display"
                class="inline-block rounded bg-muted px-2 py-0.5 text-xs text-muted-foreground"
                data-testid="check-editor-judge-display"
              >{{ ev.judge.display }}</span>
              <span
                v-if="checkGateActions[ev.id]"
                class="inline-block rounded px-2 py-0.5 text-xs font-medium"
                :class="policyGateBadge(checkGateActions[ev.id]).className"
                data-testid="policy-gate-badge"
              >
                {{ $t(policyGateBadge(checkGateActions[ev.id]).labelKey) }}
              </span>
              <span v-if="ev.pass_threshold != null" class="text-xs text-muted-foreground">
                {{ $t('views.CheckEditorView.threshold', { value: ev.pass_threshold.toFixed(2) }) }}
              </span>
              <span v-if="ev.node_id" class="text-xs text-muted-foreground font-mono">
                {{ $t('views.CheckEditorView.node_prefix', { id: shortId(ev.node_id) }) }}
              </span>
            </div>
          </div>
          <div class="flex shrink-0 items-center gap-1">
            <Button
              type="button"
              data-testid="check-editor-edit"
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
              v-if="canDeleteCheck && deletingCheckId !== ev.id"
              data-testid="check-editor-delete"
              variant="danger-text"
              size="xs"
              :aria-label="$t('common.delete')"
              :title="$t('common.delete')"
              @click="emit('confirm-delete', ev.id)"
            >
              <template #icon><Trash2 class="h-4 w-4" aria-hidden="true" /></template>
            </Button>
            <div v-else-if="canDeleteCheck" class="flex items-center gap-1">
              <Button
                type="button"
                variant="danger"
                size="sm"
                :disabled="deleting"
                data-testid="check-editor-confirm-delete"
                @click="emit('delete', ev.id)"
              >
                {{ deleting ? $t('common.deleting') : $t('common.confirm') }}
              </Button>
              <Button
                type="button"
                variant="plain"
                size="xs"
                data-testid="check-editor-cancel-delete"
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

/** The display shape of an check row (structurally the view's `CheckDefinition`). */
interface CheckListItem {
  id: string
  pipeline_id: string
  node_id: string | null
  name: string
  check_type: string
  config_json: Record<string, unknown>
  pass_threshold?: number | null
  suite_id?: string | null
  created_by: string
  judge?: { display?: string } | null
}

defineProps<{
  checks: CheckListItem[]
  checksError: string | null
  checksLoading: boolean
  selectedPipelineId: string
  checkGateActions: Record<string, string>
  canDeleteCheck: boolean
  deletingCheckId: string | null
  deleting: boolean
}>()

const emit = defineEmits<{
  (event: 'edit', ev: CheckListItem): void
  (event: 'confirm-delete', id: string): void
  (event: 'delete', id: string): void
  (event: 'cancel-delete'): void
  (event: 'retry'): void
}>()

/**
 * Presentation for each policy-gate action (enforcement order warn < escalate < block).
 * `escalate` reuses the primary/info tokens already used by ActionBadge for the
 * same action, so the two surfaces read alike. An action outside the vocabulary
 * takes the warn presentation (the least severe), never a block one.
 */
const POLICY_GATE_BADGE: Record<string, { className: string; labelKey: string }> = {
  warn: {
    className: 'bg-warning/10 text-warning-text',
    labelKey: 'views.CheckEditorView.policyGate.badgeWarn',
  },
  escalate: {
    className: 'bg-primary/10 text-primary-text',
    labelKey: 'views.CheckEditorView.policyGate.badgeEscalate',
  },
  block: {
    className: 'bg-destructive/10 text-destructive-text',
    labelKey: 'views.CheckEditorView.policyGate.badgeBlock',
  },
}

function policyGateBadge(action: string): { className: string; labelKey: string } {
  return POLICY_GATE_BADGE[action] ?? POLICY_GATE_BADGE.warn
}

/** Re-run the view's checks read (ErrorAlert's retry affordance). */
function retry(): void {
  emit('retry')
}
</script>
