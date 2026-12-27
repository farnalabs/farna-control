<template>
  <BaseCard as="section" padding="md" data-testid="agent-resolved-preview">
    <div class="flex flex-wrap items-start justify-between gap-2">
      <div>
        <h2 class="font-semibold">{{ t('components.agents.AgentResolvedPreview.title') }}</h2>
        <p class="mt-1 text-xs text-muted-foreground">{{ t('components.agents.AgentResolvedPreview.read_only_note') }}</p>
      </div>
      <Button
        v-if="onRetry"
        type="button"
        variant="secondary"
        size="sm"
        data-testid="agent-resolved-preview-refresh"
        @click="onRetry"
      >
        {{ t('components.agents.AgentResolvedPreview.refresh') }}
      </Button>
    </div>

    <div v-if="loading" class="mt-4" data-testid="agent-resolved-preview-loading" aria-live="polite">
      <LoadingSpinner />
    </div>
    <ErrorAlert
      v-else-if="error"
      class="mt-4"
      :message="error"
      :retryable="false"
      data-testid="agent-resolved-preview-error"
    />
    <template v-else-if="hasPreview">
      <dl class="mt-4 grid gap-2 text-xs sm:grid-cols-2" data-testid="agent-resolved-preview-digests">
        <div>
          <dt class="text-muted-foreground">{{ t('components.agents.AgentResolvedPreview.resolved_digest') }}</dt>
          <dd class="break-all font-mono" data-testid="agent-resolved-preview-resolved-digest">
            {{ safePreview(preview?.resolved_digest || t('common.not_available')) }}
          </dd>
        </div>
        <div>
          <dt class="text-muted-foreground">{{ t('components.agents.AgentResolvedPreview.bundle_digest') }}</dt>
          <dd class="break-all font-mono" data-testid="agent-resolved-preview-bundle-digest">
            {{ safePreview(preview?.bundle_digest || t('common.not_available')) }}
          </dd>
        </div>
        <div>
          <dt class="text-muted-foreground">{{ t('components.agents.AgentResolvedPreview.harness') }}</dt>
          <dd>{{ safePreview(model.harness || t('common.not_available')) }}</dd>
        </div>
        <div>
          <dt class="text-muted-foreground">{{ t('components.agents.AgentResolvedPreview.model') }}</dt>
          <dd>
            {{ safePreview(model.model?.modelClass || t('common.not_available')) }}
            <span v-if="model.model?.modelId" class="ms-1 font-mono">({{ safePreview(model.model.modelId) }})</span>
          </dd>
        </div>
      </dl>

      <div class="mt-4">
        <h3 class="text-sm font-semibold">{{ t('components.agents.AgentResolvedPreview.permissions') }}</h3>
        <ul v-if="permissionRows.length > 0" class="mt-2 flex flex-wrap gap-1.5" data-testid="agent-resolved-preview-permissions">
          <li
            v-for="row in permissionRows"
            :key="row.category"
            class="inline-flex items-center gap-1.5 rounded border border-border px-2 py-1 text-xs"
          >
            <span class="font-medium">{{ row.category }}</span>
            <span class="rounded bg-muted px-1.5 py-0.5">{{ row.value }}</span>
            <span v-if="row.origin" class="text-muted-foreground">{{ originLabel(row.origin) }}</span>
          </li>
        </ul>
        <p v-else class="mt-1 text-xs text-muted-foreground">{{ t('components.agents.AgentResolvedPreview.none') }}</p>
      </div>

      <div class="mt-4">
        <h3 class="text-sm font-semibold">{{ t('components.agents.AgentResolvedPreview.capabilities') }}</h3>
        <ul v-if="capabilityRows.length > 0" class="mt-2 flex flex-wrap gap-1.5" data-testid="agent-resolved-preview-capabilities">
          <li
            v-for="row in capabilityRows"
            :key="row.capability"
            class="inline-flex items-center gap-1.5 rounded border border-border px-2 py-1 font-mono text-xs"
          >
            <span>{{ row.capability }}</span>
            <span v-if="row.origin" class="font-sans text-muted-foreground">{{ originLabel(row.origin) }}</span>
          </li>
        </ul>
        <p v-else class="mt-1 text-xs text-muted-foreground">{{ t('components.agents.AgentResolvedPreview.none') }}</p>
      </div>

      <div class="mt-4">
        <h3 class="text-sm font-semibold">{{ t('components.agents.AgentResolvedPreview.role_snippets') }}</h3>
        <ol v-if="roleSnippets.length > 0" class="mt-2 space-y-2" data-testid="agent-resolved-preview-role-list">
          <li
            v-for="(entry, index) in roleSnippets"
            :key="`role-${entry.targetKey ?? index}`"
            class="rounded border border-border p-2 text-xs"
          >
            <div class="flex flex-wrap items-center gap-2">
              <span class="font-medium">{{ index + 1 }}. {{ safePreview(entry.name || entry.slug || entry.targetKey || '') }}</span>
              <span class="font-mono text-muted-foreground">{{ safePreview(entry.targetKey || '') }}</span>
              <span v-if="entry.origin" class="rounded bg-muted px-1.5 py-0.5">{{ originLabel(entry.origin) }}</span>
            </div>
            <pre class="mt-2 max-h-40 overflow-auto whitespace-pre-wrap rounded bg-muted p-2 font-mono">{{ safePreview(entry.body) }}</pre>
          </li>
        </ol>
        <p v-else class="mt-1 text-xs text-muted-foreground">{{ t('components.agents.AgentResolvedPreview.none') }}</p>
      </div>

      <div class="mt-4">
        <h3 class="text-sm font-semibold">{{ t('components.agents.AgentResolvedPreview.guidance_snippets') }}</h3>
        <ul v-if="guidanceSnippets.length > 0" class="mt-2 space-y-2" data-testid="agent-resolved-preview-guidance-list">
          <li
            v-for="(entry, index) in guidanceSnippets"
            :key="`guidance-${entry.targetKey ?? index}`"
            class="rounded border border-border p-2 text-xs"
          >
            <div class="flex flex-wrap items-center gap-2">
              <span class="font-medium">{{ safePreview(entry.name || entry.slug || entry.targetKey || '') }}</span>
              <span class="font-mono text-muted-foreground">{{ safePreview(entry.targetKey || '') }}</span>
              <span v-if="entry.origin" class="rounded bg-muted px-1.5 py-0.5">{{ originLabel(entry.origin) }}</span>
            </div>
            <pre class="mt-2 max-h-40 overflow-auto whitespace-pre-wrap rounded bg-muted p-2 font-mono">{{ safePreview(entry.body) }}</pre>
          </li>
        </ul>
        <p v-else class="mt-1 text-xs text-muted-foreground">{{ t('components.agents.AgentResolvedPreview.none') }}</p>
      </div>

      <div class="mt-4">
        <h3 class="text-sm font-semibold">{{ t('components.agents.AgentResolvedPreview.files') }}</h3>
        <ul v-if="files.length > 0" class="mt-2 space-y-2" data-testid="agent-resolved-preview-files-list">
          <li v-for="entry in files" :key="entry.path" class="rounded border border-border p-2 text-xs">
            <div class="flex flex-wrap items-center gap-2">
              <span class="break-all font-mono">{{ safePreview(entry.path) }}</span>
              <span v-if="entry.origin" class="rounded bg-muted px-1.5 py-0.5">{{ originLabel(entry.origin) }}</span>
              <span v-if="entry.sha256" class="font-mono text-muted-foreground">{{ safePreview(String(entry.sha256).slice(0, 12)) }}</span>
            </div>
            <pre class="mt-2 max-h-32 overflow-auto whitespace-pre-wrap rounded bg-muted p-2 font-mono">{{ safePreview(entry.content) }}</pre>
          </li>
        </ul>
        <p v-else class="mt-1 text-xs text-muted-foreground">{{ t('components.agents.AgentResolvedPreview.none') }}</p>
      </div>

      <div class="mt-4">
        <h3 class="text-sm font-semibold">{{ t('components.agents.AgentResolvedPreview.mcp_servers') }}</h3>
        <ul v-if="mcpServers.length > 0" class="mt-2 space-y-2" data-testid="agent-resolved-preview-mcp-list">
          <li v-for="entry in mcpServers" :key="entry.mcpServerId" class="rounded border border-border p-2 text-xs">
            <div class="flex flex-wrap items-center gap-2">
              <span class="break-all font-mono">{{ safePreview(entry.mcpServerId) }}</span>
              <span v-if="entry.transport" class="rounded bg-muted px-1.5 py-0.5">{{ entry.transport }}</span>
              <span v-if="entry.origin" class="rounded bg-muted px-1.5 py-0.5">{{ originLabel(entry.origin) }}</span>
            </div>
            <p v-if="entry.toolsHash" class="mt-1 break-all font-mono text-muted-foreground">
              {{ t('components.agents.AgentResolvedPreview.tools_hash', { hash: safePreview(entry.toolsHash) }) }}
            </p>
            <p v-if="entry.allowedTools && entry.allowedTools.length > 0" class="mt-1 text-muted-foreground">
              {{ t('components.agents.AgentResolvedPreview.allowed_tools', { tools: safePreview(entry.allowedTools.join(', ')) }) }}
            </p>
          </li>
        </ul>
        <p v-else class="mt-1 text-xs text-muted-foreground">{{ t('components.agents.AgentResolvedPreview.none') }}</p>
      </div>

      <div class="mt-4">
        <h3 class="text-sm font-semibold">{{ t('components.agents.AgentResolvedPreview.secret_refs') }}</h3>
        <ul v-if="secretRefs.length > 0" class="mt-2 space-y-1.5" data-testid="agent-resolved-preview-secrets-list">
          <li v-for="entry in secretRefs" :key="entry.envVar" class="rounded border border-border p-2 text-xs">
            <div class="flex flex-wrap items-center gap-2">
              <span class="font-mono font-medium">{{ safePreview(entry.envVar) }}</span>
              <span class="break-all font-mono text-muted-foreground">{{ safePreview(entry.vaultKey || entry.reference || '') }}</span>
              <span v-if="entry.origin" class="rounded bg-muted px-1.5 py-0.5">{{ originLabel(entry.origin) }}</span>
              <span v-if="entry.purpose" class="text-muted-foreground">{{ safePreview(entry.purpose) }}</span>
            </div>
          </li>
        </ul>
        <p v-else class="mt-1 text-xs text-muted-foreground">{{ t('components.agents.AgentResolvedPreview.none') }}</p>
      </div>
    </template>
  </BaseCard>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { useI18n } from 'vue-i18n'
import BaseCard from '../ui/BaseCard.vue'
import Button from '../ui/Button.vue'
import ErrorAlert from '../shared/ErrorAlert.vue'
import LoadingSpinner from '../shared/LoadingSpinner.vue'
import { useAgentDisplay } from '../../composables/useAgentDisplay'
import {
  originLabelKey,
  provenanceOf,
  resolvedModelOf,
  type AgentPreviewView,
} from '../../composables/useAgentInheritance'

const props = withDefaults(defineProps<{
  preview?: AgentPreviewView | null
  loading?: boolean
  error?: string | null
  onRetry?: (() => void) | null
}>(), {
  preview: null,
  loading: false,
  error: null,
  onRetry: null,
})

const { t } = useI18n()
const { safePreview } = useAgentDisplay()

const model = computed(() => resolvedModelOf(props.preview))
const provenance = computed(() => provenanceOf(props.preview))
const hasPreview = computed(() => Boolean(props.preview && (props.preview.resolved_json || props.preview.provenance)))

const roleSnippets = computed(() => model.value.roleSnippets ?? [])
const guidanceSnippets = computed(() => model.value.guidanceSnippets ?? [])
const files = computed(() => model.value.files ?? [])
const mcpServers = computed(() => model.value.mcpServers ?? [])
const secretRefs = computed(() => model.value.secretRefs ?? [])

const permissionRows = computed(() => {
  const origins = new Map<string, string>()
  for (const entry of provenance.value.permission ?? []) {
    if (entry.targetKey) origins.set(entry.targetKey, String(entry.origin ?? ''))
  }
  return Object.entries(model.value.permissions ?? {}).map(([category, value]) => ({
    category,
    value: String(value),
    origin: origins.get(category) ?? '',
  }))
})

const capabilityRows = computed(() => {
  const origins = new Map<string, string>()
  for (const entry of provenance.value.capability ?? []) {
    if (entry.targetKey) origins.set(entry.targetKey, String(entry.origin ?? ''))
  }
  return [...(model.value.requiredEnvironmentCapabilities ?? [])].map((capability) => ({
    capability: String(capability),
    origin: origins.get(String(capability)) ?? '',
  }))
})

function originLabel(origin: string): string {
  return t(`components.agents.AgentResolvedPreview.${originLabelKey(origin)}`)
}
</script>
