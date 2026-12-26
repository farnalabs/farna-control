/**
 * Pure form helpers for the Agent editor route.
 *
 * Extracted from AgentEditorView.vue so the view stays inside the frontend
 * complexity line budget. No Vue or API dependency: every function is a pure
 * input -> output transform the view and its unit tests can share.
 */

export interface SelectOption {
  value: string
  label: string
}

export interface AgentEditorFormState {
  name: string
  description: string
  slug: string
  kind: string
  harness: string
  model_class: string
  prompt_template: string
  model_backend_id: string | undefined
  input_schema_id: string | undefined
  output_schema_id: string | undefined
  template_id: string
  required_environment_capabilities: string
  agent_commands: string
  is_executable: boolean
}

export function initialAgentForm(): AgentEditorFormState {
  return {
    name: '',
    description: '',
    slug: '',
    kind: 'harness',
    harness: 'opencodev1',
    model_class: '',
    prompt_template: '',
    model_backend_id: undefined,
    input_schema_id: undefined,
    output_schema_id: undefined,
    template_id: '',
    required_environment_capabilities: '',
    agent_commands: '',
    is_executable: true,
  }
}

export const MAX_SLUG_LENGTH = 64

/** A canonical hyphenated slug (`agents/02` rejects any other shape). */
export const SLUG_RE = /^[a-z0-9]+(?:-[a-z0-9]+)*$/

/** A canonical hyphenated UUID, the form the API parses as ``uuid.UUID``. */
const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i

/** Split a comma/whitespace separated string into a de-duplicated list. */
export function splitCapabilities(raw: string): string[] {
  const seen = new Set<string>()
  for (const part of raw.split(/[\s,]+/)) {
    const value = part.trim()
    if (value) seen.add(value)
  }
  return [...seen]
}

/** Split a newline separated block into the command list (null when empty). */
export function splitCommands(raw: string): string[] | null {
  const lines = raw
    .split('\n')
    .map((line) => line.trim())
    .filter((line) => line.length > 0)
  return lines.length > 0 ? lines : null
}

/** Trim leading and trailing hyphens in linear time (no backtracking regex). */
export function trimHyphens(value: string): string {
  let start = 0
  let end = value.length
  while (start < end && value[start] === '-') start += 1
  while (end > start && value[end - 1] === '-') end -= 1
  return value.slice(start, end)
}

export function slugify(value: string): string {
  const hyphenated = value
    .trim()
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, '-')
  return trimHyphens(trimHyphens(hyphenated).slice(0, MAX_SLUG_LENGTH))
}

export function normalizedSlug(name: string, slug: string): string | null {
  const typed = slug.trim()
  if (typed) return typed
  const derived = slugify(name)
  return derived.length > 0 ? derived : null
}

/**
 * The template id is a UUID foreign key to ``composite_templates.id``. The API
 * types it as ``uuid.UUID``, so a name such as "opencode" is a hard 422 rather
 * than a silently-nulled null. An empty value means "no template";
 * callers treat that as valid and send null.
 */
export function isValidTemplateId(raw: string): boolean {
  return UUID_RE.test(raw.trim())
}

export function normalizeTemplateId(raw: string): string | null {
  const value = raw.trim()
  return value.length > 0 ? value : null
}

export interface AgentEditorFieldErrors {
  name: string
  description: string
  slug: string
  prompt_template: string
  model_backend_id: string
  input_schema_id: string
  output_schema_id: string
  template_id: string
  harness: string
  model_class: string
}

export interface AgentEditorFieldErrorInput {
  submitted: boolean
  publishAttempted: boolean
  isCreate: boolean
  form: AgentEditorFormState
  t: (key: string) => string
}

type TranslateKey = (key: string) => string

export function emptyFieldErrors(): AgentEditorFieldErrors {
  return {
    name: '',
    description: '',
    slug: '',
    prompt_template: '',
    model_backend_id: '',
    input_schema_id: '',
    output_schema_id: '',
    template_id: '',
    harness: '',
    model_class: '',
  }
}

export function templateIdFieldError(raw: string, t: TranslateKey): string {
  const value = raw.trim()
  if (value.length === 0) return ''
  return isValidTemplateId(value) ? '' : t('views.AgentEditorView.template_id_invalid')
}

export function slugFieldError(name: string, slug: string, t: TranslateKey): string {
  const derived = normalizedSlug(name, slug)
  if (derived !== null && derived.length <= MAX_SLUG_LENGTH && SLUG_RE.test(derived)) return ''
  return t('views.AgentEditorView.slug_invalid')
}

function requiredField(value: string, key: string, t: TranslateKey): string {
  return value.trim() ? '' : t(key)
}

function createRequiredField(value: string | undefined, isCreate: boolean, key: string, t: TranslateKey): string {
  return isCreate && !value ? t(key) : ''
}

function publishRequiredField(value: string, publishOnly: boolean, key: string, t: TranslateKey): string {
  return publishOnly && !value.trim() ? t(key) : ''
}

export function buildAgentEditorFieldErrors(input: AgentEditorFieldErrorInput): AgentEditorFieldErrors {
  if (!input.submitted) return emptyFieldErrors()
  const { form, isCreate, t } = input
  const publishOnly = input.publishAttempted && form.kind === 'harness'
  return {
    name: requiredField(form.name, 'views.AgentEditorView.name_required', t),
    description: requiredField(form.description, 'views.AgentEditorView.description_required', t),
    slug: slugFieldError(form.name, form.slug, t),
    prompt_template: requiredField(form.prompt_template, 'views.AgentEditorView.prompt_template_required', t),
    model_backend_id: createRequiredField(form.model_backend_id, isCreate, 'views.AgentEditorView.model_backend_required', t),
    input_schema_id: createRequiredField(form.input_schema_id, isCreate, 'views.AgentEditorView.input_schema_required', t),
    output_schema_id: createRequiredField(form.output_schema_id, isCreate, 'views.AgentEditorView.output_schema_required', t),
    template_id: templateIdFieldError(form.template_id, t),
    harness: publishRequiredField(form.harness, publishOnly, 'views.AgentEditorView.harness_required', t),
    model_class: publishRequiredField(form.model_class, publishOnly, 'views.AgentEditorView.model_class_required', t),
  }
}

export interface AgentEditorVersionLike {
  id: string
  version_no: number
  status: string
  kind: string
  parent_version_id?: string | null
  parent_version_no?: number | null
  parent_agent_name?: string | null
  harness?: string | null
  model_class?: string | null
  model_backend_id?: string | null
  input_schema_id?: string | null
  output_schema_id?: string | null
  prompt_template?: string | null
  required_environment_capabilities?: string[] | null
  agent_commands?: string[] | null
}

export interface EditVersionSelection {
  draftVersionId: string | null
  appliedVersion: AgentEditorVersionLike | null
  parentVersionId: string
  basedOnParentNo: number | null
  parentAgentName: string | null
}

export function selectEditVersion(
  versions: AgentEditorVersionLike[],
  currentVersionId: string | null | undefined,
): EditVersionSelection {
  const draft = versions.find((version) => version.status === 'draft')
  if (draft) {
    return {
      draftVersionId: draft.id,
      appliedVersion: draft,
      parentVersionId: draft.parent_version_id ?? '',
      basedOnParentNo: draft.parent_version_no ?? null,
      parentAgentName: draft.parent_agent_name ?? null,
    }
  }
  const current = versions.find((version) => version.id === currentVersionId)
  if (current) {
    return {
      draftVersionId: null,
      appliedVersion: current,
      parentVersionId: current.id,
      basedOnParentNo: current.version_no,
      parentAgentName: null,
    }
  }
  return {
    draftVersionId: null,
    appliedVersion: null,
    parentVersionId: currentVersionId ?? '',
    basedOnParentNo: null,
    parentAgentName: null,
  }
}

export interface AgentEditorAgentLike {
  name: string
  description?: string | null
  slug?: string | null
  kind?: string | null
  prompt_template: string
  model_backend_id?: string | null
  input_schema_id?: string | null
  output_schema_id?: string | null
  template_id?: string | null
  required_environment_capabilities?: string[] | null
  agent_commands?: string[] | null
  is_executable: boolean
}

export function agentFormFields(agent: AgentEditorAgentLike): Partial<AgentEditorFormState> {
  return {
    name: agent.name,
    description: agent.description ?? '',
    slug: agent.slug ?? '',
    kind: agent.kind ?? 'inline_llm',
    prompt_template: agent.prompt_template,
    model_backend_id: agent.model_backend_id ?? undefined,
    input_schema_id: agent.input_schema_id ?? undefined,
    output_schema_id: agent.output_schema_id ?? undefined,
    template_id: agent.template_id ?? '',
    required_environment_capabilities: (agent.required_environment_capabilities ?? []).join(', '),
    agent_commands: (agent.agent_commands ?? []).join('\n'),
    is_executable: agent.is_executable,
  }
}

export interface AgentSourceExampleLike {
  id: string
  name: string
  description?: string | null
  slug?: string | null
  content_json?: unknown
}

export function exampleFormFields(example: AgentSourceExampleLike): Partial<AgentEditorFormState> {
  const content = (example.content_json ?? {}) as Record<string, unknown>
  const fields: Partial<AgentEditorFormState> = {
    name: example.name,
    description: example.description ?? '',
    slug: slugify(example.slug || example.name),
    kind: 'inline_llm',
    harness: 'opencodev1',
    model_class: '',
    prompt_template: '',
    model_backend_id: undefined,
    input_schema_id: undefined,
    output_schema_id: undefined,
    template_id: '',
    required_environment_capabilities: '',
    agent_commands: '',
    is_executable: true,
  }
  if (content.kind === 'harness') fields.kind = 'harness'
  if (typeof content.prompt_template === 'string') fields.prompt_template = content.prompt_template
  if (typeof content.harness === 'string') fields.harness = content.harness
  if (typeof content.model_class === 'string') fields.model_class = content.model_class
  if (Array.isArray(content.required_environment_capabilities)) {
    fields.required_environment_capabilities = content.required_environment_capabilities
      .filter((item): item is string => typeof item === 'string')
      .join(', ')
  }
  return fields
}

export interface AgentEditorVersionFormFields {
  kind: string
  harness: string
  model_class: string
  prompt_template: string
  model_backend_id: string | undefined
  input_schema_id: string | undefined
  output_schema_id: string | undefined
  required_environment_capabilities: string
  agent_commands: string
}

export function versionFormFields(version: AgentEditorVersionLike): AgentEditorVersionFormFields {
  return {
    kind: version.kind,
    harness: version.harness ?? '',
    model_class: version.model_class ?? '',
    prompt_template: version.prompt_template ?? '',
    model_backend_id: version.model_backend_id ?? undefined,
    input_schema_id: version.input_schema_id ?? undefined,
    output_schema_id: version.output_schema_id ?? undefined,
    required_environment_capabilities: (version.required_environment_capabilities ?? []).join(', '),
    agent_commands: (version.agent_commands ?? []).join('\n'),
  }
}
