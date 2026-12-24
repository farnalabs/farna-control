<template>
  <div class="space-y-4" data-testid="agent-file-editor">
    <div class="rounded-lg border border-border p-3">
      <h3 class="text-sm font-semibold">{{ t('components.agents.AgentFileEditor.add_title') }}</h3>
      <p class="mt-1 text-xs text-muted-foreground">{{ t('components.agents.AgentFileEditor.add_help') }}</p>
      <div class="mt-3 space-y-3">
        <div>
          <label for="agent-file-path" class="mb-1 block text-xs font-medium">{{ t('components.agents.AgentFileEditor.path') }}</label>
          <Input
            id="agent-file-path"
            v-model="path"
            :aria-label="t('components.agents.AgentFileEditor.path')"
            type="text"
            class="w-full rounded-lg border border-input bg-background px-3 py-2 font-mono text-sm"
            :placeholder="t('components.agents.AgentFileEditor.path_placeholder')"
            data-testid="agent-file-editor-path"
          />
          <p v-if="pathError" class="mt-1 text-xs text-destructive" role="alert" data-testid="agent-file-editor-path-error">{{ pathError }}</p>
        </div>
        <div>
          <label for="agent-file-content" class="mb-1 block text-xs font-medium">{{ t('components.agents.AgentFileEditor.content') }}</label>
          <Textarea
            id="agent-file-content"
            v-model="content"
            :aria-label="t('components.agents.AgentFileEditor.content')"
            rows="6"
            class="w-full rounded-lg border border-input bg-background px-3 py-2 font-mono text-xs"
            :placeholder="t('components.agents.AgentFileEditor.content_placeholder')"
            data-testid="agent-file-editor-content"
          />
        </div>
        <p v-if="error" class="text-xs text-destructive" role="alert" data-testid="agent-file-editor-error">{{ error }}</p>
        <Button type="button" size="sm" data-testid="agent-file-editor-add" @click="addFile">
          {{ t('components.agents.AgentFileEditor.add_button') }}
        </Button>
      </div>
    </div>

    <div v-if="inherited.length > 0">
      <h3 class="text-sm font-semibold">{{ t('components.agents.AgentFileEditor.inherited_title') }}</h3>
      <ul class="mt-2 space-y-2">
        <li
          v-for="entry in inherited"
          :key="entry.path"
          class="rounded border border-dashed border-border p-2 text-xs"
        >
          <div class="flex flex-wrap items-center justify-between gap-2">
            <div class="flex flex-wrap items-center gap-2">
              <span class="rounded bg-muted px-1.5 py-0.5 font-medium">{{ t('components.agents.AgentFileEditor.origin_inherited') }}</span>
              <span class="break-all font-mono">{{ safePreview(entry.path) }}</span>
              <span v-if="entry.origin && entry.origin !== 'parent'" class="rounded bg-primary/10 px-1.5 py-0.5">
                {{ t('components.agents.AgentFileEditor.origin_changed_here') }}
              </span>
            </div>
            <div class="flex flex-wrap gap-1.5">
              <Button
                type="button"
                size="xs"
                variant="secondary"
                data-testid="agent-file-editor-override-inherited"
                :aria-label="t('components.agents.AgentFileEditor.override_label', { path: entry.path || '' })"
                @click="overrideInherited(entry)"
              >
                {{ t('components.agents.AgentFileEditor.override_action') }}
              </Button>
              <Button
                type="button"
                size="xs"
                variant="danger-text"
                data-testid="agent-file-editor-remove-inherited"
                :aria-label="t('components.agents.AgentFileEditor.remove_inherited_label', { path: entry.path || '' })"
                @click="removeInherited(entry)"
              >
                {{ t('components.agents.AgentFileEditor.remove_action') }}
              </Button>
            </div>
          </div>
          <pre class="mt-2 max-h-32 overflow-auto whitespace-pre-wrap rounded bg-muted p-2 font-mono">{{ safePreview(entry.content) }}</pre>
        </li>
      </ul>
    </div>

    <div>
      <h3 class="text-sm font-semibold">{{ t('components.agents.AgentFileEditor.local_title') }}</h3>
      <ul v-if="modelValue.length > 0" class="mt-2 space-y-2" data-testid="agent-file-editor-local-list">
        <li v-for="(op, index) in modelValue" :key="`${op.path}-${index}`" class="rounded border border-border p-2 text-xs">
          <div class="flex flex-wrap items-center justify-between gap-2">
            <div class="flex flex-wrap items-center gap-2">
              <span class="rounded bg-muted px-1.5 py-0.5 font-medium">{{ modeLabel(op.mode) }}</span>
              <span class="break-all font-mono">{{ safePreview(op.path) }}</span>
            </div>
            <Button
              type="button"
              size="xs"
              variant="danger-text"
              data-testid="agent-file-editor-remove-local"
              :aria-label="t('components.agents.AgentFileEditor.remove_local_label', { path: op.path })"
              @click="removeRow(index)"
            >
              {{ t('components.agents.AgentFileEditor.remove_action') }}
            </Button>
          </div>
          <Textarea
            v-if="op.mode !== 'remove'"
            :model-value="op.content ?? ''"
            :aria-label="t('components.agents.AgentFileEditor.content_for', { path: op.path })"
            rows="4"
            class="mt-2 w-full rounded-lg border border-input bg-background px-3 py-2 font-mono text-xs"
            :data-testid="`agent-file-editor-local-content-${index}`"
            @update:model-value="updateContent(index, $event)"
          />
        </li>
      </ul>
      <p v-else class="mt-1 text-xs text-muted-foreground" data-testid="agent-file-editor-local-empty">
        {{ t('components.agents.AgentFileEditor.local_empty') }}
      </p>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import Button from '../ui/Button.vue'
import Input from '../ui/Input.vue'
import Textarea from '../ui/Textarea.vue'
import { useAgentDisplay } from '../../composables/useAgentDisplay'
import { filePathError } from '../../composables/useAgentResources'
import type { AgentFileOperation } from '../../composables/useAgentResources'
import type { ResolvedFileEntry } from '../../composables/useAgentInheritance'

const props = withDefaults(defineProps<{
  modelValue?: AgentFileOperation[]
  inherited?: ResolvedFileEntry[]
}>(), {
  modelValue: () => [],
  inherited: () => [],
})

const emit = defineEmits<{
  (e: 'update:modelValue', value: AgentFileOperation[]): void
}>()

const { t, te } = useI18n()
const { safePreview } = useAgentDisplay()

const path = ref('')
const content = ref('')
const error = ref<string | null>(null)
const pathError = computed(() => {
  if (!path.value.trim()) return ''
  return errorMessage(filePathError(path.value.trim()), 'file_path_unsafe')
})

const inheritedPaths = computed(
  () => new Set(props.inherited.map((entry) => (entry.path ?? '').toLowerCase()).filter(Boolean)),
)
const localPaths = computed(() => new Set(props.modelValue.map((op) => op.path.toLowerCase())))

function errorMessage(code: string, fallbackKey: string): string {
  if (!code) return ''
  const key = `components.agents.AgentFileEditor.${code}`
  return te(key) ? t(key) : t(`components.agents.AgentFileEditor.${fallbackKey}`)
}

function addFile(): void {
  error.value = null
  const trimmedPath = path.value.trim()
  if (!trimmedPath) {
    error.value = t('components.agents.AgentFileEditor.path_required')
    return
  }
  const code = filePathError(trimmedPath)
  if (code) {
    error.value = errorMessage(code, 'file_path_unsafe')
    return
  }
  if (inheritedPaths.value.has(trimmedPath.toLowerCase())) {
    error.value = t('components.agents.AgentFileEditor.path_inherited')
    return
  }
  if (localPaths.value.has(trimmedPath.toLowerCase())) {
    error.value = t('components.agents.AgentFileEditor.path_duplicate')
    return
  }
  if (!content.value.trim()) {
    error.value = t('components.agents.AgentFileEditor.content_required')
    return
  }
  emit('update:modelValue', [
    ...props.modelValue,
    { path: trimmedPath, mode: 'include', content: content.value, sha256: null },
  ])
  path.value = ''
  content.value = ''
}

function overrideInherited(entry: ResolvedFileEntry): void {
  error.value = null
  if (!entry.path) return
  const existingIndex = props.modelValue.findIndex((op) => op.path.toLowerCase() === entry.path!.toLowerCase())
  const next: AgentFileOperation = {
    path: entry.path,
    mode: 'override',
    content: entry.content ?? '',
    sha256: null,
  }
  if (existingIndex >= 0) {
    const rows = [...props.modelValue]
    rows[existingIndex] = next
    emit('update:modelValue', rows)
    return
  }
  emit('update:modelValue', [...props.modelValue, next])
}

function removeInherited(entry: ResolvedFileEntry): void {
  error.value = null
  if (!entry.path) return
  if (props.modelValue.some((op) => op.path.toLowerCase() === entry.path!.toLowerCase())) {
    error.value = t('components.agents.AgentFileEditor.path_busy')
    return
  }
  emit('update:modelValue', [
    ...props.modelValue,
    { path: entry.path, mode: 'remove', content: null, sha256: null },
  ])
}

function removeRow(index: number): void {
  emit('update:modelValue', props.modelValue.filter((_, position) => position !== index))
}

function updateContent(index: number, value: string | number | null): void {
  const rows = [...props.modelValue]
  const current = rows[index]
  if (!current) return
  rows[index] = { ...current, content: String(value ?? ''), sha256: null }
  emit('update:modelValue', rows)
}

function modeLabel(mode: AgentFileOperation['mode']): string {
  return t(`components.agents.AgentFileEditor.mode_${mode}`)
}
</script>
