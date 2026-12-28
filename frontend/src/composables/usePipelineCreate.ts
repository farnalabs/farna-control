import { computed, ref, type Ref } from 'vue'
import { useRouter } from 'vue-router'
import { useI18n } from 'vue-i18n'
import { formatApiError } from '../lib/api/formatError'
import { createBlankPipeline } from '../lib/api/pipelines'
import { randomUuid } from '../lib/randomId'
import { withTimeout } from '../lib/asyncUtils'
import { useProductAnalytics } from './useProductAnalytics'
import { ANALYTICS_EVENTS } from './productAnalyticsEvents'

/**
 * The primary "New Pipeline" create flow of `PipelineListView.vue`: the
 * idempotency-keyed blank-pipeline POST with numbered-name retry, the
 * role-gated create state, the inline failure banner and the redirect to the
 * new pipeline's editor.
 *
 * Extracted verbatim from the view (behaviour-preserving decomposition to keep
 * `PipelineListView.vue` under the 1200-line complexity ceiling): every
 * function body, comment and the order of side effects (analytics `track` only
 * after a successful create, before navigating) are unchanged. The view owns
 * the refs it renders and passes them in as reactive sources.
 */

/** The reactive view state the create flow reads and writes. */
export interface PipelineCreateSources {
  selectedFolderId: Ref<string | null>
  search: Ref<string>
  loading: Ref<boolean>
  error: Ref<string | null>
  foldersReady: Ref<boolean>
  /** The list's loaded rows; only its length matters for the empty state. */
  allPipelines: Ref<readonly unknown[]>
  canCreatePipeline: Ref<boolean>
  /** Re-issue the list load (used when navigation to the new editor fails). */
  loadPipelines: () => Promise<void>
}

const REQUEST_TIMEOUT_MS = 30000
const CREATE_NAME_ATTEMPTS = 5

interface CreateAttemptOutcome {
  id: string | null
  error: unknown
  conflicted: boolean
}

export function usePipelineCreate(sources: PipelineCreateSources) {
  const {
    selectedFolderId,
    search,
    loading,
    error,
    foldersReady,
    allPipelines,
    canCreatePipeline,
    loadPipelines,
  } = sources
  const router = useRouter()
  const { t } = useI18n()
  const { track } = useProductAnalytics()

  // FAR-3223: "New Pipeline" creates a blank pipeline and opens its editor; the
  // empty state's separate "Browse Library" action stays the unfiltered /library
  // route. The header and empty-state create buttons are complements (see
  // `showEmptyStateCreate`): the empty state owns the create action only when the
  // list loaded successfully with zero rows; the header renders it in every other
  // state (loading, list-load error, rows), so exactly one
  // `pipeline-list-new-pipeline` element exists whenever the role may create — and
  // none when it may not.
  const creating = ref(false)
  const createError = ref<string | null>(null)
  // FAR-3291: one Idempotency-Key per user create action. The inline manual
  // retry reuses it to replay a create that may have committed before the
  // response was lost; the automatic numbered-name retry reuses it because the
  // failed attempt's transaction rolled back, leaving the key free. A successful
  // create, and a terminal (non-retryable) failure, clear it so the next user
  // action mints a fresh key.
  const pendingCreateKey = ref<string | null>(null)
  // Whether the create-failure banner offers a retry. A transient failure can be
  // retried; an exhausted name-conflict run cannot (the same names are taken), so
  // it hides the control rather than inviting a futile click.
  const createRetryable = ref(true)

  const showEmptyStateCreate = computed(
    () =>
      !loading.value &&
      !error.value &&
      foldersReady.value &&
      allPipelines.value.length === 0 &&
      !search.value,
  )

  function isConflict(err: unknown): boolean {
    // FAR-3290: only the named name-collision 409 retries with a numbered name.
    // Any other 409 (a generic integrity conflict) is surfaced on the first
    // attempt instead of burning the retry budget.
    const problem = err as { status?: number; code?: string } | undefined
    return problem?.status === 409 && problem.code === 'pipeline_name_conflict'
  }

  function acquireCreateKey(): string {
    if (pendingCreateKey.value === null) pendingCreateKey.value = randomUuid()
    return pendingCreateKey.value
  }

  async function createBlankPipelineWithRetry(idempotencyKey: string): Promise<CreateAttemptOutcome> {
    // The POST loop only creates. Navigation happens afterwards, so a failed
    // push is reported as "created but not opened" rather than a create failure
    // that would invite a retry and a duplicate pipeline.
    let attempt = 1
    for (;;) {
      const name = attempt === 1
        ? t('views.PipelineListView.untitled_pipeline')
        : t('views.PipelineListView.untitled_pipeline_numbered', { n: attempt })
      // Shared blank-pipeline body (createBlankPipeline), filed into the folder
      // the empty state is scoped to. Bounded like the row-action toggles so a
      // stalled create surfaces an error.
      const { data, error: err } = await withTimeout(
        createBlankPipeline(name, {
          folderId: selectedFolderId.value ?? null,
          idempotencyKey,
        }),
        REQUEST_TIMEOUT_MS,
        'Create pipeline',
      )
      if (data?.id) return { id: data.id, error: null, conflicted: false }
      // A name collision is expected (another "Untitled pipeline" exists) and
      // retries with the next numbered name. Any other failure is surfaced,
      // never navigated past.
      const conflicted = isConflict(err)
      if (!conflicted || attempt === CREATE_NAME_ATTEMPTS) {
        return { id: null, error: err, conflicted }
      }
      attempt += 1
    }
  }

  async function createPipeline() {
    if (creating.value || !canCreatePipeline.value) return
    const idempotencyKey = acquireCreateKey()
    creating.value = true
    createError.value = null
    createRetryable.value = true
    let outcome: CreateAttemptOutcome
    try {
      outcome = await createBlankPipelineWithRetry(idempotencyKey)
    } catch (e: unknown) {
      createError.value = t('views.PipelineListView.create_failed', { error: formatApiError(e) })
      return
    } finally {
      creating.value = false
    }
    if (outcome.id === null) {
      createError.value = t('views.PipelineListView.create_failed', { error: formatApiError(outcome.error) })
      createRetryable.value = !outcome.conflicted
      // An exhausted name-conflict run is terminal, so the next user action
      // starts fresh; a retryable failure keeps the key for the manual retry.
      if (outcome.conflicted) pendingCreateKey.value = null
      return
    }
    pendingCreateKey.value = null
    const createdId = outcome.id
    // FAR-3292: pipelines created from this primary CTA were missing from the
    // `pipeline_created` metric. Mirror the onboarding blank-pipeline path:
    // emit AFTER the POST succeeds (never on a failed create or a denied role,
    // both of which return above) and BEFORE navigating, so the event is
    // attributed even when the navigation itself fails. The loop retries name
    // conflicts, so emitting inside it would double-count a retried create.
    track(ANALYTICS_EVENTS.PIPELINE_CREATED, { pipeline_id: createdId })
    try {
      await router.push(`/pipelines/${createdId}/editor`)
    } catch (e) {
      // The pipeline exists; say so and do not offer a retry that would create
      // another one. Reload the list so the new row is visible.
      createError.value = t('views.PipelineListView.open_failed', { error: formatApiError(e) })
      createRetryable.value = false
      pendingCreateKey.value = null
      await loadPipelines()
    }
  }

  return {
    creating,
    createError,
    createRetryable,
    showEmptyStateCreate,
    createPipeline,
  }
}
