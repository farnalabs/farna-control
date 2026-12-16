<template>
  <div class="space-y-4" data-testid="first-run-wizard-action-screen">
    <ul class="grid gap-2 sm:grid-cols-3" :aria-label="$t('components.onboarding.FirstRunWizard.concept_strip_label')" data-testid="first-run-wizard-concept-strip">
      <li class="rounded-lg border bg-card p-3" data-testid="first-run-wizard-concept-model">
        <p class="text-xs font-medium uppercase tracking-wide text-muted-foreground">{{ $t('components.onboarding.FirstRunWizard.concept_model') }}</p>
        <p class="mt-1 text-sm font-medium" data-testid="first-run-wizard-model-state">{{ modelStateText }}</p>
      </li>
      <li class="rounded-lg border bg-card p-3" data-testid="first-run-wizard-concept-pipeline">
        <p class="text-xs font-medium uppercase tracking-wide text-muted-foreground">{{ $t('components.onboarding.FirstRunWizard.concept_pipeline') }}</p>
        <p class="mt-1 text-sm text-foreground" data-testid="first-run-wizard-pipeline-summary">{{ $t('components.onboarding.FirstRunWizard.pipeline_summary') }}</p>
      </li>
      <li class="rounded-lg border bg-card p-3" data-testid="first-run-wizard-concept-runner" :data-runner-state="runnerState">
        <p class="text-xs font-medium uppercase tracking-wide text-muted-foreground">{{ $t('components.onboarding.FirstRunWizard.concept_runner') }}</p>
        <p class="mt-1 text-sm text-foreground" data-testid="first-run-wizard-runner-fact">{{ runnerFact }}</p>
      </li>
    </ul>

    <section class="space-y-2" aria-labelledby="first-run-wizard-model-heading">
      <h3 id="first-run-wizard-model-heading" class="text-sm font-semibold">{{ $t('components.onboarding.FirstRunWizard.model_heading') }}</h3>
      <p v-if="presetsError" class="text-sm text-destructive" data-testid="first-run-wizard-presets-error">
        {{ presetsError }}
        <Button variant="link" size="sm" class="ml-2 underline" data-testid="first-run-wizard-presets-retry" @click="() => void loadPresets()">
          {{ $t('components.onboarding.FirstRunWizard.retry') }}
        </Button>
      </p>
      <ModelBackendFormFields
        :form-data="formData"
        :mode="mode ?? 'create'"
        :provider-options="providerOptions"
        :show-base-url="showBaseUrl"
        compact
        :summary="configuredSummary"
        v-model:collapsed="collapsed"
        id-prefix="first-run-wizard-model"
        name-testid="first-run-wizard-model-name"
        display-name-testid="first-run-wizard-model-display-name"
        provider-testid="first-run-wizard-model-provider"
        model-id-testid="first-run-wizard-model-model-id"
        base-url-testid="first-run-wizard-model-base-url"
        allow-insecure-http-testid="first-run-wizard-model-allow-insecure-http"
        api-key-testid="first-run-wizard-model-api-key"
        api-key-reveal-testid="first-run-wizard-model-api-key-reveal"
        default-params-testid="first-run-wizard-model-params"
        visibility-testid="first-run-wizard-model-visibility"
        change-testid="first-run-wizard-model-change"
        @update="patchForm"
      />
      <p v-if="formError" class="text-sm text-destructive" data-testid="first-run-wizard-model-error">{{ formError }}</p>
    </section>

    <div class="space-y-1">
      <label for="first-run-wizard-spec-input" class="block text-sm font-medium">{{ $t('components.onboarding.FirstRunWizard.spec_label') }}</label>
      <Textarea
        id="first-run-wizard-spec-input"
        :model-value="spec"
        rows="4"
        :aria-label="$t('components.onboarding.FirstRunWizard.spec_label')"
        class="w-full rounded-lg border border-input bg-background px-3 py-2 text-sm"
        :placeholder="$t('components.onboarding.FirstRunWizard.spec_placeholder')"
        data-testid="first-run-wizard-spec-input"
        @update:model-value="updateSpec"
      />
    </div>

    <p v-if="dismissError" class="text-sm text-destructive" data-testid="first-run-wizard-dismiss-error">{{ dismissError }}</p>

    <div class="flex flex-wrap items-center gap-3">
      <Button type="button" :disabled="!canRun" :loading="saving" data-testid="first-run-wizard-run" @click="handleRun">
        {{ saving ? $t('components.onboarding.FirstRunWizard.running_start') : $t('components.onboarding.FirstRunWizard.run') }}
      </Button>
      <Button
        variant="plain"
        type="button"
        :disabled="saving || dismissing"
        data-testid="first-run-wizard-skip"
        @click="emit('dismiss')"
      >
        {{ dismissing ? $t('components.onboarding.FirstRunWizard.skipping') : $t('components.onboarding.FirstRunWizard.skip') }}
      </Button>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import { api } from '@/lib/api/client'
import type { components } from '@/lib/api/client'
import ModelBackendFormFields from '../model-backends/ModelBackendFormFields.vue'
import Textarea from '../ui/Textarea.vue'
import Button from '../ui/Button.vue'
import { useModelBackendForm, type ProviderOption } from '../../composables/useModelBackendForm'

const props = defineProps<{
  modelBackendConfigured: boolean
  runnerReadiness: components['schemas']['RunnerReadiness'] | null
  dismissing: boolean
  dismissError: string | null
}>()

const emit = defineEmits<{
  (e: 'run', payload: { modelBackendName: string | null }): void
  (e: 'dismiss'): void
  (e: 'update:saving', value: boolean): void
  (e: 'update:error', value: string | null): void
}>()

const spec = defineModel<string>('spec', { required: true })

function updateSpec(value: unknown): void {
  spec.value = String(value)
}

const { t } = useI18n()

const createdLocally = ref(false)
const configured = computed(() => props.modelBackendConfigured || createdLocally.value)
const existingBackendName = ref<string | null>(null)
const collapsed = ref(props.modelBackendConfigured)

const presetProviderChoices = ref<ProviderOption[]>([])

const {
  formData,
  mode,
  saving,
  formError,
  showBaseUrl,
  providerOptions,
  presets,
  presetsError,
  loadPresets,
  canSubmitCreate,
  openAddForm,
  patchForm,
  createBackend,
  closeForm,
} = useModelBackendForm(presetProviderChoices)

watch(presets, (list) => {
  const seen = new Set<string>()
  const choices: ProviderOption[] = []
  for (const preset of list) {
    if (seen.has(preset.provider)) continue
    seen.add(preset.provider)
    choices.push({ value: preset.provider, label: preset.display_name })
  }
  presetProviderChoices.value = choices
  if (list.length > 0 && !seen.has(formData.provider)) {
    const first = list[0]
    patchForm({
      provider: first.provider,
      model_id: formData.model_id || first.default_model_id,
      display_name: formData.display_name || first.display_name,
    })
  }
}, { immediate: true })

if (!configured.value) openAddForm()

watch(collapsed, (value) => {
  if (!value && !mode.value) openAddForm()
})

watch(saving, (value) => emit('update:saving', value), { immediate: true })
watch(formError, (value) => emit('update:error', value), { immediate: true })

const modelStateText = computed(() =>
  configured.value
    ? t('components.onboarding.FirstRunWizard.model_state_configured')
    : t('components.onboarding.FirstRunWizard.model_state_not_configured'),
)

const configuredSummary = computed(() => {
  if (existingBackendName.value) {
    return t('components.onboarding.FirstRunWizard.model_configured_named', { name: existingBackendName.value })
  }
  return t('components.onboarding.FirstRunWizard.model_configured')
})

const runnerState = computed(() => props.runnerReadiness?.state ?? 'unknown')

const runnerFact = computed(() => {
  const readiness = props.runnerReadiness
  if (!readiness) {
    return t('components.onboarding.FirstRunWizard.runner_unknown', {
      reason: t('components.onboarding.FirstRunWizard.runner_unknown_reason'),
    })
  }
  if (readiness.state === 'ready') {
    return readiness.runner
      ? t('components.onboarding.FirstRunWizard.runner_ready_named', { runner: readiness.runner })
      : t('components.onboarding.FirstRunWizard.runner_ready')
  }
  if (readiness.state === 'not_ready') {
    return t('components.onboarding.FirstRunWizard.runner_not_ready', {
      reason: readiness.reason || t('components.onboarding.FirstRunWizard.runner_not_ready_reason'),
    })
  }
  return t('components.onboarding.FirstRunWizard.runner_unknown', {
    reason: readiness.reason || t('components.onboarding.FirstRunWizard.runner_unknown_reason'),
  })
})

const canRun = computed(() => {
  if (saving.value || props.dismissing) return false
  if (!spec.value.trim()) return false
  return configured.value || canSubmitCreate.value
})

async function handleRun(): Promise<void> {
  if (configured.value) {
    emit('run', { modelBackendName: existingBackendName.value })
    return
  }
  const created = await createBackend()
  if (!created) return
  createdLocally.value = true
  collapsed.value = true
  existingBackendName.value = created.display_name || created.name
  closeForm()
  emit('run', { modelBackendName: existingBackendName.value })
}

onMounted(async () => {
  if (!configured.value) return
  try {
    const res = await api.GET('/api/v1/model-backends', { params: { query: { page_size: 1 } } })
    if (res?.error || !res?.data) return
    const first = (res.data.items ?? [])[0]
    if (first) existingBackendName.value = first.display_name || first.name
  } catch {
    existingBackendName.value = null
  }
})

onBeforeUnmount(() => {
  patchForm({ api_key: '' })
  closeForm()
  emit('update:saving', false)
  emit('update:error', null)
})
</script>
