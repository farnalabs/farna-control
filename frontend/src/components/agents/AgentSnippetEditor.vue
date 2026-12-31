<template>
  <div class="space-y-4">
    <BaseCard padding="sm">
      <h3 class="text-sm font-semibold">{{ t('components.agents.AgentSnippetEditor.add_title') }}</h3>
      <div class="mt-3 grid gap-3 sm:grid-cols-2">
        <div>
          <label for="agent-snippet-picker" class="mb-1 block text-xs font-medium">{{ t('components.agents.AgentSnippetEditor.snippet') }}</label>
          <AppSelect
            :model-value="pickerSnippetId"
            input-id="agent-snippet-picker"
            :aria-label="t('components.agents.AgentSnippetEditor.snippet')"
            :options="snippetOptions"
            option-label="label"
            option-value="value"
            class="w-full"
            data-testid="agent-snippet-editor-picker"
            @update:model-value="onPickerSelect"
          />
        </div>
        <div>
          <label for="agent-snippet-version" class="mb-1 block text-xs font-medium">{{ t('components.agents.AgentSnippetEditor.version') }}</label>
          <AppSelect
            :model-value="pickerVersionId"
            input-id="agent-snippet-version"
            :aria-label="t('components.agents.AgentSnippetEditor.version')"
            :options="versionOptions"
            option-label="label"
            option-value="value"
            :disabled="versionsLoading || versions.length === 0"
            class="w-full"
            data-testid="agent-snippet-editor-version"
            @update:model-value="onVersionSelect"
          />
        </div>
        <div>
          <label for="agent-snippet-mode" class="mb-1 block text-xs font-medium">{{ t('components.agents.AgentSnippetEditor.mode') }}</label>
          <AppSelect
            v-model="pickerMode"
            input-id="agent-snippet-mode"
            :aria-label="t('components.agents.AgentSnippetEditor.mode')"
            :options="modeOptions"
            option-label="label"
            option-value="value"
            class="w-full"
            data-testid="agent-snippet-editor-mode"
          />
        </div>
        <div>
          <label for="agent-snippet-target-key" class="mb-1 block text-xs font-medium">{{ t('components.agents.AgentSnippetEditor.target_key') }}</label>
          <Input
            id="agent-snippet-target-key"
            v-model="pickerTargetKey"
            :aria-label="t('components.agents.AgentSnippetEditor.target_key')"
            type="text"
            class="w-full rounded-lg border border-input bg-background px-3 py-2 font-mono text-sm"
            :placeholder="t('components.agents.AgentSnippetEditor.target_key_placeholder')"
            data-testid="agent-snippet-editor-target-key"
          />
        </div>
      </div>
      <p v-if="versionsError" class="mt-2 text-xs text-destructive" role="alert" data-testid="agent-snippet-editor-versions-error">
        {{ versionsError }}
      </p>
      <p v-if="validationError" class="mt-2 text-xs text-destructive" role="alert" data-testid="agent-snippet-editor-error">
        {{ validationError }}
      </p>
      <div class="mt-3 flex flex-wrap items-center gap-2">
        <Button
          type="button"
          size="sm"
          :disabled="!canAdd"
          data-testid="agent-snippet-editor-add"
          @click="addSnippet"
        >
          {{ t('components.agents.AgentSnippetEditor.add_button') }}
        </Button>
        <span class="text-xs text-muted-foreground">{{ t('components.agents.AgentSnippetEditor.pin_help') }}</span>
      </div>
      <div v-if="pickerPreviewBody !== null" class="mt-3">
        <p class="text-xs font-medium text-muted-foreground">{{ t('components.agents.AgentSnippetEditor.preview_label') }}</p>
        <pre class="mt-1 max-h-48 overflow-auto whitespace-pre-wrap rounded bg-muted p-2 font-mono text-xs" data-testid="agent-snippet-editor-preview">{{ safePreview(pickerPreviewBody) }}</pre>
      </div>
    </BaseCard>

    <div v-if="inherited.length > 0">
      <h3 class="text-sm font-semibold">{{ t('components.agents.AgentSnippetEditor.inherited_title') }}</h3>
      <ul class="mt-2 space-y-2">
        <li
          v-for="entry in inherited"
          :key="entry.targetKey"
          class="rounded border border-dashed border-border p-2 text-xs"
        >
          <div class="flex flex-wrap items-center justify-between gap-2">
            <div class="flex flex-wrap items-center gap-2">
              <span class="rounded bg-muted px-1.5 py-0.5 font-medium">{{ snippetKindLabel(entry.kind) }}</span>
              <span class="font-medium">{{ safePreview(entry.name || entry.slug || entry.targetKey || '') }}</span>
              <span class="font-mono text-muted-foreground">{{ safePreview(entry.targetKey || '') }}</span>
              <span class="text-muted-foreground">{{ t('components.agents.AgentSnippetEditor.version_short', { id: safePreview(shortId(entry.snippetVersionId)) }) }}</span>
            </div>
            <div class="flex flex-wrap gap-1.5">
              <Button
                type="button"
                size="xs"
                variant="secondary"
                :disabled="!hasPickerSelection"
                data-testid="agent-snippet-editor-override-inherited"
                :aria-label="t('components.agents.AgentSnippetEditor.override_inherited_label', { target: entry.targetKey || '' })"
                @click="overrideInherited(entry)"
              >
                {{ t('components.agents.AgentSnippetEditor.override_action') }}
              </Button>
              <Button
                type="button"
                size="xs"
                variant="danger-text"
                data-testid="agent-snippet-editor-remove-inherited"
                :aria-label="t('components.agents.AgentSnippetEditor.remove_inherited_label', { target: entry.targetKey || '' })"
                @click="removeInherited(entry)"
              >
                {{ t('components.agents.AgentSnippetEditor.remove_action') }}
              </Button>
            </div>
          </div>
          <pre class="mt-2 max-h-24 overflow-auto whitespace-pre-wrap rounded bg-muted p-2 font-mono">{{ safePreview(entry.body) }}</pre>
        </li>
      </ul>
    </div>

    <div>
      <h3 class="text-sm font-semibold">{{ t('components.agents.AgentSnippetEditor.local_title') }}</h3>
      <ul v-if="localRows.length > 0" class="mt-2 space-y-2" data-testid="agent-snippet-editor-local-list">
        <li v-for="(row, index) in localRows" :key="row.key" class="rounded border border-border p-2 text-xs">
          <div class="flex flex-wrap items-center justify-between gap-2">
            <div class="flex flex-wrap items-center gap-2">
              <span class="rounded bg-muted px-1.5 py-0.5 font-medium">{{ modeLabel(row.op.mode) }}</span>
              <span class="font-mono">{{ safePreview(row.op.target_key) }}</span>
              <span v-if="row.snippet" class="text-muted-foreground">{{ safePreview(row.snippet.name) }}</span>
              <span v-if="row.op.snippet_version_id" class="font-mono text-muted-foreground">{{ safePreview(shortId(row.op.snippet_version_id)) }}</span>
            </div>
            <div class="flex flex-wrap gap-1">
              <Button
                v-if="index > 0 && isOrdered(row.op)"
                type="button"
                size="xs"
                variant="secondary-text"
                :aria-label="t('components.agents.AgentSnippetEditor.move_up_label', { target: row.op.target_key })"
                data-testid="agent-snippet-editor-move-up"
                @click="moveRow(index, -1)"
              >
                {{ t('components.agents.AgentSnippetEditor.move_up') }}
              </Button>
              <Button
                v-if="index < localRows.length - 1 && isOrdered(row.op)"
                type="button"
                size="xs"
                variant="secondary-text"
                :aria-label="t('components.agents.AgentSnippetEditor.move_down_label', { target: row.op.target_key })"
                data-testid="agent-snippet-editor-move-down"
                @click="moveRow(index, 1)"
              >
                {{ t('components.agents.AgentSnippetEditor.move_down') }}
              </Button>
              <Button
                type="button"
                size="xs"
                variant="danger-text"
                :aria-label="t('components.agents.AgentSnippetEditor.remove_local_label', { target: row.op.target_key })"
                data-testid="agent-snippet-editor-remove-local"
                @click="removeRow(index)"
              >
                {{ t('components.agents.AgentSnippetEditor.remove_action') }}
              </Button>
            </div>
          </div>
        </li>
      </ul>
      <p v-else class="mt-1 text-xs text-muted-foreground" data-testid="agent-snippet-editor-local-empty">
        {{ t('components.agents.AgentSnippetEditor.local_empty') }}
      </p>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import { api } from '../../lib/api/client'
import { formatApiError } from '../../lib/api/formatError'
import { useAgentDisplay } from '../../composables/useAgentDisplay'
import AppSelect from '../shared/AppSelect.vue'
import BaseCard from '../ui/BaseCard.vue'
import Button from '../ui/Button.vue'
import Input from '../ui/Input.vue'
import {
  uniqueTargetKey,
  type AgentSnippetOperation,
} from '../../composables/useAgentResources'

interface SnippetCatalogItem {
  id: string
  name: string
  slug: string
  kind: string
  latest_version?: { id: string; version_no: number } | null
}

interface SnippetVersionItem {
  id: string
  version_no: number
  body?: string
}

interface InheritedSnippet {
  targetKey?: string
  snippetId?: string
  snippetVersionId?: string
  slug?: string
  kind?: string
  body?: string
  name?: string | null
  origin?: string
}

const props = withDefaults(defineProps<{
  modelValue?: AgentSnippetOperation[]
  catalog?: SnippetCatalogItem[]
  inherited?: InheritedSnippet[]
}>(), {
  modelValue: () => [],
  catalog: () => [],
  inherited: () => [],
})

const emit = defineEmits<{
  (e: 'update:modelValue', value: AgentSnippetOperation[]): void
}>()

const { t } = useI18n()
const { safePreview } = useAgentDisplay()

const pickerSnippetId = ref('')
const pickerVersionId = ref('')
const pickerMode = ref<'include' | 'append'>('include')
const pickerTargetKey = ref('')
const lastAutoTarget = ref('')
const versions = ref<SnippetVersionItem[]>([])
const versionsLoading = ref(false)
const versionsError = ref<string | null>(null)
const validationError = ref<string | null>(null)

const inheritedTargets = computed(() => new Set(props.inherited.map((entry) => entry.targetKey).filter((key): key is string => Boolean(key))))
const localTargets = computed(() => new Set(props.modelValue.map((op) => op.target_key)))
const allTargets = computed(() => new Set([...inheritedTargets.value, ...localTargets.value]))

const localRows = computed(() =>
  props.modelValue.map((op, index) => {
    const snippet = props.catalog.find((item) => item.latest_version?.id === op.snippet_version_id)
    return { key: `${op.mode}-${op.target_key}-${index}`, op, snippet }
  }),
)

const selectedSnippet = computed(() => props.catalog.find((item) => item.id === pickerSnippetId.value) ?? null)
const snippetOptions = computed(() => [
  { value: '', label: t('components.agents.AgentSnippetEditor.snippet_placeholder') },
  ...props.catalog.map((snippet) => ({
    value: snippet.id,
    label: `${snippet.name} (${snippet.kind})`,
  })),
])
const versionOptions = computed(() => [
  { value: '', label: t('components.agents.AgentSnippetEditor.version_placeholder') },
  ...versions.value.map((version) => ({
    value: version.id,
    label: t('components.agents.AgentSnippetEditor.version_option', { version: version.version_no }),
  })),
])
const modeOptions = computed(() => [
  { value: 'include', label: t('components.agents.AgentSnippetEditor.mode_include') },
  { value: 'append', label: t('components.agents.AgentSnippetEditor.mode_append') },
])
const selectedVersion = computed(() => versions.value.find((item) => item.id === pickerVersionId.value) ?? null)
const pickerPreviewBody = computed(() => selectedVersion.value?.body ?? null)
const hasPickerSelection = computed(() => Boolean(pickerSnippetId.value && pickerVersionId.value))
const canAdd = computed(
  () => Boolean(hasPickerSelection.value && pickerTargetKey.value.trim().length > 0),
)

watch(
  () => props.catalog,
  () => {
    if (!pickerSnippetId.value && props.catalog.length === 1) {
      pickerSnippetId.value = props.catalog[0].id
      void onSnippetChange()
    }
  },
)

function onPickerSelect(value: unknown): void {
  pickerSnippetId.value = typeof value === 'string' ? value : ''
  void onSnippetChange()
}

function onVersionSelect(value: unknown): void {
  pickerVersionId.value = typeof value === 'string' ? value : ''
  onVersionChange()
}

async function onSnippetChange(): Promise<void> {
  versions.value = []
  pickerVersionId.value = ''
  versionsError.value = null
  validationError.value = null
  const snippet = selectedSnippet.value
  if (!snippet) return
  if (!pickerTargetKey.value.trim() || pickerTargetKey.value === lastAutoTarget.value) {
    const autoTarget = uniqueTargetKey(snippet.slug || snippet.name, allTargets.value)
    pickerTargetKey.value = autoTarget
    lastAutoTarget.value = autoTarget
  }
  versionsLoading.value = true
  try {
    const response = await api.GET('/api/v1/snippets/{snippet_id}/versions', {
      params: { path: { snippet_id: snippet.id }, query: { limit: 100 } },
    })
    if (response.error) throw new Error(formatApiError(response.error))
    versions.value = (response.data?.items ?? []) as SnippetVersionItem[]
    if (versions.value.length > 0) pickerVersionId.value = versions.value[0].id
  } catch (err) {
    versionsError.value = formatApiError(err)
  } finally {
    versionsLoading.value = false
  }
}

function onVersionChange(): void {
  validationError.value = null
}

function emitRows(rows: AgentSnippetOperation[]): void {
  emit(
    'update:modelValue',
    rows.map((row, index) => ({ ...row, ordinal: index })),
  )
}

function addSnippet(): void {
  validationError.value = null
  const snippet = selectedSnippet.value
  if (!snippet || !pickerVersionId.value) {
    validationError.value = t('components.agents.AgentSnippetEditor.error_select_snippet')
    return
  }
  const targetKey = pickerTargetKey.value.trim()
  if (allTargets.value.has(targetKey)) {
    validationError.value = t('components.agents.AgentSnippetEditor.error_duplicate_target')
    return
  }
  emitRows([
    ...props.modelValue,
    {
      mode: pickerMode.value,
      target_key: targetKey,
      snippet_version_id: pickerVersionId.value,
      ordinal: props.modelValue.length,
    },
  ])
  pickerTargetKey.value = ''
  validationError.value = null
}

function overrideInherited(entry: InheritedSnippet): void {
  validationError.value = null
  if (!entry.targetKey || !pickerVersionId.value) return
  const existingIndex = props.modelValue.findIndex((op) => op.target_key === entry.targetKey)
  const next = {
    mode: 'override' as const,
    target_key: entry.targetKey,
    snippet_version_id: pickerVersionId.value,
    ordinal: 0,
  }
  if (existingIndex >= 0) {
    const rows = [...props.modelValue]
    rows[existingIndex] = next
    emitRows(rows)
    return
  }
  emitRows([...props.modelValue, next])
}

function removeInherited(entry: InheritedSnippet): void {
  validationError.value = null
  if (!entry.targetKey) return
  if (props.modelValue.some((op) => op.target_key === entry.targetKey)) {
    validationError.value = t('components.agents.AgentSnippetEditor.error_target_busy')
    return
  }
  emitRows([
    ...props.modelValue,
    {
      mode: 'remove',
      target_key: entry.targetKey,
      snippet_version_id: null,
      ordinal: props.modelValue.length,
    },
  ])
}

function removeRow(index: number): void {
  const rows = props.modelValue.filter((_, position) => position !== index)
  emitRows(rows)
}

function moveRow(index: number, delta: number): void {
  const target = index + delta
  if (target < 0 || target >= props.modelValue.length) return
  const rows = [...props.modelValue]
  const [item] = rows.splice(index, 1)
  rows.splice(target, 0, item)
  emitRows(rows)
}

function isOrdered(op: AgentSnippetOperation): boolean {
  return op.mode === 'include' || op.mode === 'append'
}

function snippetKindLabel(kind: string | undefined): string {
  return kind === 'guidance'
    ? t('components.agents.AgentSnippetEditor.kind_guidance')
    : t('components.agents.AgentSnippetEditor.kind_role')
}

function modeLabel(mode: AgentSnippetOperation['mode']): string {
  return t(`components.agents.AgentSnippetEditor.mode_${mode}`)
}

function shortId(value: string | null | undefined): string {
  return value ? value.slice(0, 8) : ''
}
</script>
