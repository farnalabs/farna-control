<template>
  <Notice
    v-if="!goalSupported"
    variant="warning"
    :icon="false"
    live="polite"
    :title="$t('components.onboarding.OnboardingSourceStep.unsupported.title')"
    :message="$t('components.onboarding.OnboardingSourceStep.unsupported.message', { provider: providerLabel, capabilities: missingCapabilities.join(', ') })"
    data-testid="first-run-wizard-source-unsupported"
  />

  <div
    v-else
    class="space-y-1 rounded-lg border border-border bg-muted/30 px-3 py-2"
    data-testid="first-run-wizard-source-scopes"
  >
    <p class="text-xs font-medium">{{ $t('components.onboarding.OnboardingSourceStep.scope.heading') }}</p>
    <ul class="flex flex-wrap gap-1.5">
      <li
        v-for="label in scopeLabels"
        :key="label"
        class="rounded-full bg-primary/10 px-2 py-0.5 text-xs text-primary-text"
        data-testid="first-run-wizard-source-scope"
      >
        {{ label }}
      </li>
    </ul>
    <p class="text-xs text-muted-foreground">{{ $t('components.onboarding.OnboardingSourceStep.scope.note') }}</p>
  </div>

  <div
    class="space-y-1 rounded-lg border border-border bg-muted/30 px-3 py-2"
    data-testid="first-run-wizard-source-token-scopes"
  >
    <p class="text-xs font-medium">
      {{ $t('components.onboarding.OnboardingSourceStep.token_scopes.heading', { provider: providerLabel }) }}
    </p>
    <ul class="flex flex-wrap gap-1.5">
      <li
        v-for="scope in tokenScopes"
        :key="scope"
        class="rounded-full bg-muted px-2 py-0.5 font-mono text-xs text-foreground"
        data-testid="first-run-wizard-source-token-scope"
      >
        {{ scope }}
      </li>
    </ul>
    <p class="text-xs text-muted-foreground">{{ tokenScopesNote }}</p>
  </div>
</template>

<script setup lang="ts">
import Notice from '../shared/Notice.vue'

defineProps<{
  scopeLabels: readonly string[]
  tokenScopes: readonly string[]
  providerLabel: string
  missingCapabilities: readonly string[]
  goalSupported: boolean
  tokenScopesNote: string
}>()
</script>
