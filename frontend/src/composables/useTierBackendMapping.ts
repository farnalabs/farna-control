import { computed, ref, watch, type Ref } from 'vue'
import { useI18n } from 'vue-i18n'
import { api } from '@/lib/api/client'
import { formatApiError } from '@/lib/api/formatError'
import {
  type TierBackendMapping,
  suggestTierBackendMapping,
  toMappingPayload,
} from '@/lib/reviewTiers'

export interface ModelBackendSummary {
  id: string
  name: string
  display_name?: string | null
}

export interface UseTierBackendMappingOptions {
  currentStep: Ref<number>
  declaresTierMapping: () => boolean
}

export function useTierBackendMapping(options: UseTierBackendMappingOptions) {
  const { t } = useI18n()

  const tierMapping = ref<TierBackendMapping>({})
  const modelBackends = ref<ModelBackendSummary[]>([])
  const loadingModelBackends = ref(false)
  const modelBackendsError = ref<string | null>(null)

  async function loadModelBackends(): Promise<void> {
    loadingModelBackends.value = true
    modelBackendsError.value = null
    try {
      const { data, error: err } = await api.GET('/api/v1/model-backends', {
        params: { query: { page_size: 100 } },
      })
      if (err) {
        modelBackendsError.value = `${t('views.OnboardingWizard.failed_to_load_model_backends')}${formatApiError(err)}`
      } else if (data) {
        modelBackends.value = data.items.map((backend) => ({
          id: backend.id,
          name: backend.name,
          display_name: backend.display_name,
        }))
      }
    } catch (e: unknown) {
      modelBackendsError.value = `${t('views.OnboardingWizard.failed_to_load_model_backends')}${formatApiError(e)}`
    } finally {
      loadingModelBackends.value = false
    }
  }

  async function primeTierMapping(): Promise<void> {
    if (modelBackends.value.length === 0 && !loadingModelBackends.value) {
      await loadModelBackends()
    }
    tierMapping.value = suggestTierBackendMapping(
      tierMapping.value,
      modelBackends.value.map((backend) => backend.id),
    )
  }

  const tierBackendMappingPayload = computed(() => toMappingPayload(tierMapping.value))

  watch(
    [options.currentStep, () => options.declaresTierMapping()],
    ([step, declares]) => {
      if (step === 5 && declares) {
        void primeTierMapping()
      }
    },
    { immediate: true },
  )

  return {
    tierMapping,
    modelBackends,
    loadingModelBackends,
    modelBackendsError,
    tierBackendMappingPayload,
  }
}
