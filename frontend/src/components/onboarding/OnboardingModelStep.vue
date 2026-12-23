<template>
  <section class="space-y-2" aria-labelledby="first-run-wizard-model-heading" data-testid="first-run-wizard-model-step">
    <h3 id="first-run-wizard-model-heading" class="text-sm font-semibold">
      {{ $t('components.onboarding.OnboardingModelStep.heading') }}
    </h3>

    <output aria-live="polite" class="sr-only" data-testid="first-run-wizard-model-health-announcer">
      {{ healthAnnouncement }}
    </output>

    <ErrorAlert
      v-if="listError"
      :message="listError"
      :on-retry="loadBackends"
      retry-test-id="first-run-wizard-model-retry"
      compact
      data-testid="first-run-wizard-model-list-error"
    />

    <p
      v-else-if="loadingBackends"
      role="status"
      class="text-sm text-muted-foreground"
      data-testid="first-run-wizard-model-loading"
    >
      {{ $t('components.onboarding.OnboardingModelStep.loading') }}
    </p>

    <template v-else>
      <div v-if="eligibleBackends.length > 1" class="space-y-1">
        <label for="first-run-wizard-model-backend-choice" class="block text-sm font-medium">
          {{ $t('components.onboarding.OnboardingModelStep.backend_choice_label') }}
        </label>
        <AppSelect
          :aria-label="$t('components.onboarding.OnboardingModelStep.backend_choice_label')"
          input-id="first-run-wizard-model-backend-choice"
          :model-value="selectedBackendId ?? ''"
          :options="backendChoices"
          option-label="label"
          option-value="value"
          class="w-full"
          data-testid="first-run-wizard-model-backend-choice"
          @update:model-value="chooseBackend"
        />
      </div>

      <ModelBackendFormFields
        :form-data="formData"
        :mode="mode ?? 'create'"
        :provider-options="providerOptions"
        :show-base-url="showBaseUrl"
        compact
        :summary="backendSummary"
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

      <p v-if="formError" class="text-sm text-destructive" data-testid="first-run-wizard-model-error">
        {{ formError }}
      </p>

      <div v-if="isCreating" class="flex flex-wrap items-center gap-2">
        <Button
          type="button"
          :loading="saving || healthState === 'checking'"
          :disabled="!canSubmitCreate || saving || healthState === 'checking'"
          data-testid="first-run-wizard-model-submit"
          @click="submitNewBackend"
        >
          {{ saving ? $t('components.onboarding.OnboardingModelStep.saving') : $t('components.onboarding.OnboardingModelStep.save_and_test') }}
        </Button>
      </div>

      <Notice
        v-if="healthState === 'healthy'"
        variant="success"
        :icon="false"
        live="polite"
        padding="sm"
        data-testid="first-run-wizard-model-health-pass"
      >
        {{ $t('components.onboarding.OnboardingModelStep.health_passed') }}
      </Notice>
      <Notice
        v-else-if="healthState === 'not_applicable'"
        variant="info"
        :icon="false"
        live="polite"
        padding="sm"
        data-testid="first-run-wizard-model-health-not-applicable"
      >
        {{ $t('components.onboarding.OnboardingModelStep.health_not_applicable') }}
      </Notice>
      <ErrorAlert
        v-else-if="healthState === 'unhealthy' || healthState === 'error'"
        :message="healthMessage"
        compact
        data-testid="first-run-wizard-model-health-error"
      >
        <template #actions>
          <Button
            type="button"
            variant="secondary"
            size="sm"
            data-testid="first-run-wizard-model-health-retry"
            @click="retryHealth"
          >
            {{ $t('components.onboarding.OnboardingModelStep.retry') }}
          </Button>
          <Button
            type="button"
            variant="plain"
            size="sm"
            data-testid="first-run-wizard-model-health-change"
            @click="chooseAnother"
          >
            {{ $t('components.onboarding.OnboardingModelStep.choose_another') }}
          </Button>
        </template>
      </ErrorAlert>
      <p
        v-else-if="healthState === 'checking'"
        class="text-sm text-muted-foreground"
        aria-live="polite"
        data-testid="first-run-wizard-model-health-checking"
      >
        {{ $t('components.onboarding.OnboardingModelStep.health_checking') }}
      </p>
      <p
        v-else-if="selectedBackend && !isCreating"
        class="text-sm text-muted-foreground"
        data-testid="first-run-wizard-model-health-idle"
      >
        {{ $t('components.onboarding.OnboardingModelStep.health_required') }}
      </p>
    </template>
  </section>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import { api, type components } from '@/lib/api/client'
import { formatApiError } from '@/lib/api/formatError'
import ModelBackendFormFields from '../model-backends/ModelBackendFormFields.vue'
import AppSelect from '../shared/AppSelect.vue'
import ErrorAlert from '../shared/ErrorAlert.vue'
import Notice from '../shared/Notice.vue'
import Button from '../ui/Button.vue'
import { useModelBackendForm, type ModelBackendItem, type ProviderOption } from '../../composables/useModelBackendForm'

type HealthCheckStatus = components['schemas']['ModelBackendHealthCheckResponse']['status']
type HealthState = 'idle' | 'checking' | HealthCheckStatus | 'error'

const emit = defineEmits<{
  (e: 'update:saving', value: boolean): void
  (e: 'update:error', value: string | null): void
  (e: 'update:ready', value: boolean): void
  (e: 'ready', payload: { backendId: string; backendName: string }): void
}>()

const { t } = useI18n()
const backends = ref<ModelBackendItem[]>([])
const loadingBackends = ref(false)
const listError = ref<string | null>(null)
const selectedBackendId = ref<string | null>(null)
const checkedBackend = ref<ModelBackendItem | null>(null)
const healthState = ref<HealthState>('idle')
const healthMessage = ref<string | null>(null)
const collapsed = ref(false)
const presetProviderChoices = ref<ProviderOption[]>([])

const {
  formData,
  mode,
  saving,
  formError,
  showBaseUrl,
  providerOptions,
  presets,
  loadPresets,
  canSubmitCreate,
  openAddForm,
  patchForm,
  createBackend,
  closeForm,
} = useModelBackendForm(presetProviderChoices)

const eligibleBackends = computed(() => backends.value.filter(backend => backend.has_credentials === true))
const selectedBackend = computed(
  () => backends.value.find(backend => backend.id === selectedBackendId.value) ?? null,
)
const isCreating = computed(() => mode.value === 'create')
const backendChoices = computed(() =>
  eligibleBackends.value.map(backend => ({ value: backend.id, label: backendIdentity(backend) })),
)
const backendSummary = computed(() => {
  const backend = selectedBackend.value
  if (!backend) return null
  const providerLabel = providerOptions.value.find(option => option.value === backend.provider)?.label ?? backend.provider
  return `${backend.display_name} — ${providerLabel} · ${backend.model_id}`
})
const healthAnnouncement = computed(() => {
  if (healthState.value === 'checking') return t('components.onboarding.OnboardingModelStep.health_checking')
  if (healthState.value === 'healthy') return t('components.onboarding.OnboardingModelStep.health_passed')
  if (healthState.value === 'not_applicable') return t('components.onboarding.OnboardingModelStep.health_not_applicable')
  return healthMessage.value ?? ''
})

watch(saving, value => emit('update:saving', value), { immediate: true })
watch(
  [formError, healthMessage],
  () => emit('update:error', healthMessage.value ?? formError.value),
  { immediate: true },
)
function applyFirstPresetIfEmpty(): void {
  const first = presets.value[0]
  if (!first) return
  if (formData.model_id || formData.display_name) return
  patchForm({
    provider: first.provider,
    model_id: first.default_model_id,
    display_name: first.display_name,
  })
}

watch(presets, (list) => {
  const seen = new Set<string>()
  const choices: ProviderOption[] = []
  for (const preset of list) {
    if (seen.has(preset.provider)) continue
    seen.add(preset.provider)
    choices.push({ value: preset.provider, label: preset.display_name })
  }
  presetProviderChoices.value = choices
  applyFirstPresetIfEmpty()
}, { immediate: true })

watch(collapsed, (value) => {
  if (!value && mode.value === null) {
    openAddForm()
    applyFirstPresetIfEmpty()
  }
})

function backendIdentity(backend: ModelBackendItem): string {
  return `${backend.display_name} — ${backend.provider} · ${backend.model_id}`
}

function clearHealth(): void {
  healthState.value = 'idle'
  healthMessage.value = null
  emit('update:ready', false)
}

function messageForHealthReason(reasonCode: string | null | undefined): string {
  switch (reasonCode) {
    case 'invalid_credentials':
      return t('components.onboarding.OnboardingModelStep.health_invalid_credentials')
    case 'rate_limited':
      return t('components.onboarding.OnboardingModelStep.health_rate_limited')
    case 'model_not_found':
      return t('components.onboarding.OnboardingModelStep.health_model_not_found')
    case 'unreachable':
      return t('components.onboarding.OnboardingModelStep.health_unreachable')
    case 'timeout':
      return t('components.onboarding.OnboardingModelStep.health_timeout')
    default:
      return t('components.onboarding.OnboardingModelStep.health_unknown')
  }
}

async function checkHealth(backend: ModelBackendItem): Promise<boolean> {
  checkedBackend.value = backend
  healthState.value = 'checking'
  healthMessage.value = null
  emit('update:ready', false)
  try {
    const { data, error } = await api.POST('/api/v1/model-backends/{backend_id}/health-check', {
      params: { path: { backend_id: backend.id } },
    })
    if (error || !data) {
      healthState.value = 'error'
      healthMessage.value = t('components.onboarding.OnboardingModelStep.health_error')
      return false
    }
    healthState.value = data.status
    if (data.status === 'healthy' || data.status === 'not_applicable') {
      emit('update:ready', true)
      emit('ready', { backendId: backend.id, backendName: backend.display_name || backend.name })
      return true
    }
    healthMessage.value = messageForHealthReason(data.reason_code)
    return false
  } catch {
    healthState.value = 'error'
    healthMessage.value = t('components.onboarding.OnboardingModelStep.health_error')
    return false
  }
}

async function loadBackends(): Promise<void> {
  loadingBackends.value = true
  listError.value = null
  try {
    const { data, error } = await api.GET('/api/v1/model-backends', {
      params: { query: { page_size: 100 } },
    })
    if (error || !data) {
      listError.value = formatApiError(error) || t('components.onboarding.OnboardingModelStep.list_error')
      emit('update:ready', false)
      return
    }
    backends.value = data.items ?? []
    // The list is rendered before the bounded health check starts, so the
    // summary and the checking state are visible while the provider responds.
    loadingBackends.value = false
    const preferred = eligibleBackends.value[0] ?? null
    if (preferred) {
      selectedBackendId.value = preferred.id
      collapsed.value = true
      await checkHealth(preferred)
      return
    }
    selectedBackendId.value = null
    collapsed.value = false
    openAddForm()
    applyFirstPresetIfEmpty()
    clearHealth()
  } catch (error: unknown) {
    listError.value = formatApiError(error) || t('components.onboarding.OnboardingModelStep.list_error')
    emit('update:ready', false)
  } finally {
    loadingBackends.value = false
  }
}

async function chooseBackend(value: unknown): Promise<void> {
  const next = eligibleBackends.value.find(backend => backend.id === String(value))
  if (!next) return
  selectedBackendId.value = next.id
  collapsed.value = true
  closeForm()
  await checkHealth(next)
}

async function createAndCheck(): Promise<ModelBackendItem | null> {
  if (!canSubmitCreate.value) return null
  const created = await createBackend()
  if (!created) return null
  backends.value = [...backends.value.filter(backend => backend.id !== created.id), created]
  selectedBackendId.value = created.id
  collapsed.value = true
  closeForm()
  return (await checkHealth(created)) ? created : null
}

async function submitNewBackend(): Promise<void> {
  await createAndCheck()
}

async function retryHealth(): Promise<void> {
  const backend = checkedBackend.value ?? selectedBackend.value
  if (!backend) return
  await checkHealth(backend)
}

function chooseAnother(): void {
  checkedBackend.value = null
  selectedBackendId.value = null
  collapsed.value = false
  clearHealth()
  openAddForm()
  applyFirstPresetIfEmpty()
}

/**
 * Parent seam: validate the current model before the next onboarding step.
 * Returns the backend that passed the bounded health check (healthy or an
 * explicitly unverifiable provider), or null when the step is not ready.
 */
async function prepare(): Promise<ModelBackendItem | null> {
  if (saving.value || healthState.value === 'checking') return null
  if (healthState.value === 'healthy' || healthState.value === 'not_applicable') {
    return checkedBackend.value ?? selectedBackend.value
  }
  if (isCreating.value) return createAndCheck()
  const candidate = checkedBackend.value ?? selectedBackend.value
  if (!candidate) return null
  return (await checkHealth(candidate)) ? candidate : null
}

defineExpose({ prepare, loadBackends })

void loadPresets()
void loadBackends()

onBeforeUnmount(() => {
  patchForm({ api_key: '' })
  closeForm()
})
</script>
