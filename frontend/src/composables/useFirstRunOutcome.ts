import { computed } from 'vue'
import type { components } from '../lib/api/client'
import { formatDateLogTimestamp, toDate } from '../lib/formatDate'

type RunRecord = components['schemas']['RunResponse']
type RunIo = components['schemas']['RunIOResponse']
type RunAuditEntry = components['schemas']['RunLogEntryModel']
type RunCheckResult = components['schemas']['RunCheckResultResponse']

function textFromValue(value: unknown): string {
  if (typeof value === 'string') return value.trim()
  if (value && typeof value === 'object') {
    const record = value as Record<string, unknown>
    for (const key of ['output', 'text', 'result', 'message']) {
      const candidate = record[key]
      if (typeof candidate === 'string' && candidate.trim()) return candidate.trim()
    }
    try {
      return JSON.stringify(value)
    } catch {
      return ''
    }
  }
  return ''
}

function trimTrailingFractionalZeros(fixed: string): string {
  let end = fixed.length
  while (end > 0 && fixed[end - 1] === '0') end -= 1
  if (end > 0 && fixed[end - 1] === '.') end -= 1
  return fixed.slice(0, end)
}

export function formatAuditTime(value: string): string {
  return toDate(value) ? formatDateLogTimestamp(value) : value
}

export function useFirstRunOutcome(
  runRecord: () => RunRecord | null,
  runIo: () => RunIo | null,
  runAudit: () => RunAuditEntry[] | null,
  runChecks: () => RunCheckResult[] | null,
) {
  const costUsd = computed<number | null>(() => {
    const record = runRecord()
    if (!record) return null
    for (const raw of [record.total_cost_usd, record.aggregate_cost_usd]) {
      if (raw === null || raw === undefined || raw === '') continue
      const parsed = Number(raw)
      if (Number.isFinite(parsed) && parsed > 0) return parsed
    }
    return null
  })

  const costText = computed<string>(() => {
    const value = costUsd.value
    if (value === null) return ''
    return `$${trimTrailingFractionalZeros(value.toFixed(6))}`
  })

  const tokenCount = computed<number | null>(() => {
    const usage = runRecord()?.token_consumption as { total_tokens?: unknown } | null | undefined
    const total = usage?.total_tokens
    return typeof total === 'number' && total > 0 ? total : null
  })

  const hasUsage = computed(() => costUsd.value !== null || tokenCount.value !== null)

  const resultPreview = computed<string>(() => {
    const outputs = runIo()?.outputs_json
    if (!outputs) return ''
    for (const entry of Object.values(outputs)) {
      const text = textFromValue(entry)
      if (text) return text.length > 1600 ? `${text.slice(0, 1600)}…` : text
    }
    return ''
  })

  const guardrailEntries = computed<Array<[string, number]>>(() => {
    const summary = runRecord()?.guardrail_summary
    if (!summary) return []
    return Object.entries(summary).filter(([, count]) => typeof count === 'number')
  })

  const auditEntries = computed<RunAuditEntry[]>(() => runAudit() ?? [])
  const checkResults = computed<RunCheckResult[]>(() => runChecks() ?? [])

  return {
    costUsd,
    costText,
    tokenCount,
    hasUsage,
    resultPreview,
    guardrailEntries,
    auditEntries,
    checkResults,
  }
}
