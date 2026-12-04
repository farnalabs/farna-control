/**
 * FAR-2941: read a library entry's declared prerequisites.
 *
 * Prerequisites live in the primitive's ``content_json.prerequisites`` as a
 * list of ``{ kind, label }`` objects. They are data, not UI copy, because the
 * requirement is specific to the entry (a connector capability, a model
 * backend, a sandbox runner, a run input). An absent or malformed list renders
 * nothing rather than throwing, so an older entry keeps working.
 */
export interface LibraryPrerequisite {
  kind: string
  label: string
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null
}

export function readPrerequisites(
  content: Record<string, unknown> | null | undefined,
): LibraryPrerequisite[] {
  const raw = content?.prerequisites
  if (!Array.isArray(raw)) return []
  const prerequisites: LibraryPrerequisite[] = []
  for (const item of raw) {
    if (!isRecord(item)) continue
    const label = item.label
    if (typeof label !== 'string' || label.trim() === '') continue
    const kind = typeof item.kind === 'string' && item.kind !== '' ? item.kind : 'other'
    prerequisites.push({ kind, label })
  }
  return prerequisites
}
