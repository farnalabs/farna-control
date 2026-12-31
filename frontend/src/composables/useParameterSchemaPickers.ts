import { computed, ref } from 'vue'
import { api } from '../lib/api/client'
import { fetchAllModelBackends } from '../lib/api/modelBackends'
import { shortId } from '../utils/format'

export interface ModelBackendItem {
  id: string
  name: string
}

/**
 * Loads the model-backend and schema lists backing the parameter-schema ref
 * pickers, and exposes them as select options.
 */
export function useParameterSchemaPickers() {
  const modelBackends = ref<ModelBackendItem[]>([])
  const allSchemas = ref<{ id: string; name?: string }[]>([])
  const modelBackendOptions = computed(() => [
    { value: undefined, label: '' },
    ...modelBackends.value.map((backend) => ({ value: backend.id, label: backend.name || shortId(backend.id) })),
  ])
  const schemaOptions = computed(() => [
    { value: undefined, label: '' },
    ...allSchemas.value.map((schema) => ({ value: schema.id, label: schema.name || shortId(schema.id) })),
  ])

  async function loadPickers() {
    const [backendsResult, schemasResult] = await Promise.allSettled([
      fetchAllModelBackends(),
      api.GET('/api/v1/schemas', { params: { query: { page: 1, page_size: 100 } } }),
    ])
    if (backendsResult.status === 'fulfilled') {
      modelBackends.value = backendsResult.value as ModelBackendItem[]
    } else {
      console.warn('Failed to load model backends for pickers', backendsResult.reason)
    }
    if (schemasResult.status === 'fulfilled') {
      if (schemasResult.value.data) {
        allSchemas.value = (schemasResult.value.data as { items?: { id: string; name?: string }[] }).items ?? []
      }
    } else {
      console.warn('Failed to load schemas for pickers', schemasResult.reason)
    }
  }

  void loadPickers()

  return { modelBackends, allSchemas, modelBackendOptions, schemaOptions, loadPickers }
}
