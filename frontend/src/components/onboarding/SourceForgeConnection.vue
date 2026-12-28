<template>
  <section class="space-y-4" data-testid="first-run-wizard-source-forge">
    <fieldset class="space-y-2">
      <legend class="text-sm font-medium">{{ $t('components.onboarding.OnboardingSourceStep.provider_label') }}</legend>
      <RadioGroup
        v-model="provider"
        :options="providerOptions"
        :aria-label="$t('components.onboarding.OnboardingSourceStep.provider_label')"
        class="grid gap-2 sm:grid-cols-2"
        data-testid="first-run-wizard-source-provider"
        option-class="flex min-h-11 cursor-pointer flex-col gap-1 rounded-lg border border-border bg-card p-3 text-left text-sm transition-colors focus-within:ring-2 focus-within:ring-ring motion-reduce:transition-none"
        selected-class="border-primary bg-primary/5 ring-1 ring-primary"
        control-class="accent-primary"
        label-class="font-medium"
        description-class="text-xs text-muted-foreground"
      />
    </fieldset>

    <SourceForgeScopeSummary
      :scope-labels="scopeLabels"
      :token-scopes="requiredTokenScopes"
      :provider-label="providerLabel"
      :goal-label="goalLabel"
      :goal-supported="goalSupported"
      :token-scopes-note="tokenScopesNote"
    />

    <ErrorAlert
      v-if="connectorsError"
      :message="$t('components.onboarding.OnboardingSourceStep.connection.connectors_error')"
      :on-retry="loadConnectors"
      retry-test-id="first-run-wizard-source-connectors-retry"
      compact
      data-testid="first-run-wizard-source-connectors-error"
    />

    <p
      v-else-if="connectorsLoading"
      class="text-sm text-muted-foreground"
      aria-live="polite"
      data-testid="first-run-wizard-source-connectors-loading"
    >
      {{ $t('components.onboarding.OnboardingSourceStep.connection.connectors_loading') }}
    </p>

    <template v-else>
      <fieldset v-if="existingForProvider.length > 0" class="space-y-2">
        <legend class="text-sm font-medium">{{ $t('components.onboarding.OnboardingSourceStep.connection.choice_label') }}</legend>
        <RadioGroup
          :model-value="connectorChoice"
          :options="connectorChoiceOptions"
          :aria-label="$t('components.onboarding.OnboardingSourceStep.connection.choice_label')"
          class="space-y-2"
          data-testid="first-run-wizard-source-connector-choice"
          option-class="flex min-h-11 cursor-pointer flex-col gap-1 rounded-lg border border-border bg-card p-3 text-left text-sm transition-colors focus-within:ring-2 focus-within:ring-ring motion-reduce:transition-none"
          selected-class="border-primary bg-primary/5 ring-1 ring-primary"
          control-class="accent-primary"
          label-class="font-medium"
          description-class="text-xs text-muted-foreground"
          @update:model-value="chooseConnector"
        />
      </fieldset>
    </template>

    <SourceForgeConnectionFeedback
      :state="connectionState"
      :error-message="connectionErrorMessageValue"
      :connected-name="connectedConnector?.connectorName ?? null"
      :provider-label="providerLabel"
      :busy="connectionCleanupPending"
      @retry="retryConnection"
      @change="chooseNewConnection"
    />

    <ErrorAlert
      v-if="roleRefused"
      :message="$t('components.onboarding.OnboardingSourceStep.connection.ask_admin')"
      :retryable="false"
      compact
      data-testid="first-run-wizard-source-ask-admin"
    >
      <template #actions>
        <Button
          type="button"
          variant="secondary"
          size="sm"
          class="min-h-11"
          data-testid="first-run-wizard-source-ask-admin-retry"
          @click="roleRefused = false"
        >
          {{ $t('components.onboarding.OnboardingSourceStep.connection.ask_admin_retry') }}
        </Button>
      </template>
    </ErrorAlert>

    <SourceForgeConnectForm
      v-if="showConnectForm"
      :provider-label="providerLabel"
      :token="token"
      :base-url="baseUrl"
      :organization="organization"
      :show-base-url="showBaseUrl"
      :show-organization="showOrganization"
      :base-url-placeholder="baseUrlPlaceholder"
      :connect-name="connectName"
      :connect-error-message="connectErrorMessage"
      :connect-saving="connectSaving"
      :can-connect="canConnect"
      @update:token="token = $event"
      @update:base-url="baseUrl = $event"
      @update:organization="organization = $event"
      @submit="connectNew"
      @retry="retryNewConnection"
    />
  </section>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import RadioGroup, { type RadioOption } from '../ui/RadioGroup.vue'
import Button from '../ui/Button.vue'
import ErrorAlert from '../shared/ErrorAlert.vue'
import SourceForgeConnectForm from './SourceForgeConnectForm.vue'
import SourceForgeConnectionFeedback from './SourceForgeConnectionFeedback.vue'
import SourceForgeScopeSummary from './SourceForgeScopeSummary.vue'
import {
  CODE_SOURCE_PROVIDER_IDS,
  terminologyKey,
  type CodeSourceProviderId,
  type OnboardingForgeSourceSelection,
  type SourceConnectedEvent,
  type SourceErrorKind,
} from '../../composables/onboardingSourceSelection'
import { useSourceForgeConnection } from '../../composables/useSourceForgeConnection'
import type { FirstRunGoal } from '../../stores/onboardingFirstRun'

const props = withDefaults(defineProps<{
  goal?: FirstRunGoal
  initialSelection?: OnboardingForgeSourceSelection | null
}>(), {
  goal: 'find_bug',
  initialSelection: null,
})

const emit = defineEmits<{
  (e: 'connected', payload: SourceConnectedEvent | null): void
  (e: 'restore-settled'): void
}>()

const { t } = useI18n()

function connectorNameFor(providerId: CodeSourceProviderId): string {
  const label = t(`components.onboarding.OnboardingSourceStep.providers.${providerId}`)
  return t('components.onboarding.OnboardingSourceStep.connection.connector_name', { provider: label })
}

const {
  provider,
  connectorsLoading,
  connectorsError,
  connectorChoice,
  token,
  baseUrl,
  organization,
  connectSaving,
  connectError,
  roleRefused,
  connectionState,
  connectionError,
  connectedConnector,
  restoreSettled,
  connectionCleanupPending,
  showBaseUrl,
  showOrganization,
  baseUrlPlaceholder,
  jobScopes,
  requiredTokenScopes,
  terminology,
  goalSupported,
  existingForProvider,
  canConnect,
  loadConnectors,
  chooseConnector,
  chooseNewConnection,
  retryConnection,
  retryNewConnection,
  connectNew,
  dispose,
} = useSourceForgeConnection({
  goal: () => props.goal,
  initialSelection: () => props.initialSelection,
  connectorName: connectorNameFor,
})

const providerLabel = computed(() => t(`components.onboarding.OnboardingSourceStep.providers.${provider.value}`))
const goalLabel = computed(() => t(`components.onboarding.FirstRunWizard.goal_${props.goal}_label`))
const connectName = computed(() => connectorNameFor(provider.value))

const repositoryNounLower = computed(() => t(
  `components.onboarding.OnboardingSourceStep.terminology.${terminologyKey(terminology.value.repository, 'repository')}`,
).toLowerCase())
const pullRequestNounLower = computed(() => t(
  `components.onboarding.OnboardingSourceStep.terminology.${terminologyKey(terminology.value.pull_request, 'pull_request')}`,
).toLowerCase())
const reviewNounLower = computed(() => t(
  `components.onboarding.OnboardingSourceStep.terminology.${terminologyKey(terminology.value.review, 'review')}`,
).toLowerCase())

const scopeLabels = computed(() => jobScopes.value.map(scope => scopeLabel(scope)))
const tokenScopesNote = computed(() => t(`components.onboarding.OnboardingSourceStep.token_scopes.${provider.value}_note`))

const providerOptions = computed<RadioOption<CodeSourceProviderId>[]>(() =>
  CODE_SOURCE_PROVIDER_IDS.map(id => ({
    value: id,
    label: t(`components.onboarding.OnboardingSourceStep.providers.${id}`),
    description: t(`components.onboarding.OnboardingSourceStep.providers.${id}_hint`),
    testid: `first-run-wizard-source-provider-${id}`,
  })),
)

const connectorChoiceOptions = computed<RadioOption<string>[]>(() => {
  const existing: RadioOption<string>[] = existingForProvider.value.map(item => ({
    value: `existing:${item.id}`,
    label: t('components.onboarding.OnboardingSourceStep.connection.existing_option', { name: item.name }),
    description: t('components.onboarding.OnboardingSourceStep.connection.existing_option_description', { provider: providerLabel.value }),
    testid: `first-run-wizard-source-connector-${item.id}`,
  }))
  return [
    ...existing,
    {
      value: 'new',
      label: t('components.onboarding.OnboardingSourceStep.connection.new_option', { provider: providerLabel.value }),
      description: t('components.onboarding.OnboardingSourceStep.connection.new_option_description'),
      testid: 'first-run-wizard-source-connector-new',
    },
  ]
})

const showConnectForm = computed(() =>
  !connectorsLoading.value && connectorChoice.value === 'new' && !roleRefused.value && goalSupported.value,
)
const connectErrorMessage = computed(() => (connectError.value ? connectionErrorMessage(connectError.value) : null))
const connectionErrorMessageValue = computed(() =>
  connectionError.value ? connectionErrorMessage(connectionError.value) : null,
)

watch(connectedConnector, next => emit('connected', next))
watch(restoreSettled, () => emit('restore-settled'))

function errorMessage(kind: SourceErrorKind): string {
  return t(`components.onboarding.OnboardingSourceStep.errors.${kind}`)
}

function connectionErrorMessage(kind: SourceErrorKind): string {
  if (kind === 'not_found') return t('components.onboarding.OnboardingSourceStep.connection.not_found')
  return errorMessage(kind)
}

function scopeLabel(scope: string): string {
  return t(`components.onboarding.OnboardingSourceStep.scope.${scope.replace(/\./g, '_')}`, {
    repository: repositoryNounLower.value,
    pullRequest: pullRequestNounLower.value,
    review: reviewNounLower.value,
  })
}

onMounted(() => {
  void loadConnectors()
})

onBeforeUnmount(() => {
  dispose()
})
</script>
