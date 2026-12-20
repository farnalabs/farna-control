import { isPlainRecord } from './pipelineEditorTypes'
import type { EditorEdge, EditorNode } from './pipelineEditorTypes'

export const HISTORIC_SECRET_FIELDS = [
  'env_vars',
  'context_files',
  'composite_parameter_values',
  'parameter_overrides',
] as const

/** Strip the credential-bearing fields from a frozen node/edge and its `data` wrapper. */
export function stripHistoricSecrets<T extends object>(value: T): T {
  if (!value || typeof value !== 'object') return value
  const stripped = { ...value }
  const record = stripped as Record<string, unknown>
  for (const field of HISTORIC_SECRET_FIELDS) delete record[field]
  if (isPlainRecord(record.data)) record.data = Object.fromEntries(Object.entries(record.data).filter(([key]) => !(HISTORIC_SECRET_FIELDS as readonly string[]).includes(key)))
  return stripped
}

/** The frozen graph the historic view renders, with every entry stripped. */
export function stripHistoricList<T extends object>(items: T[]): T[] {
  return items.map((item) => stripHistoricSecrets(item))
}

/** The recorded graph entries as the editor's node/edge shapes (the recorder
 * writes the same contract `GET /graph` returns); a non-array carries none. */
export function historicItems<T>(value: unknown): T[] { return Array.isArray(value) ? (value as T[]) : [] }

/** Parse a snapshot's frozen graph payload; a response without a graph object
 * means this version's graph was not supplied, so render the graceful miss. */
export function readHistoricGraph(value: unknown): { nodes: EditorNode[]; edges: EditorEdge[] } | null {
  if (!isPlainRecord(value)) return null
  return { nodes: historicItems<EditorNode>(value.nodes), edges: historicItems<EditorEdge>(value.edges) }
}
