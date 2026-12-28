import { computed, ref } from 'vue'
import { api, type components } from '@/lib/api/client'
import { formatApiError } from '@/lib/api/formatError'
import i18n from '../i18n'

export type ReferenceStackPreflight = components['schemas']['ReferenceStackPreflight']
export type ReferenceStackReceipt = components['schemas']['ReferenceStackReceipt']
export type ReferenceStackRunRequest = components['schemas']['ReferenceStackRunRequest']
export type ReferenceStackStep = components['schemas']['ReferenceStackStep']

const PREFLIGHT_URL = '/api/v1/onboarding/reference-stack'
const RUN_URL = '/api/v1/onboarding/reference-stack/run'
const EMPTY_DATA_ERROR_KEY = 'components.onboarding.ReferenceStackWizard.empty_data_error'

function emptyDataError(): string {
  return i18n.global.t(EMPTY_DATA_ERROR_KEY)
}

/**
 * First-run wizard over the Beta reference stack (WIZ-01, WIZ-02).
 *
 * Reads the five guided setup steps and triggers the one governed
 * ticket-to-PR run. Every failed request surfaces its error message; an
 * unmount (``dispose``) aborts any in-flight request and leaves the state
 * unchanged rather than surfacing an aborted request as a failure.
 */
export function useReferenceStackWizard() {
  const preflight = ref<ReferenceStackPreflight | null>(null)
  const loading = ref(false)
  const loadError = ref<string | null>(null)
  const running = ref(false)
  const runError = ref<string | null>(null)
  const receipt = ref<ReferenceStackReceipt | null>(null)

  let loadController: AbortController | null = null
  let runController: AbortController | null = null
  let disposed = false

  const steps = computed<ReferenceStackStep[]>(() => preflight.value?.steps ?? [])
  const readyToRun = computed(
    () => preflight.value?.ready_to_run === true && receipt.value === null,
  )
  const stackTuple = computed(() => preflight.value?.stack_tuple ?? null)
  const stackStatus = computed(() => preflight.value?.stack_status ?? '')
  const packagingShape = computed(() => preflight.value?.packaging_shape ?? null)

  async function loadPreflight(): Promise<ReferenceStackPreflight | null> {
    loadController?.abort()
    if (disposed) return null
    const controller = new AbortController()
    loadController = controller
    loading.value = true
    loadError.value = null
    try {
      const res = await api.GET(PREFLIGHT_URL, { signal: controller.signal })
      if (disposed || controller.signal.aborted) return null
      if (res.error) {
        loadError.value = formatApiError(res.error)
        return null
      }
      if (!res.data) {
        loadError.value = emptyDataError()
        return null
      }
      preflight.value = res.data
      return res.data
    } catch (e: unknown) {
      if (disposed || controller.signal.aborted) return null
      loadError.value = formatApiError(e)
      return null
    } finally {
      if (loadController === controller) {
        loading.value = false
        loadController = null
      }
    }
  }

  async function run(payload: ReferenceStackRunRequest): Promise<ReferenceStackReceipt | null> {
    if (running.value) return null
    runController?.abort()
    if (disposed) return null
    const controller = new AbortController()
    runController = controller
    running.value = true
    runError.value = null
    try {
      const res = await api.POST(RUN_URL, { body: payload, signal: controller.signal })
      if (disposed || controller.signal.aborted) return null
      if (res.error) {
        runError.value = formatApiError(res.error)
        return null
      }
      if (!res.data) {
        runError.value = emptyDataError()
        return null
      }
      receipt.value = res.data
      return res.data
    } catch (e: unknown) {
      if (disposed || controller.signal.aborted) return null
      runError.value = formatApiError(e)
      return null
    } finally {
      if (runController === controller) {
        running.value = false
        runController = null
      }
    }
  }

  function reset(): void {
    preflight.value = null
    loadError.value = null
    receipt.value = null
    runError.value = null
  }

  function dispose(): void {
    disposed = true
    loadController?.abort()
    runController?.abort()
    loadController = null
    runController = null
    loading.value = false
    running.value = false
  }

  return {
    preflight,
    loading,
    loadError,
    running,
    runError,
    receipt,
    steps,
    readyToRun,
    stackTuple,
    stackStatus,
    packagingShape,
    loadPreflight,
    run,
    reset,
    dispose,
  }
}
