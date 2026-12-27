<template>
  <div class="space-y-3" data-testid="agent-permissions-editor">
    <p class="text-xs text-muted-foreground" data-testid="agent-permissions-editor-note">
      {{ t('components.agents.AgentPermissionsEditor.narrow_only_note') }}
    </p>
    <ul class="space-y-2">
      <li
        v-for="category in AGENT_PERMISSION_CATEGORIES"
        :key="category"
        class="grid gap-2 rounded border border-border p-2 text-xs sm:grid-cols-3 sm:items-center"
      >
        <div class="flex flex-wrap items-center gap-2">
          <span class="font-medium capitalize">{{ category }}</span>
          <span v-if="inheritedPermissions[category]" class="rounded bg-muted px-1.5 py-0.5">
            {{ t('components.agents.AgentPermissionsEditor.inherited_value', { value: inheritedPermissions[category] }) }}
          </span>
          <span v-if="originFor(category)" class="rounded border border-border px-1.5 py-0.5 text-muted-foreground">
            {{ originLabel(originFor(category)) }}
          </span>
        </div>
        <div class="sm:col-span-2">
          <label :for="`agent-permission-${category}`" class="sr-only">{{ category }}</label>
          <AppSelect
            :model-value="selectValue(category)"
            :input-id="`agent-permission-${category}`"
            :aria-label="t('components.agents.AgentPermissionsEditor.permission_for', { category })"
            :options="categoryOptions(category)"
            option-label="label"
            option-value="value"
            class="w-full"
            :data-testid="`agent-permission-${category}`"
            @update:model-value="onSelect(category, $event)"
          />
          <p v-if="validationError(category)" class="mt-1 text-xs text-destructive" role="alert">
            {{ validationError(category) }}
          </p>
        </div>
      </li>
    </ul>
  </div>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { useI18n } from 'vue-i18n'
import AppSelect from '../shared/AppSelect.vue'
import {
  AGENT_PERMISSION_CATEGORIES,
  allowedPermissionValues,
  canRemoveInheritedPermission,
  isPermissionValue,
  isPermissionWidening,
  type AgentPermissionCategory,
  type AgentPermissionValue,
} from '../../composables/useAgentResources'
import { inheritedPermissionValues, originLabelKey, provenanceOf, type AgentPreviewView } from '../../composables/useAgentInheritance'

const props = withDefaults(defineProps<{
  modelValue?: Record<string, AgentPermissionValue | null>
  preview?: AgentPreviewView | null
}>(), {
  modelValue: () => ({}),
  preview: null,
})

const emit = defineEmits<{
  (e: 'update:modelValue', value: Record<string, AgentPermissionValue | null>): void
}>()

const { t } = useI18n()

const inheritedPermissions = computed<Record<string, string>>(() => inheritedPermissionValues(props.preview))

const originMap = computed(() => {
  const map = new Map<string, string>()
  for (const entry of provenanceOf(props.preview).permission ?? []) {
    if (entry.targetKey) map.set(entry.targetKey, String(entry.origin ?? ''))
  }
  return map
})

function originFor(category: string): string {
  return originMap.value.get(category) ?? ''
}

function originLabel(origin: string): string {
  return t(`components.agents.AgentPermissionsEditor.${originLabelKey(origin)}`)
}

function inheritedValue(category: string): AgentPermissionValue | undefined {
  const raw = inheritedPermissions.value[category]
  return isPermissionValue(raw) ? raw : undefined
}

function selectValue(category: string): string {
  if (!(category in props.modelValue)) return ''
  const value = props.modelValue[category]
  return value === null ? '__remove__' : value ?? ''
}

function showsRemoveOption(category: string): boolean {
  return props.modelValue[category] === null || canRemoveInheritedPermission(inheritedValue(category))
}

function inheritOptionLabel(category: string): string {
  const inherited = inheritedPermissions.value[category]
  return inherited
    ? t('components.agents.AgentPermissionsEditor.inherit_effective', { value: inherited })
    : t('components.agents.AgentPermissionsEditor.not_set')
}

function optionsFor(category: AgentPermissionCategory): AgentPermissionValue[] {
  return allowedPermissionValues(inheritedValue(category))
}

function categoryOptions(category: AgentPermissionCategory): Array<{ value: string; label: string }> {
  const options = [{ value: '', label: inheritOptionLabel(category) }]
  for (const value of optionsFor(category)) options.push({ value, label: value })
  if (showsRemoveOption(category)) {
    options.push({
      value: '__remove__',
      label: t('components.agents.AgentPermissionsEditor.remove_inherited', {
        value: inheritedPermissions.value[category] ?? 'allow',
      }),
    })
  }
  return options
}

function onSelect(category: AgentPermissionCategory, value: unknown): void {
  onChange(category, typeof value === 'string' ? value : '')
}

function validationError(category: AgentPermissionCategory): string {
  const local = props.modelValue[category]
  if (!isPermissionValue(local)) return ''
  const inherited = inheritedValue(category)
  if (isPermissionWidening(inherited, local)) {
    return t('components.agents.AgentPermissionsEditor.widening_error', {
      category,
      inherited,
      value: local,
    })
  }
  return ''
}

function onChange(category: AgentPermissionCategory, raw: string): void {
  const next: Record<string, AgentPermissionValue | null> = { ...props.modelValue }
  if (raw === '') {
    delete next[category]
  } else if (raw === '__remove__') {
    next[category] = null
  } else {
    next[category] = raw as AgentPermissionValue
  }
  emit('update:modelValue', next)
}
</script>
