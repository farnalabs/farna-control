export type DetectionOnlyOutputRecord = {
  id?: unknown
  source_kind?: unknown
  source_name?: unknown
  output?: unknown
  summary?: unknown
  author?: unknown
}

export const DETECTION_ONLY_SOURCE_KIND_KEYS: Record<string, string> = {
  in_harness_hook: 'components.RunDetectionOnlyOutputs.source_in_harness_hook',
  projected_rule_file: 'components.RunDetectionOnlyOutputs.source_projected_rule_file',
}

export const DETECTION_ONLY_SOURCE_UNKNOWN_KEY = 'components.RunDetectionOnlyOutputs.source_unknown'

export function detectionOnlyOutputSummary(output: DetectionOnlyOutputRecord): string {
  if (typeof output.summary === 'string' && output.summary) return output.summary
  return JSON.stringify(output.output ?? {})
}

export function detectionOnlyRowKey(output: DetectionOnlyOutputRecord, index: number): string {
  if (typeof output.id === 'string') return output.id
  const sourceName = typeof output.source_name === 'string' ? output.source_name : 'output'
  return `${sourceName}-${index}`
}
