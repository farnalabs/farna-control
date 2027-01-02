<template>
  <div class="space-y-4" data-testid="first-run-wizard-action-screen" :data-runner-preflight-ready="runnerStepReady">
    <ReferenceStackWizard />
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

    <OnboardingSourceStep
      :goal="sourceGoal"
      :initial-selection="sourceSelection"
      @update:selection="handleSourceSelection"
    />

    <RunnerSelectionStep
      :model-backend-id="modelStepBackendId"
      :required-capabilities="[]"
      :source-ref="null"
      :source-sha="null"
      @update:ready="handleRunnerStepReady"
    />

    <OnboardingModelStep
      @update:ready="handleModelStepReady"
      @ready="handleModelBackendReady"
      @update:saving="modelStepSaving = $event"
      @update:error="modelStepError = $event"
    />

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

    <section class="space-y-2" aria-labelledby="first-run-wizard-repository-heading" data-testid="first-run-wizard-repository-probe">
      <h3 id="first-run-wizard-repository-heading" class="text-sm font-semibold">{{ $t('components.onboarding.FirstRunWizard.repository_heading') }}</h3>
      <p class="text-xs text-muted-foreground">{{ $t('components.onboarding.FirstRunWizard.repository_hint') }}</p>
      <label for="first-run-wizard-repository-path" class="block text-sm font-medium">{{ $t('components.onboarding.FirstRunWizard.repository_path_label') }}</label>
      <div class="flex flex-wrap items-center gap-2">
        <Input
          id="first-run-wizard-repository-path"
          v-model="repositoryPath"
          type="text"
          class="min-w-0 flex-1"
          :disabled="probeLoading"
          :placeholder="$t('components.onboarding.FirstRunWizard.repository_path_placeholder')"
          :aria-label="$t('components.onboarding.FirstRunWizard.repository_path_label')"
          data-testid="first-run-wizard-repository-path"
        />
        <Button
          type="button"
          variant="secondary"
          :disabled="probeLoading || !repositoryPath.trim()"
          :loading="probeLoading"
          data-testid="first-run-wizard-repository-check"
          @click="checkRepository"
        >
          {{ probeLoading ? $t('components.onboarding.FirstRunWizard.repository_checking') : $t('components.onboarding.FirstRunWizard.repository_check') }}
        </Button>
      </div>
      <ErrorAlert
        v-if="probeError"
        :message="probeError"
        :on-retry="checkRepository"
        compact
        data-testid="first-run-wizard-repository-error"
      />
      <Notice
        v-if="probeResult && probeResult.outcome === 'decline'"
        variant="warning"
        :icon="false"
        live="assertive"
        class="space-y-1"
        data-testid="first-run-wizard-repository-decline"
      >
        <p class="text-sm font-medium">{{ $t('components.onboarding.FirstRunWizard.repository_declined_title') }}</p>
        <p class="text-sm" data-testid="first-run-wizard-repository-decline-reason">{{ probeResult.reason }}</p>
        <p class="text-xs">{{ $t('components.onboarding.FirstRunWizard.repository_declined_stop') }}</p>
      </Notice>
      <div v-else-if="probeResult && probeResult.outcome === 'pass'" class="space-y-1" data-testid="first-run-wizard-repository-pass">
        <p class="text-sm font-medium">{{ $t('components.onboarding.FirstRunWizard.repository_passed_title', { stack: probeResult.stack_name ?? probeResult.stack_id }) }}</p>
        <p class="text-xs text-muted-foreground">{{ $t('components.onboarding.FirstRunWizard.repository_commands_label') }}</p>
        <ul class="space-y-1" data-testid="first-run-wizard-repository-commands">
          <li v-for="item in probeResult.commands" :key="item.role" class="text-sm">
            <span class="font-medium">{{ commandRoleLabel(item.role) }}</span>:
            <code class="font-mono text-xs">{{ item.command }}</code>
            <span class="ml-2 text-xs text-muted-foreground">{{ provenanceLabel(item.provenance.provenance_class) }}</span>
            <span v-if="item.provenance.method" class="ml-2 text-xs text-muted-foreground">{{ $t('components.onboarding.FirstRunWizard.repository_provenance_method', { method: item.provenance.method }) }}</span>
            <span v-if="item.evidence.length" class="ml-2 text-xs text-muted-foreground">{{ $t('components.onboarding.FirstRunWizard.repository_provenance_evidence', { evidence: evidenceSummary(item.evidence) }) }}</span>
          </li>
        </ul>
      </div>
    </section>

    <p v-if="dismissError" class="text-sm text-destructive" data-testid="first-run-wizard-dismiss-error">{{ dismissError }}</p>

    <div class="flex flex-wrap items-center gap-3">
      <Button type="button" :disabled="!canRun" :loading="effectiveSaving" data-testid="first-run-wizard-run" @click="handleRun">
        {{ effectiveSaving ? $t('components.onboarding.FirstRunWizard.running_start') : $t('components.onboarding.FirstRunWizard.run') }}
      </Button>
      <Button
        variant="plain"
        type="button"
        :disabled="effectiveSaving || dismissing"
        data-testid="first-run-wizard-skip"
        @click="emit('dismiss')"
      >
        {{ dismissing ? $t('components.onboarding.FirstRunWizard.skipping') : $t('components.onboarding.FirstRunWizard.skip') }}
      </Button>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import { api, type components } from '@/lib/api/client'
import { formatApiError } from '@/lib/api/formatError'
import OnboardingModelStep from './OnboardingModelStep.vue'
import ReferenceStackWizard from './ReferenceStackWizard.vue'
import OnboardingSourceStep from './OnboardingSourceStep.vue'
import RunnerSelectionStep from './RunnerSelectionStep.vue'
import ErrorAlert from '../shared/ErrorAlert.vue'
import Notice from '../shared/Notice.vue'
import Input from '../ui/Input.vue'
import Textarea from '../ui/Textarea.vue'
import Button from '../ui/Button.vue'
import type { FirstRunGoal } from '../../stores/onboardingFirstRun'
import type { OnboardingSourceSelection } from '../../composables/onboardingSourceSelection'

const props = withDefaults(defineProps<{
  runnerReadiness: components['schemas']['RunnerReadiness'] | null
  dismissing: boolean
  dismissError: string | null
  goal?: FirstRunGoal | null
  sourceSelection?: OnboardingSourceSelection | null
}>(), {
  goal: null,
  sourceSelection: null,
})

const emit = defineEmits<{
  (e: 'run', payload: { modelBackendId: string | null; modelBackendName: string | null }): void
  (e: 'dismiss'): void
  (e: 'update:saving', value: boolean): void
  (e: 'update:error', value: string | null): void
  (e: 'source-change', value: OnboardingSourceSelection | null): void
}>()

const sourceGoal = computed<FirstRunGoal>(() => props.goal ?? 'find_bug')

function handleSourceSelection(value: OnboardingSourceSelection | null): void {
  emit('source-change', value)
}

const spec = defineModel<string>('spec', { required: true })

function updateSpec(value: unknown): void {
  spec.value = String(value)
}

const { t } = useI18n()

const modelStepReady = ref(false)
const modelStepBackendId = ref<string | null>(null)
const modelStepBackendName = ref<string | null>(null)
const modelStepSaving = ref(false)
const modelStepError = ref<string | null>(null)
const configured = computed(() => modelStepReady.value)
const effectiveSaving = computed(() => modelStepSaving.value)
const effectiveError = computed(() => modelStepError.value)

watch(effectiveSaving, (value) => emit('update:saving', value), { immediate: true })
watch(effectiveError, (value) => emit('update:error', value), { immediate: true })

const modelStateText = computed(() =>
  configured.value
    ? t('components.onboarding.FirstRunWizard.model_state_configured')
    : t('components.onboarding.FirstRunWizard.model_state_not_configured'),
)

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

const repositoryPath = ref('')
const probeLoading = ref(false)
const probeError = ref<string | null>(null)
const probeResult = ref<components['schemas']['RepositoryProbeResult'] | null>(null)
const probeDeclined = computed(() => probeResult.value?.outcome === 'decline')
const REPOSITORY_PROBE_STACK_ID = 'python-uv-pytest'

watch(repositoryPath, () => {
  probeResult.value = null
  probeError.value = null
})

const canRun = computed(() => {
  if (modelStepSaving.value || props.dismissing) return false
  if (probeLoading.value || probeDeclined.value) return false
  if (!spec.value.trim()) return false
  return modelStepReady.value
})

const COMMAND_ROLE_KEYS: Record<components['schemas']['CommandRole'], string> = {
  toolchain: 'components.onboarding.FirstRunWizard.repository_command_toolchain',
  test: 'components.onboarding.FirstRunWizard.repository_command_test',
  lint: 'components.onboarding.FirstRunWizard.repository_command_lint',
}

function commandRoleLabel(role: components['schemas']['CommandRole']): string {
  return t(COMMAND_ROLE_KEYS[role])
}

function provenanceLabel(value: string): string {
  return t(`components.onboarding.FirstRunWizard.repository_provenance_${value}`)
}

function evidenceSummary(evidence: Array<{ value?: unknown }>): string {
  return evidence.map(record => String(record.value)).join('; ')
}

async function checkRepository(): Promise<components['schemas']['RepositoryProbeResult'] | null> {
  const path = repositoryPath.value.trim()
  probeLoading.value = true
  probeError.value = null
  probeResult.value = null
  try {
    const res = await api.POST('/api/v1/onboarding/repository-probe', {
      body: { stack_id: REPOSITORY_PROBE_STACK_ID, repository_path: path },
    })
    if (res?.error) {
      probeError.value = formatApiError(res.error)
      return null
    }
    if (!res?.data) {
      probeError.value = t('components.onboarding.FirstRunWizard.repository_error')
      return null
    }
    probeResult.value = res.data
    return res.data
  } catch (e: unknown) {
    probeError.value = formatApiError(e)
    return null
  } finally {
    probeLoading.value = false
  }
}

const runnerStepReady = ref(false)
function handleRunnerStepReady(value: boolean): void {
  runnerStepReady.value = value
}

function handleModelStepReady(value: boolean): void {
  modelStepReady.value = value
  if (!value) {
    modelStepBackendId.value = null
    modelStepBackendName.value = null
  }
}

function handleModelBackendReady(payload: { backendId: string; backendName: string }): void {
  modelStepBackendId.value = payload.backendId
  modelStepBackendName.value = payload.backendName
}

async function handleRun(): Promise<void> {
  if (repositoryPath.value.trim() && probeResult.value?.outcome !== 'pass') {
    const result = await checkRepository()
    if (result?.outcome !== 'pass') return
  }
  emit('run', {
    modelBackendId: modelStepBackendId.value,
    modelBackendName: modelStepBackendName.value,
  })
}

onBeforeUnmount(() => {
  emit('update:saving', false)
  emit('update:error', null)
})
</script>
