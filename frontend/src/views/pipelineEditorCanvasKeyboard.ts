/**
 * Canvas keyboard/palette helpers for `views/PipelineEditorView.vue`.
 *
 * Extracted from the SFC (which is at its complexity budget) so the editor
 * file stays within its line allowance. Pure helpers only - no component state:
 * target classification, arrow-key geometry and palette command filtering.
 */

export const NODE_NUDGE_STEP = 20

export interface PositionedCanvasNode {
  id: string
  position?: { x: number; y: number } | null
}

export interface CanvasCommand {
  id: string
  label: string
  shortcut: string
}

export function isTypingTarget(target: EventTarget | null): boolean {
  if (!(target instanceof HTMLElement)) return false
  if (target.isContentEditable) return true
  const tag = target.tagName
  return tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT'
}

/**
 * Signed unit component for one arrow key along one axis: +1 for the positive
 * key, -1 for the negative key, 0 for any other key. Shared by focus movement
 * and nudge so the two never disagree about which key is which direction.
 */
export function arrowAxisDelta(key: string, positiveKey: string, negativeKey: string): number {
  if (key === positiveKey) return 1
  if (key === negativeKey) return -1
  return 0
}

/** Nearest node in the pressed direction, by flow position (geometry only). */
export function nearestNodeInDirection(
  nodes: readonly PositionedCanvasNode[],
  fromId: string,
  key: string,
): string | null {
  const from = nodes.find((node) => node.id === fromId)
  if (!from?.position) return null
  const dx = arrowAxisDelta(key, 'ArrowRight', 'ArrowLeft')
  const dy = arrowAxisDelta(key, 'ArrowDown', 'ArrowUp')
  let best: { id: string; distance: number } | null = null
  for (const node of nodes) {
    if (node.id === fromId || !node.position) continue
    const nx = node.position.x - from.position.x
    const ny = node.position.y - from.position.y
    // Must make real progress along the pressed axis.
    const along = nx * dx + ny * dy
    if (along <= 0) continue
    // Perpendicular offset is weighted so a straight-line neighbour wins.
    const across = Math.abs(nx * dy) + Math.abs(ny * dx)
    const distance = along + across * 2
    if (!best || distance < best.distance) best = { id: node.id, distance }
  }
  return best?.id ?? null
}

/** Filter palette commands by label; a blank query keeps the full list. */
export function filterCanvasCommands(commands: CanvasCommand[], rawQuery: string): CanvasCommand[] {
  const query = rawQuery.trim().toLowerCase()
  return query ? commands.filter((command) => command.label.toLowerCase().includes(query)) : commands
}
