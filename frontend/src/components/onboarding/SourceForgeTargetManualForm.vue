<template>
  <div v-if="ownerRequired" class="space-y-1">
    <label :for="`${idPrefix}-manual-owner`" class="block text-sm font-medium">{{ ownerNoun }}</label>
    <Input
      :id="`${idPrefix}-manual-owner`"
      :model-value="owner"
      type="text"
      class="w-full min-h-11 rounded-lg border border-input bg-background px-3 py-2 text-sm"
      :placeholder="$t('components.onboarding.OnboardingSourceStep.picker.owner_placeholder', { noun: ownerNoun.toLowerCase() })"
      data-testid="first-run-wizard-source-manual-owner"
      @update:model-value="$emit('update:owner', String($event))"
    />
  </div>
  <div class="space-y-1">
    <label :for="`${idPrefix}-manual-repository`" class="block text-sm font-medium">{{ repositoryNoun }}</label>
    <Input
      :id="`${idPrefix}-manual-repository`"
      :model-value="repository"
      type="text"
      class="w-full min-h-11 rounded-lg border border-input bg-background px-3 py-2 text-sm"
      :placeholder="$t('components.onboarding.OnboardingSourceStep.picker.repository_placeholder', { repository: repositoryNounLower })"
      data-testid="first-run-wizard-source-manual-repository"
      @update:model-value="$emit('update:repository', String($event))"
    />
  </div>
  <div class="space-y-1">
    <label :for="`${idPrefix}-manual-ref`" class="block text-sm font-medium">
      {{ $t('components.onboarding.OnboardingSourceStep.picker.ref_label') }}
    </label>
    <Input
      :id="`${idPrefix}-manual-ref`"
      :model-value="branchRef"
      type="text"
      class="w-full min-h-11 rounded-lg border border-input bg-background px-3 py-2 text-sm"
      :placeholder="$t('components.onboarding.OnboardingSourceStep.picker.ref_placeholder')"
      data-testid="first-run-wizard-source-manual-ref"
      @update:model-value="$emit('update:branchRef', String($event))"
    />
  </div>
  <div v-if="usesPullRequest" class="space-y-1">
    <label :for="`${idPrefix}-manual-pr`" class="block text-sm font-medium">
      {{ $t('components.onboarding.OnboardingSourceStep.picker.pull_request_number_label', { pullRequest: pullRequestNoun }) }}
    </label>
    <Input
      :id="`${idPrefix}-manual-pr`"
      :model-value="pullRequestNumber"
      type="text"
      inputmode="numeric"
      class="w-full min-h-11 rounded-lg border border-input bg-background px-3 py-2 text-sm"
      :placeholder="$t('components.onboarding.OnboardingSourceStep.picker.pull_request_number_placeholder')"
      data-testid="first-run-wizard-source-manual-pr"
      @update:model-value="$emit('update:pullRequestNumber', String($event))"
    />
  </div>
</template>

<script setup lang="ts">
import Input from '../ui/Input.vue'

defineProps<{
  idPrefix: string
  ownerRequired: boolean
  ownerNoun: string
  repositoryNoun: string
  repositoryNounLower: string
  pullRequestNoun: string
  usesPullRequest: boolean
  owner: string
  repository: string
  branchRef: string
  pullRequestNumber: string
}>()

defineEmits<{
  (e: 'update:owner', value: string): void
  (e: 'update:repository', value: string): void
  (e: 'update:branchRef', value: string): void
  (e: 'update:pullRequestNumber', value: string): void
}>()
</script>
