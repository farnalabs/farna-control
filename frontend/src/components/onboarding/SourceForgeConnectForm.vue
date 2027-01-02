<template>
  <form
    class="space-y-3"
    data-testid="first-run-wizard-source-connect-form"
    @submit.prevent="$emit('submit')"
  >
    <div class="space-y-1">
      <label for="first-run-wizard-source-token" class="block text-sm font-medium">
        {{ $t('components.onboarding.OnboardingSourceStep.connection.token_label', { provider: providerLabel }) }}
      </label>
      <Input
        id="first-run-wizard-source-token"
        :model-value="token"
        type="password"
        autocomplete="off"
        class="w-full min-h-11 rounded-lg border border-input bg-background px-3 py-2 text-sm"
        aria-describedby="first-run-wizard-source-token-help"
        :placeholder="$t('components.onboarding.OnboardingSourceStep.connection.token_placeholder')"
        data-testid="first-run-wizard-source-token"
        @update:model-value="$emit('update:token', String($event))"
      />
      <p id="first-run-wizard-source-token-help" class="text-xs text-muted-foreground">
        {{ $t('components.onboarding.OnboardingSourceStep.connection.token_help') }}
      </p>
    </div>

    <div v-if="showBaseUrl" class="space-y-1">
      <label for="first-run-wizard-source-base-url" class="block text-sm font-medium">
        {{ $t('components.onboarding.OnboardingSourceStep.connection.base_url_label') }}
      </label>
      <Input
        id="first-run-wizard-source-base-url"
        :model-value="baseUrl"
        type="url"
        inputmode="url"
        class="w-full min-h-11 rounded-lg border border-input bg-background px-3 py-2 text-sm"
        :placeholder="baseUrlPlaceholder"
        data-testid="first-run-wizard-source-base-url"
        @update:model-value="$emit('update:baseUrl', String($event))"
      />
      <p class="text-xs text-muted-foreground">{{ $t('components.onboarding.OnboardingSourceStep.connection.base_url_help') }}</p>
    </div>

    <div v-if="showOrganization" class="space-y-1">
      <label for="first-run-wizard-source-organization" class="block text-sm font-medium">
        {{ $t('components.onboarding.OnboardingSourceStep.connection.organization_label') }}
      </label>
      <Input
        id="first-run-wizard-source-organization"
        :model-value="organization"
        type="text"
        class="w-full min-h-11 rounded-lg border border-input bg-background px-3 py-2 text-sm"
        :placeholder="$t('components.onboarding.OnboardingSourceStep.connection.organization_placeholder')"
        data-testid="first-run-wizard-source-organization"
        @update:model-value="$emit('update:organization', String($event))"
      />
    </div>

    <Notice
      variant="info"
      :icon="false"
      padding="sm"
      data-testid="first-run-wizard-source-org-disclosure"
    >
      {{ $t('components.onboarding.OnboardingSourceStep.connection.org_disclosure', { name: connectName }) }}
    </Notice>

    <ErrorAlert
      v-if="connectErrorMessage"
      :message="connectErrorMessage"
      :on-retry="handleRetry"
      retry-test-id="first-run-wizard-source-connect-retry"
      compact
      data-testid="first-run-wizard-source-connect-error"
    />

    <Button
      type="submit"
      :disabled="!canConnect"
      :loading="connectSaving"
      class="min-h-11"
      data-testid="first-run-wizard-source-connect"
    >
      {{ connectSaving ? $t('components.onboarding.OnboardingSourceStep.connection.connecting') : $t('components.onboarding.OnboardingSourceStep.connection.connect') }}
    </Button>
  </form>
</template>

<script setup lang="ts">
import Input from '../ui/Input.vue'
import Button from '../ui/Button.vue'
import ErrorAlert from '../shared/ErrorAlert.vue'
import Notice from '../shared/Notice.vue'

defineProps<{
  providerLabel: string
  token: string
  baseUrl: string
  organization: string
  showBaseUrl: boolean
  showOrganization: boolean
  baseUrlPlaceholder: string
  connectName: string
  connectErrorMessage: string | null
  connectSaving: boolean
  canConnect: boolean
}>()

const emit = defineEmits<{
  (e: 'update:token', value: string): void
  (e: 'update:baseUrl', value: string): void
  (e: 'update:organization', value: string): void
  (e: 'submit'): void
  (e: 'retry'): void
}>()

function handleRetry(): void {
  emit('retry')
}
</script>
