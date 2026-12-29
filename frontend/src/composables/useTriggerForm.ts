import { ref } from 'vue'
import { useI18n } from 'vue-i18n'
import { api } from '../lib/api/client'
import type { components } from '../lib/api/schema'
import { formatApiError } from '../lib/api/formatError'
import { useProductAnalytics } from './useProductAnalytics'
import { ANALYTICS_EVENTS } from './productAnalyticsEvents'

/**
 * The create/edit trigger form: its data model, validation, the `config_json`
 * payload builders, the update/create request bodies, and the save orchestration
 * that owns the dialog's open/close state.
 *
 * Extracted verbatim from `views/SettingsTriggersView.vue` (behaviour-preserving
 * decomposition): every function body, comment and the order of side effects
 * (analytics `track` only after a successful create, then close the dialog, then
 * refetch) are unchanged. The view keeps the trigger list, the org-wide pause
 * switch, row toggling and deletion — this composable only owns the form dialog.
 *
 * `openEditDialog` was the view's most complex function (McCabe 18) and moved
 * with the form it serves; it maps every stored trigger type's `config_json`
 * keys back onto the form and stays the single place that does so.
 */

/** The create/edit form model, one field per input the dialog renders. */
export interface TriggerForm {
  name: string
  pipeline_id: string
  trigger_type: string
  active: boolean
  webhook_url: string
  webhook_method: string
  webhook_headers: string
  cron_expression: string
  cron_timezone: string
  input_template: string
  connector_instance_id: string
  poll_query: string
  poll_interval: number
  condition_expression: string
  signal_source_pipeline: string
  signal_source_node: string
  max_concurrent_runs: number
  daily_spend_limit: string
  ongoing_scan_interval: number
  snapshot_id: string
}

/**
 * The subset of a trigger row the edit form reads. Structural, so the view's
 * richer `TriggerItem` (which also carries streak/last-fired state) is accepted
 * without this module depending on it.
 */
export interface TriggerFormSource {
  id: string
  name: string
  pipeline_id: string
  trigger_type: string
  active: boolean
  config_json?: Record<string, unknown> | null
  cron_expression?: string | null
  cron_timezone?: string | null
  max_concurrent_runs?: number
  daily_spend_limit?: number | null
}

/**
 * `reload` refetches the trigger list after a successful create/update. Passed
 * in rather than imported so the composable never owns list state.
 */
export interface UseTriggerFormOptions {
  reload: () => Promise<void>
}

/**
 * The trigger types whose `config_json` may carry a `snapshot_id` pin — the
 * frontend mirror of the backend's `SNAPSHOT_PIN_TRIGGER_TYPES`
 * (`backend/src/farna/core/trigger_validation.py`). Only these types expose the
 * pin field and send a pin; the backend refuses a pin on any other type.
 */
export const SNAPSHOT_PIN_TRIGGER_TYPES: ReadonlySet<string> = new Set([
  'agent_signal',
  'cron',
  'ongoing',
  'polling',
])

/** Parse a JSON string; returns the parsed object or an i18n error key on failure. */
function parseJsonOrError(
  value: string,
  errorKey: string,
): Record<string, unknown> | string {
  if (!value) return {}
  try {
    return JSON.parse(value) as Record<string, unknown>
  } catch {
    return errorKey
  }
}

/**
 * `config_json` is an open `Record<string, unknown>`, and each trigger type
 * stores different keys in it. These readers narrow one stored key at a time —
 * the type-safe replacement for the previous `(cfg as any).key` accesses — while
 * mirroring the original `|| default` fallback the form relied on.
 */
function readConfigString(value: unknown): string {
  if (!value) return ''
  if (typeof value === 'string') return value
  if (typeof value === 'number') return String(value)
  if (typeof value === 'boolean') return String(value)
  return ''
}

function readConfigNumber(value: unknown, fallback: number): number {
  if (!value) return fallback
  const parsed = Number(value)
  return Number.isFinite(parsed) ? parsed : fallback
}

/** Pretty-print a structured config key (headers / input template) for editing. */
function stringifyConfigValue(value: unknown): string {
  return value ? (JSON.stringify(value, null, 2) ?? '') : ''
}

export function useTriggerForm(options: UseTriggerFormOptions) {
  const { t } = useI18n()
  const { track } = useProductAnalytics()

  const dialogOpen = ref(false)
  const editingId = ref<string | null>(null)
  const editingType = ref('')
  const saving = ref(false)
  const formError = ref<string | null>(null)

  const defaultForm: TriggerForm = {
    name: '',
    pipeline_id: '',
    trigger_type: '',
    active: true,
    webhook_url: '',
    webhook_method: 'POST',
    webhook_headers: '',
    cron_expression: '',
    cron_timezone: 'UTC',
    input_template: '',
    connector_instance_id: '',
    poll_query: '',
    poll_interval: 60,
    condition_expression: '',
    signal_source_pipeline: '',
    signal_source_node: '',
    max_concurrent_runs: 1,
    daily_spend_limit: '',
    ongoing_scan_interval: 60,
    snapshot_id: '',
  }

  const form = ref<TriggerForm>({ ...defaultForm })

  function resetForm() {
    form.value = { ...defaultForm }
    formError.value = null
  }

  function openCreateDialog() {
    editingId.value = null
    editingType.value = ''
    resetForm()
    dialogOpen.value = true
  }

  function openEditDialog(trigger: TriggerFormSource) {
    editingId.value = trigger.id
    editingType.value = trigger.trigger_type

    const cfg: Record<string, unknown> = trigger.config_json || {}

    form.value = {
      name: trigger.name,
      pipeline_id: trigger.pipeline_id,
      trigger_type: trigger.trigger_type,
      active: trigger.active,
      webhook_url: readConfigString(cfg.url),
      webhook_method: readConfigString(cfg.method) || 'POST',
      webhook_headers: stringifyConfigValue(cfg.headers),
      cron_expression: trigger.cron_expression || '',
      cron_timezone: trigger.cron_timezone || 'UTC',
      input_template: stringifyConfigValue(cfg.input_template),
      connector_instance_id: readConfigString(cfg.connector_instance_id),
      poll_query: readConfigString(cfg.poll_query),
      poll_interval: readConfigNumber(cfg.poll_interval_seconds, 60),
      condition_expression: readConfigString(cfg.condition_expression),
      signal_source_pipeline: readConfigString(cfg.source_pipeline_id),
      signal_source_node: readConfigString(cfg.source_node_id),
      max_concurrent_runs: trigger.max_concurrent_runs ?? 1,
      daily_spend_limit: trigger.daily_spend_limit != null ? String(trigger.daily_spend_limit) : '',
      ongoing_scan_interval: readConfigNumber(cfg.scan_interval_seconds, 60),
      snapshot_id: readConfigString(cfg.snapshot_id),
    }
    dialogOpen.value = true
  }

  // ---------------------------------------------------------------------------
  // saveTrigger decomposition — helpers extracted to keep the orchestrator thin
  // ---------------------------------------------------------------------------

  /** Validate form fields before save; returns an i18n error key or '' on success. */
  function validateTriggerForm(): string {
    const name = form.value.name.trim()
    if (!name) {
      return 'views.SettingsTriggersView.please_enter_a_name'
    }
    if (name.length > 255) {
      return 'views.SettingsTriggersView.name_too_long'
    }
    if (!form.value.pipeline_id) {
      return 'views.SettingsTriggersView.please_select_a_pipeline'
    }
    if (!editingId.value && !form.value.trigger_type) {
      return 'views.SettingsTriggersView.please_select_a_trigger_type'
    }
    const triggerType = editingId.value ? editingType.value : form.value.trigger_type
    if (triggerType === 'ongoing') {
      // FAR-158: the ongoing spend limit is REQUIRED (backend rejects None).
      if (!form.value.daily_spend_limit || Number(form.value.daily_spend_limit) <= 0) {
        return 'views.SettingsTriggersView.daily_spend_limit_required'
      }
      if (!form.value.max_concurrent_runs || form.value.max_concurrent_runs < 1 || form.value.max_concurrent_runs > 20) {
        return 'views.SettingsTriggersView.target_runs_invalid'
      }
    }
    if (triggerType === 'observability_alert' && !form.value.connector_instance_id.trim()) {
      return 'views.SettingsTriggersView.connector_instance_id_required'
    }
    return ''
  }

  function buildObservabilityAlertConfigJson(): Record<string, unknown> {
    return { connector_instance_id: form.value.connector_instance_id.trim() }
  }

  /** Build the config_json payload for a webhook trigger. Returns an i18n error key on invalid JSON. */
  function buildWebhookConfigJson(): Record<string, unknown> | string {
    const configJson: Record<string, unknown> = {}
    if (form.value.webhook_url) configJson.url = form.value.webhook_url
    if (form.value.webhook_method) configJson.method = form.value.webhook_method
    if (form.value.webhook_headers) {
      const result = parseJsonOrError(form.value.webhook_headers, 'views.SettingsTriggersView.headers_must_be_valid_json')
      if (typeof result === 'string') return result
      configJson.headers = result
    }
    return configJson
  }

  /** Build the config_json payload for a polling trigger. Returns an i18n error key on invalid input. */
  function buildPollingConfigJson(): Record<string, unknown> | string {
    if (!form.value.poll_interval || form.value.poll_interval < 60) {
      return 'views.SettingsTriggersView.poll_interval_seconds_too_low'
    }
    const configJson: Record<string, unknown> = {}
    if (form.value.connector_instance_id) configJson.connector_instance_id = form.value.connector_instance_id
    if (form.value.poll_query) configJson.poll_query = form.value.poll_query
    configJson.poll_interval_seconds = form.value.poll_interval
    if (form.value.condition_expression) configJson.condition_expression = form.value.condition_expression
    return configJson
  }

  /** Build the config_json payload for a cron trigger. Returns an i18n error key on invalid JSON. */
  function buildCronConfigJson(): Record<string, unknown> | string {
    const configJson: Record<string, unknown> = {}
    if (form.value.input_template) {
      const result = parseJsonOrError(form.value.input_template, 'views.SettingsTriggersView.input_template_must_be_valid_json')
      if (typeof result === 'string') return result
      configJson.input_template = result
    }
    return configJson
  }

  /** Build the config_json payload for an agent_signal trigger. */
  function buildAgentSignalConfigJson(): Record<string, unknown> {
    const configJson: Record<string, unknown> = {}
    if (form.value.signal_source_pipeline) configJson.source_pipeline_id = form.value.signal_source_pipeline
    if (form.value.signal_source_node) configJson.source_node_id = form.value.signal_source_node
    return configJson
  }

  /** Build the config_json payload for an ongoing trigger. Returns an i18n error key on invalid JSON. */
  function buildOngoingConfigJson(): Record<string, unknown> | string {
    const configJson: Record<string, unknown> = {}
    configJson.scan_interval_seconds = form.value.ongoing_scan_interval || 60
    if (form.value.input_template) {
      const result = parseJsonOrError(form.value.input_template, 'views.SettingsTriggersView.input_template_must_be_valid_json')
      if (typeof result === 'string') return result
      configJson.input_template = result
    }
    return configJson
  }

  /**
   * Stamp the snapshot pin onto a pin-capable trigger's `config_json`.
   *
   * PUT `/api/v1/triggers/{id}` MERGES `config_json`: an explicit `null` value
   * deletes the stored key, while an omitted key leaves a stored pin in place.
   * So on edit a blank field must send `snapshot_id: null` to remove the pin;
   * a create has no stored pin to remove, so a blank field omits the key
   * entirely. A non-blank value is trimmed and sent for all pin-capable types
   * (the set is the frontend mirror of the backend's
   * `SNAPSHOT_PIN_TRIGGER_TYPES`).
   */
  function applySnapshotPin(
    configJson: Record<string, unknown>,
    triggerType: string,
    isEditing: boolean,
  ): void {
    if (!SNAPSHOT_PIN_TRIGGER_TYPES.has(triggerType)) return
    const pin = form.value.snapshot_id.trim()
    if (pin) {
      configJson.snapshot_id = pin
    } else if (isEditing) {
      configJson.snapshot_id = null
    }
  }

  /** Build the config_json payload for the given trigger type. Returns an i18n error key on invalid JSON. */
  function buildConfigJson(triggerType: string): Record<string, unknown> | string {
    switch (triggerType) {
      case 'webhook':
        return buildWebhookConfigJson()
      case 'polling':
        return buildPollingConfigJson()
      case 'cron':
        return buildCronConfigJson()
      case 'agent_signal':
        return buildAgentSignalConfigJson()
      case 'ongoing':
        return buildOngoingConfigJson()
      case 'observability_alert':
        return buildObservabilityAlertConfigJson()
      default:
        return {}
    }
  }

  /** Build the PUT body for updating an existing trigger. */
  function buildUpdateBody(
    triggerType: string,
    configJson: Record<string, unknown>,
  ): components['schemas']['TriggerUpdate'] {
    const body: components['schemas']['TriggerUpdate'] = {
      name: form.value.name.trim(),
      active: form.value.active,
      config_json: Object.keys(configJson).length > 0 ? configJson : undefined,
      // max_concurrent_runs was previously never sent on PUT — send it now
      // so an edited target persists (FAR-158).
      max_concurrent_runs: form.value.max_concurrent_runs,
    }
    if (triggerType === 'ongoing') {
      body.daily_spend_limit = form.value.daily_spend_limit
    }
    if (triggerType === 'cron') {
      if (form.value.cron_expression) body.cron_expression = form.value.cron_expression
      body.cron_timezone = form.value.cron_timezone || 'UTC'
    }
    return body
  }

  /** Build the POST body for creating a new trigger. */
  function buildCreateBody(
    triggerType: string,
    configJson: Record<string, unknown>,
  ): components['schemas']['TriggerCreate'] {
    const body: Record<string, unknown> = {
      name: form.value.name.trim(),
      trigger_type: triggerType,
      active: form.value.active,
      config_json: configJson,
    }
    if (triggerType === 'ongoing') {
      body.max_concurrent_runs = form.value.max_concurrent_runs
      body.daily_spend_limit = form.value.daily_spend_limit
    }
    if (triggerType === 'cron') {
      if (form.value.cron_expression) body.cron_expression = form.value.cron_expression
      body.cron_timezone = form.value.cron_timezone || 'UTC'
    }
    // TriggerCreate marks max_concurrent_runs required, but the endpoint
    // defaults it and the create tests assert it is omitted for non-ongoing
    // triggers, so the wire body legitimately omits it. This assertion records
    // the exact structural overlap (never widens to `any`).
    return body as components['schemas']['TriggerCreate']
  }

  async function saveTrigger() {
    formError.value = null

    const validationError = validateTriggerForm()
    if (validationError) {
      formError.value = t(validationError)
      return
    }

    const triggerType = editingId.value ? editingType.value : form.value.trigger_type
    const configResult = buildConfigJson(triggerType)
    if (typeof configResult === 'string') {
      formError.value = t(configResult)
      return
    }
    applySnapshotPin(configResult, triggerType, editingId.value !== null)

    try {
      saving.value = true

      if (editingId.value) {
        const body = buildUpdateBody(triggerType, configResult)
        const { error: err } = await api.PUT('/api/v1/triggers/{trigger_id}', {
          params: { path: { trigger_id: editingId.value } },
          body,
        })
        if (err) {
          formError.value = t('views.SettingsTriggersView.failed_to_update_trigger', { detail: formatApiError(err) })
          return
        }
      } else {
        const body = buildCreateBody(triggerType, configResult)
        const { error: err } = await api.POST('/api/v1/pipelines/{pipeline_id}/triggers', {
          params: { path: { pipeline_id: form.value.pipeline_id } },
          body,
        })
        if (err) {
          formError.value = t('views.SettingsTriggersView.failed_to_create_trigger', { detail: formatApiError(err) })
          return
        }
        track(ANALYTICS_EVENTS.TRIGGER_CREATED)
      }

      dialogOpen.value = false
      await options.reload()
    } catch (e: unknown) {
      formError.value = t('views.SettingsTriggersView.error_saving_trigger', { detail: formatApiError(e) })
    } finally {
      saving.value = false
    }
  }

  return {
    form,
    defaultForm,
    formError,
    dialogOpen,
    editingId,
    editingType,
    saving,
    openCreateDialog,
    openEditDialog,
    saveTrigger,
  }
}
