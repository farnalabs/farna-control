import { computed, ref } from 'vue'
import { api, type components } from '@/lib/api/client'
import { formatApiError } from '@/lib/api/formatError'
import i18n from '../i18n'

export type ReferenceStackPreflight = components['schemas']['ReferenceStackPreflight']
export type ReferenceStackReceipt = components['schemas']['ReferenceStackReceipt']
export type ReferenceStackRunRequest = components['schemas']['ReferenceStackRunRequest']
export type ReferenceStackStep = components['schemas']['ReferenceStackStep']
export type RepositoryProbeResult = components['schemas']['RepositoryProbeResult']
type ProblemDetail = components['schemas']['ProblemDetail']
type ProblemDetailResponse = Partial<ProblemDetail> & Pick<ProblemDetail, 'detail'>

/** One unmet dispatch requirement (or a declined probe): code, sentence and remedy. */
export interface ReferenceStackStopState {
  code: string | null
  sentence: string
  remedy: string | null
}

const PREFLIGHT_URL = '/api/v1/onboarding/reference-stack'
const RUN_URL = '/api/v1/onboarding/reference-stack/run'
const PROBE_URL = '/api/v1/onboarding/repository-probe'
const EMPTY_DATA_ERROR_KEY = 'components.onboarding.ReferenceStackWizard.empty_data_error'
const EMPTY_RUN_ERROR_KEY = 'components.onboarding.ReferenceStackWizard.empty_run_error'
const PROBE_EMPTY_ERROR_KEY = 'components.onboarding.ReferenceStackWizard.probe_empty_error'
const PROBE_DECLINED_CODE = 'first_run.reference_stack.repository_probe_declined'
const PROBE_DECLINED_REASON_KEY = 'components.onboarding.ReferenceStackWizard.repository_probe_declined_reason'
const PROBE_DECLINED_REMEDY_KEY = 'components.onboarding.ReferenceStackWizard.repository_probe_declined_remedy'

function translate(key: string, params?: Record<string, string>): string {
  return params ? i18n.global.t(key, params) : i18n.global.t(key)
}

function isProblemDetailResponse(error: unknown): error is ProblemDetailResponse {
  if (typeof error !== 'object' || error === null) return false
  return 'detail' in error && typeof error.detail === 'string' && error.detail.length > 0
}

function nonEmptyString(value: string | undefined): string | null {
  return typeof value === 'string' && value.length > 0 ? value : null
}

function stopStateFromError(error: unknown): ReferenceStackStopState {
  if (isProblemDetailResponse(error)) {
    return {
      code: nonEmptyString(error.code),
      sentence: error.detail,
      remedy: nonEmptyString(error.remedy),
    }
  }
  return { code: null, sentence: formatApiError(error), remedy: null }
}

export function useReferenceStackWizard() {
  const preflight = ref<ReferenceStackPreflight | null>(null)
  const loading = ref(false)
  const loadError = ref<string | null>(null)
  const running = ref(false)
  const probing = ref(false)
  const runError = ref<string | null>(null)
  const stopState = ref<ReferenceStackStopState | null>(null)
  const receipt = ref<ReferenceStackReceipt | null>(null)

  let loadController: AbortController | null = null
  let runController: AbortController | null = null
  let probeController: AbortController | null = null
  let disposed = false

  const steps = computed<ReferenceStackStep[]>(() => preflight.value?.steps ?? [])
  const readyToRun = computed(
    () => preflight.value?.ready_to_run === true && receipt.value === null,
  )
  const stackTuple = computed(() => preflight.value?.stack_tuple ?? null)
  const stackStatus = computed(() => preflight.value?.stack_status ?? '')
  const packagingShape = computed(() => preflight.value?.packaging_shape ?? null)
  const preflightStopState = computed<ReferenceStackStopState | null>(() => {
    const stop = preflight.value?.stop_state
    if (!stop) return null
    return { code: stop.code, sentence: stop.sentence, remedy: stop.remedy }
  })
  const busy = computed(() => running.value || probing.value || loading.value)

  function clearStopState(): void {
    stopState.value = null
    runError.value = null
  }

  async function loadPreflight(): Promise<ReferenceStackPreflight | null> {
    loadController?.abort()
    if (disposed) return null
    const controller = new AbortController()
    loadController = controller
    loading.value = true
    loadError.value = null
    clearStopState()
    try {
      const res = await api.GET(PREFLIGHT_URL, { signal: controller.signal })
      if (disposed || controller.signal.aborted) return null
      if (res.error) {
        loadError.value = formatApiError(res.error)
        return null
      }
      if (!res.data) {
        loadError.value = translate(EMPTY_DATA_ERROR_KEY)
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
    stopState.value = null
    try {
      const res = await api.POST(RUN_URL, { body: payload, signal: controller.signal })
      if (disposed || controller.signal.aborted) return null
      if (res.error) {
        runError.value = formatApiError(res.error)
        stopState.value = stopStateFromError(res.error)
        return null
      }
      if (!res.data) {
        const message = translate(EMPTY_RUN_ERROR_KEY)
        runError.value = message
        stopState.value = { code: null, sentence: message, remedy: null }
        return null
      }
      receipt.value = res.data
      return res.data
    } catch (e: unknown) {
      if (disposed || controller.signal.aborted) return null
      runError.value = formatApiError(e)
      stopState.value = stopStateFromError(e)
      return null
    } finally {
      if (runController === controller) {
        running.value = false
        runController = null
      }
    }
  }

  async function probeRepository(
    stackId: string,
    repositoryPath: string,
  ): Promise<RepositoryProbeResult | null> {
    probeController?.abort()
    if (disposed) return null
    const controller = new AbortController()
    probeController = controller
    probing.value = true
    stopState.value = null
    runError.value = null
    try {
      const res = await api.POST(PROBE_URL, {
        body: { stack_id: stackId, repository_path: repositoryPath },
        signal: controller.signal,
      })
      if (disposed || controller.signal.aborted) return null
      if (res.error) {
        runError.value = formatApiError(res.error)
        stopState.value = stopStateFromError(res.error)
        return null
      }
      if (!res.data) {
        const message = translate(PROBE_EMPTY_ERROR_KEY)
        runError.value = message
        stopState.value = { code: null, sentence: message, remedy: null }
        return null
      }
      if (res.data.outcome !== 'pass') {
        const stack = res.data.stack_name ?? res.data.stack_id
        stopState.value = {
          code: PROBE_DECLINED_CODE,
          sentence: res.data.reason ?? translate(PROBE_DECLINED_REASON_KEY),
          remedy: translate(PROBE_DECLINED_REMEDY_KEY, { stack }),
        }
        return res.data
      }
      return res.data
    } catch (e: unknown) {
      if (disposed || controller.signal.aborted) return null
      runError.value = formatApiError(e)
      stopState.value = stopStateFromError(e)
      return null
    } finally {
      if (probeController === controller) {
        probing.value = false
        probeController = null
      }
    }
  }

  function reset(): void {
    preflight.value = null
    loadError.value = null
    receipt.value = null
    runError.value = null
    stopState.value = null
  }

  function dispose(): void {
    disposed = true
    loadController?.abort()
    runController?.abort()
    probeController?.abort()
    loadController = null
    runController = null
    probeController = null
    loading.value = false
    running.value = false
    probing.value = false
  }

  return {
    preflight,
    loading,
    loadError,
    running,
    probing,
    busy,
    runError,
    stopState,
    receipt,
    steps,
    readyToRun,
    stackTuple,
    stackStatus,
    packagingShape,
    preflightStopState,
    clearStopState,
    loadPreflight,
    run,
    probeRepository,
    reset,
    dispose,
  }
}
