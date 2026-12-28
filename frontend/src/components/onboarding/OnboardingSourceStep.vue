<template>
  <section class="space-y-3" aria-labelledby="first-run-wizard-source-heading" data-testid="first-run-wizard-source-step">
    <div class="space-y-1">
      <h3 id="first-run-wizard-source-heading" class="text-sm font-semibold">
        {{ $t('components.onboarding.OnboardingSourceStep.heading') }}
      </h3>
      <p class="text-xs text-muted-foreground">{{ $t('components.onboarding.OnboardingSourceStep.help') }}</p>
    </div>

    <fieldset class="space-y-2">
      <legend class="text-sm font-medium">{{ $t('components.onboarding.OnboardingSourceStep.kind_label') }}</legend>
      <RadioGroup
        v-model="sourceKind"
        :options="kindOptions"
        :aria-label="$t('components.onboarding.OnboardingSourceStep.kind_label')"
        class="grid gap-2 sm:grid-cols-2"
        data-testid="first-run-wizard-source-kind"
        option-class="flex min-h-11 cursor-pointer flex-col gap-1 rounded-lg border border-border bg-card p-3 text-left text-sm transition-colors focus-within:ring-2 focus-within:ring-ring motion-reduce:transition-none"
        selected-class="border-primary bg-primary/5 ring-1 ring-primary"
        control-class="accent-primary"
        label-class="font-medium"
        description-class="text-xs text-muted-foreground"
      />
    </fieldset>

    <template v-if="sourceKind === 'forge'">
      <SourceForgeConnection
        :goal="goal"
        :initial-selection="initialForgeSelection"
        @connected="handleConnected"
        @restore-settled="settleRestore"
      />
      <SourceForgeTargetPicker
        v-if="connected && connectedGoalSupported"
        :key="connected.connectorId"
        :connector-id="connected.connectorId"
        :provider="connected.provider"
        :goal="goal"
        :initial-target="initialTargetForConnector(connected.connectorId)"
        :terminology="connected.terminology"
        :capabilities="connected.capabilities"
        @update:value="forgeTarget = $event"
      />
    </template>

    <SourceLocalWorkspace
      v-else
      :initial-selection="initialLocalSelection"
      @update:value="localValue = $event"
      @restore-settled="settleRestore"
    />
  </section>
</template>

<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import RadioGroup, { type RadioOption } from '../ui/RadioGroup.vue'
import SourceForgeConnection from './SourceForgeConnection.vue'
import SourceForgeTargetPicker from './SourceForgeTargetPicker.vue'
import SourceLocalWorkspace from './SourceLocalWorkspace.vue'
import {
  goalSupportedByCapabilities,
  goalUsesPullRequest,
  isForgeSelectionComplete,
  isLocalSelectionComplete,
  type OnboardingForgeSourceSelection,
  type OnboardingLocalSourceSelection,
  type OnboardingSourceSelection,
  type SourceConnectedEvent,
  type SourceForgeTarget,
} from '../../composables/onboardingSourceSelection'
import type { FirstRunGoal } from '../../stores/onboardingFirstRun'

const props = withDefaults(defineProps<{
  goal?: FirstRunGoal
  initialSelection?: OnboardingSourceSelection | null
}>(), {
  goal: 'find_bug',
  initialSelection: null,
})

const emit = defineEmits<{
  (e: 'update:selection', value: OnboardingSourceSelection | null): void
  (e: 'update:ready', value: boolean): void
}>()

const { t } = useI18n()

type SourceKind = 'forge' | 'local'

// Captured at setup: a binding parent writes an emitted null back into
// `initialSelection`, so the restore source must not be read from props after
// mount. Restored owner/repository/ref/PR survive that write-back and a
// remount (the Change setup path).
const restoredSelection = props.initialSelection

const sourceKind = ref<SourceKind>(restoredSelection?.kind === 'local' ? 'local' : 'forge')
const connected = ref<SourceConnectedEvent | null>(null)
const forgeTarget = ref<SourceForgeTarget | null>(null)
const localValue = ref<OnboardingLocalSourceSelection | null>(null)
// A restored selection is pending until its connector/folder is re-verified.
// Do not emit update:selection(null) while pending: that would wipe the
// parent's stored selection before the async restore can complete.
const restorePending = ref(restoredSelection !== null)

const kindOptions = computed<RadioOption<SourceKind>[]>(() => [
  {
    value: 'forge',
    label: t('components.onboarding.OnboardingSourceStep.kind_forge_label'),
    description: t('components.onboarding.OnboardingSourceStep.kind_forge_description'),
    testid: 'first-run-wizard-source-kind-forge',
  },
  {
    value: 'local',
    label: t('components.onboarding.OnboardingSourceStep.kind_local_label'),
    description: t('components.onboarding.OnboardingSourceStep.kind_local_description'),
    testid: 'first-run-wizard-source-kind-local',
  },
])

const initialForgeSelection: OnboardingForgeSourceSelection | null =
  restoredSelection?.kind === 'forge' ? restoredSelection : null
const initialLocalSelection: OnboardingLocalSourceSelection | null =
  restoredSelection?.kind === 'local' ? restoredSelection : null

const connectedGoalSupported = computed(() => {
  const current = connected.value
  return current !== null && goalSupportedByCapabilities(current.capabilities, props.goal)
})

function initialTargetForConnector(connectorId: string): SourceForgeTarget | null {
  const initial = restoredSelection
  if (!initial || initial.kind !== 'forge' || initial.connectorId !== connectorId) return null
  return {
    owner: initial.owner,
    repository: initial.repository,
    ref: initial.ref,
    pullRequestNumber: initial.pullRequestNumber,
  }
}

const selection = computed<OnboardingSourceSelection | null>(() => {
  if (sourceKind.value === 'local') {
    return isLocalSelectionComplete(localValue.value) ? localValue.value : null
  }
  const connection = connected.value
  const target = forgeTarget.value
  if (!connection || !target) return null
  if (!goalSupportedByCapabilities(connection.capabilities, props.goal)) return null
  const candidate: OnboardingForgeSourceSelection = {
    kind: 'forge',
    connectorId: connection.connectorId,
    provider: connection.provider,
    connectorTypeId: connection.provider,
    repository: target.repository,
    owner: target.owner,
    ref: target.ref,
    pullRequestNumber: goalUsesPullRequest(props.goal) ? target.pullRequestNumber : null,
  }
  return isForgeSelectionComplete(candidate, props.goal) ? candidate : null
})

function settleRestore(): void {
  if (!restorePending.value) return
  restorePending.value = false
  if (selection.value === null) {
    emit('update:selection', null)
    emit('update:ready', false)
  }
}

watch(
  selection,
  next => {
    if (next !== null) {
      restorePending.value = false
      emit('update:selection', next)
      emit('update:ready', true)
      return
    }
    if (restorePending.value) {
      emit('update:ready', false)
      return
    }
    emit('update:selection', null)
    emit('update:ready', false)
  },
  { immediate: true },
)

function handleConnected(payload: SourceConnectedEvent | null): void {
  const previousId = connected.value?.connectorId ?? null
  connected.value = payload
  if (payload === null || payload.connectorId !== previousId) {
    forgeTarget.value = null
  }
}

watch(sourceKind, (kind) => {
  if (kind === 'local') {
    connected.value = null
    forgeTarget.value = null
  } else {
    localValue.value = null
  }
  settleRestore()
})
</script>

<style>
@media (prefers-reduced-motion: reduce) {
  [data-testid="first-run-wizard-source-step"],
  [data-testid="first-run-wizard-source-step"] * {
    animation: none !important;
    transition: none !important;
    scroll-behavior: auto !important;
  }
}
</style>
