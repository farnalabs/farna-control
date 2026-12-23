<template>
  <section class="space-y-5" :aria-labelledby="headingId" data-testid="first-run-wizard-goal-step">
    <div class="space-y-2">
      <h2
        :id="headingId"
        ref="headingRef"
        tabindex="-1"
        class="text-xl font-semibold outline-none"
        data-testid="first-run-wizard-goal-heading"
      >
        {{ $t('components.onboarding.FirstRunWizard.goal_title') }}
      </h2>
      <p class="text-sm text-muted-foreground" data-testid="first-run-wizard-goal-supporting-line">
        {{ $t('components.onboarding.FirstRunWizard.goal_supporting_line') }}
      </p>
      <p class="rounded-lg border border-border bg-muted/30 px-3 py-2 text-sm" data-testid="first-run-wizard-goal-rule">
        {{ $t('components.onboarding.FirstRunWizard.goal_rule') }}
      </p>
      <p class="text-xs text-muted-foreground" data-testid="first-run-wizard-goal-trust-line">
        {{ $t('components.onboarding.FirstRunWizard.goal_trust_line') }}
      </p>
    </div>

    <fieldset class="space-y-3" data-testid="first-run-wizard-goal-fieldset">
      <legend :id="legendId" class="sr-only">{{ $t('components.onboarding.FirstRunWizard.goal_legend') }}</legend>
      <RadioGroup
        v-if="visibleGoals.length > 0"
        v-model="selectedGoal"
        name="first-run-wizard-goal"
        :options="radioOptions"
        :aria-labelledby="legendId"
        class="grid gap-3 sm:grid-cols-3"
        data-testid="first-run-wizard-goal-options"
        option-class="relative flex min-h-11 cursor-pointer flex-col gap-1 rounded-xl border border-border bg-card p-4 pr-10 text-left transition-colors focus-within:ring-2 focus-within:ring-ring hover:border-primary/60"
        selected-class="border-primary bg-primary/5 ring-1 ring-primary"
        control-class="absolute right-4 top-4 h-4 w-4 accent-primary"
        label-class="text-base font-semibold"
        description-class="whitespace-pre-line text-sm text-muted-foreground"
      />
      <p v-if="visibleGoals.length === 0" class="text-sm text-muted-foreground" data-testid="first-run-wizard-goal-unavailable">
        {{ $t('components.onboarding.FirstRunWizard.goal_unavailable') }}
      </p>
      <p v-else-if="hiddenGoals.length > 0" class="text-sm text-muted-foreground" data-testid="first-run-wizard-goal-hidden-reason">
        {{ $t('components.onboarding.FirstRunWizard.goal_hidden_reason') }}
      </p>
    </fieldset>

    <Button
      type="button"
      :disabled="!selectedGoal"
      data-testid="first-run-wizard-goal-continue"
      @click="continueWithGoal"
    >
      {{ $t('components.onboarding.FirstRunWizard.goal_continue') }}
    </Button>
  </section>
</template>

<script setup lang="ts">
import { computed, nextTick, onMounted, ref, useId, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import Button from '../ui/Button.vue'
import RadioGroup, { type RadioOption } from '../ui/RadioGroup.vue'
import {
  FIRST_RUN_GOAL_ORDER,
  normalizeRunnableGoals,
  resolveFirstRunGoalSelection,
  type FirstRunGoal,
} from '../../stores/onboardingFirstRun'

const props = withDefaults(defineProps<{
  /** Goals whose follow-on step and job are runnable in the shipped UI. */
  runnableGoals?: FirstRunGoal[]
  /** The goal to mark as Recommended; the caller decides when it qualifies. */
  recommendedGoal?: FirstRunGoal | null
  /** The flow-state goal to restore, when it is still runnable. */
  initialGoal?: FirstRunGoal | null
}>(), {
  runnableGoals: () => [],
  recommendedGoal: null,
  initialGoal: null,
})

const emit = defineEmits<{
  (e: 'continue', goal: FirstRunGoal): void
}>()

const { t } = useI18n()
const headingId = useId()
const legendId = useId()
const headingRef = ref<HTMLElement | null>(null)

const visibleGoals = computed(() => normalizeRunnableGoals(props.runnableGoals))
const hiddenGoals = computed(() => FIRST_RUN_GOAL_ORDER.filter(goal => !visibleGoals.value.includes(goal)))

const selectedGoal = ref<FirstRunGoal | null>(resolveFirstRunGoalSelection(visibleGoals.value, props.initialGoal))

const radioOptions = computed<RadioOption<FirstRunGoal>[]>(() => visibleGoals.value.map(goal => {
  const label = t(`components.onboarding.FirstRunWizard.goal_${goal}_label`)
  const description = t(`components.onboarding.FirstRunWizard.goal_${goal}_description`)
  const requirement = t(`components.onboarding.FirstRunWizard.goal_${goal}_requirement`)
  const recommended = props.recommendedGoal === goal
  return {
    value: goal,
    label: recommended ? `${label} (${t('components.onboarding.FirstRunWizard.goal_recommended')})` : label,
    description: `${description}\n${requirement}`,
    testid: `first-run-wizard-goal-${goal}`,
  }
}))

watch(visibleGoals, goals => {
  selectedGoal.value = resolveFirstRunGoalSelection(goals, selectedGoal.value ?? props.initialGoal)
})

watch(() => props.initialGoal, goal => {
  selectedGoal.value = resolveFirstRunGoalSelection(visibleGoals.value, goal)
})

function focusHeading(): void {
  headingRef.value?.focus()
}

function continueWithGoal(): void {
  const goal = selectedGoal.value
  if (goal && visibleGoals.value.includes(goal)) emit('continue', goal)
}

onMounted(async () => {
  await nextTick()
  focusHeading()
})

defineExpose({ focusHeading })
</script>

<style>
@media (prefers-reduced-motion: reduce) {
  [data-testid="first-run-wizard-goal-step"],
  [data-testid="first-run-wizard-goal-step"] * {
    animation: none !important;
    transition: none !important;
    scroll-behavior: auto !important;
  }
}
</style>
