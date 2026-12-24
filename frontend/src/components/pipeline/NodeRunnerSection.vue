<template>
  <div data-testid="pipeline-editor-node-runner-section">
    <dt class="text-muted-foreground text-xs uppercase tracking-wider">
      <label for="pipeline-node-runner">{{ labelText }}</label>
    </dt>
    <dd class="mt-1 space-y-2">
      <AppSelect
        id="pipeline-node-runner"
        :model-value="selectorValue"
        class="w-full"
        size="small"
        :options="selectorOptions"
        option-label="label"
        option-value="value"
        :label="labelText"
        :aria-label="labelText"
        :pt="{ label: { 'aria-describedby': 'pipeline-node-runner-help' } }"
        :disabled="readOnly"
        :title="hintText"
        data-testid="pipeline-editor-node-runner"
        @update:model-value="onSelect"
      >
        <template #option="{ option }">
          <span :data-value="option.value">{{ option.label }}</span>
        </template>
      </AppSelect>
      <span id="pipeline-node-runner-help" class="sr-only">{{ hintText }}</span>
      <p class="text-[11px] text-muted-foreground">{{ hintText }}</p>
      <p class="text-xs" aria-live="polite">
        <span class="text-muted-foreground">{{ $t('views.PipelineEditorView.node_runner_effective_label') }}:</span>
        <span class="ml-1 font-medium" data-testid="pipeline-editor-node-runner-effective">{{ effectiveLabel }}</span>
        <span class="mx-1 text-muted-foreground" aria-hidden="true">·</span>
        <span class="text-muted-foreground">{{ $t('views.PipelineEditorView.node_runner_source_label') }}:</span>
        <span class="ml-1 font-medium" data-testid="pipeline-editor-node-runner-source">{{ sourceLabel }}</span>
        <span
          v-if="showAgentSummary"
          class="mt-0.5 block font-medium"
          data-testid="pipeline-editor-node-agent-summary"
        >{{ agentSummaryText }}</span>
      </p>
      <div
        v-if="serverError || profilesError"
        role="alert"
        class="space-y-1 text-xs text-destructive"
        data-testid="pipeline-editor-node-runner-error"
      >
        <p v-if="serverError" class="break-words">{{ $t('views.PipelineEditorView.node_runner_validation_error', { error: serverError }) }}</p>
        <p v-if="profilesError" class="break-words">{{ $t('views.PipelineEditorView.environment_profile_load_failed', { error: profilesError }) }}</p>
        <p v-if="serverError" class="text-[11px]">{{ $t('views.PipelineEditorView.node_runner_error_guidance') }}</p>
        <Button
          v-if="profilesError"
          type="button"
          variant="secondary"
          size="sm"
          data-testid="pipeline-editor-node-runner-profiles-retry"
          @click="$emit('retryProfiles')"
        >{{ $t('views.PipelineEditorView.node_runner_retry_profiles') }}</Button>
      </div>
    </dd>
  </div>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { useI18n } from 'vue-i18n'
import AppSelect from '../shared/AppSelect.vue'
import Button from '../ui/Button.vue'
import { runnerProfileLabel } from '../../lib/runnerTiers'
import {
  normalizeRunnerProfileId,
  parseRunnerPinEntry,
  resolveCompositeRunnerScope,
  resolveSandboxNodeRunner,
  selectNodeRunnerServerError,
  type CompositeRunnerScope,
  type RunnerResolution,
  type RunnerSource,
  type RunnerValidationIssue,
} from './nodeRunner'

interface RunnerProfileOption {
  id: string
  name: string
  provider_type?: string | null
}

interface Props {
  nodeId: string
  nodeType: string
  environmentProfileId?: string | null
  pipelineDefaultProfileId?: string | null
  profiles?: ReadonlyArray<RunnerProfileOption>
  readOnly?: boolean
  saveError?: string | null
  runError?: string | null
  validationIssues?: ReadonlyArray<RunnerValidationIssue> | null
  snapshotPins?: Record<string, unknown> | null
  enclosingCompositeScopes?: ReadonlyArray<CompositeRunnerScope>
  profilesError?: string | null
  showAgentSummary?: boolean
  agentLabel?: string | null
}

const props = withDefaults(defineProps<Props>(), {
  environmentProfileId: null,
  pipelineDefaultProfileId: null,
  profiles: () => [],
  readOnly: false,
  saveError: null,
  runError: null,
  validationIssues: () => [],
  snapshotPins: null,
  enclosingCompositeScopes: () => [],
  profilesError: null,
  showAgentSummary: false,
  agentLabel: null,
})

const emit = defineEmits<{
  (e: 'update:environmentProfileId', value: string | null): void
  (e: 'retryProfiles'): void
}>()

const { t } = useI18n()

const isComposite = computed(() => props.nodeType === 'composite')
const labelText = computed(() =>
  isComposite.value
    ? t('views.PipelineEditorView.node_runner_scope_label')
    : t('views.PipelineEditorView.node_runner_label'),
)
const hintText = computed(() =>
  isComposite.value
    ? t('views.PipelineEditorView.node_runner_scope_hint')
    : t('views.PipelineEditorView.node_runner_hint'),
)

const pinnedResolution = computed(() => parseRunnerPinEntry(props.snapshotPins, props.nodeId))

const resolution = computed<RunnerResolution>(() => {
  if (isComposite.value) {
    return resolveCompositeRunnerScope({
      environmentProfileId: props.environmentProfileId,
      enclosingComposites: props.enclosingCompositeScopes,
      pipelineDefaultProfileId: props.pipelineDefaultProfileId,
    })
  }
  if (pinnedResolution.value) return pinnedResolution.value
  return resolveSandboxNodeRunner({
    environmentProfileId: props.environmentProfileId,
    enclosingComposites: props.enclosingCompositeScopes,
    pipelineDefaultProfileId: props.pipelineDefaultProfileId,
  })
})

const inheritedResolution = computed<RunnerResolution>(() => {
  if (isComposite.value) {
    return resolveCompositeRunnerScope({
      environmentProfileId: null,
      enclosingComposites: props.enclosingCompositeScopes,
      pipelineDefaultProfileId: props.pipelineDefaultProfileId,
    })
  }
  const pinned = pinnedResolution.value
  if (pinned && normalizeRunnerProfileId(props.environmentProfileId) === null) return pinned
  return resolveSandboxNodeRunner({
    environmentProfileId: null,
    enclosingComposites: props.enclosingCompositeScopes,
    pipelineDefaultProfileId: props.pipelineDefaultProfileId,
  })
})

const profilesById = computed(() => new Map(props.profiles.map((profile) => [profile.id, profile])))

const effectiveProfileName = computed(() => {
  const profileId = resolution.value.profileId
  if (!profileId) return null
  return profilesById.value.get(profileId)?.name ?? null
})

function labelForProfile(profileId: string): string {
  const profile = profilesById.value.get(profileId)
  if (!profile) return profileId
  return runnerProfileLabel(profile.name, profile.provider_type, (key) => t(key))
}

const effectiveLabel = computed(() =>
  resolution.value.profileId
    ? labelForProfile(resolution.value.profileId)
    : t('views.PipelineEditorView.node_runner_no_profile'),
)

const SOURCE_LABEL_KEYS: Record<RunnerSource, string> = {
  node: 'views.PipelineEditorView.node_runner_source_node',
  composite: 'views.PipelineEditorView.node_runner_source_composite',
  pipeline_default: 'views.PipelineEditorView.node_runner_source_pipeline_default',
  legacy_default: 'views.PipelineEditorView.node_runner_source_legacy_default',
}

const sourceLabel = computed(() => t(SOURCE_LABEL_KEYS[resolution.value.source]))

const agentSummaryText = computed(() =>
  props.agentLabel
    ? t('views.PipelineEditorView.node_runner_summary', {
      agent: props.agentLabel,
      runner: effectiveLabel.value,
      source: sourceLabel.value,
    })
    : t('views.PipelineEditorView.node_runner_summary_legacy', {
      runner: effectiveLabel.value,
      source: sourceLabel.value,
    }),
)

const selectorValue = computed(() => props.environmentProfileId ?? '')

const inheritOptionLabel = computed(() =>
  inheritedResolution.value.source === 'composite'
    ? t('views.PipelineEditorView.node_runner_inherit_composite_scope')
    : t('views.PipelineEditorView.node_runner_inherit_pipeline_default'),
)

const selectorOptions = computed(() => {
  const rows = props.profiles.map((profile) => ({
    value: profile.id,
    label: labelForProfile(profile.id),
  }))
  const bound = selectorValue.value
  if (bound && !rows.some((row) => row.value === bound)) {
    rows.unshift({
      value: bound,
      label: t('views.PipelineEditorView.environment_profile_unavailable'),
    })
  }
  return [
    { value: '', label: inheritOptionLabel.value },
    ...rows,
  ]
})

const serverError = computed(() =>
  selectNodeRunnerServerError({
    nodeId: props.nodeId,
    effectiveSource: resolution.value.source,
    effectiveProfileId: resolution.value.profileId,
    effectiveProfileName: effectiveProfileName.value,
    saveError: props.saveError,
    runError: props.runError,
    validationIssues: props.validationIssues,
  }),
)

function onSelect(value: unknown): void {
  if (props.readOnly) return
  const raw = typeof value === 'string' ? value : ''
  emit('update:environmentProfileId', raw === '' ? null : raw)
}
</script>
