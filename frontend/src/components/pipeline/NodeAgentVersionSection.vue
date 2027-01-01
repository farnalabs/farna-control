<template>
  <div data-testid="pipeline-editor-node-agent-section">
    <dt class="text-muted-foreground text-xs uppercase tracking-wider">
      <label for="pipeline-node-agent">{{ $t('views.PipelineEditorView.node_agent_agent_label') }}</label>
    </dt>
    <dd class="mt-1 space-y-2">
      <AppSelect
        id="pipeline-node-agent"
        :model-value="agentSelectValue"
        class="w-full"
        size="small"
        :options="agentSelectOptions"
        option-label="label"
        option-value="value"
        :label="$t('views.PipelineEditorView.node_agent_agent_label')"
        :aria-label="$t('views.PipelineEditorView.node_agent_agent_label')"
        :pt="{ label: { 'aria-describedby': 'pipeline-node-agent-help' } }"
        :disabled="readOnly"
        data-testid="pipeline-editor-node-agent"
        @update:model-value="onAgentSelect"
      >
        <template #option="{ option }">
          <span :data-value="option.value">{{ option.label }}</span>
        </template>
      </AppSelect>
      <p id="pipeline-node-agent-help" class="text-[11px] text-muted-foreground">{{ $t('views.PipelineEditorView.node_agent_select_hint') }}</p>
      <p
        v-if="agentCatalogLoaded && agents.length === 0"
        class="text-[11px] text-muted-foreground"
        data-testid="pipeline-editor-node-agent-empty"
      >{{ $t('views.PipelineEditorView.node_agent_no_agents') }}</p>
    </dd>

    <dt class="mt-2 text-muted-foreground text-xs uppercase tracking-wider">
      <label for="pipeline-node-agent-version">{{ $t('views.PipelineEditorView.node_agent_version_label') }}</label>
    </dt>
    <dd class="mt-1 space-y-2">
      <AppSelect
        id="pipeline-node-agent-version"
        :model-value="versionSelectValue"
        class="w-full"
        size="small"
        :options="versionSelectOptions"
        option-label="label"
        option-value="value"
        option-disabled="disabled"
        :label="$t('views.PipelineEditorView.node_agent_version_label')"
        :aria-label="$t('views.PipelineEditorView.node_agent_version_label')"
        :pt="{ label: { 'aria-describedby': 'pipeline-node-agent-version-help' } }"
        :disabled="versionSelectDisabled"
        data-testid="pipeline-editor-node-agent-version"
        @update:model-value="onVersionSelect"
      >
        <template #option="{ option }">
          <span :data-value="option.value">{{ option.label }}</span>
        </template>
      </AppSelect>
      <p id="pipeline-node-agent-version-help" class="text-[11px] text-muted-foreground">{{ $t('views.PipelineEditorView.node_agent_version_hint') }}</p>

      <output
        v-if="versionsLoading"
        class="block text-[11px] text-muted-foreground"
        aria-live="polite"
        data-testid="pipeline-editor-node-agent-versions-loading"
      >{{ $t('views.PipelineEditorView.node_agent_versions_loading') }}</output>
      <p
        v-else-if="hasAgent && !versionsError && !versionsLoading && publishedVersions.length === 0"
        class="text-[11px] text-muted-foreground"
        data-testid="pipeline-editor-node-agent-versions-empty"
      >{{ $t('views.PipelineEditorView.node_agent_versions_empty') }}</p>

      <div
        v-if="pendingError || serverErrors.length > 0 || versionsError"
        role="alert"
        class="space-y-1 text-xs text-destructive"
        data-testid="pipeline-editor-node-agent-error"
      >
        <p v-if="pendingError" class="break-words">{{ $t('views.PipelineEditorView.node_agent_version_required') }}</p>
        <p v-for="message in serverErrors" :key="message" class="break-words">{{ message }}</p>
        <p v-if="versionsError" class="break-words">
          {{ $t('views.PipelineEditorView.node_agent_versions_failed', { error: versionsError }) }}
        </p>
        <p v-if="pendingError || serverErrors.length > 0" class="text-[11px]">
          {{ $t('views.PipelineEditorView.node_agent_error_guidance') }}
        </p>
        <Button
          v-if="versionsError"
          type="button"
          variant="secondary"
          size="sm"
          data-testid="pipeline-editor-node-agent-versions-retry"
          @click="$emit('retryVersions')"
        >{{ $t('views.PipelineEditorView.node_agent_versions_retry') }}</Button>
      </div>
    </dd>
  </div>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { useI18n } from 'vue-i18n'
import AppSelect from '../shared/AppSelect.vue'
import Button from '../ui/Button.vue'
import { shortId } from '../../utils/format'
import {
  selectNodeAgentValidationMessages,
  type AgentPickerOption,
  type AgentSelectionUpdate,
  type AgentVersionRecord,
  type GraphValidationIssue,
} from './nodeAgentVersion'

interface Props {
  nodeId: string
  agentId?: string | null
  agentVersionId?: string | null
  agents?: ReadonlyArray<AgentPickerOption>
  agentCatalogLoaded?: boolean
  versions?: ReadonlyArray<AgentVersionRecord>
  versionsLoading?: boolean
  versionsError?: string | null
  readOnly?: boolean
  pendingVersionRequired?: boolean
  validationIssues?: ReadonlyArray<GraphValidationIssue> | null
  saveError?: string | null
  runError?: string | null
}

const props = withDefaults(defineProps<Props>(), {
  agentId: null,
  agentVersionId: null,
  agents: () => [],
  agentCatalogLoaded: false,
  versions: () => [],
  versionsLoading: false,
  versionsError: null,
  readOnly: false,
  pendingVersionRequired: false,
  validationIssues: () => [],
  saveError: null,
  runError: null,
})

const emit = defineEmits<{
  (e: 'update:selection', value: AgentSelectionUpdate): void
  (e: 'retryVersions'): void
}>()

const { t } = useI18n()

function normalizeId(value: unknown): string | null {
  if (typeof value !== 'string') return null
  const trimmed = value.trim()
  return trimmed.length > 0 ? trimmed : null
}

const currentAgentId = computed(() => normalizeId(props.agentId))
const hasAgent = computed(() => currentAgentId.value !== null)
const currentVersionId = computed(() => normalizeId(props.agentVersionId))

const agentSelectValue = computed(() => currentAgentId.value ?? '')
const versionSelectValue = computed(() => currentVersionId.value ?? '')

const agentSelectOptions = computed(() => {
  const rows = props.agents.map((agent) => ({ value: agent.id, label: agent.name }))
  const bound = currentAgentId.value
  if (bound && !rows.some((row) => row.value === bound)) {
    rows.unshift({ value: bound, label: t('views.PipelineEditorView.node_agent_unavailable') })
  }
  return [{ value: '', label: t('views.PipelineEditorView.node_agent_none') }, ...rows]
})

const STATUS_LABEL_KEYS: Record<string, string> = {
  draft: 'views.PipelineEditorView.node_agent_version_status_draft',
  published: 'views.PipelineEditorView.node_agent_version_status_published',
  archived: 'views.PipelineEditorView.node_agent_version_status_archived',
}

function versionStatusLabel(status: unknown): string {
  if (typeof status !== 'string' || !status.trim()) return t('views.PipelineEditorView.node_agent_version_status_unknown')
  const key = STATUS_LABEL_KEYS[status.trim().toLowerCase()]
  return key ? t(key) : status
}

function versionOptionLabel(version: AgentVersionRecord): string {
  return t('views.PipelineEditorView.node_agent_version_option', {
    version: version.version_no,
    status: versionStatusLabel(version.status),
  })
}

const publishedVersions = computed(() =>
  props.versions.filter((version) => version.status === 'published'),
)
const publishedVersionIds = computed(() => new Set(publishedVersions.value.map((version) => version.id)))

const versionSelectOptions = computed(() => {
  const rows = publishedVersions.value.map((version) => ({
    value: version.id,
    label: versionOptionLabel(version),
    disabled: false,
  }))
  const bound = currentVersionId.value
  if (bound) {
    const boundVersion = props.versions.find((version) => version.id === bound)
    if (!boundVersion) {
      rows.unshift({
        value: bound,
        label: t('views.PipelineEditorView.node_agent_version_unavailable', { version: shortId(bound) }),
        disabled: true,
      })
    } else if (boundVersion.status !== 'published') {
      rows.unshift({
        value: bound,
        label: t('views.PipelineEditorView.node_agent_version_unavailable_bound', {
          version: boundVersion.version_no,
          status: versionStatusLabel(boundVersion.status),
        }),
        disabled: true,
      })
    }
  }
  const noneLabel = hasAgent.value
    ? t('views.PipelineEditorView.node_agent_version_none')
    : t('views.PipelineEditorView.node_agent_version_select_agent')
  return [{ value: '', label: noneLabel, disabled: false }, ...rows]
})

const versionSelectDisabled = computed(
  () => props.readOnly || !hasAgent.value || props.versionsLoading || Boolean(props.versionsError),
)

const pendingError = computed(
  () => props.pendingVersionRequired && hasAgent.value && currentVersionId.value === null,
)

const serverErrors = computed(() =>
  selectNodeAgentValidationMessages({
    nodeId: props.nodeId,
    issues: props.validationIssues,
    saveError: props.saveError,
    runError: props.runError,
  }),
)

function onAgentSelect(value: unknown): void {
  if (props.readOnly) return
  const next = normalizeId(value)
  if (next === currentAgentId.value) return
  emit('update:selection', {
    agentId: next,
    agentVersionId: null,
    pendingVersion: next !== null,
  })
}

function onVersionSelect(value: unknown): void {
  if (props.readOnly) return
  const next = normalizeId(value)
  if (next !== null && !publishedVersionIds.value.has(next)) return
  emit('update:selection', {
    agentId: currentAgentId.value,
    agentVersionId: next,
    pendingVersion: false,
  })
}
</script>
