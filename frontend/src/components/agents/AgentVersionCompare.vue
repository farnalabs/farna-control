<template>
  <section class="rounded-lg border border-border bg-card p-4" data-testid="agent-version-compare">
    <div class="flex flex-wrap items-start justify-between gap-2">
      <div>
        <h2 class="font-semibold">{{ t('components.agents.AgentVersionCompare.title') }}</h2>
        <p class="mt-1 text-xs text-muted-foreground">{{ t('components.agents.AgentVersionCompare.read_only_note') }}</p>
      </div>
      <Button
        v-if="onRetry"
        type="button"
        variant="secondary"
        size="sm"
        data-testid="agent-version-compare-refresh"
        @click="onRetry"
      >
        {{ t('components.agents.AgentVersionCompare.refresh') }}
      </Button>
    </div>

    <div v-if="loading" class="mt-4" data-testid="agent-version-compare-loading" aria-live="polite">
      <LoadingSpinner />
    </div>
    <ErrorAlert
      v-else-if="error"
      class="mt-4"
      :message="error"
      :retryable="false"
      data-testid="agent-version-compare-error"
    />
    <template v-else-if="hasBoth">
      <div class="mt-4 grid gap-4 md:grid-cols-2">
        <div class="rounded border border-border p-3" data-testid="agent-version-compare-base">
          <h3 class="text-sm font-semibold">{{ t('components.agents.AgentVersionCompare.base_heading', { label: baseLabel }) }}</h3>
          <p class="mt-1 break-all font-mono text-xs text-muted-foreground">{{ safePreview(base?.resolved_digest || '') }}</p>
          <ul class="mt-2 space-y-1 text-xs">
            <li v-for="item in baseItems" :key="item.key" class="flex flex-wrap gap-2">
              <span class="font-medium">{{ fieldLabel(item.field) }}</span>
              <span class="break-all font-mono">{{ safePreview(item.targetKey) }}</span>
              <span class="break-all text-muted-foreground">{{ safePreview(item.value) }}</span>
            </li>
          </ul>
        </div>
        <div class="rounded border border-border p-3" data-testid="agent-version-compare-target">
          <h3 class="text-sm font-semibold">{{ t('components.agents.AgentVersionCompare.target_heading', { label: compareLabel }) }}</h3>
          <p class="mt-1 break-all font-mono text-xs text-muted-foreground">{{ safePreview(compare?.resolved_digest || '') }}</p>
          <ul class="mt-2 space-y-1 text-xs">
            <li v-for="item in targetItems" :key="item.key" class="flex flex-wrap gap-2">
              <span class="font-medium">{{ fieldLabel(item.field) }}</span>
              <span class="break-all font-mono">{{ safePreview(item.targetKey) }}</span>
              <span class="break-all text-muted-foreground">{{ safePreview(item.value) }}</span>
            </li>
          </ul>
        </div>
      </div>

      <div class="mt-4 space-y-3">
        <div v-if="added.length > 0">
          <h3 class="text-sm font-semibold">{{ t('components.agents.AgentVersionCompare.added_heading', { count: added.length }) }}</h3>
          <ul class="mt-1 space-y-1 text-xs" data-testid="agent-version-compare-added">
            <li v-for="item in added" :key="item.key" class="flex flex-wrap items-center gap-2 rounded border border-border p-2">
              <span class="rounded bg-primary/10 px-1.5 py-0.5 font-medium">{{ t('components.agents.AgentVersionCompare.badge_added') }}</span>
              <span class="font-medium">{{ fieldLabel(item.field) }}</span>
              <span class="break-all font-mono">{{ safePreview(item.targetKey) }}</span>
              <span class="break-all text-muted-foreground">{{ safePreview(item.value) }}</span>
            </li>
          </ul>
        </div>
        <div v-if="removed.length > 0">
          <h3 class="text-sm font-semibold">{{ t('components.agents.AgentVersionCompare.removed_heading', { count: removed.length }) }}</h3>
          <ul class="mt-1 space-y-1 text-xs" data-testid="agent-version-compare-removed">
            <li v-for="item in removed" :key="item.key" class="flex flex-wrap items-center gap-2 rounded border border-border p-2">
              <span class="rounded bg-destructive/10 px-1.5 py-0.5 font-medium">{{ t('components.agents.AgentVersionCompare.badge_removed') }}</span>
              <span class="font-medium">{{ fieldLabel(item.field) }}</span>
              <span class="break-all font-mono">{{ safePreview(item.targetKey) }}</span>
              <span class="break-all text-muted-foreground">{{ safePreview(item.value) }}</span>
            </li>
          </ul>
        </div>
        <div v-if="changed.length > 0">
          <h3 class="text-sm font-semibold">{{ t('components.agents.AgentVersionCompare.changed_heading', { count: changed.length }) }}</h3>
          <ul class="mt-1 space-y-1 text-xs" data-testid="agent-version-compare-changed">
            <li v-for="item in changed" :key="item.key" class="flex flex-wrap items-center gap-2 rounded border border-border p-2">
              <span class="rounded bg-muted px-1.5 py-0.5 font-medium">{{ t('components.agents.AgentVersionCompare.badge_changed') }}</span>
              <span class="font-medium">{{ fieldLabel(item.field) }}</span>
              <span class="break-all font-mono">{{ safePreview(item.targetKey) }}</span>
              <span class="break-all text-muted-foreground">{{ safePreview(item.before ?? '') }} → {{ safePreview(item.after ?? '') }}</span>
            </li>
          </ul>
        </div>
        <p
          v-if="added.length === 0 && removed.length === 0 && changed.length === 0"
          class="text-sm text-muted-foreground"
          data-testid="agent-version-compare-no-changes"
        >
          {{ t('components.agents.AgentVersionCompare.no_changes') }}
        </p>
      </div>
    </template>
  </section>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { useI18n } from 'vue-i18n'
import Button from '../ui/Button.vue'
import ErrorAlert from '../shared/ErrorAlert.vue'
import LoadingSpinner from '../shared/LoadingSpinner.vue'
import { useAgentDisplay } from '../../composables/useAgentDisplay'
import {
  resolvedModelOf,
  type AgentPreviewView,
  type AgentResolvedModel,
} from '../../composables/useAgentInheritance'

interface CompareItem {
  key: string
  field: string
  targetKey: string
  value: string
}

interface ChangedItem extends CompareItem {
  before: string
  after: string
}

const props = withDefaults(defineProps<{
  base?: AgentPreviewView | null
  compare?: AgentPreviewView | null
  baseLabel?: string
  compareLabel?: string
  loading?: boolean
  error?: string | null
  onRetry?: (() => void) | null
}>(), {
  base: null,
  compare: null,
  baseLabel: '',
  compareLabel: '',
  loading: false,
  error: null,
  onRetry: null,
})

const { t, te } = useI18n()
const { safePreview } = useAgentDisplay()

const hasBoth = computed(() => Boolean(props.base && props.compare))

function collectItems(model: AgentResolvedModel): CompareItem[] {
  const items: CompareItem[] = []
  items.push({
    key: 'harness',
    field: 'harness',
    targetKey: '',
    value: String(model.harness ?? ''),
  })
  items.push({
    key: 'model_class',
    field: 'model_class',
    targetKey: '',
    value: String(model.model?.modelClass ?? ''),
  })
  for (const [category, value] of Object.entries(model.permissions ?? {})) {
    items.push({ key: `permission-${category}`, field: 'permission', targetKey: category, value: String(value) })
  }
  for (const capability of model.requiredEnvironmentCapabilities ?? []) {
    items.push({ key: `capability-${capability}`, field: 'capability', targetKey: String(capability), value: '' })
  }
  for (const entry of model.roleSnippets ?? []) {
    const targetKey = String(entry.targetKey ?? '')
    items.push({
      key: `snippet-role-${targetKey}`,
      field: 'snippet_role',
      targetKey,
      value: `${entry.snippetVersionId ?? ''} ${entry.bodySha256 ?? ''}`.trim(),
    })
  }
  for (const entry of model.guidanceSnippets ?? []) {
    const targetKey = String(entry.targetKey ?? '')
    items.push({
      key: `snippet-guidance-${targetKey}`,
      field: 'snippet_guidance',
      targetKey,
      value: `${entry.snippetVersionId ?? ''} ${entry.bodySha256 ?? ''}`.trim(),
    })
  }
  for (const entry of model.files ?? []) {
    const path = String(entry.path ?? '')
    items.push({
      key: `file-${path}`,
      field: 'file',
      targetKey: path,
      value: `${entry.sha256 ?? ''} ${entry.content ?? ''}`.trim(),
    })
  }
  for (const entry of model.mcpServers ?? []) {
    const id = String(entry.mcpServerId ?? '')
    items.push({
      key: `mcp-${id}`,
      field: 'mcp_server',
      targetKey: id,
      value: `${entry.toolsHash ?? ''} ${(entry.allowedTools ?? []).join(',')}`.trim(),
    })
  }
  for (const entry of model.secretRefs ?? []) {
    const envVar = String(entry.envVar ?? '')
    items.push({
      key: `secret-${envVar}`,
      field: 'secret_ref',
      targetKey: envVar,
      value: `${entry.vaultKey ?? entry.reference ?? ''} ${entry.purpose ?? ''}`.trim(),
    })
  }
  return items
}

const baseItems = computed(() => collectItems(resolvedModelOf(props.base)))
const targetItems = computed(() => collectItems(resolvedModelOf(props.compare)))

const baseMap = computed(() => new Map(baseItems.value.map((item) => [item.key, item])))
const targetMap = computed(() => new Map(targetItems.value.map((item) => [item.key, item])))

const added = computed(() =>
  targetItems.value.filter((item) => !baseMap.value.has(item.key)),
)
const removed = computed(() =>
  baseItems.value.filter((item) => !targetMap.value.has(item.key)),
)
const changed = computed<ChangedItem[]>(() =>
  targetItems.value
    .filter((item) => {
      const before = baseMap.value.get(item.key)
      return before != null && before.value !== item.value
    })
    .map((item) => ({
      ...item,
      before: baseMap.value.get(item.key)?.value ?? '',
      after: item.value,
    })),
)

function fieldLabel(field: string): string {
  const key = `components.agents.AgentVersionCompare.field_${field}`
  return te(key) ? t(key) : field
}
</script>
