/**
 * Parameter-set CRUD slice of `ParameterSchemasView`.
 *
 * The view's "Parameter Sets" tab drove three concerns at once: the schema
 * editor form, the set list/editor and the delete confirmation. The set slice
 * is self-contained - it only needs the id of the persisted schema it belongs
 * to - so it lives here, leaving the view to own the markup and the tab wiring.
 *
 * Behaviour is unchanged from the view it was extracted from: the same
 * requests, the same payloads, the same error messages, and the same
 * "no schema id yet" no-op (a set cannot exist without a persisted parent).
 */
import { ref } from 'vue'
import { useI18n } from 'vue-i18n'
import { api } from '../lib/api/client'
import { formatApiError } from '../lib/api/formatError'

export interface ParameterSetItem {
  id: string
  parameter_schema_id: string
  name: string
  description?: string
  version: number
  schema_version: number
  values: Record<string, any>
  created_at: string
  updated_at: string
}

/**
 * @param schemaId the id of the schema currently open in the editor, or
 *   undefined while it is still unsaved (every set request needs the parent).
 */
export function useParameterSets(schemaId: () => string | undefined) {
  const { t } = useI18n()

  const setsLoading = ref(false)
  const setsError = ref<string | null>(null)
  const sets = ref<ParameterSetItem[]>([])

  const editingSet = ref(false)
  const editingSetId = ref<string | null>(null)
  const setForm = ref<{ name: string; description?: string; values: Record<string, any> }>({ name: '', description: '', values: {} })
  const setSaving = ref(false)
  const setSaveError = ref<string | null>(null)

  async function loadSets() {
    const id = schemaId()
    if (!id) return
    setsLoading.value = true
    setsError.value = null
    try {
      const resp = await api.GET('/api/v1/parameter-schemas/{schema_id}/sets', {
        params: { path: { schema_id: id } },
      })
      if (resp.error) {
        setsError.value = formatApiError(resp.error)
        return
      }
      sets.value = (resp.data as any) ?? []
    } catch (err: unknown) {
      setsError.value = formatApiError(err)
    } finally {
      setsLoading.value = false
    }
  }

  function startNewSet() {
    editingSet.value = true
    editingSetId.value = null
    setForm.value = { name: '', description: '', values: {} }
    setSaveError.value = null
  }

  function editSet(set: ParameterSetItem) {
    editingSet.value = true
    editingSetId.value = set.id
    setForm.value = { name: set.name, description: set.description || '', values: { ...set.values } }
    setSaveError.value = null
  }

  function cloneSet(set: ParameterSetItem) {
    editingSet.value = true
    editingSetId.value = null
    setForm.value = { name: t('views.ParameterSchemasView.cloned_set_name', { name: set.name }), description: set.description || '', values: { ...set.values } }
    setSaveError.value = null
  }

  function cancelSetEdit() {
    editingSet.value = false
    editingSetId.value = null
    setSaveError.value = null
  }

  async function saveSet() {
    const id = schemaId()
    if (!id) return
    setSaving.value = true
    setSaveError.value = null
    try {
      const payload = { name: setForm.value.name, description: setForm.value.description || null, values: setForm.value.values }
      let resp
      if (editingSetId.value) {
        resp = await api.PUT('/api/v1/parameter-schemas/{schema_id}/sets/{set_id}', {
          params: { path: { schema_id: id, set_id: editingSetId.value } },
          body: { ...payload as any, version: sets.value.find(s => s.id === editingSetId.value)?.version ?? 1 },
        })
      } else {
        resp = await api.POST('/api/v1/parameter-schemas/{schema_id}/sets', {
          params: { path: { schema_id: id } },
          body: payload as any,
        })
      }
      if (resp?.error) {
        setSaveError.value = formatApiError(resp.error)
        return
      }
      cancelSetEdit()
      await loadSets()
    } catch (err: unknown) {
      setSaveError.value = formatApiError(err)
    } finally {
      setSaving.value = false
    }
  }

  // Delete set
  const deleteSetConfirmId = ref<string | null>(null)
  const deleteSetConfirmName = ref('')
  const deletingSet = ref(false)
  const deleteSetError = ref<string | null>(null)

  function confirmDeleteSet(set: ParameterSetItem) {
    deleteSetConfirmId.value = set.id
    deleteSetConfirmName.value = set.name
    deleteSetError.value = null
  }

  async function doDeleteSet() {
    const id = schemaId()
    if (!deleteSetConfirmId.value || !id) return
    deletingSet.value = true
    deleteSetError.value = null
    try {
      const resp = await api.DELETE('/api/v1/parameter-schemas/{schema_id}/sets/{set_id}', {
        params: { path: { schema_id: id, set_id: deleteSetConfirmId.value } },
      })
      if (resp.error) {
        deleteSetError.value = formatApiError(resp.error)
        return
      }
      deleteSetConfirmId.value = null
      await loadSets()
    } catch (err: unknown) {
      deleteSetError.value = formatApiError(err)
    } finally {
      deletingSet.value = false
    }
  }

  return {
    setsLoading,
    setsError,
    sets,
    editingSet,
    editingSetId,
    setForm,
    setSaving,
    setSaveError,
    loadSets,
    startNewSet,
    editSet,
    cloneSet,
    cancelSetEdit,
    saveSet,
    deleteSetConfirmId,
    deleteSetConfirmName,
    deletingSet,
    deleteSetError,
    confirmDeleteSet,
    doDeleteSet,
  }
}
