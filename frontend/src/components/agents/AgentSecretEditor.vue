<template>
  <div class="space-y-4" data-testid="agent-secret-editor">
    <p class="text-xs text-muted-foreground">{{ t('components.agents.AgentSecretEditor.reference_only_note') }}</p>
    <Notice
      v-if="!canUseSecrets"
      variant="info"
      :icon="false"
      padding="sm"
      data-testid="agent-secret-editor-read-only"
    >
      {{ t('components.agents.AgentSecretEditor.read_only_notice') }}
    </Notice>

    <BaseCard v-if="canUseSecrets" padding="sm">
      <h3 class="text-sm font-semibold">{{ t('components.agents.AgentSecretEditor.add_title') }}</h3>
      <div class="mt-3 grid gap-3 sm:grid-cols-3">
        <div>
          <label for="agent-secret-env-var" class="mb-1 block text-xs font-medium">{{ t('components.agents.AgentSecretEditor.env_var') }}</label>
          <Input
            id="agent-secret-env-var"
            v-model="envVar"
            :aria-label="t('components.agents.AgentSecretEditor.env_var')"
            type="text"
            class="w-full rounded-lg border border-input bg-background px-3 py-2 font-mono text-sm"
            :placeholder="t('components.agents.AgentSecretEditor.env_var_placeholder')"
            data-testid="agent-secret-editor-env-var"
          />
          <p v-if="envVarMessage" class="mt-1 text-xs text-destructive" role="alert" data-testid="agent-secret-editor-env-error">{{ envVarMessage }}</p>
        </div>
        <div>
          <label for="agent-secret-reference" class="mb-1 block text-xs font-medium">{{ t('components.agents.AgentSecretEditor.reference') }}</label>
          <Input
            id="agent-secret-reference"
            v-model="reference"
            :aria-label="t('components.agents.AgentSecretEditor.reference')"
            type="text"
            class="w-full rounded-lg border border-input bg-background px-3 py-2 font-mono text-sm"
            :placeholder="t('components.agents.AgentSecretEditor.reference_placeholder')"
            data-testid="agent-secret-editor-reference"
          />
          <p class="mt-1 text-xs text-muted-foreground">{{ t('components.agents.AgentSecretEditor.reference_help') }}</p>
        </div>
        <div>
          <label for="agent-secret-purpose" class="mb-1 block text-xs font-medium">{{ t('components.agents.AgentSecretEditor.purpose') }}</label>
          <Input
            id="agent-secret-purpose"
            v-model="purpose"
            :aria-label="t('components.agents.AgentSecretEditor.purpose')"
            type="text"
            class="w-full rounded-lg border border-input bg-background px-3 py-2 text-sm"
            :placeholder="t('components.agents.AgentSecretEditor.purpose_placeholder')"
            data-testid="agent-secret-editor-purpose"
          />
        </div>
      </div>
      <p v-if="error" class="mt-2 text-xs text-destructive" role="alert" data-testid="agent-secret-editor-error">{{ error }}</p>
      <div class="mt-3 flex flex-wrap items-center gap-2">
        <Button type="button" size="sm" data-testid="agent-secret-editor-add" @click="bindReference">
          {{ t('components.agents.AgentSecretEditor.bind_button') }}
        </Button>
        <span class="text-xs text-muted-foreground">{{ t('components.agents.AgentSecretEditor.picker_help') }}</span>
      </div>
    </BaseCard>

    <div v-if="inherited.length > 0">
      <h3 class="text-sm font-semibold">{{ t('components.agents.AgentSecretEditor.inherited_title') }}</h3>
      <ul class="mt-2 space-y-2" data-testid="agent-secret-editor-inherited-list">
        <li v-for="entry in inherited" :key="entry.envVar" class="rounded border border-dashed border-border p-2 text-xs">
          <div class="flex flex-wrap items-center justify-between gap-2">
            <div class="flex flex-wrap items-center gap-2">
              <span class="rounded bg-muted px-1.5 py-0.5 font-medium">{{ t('components.agents.AgentSecretEditor.origin_inherited') }}</span>
              <span class="font-mono font-medium">{{ safePreview(entry.envVar) }}</span>
              <span class="break-all font-mono text-muted-foreground">{{ safePreview(entry.vaultKey || entry.reference || '') }}</span>
              <span v-if="entry.purpose" class="text-muted-foreground">{{ safePreview(entry.purpose) }}</span>
            </div>
            <div v-if="canUseSecrets" class="flex flex-wrap gap-1.5">
              <Button
                type="button"
                size="xs"
                variant="secondary"
                data-testid="agent-secret-editor-override-inherited"
                :aria-label="t('components.agents.AgentSecretEditor.override_label', { envVar: entry.envVar || '' })"
                @click="prepareOverride(entry)"
              >
                {{ t('components.agents.AgentSecretEditor.override_action') }}
              </Button>
              <Button
                type="button"
                size="xs"
                variant="danger-text"
                data-testid="agent-secret-editor-remove-inherited"
                :aria-label="t('components.agents.AgentSecretEditor.remove_inherited_label', { envVar: entry.envVar || '' })"
                @click="removeInherited(entry)"
              >
                {{ t('components.agents.AgentSecretEditor.remove_action') }}
              </Button>
            </div>
          </div>
        </li>
      </ul>
    </div>

    <div>
      <h3 class="text-sm font-semibold">{{ t('components.agents.AgentSecretEditor.local_title') }}</h3>
      <ul v-if="modelValue.length > 0" class="mt-2 space-y-2" data-testid="agent-secret-editor-local-list">
        <li v-for="(op, index) in modelValue" :key="`${op.env_var}-${index}`" class="rounded border border-border p-2 text-xs">
          <div class="flex flex-wrap items-center justify-between gap-2">
            <div class="flex flex-wrap items-center gap-2">
              <span class="rounded bg-muted px-1.5 py-0.5 font-medium">{{ modeLabel(op.mode) }}</span>
              <span class="font-mono font-medium">{{ safePreview(op.env_var) }}</span>
              <span v-if="op.secret_key" class="break-all font-mono text-muted-foreground">{{ safePreview(op.secret_key) }}</span>
              <span v-if="op.purpose" class="text-muted-foreground">{{ safePreview(op.purpose) }}</span>
            </div>
            <Button
              v-if="canUseSecrets"
              type="button"
              size="xs"
              variant="danger-text"
              data-testid="agent-secret-editor-remove-local"
              :aria-label="t('components.agents.AgentSecretEditor.remove_local_label', { envVar: op.env_var })"
              @click="removeRow(index)"
            >
              {{ t('components.agents.AgentSecretEditor.remove_action') }}
            </Button>
          </div>
        </li>
      </ul>
      <p v-else class="mt-1 text-xs text-muted-foreground" data-testid="agent-secret-editor-local-empty">
        {{ t('components.agents.AgentSecretEditor.local_empty') }}
      </p>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import BaseCard from '../ui/BaseCard.vue'
import Button from '../ui/Button.vue'
import Input from '../ui/Input.vue'
import Notice from '../shared/Notice.vue'
import { useAgentDisplay } from '../../composables/useAgentDisplay'
import {
  normalizeAgentSecretReference,
  targetEnvVarError,
  type AgentSecretRefOperation,
} from '../../composables/useAgentResources'
import type { ResolvedSecretRefEntry } from '../../composables/useAgentInheritance'

const props = withDefaults(defineProps<{
  modelValue?: AgentSecretRefOperation[]
  inherited?: ResolvedSecretRefEntry[]
  canUseSecrets?: boolean
}>(), {
  modelValue: () => [],
  inherited: () => [],
  canUseSecrets: false,
})

const emit = defineEmits<{
  (e: 'update:modelValue', value: AgentSecretRefOperation[]): void
}>()

const { t } = useI18n()
const { safePreview } = useAgentDisplay()

const envVar = ref('')
const reference = ref('')
const purpose = ref('')
const error = ref<string | null>(null)

const inheritedEnvVars = computed(
  () => new Set(props.inherited.map((entry) => entry.envVar).filter((key): key is string => Boolean(key))),
)

const envVarMessage = computed(() => {
  const raw = envVar.value.trim()
  if (!raw) return ''
  const code = targetEnvVarError(raw)
  if (!code) return ''
  return t(`components.agents.AgentSecretEditor.${code}`)
})

function modeLabel(mode: AgentSecretRefOperation['mode']): string {
  return t(`components.agents.AgentSecretEditor.mode_${mode}`)
}

function bindReference(): void {
  error.value = null
  const envName = envVar.value.trim().toUpperCase()
  const envError = targetEnvVarError(envName)
  if (envError) {
    error.value = t(`components.agents.AgentSecretEditor.${envError}`)
    return
  }
  const normalised = normalizeAgentSecretReference(reference.value)
  if (!normalised) {
    error.value = t('components.agents.AgentSecretEditor.reference_invalid')
    return
  }
  const mode: AgentSecretRefOperation['mode'] = inheritedEnvVars.value.has(envName) ? 'override' : 'include'
  const next: AgentSecretRefOperation = {
    env_var: envName,
    mode,
    secret_key: normalised,
    purpose: purpose.value.trim() || null,
  }
  const existingIndex = props.modelValue.findIndex((op) => op.env_var === envName)
  if (existingIndex >= 0) {
    const rows = [...props.modelValue]
    rows[existingIndex] = next
    emit('update:modelValue', rows)
  } else {
    emit('update:modelValue', [...props.modelValue, next])
  }
  envVar.value = ''
  reference.value = ''
  purpose.value = ''
}

function prepareOverride(entry: ResolvedSecretRefEntry): void {
  error.value = null
  if (!entry.envVar) return
  envVar.value = entry.envVar
  purpose.value = entry.purpose ?? ''
  reference.value = ''
}

function removeInherited(entry: ResolvedSecretRefEntry): void {
  error.value = null
  if (!entry.envVar) return
  if (props.modelValue.some((op) => op.env_var === entry.envVar)) {
    error.value = t('components.agents.AgentSecretEditor.error_env_busy')
    return
  }
  emit('update:modelValue', [
    ...props.modelValue,
    { env_var: entry.envVar, mode: 'remove', secret_key: null, purpose: null },
  ])
}

function removeRow(index: number): void {
  emit('update:modelValue', props.modelValue.filter((_, position) => position !== index))
}
</script>
