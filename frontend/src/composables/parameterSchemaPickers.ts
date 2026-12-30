/**
 * Ref-picker preload for `ParameterSchemasView.vue`.
 *
 * The model-backend and schema pickers settle independently: a failed
 * model-backends read must not blank the schema picker, and a rejected schema
 * read must not blank the model-backend picker.
 */
import type { Ref } from 'vue'
import { api } from '../lib/api/client'
import { fetchAllModelBackends } from '../lib/api/modelBackends'

export interface ModelBackendItem {
  id: string
  name: string
}

export async function loadParameterSchemaPickers(
  modelBackends: Ref<ModelBackendItem[]>,
  allSchemas: Ref<{ id: string; name?: string }[]>,
): Promise<void> {
  const [backends, schemas] = await Promise.allSettled([
    fetchAllModelBackends(),
    api.GET('/api/v1/schemas', { params: { query: { page: 1, page_size: 100 } } }),
  ])
  if (backends.status === 'fulfilled') {
    modelBackends.value = backends.value
  } else {
    console.warn('Failed to load model backends for pickers', backends.reason)
  }
  if (schemas.status === 'fulfilled') {
    if (schemas.value.data) allSchemas.value = schemas.value.data.items ?? []
  } else {
    console.warn('Failed to load schemas for pickers', schemas.reason)
  }
}
