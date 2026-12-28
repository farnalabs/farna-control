<template>
  <section
    class="space-y-2 rounded-lg border p-3"
    :class="rootToneClass"
    :aria-labelledby="headingId"
    :data-runner-state="state"
    data-testid="first-run-wizard-runner-gate"
  >
    <p :id="headingId" class="text-sm font-semibold">
      {{ $t('components.onboarding.FirstRunWizard.runner_gate_title') }}
    </p>
    <p
      aria-live="polite"
      class="text-sm font-medium"
      data-testid="first-run-wizard-runner-gate-status"
    >
      {{ statusText }}
    </p>

    <template v-if="isReady">
      <p class="text-sm">{{ $t('components.onboarding.FirstRunWizard.runner_gate_ready_body') }}</p>
      <router-link
        :to="{ name: 'pipeline-list' }"
        data-testid="first-run-wizard-runner-gate-sandbox-run"
        class="inline-block text-sm text-primary-text underline"
        @click="emit('navigate')"
      >
        {{ $t('components.onboarding.FirstRunWizard.runner_gate_sandbox_run') }}
      </router-link>
    </template>

    <template v-else-if="state === 'not_ready'">
      <p class="text-sm" data-testid="first-run-wizard-runner-gate-reason">
        <span class="font-medium">{{ $t('components.onboarding.FirstRunWizard.runner_gate_reason_label') }}:</span>
        {{ reasonText }}
      </p>
      <p class="text-sm" data-testid="first-run-wizard-runner-gate-fix">
        <span class="font-medium">{{ $t('components.onboarding.FirstRunWizard.runner_gate_fix_label') }}:</span>
        {{ fixText }}
      </p>
    </template>

    <template v-else>
      <p class="text-sm">{{ $t('components.onboarding.FirstRunWizard.runner_gate_unknown_body') }}</p>
    </template>

    <div v-if="!isReady" class="flex flex-wrap items-center gap-3">
      <Button
        type="button"
        variant="secondary"
        size="sm"
        :loading="rechecking"
        data-testid="first-run-wizard-runner-gate-recheck"
        @click="emit('recheck')"
      >
        {{
          rechecking
            ? $t('components.onboarding.FirstRunWizard.runner_gate_rechecking')
            : $t('components.onboarding.FirstRunWizard.runner_gate_recheck')
        }}
      </Button>
      <router-link
        v-if="isAdmin"
        :to="{ name: 'admin-runners-profiles' }"
        data-testid="first-run-wizard-runner-gate-runners-link"
        class="text-sm text-primary-text underline"
        @click="emit('navigate')"
      >
        {{ $t('components.onboarding.FirstRunWizard.runner_gate_open_runners') }}
      </router-link>
    </div>

    <div
      v-if="!isAdmin && !isReady"
      class="space-y-2 pt-1"
      data-testid="first-run-wizard-runner-gate-ask-admin"
    >
      <p class="text-sm font-medium">
        {{ $t('components.onboarding.FirstRunWizard.runner_gate_ask_admin_title') }}
      </p>
      <p class="text-sm">{{ $t('components.onboarding.FirstRunWizard.runner_gate_ask_admin_body') }}</p>
      <p
        class="rounded-md bg-background/60 p-2 text-sm"
        data-testid="first-run-wizard-runner-gate-request-message"
      >
        {{ requestMessage }}
      </p>
      <div class="flex flex-wrap items-center gap-3">
        <Button
          type="button"
          variant="secondary"
          size="sm"
          data-testid="first-run-wizard-runner-gate-copy-request"
          @click="copyRequest"
        >
          {{ $t('components.onboarding.FirstRunWizard.runner_gate_copy_request') }}
        </Button>
        <output
          aria-live="polite"
          class="text-sm text-muted-foreground"
          data-testid="first-run-wizard-runner-gate-copy-status"
        >{{ copyStatus }}</output>
      </div>
    </div>
  </section>
</template>

<script setup lang="ts">
import { computed, ref, useId, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import type { components } from '@/lib/api/client'
import Button from '../ui/Button.vue'
import { useCurrentUser } from '../../composables/useCurrentUser'

type RunnerReadiness = components['schemas']['RunnerReadiness']

const props = withDefaults(defineProps<{
  runnerReadiness?: RunnerReadiness | null
  rechecking?: boolean
}>(), {
  runnerReadiness: null,
  rechecking: false,
})

const emit = defineEmits<{
  (e: 'recheck'): void
  (e: 'navigate'): void
}>()

const { t } = useI18n()
const { orgRole } = useCurrentUser()
const headingId = useId()

const state = computed<'ready' | 'not_ready' | 'unknown'>(() => {
  const readiness = props.runnerReadiness
  if (!readiness) return 'unknown'
  if (readiness.state === 'ready') return 'ready'
  if (readiness.state === 'not_ready') return 'not_ready'
  return 'unknown'
})

const isReady = computed(() => state.value === 'ready')
const isAdmin = computed(() => orgRole.value === 'admin')

const rootToneClass = computed(() => {
  if (state.value === 'ready') return 'border-success/40 bg-success/10'
  if (state.value === 'not_ready') return 'border-warning/40 bg-warning/10'
  return 'border-border bg-muted/40'
})

const statusText = computed(() => {
  if (state.value === 'ready') {
    const runner = props.runnerReadiness?.runner
    return runner
      ? t('components.onboarding.FirstRunWizard.runner_gate_ready_status_named', { runner })
      : t('components.onboarding.FirstRunWizard.runner_gate_ready_status')
  }
  if (state.value === 'not_ready') {
    return t('components.onboarding.FirstRunWizard.runner_gate_not_ready_status')
  }
  return t('components.onboarding.FirstRunWizard.runner_gate_unknown_status')
})

const reasonText = computed(() =>
  props.runnerReadiness?.reason || t('components.onboarding.FirstRunWizard.runner_gate_not_ready_reason'),
)

const fixText = computed(() =>
  props.runnerReadiness?.fix || t('components.onboarding.FirstRunWizard.runner_gate_not_ready_fix'),
)

const requestDetail = computed(() => {
  if (state.value === 'not_ready') {
    return `${reasonText.value} ${fixText.value}`
  }
  return t('components.onboarding.FirstRunWizard.runner_gate_unknown_body')
})

const requestMessage = computed(() =>
  t('components.onboarding.FirstRunWizard.runner_gate_request', { detail: requestDetail.value }),
)

const copyStatus = ref('')

async function copyRequest(): Promise<void> {
  copyStatus.value = ''
  try {
    await navigator.clipboard.writeText(requestMessage.value)
    copyStatus.value = t('components.onboarding.FirstRunWizard.runner_gate_copied')
  } catch {
    copyStatus.value = t('components.onboarding.FirstRunWizard.runner_gate_copy_failed')
  }
}

watch(state, () => {
  copyStatus.value = ''
})
</script>
