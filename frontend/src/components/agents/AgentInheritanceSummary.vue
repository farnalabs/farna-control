<template>
  <section class="rounded-lg border border-border bg-card p-4" data-testid="agent-inheritance-summary">
    <div class="flex flex-wrap items-start justify-between gap-2">
      <div>
        <h2 class="font-semibold">{{ t('components.agents.AgentInheritanceSummary.title') }}</h2>
        <p v-if="parentLabel" class="mt-1 text-sm text-muted-foreground" data-testid="agent-inheritance-based-on">
          {{ t('components.agents.AgentInheritanceSummary.based_on', { parent: parentLabel }) }}
        </p>
        <p v-else class="mt-1 text-sm text-muted-foreground" data-testid="agent-inheritance-no-parent">
          {{ t('components.agents.AgentInheritanceSummary.no_parent') }}
        </p>
      </div>
      <Button
        v-if="showParentCheck"
        type="button"
        variant="secondary"
        size="sm"
        :loading="checkingParent"
        data-testid="agent-inheritance-check-parent"
        @click="emit('check-parent')"
      >
        {{ t('components.agents.AgentInheritanceSummary.check_parent') }}
      </Button>
    </div>

    <p class="mt-2 text-xs text-muted-foreground" data-testid="agent-inheritance-pinned-note">
      {{ t('components.agents.AgentInheritanceSummary.pinned_note') }}
    </p>
    <p
      class="mt-1 text-xs"
      :class="checkError ? 'text-destructive' : 'text-muted-foreground'"
      :aria-live="checkError ? 'assertive' : 'polite'"
      :role="checkError ? 'alert' : undefined"
      data-testid="agent-inheritance-check-message"
    >
      {{ checkMessage }}
    </p>

    <Notice
      v-if="parentNewerVersion"
      variant="warning"
      live="polite"
      class="mt-3"
      data-testid="agent-inheritance-parent-newer"
      :title="t('components.agents.AgentInheritanceSummary.parent_newer_title', { version: parentNewerVersion.version_no })"
    >
      <p>{{ t('components.agents.AgentInheritanceSummary.parent_newer_body', { version: parentNewerVersion.version_no }) }}</p>
      <template #actions>
        <Button
          type="button"
          size="sm"
          :loading="rebasing"
          :disabled="!canRebase"
          data-testid="agent-inheritance-rebase"
          @click="emit('rebase')"
        >
          {{ resolvedRebaseLabel }}
        </Button>
        <span v-if="!canRebase" class="text-xs text-muted-foreground">
          {{ t('components.agents.AgentInheritanceSummary.rebase_requires_update') }}
        </span>
      </template>
    </Notice>

    <div class="mt-4 grid gap-4 md:grid-cols-2">
      <div>
        <h3 class="text-sm font-semibold">
          {{ t('components.agents.AgentInheritanceSummary.inherited_heading', { parent: parentLabel || t('components.agents.AgentInheritanceSummary.parent_fallback') }) }}
        </h3>
        <ul v-if="summary.inherited.length > 0" class="mt-2 space-y-1.5" data-testid="agent-inheritance-inherited-list">
          <li
            v-for="item in summary.inherited"
            :key="item.key"
            class="flex flex-wrap items-center gap-2 rounded border border-dashed border-border px-2 py-1.5 text-xs"
          >
            <span class="inline-flex items-center gap-1 rounded bg-muted px-1.5 py-0.5 font-medium">
              <svg class="h-3 w-3" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true" focusable="false">
                <path d="M12 3v12" /><path d="m7 10 5 5 5-5" /><path d="M5 21h14" />
              </svg>
              {{ t('components.agents.AgentInheritanceSummary.origin_inherited') }}
            </span>
            <span class="font-medium">{{ fieldLabel(item.field) }}</span>
            <span class="break-all font-mono">{{ safePreview(item.targetKey) }}</span>
            <span v-if="item.value" class="rounded bg-muted px-1.5 py-0.5">{{ item.value }}</span>
          </li>
        </ul>
        <p v-else class="mt-2 text-xs text-muted-foreground" data-testid="agent-inheritance-inherited-empty">
          {{ t('components.agents.AgentInheritanceSummary.inherited_empty') }}
        </p>
      </div>

      <div>
        <h3 class="text-sm font-semibold">{{ t('components.agents.AgentInheritanceSummary.changed_heading') }}</h3>
        <ul v-if="summary.changed.length > 0" class="mt-2 space-y-1.5" data-testid="agent-inheritance-changed-list">
          <li
            v-for="item in summary.changed"
            :key="item.key"
            class="flex flex-wrap items-center gap-2 rounded border border-solid border-border bg-muted/30 px-2 py-1.5 text-xs"
          >
            <span class="inline-flex items-center gap-1 rounded bg-primary/10 px-1.5 py-0.5 font-medium">
              <svg class="h-3 w-3" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true" focusable="false">
                <path d="M12 20h9" /><path d="M16.5 3.5a2.1 2.1 0 0 1 3 3L7 19l-4 1 1-4Z" />
              </svg>
              {{ t(`components.agents.AgentInheritanceSummary.${originLabelKey(item.origin)}`) }}
            </span>
            <span class="font-medium">{{ fieldLabel(item.field) }}</span>
            <span class="break-all font-mono">{{ safePreview(item.targetKey) }}</span>
            <span v-if="item.value" class="rounded bg-muted px-1.5 py-0.5">{{ item.value }}</span>
            <span v-if="item.detail" class="text-muted-foreground">{{ safePreview(item.detail) }}</span>
          </li>
        </ul>
        <p v-else class="mt-2 text-xs text-muted-foreground" data-testid="agent-inheritance-changed-empty">
          {{ t('components.agents.AgentInheritanceSummary.changed_empty') }}
        </p>
      </div>
    </div>

    <div v-if="summary.removed.length > 0" class="mt-4">
      <h3 class="text-sm font-semibold">{{ t('components.agents.AgentInheritanceSummary.removed_heading') }}</h3>
      <ul class="mt-2 space-y-1.5" data-testid="agent-inheritance-removed-list">
        <li
          v-for="item in summary.removed"
          :key="item.key"
          class="flex flex-wrap items-center gap-2 rounded border border-dotted border-border px-2 py-1.5 text-xs"
        >
          <span class="inline-flex items-center gap-1 rounded bg-destructive/10 px-1.5 py-0.5 font-medium">
            <svg class="h-3 w-3" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true" focusable="false">
              <path d="M5 12h14" />
            </svg>
            {{ t('components.agents.AgentInheritanceSummary.origin_removed') }}
          </span>
          <span class="font-medium">{{ fieldLabel(item.field) }}</span>
          <span class="break-all font-mono">{{ safePreview(item.targetKey) }}</span>
        </li>
      </ul>
    </div>
  </section>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { useI18n } from 'vue-i18n'
import Notice from '../shared/Notice.vue'
import Button from '../ui/Button.vue'
import { summariseInheritance, originLabelKey, type AgentPreviewView } from '../../composables/useAgentInheritance'
import { useAgentDisplay } from '../../composables/useAgentDisplay'

export interface NewerParentVersion {
  id: string
  version_no: number
  agentName?: string
}

const props = withDefaults(defineProps<{
  preview?: AgentPreviewView | null
  parentLabel?: string
  parentNewerVersion?: NewerParentVersion | null
  canRebase?: boolean
  rebasing?: boolean
  showParentCheck?: boolean
  checkingParent?: boolean
  checkMessage?: string
  checkError?: boolean
  rebaseLabel?: string
}>(), {
  preview: null,
  parentLabel: '',
  parentNewerVersion: null,
  canRebase: true,
  rebasing: false,
  showParentCheck: false,
  checkingParent: false,
  checkMessage: '',
  checkError: false,
  rebaseLabel: '',
})

const emit = defineEmits<{
  (e: 'rebase'): void
  (e: 'check-parent'): void
}>()

const { t, te } = useI18n()
const { safePreview } = useAgentDisplay()

const summary = computed(() => summariseInheritance(props.preview))

function fieldLabel(field: string): string {
  const key = `components.agents.AgentInheritanceSummary.field_${field}`
  return te(key) ? t(key) : field
}

const resolvedRebaseLabel = computed(() => {
  if (props.rebaseLabel) return props.rebaseLabel
  if (!props.parentNewerVersion) return t('components.agents.AgentInheritanceSummary.rebase_action')
  return t('components.agents.AgentInheritanceSummary.rebase_action_version', { version: props.parentNewerVersion.version_no })
})
</script>
