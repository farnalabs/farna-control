import { ref, type Ref } from 'vue'
import { api } from '../lib/api/client'
import { formatApiError } from '../lib/api/formatError'
import { fetchAllModelBackends } from '../lib/api/modelBackends'
import { NON_VERSION_CREATED_KINDS, SNAPSHOT_PAGE_SIZE } from '../lib/pipelineVersion'
import { withTimeout } from '../lib/requestTimeout'
import type {
  AgentRecord,
  ConnectorRecord,
  ModelBackendRecord,
  ParameterSchemaRecord,
  SchemaRecord,
  SnapshotRecord,
} from '../views/pipelineEditorTypes'

/**
 * FAR-3797: the pipeline editor's best-effort catalogue load and the
 * server-filtered version-chip resolver.
 *
 * Extracted from PipelineEditorView so that view stays inside its complexity
 * budget. Every catalogue leg degrades fail-open to an empty picker and logs
 * the failure (never a bare `.catch(() => [])`); the chip request runs
 * concurrently with the catalogue and never blocks or blanks it.
 */
export interface UsePipelineEditorCatalogOptions {
  pipelineId: string
  pageError: Ref<string | null>
  setParamSchemas: (items: ParameterSchemaRecord[]) => void
}

export function usePipelineEditorCatalog({ pipelineId, pageError, setParamSchemas }: UsePipelineEditorCatalogOptions) {
  const agents = ref<AgentRecord[]>([])
  const agentCatalogLoaded = ref(false)
  const connectors = ref<ConnectorRecord[]>([])
  const modelBackends = ref<ModelBackendRecord[]>([])
  // FAR-2891: whether the model-backend list was actually READ (not merely
  // empty). The model-backend PREREQUISITE is only claimed from an observed
  // empty list, never from a request that failed — a false "no model backend"
  // would send an operator to fix something that is already configured.
  const modelBackendsLoaded = ref(false)
  const schemas = ref<SchemaRecord[]>([])
  const snapshots = ref<SnapshotRecord[]>([])
  // FAR-1895: the newest SUBSTANTIVE version, resolved by a server-filtered
  // query (`exclude_created_kind=<NON_VERSION_CREATED_KINDS>` + `exclude_drafts`,
  // enough rows to survive the version-0 post-filter). Deliberately separate from
  // `snapshots` (the unfiltered catalog page the compare pickers use): the chip
  // must not depend on a substantive version happening to fall inside a
  // fixed-size page of run-streaked history.
  //
  // This is an AUXILIARY request. On failure `currentVersionSnapshot` falls back
  // to the substantive version in the already-loaded catalog; if that catalog's
  // first page has no substantive version, the chip is hidden and the failure is
  // surfaced via `versionChipError` / retry. It never serves a STALE version (the
  // loader clears `currentVersionSnapshots` on every failure).
  const currentVersionSnapshots = ref<SnapshotRecord[]>([])
  const versionChipError = ref<string | null>(null)
  // Monotonic token: loadCatalog re-runs on mount and after a rollback, so a
  // stale in-flight filtered response must never overwrite a newer one (same
  // guard as versionLookupToken for the `?version=` alias search).
  let versionChipToken = 0

  // FAR-1812: this list feeds the version chip / compare dropdown only. The
  // `?version=` alias does NOT resolve against it — it resolves through
  // resolveVersionAlias()'s own bounded search over the same endpoint (page 1
  // at page_size=100 + a binary search), so a partial or failed catalog load
  // can never make an existing deep version read as missing.
  //
  // FAR-1816/1817: the catalog fetches the same widened window the timeline
  // fetches (lib/pipelineVersion SNAPSHOT_PAGE_SIZE) for the compare pickers.
  //
  // FAR-1895: the CHIP does not read that window. Run-start snapshots are
  // created unconditionally per run and never pruned, so any fixed page can be
  // entirely `run` rows on a long-lived scheduled pipeline. The chip therefore
  // asks the server for the newest version directly — an `exclude_created_kind`
  // filter plus `exclude_drafts` — a query that cannot be starved by history
  // size. It is resolved by loadCurrentVersionSnapshot BELOW, on a request that
  // is STARTED alongside this catalog load but is NOT awaited by it: its failure
  // and its latency (including its own deadline) degrade the chip, never the
  // whole catalog.
  function warnCatalogueFailure(leg: string, error: unknown) {
    console.warn(`[PipelineEditorView] Failed to load ${leg}`, formatApiError(error))
  }

  async function loadCatalog() {
    pageError.value = null
    modelBackendsLoaded.value = false
    // FAR-1895: start the chip's candidate request CONCURRENTLY with the catalog
    // and DO NOT await it. It is an independent auxiliary request; a stalled
    // filtered query sits until its own request deadline, and awaiting it here
    // (as this previously did) carried that deadline onto the editor's load —
    // loadCatalog is one leg of the useDataFetch Promise.all, so the whole-page
    // spinner waited on it. The catalog below resolves and the editor paints
    // without this request; the chip resolves or degrades when it settles.
    // loadCurrentVersionSnapshot records its own failure in `versionChipError`
    // and never rejects, so this can neither blank the catalog nor produce an
    // unhandled rejection.
    void loadCurrentVersionSnapshot()
    try {
      const [agentsResult, c, mb, s, snaps, ps] = await Promise.all([
        withTimeout((signal) => api.GET('/api/v1/agents', { signal }).then((r) => {
          if (r.error) throw new Error(formatApiError(r.error))
          return { loaded: true, items: r.data?.items ?? [] }
        })).catch((e) => {
          warnCatalogueFailure('agents', e)
          return { loaded: false, items: [] }
        }),
        withTimeout((signal) => api.GET('/api/v1/connectors', { signal }).then((r) => {
          if (r.error) warnCatalogueFailure('connector options', r.error)
          return r.data?.items ?? []
        }).catch((e) => {
          warnCatalogueFailure('connector options', e)
          return []
        })),
        withTimeout((signal) => fetchAllModelBackends({ signal, requireOkResponse: true })
          .then((items) => {
            modelBackendsLoaded.value = true
            return items
          })
          .catch((e) => {
            warnCatalogueFailure('model backends', e)
            return []
          })),
        withTimeout((signal) => api.GET('/api/v1/schemas', { signal }).then((r) => {
          if (r.error) warnCatalogueFailure('schema options', r.error)
          return r.data?.items ?? []
        }).catch((e) => {
          warnCatalogueFailure('schema options', e)
          return []
        })),
        withTimeout((signal) => api.GET('/api/v1/pipelines/{pipeline_id}/snapshots', {
          params: { path: { pipeline_id: pipelineId }, query: { page_size: SNAPSHOT_PAGE_SIZE } },
          signal,
        }).then((r) => {
          if (r.error) warnCatalogueFailure('snapshot options', r.error)
          return r.data?.items ?? []
        }).catch((e) => {
          warnCatalogueFailure('snapshot options', e)
          return []
        })),
        withTimeout((signal) => api.GET('/api/v1/parameter-schemas', { signal }).then((r) => {
          if (r.error) warnCatalogueFailure('parameter schema options', r.error)
          return r.data?.items ?? []
        }).catch((e) => {
          warnCatalogueFailure('parameter schema options', e)
          return []
        })),
      ])
      agents.value = agentsResult.items
      // FAR-2901: gate the "no agents yet - create one" empty-state on the
      // catalog having actually loaded. `agents` is `[]` both when the org has no
      // agents and when the request failed, so the bare length is not an
      // authoritative empty signal.
      agentCatalogLoaded.value = agentsResult.loaded
      connectors.value = c
      modelBackends.value = mb
      schemas.value = s
      snapshots.value = snaps.filter((sn) => sn.snapshot_version > 0)
      setParamSchemas(ps)
    } catch (e) {
      console.warn('Failed to load pipeline data', e)
    }
  }

  /**
   * FAR-1895: resolve the newest VERSION (substantive kind, not a draft) with a
   * server-filtered query that no run streak can starve.
   *
   * Failure handling is the point of this helper. The typed client returns
   * `{ error }` WITHOUT throwing on 4xx/5xx, and `withTimeout` can reject on its
   * own deadline, so both HTTP failures and timeouts are caught here and recorded
   * in `versionChipError`. `currentVersionSnapshots` is CLEARED on failure — not
   * merely left untouched — so `currentVersionSnapshot` falls back to the
   * already-loaded unfiltered catalog even when a PREVIOUS query succeeded. That
   * matters after a rollback: the reload re-queries this endpoint, and without the
   * clear a failed re-query would keep serving the pre-rollback version. On
   * failure the chip falls back to the substantive version in the loaded catalog;
   * if the catalog's first page has no substantive version, the chip is hidden and
   * the failure is surfaced via `versionChipError` / retry. It never serves a
   * STALE version.
   */
  async function loadCurrentVersionSnapshot() {
    const token = ++versionChipToken
    versionChipError.value = null
    try {
      // page_size 2, not 1: the shared client predicate post-filters
      // `snapshot_version > 0` (a version-0 placeholder must never be the chip),
      // so a single row could be consumed by that filter and collapse the chip.
      // (pipeline_id, snapshot_version) is unique, so at most one version-0 row
      // exists; two rows are enough to survive it. `exclude_drafts` keeps an
      // in-progress autosave (created_kind='edit', real version) from being
      // labelled the current version — the sibling channel resolver filters
      // drafts the same way.
      const { data, error } = await withTimeout((signal) => api.GET('/api/v1/pipelines/{pipeline_id}/snapshots', {
        params: {
          path: { pipeline_id: pipelineId },
          query: { page_size: 2, exclude_created_kind: [...NON_VERSION_CREATED_KINDS], exclude_drafts: true },
        },
        signal,
      }))
      if (token !== versionChipToken) return
      if (error) {
        // Clear the previous success FIRST. This ref is only reassigned on
        // success, so without the clear a failed RE-query (e.g. the reload after
        // a rollback) would leave the pre-rollback list in place; the `??` in
        // currentVersionSnapshot prefers it over the fresh catalog, so the chip
        // would show the OLD version and the documented catalog fallback would be
        // unreachable. Emptying it makes the fallback real and the docstring true.
        currentVersionSnapshots.value = []
        versionChipError.value = formatApiError(error)
        return
      }
      currentVersionSnapshots.value = (data?.items ?? []).filter((sn) => sn.snapshot_version > 0)
    } catch (e: unknown) {
      if (token !== versionChipToken) return
      console.warn('Failed to resolve the pipeline version chip', e)
      currentVersionSnapshots.value = []
      versionChipError.value = formatApiError(e)
    }
  }

  return {
    agents,
    agentCatalogLoaded,
    connectors,
    modelBackends,
    modelBackendsLoaded,
    schemas,
    snapshots,
    currentVersionSnapshots,
    versionChipError,
    loadCatalog,
    loadCurrentVersionSnapshot,
  }
}
