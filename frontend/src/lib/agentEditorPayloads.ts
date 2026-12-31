import type { components } from './api/client'
import {
  normalizeTemplateId,
  normalizedSlug,
  splitCapabilities,
  splitCommands,
  type AgentEditorFormState,
} from './agentEditorForm'
import {
  cleanFileOps,
  cleanMcpOps,
  cleanPermissions,
  cleanSecretOps,
  cleanSnippetOps,
} from './agentEditorResources'
import {
  isMaskedSecretValue,
  type AgentFileOperation,
  type AgentMcpOperation,
  type AgentPermissionValue,
  type AgentSecretRefOperation,
  type AgentSnippetOperation,
} from '../composables/useAgentResources'

type AgentCreate = components['schemas']['AgentCreate']
type AgentUpdate = components['schemas']['AgentUpdate']
type AgentVersionCreate = components['schemas']['AgentVersionCreate']
type AgentVersionUpdate = components['schemas']['AgentVersionUpdate']

export interface PreservedSettings {
  token_budget: number | null
  parameter_schema_id: string | null
  schema_profile: string | null
}

export interface PreservedSettingsSource {
  token_budget?: number | null
  parameter_schema_id?: string | null
  schema_profile?: string | null
}

export function createPreservedSettings(): PreservedSettings {
  return { token_budget: null, parameter_schema_id: null, schema_profile: null }
}

export function setPreservedSettings(source: PreservedSettingsSource, settings: PreservedSettings): void {
  settings.token_budget = source.token_budget ?? null
  settings.parameter_schema_id = source.parameter_schema_id ?? null
  settings.schema_profile = source.schema_profile ?? null
}

export function clearPreservedSettings(settings: PreservedSettings): void {
  settings.token_budget = null
  settings.parameter_schema_id = null
  settings.schema_profile = null
}

export function preservedSettingsFields(
  settings: PreservedSettings,
): Pick<AgentVersionCreate, 'token_budget' | 'parameter_schema_id' | 'schema_profile'> {
  const fields: Pick<AgentVersionCreate, 'token_budget' | 'parameter_schema_id' | 'schema_profile'> = {}
  if (settings.token_budget !== null) fields.token_budget = settings.token_budget
  if (settings.parameter_schema_id !== null) fields.parameter_schema_id = settings.parameter_schema_id
  if (settings.schema_profile !== null) {
    fields.schema_profile = settings.schema_profile as AgentVersionCreate['schema_profile']
  }
  return fields
}

export interface AgentEditorPayloadContext {
  form: AgentEditorFormState
  originalSchemas: { input_schema_id: string | null; output_schema_id: string | null }
  preservedSettings: PreservedSettings
  parentVersionId: string
  startFromLibraryId: string | null
  canEditSecrets: boolean
  localPermissions: Record<string, AgentPermissionValue | null>
  snippetOps: AgentSnippetOperation[]
  fileOps: AgentFileOperation[]
  mcpOps: AgentMcpOperation[]
  secretOps: AgentSecretRefOperation[]
}

export function agentCreateBody(ctx: AgentEditorPayloadContext): AgentCreate {
  const { form } = ctx
  const body: AgentCreate = {
    name: form.name.trim(),
    description: form.description.trim(),
    is_executable: form.is_executable,
    input_schema_id: form.input_schema_id ?? '',
    output_schema_id: form.output_schema_id ?? '',
    prompt_template: form.prompt_template,
    model_backend_id: form.model_backend_id ?? '',
    prompt_always_visible: false,
    required_environment_capabilities: splitCapabilities(form.required_environment_capabilities),
    template_id: normalizeTemplateId(form.template_id),
    agent_commands: splitCommands(form.agent_commands),
    kind: form.kind,
    slug: normalizedSlug(form.name, form.slug),
  }
  if (ctx.startFromLibraryId) body.library_id = ctx.startFromLibraryId
  return Object.assign(body, preservedSettingsFields(ctx.preservedSettings))
}

export function agentUpdateBody(ctx: AgentEditorPayloadContext): AgentUpdate {
  const { form } = ctx
  const body: AgentUpdate = {
    name: form.name.trim(),
    description: form.description.trim(),
    is_executable: form.is_executable,
    prompt_template: form.prompt_template,
    model_backend_id: form.model_backend_id ?? null,
    required_environment_capabilities: splitCapabilities(form.required_environment_capabilities),
    template_id: normalizeTemplateId(form.template_id),
    agent_commands: splitCommands(form.agent_commands),
    slug: normalizedSlug(form.name, form.slug),
  }
  if ((form.input_schema_id ?? null) !== ctx.originalSchemas.input_schema_id) {
    body.input_schema_id = form.input_schema_id ?? null
  }
  if ((form.output_schema_id ?? null) !== ctx.originalSchemas.output_schema_id) {
    body.output_schema_id = form.output_schema_id ?? null
  }
  return Object.assign(body, preservedSettingsFields(ctx.preservedSettings))
}

function explicitSecretOps(ctx: AgentEditorPayloadContext): AgentSecretRefOperation[] {
  return cleanSecretOps(ctx.secretOps).filter((op) => op.mode === 'remove' || !isMaskedSecretValue(op.secret_key))
}

export function versionCreateBody(ctx: AgentEditorPayloadContext): AgentVersionCreate {
  const { form } = ctx
  const body: AgentVersionCreate = {
    kind: form.kind,
    harness: form.harness || null,
    model_class: form.model_class.trim() || null,
    model_backend_id: form.model_backend_id,
    prompt_template: form.prompt_template,
    agent_commands: splitCommands(form.agent_commands),
    required_environment_capabilities: splitCapabilities(form.required_environment_capabilities),
    input_schema_id: form.input_schema_id,
    output_schema_id: form.output_schema_id,
    permissions_json: cleanPermissions(ctx.localPermissions),
    snippets: cleanSnippetOps(ctx.snippetOps),
    files: cleanFileOps(ctx.fileOps),
    mcp_servers: cleanMcpOps(ctx.mcpOps),
  }
  if (ctx.canEditSecrets) {
    const secrets = explicitSecretOps(ctx)
    if (secrets.length > 0) body.secret_refs = secrets
  }
  if (ctx.parentVersionId) body.parent_version_id = ctx.parentVersionId
  return Object.assign(body, preservedSettingsFields(ctx.preservedSettings))
}

export function versionUpdateBody(
  ctx: AgentEditorPayloadContext,
  options: { omitSecretRefs?: boolean } = {},
): AgentVersionUpdate {
  const created = versionCreateBody(ctx)
  const body: AgentVersionUpdate = {
    parent_version_id: ctx.parentVersionId || null,
    harness: created.harness,
    model_class: created.model_class,
    model_backend_id: created.model_backend_id,
    prompt_template: created.prompt_template,
    agent_commands: created.agent_commands,
    required_environment_capabilities: created.required_environment_capabilities,
    input_schema_id: created.input_schema_id,
    output_schema_id: created.output_schema_id,
    permissions_json: created.permissions_json,
    snippets: created.snippets,
    files: created.files,
    mcp_servers: created.mcp_servers,
    ...preservedSettingsFields(ctx.preservedSettings),
  }
  if (ctx.canEditSecrets && !options.omitSecretRefs) body.secret_refs = cleanSecretOps(ctx.secretOps)
  return body
}
