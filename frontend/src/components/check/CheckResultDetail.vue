<template>
  <div
    class="check-result-detail flex flex-col gap-1 rounded bg-muted px-1.5 py-1 text-[10px] tabular-nums"
    :data-confidence-kind="result.confidence_kind ?? 'none'"
  >
    <div class="flex flex-wrap items-center gap-1">
      <span
        class="check-result-outcome font-medium"
        :class="outcomeClass"
      >{{ outcomeLabel }}</span>
      <span v-if="result.node_id" class="check-result-node font-mono text-muted-foreground">{{ result.node_id }}:</span>
      <span v-if="result.score !== null && result.score !== undefined" class="check-result-aggregate">
        {{ Number(result.score).toFixed(2) }}
      </span>
      <span v-if="result.escalated" class="check-result-escalated rounded border border-warning px-1 py-0.5 text-warning-text">
        {{ $t('views.checkResult.escalated') }}
      </span>
      <span
        v-if="result.cascade_heuristic_label"
        class="check-result-heuristic rounded border border-warning px-1 py-0.5 text-warning-text"
      >
        {{ result.cascade_heuristic_label }}
      </span>
      <span v-if="result.vetoed" class="check-result-vetoed rounded border border-destructive px-1 py-0.5 text-destructive">
        {{ $t('views.checkResult.vetoed') }}
      </span>
      <span
        v-if="result.confidence_label"
        class="check-result-confidence rounded border px-1 py-0.5"
        :class="kindClass(result.confidence_kind)"
      >
        {{ result.confidence_label }}<template v-if="result.confidence !== null && result.confidence !== undefined"> {{ (Number(result.confidence) * 100).toFixed(0) }}%</template>
      </span>
      <span v-if="result.judge_display" class="check-result-judge text-muted-foreground">{{ result.judge_display }}</span>
    </div>

    <p v-if="result.detail" class="check-result-detail-text text-muted-foreground">{{ result.detail }}</p>

    <div v-if="questions.length > 0" class="check-result-questions flex flex-col gap-0.5">
      <div class="font-medium text-muted-foreground">{{ $t('views.checkResult.questions') }}</div>
      <div
        v-for="q in questions"
        :key="q.question_id ?? 'question'"
        class="check-result-question flex flex-wrap items-center gap-1"
      >
        <span class="font-mono">{{ q.question_id }}</span>
        <span v-if="q.answer !== null && q.answer !== undefined" class="check-result-answer">{{ q.answer }}</span>
        <span v-if="q.vetoed" class="check-result-question-veto text-destructive">{{ $t('views.checkResult.vetoed') }}</span>
        <span v-if="q.pass_confidence !== null && q.pass_confidence !== undefined" class="check-result-question-confidence">
          {{ Number(q.pass_confidence).toFixed(2) }}
        </span>
        <span v-if="q.probabilities" class="check-result-distribution flex flex-wrap gap-1">
          <span
            v-for="(probability, key) in q.probabilities"
            :key="key"
            class="check-result-distribution-entry rounded bg-background px-1"
          >{{ key }}: {{ Number(probability).toFixed(2) }}</span>
        </span>
      </div>
    </div>

    <div v-if="rungs.length > 0" class="check-result-rungs flex flex-col gap-0.5">
      <div
        v-for="(rung, index) in rungs"
        :key="rung.rung ?? index"
        class="check-result-rung flex flex-wrap items-center gap-1"
        :class="kindClass(rung.confidence_kind)"
        :data-confidence-kind="rung.confidence_kind ?? 'none'"
      >
        <span class="font-medium">{{ $t('views.checkResult.rung', { rung: (rung.rung ?? index) + 1 }) }}</span>
        <span v-if="rung.outcome" class="check-result-rung-outcome">{{ outcomeText(rung.outcome) }}</span>
        <span v-if="rung.judge_display" class="check-result-judge text-muted-foreground">{{ rung.judge_display }}</span>
        <span
          v-if="rung.confidence_label"
          class="check-result-confidence rounded border px-1 py-0.5"
          :class="kindClass(rung.confidence_kind)"
        >
          {{ rung.confidence_label }}<template v-if="rung.confidence !== null && rung.confidence !== undefined"> {{ (Number(rung.confidence) * 100).toFixed(0) }}%</template>
        </span>
      </div>
    </div>

    <div v-if="result.cost_applicable && result.cost_label" class="check-result-cost text-muted-foreground">
      {{ result.cost_label }}<template v-if="result.cost_available && result.estimated_cost_usd !== null && result.estimated_cost_usd !== undefined"> {{ formatMoney(Number(result.estimated_cost_usd), currencyCode, 6) }}</template>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { useI18n } from 'vue-i18n'
import { formatMoney } from '../../lib/money'
import type { CheckCascadeRungResult, CheckQuestionResult, VariantBatchRunCheck } from '../../lib/api/variantBatches'

const props = defineProps<{
  result: VariantBatchRunCheck
  currencyCode?: string | null
}>()

const { t } = useI18n()

const outcome = computed(() => props.result.outcome ?? (props.result.passed ? 'pass' : 'fail'))

function outcomeText(value: string): string {
  if (value === 'error') return t('views.checkResult.error')
  if (value === 'pass') return t('views.checkResult.pass')
  if (value === 'fail') return t('views.checkResult.fail')
  return value
}

const outcomeLabel = computed(() => outcomeText(outcome.value))

const outcomeClass = computed(() => {
  if (outcome.value === 'error') return 'text-warning-text'
  if (outcome.value === 'pass') return 'text-success-text'
  return 'text-destructive'
})

const questions = computed<CheckQuestionResult[]>(() => props.result.questions ?? [])
const rungs = computed<CheckCascadeRungResult[]>(() => props.result.rungs ?? [])

// Different confidence provenance kinds are visually separated and never share
// one scale. The display label itself is composed by the server (ADR 066 §0).
function kindClass(kind: string | null | undefined): string {
  if (kind === 'vendor_claimed_calibrated') return 'border-success-text/60 bg-success-text/5'
  if (kind === 'model_self_reported') return 'border-warning-text/60 bg-warning-text/5'
  return 'border-muted-foreground/40 bg-muted'
}
</script>
