import { computed, nextTick, watch } from 'vue'
import type { RouteLocationNormalizedLoaded } from 'vue-router'

/**
 * Deep-link scroll anchors for RunDetailView: the run-level warnings strip
 * (`?warn=1` / `#warnings`) and the per-node execution trace
 * (`#run-detail-logs`). Extracted to keep the view within its complexity
 * budget while preserving the retry-across-ticks scroll behaviour.
 */
export function useRunDetailScrollAnchors(
  route: RouteLocationNormalizedLoaded,
  getRunId: () => string | null | undefined,
  getWarnings: () => readonly unknown[],
): void {
  // Set when arriving from the runs list badge (`?warn=1`) or a deep-link hash
  // (`#warnings`); a scrollBehavior-driven hash navigation is handled by the
  // router, so only the query-intent path needs a programmatic scroll here.
  const shouldScrollToWarnings = computed(
    () => route.query?.warn !== undefined || (typeof window !== 'undefined' && window.location.hash === '#warnings'),
  )
  let hasScrolledToWarnings = false

  watch(
    getWarnings,
    async (warnings) => {
      if (hasScrolledToWarnings) return
      if (!shouldScrollToWarnings.value || warnings.length === 0) return
      // The warnings strip (``<div id="warnings">``) may still be settling in
      // the DOM on the reactive pass that populates warnings (deferred
      // cost_breakdown load, async GET). Retry across a few ticks so a
      // momentarily-missing target doesn't make the scroll silently no-op.
      for (let attempt = 0; attempt < 5; attempt++) {
        await nextTick()
        const el = document.getElementById('warnings')
        if (el) {
          el.scrollIntoView({ behavior: 'smooth', block: 'start' })
          break
        }
      }
      hasScrolledToWarnings = true
    },
    { immediate: true, flush: 'post' },
  )

  const shouldScrollToLogs = computed(
    () => route.hash === '#run-detail-logs' || (typeof window !== 'undefined' && window.location.hash === '#run-detail-logs'),
  )
  let hasScrolledToLogs = false

  watch(
    getRunId,
    async (runId) => {
      if (!runId || hasScrolledToLogs || !shouldScrollToLogs.value) return
      for (let attempt = 0; attempt < 5; attempt++) {
        await nextTick()
        const logsEl = document.getElementById('run-detail-logs')
        if (logsEl) {
          logsEl.scrollIntoView({ behavior: 'smooth', block: 'start' })
          break
        }
      }
      hasScrolledToLogs = true
    },
    { immediate: true, flush: 'post' },
  )
}
