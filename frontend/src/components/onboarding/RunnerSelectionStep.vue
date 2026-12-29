<template>
  <section class="space-y-2" aria-labelledby="first-run-runner-step-heading" data-testid="first-run-wizard-runner-step">
    <h3 id="first-run-runner-step-heading" class="text-sm font-semibold">
      {{ $t('components.onboarding.RunnerSelectionStep.heading') }}
    </h3>
    <p class="text-xs text-muted-foreground">{{ $t('components.onboarding.RunnerSelectionStep.help') }}</p>

    <ErrorAlert
      v-if="profilesError"
      :message="profilesError"
      :on-retry="loadProfiles"
      retry-test-id="first-run-wizard-runner-profiles-retry"
      compact
      data-testid="first-run-wizard-runner-profiles-error"
    />

    <p
      v-else-if="loadingProfiles"
      aria-live="polite"
      class="text-sm text-muted-foreground"
      data-testid="first-run-wizard-runner-profiles-loading"
    >
      {{ $t('components.onboarding.RunnerSelectionStep.loading_profiles') }}
    </p>

    <EmptyState
      v-else-if="activeProfiles.length === 0"
      variant="bare"
      :title="$t('components.onboarding.RunnerSelectionStep.empty_title')"
      :description="$t('components.onboarding.RunnerSelectionStep.empty_description')"
      data-testid="first-run-wizard-runner-empty"
    />

    <template v-else>
      <div class="space-y-1">
        <label for="first-run-wizard-runner-profile" class="block text-sm font-medium">
          {{ $t('components.onboarding.RunnerSelectionStep.select_label') }}
        </label>
        <AppSelect
          :aria-label="$t('components.onboarding.RunnerSelectionStep.select_label')"
          input-id="first-run-wizard-runner-profile"
          :model-value="selectedProfileId"
          :options="profileOptions"
          option-label="label"
          option-value="value"
          class="w-full"
          data-testid="first-run-wizard-runner-profile"
          @update:model-value="chooseProfile"
        />
      </div>

      <p
        v-if="preflightLoading"
        aria-live="polite"
        class="text-sm text-muted-foreground"
        data-testid="first-run-wizard-runner-preflight-loading"
      >
        {{ $t('components.onboarding.RunnerSelectionStep.preflight_loading') }}
      </p>

      <ErrorAlert
        v-else-if="preflightError"
        :message="preflightError"
        :on-retry="runPreflight"
        retry-test-id="first-run-wizard-runner-preflight-retry"
        compact
        data-testid="first-run-wizard-runner-preflight-error"
      >
        <template #actions>
          <Button
            type="button"
            variant="plain"
            size="sm"
            data-testid="first-run-wizard-runner-preflight-change"
            @click="changeProfile"
          >
            {{ $t('components.onboarding.RunnerSelectionStep.choose_another') }}
          </Button>
        </template>
      </ErrorAlert>

      <ErrorAlert
        v-else-if="refused"
        :message="refusedDetail"
        :on-retry="runPreflight"
        retry-test-id="first-run-wizard-runner-preflight-retry"
        compact
        data-testid="first-run-wizard-runner-refused"
      >
        <template #actions>
          <Button
            type="button"
            variant="plain"
            size="sm"
            data-testid="first-run-wizard-runner-preflight-change"
            @click="changeProfile"
          >
            {{ $t('components.onboarding.RunnerSelectionStep.choose_another') }}
          </Button>
        </template>
      </ErrorAlert>

      <Notice
        v-else-if="preflight && preflight.state === 'ready'"
        variant="success"
        :icon="false"
        live="polite"
        padding="sm"
        class="space-y-2"
        data-testid="first-run-wizard-ready-to-run"
      >
        <p class="text-sm font-semibold">{{ $t('components.onboarding.RunnerSelectionStep.ready_title') }}</p>
        <dl class="space-y-1 text-sm">
          <div class="flex flex-wrap gap-1" data-testid="first-run-wizard-ready-source">
            <dt class="font-medium">{{ $t('components.onboarding.RunnerSelectionStep.source_label') }}:</dt>
            <dd>{{ sourceSummary }}</dd>
          </div>
          <div class="flex flex-wrap gap-1" data-testid="first-run-wizard-ready-model">
            <dt class="font-medium">{{ $t('components.onboarding.RunnerSelectionStep.model_label') }}:</dt>
            <dd>{{ modelSummary }}</dd>
          </div>
          <div class="flex flex-wrap gap-1" data-testid="first-run-wizard-ready-runner">
            <dt class="font-medium">{{ $t('components.onboarding.RunnerSelectionStep.runner_label') }}:</dt>
            <dd>{{ runnerSummary }}</dd>
          </div>
          <div class="flex flex-wrap gap-1" data-testid="first-run-wizard-ready-workspace">
            <dt class="font-medium">{{ $t('components.onboarding.RunnerSelectionStep.workspace_label') }}:</dt>
            <dd>{{ workspaceSummary }}</dd>
          </div>
        </dl>
        <p class="text-sm" data-testid="first-run-wizard-ready-side-effects">
          {{ $t('components.onboarding.RunnerSelectionStep.side_effects') }}
        </p>
        <p class="text-xs text-muted-foreground" data-testid="first-run-wizard-ready-first-run-note">
          {{ $t('components.onboarding.RunnerSelectionStep.first_run_note') }}
        </p>
      </Notice>
    </template>
  </section>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import { api, type components } from '@/lib/api/client'
import { formatApiError } from '@/lib/api/formatError'
import AppSelect from '../shared/AppSelect.vue'
import EmptyState from '../shared/EmptyState.vue'
import ErrorAlert from '../shared/ErrorAlert.vue'
import Notice from '../shared/Notice.vue'
import Button from '../ui/Button.vue'

type EnvironmentProfile = components['schemas']['ProfileResponse']
type PreflightResponse = components['schemas']['RunnerPreflightResponse']

const props = withDefaults(defineProps<{
  modelBackendId?: string | null
  requiredCapabilities?: string[]
  credentialScopes?: string[]
  sourceRef?: string | null
  sourceSha?: string | null
  job?: 'find-and-fix' | 'review-a-pr' | 'deliver-a-ticket'
  readOnly?: boolean
}>(), {
  modelBackendId: null,
  requiredCapabilities: () => [],
  credentialScopes: () => [],
  sourceRef: null,
  sourceSha: null,
  job: 'find-and-fix',
  readOnly: false,
})

const emit = defineEmits<{
  (e: 'update:ready', value: boolean): void
}>()

const { t } = useI18n()
const profiles = ref<EnvironmentProfile[]>([])
const loadingProfiles = ref(false)
const profilesError = ref<string | null>(null)
const selectedProfileId = ref('')
const preflight = ref<PreflightResponse | null>(null)
const preflightLoading = ref(false)
const preflightError = ref<string | null>(null)

let profilesRequestToken = 0
let preflightRequestToken = 0

const activeProfiles = computed(() =>
  profiles.value.filter(profile => (profile.status ?? 'active') === 'active' && (profile.visibility ?? 'org') !== 'team'),
)
const profileOptions = computed(() =>
  activeProfiles.value.map(profile => ({
    value: profile.id,
    label: `${profile.name} — ${profile.provider_type}`,
  })),
)
const ready = computed(() => preflight.value?.state === 'ready')
const refused = computed(() => preflight.value?.state === 'refused')
const preflightRequestSignature = computed(() => JSON.stringify({
  modelBackendId: props.modelBackendId ?? null,
  job: props.job,
  requiredCapabilities: [...props.requiredCapabilities],
  credentialScopes: [...props.credentialScopes],
  sourceRef: props.sourceRef ?? null,
  sourceSha: props.sourceSha ?? null,
  readOnly: props.readOnly,
}))

watch(ready, value => emit('update:ready', value), { immediate: true })

const REFUSAL_KEYS: Record<string, string> = {
  runner_unavailable: 'components.onboarding.RunnerSelectionStep.error_runner_unavailable',
  unsupported_provider: 'components.onboarding.RunnerSelectionStep.error_unsupported_provider',
  capability_not_approved: 'components.onboarding.RunnerSelectionStep.error_capability_not_approved',
  workspace_selection_unsupported: 'components.onboarding.RunnerSelectionStep.error_workspace_unsupported',
  workspace_path_not_allowed: 'components.onboarding.RunnerSelectionStep.error_workspace_refused',
  workspace_folder_id_invalid: 'components.onboarding.RunnerSelectionStep.error_workspace_refused',
  workspace_folder_not_allowlisted: 'components.onboarding.RunnerSelectionStep.error_workspace_not_allowlisted',
  workspace_folder_unavailable: 'components.onboarding.RunnerSelectionStep.error_workspace_missing',
  workspace_read_only_unsupported: 'components.onboarding.RunnerSelectionStep.error_read_only_unsupported',
  workspace_folder_not_accessible_to_runner: 'components.onboarding.RunnerSelectionStep.error_workspace_refused',
  workspace_host_mapping_invalid: 'components.onboarding.RunnerSelectionStep.error_workspace_refused',
  workspace_host_mapping_mismatch: 'components.onboarding.RunnerSelectionStep.error_workspace_refused',
  workspace_host_mapping_unavailable: 'components.onboarding.RunnerSelectionStep.error_workspace_refused',
  workspace_allowlist_unavailable: 'components.onboarding.RunnerSelectionStep.error_workspace_refused',
  runner_profile_unavailable: 'components.onboarding.RunnerSelectionStep.error_profile_unavailable',
  model_unavailable: 'components.onboarding.RunnerSelectionStep.error_model_unavailable',
}

const refusedDetail = computed(() => {
  const current = preflight.value as PreflightResponse
  const code = current.error_code ?? ''
  const key = REFUSAL_KEYS[code]
  const base = key ? t(key) : t('components.onboarding.RunnerSelectionStep.error_refused')
  const detail = current.detail ?? ''
  return detail ? `${base} ${detail}` : base
})

const sourceSummary = computed(() => {
  const source = (preflight.value as PreflightResponse).source ?? {}
  const refValue = source.ref ?? props.sourceRef
  const sha = source.sha ?? props.sourceSha
  if (!refValue && !sha) return t('components.onboarding.RunnerSelectionStep.source_unresolved')
  const summary = [refValue, sha].filter(Boolean).join(' @ ')
  return `${summary} (${t('components.onboarding.RunnerSelectionStep.source_unverified')})`
})

const modelSummary = computed(() => {
  const model = (preflight.value as PreflightResponse).model ?? {}
  if (!model.id) return t('components.onboarding.RunnerSelectionStep.model_unresolved')
  return [model.id, model.provider, model.status].filter(Boolean).join(' · ')
})

const runnerSummary = computed(() => {
  const current = preflight.value as PreflightResponse
  return `${current.runner} (${current.provider_type})`
})

const workspaceSummary = computed(() => {
  const workspace = (preflight.value as PreflightResponse).workspace ?? {}
  if (workspace.selected !== true) return t('components.onboarding.RunnerSelectionStep.workspace_ephemeral')
  const name = workspace.name ?? workspace.folder_id ?? t('components.onboarding.RunnerSelectionStep.workspace_unknown')
  const mode = workspace.read_only === true
    ? t('components.onboarding.RunnerSelectionStep.workspace_read_only')
    : t('components.onboarding.RunnerSelectionStep.workspace_read_write')
  return `${name} · ${mode}`
})

function resetPreflight(): void {
  preflightRequestToken += 1
  preflightLoading.value = false
  preflight.value = null
  preflightError.value = null
}

function chooseProfile(value: unknown): void {
  selectedProfileId.value = typeof value === 'string' ? value : ''
  resetPreflight()
  if (selectedProfileId.value) void runPreflight()
}

function changeProfile(): void {
  selectedProfileId.value = ''
  resetPreflight()
}

async function runPreflight(): Promise<void> {
  const profileId = selectedProfileId.value
  if (!profileId) return
  const token = ++preflightRequestToken
  preflightLoading.value = true
  preflightError.value = null
  preflight.value = null
  try {
    const { data, error } = await api.POST('/api/v1/onboarding/runner-preflight', {
      body: {
        profile_id: profileId,
        job: props.job,
        required_capabilities: props.requiredCapabilities,
        credential_scopes: props.credentialScopes,
        read_only: props.readOnly,
        source_ref: props.sourceRef,
        source_sha: props.sourceSha,
        model_backend_id: props.modelBackendId,
      },
    })
    if (token !== preflightRequestToken) return
    if (error || !data) {
      preflightError.value = t('components.onboarding.RunnerSelectionStep.preflight_error')
      return
    }
    preflight.value = data
  } catch {
    if (token !== preflightRequestToken) return
    preflightError.value = t('components.onboarding.RunnerSelectionStep.preflight_error')
  } finally {
    if (token === preflightRequestToken) preflightLoading.value = false
  }
}

async function loadProfiles(): Promise<void> {
  const token = ++profilesRequestToken
  loadingProfiles.value = true
  profilesError.value = null
  try {
    const { data, error } = await api.GET('/api/v1/environment-profiles', {
      params: { query: { page_size: 100 } },
    })
    if (token !== profilesRequestToken) return
    if (error) {
      profilesError.value = formatApiError(error)
      return
    }
    profiles.value = (data?.items ?? []) as EnvironmentProfile[]
    const preferred = activeProfiles.value[0] ?? null
    selectedProfileId.value = preferred?.id ?? ''
    if (preferred) void runPreflight()
  } catch (err: unknown) {
    if (token !== profilesRequestToken) return
    profilesError.value = formatApiError(err)
  } finally {
    if (token === profilesRequestToken) loadingProfiles.value = false
  }
}

watch(preflightRequestSignature, () => {
  if (selectedProfileId.value) void runPreflight()
})

void loadProfiles()

onBeforeUnmount(() => {
  profilesRequestToken += 1
  preflightRequestToken += 1
})

defineExpose({ loadProfiles, runPreflight, chooseProfile })
</script>
