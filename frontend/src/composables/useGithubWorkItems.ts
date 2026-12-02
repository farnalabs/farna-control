import { ref, watch, type ComputedRef } from 'vue'
import { useI18n } from 'vue-i18n'
import { useRoute } from 'vue-router'
import { api } from '../lib/api/client'
import type { components } from '../lib/api/client'

/**
 * The run page's GitHub work-item badge surface.
 *
 * Extracted verbatim from `views/RunDetailView.vue` (complexity-budget
 * decomposition): the badge label, the PR link resolution and the best-effort
 * live enrichment lookup (FAR-726, FAR-737). The behaviour is unchanged - same
 * precedence chain, same guards, same one-shot-enrichment rule, and the
 * enrichment watch is still registered during setup at the same point in the
 * view's watcher sequence.
 */
export interface WorkItemRef {
  kind?: string
  ref?: string
  source?: string
  status?: string | null
}

/**
 * The run payload's repository / pull_request context, which a bare (or
 * non-numeric) PR work-item ref is resolved against.
 */
export interface RunPrContext {
  fullName: string
  number: string
  title: string | null
}

type PrEnrichmentItem = components['schemas']['WorkItemEnrichmentItem']
type PrEnrichmentStatus = 'idle' | 'loading' | 'enriched' | 'absent'

const GITHUB_KINDS = ['github', 'github_pr', 'github_issue'] as const

// The PR Reviewer pipeline derives work items with bare kinds ('pr',
// 'pull_request', 'issue') rather than the 'github_*' kinds the badge
// originally expected (FAR-726). Normalize every alias onto the canonical
// kind so kind-based branching (badge label, URL, title) treats them
// identically; unknown kinds pass through unchanged so the generic
// fallback chip still renders them.
function normalizeGithubKind(kind: string | null | undefined): string {
  const normalized = (kind || '').toLowerCase()
  if (normalized === 'pr' || normalized === 'pull_request') return 'github_pr'
  if (normalized === 'issue') return 'github_issue'
  return normalized
}

// Module-scoped (S7721): these three helpers read no reactive or closure state,
// so they live at module scope rather than being re-created per composable call.
function isGithubWorkItem(item: WorkItemRef): boolean {
  return GITHUB_KINDS.includes(normalizeGithubKind(item.kind) as (typeof GITHUB_KINDS)[number])
}

function githubRefId(item: WorkItemRef): string {
  return (item.ref || '').trim().replace(/^[^/\s]+\/[^/\s]+#/, '')
}

// Resolve an explicit `owner/repo#id` ref to its URL, or null when the ref is
// not in that shape (or any of its three segments is malformed).
function explicitGithubRefUrl(ref: string, kind: string): string | null {
  const hashIndex = ref.indexOf('#')
  if (hashIndex <= 0) return null
  const slashIndex = ref.indexOf('/')
  if (slashIndex <= 0 || slashIndex >= hashIndex) return null
  const owner = ref.slice(0, slashIndex)
  const repo = ref.slice(slashIndex + 1, hashIndex)
  const id = ref.slice(hashIndex + 1)
  if (!owner || !repo || !id || /\s/.test(owner) || /\s/.test(repo) || repo.includes('/')) return null
  if (kind === 'github_pr') return `https://github.com/${owner}/${repo}/pull/${id}`
  if (kind === 'github_issue') return `https://github.com/${owner}/${repo}/issues/${id}`
  return `https://github.com/${owner}/${repo}`
}

/**
 * @param workItemRefs getter for the run's raw `work_item_refs` (the schema
 *   types it as `unknown[]`; it is narrowed to the local shape here, exactly as
 *   the view did).
 * @param prContext the run payload's repository / pull_request context. The view
 *   owns that normalisation: the branch tests pin its `number` handling through
 *   the mounted component.
 */
export function useGithubWorkItems(
  workItemRefs: () => readonly unknown[] | null | undefined,
  prContext: ComputedRef<RunPrContext | null>,
) {
  const { t } = useI18n()
  const route = useRoute()

  function githubKindLabel(item: WorkItemRef): string {
    const kind = normalizeGithubKind(item.kind)
    const key =
      kind === 'github' || kind === 'github_pr' || kind === 'github_issue'
        ? `views.RunDetailView.work_item_kind_${kind}`
        : 'views.RunDetailView.work_item_kind_github_default'
    return t(key)
  }

  // Resolve a PR URL from the run payload's pull_request context when the ref
  // itself carries only a bare number (or a non-numeric ref matching the
  // context's PR number). Mirrors getPrUrl's context branch.
  function contextGithubPrUrl(item: WorkItemRef): string | null {
    const ctx = prContext.value
    if (!ctx?.fullName) return null
    const refId = githubRefId(item)
    const refIsNumber = /^\d+$/.test(refId)
    const ctxNumber = /^\d+$/.test(ctx.number) ? ctx.number : ''
    if (refIsNumber && (!ctxNumber || ctxNumber === refId)) {
      return `https://github.com/${ctx.fullName}/pull/${refId}`
    }
    if (!refIsNumber && ctxNumber) {
      return `https://github.com/${ctx.fullName}/pull/${ctxNumber}`
    }
    return null
  }

  function getPrUrl(item: WorkItemRef): string | null {
    const kind = normalizeGithubKind(item.kind)
    const ref = (item.ref || '').trim()
    const explicitUrl = explicitGithubRefUrl(ref, kind)
    if (explicitUrl) return explicitUrl
    if (kind !== 'github_pr') return null
    return contextGithubPrUrl(item)
  }

  function githubWorkItemBadgeLabel(item: WorkItemRef): string {
    const refId = githubRefId(item)
    return refId ? `${githubKindLabel(item)} #${refId}` : githubKindLabel(item)
  }

  function prTitle(item: WorkItemRef): string | null {
    if (normalizeGithubKind(item.kind) !== 'github_pr') return null
    const ctx = prContext.value
    if (ctx?.title && ctx.number) {
      const refId = githubRefId(item)
      const mismatch = Boolean(refId) && /^\d+$/.test(refId) && refId !== ctx.number
      if (!mismatch) return ctx.title
      // Payload title belongs to a different PR - fall through: the live
      // lookup may still know this one (FAR-737).
    }
    // FAR-737: payload has no PR title - fall back to the live GitHub title.
    return prEnrichmentFor(item)?.title ?? null
  }

  // -- FAR-737: live GitHub enrichment for the PR work-item badge --------------
  // Display-time lookup via GET /runs/{id}/work-items/enrichment (connector-
  // mediated, TTL-cached server-side). Strictly best-effort: the badge renders
  // immediately from payload data and this only ever ADDS a state chip, a
  // tooltip, and a title fallback. Any failure (endpoint error, empty items,
  // connector unconfigured) leaves the plain linked badge untouched.
  const prEnrichment = ref<Record<string, PrEnrichmentItem>>({})
  const prEnrichmentStatus = ref<PrEnrichmentStatus>('idle')
  let prEnrichmentRequested = false

  function prEnrichmentKey(item: WorkItemRef): string | null {
    if (normalizeGithubKind(item.kind) !== 'github_pr') return null
    const ref = (item.ref || '').trim()
    const match = /^([^/\s#]+\/[^/\s#]+)#(\d+)$/.exec(ref)
    if (match) return `${match[1]}#${match[2]}`
    const refId = githubRefId(item)
    const ctx = prContext.value
    if (ctx?.fullName) {
      if (/^\d+$/.test(refId)) {
        // Mirrors getPrUrl: a mismatched bare number links/enriches nothing.
        if (!ctx.number || ctx.number === refId) return `${ctx.fullName}#${refId}`
        return null
      }
      if (ctx.number) return `${ctx.fullName}#${ctx.number}`
    }
    return null
  }

  function prEnrichmentFor(item: WorkItemRef): PrEnrichmentItem | null {
    const key = prEnrichmentKey(item)
    return key ? (prEnrichment.value[key] ?? null) : null
  }

  function prEnrichedState(item: WorkItemRef): 'open' | 'merged' | 'closed' | null {
    const enrichment = prEnrichmentFor(item)
    if (!enrichment) return null
    if (enrichment.merged) return 'merged'
    if (enrichment.state === 'open') return 'open'
    if (enrichment.state === 'closed') return 'closed'
    return null
  }

  function prStateLabel(state: 'open' | 'merged' | 'closed'): string {
    return t(`views.RunDetailView.pr_state_${state}`)
  }

  function prBadgeTooltip(item: WorkItemRef): string | null {
    return prEnrichmentFor(item)?.title || null
  }

  async function fetchPrEnrichment(runId: string): Promise<void> {
    if (prEnrichmentRequested) return
    prEnrichmentRequested = true
    prEnrichmentStatus.value = 'loading'
    try {
      const { data, error } = await api.GET('/api/v1/runs/{run_id}/work-items/enrichment', {
        params: { path: { run_id: runId } },
      })
      if (error || !data) {
        prEnrichmentStatus.value = 'absent'
        return
      }
      const map: Record<string, PrEnrichmentItem> = {}
      for (const entry of data.items ?? []) {
        map[entry.ref] = entry
      }
      prEnrichment.value = map
      prEnrichmentStatus.value = Object.keys(map).length > 0 ? 'enriched' : 'absent'
    } catch (e: unknown) {
      // Best-effort: the plain badge must never wait on or break for this.
      console.warn('Failed to load PR work-item enrichment', e)
      prEnrichmentStatus.value = 'absent'
    }
  }

  watch(
    workItemRefs,
    (refs) => {
      // The schema types work_item_refs as unknown[]; the local RunResponse
      // override narrows it to WorkItemRef[] - cast to the local shape.
      const items = (refs ?? []) as WorkItemRef[]
      if (items.length === 0) return
      if (!items.some((it) => normalizeGithubKind(it.kind) === 'github_pr')) return
      const runId = route.params.id as string
      if (!runId) return
      void fetchPrEnrichment(runId)
    },
    { immediate: true },
  )

  return {
    prEnrichmentStatus,
    isGithubWorkItem,
    getPrUrl,
    githubWorkItemBadgeLabel,
    prTitle,
    prEnrichedState,
    prStateLabel,
    prBadgeTooltip,
  }
}
