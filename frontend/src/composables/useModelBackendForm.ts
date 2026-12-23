/**
 * The ONE implementation of the model-backend form contract.
 *
 * FAR-2046 rules, enforced here and nowhere else:
 * - `base_url` is endpoint configuration, not a model parameter. It travels as a
 *   top-level field and is stripped from `default_params` for every provider.
 * - Changing the endpoint of a stored backend requires a freshly entered
 *   credential, because the server binds the key to its destination.
 * - `allow_insecure_http` is sent only alongside a base URL, and a plain-http
 *   URL is refused client-side unless that opt-in is set.
 *
 * The provider vocabulary is owned by the caller and handed in, never fetched
 * or hardcoded here: each owner supplies the options it offers (the admin page
 * its established list, the onboarding wizard the curated presets), so any
 * air-gap filtering stays with whoever chose the list. The API key lives only in
 * this form state: it never enters a URL, a query string, a store or an
 * analytics payload, and it is cleared whenever the form closes.
 */
import { computed, reactive, ref, toValue, type ComputedRef, type MaybeRefOrGetter, type Ref } from 'vue'
import { useI18n } from 'vue-i18n'
import { api } from '../lib/api/client'
import type { components } from '../lib/api/client'
import { formatApiError } from '../lib/api/formatError'
import { safeExternalUrl } from '../lib/safeUrl'
import { useDataFetch } from './useDataFetch'

export type ModelBackendItem = components['schemas']['ModelBackendResponse']

export interface ModelBackendPreset {
  id: string
  provider: string
  display_name: string
  default_model_id: string
  description: string
  api_key_docs_url: string
  default_params: Record<string, unknown>
}

export interface ModelBackendFormState {
  name: string
  display_name: string
  provider: string
  model_id: string
  api_key: string
  base_url: string
  allow_insecure_http: boolean
  default_params: string
  visibility: string
}

export type ModelBackendFormMode = 'create' | 'edit'

export interface ProviderOption {
  value: string
  label: string
}

export interface ModelBackendPresetListResponse {
  items: ModelBackendPreset[]
  base_url_providers: string[]
}

export interface ModelBackendFormOptions {
  presetsImmediate?: boolean
}

export function providerChoicesFromPresets(presets: ModelBackendPreset[]): ProviderOption[] {
  const seen = new Set<string>()
  const choices: ProviderOption[] = []
  for (const preset of presets) {
    if (seen.has(preset.provider)) continue
    seen.add(preset.provider)
    choices.push({ value: preset.provider, label: preset.display_name })
  }
  return choices
}

export function applyFirstPresetDefaults(
  presets: ModelBackendPreset[],
  formData: ModelBackendFormState,
  patch: (patch: Partial<ModelBackendFormState>) => void,
): void {
  const first = presets[0]
  if (!first) return
  if (formData.provider !== 'anthropic') return
  if (formData.model_id || formData.display_name) return
  patch({
    provider: first.provider,
    model_id: first.default_model_id,
    display_name: first.display_name,
  })
}

export interface ModelBackendForm {
  formData: ModelBackendFormState
  mode: Ref<ModelBackendFormMode | null>
  editBackendId: Ref<string | null>
  saving: Ref<boolean>
  formError: Ref<string | null>
  showBaseUrl: ComputedRef<boolean>
  providerOptions: ComputedRef<ProviderOption[]>
  presets: ComputedRef<ModelBackendPreset[]>
  presetsError: ComputedRef<string | null>
  loadPresets: () => void
  selectedPresetId: Ref<string | null>
  selectedPreset: ComputedRef<ModelBackendPreset | null>
  safePresetDocsUrl: ComputedRef<string | null>
  manualMode: Ref<boolean>
  canSubmitCreate: ComputedRef<boolean>
  canSubmitEdit: ComputedRef<boolean>
  openAddForm: () => void
  openEditForm: (backend: ModelBackendItem) => void
  applyPreset: (preset: ModelBackendPreset) => void
  clearPreset: () => void
  setManualMode: (manual: boolean) => void
  closeForm: () => void
  closeEditForm: () => void
  patchForm: (patch: Partial<ModelBackendFormState>) => void
  createBackend: () => Promise<ModelBackendItem | null>
  updateBackend: () => Promise<ModelBackendItem | null>
}

const metadataHostNames = new Set([
  'metadata',
  'metadata.google.internal',
  'instance-data',
  'instance-data.ec2.internal',
])
const linkLocalIpv4Prefix = ['169', '254'].join('.')
const cloudMetadataIpv4 = ['100', '100', '100', '200'].join('.')
const cloudMetadataIpv6 = ['fd00', 'ec2', '', '254'].join(':')

function normalizeHost(host: string): string {
  return host.replace(/^\[|\]$/g, '').toLowerCase()
}

function isNonCanonicalIpLiteral(host: string): boolean {
  const normalized = normalizeHost(host)
  if (/^(\d{1,3})(\.\d{1,3}){3}$/.test(normalized)) {
    const octets = normalized.split('.').map(Number)
    return !octets.every((octet) => octet <= 255)
  }
  const isNumericLike = (label: string) =>
    /^\d+$/.test(label) || /^0x[0-9a-f]+$/i.test(label)
  if (!normalized.includes('.')) {
    return /^\d+$/.test(normalized) || /^0x[0-9a-f]+$/i.test(normalized)
  }
  return normalized.split('.').every(isNumericLike)
}

function rawHostFromUrl(value: string): string {
  const authority = value.slice(value.indexOf('://') + 3).split(/[/?#]/).at(0)!
  const withoutUserinfo = authority.slice(authority.lastIndexOf('@') + 1)
  if (withoutUserinfo.startsWith('[')) {
    return withoutUserinfo.slice(0, withoutUserinfo.indexOf(']') + 1)
  }
  return withoutUserinfo.split(':').at(0)!
}

function isMetadataHost(host: string): boolean {
  const normalized = normalizeHost(host)
  if (metadataHostNames.has(normalized)) return true
  if (normalized.startsWith(linkLocalIpv4Prefix)) return true
  if (normalized === cloudMetadataIpv4 || normalized === cloudMetadataIpv6) return true
  const mapped = /^::ffff:([0-9a-f]{1,4}):([0-9a-f]{1,4})$/.exec(normalized)
  if (mapped) {
    const high = Number.parseInt(mapped.at(1)!, 16)
    const low = Number.parseInt(mapped.at(2)!, 16)
    const ipv4 = `${(high >> 8) & 255}.${high & 255}.${(low >> 8) & 255}.${low & 255}`
    if (ipv4.startsWith(linkLocalIpv4Prefix) || ipv4 === cloudMetadataIpv4) return true
  }
  return /^fe[89ab][0-9a-f]:/.test(normalized)
}

function emptyForm(): ModelBackendFormState {
  return {
    name: '',
    display_name: '',
    provider: 'anthropic',
    model_id: '',
    api_key: '',
    base_url: '',
    allow_insecure_http: false,
    default_params: '',
    visibility: 'org',
  }
}

/**
 * @param providerChoices the provider options THIS owner offers, in the order it
 *   wants them rendered. The caller owns the vocabulary; the form never derives
 *   or fetches one.
 */
export function useModelBackendForm(
  providerChoices: MaybeRefOrGetter<ProviderOption[]>,
  options: ModelBackendFormOptions = {},
): ModelBackendForm {
  const { t, te } = useI18n()

  const { data: presetsResp, error: presetsError, load: loadPresetsData } = useDataFetch(
    () => api.GET('/api/v1/model-backends/presets'),
    {
      initialValue: { items: [], base_url_providers: [] } as ModelBackendPresetListResponse,
      immediate: options.presetsImmediate !== false,
    },
  )

  const presets = computed(() => presetsResp.value?.items ?? [])
  const baseUrlProviders = computed(() => new Set(presetsResp.value?.base_url_providers ?? []))

  const formData = reactive<ModelBackendFormState>(emptyForm())
  const mode = ref<ModelBackendFormMode | null>(null)
  const editBackendId = ref<string | null>(null)
  const originalBaseUrl = ref('')
  const saving = ref(false)
  const formError = ref<string | null>(null)
  const selectedPresetId = ref<string | null>(null)
  const manualMode = ref(false)

  const showBaseUrl = computed(() => baseUrlProviders.value.has(formData.provider))

  function providerLabel(provider: string): string {
    const key = `views.AdminModelBackendsView.provider_${provider}`
    return te(key) ? t(key) : provider
  }

  // The caller's list, in the caller's order. A provider the form already holds
  // but the list omits (editing a backend configured before the list changed)
  // stays selectable, appended with its translated label or the raw value.
  const providerOptions = computed<ProviderOption[]>(() => {
    const supplied = [...toValue(providerChoices)]
    if (formData.provider && !supplied.some((option) => option.value === formData.provider)) {
      supplied.push({ value: formData.provider, label: providerLabel(formData.provider) })
    }
    return supplied
  })

  const selectedPreset = computed(() => {
    if (!selectedPresetId.value) return null
    return presets.value.find((preset) => preset.id === selectedPresetId.value) ?? null
  })
  const safePresetDocsUrl = computed(() => safeExternalUrl(selectedPreset.value?.api_key_docs_url))

  const canSubmitCreate = computed(
    () =>
      !saving.value &&
      Boolean(formData.name.trim()) &&
      Boolean(formData.display_name.trim()) &&
      Boolean(formData.model_id.trim()) &&
      Boolean(formData.api_key.trim()),
  )

  const canSubmitEdit = computed(
    () =>
      !saving.value &&
      Boolean(formData.name.trim()) &&
      Boolean(formData.display_name.trim()) &&
      Boolean(formData.model_id.trim()),
  )

  function validateBaseUrl(raw: string): string | null {
    const value = raw.trim()
    if (!value) return null
    if (!value.includes('://')) {
      return t('views.AdminModelBackendsView.base_url_invalid')
    }
    let parsed: URL
    try {
      parsed = new URL(value)
    } catch {
      return t('views.AdminModelBackendsView.base_url_invalid')
    }
    if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') {
      return t('views.AdminModelBackendsView.base_url_invalid')
    }
    if (parsed.username || parsed.password || parsed.search || parsed.hash) {
      return t('views.AdminModelBackendsView.base_url_invalid')
    }
    if (isMetadataHost(parsed.hostname)) {
      return t('views.AdminModelBackendsView.base_url_metadata_blocked')
    }
    if (
      isNonCanonicalIpLiteral(parsed.hostname) ||
      isNonCanonicalIpLiteral(rawHostFromUrl(value))
    ) {
      return t('views.AdminModelBackendsView.base_url_invalid')
    }
    if (parsed.protocol === 'http:' && !formData.allow_insecure_http) {
      return t('views.AdminModelBackendsView.base_url_https_required')
    }
    return null
  }

  function checkBaseUrl(): boolean {
    const error = showBaseUrl.value ? validateBaseUrl(formData.base_url) : null
    if (error) {
      formError.value = error
      return false
    }
    return true
  }

  function endpointChanged(): boolean {
    return showBaseUrl.value && formData.base_url.trim() !== originalBaseUrl.value.trim()
  }

  function checkEndpointCredential(): boolean {
    if (endpointChanged() && !formData.api_key.trim()) {
      formError.value = t('views.AdminModelBackendsView.base_url_change_requires_credential')
      return false
    }
    return true
  }

  function buildDefaultParams(): Record<string, unknown> {
    const params: Record<string, unknown> = {}
    if (formData.default_params.trim()) {
      try {
        const parsed = JSON.parse(formData.default_params)
        if (typeof parsed === 'object' && parsed !== null) {
          Object.assign(params, parsed)
        }
      } catch (e: unknown) {
        console.warn('Failed to parse JSON default params', e)
      }
    }
    delete params.base_url
    return params
  }

  function baseUrlField(): string | undefined {
    if (!showBaseUrl.value) return undefined
    const value = formData.base_url.trim()
    return value || undefined
  }

  function buildCreateBody() {
    const baseUrl = baseUrlField()
    return {
      name: formData.name.trim(),
      display_name: formData.display_name.trim(),
      provider: formData.provider,
      model_id: formData.model_id.trim(),
      api_key: formData.api_key.trim(),
      default_params: buildDefaultParams(),
      visibility: formData.visibility,
      tier: 'native' as const,
      ...(baseUrl
        ? { base_url: baseUrl, allow_insecure_http: formData.allow_insecure_http }
        : undefined),
    }
  }

  function buildUpdateBody(): components['schemas']['ModelBackendUpdate'] {
    const body: components['schemas']['ModelBackendUpdate'] = {
      name: formData.name.trim(),
      display_name: formData.display_name.trim(),
      model_id: formData.model_id.trim(),
      default_params: buildDefaultParams(),
      visibility: formData.visibility,
    }
    if (showBaseUrl.value) {
      body.base_url = formData.base_url.trim() || null
      body.allow_insecure_http = formData.allow_insecure_http
    }
    if (formData.api_key.trim()) {
      body.api_key = formData.api_key.trim()
    }
    return body
  }

  function resetFormState(): void {
    Object.assign(formData, emptyForm())
    originalBaseUrl.value = ''
    formError.value = null
  }

  function openAddForm(): void {
    mode.value = 'create'
    editBackendId.value = null
    selectedPresetId.value = null
    manualMode.value = false
    resetFormState()
  }

  function openEditForm(backend: ModelBackendItem): void {
    mode.value = 'edit'
    editBackendId.value = backend.id
    formError.value = null
    const params = (backend.default_params ?? {}) as Record<string, unknown>
    const legacyBaseUrl = typeof params.base_url === 'string' ? params.base_url : ''
    const baseUrl = backend.base_url ?? legacyBaseUrl
    originalBaseUrl.value = baseUrl
    Object.assign(formData, {
      name: backend.name,
      display_name: backend.display_name,
      provider: backend.provider,
      model_id: backend.model_id,
      api_key: '',
      base_url: baseUrl,
      allow_insecure_http: baseUrl.trim().toLowerCase().startsWith('http://'),
      default_params: JSON.stringify(params, null, 2),
      visibility: backend.visibility,
    })
  }

  function applyPreset(preset: ModelBackendPreset): void {
    selectedPresetId.value = preset.id
    manualMode.value = false
    formData.provider = preset.provider
    formData.model_id = preset.default_model_id
    formData.display_name = preset.display_name
    const presetParams = preset.default_params ?? {}
    formData.default_params =
      Object.keys(presetParams).length > 0 ? JSON.stringify(presetParams, null, 2) : ''
  }

  function clearPreset(): void {
    selectedPresetId.value = null
  }

  function setManualMode(manual: boolean): void {
    manualMode.value = manual
  }

  function closeForm(): void {
    mode.value = null
    resetFormState()
  }

  function closeEditForm(): void {
    editBackendId.value = null
    resetFormState()
  }

  function patchForm(patch: Partial<ModelBackendFormState>): void {
    Object.assign(formData, patch)
  }

  async function createBackend(): Promise<ModelBackendItem | null> {
    if (!canSubmitCreate.value) return null
    if (!checkBaseUrl()) return null
    saving.value = true
    formError.value = null
    try {
      const { data, error: err } = await api.POST('/api/v1/model-backends', {
        body: buildCreateBody(),
      })
      if (err) {
        formError.value = formatApiError(err)
        return null
      }
      if (!data) return null
      closeForm()
      return data
    } catch (e: unknown) {
      formError.value = formatApiError(e)
      return null
    } finally {
      saving.value = false
    }
  }

  async function updateBackend(): Promise<ModelBackendItem | null> {
    if (!editBackendId.value) return null
    if (!canSubmitEdit.value) return null
    if (!checkBaseUrl()) return null
    if (!checkEndpointCredential()) return null
    saving.value = true
    formError.value = null
    try {
      const { data, error: err } = await api.PATCH('/api/v1/model-backends/{backend_id}', {
        params: { path: { backend_id: editBackendId.value } },
        body: buildUpdateBody(),
      })
      if (err) {
        formError.value = formatApiError(err)
        return null
      }
      if (!data) return null
      closeEditForm()
      return data
    } catch (e: unknown) {
      formError.value = formatApiError(e)
      return null
    } finally {
      saving.value = false
    }
  }

  return {
    formData,
    mode,
    editBackendId,
    saving,
    formError,
    showBaseUrl,
    providerOptions,
    presets,
    presetsError,
    loadPresets: () => {
      void loadPresetsData()
    },
    selectedPresetId,
    selectedPreset,
    safePresetDocsUrl,
    manualMode,
    canSubmitCreate,
    canSubmitEdit,
    openAddForm,
    openEditForm,
    applyPreset,
    clearPreset,
    setManualMode,
    closeForm,
    closeEditForm,
    patchForm,
    createBackend,
    updateBackend,
  }
}
