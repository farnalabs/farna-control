<template>
  <p
    v-if="state === 'testing'"
    class="text-sm text-muted-foreground"
    aria-live="polite"
    data-testid="first-run-wizard-source-connection-testing"
  >
    {{ $t('components.onboarding.OnboardingSourceStep.connection.testing') }}
  </p>

  <ErrorAlert
    v-else-if="state === 'error' && errorMessage"
    :message="errorMessage"
    :on-retry="handleRetry"
    :retryable="!busy"
    retry-test-id="first-run-wizard-source-connection-retry"
    compact
    data-testid="first-run-wizard-source-connection-error"
  >
    <template #actions>
      <Button
        v-if="!busy"
        type="button"
        variant="plain"
        size="sm"
        class="min-h-11"
        data-testid="first-run-wizard-source-connection-change"
        @click="$emit('change')"
      >
        {{ $t('components.onboarding.OnboardingSourceStep.connection.choose_another') }}
      </Button>
    </template>
  </ErrorAlert>

  <Notice
    v-else-if="state === 'connected' && connectedName"
    variant="success"
    :icon="false"
    live="polite"
    padding="sm"
    data-testid="first-run-wizard-source-connection-ok"
  >
    {{ $t('components.onboarding.OnboardingSourceStep.connection.connected', { name: connectedName, provider: providerLabel }) }}
  </Notice>
</template>

<script setup lang="ts">
import Button from '../ui/Button.vue'
import ErrorAlert from '../shared/ErrorAlert.vue'
import Notice from '../shared/Notice.vue'

defineProps<{
  state: 'idle' | 'testing' | 'connected' | 'error'
  errorMessage: string | null
  connectedName: string | null
  providerLabel: string
  busy?: boolean
}>()

const emit = defineEmits<{
  (e: 'retry'): void
  (e: 'change'): void
}>()

function handleRetry(): void {
  emit('retry')
}
</script>
