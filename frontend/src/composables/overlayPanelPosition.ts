/**
 * Viewport-anchored positioning for the pipeline editor's toolbar popovers
 * (FAR-1899), extracted from `PipelineEditorView.vue` (FAR-2943).
 *
 * Pure geometry: every input is an element (or a px width) and every output is
 * a style record, so the calculation holds no state of its own and is testable
 * without mounting the editor.
 */

// Viewport margin kept clear on every clamped edge, in px — the class cap
// `max-w-[calc(100vw-1rem)]` reserves the same 1rem (16px) across both edges.
const OVERLAY_VIEWPORT_MARGIN_PX = 8
// Offset between the trigger's near edge and the panel, in px.
const OVERLAY_TRIGGER_GAP_PX = 4
// The panel's minimum comfortable height, in px: below this much room under
// the trigger — and only when the space above is genuinely roomier — the panel
// flips to sit above it.
const OVERLAY_MIN_COMFORTABLE_HEIGHT_PX = 160
// Hard floor for the clamped panel height, in px — a panel is never collapsed
// below this even when there is no real room.
const OVERLAY_MIN_HEIGHT_PX = 120

/**
 * A panel's Tailwind width class paired with the same width in px — the single
 * source of truth for both. The class sets the panel's real width; the px value
 * feeds the horizontal clamp in `anchoredPopoverStyle`. They MUST agree: if
 * they drift, only the left-edge fallback clamp degrades (the default
 * right-anchored case is unaffected). Reference `.className` on the panel and
 * `.widthPx` at its positioner — never repeat either literal.
 */
export interface OverlayPanelMetrics {
  readonly className: string
  readonly widthPx: number
}

export const SAVE_AS_DROPDOWN_METRICS: OverlayPanelMetrics = { widthPx: 192, className: 'w-48' }
export const RETRY_POLICY_PANEL_METRICS: OverlayPanelMetrics = { widthPx: 288, className: 'w-72' }
export const AUTONOMY_PANEL_METRICS: OverlayPanelMetrics = { widthPx: 320, className: 'w-80' }

/**
 * Viewport-anchored positioning for the toolbar popovers (FAR-1899).
 *
 * FAR-1861 made the editor content column the internal scroll container
 * (`overflow-y-auto`) and clipped the editor root (`overflow-hidden`). A
 * popover that stays in-tree is therefore clipped to the column's box, which
 * in the sub-fit band (a viewport shorter than the wrapped toolbar's
 * min-content height) is only a few pixels tall — the panel is reachable by
 * scrolling the column but can never be seen whole. A `position: fixed`
 * popover escapes that clipping (no ancestor establishes a containing block
 * for it — the editor root only sets height), so it is anchored to the
 * trigger's viewport rect and its height clamped to the room actually
 * available: the panel scrolls its own content rather than being cut off.
 * Returns {} when the trigger ref is not bound yet (jsdom mounts), leaving the
 * CSS class fallback in charge.
 *
 * `preferredWidth` is the panel's CSS width in px, taken from that panel's
 * `OverlayPanelMetrics.widthPx` so it can never drift from its class, clamped
 * here by the same `max-w-[calc(100vw-1rem)]` the class applies. With the
 * default `align: 'right'` the panel is RIGHT-aligned to the
 * trigger's right edge; when that would push its LEFT edge off-screen (a
 * trigger near the left edge — the w-80/w-72 panels are wider than the room
 * left of a left-edge trigger), it falls back to LEFT-anchoring with the left
 * edge clamped inside the margin, so both edges stay on screen. `align: 'left'`
 * (the save-as-template menu, which hangs off the left edge of its trigger)
 * always left-anchors, clamping the left edge inside the margin so a trigger
 * near the right edge does not push the panel off-screen.
 */
export function anchoredPopoverStyle(
  trigger: HTMLElement | null,
  preferredWidth: number,
  align: 'left' | 'right' = 'right',
): Record<string, string> {
  if (!trigger) return {}
  const rect = trigger.getBoundingClientRect()
  const margin = OVERLAY_VIEWPORT_MARGIN_PX
  const gap = OVERLAY_TRIGGER_GAP_PX
  const spaceBelow = window.innerHeight - rect.bottom - gap - margin
  const spaceAbove = rect.top - gap - margin
  // Stay below unless that leaves less than a usable panel AND there is
  // genuinely more room above (so a tall viewport keeps the familiar
  // below-the-trigger placement).
  const openUp = spaceBelow < OVERLAY_MIN_COMFORTABLE_HEIGHT_PX && spaceAbove > spaceBelow
  const available = openUp ? spaceAbove : spaceBelow
  const maxHeight = Math.max(
    OVERLAY_MIN_HEIGHT_PX,
    Math.min(available, window.innerHeight - margin * 2),
  )
  // Effective panel width: the class width, capped by the viewport cap.
  const width = Math.min(preferredWidth, window.innerWidth - margin * 2)
  let left: string
  let right: string
  if (align === 'left') {
    // Left-anchored to the trigger's left edge, clamped inside the margin.
    left = `${Math.max(margin, Math.min(rect.left, window.innerWidth - margin - width))}px`
    right = 'auto'
  } else {
    // Right-aligned by default; left-anchor when the panel would overflow the
    // left edge (a trigger within one panel-width of the viewport's left edge).
    const overflowsLeft = rect.right - width < margin
    left = overflowsLeft
      ? `${Math.max(margin, Math.min(rect.left, window.innerWidth - margin - width))}px`
      : 'auto'
    right = overflowsLeft ? 'auto' : `${Math.max(margin, window.innerWidth - rect.right)}px`
  }
  return {
    left,
    right,
    top: openUp ? 'auto' : `${rect.bottom + gap}px`,
    bottom: openUp ? `${Math.max(margin, window.innerHeight - rect.top + gap)}px` : 'auto',
    maxHeight: `${maxHeight}px`,
  }
}
