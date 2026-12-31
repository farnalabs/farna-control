import { computed, nextTick, reactive, ref, watch, type Ref } from 'vue'
import { useI18n } from 'vue-i18n'
import { api } from '../lib/api/client'
import { formatApiError } from '../lib/api/formatError'

/**
 * A focusable component instance. The shared Button exposes `focus()`, so a
 * confirm control that used to hold a raw `<button>` ref keeps the same focus
 * wiring.
 */
export interface FocusableInstance {
  focus: (options?: FocusOptions) => void
}

/** The check identity a policy-gate badge is loaded for. */
export interface GateBadgeCheck {
  id: string
}

/** Policy-gate action vocabulary in enforcement order (warn < escalate < block). */
export type PolicyGateAction = 'warn' | 'escalate' | 'block'

const POLICY_GATE_ACTION_RANK: Record<PolicyGateAction, number> = {
  warn: 0,
  escalate: 1,
  block: 2,
}

function isKnownPolicyGateAction(value: string): value is PolicyGateAction {
  return Object.hasOwn(POLICY_GATE_ACTION_RANK, value)
}

/** True when moving to *newAction* LOWERS enforcement (mirrors the API rank check). */
export function isPolicyGateWeakening(previousAction: PolicyGateAction, newAction: PolicyGateAction): boolean {
  return POLICY_GATE_ACTION_RANK[newAction] < POLICY_GATE_ACTION_RANK[previousAction]
}

export interface CheckPolicyGateDeps {
  /** The selected pipeline's check list — badges are keyed by check id (§6.1). */
  checks: Ref<GateBadgeCheck[]>
  /** The check whose gate the editor is showing, if any. */
  editingCheckId: Ref<string | null>
  /** The form's shared error channel (toggle/delete failures surface here). */
  formError: Ref<string | null>
  /** The view's confirm-strip controls the auto-focus watchers move focus to. */
  gateDeleteBtnRef: Ref<FocusableInstance | null>
  gateDeleteConfirmBtnRef: Ref<FocusableInstance | null>
  gateToggleConfirmBtnRef: Ref<FocusableInstance | null>
  dirtyConfirmProceedBtnRef: Ref<FocusableInstance | null>
}

/**
 * The check editor's policy-gate concern (FAR-1106; spec §3.2, §3.3, §6.1,
 * CO-5): gate state, the two-phase save's gate half, the dirty-gate confirm
 * guard, the delete-confirmation strip, the operator enable/disable toggle,
 * the retry path and the check-list badges.
 *
 * Extracted verbatim from `views/CheckEditorView.vue` so the view keeps the
 * same template bindings (the returned names are unchanged) and the same
 * ordering of every side effect.
 */
export function useCheckPolicyGate({
  checks,
  editingCheckId,
  formError,
  gateDeleteBtnRef,
  gateDeleteConfirmBtnRef,
  gateToggleConfirmBtnRef,
  dirtyConfirmProceedBtnRef,
}: CheckPolicyGateDeps) {
  const { t } = useI18n()

  // Policy Gate state (§3.2)
  const policyGate = reactive({
    action: 'warn' as PolicyGateAction,
    exists: false,
    id: null as string | null,
    version: 1,
    enabled: true as boolean,
    enabledAt: null as string | null,
    disabledAt: null as string | null,
    reason: '',
  })
  const gateSnapshot = reactive({
    action: 'warn' as PolicyGateAction,
  })
  const gateError = ref(false)
  // Check id whose gate write is pending a retry (set when phase 2 fails after a
  // create, where editingCheckId is still null — §3.3 retry mechanics).
  const gatePendingCheckId = ref<string | null>(null)
  const gateDeleteConfirming = ref(false)
  const checkGateActions = ref<Record<string, string>>({})

  // Operator enable/disable toggle state (CO-5)
  const gateToggleBusy = ref(false)
  const gateToggleConfirming = ref(false)

  // §3.2 dirty-gate confirm dialog state
  const dirtyConfirmVisible = ref(false)
  let dirtyConfirmResolve: ((value: boolean) => void) | null = null

  // True when an EXISTING gate is being moved to a lower enforcement rank
  // (block -> escalate, block -> warn, escalate -> warn): the update needs a
  // non-blank audit reason and `gate.enforcement.weaken`.
  const isGateWeakening = computed(() =>
    policyGate.exists && isPolicyGateWeakening(gateSnapshot.action, policyGate.action),
  )

  // The reason field only applies to a weakening move; clear any stale reason
  // as soon as the selection is no longer a weakening (raising/unchanged).
  watch(
    () => [policyGate.action, gateSnapshot.action] as const,
    () => {
      if (!isGateWeakening.value) {
        policyGate.reason = ''
      }
    },
  )

  async function loadGateBadges() {
    const actions: Record<string, string> = {}
    await Promise.all(
      checks.value.map(async (ev) => {
        try {
          const { data, error, response } = await api.GET('/api/v1/checks/{check_id}/policy-gate', {
            params: { path: { check_id: ev.id } },
          })
          if (error) {
            const status = response?.status ?? (error as { status?: number }).status
            if (status !== 404) {
              console.warn(
                '[check-policy-gate] could not load a gate badge; treating it as gateless',
                formatApiError(error),
              )
            }
            return
          }
          if (data?.action) {
            actions[ev.id] = data.action
          }
        } catch (err) {
          // A 404 means this check has no gate and is expected; log at warn so a
          // real failure is not silently swallowed (semgrep empty-catch-block).
          console.warn('[check-policy-gate] could not load a gate badge; treating it as gateless', err)
        }
      }),
    )
    checkGateActions.value = actions
  }

  async function fetchPolicyGate(checkId: string) {
    gateError.value = false
    gatePendingCheckId.value = null
    let gate: {
      action?: string
      id?: string
      version?: number
      enabled?: boolean
      enabled_at?: string | null
      disabled_at?: string | null
    } | null = null
    try {
      const { data, error, response } = await api.GET('/api/v1/checks/{check_id}/policy-gate', {
        params: { path: { check_id: checkId } },
      })
      // openapi-fetch resolves non-2xx as { data: undefined, error } — it never
      // throws, so the envelope error (404 etc.) is handled here, not in a catch.
      if (error) {
        const status = (error as { status?: number }).status ?? response?.status
        // A 404 means this check has no gate and is expected; log any other
        // failure at warn so a real error is not silently swallowed.
        if (status !== 404) {
          console.warn(
            '[check-policy-gate] could not load the policy gate; treating it as no gate known',
            formatApiError(error),
          )
        }
        gate = null
      } else {
        gate = data ?? null
      }
    } catch {
      // Network-level failure only — treat as "no gate known".
      gate = null
    }
    if (gate && typeof gate.action === 'string' && isKnownPolicyGateAction(gate.action)) {
      policyGate.action = gate.action
      policyGate.exists = true
      policyGate.id = gate.id ?? null
      policyGate.version = gate.version ?? 1
      policyGate.enabled = gate.enabled ?? true
      policyGate.enabledAt = gate.enabled_at ?? null
      policyGate.disabledAt = gate.disabled_at ?? null
      policyGate.reason = ''
      gateSnapshot.action = gate.action
    } else {
      // 404 / no gate exists — reset to defaults so a previously viewed check's
      // gate identity never leaks into this one (§3.2, criteria 13/24).
      policyGate.action = 'warn'
      policyGate.exists = false
      policyGate.id = null
      policyGate.version = 1
      policyGate.enabled = true
      policyGate.enabledAt = null
      policyGate.disabledAt = null
      policyGate.reason = ''
      gateSnapshot.action = 'warn'
    }
  }

  // §3.2 dirty-gate guard: the gate is dirty when its action differs from the
  // snapshot taken on edit-start (or from the default 'warn' when creating).
  const isGateDirty = computed(() => policyGate.action !== gateSnapshot.action)

  // Phase 2a: update the existing policy gate. Returns false on an envelope error.
  async function updatePolicyGate(checkId: string): Promise<boolean> {
    const res = await api.PUT('/api/v1/checks/{check_id}/policy-gate', {
      params: { path: { check_id: checkId } },
      body: { action: policyGate.action, reason: policyGate.reason.trim() || undefined },
    })
    // openapi-fetch resolves non-2xx as { data: undefined, error } — it never
    // throws, so the envelope error must be checked here.
    if (res.error || !res.data) return false
    const d = res.data
    policyGate.id = d.id ?? policyGate.id
    policyGate.version = d.version ?? policyGate.version + 1
    gateSnapshot.action = policyGate.action
    return true
  }

  // Phase 2b: create the policy gate. Returns false on an envelope error.
  async function createPolicyGate(checkId: string): Promise<boolean> {
    const res = await api.POST('/api/v1/checks/{check_id}/policy-gate', {
      params: { path: { check_id: checkId } },
      body: { action: policyGate.action, reason: policyGate.reason.trim() || undefined },
    })
    if (res.error || !res.data) return false
    const d = res.data
    policyGate.id = d.id ?? null
    policyGate.exists = true
    policyGate.version = d.version ?? 1
    gateSnapshot.action = policyGate.action
    return true
  }

  // Phase 2: save the policy gate (if modified or new). Two-phase reporting
  // (§3.3): the check half reports its own success even when the gate half fails,
  // and the form is NOT reset so the retry stays available.
  async function persistPolicyGateIfModified(savedCheckId: string): Promise<boolean> {
    const gateModified = policyGate.action !== gateSnapshot.action || !policyGate.exists
    if (!gateModified) return true
    try {
      if (policyGate.exists && policyGate.id) return await updatePolicyGate(savedCheckId)
      return await createPolicyGate(savedCheckId)
    } catch {
      // Network-level failure — same two-phase reporting path.
      return false
    }
  }

  // These confirmation strips are inline (non-modal) elements inside the form:
  // Escape cancels them, but Tab stays in the document's natural order — a Tab
  // trap would strand keyboard users in a two-button strip. aria-modal is
  // likewise omitted because the form behind the strip is not inert.
  function onGateDialogKeydown(e: KeyboardEvent) {
    if (e.key === 'Escape') {
      cancelGateDelete()
    }
  }

  // §3.3 auto-focus the confirm button when the delete-confirmation dialog opens
  watch(gateDeleteConfirming, (confirming) => {
    if (confirming) {
      nextTick(() => gateDeleteConfirmBtnRef.value?.focus())
    }
  })

  // §3.2 auto-focus the proceed button when the dirty-confirm dialog opens
  watch(dirtyConfirmVisible, (visible) => {
    if (visible) {
      nextTick(() => dirtyConfirmProceedBtnRef.value?.focus())
    }
  })

  // §3.2 dirty-gate guard: returns true if the gate is dirty and the user should
  // be prompted before discarding. Returns false if not dirty (proceed freely).
  async function confirmGateDirty(): Promise<boolean> {
    if (!isGateDirty.value) return true
    return new Promise<boolean>((resolve) => {
      dirtyConfirmResolve = resolve
      dirtyConfirmVisible.value = true
    })
  }

  function resolveDirtyConfirm(proceed: boolean) {
    dirtyConfirmVisible.value = false
    if (dirtyConfirmResolve) {
      dirtyConfirmResolve(proceed)
      dirtyConfirmResolve = null
    }
  }

  // Non-modal inline strip: Escape only (no Tab trap — see onGateDialogKeydown).
  function onDirtyDialogKeydown(e: KeyboardEvent) {
    if (e.key === 'Escape') {
      resolveDirtyConfirm(false)
    }
  }

  function cancelGateDelete() {
    gateDeleteConfirming.value = false
    nextTick(() => {
      gateDeleteBtnRef.value?.focus()
    })
  }

  async function deletePolicyGate() {
    if (!editingCheckId.value) return
    gateDeleteConfirming.value = false
    try {
      const res = await api.DELETE('/api/v1/checks/{check_id}/policy-gate', {
        params: { path: { check_id: editingCheckId.value } },
      })
      // openapi-fetch resolves non-2xx as { data: undefined, error } without
      // throwing — surface the envelope error so the 404 branch below runs.
      if (res.error) throw res.error
      policyGate.exists = false
      policyGate.id = null
      policyGate.action = 'warn'
      policyGate.version = 1
      policyGate.enabled = true
      policyGate.enabledAt = null
      policyGate.disabledAt = null
      gateSnapshot.action = 'warn'
      gateError.value = false
      // Refresh badges
      await loadGateBadges()
    } catch (e: unknown) {
      const errMsg = formatApiError(e)
      if (errMsg.toLowerCase().includes('not found') || errMsg.includes('404')) {
        // Gate already deleted
        policyGate.exists = false
        policyGate.id = null
        policyGate.action = 'warn'
        policyGate.version = 1
        policyGate.enabled = true
        policyGate.enabledAt = null
        policyGate.disabledAt = null
        gateSnapshot.action = 'warn'
      } else {
        formError.value = errMsg
      }
    }
  }

  // ---------------------------------------------------------------------------
  // Operator enable/disable toggle (CO-5)
  // ---------------------------------------------------------------------------

  function requestToggleGate() {
    if (!policyGate.exists || gateToggleBusy.value) return
    // Enabling: toggle immediately. Disabling a block or escalate gate:
    // confirm first, since its enforcing behaviour changes until re-enabled.
    if (!policyGate.enabled) {
      void doToggleGate(true)
    } else if (policyGate.action === 'block' || policyGate.action === 'escalate') {
      gateToggleConfirming.value = true
    } else {
      void doToggleGate(false)
    }
  }

  async function doToggleGate(enabled: boolean) {
    if (!editingCheckId.value || !policyGate.id) return
    gateToggleConfirming.value = false
    gateToggleBusy.value = true
    try {
      const res = await api.PATCH('/api/v1/checks/{check_id}/policy-gate/toggle', {
        params: { path: { check_id: editingCheckId.value } },
        body: { enabled },
      })
      if (res.error || !res.data) {
        formError.value = t('views.CheckEditorView.policyGate.toggleError')
        return
      }
      const d = res.data as { enabled?: boolean; enabled_at?: string | null; disabled_at?: string | null }
      policyGate.enabled = d.enabled ?? enabled
      policyGate.enabledAt = d.enabled_at ?? null
      policyGate.disabledAt = d.disabled_at ?? null
    } catch {
      formError.value = t('views.CheckEditorView.policyGate.toggleError')
    } finally {
      gateToggleBusy.value = false
    }
  }

  function confirmToggleGate() {
    gateToggleConfirming.value = false
    void doToggleGate(false)
  }

  function cancelToggleGate() {
    gateToggleConfirming.value = false
    nextTick(() => {
      gateToggleConfirmBtnRef.value?.focus()
    })
  }

  // Non-modal inline strip: Escape only (no Tab trap — see onGateDialogKeydown).
  function onGateToggleDialogKeydown(e: KeyboardEvent) {
    if (e.key === 'Escape') {
      cancelToggleGate()
    }
  }

  // Auto-focus the confirm button when the toggle-disable dialog opens
  watch(gateToggleConfirming, (confirming) => {
    if (confirming) {
      nextTick(() => gateToggleConfirmBtnRef.value?.focus())
    }
  })

  async function retryPolicyGate() {
    // Retry target: the check being edited, or — after a failed gate create on
    // the create path, where editingCheckId is still null — the check id created
    // in phase 1 (§3.3).
    const checkId = editingCheckId.value ?? gatePendingCheckId.value
    if (!checkId) return
    try {
      // Always the update endpoint — even when the failed write was the create
      // (spec: the retry re-issues the same action via the update route). A
      // weakening move re-sends its audit reason, which the route requires.
      const weakenReason = isGateWeakening.value ? policyGate.reason.trim() : ''
      const res = await api.PUT('/api/v1/checks/{check_id}/policy-gate', {
        params: { path: { check_id: checkId } },
        body: weakenReason
          ? { action: policyGate.action, reason: weakenReason }
          : { action: policyGate.action },
      })
      // openapi-fetch resolves non-2xx as { data: undefined, error } — a failed
      // retry keeps the error state available (§3.3 — no backoff/circuit breaker).
      if (res.error || !res.data) return
      const d = res.data
      policyGate.id = d.id ?? policyGate.id
      policyGate.exists = true
      policyGate.version = d.version ?? policyGate.version + 1
      policyGate.enabled = d.enabled ?? policyGate.enabled
      policyGate.enabledAt = d.enabled_at ?? policyGate.enabledAt
      policyGate.disabledAt = d.disabled_at ?? policyGate.disabledAt
      gateSnapshot.action = policyGate.action
      gateError.value = false
      gatePendingCheckId.value = null
      // §6.1 refresh the check-list badge after a successful retry
      await loadGateBadges()
    } catch (err) {
      // Network-level failure — keep error state available (§3.3), but log it so
      // a swallowed failure is visible (semgrep empty-catch-block).
      console.warn('[check-policy-gate] policy-gate retry failed; keeping the error state', err)
    }
  }

  // Reset gate state (§3.2 — every lifecycle transition). Called from the
  // form reset so a new check never inherits the previous check's gate identity.
  function resetGateState(): void {
    policyGate.action = 'warn'
    policyGate.exists = false
    policyGate.id = null
    policyGate.version = 1
    policyGate.enabled = true
    policyGate.enabledAt = null
    policyGate.disabledAt = null
    policyGate.reason = ''
    gateSnapshot.action = 'warn'
    gateError.value = false
    gateDeleteConfirming.value = false
    gateDeleteBtnRef.value = null
    gatePendingCheckId.value = null
    gateToggleBusy.value = false
    gateToggleConfirming.value = false
    // Reset dirty-gate confirm dialog (§3.2)
    dirtyConfirmVisible.value = false
    if (dirtyConfirmResolve) {
      dirtyConfirmResolve(false)
      dirtyConfirmResolve = null
    }
  }

  return {
    isGateWeakening,
    policyGate,
    gateSnapshot,
    gateError,
    gatePendingCheckId,
    gateDeleteConfirming,
    checkGateActions,
    gateToggleBusy,
    gateToggleConfirming,
    dirtyConfirmVisible,
    isGateDirty,
    loadGateBadges,
    fetchPolicyGate,
    persistPolicyGateIfModified,
    deletePolicyGate,
    cancelGateDelete,
    onGateDialogKeydown,
    requestToggleGate,
    onGateToggleDialogKeydown,
    doToggleGate,
    confirmGateDirty,
    resolveDirtyConfirm,
    onDirtyDialogKeydown,
    confirmToggleGate,
    cancelToggleGate,
    retryPolicyGate,
    resetGateState,
  }
}
